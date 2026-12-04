import functools
import os
import subprocess
import warnings
from configparser import ConfigParser
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Literal, Tuple, overload

from mache.parallel.memory import MemoryCapSupport
from mache.parallel.placement import PlacementSupport, ResourcePlacement
from mache.parallel.topology import one_thread_per_core

# the config option in [parallel] that lists each type of scheduler target
TARGET_TYPE_MAP = {
    'queue': 'queues',
    'partition': 'partitions',
    'qos': 'qos',
}


@dataclass(frozen=True)
class SubmissionResolution:
    """
    Resolved scheduler target and effective node count.

    Attributes
    ----------
    target : str
        The selected queue, partition or QOS, or an empty string if the
        machine does not define any for this target type.

    requested_nodes : int
        The node count the caller asked for.

    effective_nodes : int
        The node count after clamping to the selected target's limits.

    adjustment : {'exact', 'decrease', 'increase'}
        How ``effective_nodes`` compares with ``requested_nodes``.

    honored : bool
        Whether a requested target was used. ``True`` when no target was
        requested.

    reason : str or None
        A human-readable explanation of why a requested target could not be
        honored, suitable for printing verbatim. ``None`` when ``honored``
        is ``True``.
    """

    target: str
    requested_nodes: int
    effective_nodes: int
    adjustment: Literal['exact', 'decrease', 'increase']
    honored: bool = True
    reason: str | None = None


class ParallelSystem:
    """
    Base class for parallel system resource management.

    Attributes
    ----------
    parallel_configs : Dict[str, str]
        A dictionary containing combined config options for the parallel
        section and the parallel.{compiler} section, if any.

    cores : int
        The total number of CPU cores available on the system.

    cores_per_node : int
        The number of CPU cores available per node.

    gpus : int
        The total number of GPUs available on the system.

    gpus_per_node : int
        The number of GPUs available per node.

    memory : int
        The total memory available on the system in MB, or ``None`` if the
        machine's config does not describe it.

    memory_per_node : int
        The memory available per node in MB, or ``None`` if the machine's
        config does not describe it. This is the memory a job may actually
        use, which is smaller than the hardware capacity of a node.

    nodes : int
        The total number of nodes available on the system.

    node_names : list of str or None
        The hostnames of those nodes, or ``None`` where the system does not
        name them. Read on first use rather than at construction.

    usable_core_ids : tuple of int
        One CPU id per physical core the job may use on a node, in order,
        ``cores_per_node`` of them. Read on first use rather than at
        construction.

    mpi_allowed : bool
        Whether MPI execution is allowed on the system.
    """

    def __init__(self, config: ConfigParser):
        """
        Set available resources for the parallel system based on the config.

        Parameters
        ----------
        config : ConfigParser
            The configuration parser containing the parallel system options.
        """
        self.parallel_configs = _get_parallel_configs(config)
        self.cores: int | None = None
        self.cores_per_node: int | None = None
        self.gpus: int | None = None
        self.gpus_per_node: int | None = None
        self.memory: int | None = None
        self.memory_per_node: int | None = None
        self.nodes: int | None = None
        self.mpi_allowed: bool | None = None

    @functools.cached_property
    def node_names(self) -> List[str] | None:
        """
        The hostnames of the nodes this system holds, in the order the batch
        system lists them, or ``None`` where it does not name them.

        A caller running several launches at once inside one allocation needs
        the names, because a
        :py:class:`~mache.parallel.placement.ResourcePlacement` says which
        nodes a launch may use by name. Nothing else does, so the names are
        read the first time they are asked for rather than when the system is
        built: on Slurm reading them costs a subprocess, and a caller that
        starts a process per unit of work would otherwise pay it once per
        process.
        """
        names = self._read_node_names()
        if names is not None and self.nodes is not None:
            if len(names) != self.nodes:
                warnings.warn(
                    f'This allocation reports {self.nodes} nodes but names '
                    f'{len(names)} of them: {names}. Placing launches onto '
                    f'nodes uses the names, so the count is the one to '
                    f'distrust.',
                    stacklevel=3,
                )
        return names

    def _read_node_names(self) -> List[str] | None:
        """Read the hostnames this system holds, or ``None`` if unnamed."""
        return None

    def get_gpu_device_names(self) -> List[str]:
        """
        Name each of a node's GPUs, in index order, as the machine does.

        A placement's ``gpu_ids`` are indices from 0 to
        ``gpus_per_node - 1``, but a machine whose devices are not simply
        numbered from zero names them otherwise -- Aurora addresses a tile as
        ``0.1``. Such a machine lists its devices in order in its
        ``gpu_bind = list:...`` binding list, so that is used where it is
        present. This is also what a launch's ranks will see in the vendor's
        visible-devices variable, so a caller checking what a launch got can
        compare against these names.

        Returns
        -------
        names : list of str
            The name of each GPU on a node, indexed as ``gpu_ids`` are.
        """
        gpu_bind = self.get_config('gpu_bind')
        if gpu_bind is not None and gpu_bind.startswith('list:'):
            return gpu_bind[len('list:') :].split(':')

        gpus_per_node = self.gpus_per_node
        if gpus_per_node is None:
            raise ValueError(
                'gpus_per_node must be set in the config to name the GPUs '
                'of a node.'
            )
        return [f'{index}' for index in range(gpus_per_node)]

    @functools.cached_property
    def usable_core_ids(self) -> Tuple[int, ...]:
        """
        One CPU id per physical core the job may use on a node, in order.

        ``cores_per_node`` says how many cores a node has; it does not say
        which ids they are, and the two differ wherever a site keeps ids
        back for itself or exposes its hardware threads. A caller giving a
        :py:class:`~mache.parallel.placement.ResourcePlacement` its cores
        should take them from here rather than from ``range(cores_per_node)``.
        That numbering is one thread per core only by accident of the usual
        Linux enumeration, and on Aurora, which holds back ids 0 and 52 and
        their siblings, it names a core the job was never given, which PALS
        refuses.

        The ids are what the kernel allows this process, which is what the
        job may use on this node, reduced to one per physical core by what
        the kernel says shares a core, and held to ``cores_per_node``.
        Nodes in an allocation are taken to be alike, which is the
        assumption ``cores_per_node`` already makes. A Perlmutter CPU node
        allows 256 ids and is configured with 128 cores; an Aurora node
        allows 204 -- ids 1-51, 53-103 and their siblings -- and is
        configured with 102.

        The machine may offer fewer cores than the config counts, and that
        is worth a warning, since a placement sized from the config would
        then ask for a core that is not there. It may also offer more, and
        that is not: a login node's ``login_cores`` and a ``single_node``
        override are deliberate caps, and the first ``cores_per_node``
        cores are used without comment.

        A reading that leaves fewer than half the configured cores is not
        believed at all. The process may have been started bound to a corner
        of the node, and numbering the whole allocation from that corner
        would starve every launch, so ``range(cores_per_node)`` is used
        instead, with a warning. The same numbering is used, silently, where
        the process cannot be asked what it is allowed, which is any
        platform without ``os.sched_getaffinity``.

        The ids are read the first time they are asked for, since reading
        the topology of every id costs a file read each, and only a caller
        laying out placements needs them.
        """
        if self.cores_per_node is None:
            raise ValueError(
                'This system does not say how many cores a node has, so it '
                'cannot say which ids they are.'
            )
        cores_per_node = self.cores_per_node
        configured = tuple(range(cores_per_node))
        if not hasattr(os, 'sched_getaffinity'):
            return configured

        allowed = os.sched_getaffinity(0)
        cores = one_thread_per_core(allowed)
        if len(cores) * 2 < cores_per_node:
            warnings.warn(
                f'This process is allowed only {len(cores)} of the '
                f'{cores_per_node} cores a node is configured with, which is '
                f'too few to describe a node. Numbering cores from zero.',
                stacklevel=3,
            )
            return configured
        if len(cores) < cores_per_node:
            warnings.warn(
                f'A node here has {len(cores)} cores the job may use, on '
                f'{len(allowed)} hardware threads, but is configured with '
                f'{cores_per_node}. A placement sized from the config will '
                f'ask for cores that are not there.',
                stacklevel=3,
            )
        return tuple(cores[:cores_per_node])

    @property
    def placement_support(self) -> PlacementSupport:
        """
        The placement mechanism available on this machine.

        A caller that wants to run several launches at once inside one
        allocation should check this first: on a machine that reports
        ``PlacementSupport.NONE``, concurrent launches will oversubscribe or
        serialize rather than run side by side.

        This is determined from the launcher actually present rather than
        from the machine's config, since a site can be upgraded across a
        launcher change without its mache config changing, and a stale
        assumption there fails in the worst way -- the command is accepted
        and the placement silently does nothing.
        """
        return PlacementSupport.NONE

    @property
    def memory_cap_support(self) -> MemoryCapSupport:
        """
        Whether this machine will hold a launch to a memory cap.

        A caller passing ``memory_cap`` to
        :py:meth:`get_parallel_command` should check this first, so that it
        can say in a log that caps are not enforced here rather than believe
        it has a safety net it does not have.

        Unlike a placement, an unenforceable cap is not an error: the work
        still runs correctly, it is only unprotected. A placement that
        cannot be honored, by contrast, means concurrent launches collide,
        so that one raises.
        """
        return MemoryCapSupport.NONE

    def get_parallel_command(
        self,
        args: List[str],
        ntasks: int,
        cpus_per_task: int = 0,
        gpus_per_task: int = 0,
        placement: ResourcePlacement | None = None,
        memory_cap: int | None = None,
    ) -> List[str]:
        """
        Get the parallel execution command for the current system.

        Parameters
        ----------
        args : list of str
            The command-line arguments for the parallel execution.

        ntasks : int
            The total number of tasks to run in parallel.

        cpus_per_task : int, optional
            The number of CPUs to allocate per task.

        gpus_per_task : int, optional
            The number of GPUs to allocate per task. Ignored when
            ``placement`` is given, which expresses GPUs as a total for the
            launch instead.

        placement : mache.parallel.ResourcePlacement, optional
            Which nodes, cores and GPUs to confine this launch to, for
            callers running several launches at once inside one allocation.
            When it is not given, the command is exactly what it would have
            been without this argument.

            A placement supersedes the machine's ``distribution``,
            ``placement``, ``gpu_bind`` and ``mem_bind`` config options,
            which describe how to spread a launch over a whole node.

        memory_cap : int, optional
            The most memory, in MB, this launch may use on each node it runs
            on. Absent by default, in which case nothing about memory is
            rendered and the launch may use whatever the node has.

            It is a *cap*, not a reservation. Nothing measured suggests it
            sets memory aside, so a launch that stays under its cap is not
            protected from a concurrent one that does not. It is rendered
            only where the batch system will act on it; check
            ``memory_cap_support`` to find out whether this machine is one
            of those.

            The unit and the per-node denomination match ``memory_per_node``,
            which is the figure a caller divides up between the launches it
            runs at once.

        Returns
        -------
        command : list of str
            The complete command to execute the parallel job.
        """
        _check_memory_cap(memory_cap)
        parallel_executable = self.get_config('parallel_executable')
        command = self._get_command_prefix(placement)
        command.extend(parallel_executable.split(' '))
        command.extend(self._get_launcher_args())
        parallel_args = self._get_parallel_args(
            cpus_per_task, gpus_per_task, ntasks, placement
        )
        command.extend(parallel_args)
        command.extend(self._get_memory_args(memory_cap))
        launch_env = self._get_cpu_only_launch_env(gpus_per_task, placement)
        if len(launch_env) > 0:
            # set by `env` in each task rather than by the launcher: on
            # Frontier, `srun --export=ALL,VAR=0` left a VAR=1 inherited from
            # the caller in place, in either order, while `env VAR=0` did not
            command.extend(['env'] + launch_env)
        command.extend(args)
        return command

    def _get_parallel_args(
        self,
        cpus_per_task: int,
        gpus_per_task: int,
        ntasks: int,
        placement: ResourcePlacement | None = None,
    ) -> List[str]:
        """Get the parallel command-line arguments related to resources."""
        raise NotImplementedError

    def _get_launcher_args(self) -> List[str]:
        """Get arguments every launch passes, whatever its resources."""
        return []

    def _get_memory_args(self, memory_cap: int | None) -> List[str]:
        """Get the arguments that hold a launch to a memory cap."""
        return []

    def _get_command_prefix(
        self, placement: ResourcePlacement | None
    ) -> List[str]:
        """Get anything that has to come before the parallel executable."""
        return []

    def _check_placement_supported(
        self, placement: ResourcePlacement | None
    ) -> None:
        """Raise if a placement was given but cannot be honored here."""
        if placement is None:
            return
        if self.placement_support is PlacementSupport.NONE:
            raise ValueError(
                f'This machine cannot place a launch: no placement mechanism '
                f'was found for the "{self.get_config("parallel_executable")}"'
                f' launcher. Check placement_support before passing a '
                f'placement.'
            )

    def _is_cpu_only_on_gpu_machine(
        self, gpus_per_task: int, placement: ResourcePlacement | None
    ) -> bool:
        """
        Check whether a launch uses no GPUs on a machine that has them.

        A placement carries the launch's GPUs as a total, and supersedes
        ``gpus_per_task`` when it is given.
        """
        if placement is not None:
            launch_gpus = placement.gpus
        else:
            launch_gpus = gpus_per_task
        return launch_gpus == 0 and (self.gpus_per_node or 0) > 0

    def _get_max_tasks_per_node(
        self,
        gpus_per_task: int,
        placement: ResourcePlacement | None,
        system_name: str,
    ) -> int:
        """
        Get the most MPI tasks a launch may put on one node.

        ``max_mpi_tasks_per_node`` caps every launch on a machine without
        GPUs. A machine with GPUs sets it to one task per GPU (or per tile),
        which is a cap for the launches that use them. A launch that uses
        none is held only to the node's cores. Inside jobs allocated with
        ``--gpus-per-node`` on Frontier and Perlmutter GPU, and with
        ``select=N`` on Aurora, a CPU-only launch put 32 tasks on each of
        two nodes and ran beside a GPU launch on the same node, so the job
        itself does not fix the tasks per node.
        """
        # default=None so an absent option raises below: get_config_int
        # defaults to 0, which would cap the launch at no tasks at all
        max_mpi_tasks_per_node = self.get_config_int(
            'max_mpi_tasks_per_node', default=None
        )
        if max_mpi_tasks_per_node is None:
            raise ValueError(
                f'max_mpi_tasks_per_node must be set in the config for the '
                f'{system_name} system.'
            )
        if self._is_cpu_only_on_gpu_machine(gpus_per_task, placement):
            # a config that allows more tasks than cores, for hyperthreading,
            # keeps doing so
            return max(max_mpi_tasks_per_node, self.cores_per_node or 0)
        return max_mpi_tasks_per_node

    def _get_cpu_only_launch_env(
        self, gpus_per_task: int, placement: ResourcePlacement | None
    ) -> List[str]:
        """
        Get the ``NAME=value`` settings for a launch that uses no GPUs on a
        machine that has them.

        A GPU build's environment turns on GPU-aware MPI, which a tool built
        without it cannot start under: on Frontier, ``mbtempest`` aborted
        with "GPU_SUPPORT_ENABLED is requested, but GTL library is not
        linked" at any task count, and ran once ``MPICH_GPU_SUPPORT_ENABLED``
        was 0. The ``cpu_only_launch_env`` option, a comma-separated list of
        ``NAME=value``, says what turns it off. They are set by ``env`` in
        front of the command.
        """
        if not self._is_cpu_only_on_gpu_machine(gpus_per_task, placement):
            return []
        settings = _parse_list(self.get_config('cpu_only_launch_env'))
        for setting in settings:
            name, equals, _ = setting.partition('=')
            if equals == '' or name.strip() == '':
                raise ValueError(
                    f'cpu_only_launch_env must be a comma-separated list of '
                    f'NAME=value, but has "{setting}".'
                )
        return settings

    def get_config(self, key: str, default: Any = None) -> Any:
        """Get a config value from the parallel configs."""
        return self.parallel_configs.get(key, default)

    @overload
    def get_config_int(self, key: str) -> int: ...

    @overload
    def get_config_int(self, key: str, default: int) -> int: ...

    @overload
    def get_config_int(self, key: str, default: None) -> int | None: ...

    def get_config_int(self, key: str, default: int | None = 0) -> int | None:
        """
        Get an integer config value from the parallel configs.

        The default is ``0``, so an absent key is indistinguishable from one
        set to zero unless the caller says otherwise. A caller that needs to
        tell "the config does not say" from "the config says none" must pass
        ``default=None`` explicitly, and the overloads above make that the
        only way to get a ``None`` back -- so a check for one against any
        other default is dead code rather than the safeguard it looks like.
        """
        value = self.get_config(key, default)
        return int(value) if value is not None else None

    @classmethod
    def get_scheduler_target(
        cls, config: ConfigParser, target_type: str, nodes: int
    ) -> str:
        """
        Choose queue/partition/qos metadata target for a node count.

        This is a convenience wrapper around ``resolve_submission()`` that
        returns only the selected target.
        """
        resolution = cls.resolve_submission(config, nodes, target_type)
        return resolution.target

    @classmethod
    def resolve_submission(
        cls,
        config: ConfigParser,
        nodes: int,
        target_type: str,
        min_nodes_allowed: int | None = None,
        requested: str | None = None,
        desired_wall_time: str | None = None,
    ) -> SubmissionResolution:
        """
        Resolve a scheduler target and effective node count.

        Policy:

        - If ``requested`` is given and can be honored, use it.
        - Otherwise, prefer exact match when available.
        - Otherwise choose the nearest valid node count.
        - Tie-break toward lower (decrease) adjustments.
        - If a lower adjustment violates ``min_nodes_allowed``, choose the
          nearest feasible higher adjustment.

        A requested target is a preference, not an assertion: if it cannot be
        honored, the default target is resolved instead and the returned
        resolution has ``honored=False`` along with a ``reason``.

        Parameters
        ----------
        config : ConfigParser
            Machine configuration parser.

        nodes : int
            Requested node count.

        target_type : {'queue', 'partition', 'qos'}
            Scheduler target type to resolve.

        min_nodes_allowed : int, optional
            Optional lower bound for adjusted node counts.

        requested : str, optional
            A specific target the caller would like to use. ``None``, an
            empty string and placeholders such as ``<<<default>>>`` all mean
            "no target was requested".  A request is also ignored when the
            machine defines no targets of this type at all, since there is
            then no choice for the request to have been denied.

        desired_wall_time : str, optional
            The wall time (``HH:MM:SS``) the caller intends to request. When
            given, a requested target whose ``max_wallclock`` is shorter is
            not honored.

        Returns
        -------
        SubmissionResolution
            The selected target and adjusted node count.
        """
        targets = cls._get_targets(
            config, nodes, target_type, min_nodes_allowed
        )

        requested_target = _normalize_requested(requested)
        if requested_target is None or len(targets) == 0:
            # A machine that defines no targets of this type has no notion
            # of one, so a request is a no-op rather than a denied request.
            return cls._resolve_default(
                config, nodes, target_type, min_nodes_allowed, targets
            )

        effective_nodes, reason = cls._check_requested(
            config=config,
            nodes=nodes,
            target_type=target_type,
            min_nodes_allowed=min_nodes_allowed,
            targets=targets,
            requested=requested_target,
            desired_wall_time=desired_wall_time,
        )
        if reason is None:
            return SubmissionResolution(
                target=requested_target,
                requested_nodes=nodes,
                effective_nodes=effective_nodes,
                adjustment=_get_adjustment(nodes, effective_nodes),
            )

        fallback = cls._resolve_default(
            config, nodes, target_type, min_nodes_allowed, targets
        )
        return replace(fallback, honored=False, reason=reason)

    @classmethod
    def _get_targets(
        cls,
        config: ConfigParser,
        nodes: int,
        target_type: str,
        min_nodes_allowed: int | None,
    ) -> list[str]:
        """Validate arguments and get the available targets."""
        if nodes <= 0:
            raise ValueError(f'nodes must be positive, got {nodes}.')
        if min_nodes_allowed is not None and min_nodes_allowed <= 0:
            raise ValueError(
                f'min_nodes_allowed must be positive, got {min_nodes_allowed}.'
            )

        if target_type not in TARGET_TYPE_MAP:
            expected = ', '.join(TARGET_TYPE_MAP.keys())
            raise ValueError(
                f'Unexpected target_type: {target_type}. Expected one of: '
                f'{expected}.'
            )

        parallel_configs = _get_parallel_configs(config)
        targets_value = parallel_configs.get(TARGET_TYPE_MAP[target_type])
        return _parse_list(targets_value)

    @classmethod
    def _check_requested(
        cls,
        config: ConfigParser,
        nodes: int,
        target_type: str,
        min_nodes_allowed: int | None,
        targets: list[str],
        requested: str,
        desired_wall_time: str | None,
    ) -> tuple[int, str | None]:
        """
        Check whether a requested target can be honored.

        Returns the effective node count and either ``None`` (the request can
        be honored) or a reason why it cannot.
        """
        if requested not in targets:
            return nodes, (
                f'"{requested}" is not an available {target_type} on this '
                f'machine (available: {", ".join(targets)})'
            )

        effective_nodes = cls._get_effective_nodes(
            config, target_type, requested, nodes
        )

        if (
            min_nodes_allowed is not None
            and effective_nodes < min_nodes_allowed
        ):
            return effective_nodes, (
                f'the "{requested}" {target_type} would run on '
                f'{effective_nodes} nodes but at least {min_nodes_allowed} '
                f'are required'
            )

        max_wallclock = cls._get_max_wallclock(
            config, target_type, requested, effective_nodes
        )
        if _wall_time_exceeds(desired_wall_time, max_wallclock):
            return effective_nodes, (
                f'the "{requested}" {target_type} allows a maximum wall '
                f'clock of {max_wallclock} but {desired_wall_time} was '
                f'requested'
            )

        return effective_nodes, None

    @classmethod
    def _get_effective_nodes(
        cls,
        config: ConfigParser,
        target_type: str,
        target: str,
        nodes: int,
    ) -> int:
        """Clamp a node count to a target's ``min_nodes``/``max_nodes``."""
        section = f'{target_type}.{target}'
        min_nodes = _get_int_option(config, section, 'min_nodes')
        max_nodes = _get_int_option(config, section, 'max_nodes')

        if (
            min_nodes is not None
            and max_nodes is not None
            and min_nodes > max_nodes
        ):
            raise ValueError(
                f'Invalid {target_type} config [{section}]: min_nodes '
                f'({min_nodes}) is greater than max_nodes ({max_nodes}).'
            )

        return _clamp_nodes(nodes, min_nodes, max_nodes)

    @classmethod
    def _resolve_default(
        cls,
        config: ConfigParser,
        nodes: int,
        target_type: str,
        min_nodes_allowed: int | None,
        targets: list[str],
    ) -> SubmissionResolution:
        """Resolve a target from the node count alone."""
        if len(targets) == 0:
            return SubmissionResolution(
                target='',
                requested_nodes=nodes,
                effective_nodes=nodes,
                adjustment='exact',
            )

        candidates: list[tuple[str, int, int]] = []
        # tuple: (target, effective_nodes, order)
        for index, target in enumerate(targets):
            effective_nodes = cls._get_effective_nodes(
                config, target_type, target, nodes
            )

            if (
                min_nodes_allowed is not None
                and effective_nodes < min_nodes_allowed
            ):
                continue

            candidates.append((target, effective_nodes, index))

        if len(candidates) == 0:
            min_nodes_suffix = ''
            if min_nodes_allowed is not None:
                min_nodes_suffix = (
                    f' and min_nodes_allowed={min_nodes_allowed}'
                )
            raise ValueError(
                f'No {target_type} matches nodes={nodes}{min_nodes_suffix}. '
                f'Checked {target_type}s: {", ".join(targets)}.'
            )

        exact_candidates = [item for item in candidates if item[1] == nodes]
        if len(exact_candidates) > 0:
            best_target, best_nodes, _ = min(
                exact_candidates,
                key=lambda item: item[2],
            )
        else:
            lower_candidates = [item for item in candidates if item[1] < nodes]
            if len(lower_candidates) > 0:
                # Prefer the closest feasible lower adjustment.
                best_target, best_nodes, _ = max(
                    lower_candidates,
                    key=lambda item: (item[1], -item[2]),
                )
            else:
                # No feasible lower adjustment; move to nearest higher.
                higher_candidates = [
                    item for item in candidates if item[1] > nodes
                ]
                best_target, best_nodes, _ = min(
                    higher_candidates,
                    key=lambda item: (item[1], item[2]),
                )

        return SubmissionResolution(
            target=best_target,
            requested_nodes=nodes,
            effective_nodes=best_nodes,
            adjustment=_get_adjustment(nodes, best_nodes),
        )

    @classmethod
    def _get_common_submission_options(
        cls, config: ConfigParser
    ) -> tuple[str, str, str]:
        """Get first constraint, gpus_per_node and filesystems settings."""
        parallel_configs = _get_parallel_configs(config)
        constraint = _first_from_list(parallel_configs.get('constraints'))

        gpus_per_node = parallel_configs.get('gpus_per_node')
        if gpus_per_node is None:
            gpus_per_node_str = ''
        else:
            gpus_per_node_str = str(gpus_per_node)

        filesystems = parallel_configs.get('filesystems', '')
        return constraint, gpus_per_node_str, filesystems

    @classmethod
    def _find_scheduler_target(
        cls,
        config: ConfigParser,
        scheduler_target: str | None,
        target_types: tuple[str, ...],
    ) -> tuple[str | None, str | None]:
        """
        Find which scheduler axis a target name belongs to on this machine.

        Machines hang a concept such as "debug" off whichever axis they use,
        so a caller with one machine-independent intent can name it once and
        let mache decide whether it is a queue, a partition or a QOS here.

        ``target_types`` is searched in order, so the first axis that lists
        the name wins.

        Returns the target type that lists ``scheduler_target``, or ``None``
        along with a reason when no axis in ``target_types`` does.  Both are
        ``None`` when nothing was requested.
        """
        requested = _normalize_requested(scheduler_target)
        if requested is None:
            return None, None

        parallel_configs = _get_parallel_configs(config)

        described = []
        for target_type in target_types:
            plural = TARGET_TYPE_MAP[target_type]
            targets = _parse_list(parallel_configs.get(plural))
            if requested in targets:
                return target_type, None
            if len(targets) > 0:
                described.append(f'{plural}: {", ".join(targets)}')

        if len(described) == 0:
            available = 'this machine defines no scheduler targets'
        else:
            available = '; '.join(described)

        return None, (
            f'"{requested}" is not an available scheduler target on this '
            f'machine ({available})'
        )

    @classmethod
    def _resolve_constraint(
        cls, config: ConfigParser, requested: str | None
    ) -> tuple[str, str | None]:
        """
        Resolve a constraint, honoring a requested one when it is available.

        Unlike queues, partitions and QOS, a constraint has no node-count or
        wall-clock metadata, so it is only checked against the machine's
        ``[parallel] constraints`` list.

        Returns the constraint and either ``None`` (nothing was requested or
        the request was honored) or a reason why the request could not be.
        """
        parallel_configs = _get_parallel_configs(config)
        constraints = _parse_list(parallel_configs.get('constraints'))
        default = constraints[0] if len(constraints) > 0 else ''

        requested_constraint = _normalize_requested(requested)
        if requested_constraint is None or len(constraints) == 0:
            # A machine that defines no constraints has no notion of one, so
            # a request is a no-op rather than a denied request.
            return default, None

        if requested_constraint in constraints:
            return requested_constraint, None

        return default, (
            f'"{requested_constraint}" is not an available constraint on '
            f'this machine (available: {", ".join(constraints)})'
        )

    @classmethod
    def _get_max_wallclock(
        cls,
        config: ConfigParser,
        target_type: str,
        target: str,
        nodes: int,
    ) -> str:
        """
        Get max wall-clock metadata for a selected scheduler target.

        Targets whose limit depends on the job size supply
        ``max_wallclock_bins`` instead of ``max_wallclock``, in which case
        the bin containing ``nodes`` is used.
        """
        if target == '':
            return ''

        section = f'{target_type}.{target}'
        bins = _get_wallclock_bins(config, section)
        if bins is not None:
            return _select_wallclock_bin(bins, nodes)

        max_wallclock = _get_string_option(config, section, 'max_wallclock')
        if max_wallclock is None:
            return ''
        return max_wallclock

    @classmethod
    def _select_max_wallclock(
        cls, max_wallclock_a: str, max_wallclock_b: str
    ) -> str:
        """Choose the more restrictive wall-clock string when possible."""
        if max_wallclock_a == '':
            return max_wallclock_b
        if max_wallclock_b == '':
            return max_wallclock_a

        seconds_a = _max_wallclock_to_seconds(max_wallclock_a)
        seconds_b = _max_wallclock_to_seconds(max_wallclock_b)
        if seconds_a is None or seconds_b is None:
            return max_wallclock_a

        if seconds_a <= seconds_b:
            return max_wallclock_a
        return max_wallclock_b


def cap_wall_time(desired: str, max_wallclock: str) -> str:
    """
    Cap a desired wall time at a scheduler target's maximum.

    Parameters
    ----------
    desired : str
        The wall time (``HH:MM:SS``) the caller would like to request.

    max_wallclock : str
        The maximum wall time (``HH:MM:SS``) the target allows, typically
        from ``SlurmOptions.max_wallclock`` or ``PbsOptions.max_wallclock``.

    Returns
    -------
    wall_time : str
        ``max_wallclock`` if it is shorter than ``desired``, otherwise
        ``desired`` unchanged. ``desired`` is also returned unchanged if
        either value is empty or cannot be parsed.
    """
    if not _wall_time_exceeds(desired, max_wallclock):
        return desired
    return max_wallclock


def _get_wallclock_bins(
    config: ConfigParser, section: str
) -> list[tuple[int, str]] | None:
    """
    Get the parsed ``max_wallclock_bins`` for a scheduler target section.

    Returns ``None`` if the section does not define job-size-dependent wall
    clocks. Raises ``ValueError`` if the section also defines a plain
    ``max_wallclock``, since the two would be ambiguous.
    """
    value = _get_string_option(config, section, 'max_wallclock_bins')
    if value is None:
        return None

    if _get_string_option(config, section, 'max_wallclock') is not None:
        raise ValueError(
            f'Invalid config [{section}]: max_wallclock and '
            f'max_wallclock_bins cannot both be set.'
        )

    return _parse_wallclock_bins(value, section)


def _parse_wallclock_bins(value: str, section: str) -> list[tuple[int, str]]:
    """
    Parse ``<max nodes>: <max wallclock>`` entries into sorted bins.

    Entries are comma-separated and each is split on its first colon, since
    the wall clock itself contains colons.
    """
    bins: list[tuple[int, str]] = []
    for entry in value.split(','):
        entry = entry.strip()
        if entry == '':
            continue

        node_bound_str, _, max_wallclock = entry.partition(':')
        max_wallclock = max_wallclock.strip()
        try:
            node_bound = int(node_bound_str.strip())
        except ValueError:
            raise ValueError(
                f'Invalid max_wallclock_bins entry "{entry}" in [{section}]: '
                f'expected an integer node count before the colon.'
            ) from None

        if _max_wallclock_to_seconds(max_wallclock) is None:
            raise ValueError(
                f'Invalid max_wallclock_bins entry "{entry}" in [{section}]: '
                f'expected a wall clock of the form HH:MM:SS after the '
                f'colon.'
            )

        bins.append((node_bound, max_wallclock))

    if len(bins) == 0:
        raise ValueError(
            f'Invalid config [{section}]: max_wallclock_bins is set but has '
            f'no entries.'
        )

    return sorted(bins)


def _select_wallclock_bin(bins: list[tuple[int, str]], nodes: int) -> str:
    """Get the wall clock for the bin containing a node count."""
    for node_bound, max_wallclock in bins:
        if nodes <= node_bound:
            return max_wallclock

    # a node count above every bin gets the largest bin's wall clock
    return bins[-1][1]


def _normalize_requested(requested: str | None) -> str | None:
    """
    Normalize a requested target, treating placeholders as no request.

    ``None``, an empty string and placeholders such as ``<<<default>>>``
    (used by downstream config files to mean "let mache choose") all become
    ``None``.
    """
    if requested is None:
        return None

    requested = requested.strip()
    if requested == '':
        return None
    if requested.startswith('<<<') and requested.endswith('>>>'):
        return None
    return requested


def _get_adjustment(
    nodes: int, effective_nodes: int
) -> Literal['exact', 'decrease', 'increase']:
    """Describe how an effective node count differs from the request."""
    if effective_nodes == nodes:
        return 'exact'
    if effective_nodes < nodes:
        return 'decrease'
    return 'increase'


def _wall_time_exceeds(desired: str | None, max_wallclock: str) -> bool:
    """
    Check whether a desired wall time is longer than a maximum.

    Returns ``False`` if either value is missing or cannot be parsed, since
    an unknown limit is not a reason to reject anything.
    """
    if desired is None or desired == '' or max_wallclock == '':
        return False

    desired_seconds = _max_wallclock_to_seconds(desired)
    max_seconds = _max_wallclock_to_seconds(max_wallclock)
    if desired_seconds is None or max_seconds is None:
        return False

    return desired_seconds > max_seconds


def _combine_reasons(*reasons: str | None) -> str | None:
    """Join the reasons from several resolutions into one message."""
    present = [reason for reason in reasons if reason is not None]
    if len(present) == 0:
        return None
    return '; '.join(present)


def _get_parallel_configs(config: ConfigParser) -> Dict[str, str]:
    """
    Get combined config options for the parallel section and the
    parallel.{compiler} section, if any.
    """
    section = dict(config['parallel'])
    compiler = config.get('build', 'compiler', fallback=None)
    if compiler is not None:
        compiler_underscore = compiler.replace('-', '_')
        compiler_section = f'parallel.{compiler_underscore}'
        if config.has_section(compiler_section):
            for key, value in config.items(compiler_section):
                section[key] = value
    return section


def _parse_list(value: str | None) -> list[str]:
    """Parse a comma-separated list into stripped items."""
    if value is None:
        return []

    items = [item.strip() for item in value.split(',') if item.strip() != '']
    return items


def _first_from_list(value: str | None) -> str:
    """Get the first item from a comma-separated list."""
    items = _parse_list(value)
    if len(items) == 0:
        return ''
    return items[0]


def _get_string_option(
    config: ConfigParser, section: str, option: str
) -> str | None:
    """Get a config value, treating missing/empty values as unset."""
    if not config.has_option(section, option):
        return None

    value = config.get(section, option).strip()
    if value == '':
        return None
    return value


def _get_int_option(
    config: ConfigParser, section: str, option: str
) -> int | None:
    """Get an integer config value if set."""
    value = _get_string_option(config, section, option)
    if value is None:
        return None
    return int(value)


def _nodes_match(
    nodes: int, min_nodes: int | None, max_nodes: int | None
) -> bool:
    """Check whether a node count satisfies optional min/max bounds."""
    if min_nodes is not None and nodes < min_nodes:
        return False
    if max_nodes is not None and nodes > max_nodes:
        return False
    return True


def _clamp_nodes(
    nodes: int, min_nodes: int | None, max_nodes: int | None
) -> int:
    """Clamp a node count to optional min/max bounds."""
    effective_nodes = nodes
    if min_nodes is not None and effective_nodes < min_nodes:
        effective_nodes = min_nodes
    if max_nodes is not None and effective_nodes > max_nodes:
        effective_nodes = max_nodes
    return effective_nodes


def _max_wallclock_to_seconds(max_wallclock: str) -> int | None:
    """Convert HH:MM:SS wall time to total seconds."""
    parts = max_wallclock.split(':')
    if len(parts) != 3:
        return None

    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = int(parts[2])
    except ValueError:
        return None

    return hours * 3600 + minutes * 60 + seconds


def _check_memory_cap(memory_cap: int | None) -> None:
    """Check that a memory cap is a number of MB that means something."""
    if memory_cap is None:
        return
    if memory_cap <= 0:
        raise ValueError(
            f'memory_cap is the MB a launch may use, so it must be positive, '
            f'but it is {memory_cap}.'
        )
    # deliberately not checked against memory_per_node: that figure is a
    # planning estimate, low on purpose and on every machine but Chrysalis a
    # sample rather than a survey.  It has measured below what a node
    # actually reported on Perlmutter and on Frontier, so refusing a cap for
    # exceeding it would reject caps the node can honor.


def _ceil_division(a: int, b: int) -> int:
    """Return the ceiling of a divided by b."""
    return (a + b - 1) // b


def _get_subprocess_str(args: List[str]) -> str:
    """Run a subprocess and return its output as a string."""
    value = subprocess.check_output(args)
    value_str = value.decode('utf-8').strip('\n')
    return value_str


def _get_subprocess_int(args: List[str]) -> int:
    """Run a subprocess and return its output as an integer."""
    value_int = int(_get_subprocess_str(args))
    return value_int
