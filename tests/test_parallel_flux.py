from configparser import ConfigParser

import pytest

from mache import MachineInfo
from mache.parallel import PlacementSupport, get_parallel_system
from mache.parallel.flux import FluxSystem, expand_hostlist
from mache.parallel.login import LoginSystem


def _get_config(parallel_items: dict[str, str]) -> ConfigParser:
    config = ConfigParser()
    config.add_section('build')
    config.set('build', 'compiler', 'crayamd')
    config.add_section('parallel')
    config.set('parallel', 'system', 'flux')
    config.set('parallel', 'parallel_executable', 'flux run')
    config.set('parallel', 'login_cores', '4')
    for key, value in parallel_items.items():
        config.set('parallel', key, value)
    return config


def _get_system(monkeypatch, nodes: int = 2, **items) -> FluxSystem:
    parallel_items = {
        'cores_per_node': '84',
        'max_mpi_tasks_per_node': '84',
    }
    parallel_items.update(items)
    monkeypatch.setenv('FLUX_ENCLOSING_ID', 'f3oQqL9R6GJ3')
    monkeypatch.setattr(
        'mache.parallel.flux._get_subprocess_int', lambda args: nodes
    )
    return FluxSystem(_get_config(parallel_items))


@pytest.mark.parametrize(
    'hostlist, expected',
    [
        ('tuolumne1024', ['tuolumne1024']),
        ('tuolumne[1024,1046]', ['tuolumne1024', 'tuolumne1046']),
        (
            'tuolumne[1046-1048]',
            ['tuolumne1046', 'tuolumne1047', 'tuolumne1048'],
        ),
        ('node[08-10]', ['node08', 'node09', 'node10']),
        (
            'tuolumne[1012,1027-1028],rzadams7',
            ['tuolumne1012', 'tuolumne1027', 'tuolumne1028', 'rzadams7'],
        ),
        ('tuolumne[1024,1046]\n', ['tuolumne1024', 'tuolumne1046']),
    ],
)
def test_expand_hostlist(hostlist, expected):
    assert expand_hostlist(hostlist) == expected


def test_flux_requires_job_env_var(monkeypatch):
    monkeypatch.delenv('FLUX_ENCLOSING_ID', raising=False)
    config = _get_config({'cores_per_node': '84'})
    with pytest.raises(RuntimeError, match='FLUX_ENCLOSING_ID'):
        FluxSystem(config)


def test_flux_requires_cores_per_node(monkeypatch):
    monkeypatch.setenv('FLUX_ENCLOSING_ID', 'f3oQqL9R6GJ3')
    monkeypatch.setattr('mache.parallel.flux._get_subprocess_int', lambda a: 2)
    with pytest.raises(ValueError, match='cores_per_node'):
        FluxSystem(_get_config({}))


def test_flux_resources(monkeypatch):
    system = _get_system(
        monkeypatch,
        nodes=2,
        gpus_per_node='4',
        memory_per_node='500000',
    )
    assert system.nodes == 2
    assert system.cores_per_node == 84
    assert system.cores == 168
    assert system.gpus == 8
    assert system.memory == 1000000
    assert system.mpi_allowed
    assert system.placement_support is PlacementSupport.NONE


def test_flux_node_count_asks_instance_size(monkeypatch):
    calls = []

    def _fake(args):
        calls.append(args)
        return 3

    monkeypatch.setenv('FLUX_ENCLOSING_ID', 'f3oQqL9R6GJ3')
    monkeypatch.setattr('mache.parallel.flux._get_subprocess_int', _fake)
    system = FluxSystem(_get_config({'cores_per_node': '84'}))
    assert system.nodes == 3
    assert calls == [['flux', 'getattr', 'size']]


def test_flux_node_names(monkeypatch):
    system = _get_system(monkeypatch)
    monkeypatch.setattr(
        'mache.parallel.flux._get_subprocess_str',
        lambda args: 'tuolumne[1024,1046]',
    )
    assert system.node_names == ['tuolumne1024', 'tuolumne1046']


def test_flux_node_names_unavailable(monkeypatch):
    system = _get_system(monkeypatch)

    def _fail(args):
        raise OSError('flux not found')

    monkeypatch.setattr('mache.parallel.flux._get_subprocess_str', _fail)
    assert system.node_names is None


def test_flux_parallel_command(monkeypatch):
    system = _get_system(monkeypatch, nodes=2)
    command = system.get_parallel_command(
        ['python', 'run.py'], ntasks=8, cpus_per_task=10
    )
    assert command == [
        'flux',
        'run',
        '-N',
        '1',
        '-n',
        '8',
        '-c',
        '10',
        'python',
        'run.py',
    ]


def test_flux_parallel_command_spans_nodes_and_gpus(monkeypatch):
    system = _get_system(monkeypatch, nodes=2)
    args = system._get_parallel_args(
        cpus_per_task=1, gpus_per_task=1, ntasks=168
    )
    assert args == ['-N', '2', '-n', '168', '-c', '1', '-g', '1']


def test_flux_too_many_tasks(monkeypatch):
    system = _get_system(monkeypatch, nodes=1)
    with pytest.raises(ValueError, match='max_mpi_tasks_per_node'):
        system._get_parallel_args(cpus_per_task=1, gpus_per_task=0, ntasks=85)


def test_get_parallel_system_flux_and_login(monkeypatch):
    monkeypatch.setattr('mache.parallel.flux._get_subprocess_int', lambda a: 2)
    config = _get_config({'cores_per_node': '84'})

    monkeypatch.delenv('FLUX_ENCLOSING_ID', raising=False)
    assert isinstance(get_parallel_system(config), LoginSystem)

    monkeypatch.setenv('FLUX_ENCLOSING_ID', 'f3oQqL9R6GJ3')
    assert isinstance(get_parallel_system(config), FluxSystem)


def test_resolve_flux_options_tuo_defaults():
    config = MachineInfo(machine='tuo').config
    options = FluxSystem.resolve_flux_options(config, nodes=4)
    assert options.queue == 'pbatch'
    assert options.bank == 'e3smtest'
    assert options.gpus_per_node == '4'
    assert options.max_wallclock == '24:00:00'
    assert options.effective_nodes == 4
    assert options.honored


def test_resolve_flux_options_tuo_debug_queue():
    config = MachineInfo(machine='tuo').config
    options = FluxSystem.resolve_flux_options(
        config,
        nodes=2,
        queue='pdebug',
        desired_wall_time='00:30:00',
    )
    assert options.queue == 'pdebug'
    assert options.bank == 'e3smtest'
    assert options.max_wallclock == '01:00:00'
    assert options.wall_time == '00:30:00'
    assert options.honored


def test_resolve_flux_options_tuo_debug_queue_clamps_nodes():
    # as for Slurm QOS and PBS queues, a requested queue is kept and the
    # node count is reduced to what it allows
    config = MachineInfo(machine='tuo').config
    options = FluxSystem.resolve_flux_options(config, nodes=32, queue='pdebug')
    assert options.queue == 'pdebug'
    assert options.effective_nodes == 16


def test_resolve_flux_options_tuo_debug_queue_wall_time_too_long():
    config = MachineInfo(machine='tuo').config
    options = FluxSystem.resolve_flux_options(
        config, nodes=2, queue='pdebug', desired_wall_time='02:00:00'
    )
    assert options.queue == 'pbatch'
    assert not options.honored
    assert options.reason
