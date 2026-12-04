from configparser import ConfigParser

import pytest

from mache.parallel import PlacementSupport, ResourcePlacement
from mache.parallel.pbs import PbsSystem
from mache.parallel.placement import split_cores_by_node
from mache.parallel.single_node import SingleNodeSystem
from mache.parallel.slurm import SlurmSystem
from mache.parallel.system import ParallelSystem

# a modern Slurm, which reserves what a job step asks for, and a pre-20.11
# one, where the options that do that neither exist nor are accepted.  Both
# are in production on machines mache supports and CI will only ever have one,
# so the version is faked.
MODERN_SLURM = (25, 11)
LEGACY_SLURM = (20, 2)


def _get_config(parallel_items: dict[str, str]) -> ConfigParser:
    config = ConfigParser()
    config.add_section('build')
    config.set('build', 'compiler', 'gnu')
    config.add_section('parallel')
    for key, value in parallel_items.items():
        config.set('parallel', key, value)
    return config


def _get_slurm_system(monkeypatch, version, **parallel_items) -> SlurmSystem:
    items = {
        'parallel_executable': 'srun --label',
        'cores_per_node': '64',
        'max_mpi_tasks_per_node': '16',
    }
    items.update(parallel_items)
    config = _get_config(items)

    monkeypatch.setenv('SLURM_JOB_ID', '12345')
    monkeypatch.setattr(
        'mache.parallel.slurm._get_subprocess_int', lambda args: 2
    )
    monkeypatch.setattr(
        'mache.parallel.slurm.get_slurm_version', lambda: version
    )
    return SlurmSystem(config)


def _get_pbs_system(monkeypatch, is_pals=True, **parallel_items) -> PbsSystem:
    items = {
        'parallel_executable': 'mpiexec --label',
        'cores_per_node': '64',
        'max_mpi_tasks_per_node': '16',
        'cpus_per_task_flag': '--depth',
    }
    items.update(parallel_items)
    config = _get_config(items)

    monkeypatch.setenv('PBS_JOBID', '12345.server')
    monkeypatch.setattr(
        PbsSystem, '_get_node_count_from_qstat', lambda self: 2
    )
    monkeypatch.setattr(
        'mache.parallel.pbs.is_pals_launcher', lambda executable: is_pals
    )
    return PbsSystem(config)


def _get_single_node_system(monkeypatch, **parallel_items):
    items = {'parallel_executable': 'mpirun', 'cores_per_node': '8'}
    items.update(parallel_items)
    monkeypatch.setattr(
        'mache.parallel.single_node.shutil.which', lambda name: '/usr/bin/tsk'
    )
    return SingleNodeSystem(_get_config(items))


def _get_flag_value(args, flag):
    """Get the value of ``--flag=value`` or of ``flag value``."""
    for index, arg in enumerate(args):
        if arg == flag:
            return args[index + 1]
        if arg.startswith(f'{flag}='):
            return arg[len(flag) + 1 :]
    return None


# --- the placement description ---------------------------------------------


def test_placement_requires_cores():
    with pytest.raises(ValueError, match='must list a core'):
        ResourcePlacement(nodes=['nid001'], cores=[[]])


def test_placement_needs_one_core_set_per_node():
    with pytest.raises(ValueError, match='names 2 nodes but gives 1'):
        ResourcePlacement(nodes=['nid001', 'nid002'], cores=[[0, 1]])


def test_placement_rejects_a_flat_list_of_cores():
    """What a placement took before its cores were per node.

    mypy rejects the old shape too, which is the better of the two ways to
    find out.  This is for the caller who is not type checked, and it exists
    so that they get a message naming the change rather than one about
    iterating an int.
    """
    with pytest.raises(ValueError, match='must be a sequence'):
        ResourcePlacement(nodes=['nid001'], cores=[0, 1, 2])  # type: ignore[list-item]


def test_placement_rejects_duplicate_cores():
    with pytest.raises(ValueError, match='unique on each node'):
        ResourcePlacement(nodes=['nid001'], cores=[[0, 1, 1]])


def test_placement_allows_a_core_on_more_than_one_node():
    """Core numbers are node-local, so two nodes both having core 0 is the
    ordinary case rather than a mistake."""
    placement = ResourcePlacement(
        nodes=['nid001', 'nid002'], cores=[[0, 1], [0, 1]]
    )
    assert placement.total_cores == 4


def test_placement_defaults_to_no_gpus():
    placement = ResourcePlacement(nodes=['nid001'], cores=[[0, 1]])
    assert placement.gpus == 0
    assert placement.gpu_ids is None


def test_placement_gpu_ids_are_one_set_per_node():
    placement = ResourcePlacement(
        nodes=['x1', 'x2'],
        cores=[[0, 1], [0, 1]],
        gpus=3,
        gpu_ids=[[0, 1], [0]],
    )
    assert placement.gpu_ids == ((0, 1), (0,))
    with pytest.raises(ValueError, match='flat list'):
        ResourcePlacement(
            nodes=['x1', 'x2'], cores=[[0], [0]], gpus=2, gpu_ids=[0, 1]
        )
    with pytest.raises(ValueError, match='gives 1 gpu_ids sets'):
        ResourcePlacement(
            nodes=['x1', 'x2'], cores=[[0], [0]], gpus=1, gpu_ids=[[0]]
        )
    with pytest.raises(ValueError, match='lists 2 gpu_ids but asks for 4'):
        ResourcePlacement(
            nodes=['x1', 'x2'],
            cores=[[0], [0]],
            gpus=4,
            gpu_ids=[[0], [0]],
        )


def test_placement_gpu_ids_must_match_the_total():
    """A mismatch is a scheduler bug, caught here rather than hours later."""
    with pytest.raises(ValueError, match='lists 1 gpu_ids but asks for 2'):
        ResourcePlacement(nodes=['x1'], cores=[[0, 1]], gpus=2, gpu_ids=[0])


def test_placement_normalizes_sequences_to_tuples():
    placement = ResourcePlacement(
        nodes=['x1'], cores=[[5, 4]], gpus=1, gpu_ids=[3]
    )
    assert placement.nodes == ('x1',)
    # core order is preserved, since it is the order tasks are given cores in
    assert placement.cores == ((5, 4),)
    assert placement.gpu_ids == ((3,),)


# --- existing behavior is unchanged ----------------------------------------


def test_slurm_without_placement_is_unchanged(monkeypatch):
    system = _get_slurm_system(
        monkeypatch,
        MODERN_SLURM,
        cpu_bind='cores',
        placement='plane',
    )
    command = system.get_parallel_command(
        args=['./run.py'], ntasks=4, cpus_per_task=2
    )
    assert command == [
        'srun',
        '--label',
        '--kill-on-bad-exit',
        '-c',
        '2',
        '-N',
        '1',
        '-n',
        '4',
        '--cpu-bind=cores',
        '-m',
        'plane=16',
        './run.py',
    ]


def test_pbs_without_placement_is_unchanged(monkeypatch):
    system = _get_pbs_system(monkeypatch, cpu_bind='core')
    command = system.get_parallel_command(
        args=['./run.py'], ntasks=4, cpus_per_task=2
    )
    assert command == [
        'mpiexec',
        '--label',
        '-n',
        '4',
        '--ppn',
        '4',
        '--depth',
        '2',
        '--cpu-bind',
        'core',
        './run.py',
    ]


def test_single_node_without_placement_is_unchanged(monkeypatch):
    system = _get_single_node_system(monkeypatch)
    command = system.get_parallel_command(
        args=['./run.py'], ntasks=4, cpus_per_task=2
    )
    assert command == ['mpirun', '-n', '4', '-c', '2', './run.py']


# --- Slurm 20.11 and newer -------------------------------------------------


def test_modern_slurm_reports_scheduler_placement(monkeypatch):
    system = _get_slurm_system(monkeypatch, MODERN_SLURM)
    assert system.placement_support is PlacementSupport.SCHEDULER


def test_modern_slurm_places_on_one_node(monkeypatch):
    system = _get_slurm_system(monkeypatch, MODERN_SLURM)
    placement = ResourcePlacement(nodes=['nid001'], cores=[list(range(8))])
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert args == [
        '-c',
        '2',
        '-N',
        '1',
        '-n',
        '4',
        '-w',
        'nid001',
        '--exact',
        '--gres=none',
    ]


def test_modern_slurm_places_on_several_nodes(monkeypatch):
    system = _get_slurm_system(monkeypatch, MODERN_SLURM)
    # the same node-local cores on both nodes, which is the ordinary case and
    # is only expressible because the sets are per node
    placement = ResourcePlacement(
        nodes=['nid001', 'nid002'], cores=[list(range(4)), list(range(4))]
    )
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert args == [
        '-c',
        '2',
        '-n',
        '4',
        '-m',
        'arbitrary',
        '-w',
        'nid001,nid001,nid002,nid002',
        '--exact',
        '--gres=none',
    ]


def test_modern_slurm_names_each_tasks_node(monkeypatch):
    """Slurm fills nodes by what is free, so each task's node is named."""
    system = _get_slurm_system(monkeypatch, MODERN_SLURM)
    placement = ResourcePlacement(
        nodes=['nid001', 'nid002', 'nid003'],
        cores=[list(range(4)), list(range(4)), list(range(4))],
        gpus=7,
    )
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=7, placement=placement
    )
    # the same layout split_cores_by_node gives the cores: 3, 2 and 2
    assert _get_flag_value(args, '-w') == (
        'nid001,nid001,nid001,nid002,nid002,nid003,nid003'
    )
    assert _get_flag_value(args, '-m') == 'arbitrary'
    assert '-N' not in args
    assert '--gpus=7' in args


def test_modern_slurm_asks_for_a_gpu_total(monkeypatch):
    """A per-task count was measured not to confine a launch."""
    system = _get_slurm_system(monkeypatch, MODERN_SLURM)
    placement = ResourcePlacement(
        nodes=['nid001'], cores=[list(range(8))], gpus=2
    )
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=1, ntasks=4, placement=placement
    )
    assert '--gpus=2' in args
    assert '--gres=none' not in args
    assert not any(arg.startswith('--gpus-per-task') for arg in args)


def test_modern_slurm_makes_no_gpus_explicit(monkeypatch):
    """Saying nothing is read as claiming every GPU on the node."""
    system = _get_slurm_system(monkeypatch, MODERN_SLURM)
    placement = ResourcePlacement(nodes=['nid001'], cores=[list(range(8))])
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert '--gres=none' in args


def test_modern_slurm_keeps_a_binding_policy(monkeypatch):
    system = _get_slurm_system(monkeypatch, MODERN_SLURM, cpu_bind='cores')
    placement = ResourcePlacement(nodes=['nid001'], cores=[list(range(8))])
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert '--cpu-bind=cores' in args


def test_modern_slurm_drops_a_binding_that_names_cpus(monkeypatch):
    system = _get_slurm_system(
        monkeypatch, MODERN_SLURM, cpu_bind='list:0-7:8-15'
    )
    placement = ResourcePlacement(nodes=['nid001'], cores=[list(range(8))])
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert not any(arg.startswith('--cpu-bind') for arg in args)


def test_modern_slurm_drops_gpu_binding_when_no_gpus(monkeypatch):
    system = _get_slurm_system(monkeypatch, MODERN_SLURM, gpu_bind='closest')
    placement = ResourcePlacement(nodes=['nid001'], cores=[list(range(8))])
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert not any(arg.startswith('--gpu-bind') for arg in args)


def test_modern_slurm_keeps_gpu_binding_when_gpus_asked_for(monkeypatch):
    system = _get_slurm_system(monkeypatch, MODERN_SLURM, gpu_bind='closest')
    placement = ResourcePlacement(
        nodes=['nid001'], cores=[list(range(8))], gpus=2
    )
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert '--gpu-bind=closest' in args


def test_modern_slurm_drops_a_gpu_binding_of_none(monkeypatch):
    """A gpu_bind of `none` left three of four pm-gpu launches GPU-less."""
    system = _get_slurm_system(monkeypatch, MODERN_SLURM, gpu_bind='none')
    placement = ResourcePlacement(
        nodes=['nid001'], cores=[list(range(8))], gpus=2
    )
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert '--gpus=2' in args
    assert not any(arg.startswith('--gpu-bind') for arg in args)


def test_placement_supersedes_the_distribution(monkeypatch):
    system = _get_slurm_system(
        monkeypatch,
        MODERN_SLURM,
        distribution='block:cyclic',
        placement='plane',
    )
    placement = ResourcePlacement(nodes=['nid001'], cores=[list(range(8))])
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert '-m' not in args


# --- Slurm before 20.11 ----------------------------------------------------


def test_legacy_slurm_reports_cpu_binding(monkeypatch):
    system = _get_slurm_system(monkeypatch, LEGACY_SLURM)
    assert system.placement_support is PlacementSupport.CPU_BINDING


def test_legacy_slurm_places_with_an_explicit_mask(monkeypatch):
    system = _get_slurm_system(monkeypatch, LEGACY_SLURM, cpu_bind='cores')
    placement = ResourcePlacement(nodes=['chr-0493'], cores=[[0, 1, 2, 3]])
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=2, placement=placement
    )
    # the options that reserve resources do not exist before 20.11 and are an
    # error rather than a no-op there
    assert '--exact' not in args
    assert '--gres=none' not in args
    # one mask per task: cores 0-1 then cores 2-3
    assert args == [
        '-c',
        '2',
        '-N',
        '1',
        '-n',
        '2',
        '-w',
        'chr-0493',
        '--cpu-bind=mask_cpu:0x3,0xc',
    ]


def test_legacy_slurm_masks_non_contiguous_cores(monkeypatch):
    system = _get_slurm_system(monkeypatch, LEGACY_SLURM)
    placement = ResourcePlacement(nodes=['chr-0493'], cores=[[1, 65]])
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=2, placement=placement
    )
    expected = 'mask_cpu:0x2,0x20000000000000000'
    assert _get_flag_value(args, '--cpu-bind') == expected


def test_legacy_slurm_places_the_same_cores_on_two_nodes(monkeypatch):
    """The case a single flat set of unique cores could not express.

    Masks are node-local, so a launch spanning two nodes has to use the same
    core numbers on both.  Tasks fill the first node before the second,
    which is what Slurm's block distribution does with ``-N`` and ``-n``.
    """
    system = _get_slurm_system(monkeypatch, LEGACY_SLURM)
    placement = ResourcePlacement(
        nodes=['chr-0493', 'chr-0494'], cores=[[0, 1, 2, 3], [0, 1, 2, 3]]
    )
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert _get_flag_value(args, '-w') == 'chr-0493,chr-0494'
    assert _get_flag_value(args, '-N') == '2'
    # one node's worth of masks, which is what Slurm applies to every node.
    # Repeating them for the second node would say nothing extra: the list
    # starts again at its beginning on each node either way.
    expected = 'mask_cpu:0x3,0xc'
    assert _get_flag_value(args, '--cpu-bind') == expected


def test_legacy_slurm_refuses_different_cores_on_each_node(monkeypatch):
    """
    What Slurm cannot be told, and used to be told anyway.

    A mask list is applied to each node's tasks by their index on that node,
    starting again at the beginning for every node, so the second node here
    would run on cores 0 and 1 -- the first node's -- while the caller and
    every accounting built on the placement believed it was on 6 and 7.
    Nothing would fail.  Measured on Chrysalis before this refused.
    """
    system = _get_slurm_system(monkeypatch, LEGACY_SLURM)
    placement = ResourcePlacement(
        nodes=['chr-0493', 'chr-0494'], cores=[[0, 1], [6, 7]]
    )

    with pytest.raises(ValueError, match='same core numbers'):
        system._get_parallel_args(
            cpus_per_task=1, gpus_per_task=0, ntasks=4, placement=placement
        )


def test_legacy_slurm_allows_a_node_with_fewer_tasks(monkeypatch):
    """
    Uneven ranks are fine as long as the shorter node is a prefix.

    Three tasks over two nodes puts two on the first and one on the second,
    and the second takes the first mask of the same list, which is the one
    it would have been given anyway.
    """
    system = _get_slurm_system(monkeypatch, LEGACY_SLURM)
    placement = ResourcePlacement(
        nodes=['chr-0493', 'chr-0494'], cores=[[4, 5], [4, 5]]
    )
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=3, placement=placement
    )

    assert _get_flag_value(args, '--cpu-bind') == 'mask_cpu:0x10,0x20'


def test_legacy_slurm_refuses_to_place_gpus(monkeypatch):
    system = _get_slurm_system(monkeypatch, LEGACY_SLURM)
    placement = ResourcePlacement(
        nodes=['chr-0493'], cores=[[0, 1]], gpus=1, gpu_ids=[0]
    )
    with pytest.raises(ValueError, match='20.11 or newer'):
        system._get_parallel_args(
            cpus_per_task=1, gpus_per_task=0, ntasks=2, placement=placement
        )


# --- an unknown launcher ---------------------------------------------------


def test_slurm_of_unknown_version_reports_no_placement(monkeypatch):
    system = _get_slurm_system(monkeypatch, None)
    assert system.placement_support is PlacementSupport.NONE


def test_placement_on_an_unplaceable_machine_raises(monkeypatch):
    system = _get_slurm_system(monkeypatch, None)
    placement = ResourcePlacement(nodes=['nid001'], cores=[[0, 1]])
    with pytest.raises(ValueError, match='cannot place a launch'):
        system._get_parallel_args(
            cpus_per_task=1, gpus_per_task=0, ntasks=2, placement=placement
        )


def test_pbs_without_pals_reports_no_placement(monkeypatch):
    system = _get_pbs_system(
        monkeypatch, is_pals=False, parallel_executable='mpirun --tag-output'
    )
    assert system.placement_support is PlacementSupport.NONE


# --- PBS with PALS ---------------------------------------------------------


def test_pals_reports_cpu_binding(monkeypatch):
    system = _get_pbs_system(monkeypatch)
    assert system.placement_support is PlacementSupport.CPU_BINDING


def test_pals_names_hosts_and_cores(monkeypatch):
    system = _get_pbs_system(monkeypatch)
    placement = ResourcePlacement(
        nodes=['x4401c1s0b0n0'], cores=[[1, 2, 3, 4]]
    )
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=2, placement=placement
    )
    assert _get_flag_value(args, '--hosts') == 'x4401c1s0b0n0'
    assert _get_flag_value(args, '--cpu-bind') == 'list:1,2:3,4'


def test_pals_places_non_contiguous_cores(monkeypatch):
    """Aurora reserves core 0 and cores 49-52, so the set has gaps."""
    system = _get_pbs_system(monkeypatch)
    placement = ResourcePlacement(nodes=['x1'], cores=[[47, 48, 53, 54]])
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=2, placement=placement
    )
    assert _get_flag_value(args, '--cpu-bind') == 'list:47,48:53,54'


def test_pals_spreads_a_placed_launch_over_the_hosts_it_named(monkeypatch):
    """Each host's tasks take that host's cores, so they have to be spread.

    Without a placement PALS is asked to pack each host as full as the
    machine allows, which is what an unplaced launch wants.  A placed one
    cannot: its core sets say which cores a task gets on which host, so the
    tasks have to land on the hosts those sets belong to.

    The list carries one host's entries, not every task's.  PALS applies
    it to each host's tasks by their index on that host, starting again
    for every host, so entries past the first host's are never read.
    Measured on Aurora.
    """
    system = _get_pbs_system(monkeypatch)
    placement = ResourcePlacement(
        nodes=['x1', 'x2'], cores=[[1, 2, 3, 4], [1, 2, 3, 4]]
    )
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert _get_flag_value(args, '--hosts') == 'x1,x2'
    assert _get_flag_value(args, '--ppn') == '2'
    assert _get_flag_value(args, '--cpu-bind') == 'list:1,2:3,4'


def test_pals_refuses_different_cores_on_each_node(monkeypatch):
    """
    What PALS cannot be told, and used to be told anyway.

    Given ``list:1,2:3,4:61,62:63,64`` across two nodes, Aurora put the
    second node's ranks on 1,2 and 3,4 -- the first node's -- and every
    launch exited 0.  Slurm has refused this since it was measured on
    Chrysalis; PALS rendered it silently until it was measured on Aurora.
    """
    system = _get_pbs_system(monkeypatch)
    placement = ResourcePlacement(
        nodes=['x1', 'x2'], cores=[[1, 2, 3, 4], [61, 62, 63, 64]]
    )

    with pytest.raises(ValueError, match='same core numbers'):
        system._get_parallel_args(
            cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
        )


def test_pals_allows_a_node_with_fewer_tasks(monkeypatch):
    """
    A node with fewer tasks takes the front of the first node's list,
    which is what PALS applies to it anyway.
    """
    system = _get_pbs_system(monkeypatch)
    placement = ResourcePlacement(
        nodes=['x1', 'x2'], cores=[[1, 2, 3, 4], [1, 2]]
    )
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=3, placement=placement
    )
    assert _get_flag_value(args, '--cpu-bind') == 'list:1,2:3,4'


def test_pals_packs_an_unplaced_launch_as_before(monkeypatch):
    """An unplaced launch keeps filling each host as full as it may."""
    system = _get_pbs_system(monkeypatch)
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=None
    )
    assert _get_flag_value(args, '--ppn') == '4'


def _get_aurora_like_system(monkeypatch):
    return _get_pbs_system(
        monkeypatch,
        gpus_per_node='12',
        gpu_bind='list:0.0:0.1:1.0:1.1:2.0:2.1',
        gpu_visible_devices_var='ZE_AFFINITY_MASK',
    )


def test_pals_gives_each_task_its_own_gpus(monkeypatch):
    """
    One visible-devices value for the whole launch let every task see every
    GPU, and on Aurora they all took the first.
    """
    system = _get_aurora_like_system(monkeypatch)
    placement = ResourcePlacement(
        nodes=['x1'], cores=[[1, 2]], gpus=2, gpu_ids=[2, 3]
    )
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=2, placement=placement
    )
    assert _get_flag_value(args, '--gpu-bind') == 'list:1.0:1.1'
    assert '--env' not in args
    # PALS has no --env-remove, and rejects the whole command if given one
    assert not any(arg.startswith('--env-remove') for arg in args)


def test_pals_divides_gpus_between_a_nodes_tasks(monkeypatch):
    system = _get_aurora_like_system(monkeypatch)
    placement = ResourcePlacement(
        nodes=['x1'], cores=[[1, 2]], gpus=4, gpu_ids=[0, 1, 2, 3]
    )
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=2, placement=placement
    )
    assert _get_flag_value(args, '--gpu-bind') == 'list:0.0,0.1:1.0,1.1'


def test_pals_shares_gpus_between_more_tasks(monkeypatch):
    system = _get_aurora_like_system(monkeypatch)
    placement = ResourcePlacement(
        nodes=['x1'], cores=[[1, 2, 3, 4]], gpus=2, gpu_ids=[4, 5]
    )
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert _get_flag_value(args, '--gpu-bind') == 'list:2.0:2.0:2.1:2.1'


def test_pals_renders_one_nodes_gpus_for_a_launch_spanning_nodes(
    monkeypatch,
):
    """PALS restarts a list on every node, as it does the CPU list."""
    system = _get_aurora_like_system(monkeypatch)
    placement = ResourcePlacement(
        nodes=['x1', 'x2'],
        cores=[[1, 2, 3], [1, 2]],
        gpus=5,
        gpu_ids=[[0, 1, 2], [0, 1]],
    )
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=5, placement=placement
    )
    assert _get_flag_value(args, '--gpu-bind') == 'list:0.0:0.1:1.0'


def test_pals_refuses_different_gpus_on_different_nodes(monkeypatch):
    system = _get_aurora_like_system(monkeypatch)
    placement = ResourcePlacement(
        nodes=['x1', 'x2'],
        cores=[[1, 2], [1, 2]],
        gpus=4,
        gpu_ids=[[0, 1], [2, 3]],
    )
    with pytest.raises(ValueError, match='different GPU numbers'):
        system._get_parallel_args(
            cpus_per_task=1, gpus_per_task=0, ntasks=4, placement=placement
        )


def test_pals_names_gpus_as_the_machine_does(monkeypatch):
    system = _get_aurora_like_system(monkeypatch)
    assert system.get_gpu_device_names()[:3] == ['0.0', '0.1', '1.0']
    numbered = _get_pbs_system(monkeypatch, gpus_per_node='4')
    assert numbered.get_gpu_device_names() == ['0', '1', '2', '3']


def test_pals_sets_the_visible_devices_variable_on_every_node(monkeypatch):
    system = _get_pbs_system(
        monkeypatch,
        gpus_per_node='4',
        gpu_visible_devices_var='CUDA_VISIBLE_DEVICES',
    )
    placement = ResourcePlacement(
        nodes=['x1', 'x2'],
        cores=[[1, 2], [1, 2]],
        gpus=4,
        gpu_ids=[[2, 3], [2, 3]],
    )
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=4, placement=placement
    )
    assert _get_flag_value(args, '--env') == 'CUDA_VISIBLE_DEVICES=2,3'

    placement = ResourcePlacement(
        nodes=['x1', 'x2'],
        cores=[[1, 2], [1, 2]],
        gpus=4,
        gpu_ids=[[0, 1], [2, 3]],
    )
    with pytest.raises(ValueError, match='one value for the whole launch'):
        system._get_parallel_args(
            cpus_per_task=1, gpus_per_task=0, ntasks=4, placement=placement
        )


def test_pals_numbers_devices_from_zero_by_default(monkeypatch):
    system = _get_pbs_system(
        monkeypatch,
        gpus_per_node='4',
        gpu_visible_devices_var='CUDA_VISIBLE_DEVICES',
    )
    placement = ResourcePlacement(
        nodes=['x1'], cores=[[1, 2]], gpus=1, gpu_ids=[3]
    )
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=2, placement=placement
    )
    assert _get_flag_value(args, '--env') == 'CUDA_VISIBLE_DEVICES=3'


def test_pals_sets_no_visible_devices_without_gpus(monkeypatch):
    """An empty ZE_AFFINITY_MASK broke MPICH's GPU setup on Aurora."""
    system = _get_pbs_system(
        monkeypatch,
        gpus_per_node='4',
        gpu_visible_devices_var='CUDA_VISIBLE_DEVICES',
    )
    placement = ResourcePlacement(nodes=['x1'], cores=[[1, 2]])
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=2, placement=placement
    )
    assert '--env' not in args


def test_pals_refuses_to_choose_gpus(monkeypatch):
    """Only the caller knows about every concurrent launch."""
    system = _get_pbs_system(
        monkeypatch,
        gpus_per_node='4',
        gpu_visible_devices_var='CUDA_VISIBLE_DEVICES',
    )
    placement = ResourcePlacement(nodes=['x1'], cores=[[1, 2]], gpus=2)
    with pytest.raises(ValueError, match='must set gpu_ids'):
        system._get_parallel_args(
            cpus_per_task=1, gpus_per_task=0, ntasks=2, placement=placement
        )


def test_pals_rejects_a_gpu_the_node_does_not_have(monkeypatch):
    system = _get_pbs_system(
        monkeypatch,
        gpus_per_node='4',
        gpu_visible_devices_var='CUDA_VISIBLE_DEVICES',
    )
    placement = ResourcePlacement(
        nodes=['x1'], cores=[[1, 2]], gpus=1, gpu_ids=[7]
    )
    with pytest.raises(ValueError, match='asks for GPU 7'):
        system._get_parallel_args(
            cpus_per_task=1, gpus_per_task=0, ntasks=2, placement=placement
        )


def test_pals_renders_only_one_cpu_binding(monkeypatch):
    """The placement's core list replaces the machine's binding policy."""
    system = _get_pbs_system(monkeypatch, cpu_bind='cores')
    placement = ResourcePlacement(nodes=['x1'], cores=[[8, 9, 10, 11]])
    args = system._get_parallel_args(
        cpus_per_task=2, gpus_per_task=0, ntasks=2, placement=placement
    )
    assert args.count('--cpu-bind') == 1
    assert _get_flag_value(args, '--cpu-bind') == 'list:8,9:10,11'


def test_pals_drops_whole_node_binding_lists(monkeypatch):
    system = _get_pbs_system(
        monkeypatch,
        cpu_bind='list:1-8:9-16',
        mem_bind='list:0:0:1:1',
    )
    placement = ResourcePlacement(nodes=['x1'], cores=[[1, 2]])
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=2, placement=placement
    )
    assert _get_flag_value(args, '--cpu-bind') == 'list:1:2'
    assert '--mem-bind' not in args


# --- single node -----------------------------------------------------------


def test_single_node_reports_cpu_binding(monkeypatch):
    system = _get_single_node_system(monkeypatch)
    assert system.placement_support is PlacementSupport.CPU_BINDING


def test_single_node_without_taskset_reports_no_placement(monkeypatch):
    system = _get_single_node_system(monkeypatch)
    monkeypatch.setattr(
        'mache.parallel.single_node.shutil.which', lambda name: None
    )
    assert system.placement_support is PlacementSupport.NONE


def test_single_node_confines_a_launch_to_its_cores(monkeypatch):
    system = _get_single_node_system(monkeypatch)
    placement = ResourcePlacement(nodes=[], cores=[[2, 3, 4, 6]])
    command = system.get_parallel_command(
        args=['./run.py'], ntasks=2, cpus_per_task=2, placement=placement
    )
    assert command == [
        'taskset',
        '-c',
        '2-4,6',
        'mpirun',
        '-n',
        '2',
        '-c',
        '2',
        './run.py',
    ]


def test_single_node_rejects_several_nodes(monkeypatch):
    system = _get_single_node_system(monkeypatch)
    placement = ResourcePlacement(nodes=['a', 'b'], cores=[[0, 1], [0, 1]])
    with pytest.raises(ValueError, match='has only one'):
        system.get_parallel_command(
            args=['./run.py'], ntasks=2, placement=placement
        )


def test_single_node_refuses_to_place_gpus(monkeypatch):
    system = _get_single_node_system(monkeypatch)
    placement = ResourcePlacement(
        nodes=[], cores=[[0, 1]], gpus=1, gpu_ids=[0]
    )
    with pytest.raises(ValueError, match='no mechanism'):
        system.get_parallel_command(
            args=['./run.py'], ntasks=2, placement=placement
        )


# --- not enough cores ------------------------------------------------------


def test_a_node_short_of_cores_is_named(monkeypatch):
    """Which node is short is the whole of what makes the error useful."""
    system = _get_slurm_system(monkeypatch, MODERN_SLURM)
    placement = ResourcePlacement(
        nodes=['nid001', 'nid002'], cores=[[0, 1, 2, 3], [0]]
    )
    with pytest.raises(ValueError, match='node nid002 1 cores'):
        system._get_parallel_args(
            cpus_per_task=2, gpus_per_task=0, ntasks=4, placement=placement
        )


@pytest.mark.parametrize('system_name', ['slurm', 'pbs', 'single_node'])
def test_placement_needs_enough_cores(monkeypatch, system_name):
    system: ParallelSystem
    if system_name == 'slurm':
        system = _get_slurm_system(monkeypatch, MODERN_SLURM)
    elif system_name == 'pbs':
        system = _get_pbs_system(monkeypatch)
    else:
        system = _get_single_node_system(monkeypatch)

    placement = ResourcePlacement(nodes=[], cores=[[0, 1, 2]])
    with pytest.raises(ValueError, match='need 4'):
        system.get_parallel_command(
            args=['./run.py'],
            ntasks=2,
            cpus_per_task=2,
            placement=placement,
        )


def test_tasks_are_balanced_over_nodes_not_heaped_on_the_first():
    """
    The launchers balance; they do not fill each node and leave a remainder.

    800 tasks over 13 nodes is seven nodes of 62 and six of 61.  Filling in
    turn would say twelve nodes of 62 and one of 56, which asks a caller for
    62 cores on a node the launcher only puts 61 tasks on -- and refuses a
    placement that correctly provided 61.  Measured on Chrysalis.
    """
    nodes = [f'node{index}' for index in range(13)]
    cores = [tuple(range(62 if index < 7 else 61)) for index in range(13)]
    placement = ResourcePlacement(nodes=nodes, cores=cores)

    by_node = split_cores_by_node(placement, ntasks=800, cpus_per_task=1)

    assert [len(chunks) for chunks in by_node] == [62] * 7 + [61] * 6
    assert sum(len(chunks) for chunks in by_node) == 800


def test_an_even_split_is_unchanged():
    """The case that always worked, and hid the one above."""
    nodes = ['a', 'b', 'c', 'd']
    placement = ResourcePlacement(nodes=nodes, cores=[tuple(range(8))] * 4)

    by_node = split_cores_by_node(placement, ntasks=32, cpus_per_task=1)

    assert [len(chunks) for chunks in by_node] == [8, 8, 8, 8]
