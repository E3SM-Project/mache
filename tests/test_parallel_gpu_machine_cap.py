"""
On a machine with GPUs, max_mpi_tasks_per_node is one task per GPU and caps
only the launches that use GPUs.  A launch that uses none is held to the
node's cores, is given no binding that describes one task per GPU, and runs
with the machine's cpu_only_launch_env, which turns off GPU-aware MPI.
"""

from configparser import ConfigParser

import pytest

from mache.parallel import ResourcePlacement
from mache.parallel.pbs import PbsSystem
from mache.parallel.slurm import SlurmSystem

# Aurora's intelgpu bindings: one entry per GPU tile
AURORA_CPU_BIND = (
    'list:1-8:9-16:17-24:25-32:33-40:41-48:53-60:61-68:69-76:77-84:85-92:'
    '93-100'
)
AURORA_GPU_BIND = 'list:0.0:0.1:1.0:1.1:2.0:2.1:3.0:3.1:4.0:4.1:5.0:5.1'
AURORA_MEM_BIND = 'list:0:0:0:0:0:0:1:1:1:1:1:1'


def _get_config(parallel_items: dict[str, str]) -> ConfigParser:
    config = ConfigParser()
    config.add_section('build')
    config.set('build', 'compiler', 'gnu')
    config.add_section('parallel')
    for key, value in parallel_items.items():
        config.set('parallel', key, value)
    return config


def _get_frontier_like_system(monkeypatch, **parallel_items) -> SlurmSystem:
    items = {
        'parallel_executable': 'srun -l -K --threads-per-core=1',
        'cores_per_node': '56',
        'gpus_per_node': '8',
        'max_mpi_tasks_per_node': '8',
        'cpu_bind': 'threads',
        'gpu_bind': 'closest',
        'distribution': 'block:cyclic',
        'cpu_only_launch_env': 'MPICH_GPU_SUPPORT_ENABLED=0',
    }
    items.update(parallel_items)
    monkeypatch.setenv('SLURM_JOB_ID', '12345')
    monkeypatch.setattr(
        'mache.parallel.slurm._get_subprocess_int', lambda args: 2
    )
    monkeypatch.setattr(
        'mache.parallel.slurm.get_slurm_version', lambda: (25, 11)
    )
    return SlurmSystem(_get_config(items))


def _get_pm_gpu_like_system(monkeypatch) -> SlurmSystem:
    items = {
        'parallel_executable': 'srun --label',
        'cores_per_node': '64',
        'gpus_per_node': '4',
        'max_mpi_tasks_per_node': '4',
        'cpu_bind': 'cores',
        'gpu_bind': 'none',
        'placement': 'plane',
    }
    monkeypatch.setenv('SLURM_JOB_ID', '12345')
    monkeypatch.setattr(
        'mache.parallel.slurm._get_subprocess_int', lambda args: 2
    )
    return SlurmSystem(_get_config(items))


def _get_aurora_like_system(monkeypatch, **parallel_items) -> PbsSystem:
    items = {
        'parallel_executable': 'mpiexec --label',
        'cpus_per_task_flag': '--depth',
        'cores_per_node': '96',
        'gpus_per_node': '12',
        'max_mpi_tasks_per_node': '12',
        'cpu_bind': AURORA_CPU_BIND,
        'gpu_bind': AURORA_GPU_BIND,
        'mem_bind': AURORA_MEM_BIND,
        'gpu_visible_devices_var': 'ZE_AFFINITY_MASK',
        'cpu_only_launch_env': 'MPIR_CVAR_ENABLE_GPU=0',
    }
    items.update(parallel_items)
    monkeypatch.setenv('PBS_JOBID', '12345.server')
    monkeypatch.setattr(
        PbsSystem, '_get_node_count_from_qstat', lambda self: 2
    )
    monkeypatch.setattr(
        'mache.parallel.pbs.is_pals_launcher', lambda executable: True
    )
    return PbsSystem(_get_config(items))


def _two_node_placement(tasks_per_node, gpus=0):
    return ResourcePlacement(
        nodes=['n1', 'n2'],
        cores=[list(range(tasks_per_node)), list(range(tasks_per_node))],
        gpus=gpus,
    )


def _get_flag_value(args, flag):
    """Get the value of ``--flag=value`` or of ``flag value``."""
    for index, arg in enumerate(args):
        if arg == flag:
            return args[index + 1]
        if arg.startswith(f'{flag}='):
            return arg.split('=', 1)[1]
    return None


def test_slurm_cpu_only_launch_is_held_to_cores(monkeypatch):
    system = _get_frontier_like_system(monkeypatch)
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=64
    )
    assert _get_flag_value(args, '-N') == '2'
    assert _get_flag_value(args, '-n') == '64'


def test_slurm_cpu_only_launch_still_cannot_exceed_cores(monkeypatch):
    system = _get_frontier_like_system(monkeypatch)
    with pytest.raises(ValueError, match=r'exceeds the maximum.*\(56\)'):
        system._get_parallel_args(cpus_per_task=1, gpus_per_task=0, ntasks=120)


def test_slurm_gpu_launch_is_held_to_gpus(monkeypatch):
    system = _get_frontier_like_system(monkeypatch)
    with pytest.raises(ValueError, match=r'exceeds the maximum.*\(8\)'):
        system._get_parallel_args(cpus_per_task=1, gpus_per_task=1, ntasks=64)


def test_slurm_placed_cpu_only_launch_is_held_to_cores(monkeypatch):
    """The launch that failed for Polaris's topography remapping."""
    system = _get_frontier_like_system(monkeypatch)
    args = system._get_parallel_args(
        cpus_per_task=1,
        gpus_per_task=0,
        ntasks=64,
        placement=_two_node_placement(32),
    )
    assert _get_flag_value(args, '-n') == '64'
    assert '--gres=none' in args


def test_slurm_placed_gpu_launch_is_held_to_gpus(monkeypatch):
    system = _get_frontier_like_system(monkeypatch)
    with pytest.raises(ValueError, match=r'exceeds the maximum.*\(8\)'):
        system._get_parallel_args(
            cpus_per_task=1,
            gpus_per_task=0,
            ntasks=64,
            placement=_two_node_placement(32, gpus=16),
        )


def test_slurm_cpu_only_launch_drops_gpu_binding(monkeypatch):
    system = _get_frontier_like_system(monkeypatch)
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=64
    )
    assert '--cpu-bind=threads' in args
    assert not any(arg.startswith('--gpu-bind') for arg in args)


def test_slurm_gpu_launch_keeps_gpu_binding(monkeypatch):
    system = _get_frontier_like_system(monkeypatch)
    args = system._get_parallel_args(
        cpus_per_task=7, gpus_per_task=1, ntasks=16
    )
    assert '--cpu-bind=threads' in args
    assert '--gpu-bind=closest' in args


def test_slurm_cpu_only_launch_drops_per_gpu_cpu_list(monkeypatch):
    system = _get_frontier_like_system(
        monkeypatch, cpu_bind='map_cpu:1,9,17,25,33,41,49,57'
    )
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=64
    )
    assert not any(arg.startswith('--cpu-bind') for arg in args)


def test_slurm_legacy_plane_follows_the_launch_cap(monkeypatch):
    system = _get_pm_gpu_like_system(monkeypatch)
    cpu_args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=64
    )
    gpu_args = system._get_parallel_args(
        cpus_per_task=16, gpus_per_task=1, ntasks=8
    )
    assert _get_flag_value(cpu_args, '-m') == 'plane=64'
    assert _get_flag_value(gpu_args, '-m') == 'plane=4'


def test_slurm_machine_without_gpus_is_unchanged(monkeypatch):
    """max_mpi_tasks_per_node below the cores still caps a CPU machine."""
    system = _get_frontier_like_system(
        monkeypatch, gpus_per_node='0', max_mpi_tasks_per_node='8'
    )
    with pytest.raises(ValueError, match=r'exceeds the maximum.*\(8\)'):
        system._get_parallel_args(cpus_per_task=1, gpus_per_task=0, ntasks=64)


def test_slurm_hyperthreaded_cap_above_cores_is_kept(monkeypatch):
    system = _get_frontier_like_system(
        monkeypatch, max_mpi_tasks_per_node='112'
    )
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=200
    )
    assert _get_flag_value(args, '-n') == '200'


def test_pbs_cpu_only_launch_is_held_to_cores(monkeypatch):
    system = _get_aurora_like_system(monkeypatch)
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=64
    )
    assert _get_flag_value(args, '--ppn') == '64'


def test_pbs_cpu_only_launch_drops_per_gpu_bindings(monkeypatch):
    """Aurora's lists have 12 entries, for 12 tasks a node, one per tile."""
    system = _get_aurora_like_system(monkeypatch)
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=0, ntasks=64
    )
    assert '--cpu-bind' not in args
    assert '--gpu-bind' not in args
    assert '--mem-bind' not in args


def test_pbs_gpu_launch_keeps_per_gpu_bindings(monkeypatch):
    system = _get_aurora_like_system(monkeypatch)
    args = system._get_parallel_args(
        cpus_per_task=8, gpus_per_task=1, ntasks=24
    )
    assert _get_flag_value(args, '--ppn') == '12'
    assert _get_flag_value(args, '--cpu-bind') == AURORA_CPU_BIND
    assert _get_flag_value(args, '--gpu-bind') == AURORA_GPU_BIND
    assert _get_flag_value(args, '--mem-bind') == AURORA_MEM_BIND


def test_pbs_gpu_launch_is_held_to_gpus(monkeypatch):
    system = _get_aurora_like_system(monkeypatch)
    with pytest.raises(ValueError, match=r'exceeds the maximum.*\(12\)'):
        system._get_parallel_args(cpus_per_task=1, gpus_per_task=1, ntasks=64)


def test_pbs_placed_cpu_only_launch_is_held_to_cores(monkeypatch):
    system = _get_aurora_like_system(monkeypatch)
    args = system._get_parallel_args(
        cpus_per_task=1,
        gpus_per_task=0,
        ntasks=64,
        placement=_two_node_placement(32),
    )
    assert _get_flag_value(args, '--ppn') == '32'
    assert '--gpu-bind' not in args
    assert '--mem-bind' not in args


def _get_command(system, gpus_per_task, ntasks, placement=None):
    return system.get_parallel_command(
        args=['mbtempest', '--weights'],
        ntasks=ntasks,
        cpus_per_task=1,
        gpus_per_task=gpus_per_task,
        placement=placement,
    )


def test_slurm_cpu_only_launch_turns_off_gpu_aware_mpi(monkeypatch):
    """
    mbtempest aborted on Frontier with GPU support on and no GTL, and
    srun --export did not override the inherited setting.
    """
    system = _get_frontier_like_system(monkeypatch)
    for placement in (None, _two_node_placement(32)):
        command = _get_command(system, 0, 64, placement)
        assert command[-4:] == [
            'env',
            'MPICH_GPU_SUPPORT_ENABLED=0',
            'mbtempest',
            '--weights',
        ]
        assert not any(arg.startswith('--export') for arg in command)


def test_slurm_gpu_launch_keeps_gpu_aware_mpi(monkeypatch):
    system = _get_frontier_like_system(monkeypatch)
    command = _get_command(system, 1, 16)
    assert 'env' not in command
    assert command[-2:] == ['mbtempest', '--weights']


def test_slurm_machine_without_gpus_sets_no_launch_env(monkeypatch):
    system = _get_frontier_like_system(
        monkeypatch, gpus_per_node='0', max_mpi_tasks_per_node='56'
    )
    command = _get_command(system, 0, 64)
    assert 'env' not in command


def test_several_launch_settings_are_all_set(monkeypatch):
    system = _get_frontier_like_system(
        monkeypatch, cpu_only_launch_env='A=0, B=1'
    )
    command = _get_command(system, 0, 8)
    assert command[-5:] == ['env', 'A=0', 'B=1', 'mbtempest', '--weights']


def test_malformed_launch_env_raises(monkeypatch):
    system = _get_frontier_like_system(
        monkeypatch, cpu_only_launch_env='MPICH_GPU_SUPPORT_ENABLED'
    )
    with pytest.raises(ValueError, match='NAME=value'):
        _get_command(system, 0, 8)


def test_pbs_cpu_only_launch_turns_off_gpu_aware_mpi(monkeypatch):
    system = _get_aurora_like_system(monkeypatch)
    for placement in (None, _two_node_placement(32)):
        command = _get_command(system, 0, 64, placement)
        assert command[-4:] == [
            'env',
            'MPIR_CVAR_ENABLE_GPU=0',
            'mbtempest',
            '--weights',
        ]
        assert '--env' not in command


def test_pbs_gpu_launch_keeps_gpu_aware_mpi(monkeypatch):
    system = _get_aurora_like_system(monkeypatch)
    command = _get_command(system, 1, 24)
    assert 'MPIR_CVAR_ENABLE_GPU=0' not in command
