import os
import re
import subprocess
from configparser import ConfigParser
from dataclasses import dataclass
from typing import List

from mache.parallel.placement import ResourcePlacement
from mache.parallel.system import (
    ParallelSystem,
    _ceil_division,
    _combine_reasons,
    _get_parallel_configs,
    _get_subprocess_int,
    _get_subprocess_str,
    _normalize_requested,
    cap_wall_time,
)

# The variable Flux sets inside a batch job or allocation, naming the job
# that holds it. ``FLUX_JOB_ID`` is not it: Flux sets that only in the
# environment of tasks a launcher starts, and a batch script on Tuolumne
# (Flux 0.90) has ``FLUX_ENCLOSING_ID`` and ``FLUX_URI`` but no
# ``FLUX_JOB_ID``.
FLUX_JOB_ENV_VAR = 'FLUX_ENCLOSING_ID'


@dataclass(frozen=True)
class FluxOptions:
    """
    Flux submission options resolved from a machine's config.

    Attributes
    ----------
    queue : str
        The Flux queue, or an empty string if the machine defines none.

    bank : str
        The bank (``account`` in the machine config) to charge, or an empty
        string if the machine defines none. Callers should pass it
        explicitly, since leaving it out charges the user's default bank.

    gpus_per_node : str
        The number of GPUs per node, or an empty string if not configured.

    max_wallclock : str
        The maximum wall clock (``HH:MM:SS``) of the selected queue, or an
        empty string if the queue does not set one.

    effective_nodes : int
        The node count after clamping to the selected queue's limits.

    wall_time : str
        The requested wall time capped at ``max_wallclock``, or an empty
        string if no wall time was requested.

    honored : bool
        Whether every requested target -- queue and ``scheduler_target`` --
        was used. ``True`` when none was requested.

    reason : str or None
        A human-readable explanation of why a requested target could not be
        honored, suitable for printing verbatim. ``None`` when ``honored``
        is ``True``.
    """

    queue: str
    bank: str
    gpus_per_node: str
    max_wallclock: str
    effective_nodes: int
    wall_time: str = ''
    honored: bool = True
    reason: str | None = None


def expand_hostlist(hostlist: str) -> List[str]:
    """
    Expand a Flux (RFC 29) hostlist into individual hostnames.

    A hostlist compresses names that share a prefix, such as
    ``tuolumne[1024,1046-1047]``, and joins groups with commas outside the
    brackets. Ranges keep the zero padding of their first number.

    Parameters
    ----------
    hostlist : str
        The compressed hostlist.

    Returns
    -------
    hosts : list of str
        The hostnames, in order.
    """
    hosts: List[str] = []
    for group in _split_outside_brackets(hostlist.strip()):
        match = re.fullmatch(r'([^\[\]]*)\[([^\[\]]+)\]([^\[\]]*)', group)
        if match is None:
            hosts.append(group)
            continue
        prefix, ranges, suffix = match.groups()
        for item in ranges.split(','):
            hosts.extend(
                f'{prefix}{number}{suffix}' for number in _expand_range(item)
            )
    return hosts


class FluxSystem(ParallelSystem):
    """Flux resource manager for parallel jobs."""

    def __init__(self, config: ConfigParser):
        super().__init__(config)
        if FLUX_JOB_ENV_VAR not in os.environ:
            raise RuntimeError(
                f'{FLUX_JOB_ENV_VAR} environment variable not found but '
                f'system is set to "flux".'
            )

        # default=None so an absent option reaches the check below:
        # get_config_int defaults to 0, which would leave the machine
        # reporting no cores instead of raising
        cores_per_node = self.get_config_int('cores_per_node', default=None)
        if cores_per_node is None:
            raise ValueError(
                'cores_per_node must be set in the config for the flux system.'
            )

        # the instance a batch job runs in has one broker per node, so its
        # size is the node count, and asking it does not involve the system
        # instance's scheduler
        nodes = _get_subprocess_int(['flux', 'getattr', 'size'])

        self.cores = nodes * cores_per_node
        self.cores_per_node = cores_per_node
        self.nodes = nodes
        self.mpi_allowed = True

        # 0 rather than None here: a machine that says nothing about GPUs
        # has none, which is an answer and not a gap
        gpus_per_node = self.get_config_int('gpus_per_node', default=0)
        self.gpus_per_node = gpus_per_node
        self.gpus = gpus_per_node * nodes

        memory_per_node = self.get_config_int('memory_per_node', default=None)
        if memory_per_node is not None:
            self.memory_per_node = memory_per_node
            self.memory = memory_per_node * nodes

    def _read_node_names(self) -> List[str] | None:
        """Read the hostnames of the job's nodes from its Flux instance."""
        try:
            hostlist = _get_subprocess_str(['flux', 'hostlist', 'local'])
        except (OSError, subprocess.SubprocessError):
            return None
        return expand_hostlist(hostlist) or None

    @classmethod
    def resolve_flux_options(
        cls,
        config: ConfigParser,
        nodes: int,
        min_nodes_allowed: int | None = None,
        queue: str | None = None,
        desired_wall_time: str | None = None,
        scheduler_target: str | None = None,
    ) -> FluxOptions:
        """
        Get Flux submission options for a requested node count.

        A requested queue is honored when the machine's metadata allows it;
        otherwise the default queue is used and the returned options explain
        why.

        Parameters
        ----------
        config : ConfigParser
            Machine configuration parser.

        nodes : int
            Requested node count.

        min_nodes_allowed : int, optional
            Optional lower bound for adjusted node counts.

        queue : str, optional
            A specific queue the caller would like to use.

        desired_wall_time : str, optional
            The wall time (``HH:MM:SS``) the caller intends to request. A
            requested queue that does not allow it is not honored, and the
            returned ``wall_time`` is capped at ``max_wallclock``.

        scheduler_target : str, optional
            A target named without saying which axis it is on, for callers
            with one machine-independent intent such as "use the debug
            target". Flux machines schedule by queue, so it is used as the
            queue when this machine lists it as one. ``queue`` takes
            precedence.

        Returns
        -------
        FluxOptions
            The resolved Flux submission options.
        """
        target_type, target_reason = cls._find_scheduler_target(
            config, scheduler_target, ('queue',)
        )
        if target_type == 'queue' and _normalize_requested(queue) is None:
            queue = scheduler_target

        queue_resolution = cls.resolve_submission(
            config=config,
            nodes=nodes,
            target_type='queue',
            min_nodes_allowed=min_nodes_allowed,
            requested=queue,
            desired_wall_time=desired_wall_time,
        )
        queue_name = queue_resolution.target
        effective_nodes = queue_resolution.effective_nodes

        _, gpus_per_node, _ = cls._get_common_submission_options(config)
        bank = _get_parallel_configs(config).get('account') or ''
        max_wallclock = cls._get_max_wallclock(
            config, 'queue', queue_name, effective_nodes
        )

        wall_time = ''
        if desired_wall_time is not None:
            wall_time = cap_wall_time(desired_wall_time, max_wallclock)

        return FluxOptions(
            queue=queue_name,
            bank=bank,
            gpus_per_node=gpus_per_node,
            max_wallclock=max_wallclock,
            effective_nodes=effective_nodes,
            wall_time=wall_time,
            honored=queue_resolution.honored and target_reason is None,
            reason=_combine_reasons(target_reason, queue_resolution.reason),
        )

    def _get_parallel_args(
        self,
        cpus_per_task: int,
        gpus_per_task: int,
        ntasks: int,
        placement: ResourcePlacement | None = None,
    ) -> List[str]:
        """
        Get the parallel command-line arguments related to resources.

        Binding is left to the site: LLNL's Flux runs the mpibind plugin by
        default, which binds each task to cores (skipping the cores the
        system reserves) and to the GPUs closest to them.
        """
        self._check_placement_supported(placement)

        # default=None so an absent option reaches the check below:
        # get_config_int defaults to 0, which would cap the launch at no
        # tasks at all instead of raising
        max_mpi_tasks_per_node = self.get_config_int(
            'max_mpi_tasks_per_node', default=None
        )
        if max_mpi_tasks_per_node is None:
            raise ValueError(
                'max_mpi_tasks_per_node must be set in the config for the '
                'flux system.'
            )

        nodes = self.nodes
        if nodes is None:
            raise ValueError('Node count is not set for the flux system.')

        tasks_per_node = _ceil_division(ntasks, nodes)
        if tasks_per_node > max_mpi_tasks_per_node:
            raise ValueError(
                f'Calculated tasks_per_node ({tasks_per_node}) exceeds the '
                f'max_mpi_tasks_per_node ({max_mpi_tasks_per_node}).  You '
                f'likely need to allocate more nodes.'
            )

        # as few nodes as the tasks fit on, so a small launch inside a large
        # allocation does not spread itself over every node
        launch_nodes = _ceil_division(ntasks, max_mpi_tasks_per_node)

        parallel_args = [
            '-N',
            f'{launch_nodes}',
            '-n',
            f'{ntasks}',
            '-c',
            f'{cpus_per_task}',
        ]
        if gpus_per_task > 0:
            parallel_args.extend(['-g', f'{gpus_per_task}'])
        return parallel_args


def _split_outside_brackets(hostlist: str) -> List[str]:
    """Split a hostlist on the commas that separate its groups."""
    groups: List[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(hostlist):
        if char == '[':
            depth += 1
        elif char == ']':
            depth -= 1
        elif char == ',' and depth == 0:
            groups.append(hostlist[start:index])
            start = index + 1
    groups.append(hostlist[start:])
    return [group for group in groups if group]


def _expand_range(item: str) -> List[str]:
    """Expand one ``N`` or ``N-M`` entry of a hostlist, keeping padding."""
    if '-' not in item:
        return [item]
    first, last = item.split('-', 1)
    width = len(first)
    return [
        f'{number:0{width}d}' for number in range(int(first), int(last) + 1)
    ]
