import numbers
from dataclasses import dataclass
from enum import Enum
from typing import Any, List, Sequence, Tuple, cast

# the machine's binding config options, in the order they are rendered
BINDING_OPTIONS = ('cpu_bind', 'gpu_bind', 'mem_bind')

# binding values that name specific cores or devices rather than stating a
# policy such as "cores" or "closest"
_RESOURCE_PREFIXES = (
    'list:',
    'map_cpu:',
    'mask_cpu:',
    'map_gpu:',
    'mask_gpu:',
    'map_mem:',
    'mask_mem:',
)


def names_resources(value: str) -> bool:
    """Check whether a binding config value names specific resources."""
    return value.startswith(_RESOURCE_PREFIXES)


def keeps_cpu_only_binding(option: str, value: str) -> bool:
    """
    Check whether a config binding applies to a launch that uses no GPUs.

    On a machine with GPUs the bindings describe a launch with one task per
    GPU: a ``gpu_bind`` of any kind, and ``cpu_bind`` or ``mem_bind`` lists
    with one entry per GPU. A launch without GPUs has no GPUs to bind, and
    may put more tasks on a node than those lists have entries, so only the
    CPU and memory binding policies such as ``cores`` apply to it.
    """
    return option != 'gpu_bind' and not names_resources(value)


class PlacementSupport(Enum):
    """
    The mechanism a machine has for confining a launch to given resources.

    Attributes
    ----------
    SCHEDULER : PlacementSupport
        The batch system reserves the resources a launch asks for, so two
        concurrent launches cannot exceed what each was given.

    CPU_BINDING : PlacementSupport
        The launcher binds each task to specific cores, which keeps
        concurrent launches apart but does not reserve anything. Work that
        rebinds itself is not prevented from doing so.

    NONE : PlacementSupport
        There is no way to confine a launch on this machine, so concurrent
        launches will oversubscribe or serialize.
    """

    SCHEDULER = 'scheduler'
    CPU_BINDING = 'cpu_binding'
    NONE = 'none'


@dataclass(frozen=True)
class ResourcePlacement:
    """
    Where a single parallel launch should run.

    A placement says which nodes a launch may use, which cores it may use on
    each of them, and how many GPUs it needs in total. It is machine
    independent: each :py:class:`~mache.parallel.system.ParallelSystem`
    renders it into whatever its launcher needs.

    Attributes
    ----------
    nodes : tuple of str
        The hostnames the launch may run on. An empty tuple leaves the choice
        of nodes to the scheduler, which is only useful when nothing else is
        running concurrently.

    cores : tuple of tuple of int
        The cores the launch may use, one set per entry in ``nodes``, in the
        order they should be handed out to the tasks that land on that node.
        These are node-local core numbers, so two nodes may perfectly well
        both offer core 0, and each set is an explicit set rather than a count
        because the usable cores on a node may not be contiguous and may not
        start at zero.

        Where ``nodes`` is empty there is exactly one set, holding the cores
        for the whole launch, since there is no node to divide them between.

        Whether the exact sets are honored depends on the machine: launchers
        that bind explicitly use them as given, while a scheduler that
        reserves resources uses only how many cores there are and picks which
        ones itself.

    gpus : int
        The number of GPUs the launch needs *in total*, not per task. A
        per-task count does not confine a launch on the GPU machines mache
        supports, whereas a total does. The default of 0 is rendered as an
        explicit request for no GPUs, since a launch that says nothing about
        GPUs is read as claiming every one on the node.

    gpu_ids : tuple of tuple of int or None
        Which GPUs to use, one set per entry in ``nodes`` like ``cores``, as
        node-local indices from 0 to ``gpus_per_node - 1``. The sets add up
        to ``gpus``. This is needed only where the batch system does not
        assign GPUs itself and mache has to name them, which is the case on
        PBS with PALS. Only the caller knows about every concurrent launch,
        so only the caller can assign disjoint GPUs; mache renders what it is
        given and never guesses. ``None`` where the scheduler assigns GPUs
        from ``gpus``.

        A flat sequence of indices is accepted for a placement on at most one
        node, and is read as that node's set.
    """

    nodes: Sequence[str]
    cores: Sequence[Sequence[int]]
    gpus: int = 0
    gpu_ids: Sequence[Sequence[int]] | Sequence[int] | None = None

    def __post_init__(self) -> None:
        nodes = tuple(str(node).strip() for node in self.nodes)
        if any(node == '' for node in nodes):
            raise ValueError('Placement node names must not be empty.')
        if len(set(nodes)) != len(nodes):
            raise ValueError(f'Placement nodes must be unique, got {nodes}.')
        object.__setattr__(self, 'nodes', nodes)

        cores = tuple(_check_node_cores(entry) for entry in self.cores)
        expected = max(len(nodes), 1)
        if len(cores) != expected:
            # a placement that names three nodes and two core sets has lost
            # track of which cores belong to which node, and guessing which
            # is much worse than saying so
            named = f'names {len(nodes)} nodes' if nodes else 'names no node'
            raise ValueError(
                f'A placement {named} but gives {len(cores)} core sets. It '
                f'needs {expected}, one per node.'
            )
        object.__setattr__(self, 'cores', cores)

        if self.gpus < 0:
            raise ValueError(
                f'Placement gpus must not be negative, got {self.gpus}.'
            )

        if self.gpu_ids is None:
            return

        gpu_ids = _per_node_gpu_ids(self.gpu_ids, nodes)
        if len(gpu_ids) != expected:
            raise ValueError(
                f'A placement names {len(nodes)} nodes but gives '
                f'{len(gpu_ids)} gpu_ids sets. It needs {expected}, one per '
                f'node.'
            )
        for node_gpu_ids in gpu_ids:
            if any(gpu_id < 0 for gpu_id in node_gpu_ids):
                raise ValueError(
                    f'Placement gpu_ids must not be negative, got '
                    f'{node_gpu_ids}.'
                )
            if len(set(node_gpu_ids)) != len(node_gpu_ids):
                raise ValueError(
                    f'Placement gpu_ids must be unique on each node, got '
                    f'{node_gpu_ids}.'
                )
        listed = sum(len(node_gpu_ids) for node_gpu_ids in gpu_ids)
        if listed != self.gpus:
            # a mismatch here is a bug in whatever assigned the GPUs, and it
            # is much cheaper to catch at the boundary than as silent
            # oversubscription once the work is running
            raise ValueError(
                f'Placement lists {listed} gpu_ids but asks for '
                f'{self.gpus} gpus. They must agree.'
            )
        object.__setattr__(self, 'gpu_ids', gpu_ids)

    @property
    def total_cores(self) -> int:
        """How many cores this placement gives the launch, over all nodes."""
        return sum(len(node_cores) for node_cores in self.cores)


def split_cores(
    placement: ResourcePlacement, ntasks: int, cpus_per_task: int
) -> List[List[int]]:
    """
    Divide a placement's cores into a contiguous chunk per task.

    Tasks are spread over the placement's nodes as evenly as the launchers
    do it, filling each node in turn, and each task's cores then come from
    the node it landed on. The chunks come back in task order, which is the
    order every launcher wants them in.

    Parameters
    ----------
    placement : ResourcePlacement
        The placement whose cores should be divided.

    ntasks : int
        The number of tasks to divide the cores between.

    cpus_per_task : int
        The number of cores each task should get. A value of 0 means one core
        per task, matching what ``get_parallel_command()`` does with an
        unspecified ``cpus_per_task``.

    Returns
    -------
    chunks : list of list of int
        One list of cores per task, in task order.
    """
    return [
        chunk
        for node_chunks in split_cores_by_node(
            placement, ntasks, cpus_per_task
        )
        for chunk in node_chunks
    ]


def split_cores_by_node(
    placement: ResourcePlacement, ntasks: int, cpus_per_task: int
) -> List[List[List[int]]]:
    """
    Divide a placement's cores into a chunk per task, grouped by node.

    The same division :py:func:`split_cores` makes, kept in node groups
    rather than flattened, for the launchers that address a node's tasks by
    their index *on that node* rather than by their rank in the launch.

    Parameters
    ----------
    placement : ResourcePlacement
        The placement whose cores should be divided.

    ntasks : int
        The number of tasks to divide the cores between.

    cpus_per_task : int
        The number of cores each task should get. A value of 0 means one core
        per task.

    Returns
    -------
    by_node : list of list of list of int
        One list of cores per task, grouped by the node the task lands on.
    """
    cpus_per_task = max(cpus_per_task, 1)
    node_count = max(len(placement.nodes), 1)
    # the launchers *balance* tasks over the nodes they are given rather than
    # filling each one in turn and leaving the remainder on the last: 800
    # tasks over 13 nodes is seven nodes of 62 and six of 61, not twelve of
    # 62 and one of 56.  Measured on Chrysalis, where a node the caller had
    # sized for 56 tasks was given 61 of them.
    base, extra = divmod(ntasks, node_count)

    by_node: List[List[List[int]]] = []
    for node_index in range(node_count):
        tasks_here = base + (1 if node_index < extra else 0)
        if tasks_here <= 0:
            break
        node_cores = placement.cores[node_index]
        needed = tasks_here * cpus_per_task
        if needed > len(node_cores):
            where = (
                f'node {placement.nodes[node_index]}'
                if placement.nodes
                else 'the placement'
            )
            raise ValueError(
                f'The placement gives {where} {len(node_cores)} cores but '
                f'{tasks_here} tasks x {cpus_per_task} cpus per task need '
                f'{needed}.'
            )
        chunks = []
        for task in range(tasks_here):
            start = task * cpus_per_task
            chunks.append(list(node_cores[start : start + cpus_per_task]))
        by_node.append(chunks)
    return by_node


def split_gpus_by_node(
    placement: ResourcePlacement, ntasks: int
) -> List[List[List[int]]]:
    """
    Divide a placement's GPUs between the tasks on each node.

    Tasks are spread over the nodes as :py:func:`split_cores_by_node` spreads
    them. A node's GPUs are divided as evenly as they go between the tasks
    that land on it, in order. Where a node has fewer GPUs than tasks, tasks
    share them, each task taking the GPU its share of the list falls on.

    Parameters
    ----------
    placement : ResourcePlacement
        The placement whose GPUs should be divided. Its ``gpu_ids`` must be
        set.

    ntasks : int
        The number of tasks to divide the GPUs between.

    Returns
    -------
    by_node : list of list of list of int
        One list of GPU indices per task, grouped by the node the task lands
        on.
    """
    gpu_ids = gpu_ids_by_node(placement)
    if gpu_ids is None:
        raise ValueError('The placement does not name its GPUs.')
    node_count = max(len(placement.nodes), 1)
    base, extra = divmod(ntasks, node_count)

    by_node: List[List[List[int]]] = []
    for node_index in range(node_count):
        tasks_here = base + (1 if node_index < extra else 0)
        if tasks_here <= 0:
            break
        node_gpu_ids = list(gpu_ids[node_index])
        if len(node_gpu_ids) == 0:
            where = (
                f'node {placement.nodes[node_index]}'
                if placement.nodes
                else 'the placement'
            )
            raise ValueError(
                f'The placement gives {where} no GPUs but {tasks_here} tasks '
                f'land there.'
            )
        count = len(node_gpu_ids)
        chunks = []
        for task in range(tasks_here):
            start = task * count // tasks_here
            end = max(start + 1, (task + 1) * count // tasks_here)
            chunks.append(node_gpu_ids[start:end])
        by_node.append(chunks)
    return by_node


def gpu_ids_by_node(
    placement: ResourcePlacement,
) -> Tuple[Tuple[int, ...], ...] | None:
    """
    A placement's ``gpu_ids``, as the one set per node it always holds.

    The field accepts a flat list for a placement on one node and normalizes
    it, so once constructed it is always one tuple per node; this says so to
    a type checker.
    """
    return cast(Tuple[Tuple[int, ...], ...] | None, placement.gpu_ids)


def check_one_list_serves_every_node(
    by_node: List[List[List[int]]],
    placement: ResourcePlacement,
    launcher: str,
    resource: str = 'core',
) -> None:
    """
    Check that the first node's core list describes every node's tasks.

    Slurm's ``--cpu-bind=mask_cpu`` and PALS's ``--cpu-bind list`` both
    hand their list to each node's tasks by the task's index *on that
    node*, starting again from the beginning of the list for every node.
    Measured on Chrysalis and on Aurora respectively.  So a launch spanning
    nodes gets the first node's entries everywhere, and a placement whose
    other nodes want different core numbers cannot be expressed to either
    launcher at all.  Rendering it anyway would put the launch on cores
    nobody chose while reporting success, which is what both did before
    this refused.

    A node with fewer tasks than the first is fine: its entries are the
    front of the first node's list, which is what the launcher applies.

    Parameters
    ----------
    by_node : list of list of list of int
        The cores of each task, grouped by node, as
        :py:func:`split_cores_by_node()` returns them

    placement : ResourcePlacement
        The placement being rendered, for the names in the message

    launcher : str
        The launcher's name, for the message

    resource : str, optional
        What the list holds, ``core`` or ``GPU``, for the message

    Raises
    ------
    ValueError
        If any node's tasks would be given cores the placement did not give
        them.
    """
    first = by_node[0]
    for index, chunks in enumerate(by_node[1:], start=1):
        if chunks == first[: len(chunks)]:
            continue
        names = placement.nodes
        here = names[index] if index < len(names) else f'node {index}'
        there = names[0] if names else 'the first node'
        wanted = [item for chunk in chunks for item in chunk]
        given = [item for chunk in first for item in chunk]
        raise ValueError(
            f'This placement gives {here} different {resource} numbers from '
            f'{there}, and {launcher} has no way to be told that: it applies '
            f'one binding list to every node, addressing each task by its '
            f'index on its own node. So {here} would silently run on the '
            f'{resource}s of {there}.\n'
            f'  {there}: {given}\n'
            f'  {here}: {wanted}\n'
            f'A launch spanning nodes has to be given the same {resource} '
            f'numbers on each of them.'
        )


def format_core_ranges(cores: Sequence[int]) -> str:
    """Format cores as a compact ``0-3,8`` list, as ``taskset -c`` takes."""
    ranges: List[str] = []
    for core in sorted(cores):
        if len(ranges) > 0:
            first, _, last = ranges[-1].partition('-')
            end = int(last) if last != '' else int(first)
            if core == end + 1:
                ranges[-1] = f'{first}-{core}'
                continue
        ranges.append(f'{core}')
    return ','.join(ranges)


def cpu_mask(cores: Sequence[int]) -> str:
    """Format cores as the hexadecimal mask ``--cpu-bind=mask_cpu:`` takes."""
    mask = 0
    for core in cores:
        mask |= 1 << core
    return hex(mask)


def _check_node_cores(cores: Sequence[int]) -> Tuple[int, ...]:
    """Check and normalize the cores a placement gives one node."""
    if isinstance(cores, (int, str, bytes)):
        # a flat list of cores was what a placement took before it spoke in
        # terms of nodes, and it is worth naming that rather than failing
        # somewhere further in with a confusing message
        raise ValueError(
            f'Placement cores are one set of cores per node, so each entry '
            f'must be a sequence, but one of them is {cores!r}.'
        )
    node_cores = tuple(int(core) for core in cores)
    if len(node_cores) == 0:
        raise ValueError("Each of a placement's nodes must list a core.")
    if any(core < 0 for core in node_cores):
        raise ValueError(
            f'Placement cores must not be negative, got {node_cores}.'
        )
    if len(set(node_cores)) != len(node_cores):
        raise ValueError(
            f"A placement's cores must be unique on each node, got "
            f'{node_cores}.'
        )
    return node_cores


def _per_node_gpu_ids(
    gpu_ids: Sequence[Sequence[int]] | Sequence[int],
    nodes: Tuple[str, ...],
) -> Tuple[Tuple[int, ...], ...]:
    """Normalize a placement's GPU indices to one set per node."""
    entries: List[Any] = list(gpu_ids)
    if all(isinstance(entry, numbers.Integral) for entry in entries):
        # a flat list was what a placement took before it spoke in terms of
        # nodes, and it can still say what it said then: the GPUs of a
        # launch on one node
        if len(nodes) > 1:
            raise ValueError(
                f'Placement gpu_ids are one set per node for a placement on '
                f'{len(nodes)} nodes, but got a flat list {tuple(entries)}.'
            )
        return (tuple(entries),)
    if any(
        isinstance(entry, (numbers.Integral, str, bytes)) for entry in entries
    ):
        raise ValueError(
            f'Placement gpu_ids must be one set of indices per node, got '
            f'{gpu_ids!r}.'
        )
    return tuple(tuple(int(gpu_id) for gpu_id in entry) for entry in entries)
