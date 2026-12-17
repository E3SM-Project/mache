import argparse
import configparser
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from mache.deploy import bootstrap as deploy_bootstrap
from mache.deploy import run as deploy_run
from mache.deploy.shared import SharedDeployArtifacts


def _make_pixi_executable(tmp_path: Path) -> str:
    pixi = tmp_path / 'bin' / 'pixi'
    pixi.parent.mkdir(parents=True, exist_ok=True)
    pixi.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    pixi.chmod(0o755)
    return str(pixi)


def _shared_load_script_pixi() -> dict[str, str]:
    return {'mode': 'shared', 'path': ''}


def _explicit_load_script_pixi(path: str) -> dict[str, str]:
    return {'mode': 'explicit', 'path': path}


def _path_load_script_pixi() -> dict[str, str]:
    return {'mode': 'path', 'path': ''}


def test_write_load_script_includes_machine_for_toolchain(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    pixi_exe = _make_pixi_executable(tmp_path)

    script_path = deploy_run._write_load_script(
        load_script_name='load_polaris',
        prefix=str(tmp_path / 'prefix'),
        login_env=None,
        pixi_exe=pixi_exe,
        branch_path=str(tmp_path),
        load_script_pixi_exe=_explicit_load_script_pixi(pixi_exe),
        software='polaris',
        software_version='1.0.0',
        runtime_version_cmd=None,
        machine='pm-gpu',
        compute_pixi_mpi='nompi',
        toolchain_compiler='oneapi/2024.2',
        toolchain_mpi='mpich@4.2',
        spack_library_view=None,
        spack_activation='',
    )

    assert script_path == 'load_polaris_pm-gpu_oneapi_2024.2_mpich_4.2.sh'
    assert Path(script_path).is_file()


def test_write_load_script_without_toolchain_keeps_default_name(
    tmp_path,
    monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    pixi_exe = _make_pixi_executable(tmp_path)

    script_path = deploy_run._write_load_script(
        load_script_name='load_polaris',
        prefix=str(tmp_path / 'prefix'),
        login_env=None,
        pixi_exe=pixi_exe,
        branch_path=str(tmp_path),
        load_script_pixi_exe=_explicit_load_script_pixi(pixi_exe),
        software='polaris',
        software_version='1.0.0',
        runtime_version_cmd=None,
        machine='chrysalis',
        compute_pixi_mpi='nompi',
        toolchain_compiler=None,
        toolchain_mpi=None,
        spack_library_view=None,
        spack_activation='',
    )

    assert script_path == 'load_polaris.sh'
    assert Path(script_path).is_file()


def test_get_pixi_executable_requires_explicit_argument():
    with pytest.raises(ValueError, match='must be passed explicitly'):
        deploy_run._get_pixi_executable(None)


def test_get_pixi_executable_expands_and_validates_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = tmp_path / 'home'
    pixi = home / 'bin' / 'pixi'
    pixi.parent.mkdir(parents=True)
    pixi.write_text('#!/bin/sh\n', encoding='utf-8')
    pixi.chmod(0o755)

    monkeypatch.setenv('HOME', str(home))

    assert deploy_run._get_pixi_executable('~/bin/pixi') == str(pixi)


def test_run_uses_valid_pixi_version_specifier_for_wildcard_mache_pin():
    assert deploy_run._format_pixi_version_specifier('3.0.2.*') == '3.0.2.*'


def test_run_uses_exact_pixi_version_specifier_for_exact_mache_pin():
    assert deploy_run._format_pixi_version_specifier('3.0.2') == '==3.0.2'


def test_write_load_script_uses_load_script_name(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pixi_exe = _make_pixi_executable(tmp_path)

    script_path = deploy_run._write_load_script(
        load_script_name='load_polaris_albany',
        prefix=str(tmp_path / 'prefix'),
        login_env=None,
        pixi_exe=pixi_exe,
        branch_path=str(tmp_path),
        load_script_pixi_exe=_explicit_load_script_pixi(pixi_exe),
        software='polaris',
        software_version='1.0.0',
        runtime_version_cmd=None,
        machine='pm-cpu',
        compute_pixi_mpi='nompi',
        toolchain_compiler='gnu',
        toolchain_mpi='mpich',
        spack_library_view=None,
        spack_activation='',
    )

    assert script_path == 'load_polaris_albany_pm-cpu_gnu_mpich.sh'
    assert Path(script_path).is_file()
    text = Path(script_path).read_text(encoding='utf-8')
    assert str(tmp_path / 'load_polaris_albany_pm-cpu_gnu_mpich.sh') in text


def test_resolve_load_script_name_defaults_to_software():
    name = deploy_run._resolve_load_script_name(
        config={'project': {'load_script_name': None}},
        runtime={},
        software='polaris',
    )
    assert name == 'load_polaris'


def test_resolve_load_script_name_from_config():
    name = deploy_run._resolve_load_script_name(
        config={'project': {'load_script_name': 'load_polaris_variant'}},
        runtime={},
        software='polaris',
    )
    assert name == 'load_polaris_variant'


def test_resolve_load_script_name_runtime_overrides_config():
    name = deploy_run._resolve_load_script_name(
        config={'project': {'load_script_name': 'load_polaris_variant'}},
        runtime={'project': {'load_script_name': 'load_polaris_albany'}},
        software='polaris',
    )
    assert name == 'load_polaris_albany'


@pytest.mark.parametrize(
    'bad_name', ['scripts/load_polaris', 'load_polaris.sh']
)
def test_resolve_load_script_name_rejects_paths_and_extension(bad_name):
    with pytest.raises(ValueError, match='Invalid load script name'):
        deploy_run._resolve_load_script_name(
            config={},
            runtime={'project': {'load_script_name': bad_name}},
            software='polaris',
        )


def test_resolve_load_script_branch_path_defaults_to_repo_root():
    branch_path = deploy_run._resolve_load_script_branch_path(
        config={'project': {}},
        runtime={},
        repo_root='/tmp/downstream',
    )

    assert branch_path == '/tmp/downstream'


def test_resolve_load_script_branch_path_runtime_none_disables_export():
    branch_path = deploy_run._resolve_load_script_branch_path(
        config={'project': {'branch_path': '/tmp/downstream'}},
        runtime={'project': {'branch_path': None}},
        repo_root='/tmp/repo',
    )

    assert branch_path is None


def test_resolve_load_script_pixi_exe_defaults_to_run_argument():
    resolved = deploy_run._resolve_load_script_pixi_exe(
        config={'pixi': {}},
        runtime={},
        pixi_exe='/tmp/pixi-from-run',
    )

    assert resolved == {
        'mode': 'explicit',
        'path': '/tmp/pixi-from-run',
    }


def test_resolve_load_script_pixi_exe_null_uses_path_mode():
    resolved = deploy_run._resolve_load_script_pixi_exe(
        config={'pixi': {'load_script_exe': None}},
        runtime={},
        pixi_exe='/tmp/pixi-from-run',
    )

    assert resolved == {'mode': 'path', 'path': ''}


def test_resolve_load_script_pixi_exe_shared_mode():
    resolved = deploy_run._resolve_load_script_pixi_exe(
        config={'pixi': {'load_script_exe': 'shared'}},
        runtime={},
        pixi_exe='/tmp/pixi-from-run',
    )

    assert resolved == {'mode': 'shared', 'path': ''}


def test_resolve_pixi_prefix_prefers_new_cli_flag():
    prefix = deploy_run._resolve_pixi_prefix(
        args=argparse.Namespace(pixi_path='/cli/pixi-path'),
        config={'pixi': {'prefix': '/config/prefix'}},
        runtime={'pixi': {'prefix': '/runtime/prefix'}},
    )

    assert prefix == '/cli/pixi-path'


def test_resolve_pixi_prefix_prefers_runtime_when_cli_missing():
    prefix = deploy_run._resolve_pixi_prefix(
        args=argparse.Namespace(pixi_path=None),
        config={'pixi': {'prefix': '/config/prefix'}},
        runtime={'pixi': {'prefix': '/runtime/prefix'}},
    )

    assert prefix == '/runtime/prefix'


def test_resolve_pixi_prefix_accepts_legacy_prefix_attribute():
    prefix = deploy_run._resolve_pixi_prefix(
        args=argparse.Namespace(prefix='/legacy/prefix'),
        config={'pixi': {'prefix': '/config/prefix'}},
        runtime={},
    )

    assert prefix == '/legacy/prefix'


def test_resolve_pixi_channels_prefers_runtime_override():
    channels = deploy_run._resolve_pixi_channels(
        pixi_cfg={'channels': ['conda-forge']},
        runtime={'pixi': {'channels': ['file:///tmp/local-channel']}},
    )

    assert channels == ['file:///tmp/local-channel']


def test_resolve_pixi_extra_dependencies_defaults_empty():
    extra_dependencies = deploy_run._resolve_pixi_extra_dependencies(
        pixi_cfg={},
        runtime={},
    )

    assert extra_dependencies == []


def test_resolve_pixi_extra_dependencies_prefers_runtime_override():
    extra_dependencies = deploy_run._resolve_pixi_extra_dependencies(
        pixi_cfg={'extra_dependencies': ['foo = "*"']},
        runtime={'pixi': {'extra_dependencies': ['bar = "*"']}},
    )

    assert extra_dependencies == ['bar = "*"']


def test_resolve_pixi_omit_dependencies_defaults_empty():
    omit_dependencies = deploy_run._resolve_pixi_omit_dependencies(
        pixi_cfg={},
        runtime={},
    )

    assert omit_dependencies == []


def test_resolve_pixi_omit_dependencies_prefers_runtime_override():
    omit_dependencies = deploy_run._resolve_pixi_omit_dependencies(
        pixi_cfg={'omit_dependencies': ['git']},
        runtime={'pixi': {'omit_dependencies': ['git', 'ncview']}},
    )

    assert omit_dependencies == ['git', 'ncview']


def test_get_mpi_settings_allows_missing_mpi():
    mpi, mpi_prefix = deploy_run._get_mpi_settings(pixi_cfg={})

    assert mpi is None
    assert mpi_prefix is None


def test_get_mpi_settings_allows_null_mpi():
    mpi, mpi_prefix = deploy_run._get_mpi_settings(pixi_cfg={'mpi': None})

    assert mpi is None
    assert mpi_prefix is None


def test_resolve_pixi_mpi_runtime_override_can_disable_mpi():
    mpi, mpi_prefix = deploy_run._resolve_pixi_mpi(
        pixi_cfg={'mpi': 'openmpi'},
        runtime={'pixi': {'mpi': None}},
    )

    assert mpi is None
    assert mpi_prefix is None


def test_resolve_login_pixi_env_uses_distinct_login_prefix():
    login_env = deploy_run._resolve_login_pixi_env(
        prefix='/tmp/compute-env',
        pixi_cfg={'login_mpi': 'nompi'},
        runtime={},
        compute_mpi='hpc',
    )

    assert login_env == {
        'prefix': '/tmp/compute-env_login',
        'mpi': 'nompi',
        'mpi_prefix': 'nompi',
    }


def test_resolve_login_pixi_env_runtime_can_disable_login_env():
    login_env = deploy_run._resolve_login_pixi_env(
        prefix='/tmp/compute-env',
        pixi_cfg={'login_mpi': 'nompi'},
        runtime={'pixi': {'login_mpi': None}},
        compute_mpi='openmpi',
    )

    assert login_env is None


def test_write_load_script_includes_login_env_metadata(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pixi_exe = _make_pixi_executable(tmp_path)

    script_path = deploy_run._write_load_script(
        load_script_name='load_polaris',
        prefix=str(tmp_path / 'compute'),
        login_env={
            'prefix': str(tmp_path / 'login'),
            'mpi': 'nompi',
            'mpi_prefix': 'nompi',
        },
        pixi_exe=pixi_exe,
        branch_path=str(tmp_path),
        load_script_pixi_exe=_explicit_load_script_pixi(pixi_exe),
        software='e3sm-unified',
        software_version='1.0.0',
        runtime_version_cmd=None,
        machine='pm-cpu',
        compute_pixi_mpi='hpc',
        toolchain_compiler='gnu',
        toolchain_mpi='mpich',
        spack_library_view=None,
        spack_activation='echo spack',
    )

    script_text = Path(script_path).read_text(encoding='utf-8')
    assert 'MACHE_DEPLOY_LOGIN_PIXI_TOML' in script_text
    assert '_mache_deploy_is_compute_node' in script_text
    assert 'MACHE_DEPLOY_ACTIVE_ENV_KIND' in script_text
    assert (
        'echo "loading ${MACHE_DEPLOY_ACTIVE_ENV_KIND} pixi env..."'
        in script_text
    )
    assert (
        'if [[ "${MACHE_DEPLOY_ACTIVE_ENV_KIND}" == "compute" ]]; then'
        in script_text
    )


def test_write_load_script_stages_shared_assets_and_omits_branch_when_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo_root = tmp_path / 'repo'
    deploy_dir = repo_root / 'deploy'
    deploy_dir.mkdir(parents=True)
    (deploy_dir / 'load.sh').write_text(
        'export FROM_STAGED_SNIPPET=1\n',
        encoding='utf-8',
    )

    source_pixi = repo_root / 'pixi-source'
    source_pixi.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    source_pixi.chmod(0o755)

    monkeypatch.chdir(repo_root)

    compute_prefix = tmp_path / 'compute'
    login_prefix = tmp_path / 'login'
    script_path = deploy_run._write_load_script(
        load_script_name='load_polaris',
        prefix=str(compute_prefix),
        login_env={
            'prefix': str(login_prefix),
            'mpi': 'nompi',
            'mpi_prefix': 'nompi',
        },
        pixi_exe=str(source_pixi),
        branch_path=None,
        load_script_pixi_exe=_shared_load_script_pixi(),
        software='e3sm-unified',
        software_version='1.0.0',
        runtime_version_cmd=None,
        machine='pm-cpu',
        compute_pixi_mpi='hpc',
        toolchain_compiler='gnu',
        toolchain_mpi='mpich',
        spack_library_view=None,
        spack_activation='',
    )

    compute_staged_pixi = compute_prefix / 'bin' / 'pixi'
    login_staged_pixi = login_prefix / 'bin' / 'pixi'
    compute_staged_load = (
        compute_prefix / 'share' / 'mache' / 'deploy' / 'load.sh'
    )
    login_staged_load = login_prefix / 'share' / 'mache' / 'deploy' / 'load.sh'

    assert (
        compute_staged_pixi.read_text(encoding='utf-8')
        == '#!/bin/sh\nexit 0\n'
    )
    assert (
        login_staged_pixi.read_text(encoding='utf-8') == '#!/bin/sh\nexit 0\n'
    )
    assert (
        compute_staged_load.read_text(encoding='utf-8')
        == 'export FROM_STAGED_SNIPPET=1\n'
    )
    assert (
        login_staged_load.read_text(encoding='utf-8')
        == 'export FROM_STAGED_SNIPPET=1\n'
    )

    script_text = Path(script_path).read_text(encoding='utf-8')
    assert str(source_pixi) not in script_text
    assert str(deploy_dir / 'load.sh') not in script_text
    assert str(compute_staged_pixi) in script_text
    assert str(login_staged_pixi) in script_text
    assert str(compute_staged_load) in script_text
    assert str(login_staged_load) in script_text
    assert 'export PIXI="${MACHE_DEPLOY_ACTIVE_PIXI_EXE}"' in script_text
    assert (
        'export MACHE_DEPLOY_TARGET_LOAD_SNIPPET='
        '"${MACHE_DEPLOY_ACTIVE_TARGET_LOAD_SNIPPET}"' in script_text
    )
    assert 'E3SM_UNIFIED_BRANCH' not in script_text


def test_write_load_script_exports_branch_when_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.chdir(tmp_path)
    pixi_exe = _make_pixi_executable(tmp_path)

    script_path = deploy_run._write_load_script(
        load_script_name='load_polaris',
        prefix=str(tmp_path / 'compute'),
        login_env=None,
        pixi_exe=pixi_exe,
        branch_path='/shared/downstream/source',
        load_script_pixi_exe=_explicit_load_script_pixi('/shared/tools/pixi'),
        software='polaris',
        software_version='1.0.0',
        runtime_version_cmd=None,
        machine=None,
        compute_pixi_mpi='nompi',
        toolchain_compiler=None,
        toolchain_mpi=None,
        spack_library_view=None,
        spack_activation='',
    )

    script_text = Path(script_path).read_text(encoding='utf-8')
    assert 'export POLARIS_BRANCH="/shared/downstream/source"' in script_text
    assert (
        'export MACHE_DEPLOY_COMPUTE_PIXI_EXE="/shared/tools/pixi"'
        in script_text
    )


def test_write_load_script_uses_user_pixi_when_configured_for_path_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.chdir(tmp_path)
    pixi_exe = _make_pixi_executable(tmp_path)

    script_path = deploy_run._write_load_script(
        load_script_name='load_polaris',
        prefix=str(tmp_path / 'compute'),
        login_env=None,
        pixi_exe=pixi_exe,
        branch_path=str(tmp_path),
        load_script_pixi_exe=_path_load_script_pixi(),
        software='compass',
        software_version='1.0.0',
        runtime_version_cmd=None,
        machine=None,
        compute_pixi_mpi='nompi',
        toolchain_compiler=None,
        toolchain_mpi=None,
        spack_library_view=None,
        spack_activation='',
    )

    script_text = Path(script_path).read_text(encoding='utf-8')
    assert 'export MACHE_DEPLOY_COMPUTE_PIXI_EXE=""' in script_text
    assert (
        'if [[ -z "${MACHE_DEPLOY_ACTIVE_PIXI_EXE:-}" ]]; then' in script_text
    )
    assert 'command -v pixi' in script_text
    assert 'Set PIXI to a pixi executable path' in script_text
    assert '"${PIXI}" shell-hook --as-is -s bash -m' in script_text
    assert '"${PIXI}" run --as-is -m' in script_text


def test_load_script_fails_before_calling_pixi_when_env_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.chdir(tmp_path)

    marker = tmp_path / 'pixi-called.txt'
    pixi_exe = tmp_path / 'bin' / 'pixi'
    pixi_exe.parent.mkdir(parents=True, exist_ok=True)
    pixi_exe.write_text(
        f'#!/bin/sh\nprintf called > {marker}\nexit 99\n',
        encoding='utf-8',
    )
    pixi_exe.chmod(0o755)

    compute_prefix = tmp_path / 'compute'
    compute_prefix.mkdir()

    script_path = deploy_run._write_load_script(
        load_script_name='load_polaris',
        prefix=str(compute_prefix),
        login_env=None,
        pixi_exe=str(pixi_exe),
        branch_path=str(tmp_path),
        load_script_pixi_exe=_explicit_load_script_pixi(str(pixi_exe)),
        software='e3sm-unified',
        software_version='1.0.0',
        runtime_version_cmd=None,
        machine=None,
        compute_pixi_mpi='nompi',
        toolchain_compiler=None,
        toolchain_mpi=None,
        spack_library_view=None,
        spack_activation='',
    )

    result = subprocess.run(
        ['bash', '-lc', f'source {script_path!s}'],
        text=True,
        capture_output=True,
    )

    assert result.returncode == 1
    assert 'deployed pixi environment not found' in result.stderr
    assert str(compute_prefix / '.pixi' / 'envs' / 'default') in result.stderr
    assert not marker.exists()


def test_write_load_script_without_login_env_skips_compute_detection(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    pixi_exe = _make_pixi_executable(tmp_path)

    script_path = deploy_run._write_load_script(
        load_script_name='load_polaris',
        prefix=str(tmp_path / 'compute'),
        login_env=None,
        pixi_exe=pixi_exe,
        branch_path=str(tmp_path),
        load_script_pixi_exe=_explicit_load_script_pixi(pixi_exe),
        software='e3sm-unified',
        software_version='1.0.0',
        runtime_version_cmd=None,
        machine=None,
        compute_pixi_mpi='mpich',
        toolchain_compiler=None,
        toolchain_mpi=None,
        spack_library_view=None,
        spack_activation='',
    )

    script_text = Path(script_path).read_text(encoding='utf-8')
    assert '_mache_deploy_is_compute_node' not in script_text
    assert 'MACHE_DEPLOY_ACTIVE_ENV_KIND="compute"' in script_text
    # With only one environment, the message should not call it "compute"
    assert 'echo "loading pixi env..."' in script_text
    assert 'loading ${MACHE_DEPLOY_ACTIVE_ENV_KIND}' not in script_text


def test_write_load_script_omits_optional_exports_when_values_are_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.chdir(tmp_path)
    pixi_exe = _make_pixi_executable(tmp_path)

    script_path = deploy_run._write_load_script(
        load_script_name='load_polaris',
        prefix=str(tmp_path / 'compute'),
        login_env=None,
        pixi_exe=pixi_exe,
        branch_path=None,
        load_script_pixi_exe=_path_load_script_pixi(),
        software='e3sm-unified',
        software_version='1.0.0',
        runtime_version_cmd=None,
        machine=None,
        compute_pixi_mpi='nompi',
        toolchain_compiler=None,
        toolchain_mpi=None,
        spack_library_view=None,
        spack_activation='',
    )

    script_text = Path(script_path).read_text(encoding='utf-8')
    assert 'export MACHE_DEPLOY_RUNTIME_VERSION_CMD=' not in script_text
    assert 'export MACHE_DEPLOY_LOGIN_PIXI_TOML=' not in script_text
    assert 'export MACHE_DEPLOY_TOOLCHAIN_COMPILER=' not in script_text
    assert 'export MACHE_DEPLOY_SPACK_LIBRARY_VIEW=' not in script_text
    assert 'export E3SM_UNIFIED_MACHINE=' not in script_text
    assert 'export E3SM_UNIFIED_COMPILER=' not in script_text
    assert 'export E3SM_UNIFIED_MPI=' not in script_text
    assert 'E3SM_UNIFIED_LOAD_SCRIPT' in script_text


def test_copy_mache_pixi_toml_writes_slim_bootstrap_manifest(tmp_path: Path):
    source_repo = tmp_path / 'source'
    source_repo.mkdir()
    (source_repo / 'pixi.toml').write_text(
        '[workspace]\n'
        'name = "mache-dev"\n'
        'channels = ["conda-forge", "custom"]\n'
        'platforms = ["linux-64", "osx-64"]\n'
        '\n'
        '[dependencies]\n'
        'python = ">=3.11,<3.15"\n'
        'jinja2 = ">=2.9"\n'
        'pyyaml = "*"\n'
        'rsync = "*"\n'
        'setuptools = ">=60"\n'
        'wheel = "*"\n'
        'rattler-build = "*"\n'
        'pytest = "*"\n',
        encoding='utf-8',
    )

    dest = tmp_path / 'bootstrap.toml'
    deploy_bootstrap._copy_mache_pixi_toml(
        dest_pixi_toml=dest,
        source_repo_dir=source_repo,
        python_version='3.14',
    )

    copied = dest.read_text(encoding='utf-8')
    assert 'name = "mache-bootstrap-local"' in copied
    assert 'channels = ["conda-forge", "custom"]' in copied
    assert f'platforms = ["{deploy_bootstrap._get_pixi_platform()}"]' in copied
    assert 'python = "3.14.*"' in copied
    assert 'jinja2 = ">=2.9"' in copied
    assert 'pyyaml = "*"' in copied
    assert 'pip = "*"' in copied
    assert 'setuptools = ">=60"' in copied
    assert 'wheel = "*"' in copied
    assert 'pytest = "*"' in copied
    assert '[environments]' not in copied


def test_copy_mache_pixi_toml_ignores_feature_only_dependencies(
    tmp_path: Path,
):
    source_repo = tmp_path / 'source'
    source_repo.mkdir()
    (source_repo / 'pixi.toml').write_text(
        '[workspace]\n'
        'name = "mache-dev"\n'
        'channels = ["conda-forge"]\n'
        '\n'
        '[dependencies]\n'
        'requests = "*"\n'
        '\n'
        '[feature.py314.dependencies]\n'
        'python = "3.14.*"\n'
        'special-ci-only = "*"\n',
        encoding='utf-8',
    )

    dest = tmp_path / 'bootstrap.toml'
    deploy_bootstrap._copy_mache_pixi_toml(
        dest_pixi_toml=dest,
        source_repo_dir=source_repo,
        python_version='3.14',
    )

    copied = dest.read_text(encoding='utf-8')
    assert 'requests = "*"' in copied
    assert 'special-ci-only = "*"' not in copied
    assert copied.count('setuptools = ">=60"') == 1
    assert copied.count('wheel = "*"') == 1


def test_copy_local_mache_source_snapshot_ignores_untracked_files(
    tmp_path: Path,
):
    source_repo = tmp_path / 'source'
    source_repo.mkdir()
    (source_repo / 'tracked.txt').write_text('tracked\n', encoding='utf-8')
    (source_repo / 'ignored.txt').write_text('ignored\n', encoding='utf-8')

    deploy_bootstrap.subprocess.run(
        ['git', 'init'],
        cwd=source_repo,
        check=True,
        capture_output=True,
        text=True,
    )
    deploy_bootstrap.subprocess.run(
        ['git', 'config', 'user.email', 'test@example.com'],
        cwd=source_repo,
        check=True,
        capture_output=True,
        text=True,
    )
    deploy_bootstrap.subprocess.run(
        ['git', 'config', 'user.name', 'Test User'],
        cwd=source_repo,
        check=True,
        capture_output=True,
        text=True,
    )
    deploy_bootstrap.subprocess.run(
        ['git', 'add', 'tracked.txt'],
        cwd=source_repo,
        check=True,
        capture_output=True,
        text=True,
    )
    deploy_bootstrap.subprocess.run(
        ['git', 'commit', '-m', 'init'],
        cwd=source_repo,
        check=True,
        capture_output=True,
        text=True,
    )

    dest_repo = tmp_path / 'dest'
    deploy_bootstrap._copy_local_mache_source_snapshot(
        source_repo=source_repo,
        repo_dir=dest_repo,
    )

    assert (dest_repo / 'tracked.txt').read_text(
        encoding='utf-8'
    ) == 'tracked\n'
    assert not (dest_repo / 'ignored.txt').exists()


def test_resolve_toolchain_pairs_ignores_machine_config_without_machine():
    machine_config = configparser.ConfigParser()
    machine_config.add_section('deploy')
    machine_config.set('deploy', 'compiler', 'gnu')
    machine_config.set('deploy', 'mpi_gnu', 'mpich')

    pairs = deploy_run._resolve_toolchain_pairs(
        config={},
        runtime={},
        machine=None,
        machine_config=machine_config,
        args=argparse.Namespace(compiler=None, mpi=None),
        quiet=True,
    )

    assert pairs == []


def test_resolve_toolchain_pairs_uses_machine_config_with_machine():
    machine_config = configparser.ConfigParser()
    machine_config.add_section('deploy')
    machine_config.set('deploy', 'compiler', 'gnu')
    machine_config.set('deploy', 'mpi_gnu', 'mpich')

    pairs = deploy_run._resolve_toolchain_pairs(
        config={},
        runtime={},
        machine='anvil',
        machine_config=machine_config,
        args=argparse.Namespace(compiler=None, mpi=None),
        quiet=True,
    )

    assert pairs == [('gnu', 'mpich')]


def test_resolve_toolchain_pairs_error_names_missing_compiler():
    machine_config = configparser.ConfigParser()
    machine_config.add_section('deploy')
    machine_config.set('deploy', 'mpi_gnu', 'mpich')
    machine_config.set('deploy', 'mpi_intel', 'impi')

    with pytest.raises(ValueError) as excinfo:
        deploy_run._resolve_toolchain_pairs(
            config={},
            runtime={},
            machine='anvil',
            machine_config=machine_config,
            args=argparse.Namespace(
                compiler=['gnu', 'intel', 'oneapi-typo'], mpi=None
            ),
            quiet=True,
        )

    message = str(excinfo.value)
    assert "'gnu', 'intel', 'oneapi-typo'" in message
    assert 'oneapi-typo' in message
    assert '[deploy] mpi_oneapi_typo' in message
    assert "Machine: 'anvil'." in message


@pytest.mark.parametrize(
    ('shared_base_path', 'attach_environments'),
    [(None, False), ('/tmp', True)],
)
def test_run_deploy_runs_post_publish_after_publish_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shared_base_path: str | None,
    attach_environments: bool,
):
    monkeypatch.chdir(tmp_path)

    events: list[str] = []

    class _FakeHookRegistry:
        def run_hook(self, stage, _ctx):
            events.append(stage)

    logger = deploy_run.logging.getLogger('test-run-deploy-hook-order')
    logger.handlers = [deploy_run.logging.NullHandler()]
    logger.propagate = False

    monkeypatch.setattr(deploy_run, 'check_location', lambda: None)
    monkeypatch.setattr(
        deploy_run,
        '_read_pins',
        lambda _path: configparser.ConfigParser(),
    )
    monkeypatch.setattr(
        deploy_run,
        'get_conda_platform_and_system',
        lambda: ('linux-64', 'linux'),
    )
    monkeypatch.setattr(
        deploy_run,
        '_render_config_yaml',
        lambda _path, _replacements: {
            'project': {'software': 'demo'},
            'pixi': {
                'install_dev_software': False,
            },
            'spack': {'deploy': False, 'supported': False},
            'jigsaw': {'enabled': False},
            'shared': {'base_path': shared_base_path},
        },
    )
    monkeypatch.setattr(
        deploy_run,
        '_get_machine_and_config',
        lambda **_kwargs: (None, configparser.ConfigParser()),
    )
    monkeypatch.setattr(
        deploy_run,
        '_get_deploy_logger',
        lambda **_kwargs: logger,
    )
    monkeypatch.setattr(deploy_run, '_is_deploy_enabled', lambda _config: True)
    monkeypatch.setattr(
        deploy_run,
        'load_hooks',
        lambda **_kwargs: _FakeHookRegistry(),
    )
    monkeypatch.setattr(
        deploy_run, '_get_pixi_executable', lambda _pixi: '/tmp/pixi'
    )
    monkeypatch.setattr(
        deploy_run, '_resolve_pixi_prefix', lambda **_kwargs: '/tmp/prefix'
    )
    monkeypatch.setattr(
        deploy_run, '_resolve_toolchain_pairs', lambda **_kwargs: []
    )
    monkeypatch.setattr(
        deploy_run, '_resolve_software_version', lambda **_kwargs: '1.0.0'
    )
    monkeypatch.setattr(
        deploy_run, '_resolve_runtime_version_cmd', lambda **_kwargs: None
    )
    monkeypatch.setattr(
        deploy_run,
        '_resolve_load_script_branch_path',
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        deploy_run,
        '_resolve_load_script_pixi_exe',
        lambda **_kwargs: {'mode': 'path', 'path': ''},
    )
    monkeypatch.setattr(
        deploy_run, '_resolve_pixi_mpi', lambda **_kwargs: (None, None)
    )
    monkeypatch.setattr(
        deploy_run, '_resolve_login_pixi_env', lambda **_kwargs: None
    )
    monkeypatch.setattr(
        deploy_run, '_resolve_pixi_python_version', lambda **_kwargs: '3.12'
    )
    monkeypatch.setattr(
        deploy_run, '_resolve_pixi_channels', lambda **_kwargs: ['conda-forge']
    )
    monkeypatch.setattr(
        deploy_run,
        '_resolve_pixi_extra_dependencies',
        lambda **_kwargs: [],
    )
    monkeypatch.setattr(
        deploy_run,
        '_resolve_pixi_omit_dependencies',
        lambda **_kwargs: [],
    )
    restored_paths = []

    def _fake_restore_owner_write(paths):
        events.append('restore_owner_write')
        restored_paths.extend(paths)

    monkeypatch.setattr(
        deploy_run, 'restore_owner_write', _fake_restore_owner_write
    )
    deploy_pixi_kwargs = []

    def _fake_deploy_target_pixi_env(**kwargs):
        events.append('deploy_pixi')
        deploy_pixi_kwargs.append(kwargs)

    monkeypatch.setattr(
        deploy_run, '_deploy_target_pixi_env', _fake_deploy_target_pixi_env
    )
    monkeypatch.setattr(
        deploy_run, '_maybe_deploy_jigsaw', lambda **_kwargs: None
    )
    monkeypatch.setattr(
        deploy_run, 'get_effective_spack_config', lambda **_kwargs: {}
    )
    monkeypatch.setattr(
        deploy_run, 'spack_should_deploy_for_run', lambda **_kwargs: False
    )
    monkeypatch.setattr(
        deploy_run, 'spack_disabled_for_run', lambda **_kwargs: False
    )
    monkeypatch.setattr(
        deploy_run, 'load_existing_spack_envs', lambda **_kwargs: []
    )
    monkeypatch.setattr(
        deploy_run,
        'load_existing_spack_software_env',
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        deploy_run,
        '_write_load_scripts',
        lambda **_kwargs: ['load_demo.sh'],
    )

    def _fake_create_shared_deploy_artifacts(**_kwargs):
        events.append('create_shared')
        return SharedDeployArtifacts(managed_dirs=[], managed_files=[])

    def _fake_apply_deploy_permissions(**_kwargs):
        events.append('apply_permissions')

    monkeypatch.setattr(
        deploy_run,
        'create_shared_deploy_artifacts',
        _fake_create_shared_deploy_artifacts,
    )
    monkeypatch.setattr(
        deploy_run,
        '_resolve_deploy_permissions',
        lambda **_kwargs: ('deployers', True, False),
    )
    monkeypatch.setattr(
        deploy_run,
        '_apply_deploy_permissions',
        _fake_apply_deploy_permissions,
    )

    deploy_run.run_deploy(
        argparse.Namespace(
            quiet=True,
            pixi='/tmp/pixi',
            mache_version='1.0.0',
            mache_fork=None,
            mache_branch=None,
            recreate=False,
            deploy_spack=False,
            no_spack=False,
        )
    )

    assert events == [
        'pre_pixi',
        'restore_owner_write',
        'deploy_pixi',
        'post_pixi',
        'pre_spack',
        'post_spack',
        'pre_publish',
        'create_shared',
        'apply_permissions',
        'post_publish',
    ]
    if shared_base_path is None:
        assert restored_paths == ['/tmp/prefix']
    else:
        assert restored_paths == [shared_base_path, '/tmp/prefix']
    # Only an env in the shared base path ignores detached-environments
    attached = [kwargs['attach_environments'] for kwargs in deploy_pixi_kwargs]
    assert attached == [attach_environments]


def test_resolve_deploy_permissions_prefers_runtime_then_config_then_machine():
    machine_config = configparser.ConfigParser()
    machine_config.add_section('deploy')
    machine_config.set('deploy', 'group', 'deployers')
    machine_config.set('deploy', 'world_readable', 'false')
    machine_config.set('deploy', 'owner_writable', 'false')
    machine_config.add_section('e3sm_unified')
    machine_config.set('e3sm_unified', 'group', 'legacy')

    group, world_readable, owner_writable = (
        deploy_run._resolve_deploy_permissions(
            config={
                'permissions': {
                    'group': 'from-config',
                    'world_readable': True,
                    'owner_writable': False,
                }
            },
            runtime={
                'permissions': {
                    'group': 'from-hook',
                    'world_readable': False,
                    'owner_writable': True,
                }
            },
            machine_config=machine_config,
        )
    )

    assert group == 'from-hook'
    assert world_readable is False
    assert owner_writable is True


def test_resolve_deploy_permissions_does_not_use_e3sm_unified_group():
    machine_config = configparser.ConfigParser()
    machine_config.add_section('e3sm_unified')
    machine_config.set('e3sm_unified', 'group', 'legacy-group')

    group, world_readable, owner_writable = (
        deploy_run._resolve_deploy_permissions(
            config={},
            runtime={},
            machine_config=machine_config,
        )
    )

    assert group is None
    assert world_readable is True
    assert owner_writable is False


def test_apply_deploy_permissions_updates_prefix_and_managed_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    prefix = tmp_path / 'prefix'
    prefix.mkdir()
    (prefix / 'pixi.toml').write_text('[workspace]\n', encoding='utf-8')
    (prefix / 'bin').mkdir()

    load_script = tmp_path / 'load_demo.sh'
    load_script.write_text('#!/bin/sh\n', encoding='utf-8')

    calls = []

    def _fake_update_permissions(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(
        deploy_run, 'update_permissions', _fake_update_permissions
    )

    logger = deploy_run.logging.getLogger('test-apply-deploy-permissions')
    logger.handlers = [deploy_run.logging.NullHandler()]
    logger.propagate = False

    deploy_run._apply_deploy_permissions(
        prefix=str(prefix),
        extra_prefixes=None,
        load_script_paths=[str(load_script)],
        spack_paths=[],
        shared_artifacts=SharedDeployArtifacts(
            managed_dirs=[],
            managed_files=[],
        ),
        group='e3sm',
        world_readable=False,
        repo_root=str(tmp_path / 'repo'),
        owner_writable=True,
        logger=logger,
    )

    assert len(calls) == 2

    first_args, first_kwargs = calls[0]
    assert first_args == (str(prefix), 'e3sm')
    assert first_kwargs['group_writable'] is False
    assert first_kwargs['other_readable'] is False
    assert first_kwargs['recursive'] is False

    second_args, second_kwargs = calls[1]
    assert second_args[1] == 'e3sm'
    assert sorted(second_args[0]) == sorted(
        [
            str(load_script),
            str(prefix / 'pixi.toml'),
            str(prefix / 'bin'),
        ]
    )
    assert second_kwargs['group_writable'] is False
    assert second_kwargs['other_readable'] is False
    assert second_kwargs['recursive'] is True


def test_apply_deploy_permissions_is_noop_without_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    calls = []

    def _fake_update_permissions(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(
        deploy_run, 'update_permissions', _fake_update_permissions
    )

    logger = deploy_run.logging.getLogger('test-apply-deploy-permissions-noop')
    logger.handlers = [deploy_run.logging.NullHandler()]
    logger.propagate = False

    deploy_run._apply_deploy_permissions(
        prefix=str(tmp_path / 'prefix'),
        extra_prefixes=None,
        load_script_paths=[],
        spack_paths=[],
        shared_artifacts=SharedDeployArtifacts(
            managed_dirs=[],
            managed_files=[],
        ),
        group=None,
        world_readable=True,
        repo_root=str(tmp_path / 'repo'),
        owner_writable=True,
        logger=logger,
    )

    assert calls == []


def test_apply_deploy_permissions_includes_deployed_spack_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    prefix = tmp_path / 'prefix'
    prefix.mkdir()

    spack_lib = tmp_path / 'spack-lib'
    spack_lib.mkdir()
    spack_soft = tmp_path / 'spack-soft'
    spack_soft.mkdir()

    calls = []

    def _fake_update_permissions(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(
        deploy_run, 'update_permissions', _fake_update_permissions
    )

    logger = deploy_run.logging.getLogger(
        'test-apply-deploy-permissions-spack'
    )
    logger.handlers = [deploy_run.logging.NullHandler()]
    logger.propagate = False

    deploy_run._apply_deploy_permissions(
        prefix=str(prefix),
        extra_prefixes=None,
        load_script_paths=[],
        spack_paths=[str(spack_lib), str(spack_soft)],
        shared_artifacts=SharedDeployArtifacts(
            managed_dirs=[],
            managed_files=[],
        ),
        group='e3sm',
        world_readable=True,
        repo_root=str(tmp_path / 'repo'),
        owner_writable=True,
        logger=logger,
    )

    assert len(calls) == 2

    second_args, second_kwargs = calls[1]
    assert second_args[1] == 'e3sm'
    assert sorted(second_args[0]) == sorted(
        [
            str(spack_lib),
            str(spack_soft),
        ]
    )
    assert second_kwargs['show_progress'] is True
    assert second_kwargs['recursive'] is True


def test_apply_deploy_permissions_includes_shared_managed_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    prefix = tmp_path / 'prefix'
    prefix.mkdir()

    shared_dir = tmp_path / 'shared'
    shared_dir.mkdir()
    shared_file = shared_dir / 'load_demo.sh'
    shared_file.write_text('#!/bin/sh\n', encoding='utf-8')

    calls = []

    def _fake_update_permissions(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(
        deploy_run, 'update_permissions', _fake_update_permissions
    )

    logger = deploy_run.logging.getLogger(
        'test-apply-deploy-permissions-shared'
    )
    logger.handlers = [deploy_run.logging.NullHandler()]
    logger.propagate = False

    deploy_run._apply_deploy_permissions(
        prefix=str(prefix),
        extra_prefixes=None,
        load_script_paths=[],
        spack_paths=[],
        shared_artifacts=SharedDeployArtifacts(
            managed_dirs=[str(shared_dir)],
            managed_files=[str(shared_file)],
        ),
        group='e3sm',
        world_readable=True,
        repo_root=str(tmp_path / 'repo'),
        owner_writable=True,
        logger=logger,
    )

    assert len(calls) == 3

    first_args, first_kwargs = calls[0]
    assert first_args == (str(prefix), 'e3sm')
    assert first_kwargs['group_writable'] is False
    assert first_kwargs['recursive'] is False

    second_args, second_kwargs = calls[1]
    assert second_args == (str(shared_dir), 'e3sm')
    assert second_kwargs['group_writable'] is False
    assert second_kwargs['recursive'] is False

    third_args, third_kwargs = calls[2]
    assert third_args[1] == 'e3sm'
    assert third_args[0] == [str(shared_file)]
    assert third_kwargs['group_writable'] is False
    assert third_kwargs['recursive'] is True


def test_apply_deploy_permissions_applies_recursive_dir_and_writable_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    prefix = tmp_path / 'prefix'
    prefix.mkdir()

    managed_dir = tmp_path / 'shared' / 'latest'
    managed_dir.mkdir(parents=True)

    calls = []

    def _fake_update_permissions(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(
        deploy_run, 'update_permissions', _fake_update_permissions
    )

    logger = deploy_run.logging.getLogger(
        'test-apply-deploy-permissions-recursive-writable-root'
    )
    logger.handlers = [deploy_run.logging.NullHandler()]
    logger.propagate = False

    deploy_run._apply_deploy_permissions(
        prefix=str(prefix),
        extra_prefixes=None,
        load_script_paths=[],
        spack_paths=[],
        shared_artifacts=SharedDeployArtifacts(
            managed_recursive_dirs=[str(managed_dir)],
            root_group_writable_dirs=[str(managed_dir)],
        ),
        group='e3sm',
        world_readable=True,
        repo_root=str(tmp_path / 'repo'),
        owner_writable=True,
        logger=logger,
    )

    assert len(calls) == 3

    first_args, first_kwargs = calls[0]
    assert first_args == (str(prefix), 'e3sm')
    assert first_kwargs['group_writable'] is False
    assert first_kwargs['recursive'] is False

    second_args, second_kwargs = calls[1]
    assert second_args == ([str(managed_dir)], 'e3sm')
    assert second_kwargs['group_writable'] is False
    assert second_kwargs['recursive'] is True

    third_args, third_kwargs = calls[2]
    assert third_args == ([str(managed_dir)], 'e3sm')
    assert third_kwargs['group_writable'] is True
    assert third_kwargs['other_readable'] is True
    assert third_kwargs['recursive'] is False


def test_apply_deploy_permissions_applies_writable_root_under_shared_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    prefix = tmp_path / 'prefix'
    prefix.mkdir()

    shared_base = tmp_path / 'shared'
    shared_base.mkdir()
    writable_dir = shared_base / 'latest'
    writable_dir.mkdir()

    calls = []

    def _fake_update_permissions(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(
        deploy_run, 'update_permissions', _fake_update_permissions
    )

    logger = deploy_run.logging.getLogger(
        'test-apply-deploy-permissions-group-writable'
    )
    logger.handlers = [deploy_run.logging.NullHandler()]
    logger.propagate = False

    deploy_run._apply_deploy_permissions(
        prefix=str(prefix),
        extra_prefixes=None,
        load_script_paths=[],
        spack_paths=[],
        shared_artifacts=SharedDeployArtifacts(
            base_path=str(shared_base),
            managed_recursive_dirs=[str(writable_dir)],
            root_group_writable_dirs=[str(writable_dir)],
            managed_files=[],
        ),
        group='e3sm',
        world_readable=True,
        repo_root=str(tmp_path / 'repo'),
        owner_writable=True,
        logger=logger,
    )

    assert len(calls) == 3

    first_args, first_kwargs = calls[0]
    assert first_args == (str(shared_base), 'e3sm')
    assert first_kwargs['group_writable'] is False
    assert first_kwargs['recursive'] is True

    second_args, second_kwargs = calls[1]
    assert second_args == (str(prefix), 'e3sm')
    assert second_kwargs['group_writable'] is False
    assert second_kwargs['recursive'] is False

    third_args, third_kwargs = calls[2]
    assert third_args == ([str(writable_dir)], 'e3sm')
    assert third_kwargs['group_writable'] is True
    assert third_kwargs['other_readable'] is True
    assert third_kwargs['recursive'] is False


def test_apply_deploy_permissions_updates_shared_base_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    shared_base = tmp_path / 'shared'
    shared_base.mkdir()

    prefix = shared_base / 'prefix'
    prefix.mkdir()
    (prefix / 'pixi.toml').write_text('[workspace]\n', encoding='utf-8')
    (prefix / 'bin').mkdir()

    load_script_in_base = shared_base / 'load_demo.sh'
    load_script_in_base.write_text('#!/bin/sh\n', encoding='utf-8')
    load_script_outside = tmp_path / 'load_external.sh'
    load_script_outside.write_text('#!/bin/sh\n', encoding='utf-8')

    spack_in_base = shared_base / 'spack'
    spack_in_base.mkdir()
    spack_outside = tmp_path / 'spack-outside'
    spack_outside.mkdir()

    managed_dir_in_base = shared_base / 'managed-dir'
    managed_dir_in_base.mkdir()
    managed_dir_outside = tmp_path / 'managed-dir-outside'
    managed_dir_outside.mkdir()

    managed_file_in_base = shared_base / 'managed.txt'
    managed_file_in_base.write_text('shared\n', encoding='utf-8')
    managed_file_outside = tmp_path / 'managed-outside.txt'
    managed_file_outside.write_text('outside\n', encoding='utf-8')

    calls = []

    def _fake_update_permissions(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(
        deploy_run, 'update_permissions', _fake_update_permissions
    )

    logger = deploy_run.logging.getLogger(
        'test-apply-deploy-permissions-shared-base'
    )
    logger.handlers = [deploy_run.logging.NullHandler()]
    logger.propagate = False

    deploy_run._apply_deploy_permissions(
        prefix=str(prefix),
        extra_prefixes=None,
        load_script_paths=[
            str(load_script_in_base),
            str(load_script_outside),
        ],
        spack_paths=[str(spack_in_base), str(spack_outside)],
        shared_artifacts=SharedDeployArtifacts(
            base_path=str(shared_base),
            managed_dirs=[
                str(managed_dir_in_base),
                str(managed_dir_outside),
            ],
            managed_files=[
                str(managed_file_in_base),
                str(managed_file_outside),
            ],
        ),
        group='e3sm',
        world_readable=True,
        repo_root=str(tmp_path / 'repo'),
        owner_writable=True,
        logger=logger,
    )

    assert len(calls) == 3

    first_args, first_kwargs = calls[0]
    assert first_args == (str(shared_base), 'e3sm')
    assert first_kwargs['group_writable'] is False
    assert first_kwargs['other_readable'] is True
    assert first_kwargs['recursive'] is True

    second_args, second_kwargs = calls[1]
    assert second_args == (str(managed_dir_outside), 'e3sm')
    assert second_kwargs['group_writable'] is False
    assert second_kwargs['recursive'] is False

    third_args, third_kwargs = calls[2]
    assert third_args[1] == 'e3sm'
    assert sorted(third_args[0]) == sorted(
        [
            str(load_script_outside),
            str(spack_outside),
            str(managed_file_outside),
        ]
    )
    assert third_kwargs['group_writable'] is False
    assert third_kwargs['recursive'] is True


def test_apply_deploy_permissions_makes_deployed_envs_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo_root = tmp_path / 'repo'
    repo_root.mkdir()
    load_script = repo_root / 'load_demo.sh'
    load_script.write_text('#!/bin/sh\n', encoding='utf-8')

    shared_base = tmp_path / 'shared'
    shared_base.mkdir()
    prefix = tmp_path / 'prefix'
    (prefix / 'bin').mkdir(parents=True)
    spack = tmp_path / 'spack'
    spack.mkdir()
    managed_dir = tmp_path / 'aliases'
    managed_dir.mkdir()
    managed_file = managed_dir / 'load_latest.sh'
    managed_file.write_text('#!/bin/sh\n', encoding='utf-8')

    calls = []

    def _fake_update_permissions(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(
        deploy_run, 'update_permissions', _fake_update_permissions
    )

    logger = deploy_run.logging.getLogger(
        'test-apply-deploy-permissions-read-only'
    )
    logger.handlers = [deploy_run.logging.NullHandler()]
    logger.propagate = False

    deploy_run._apply_deploy_permissions(
        repo_root=str(repo_root),
        prefix=str(prefix),
        extra_prefixes=None,
        load_script_paths=[str(load_script)],
        spack_paths=[str(spack)],
        shared_artifacts=SharedDeployArtifacts(
            base_path=str(shared_base),
            managed_dirs=[str(managed_dir)],
            managed_files=[str(managed_file)],
        ),
        group='e3sm',
        world_readable=True,
        owner_writable=False,
        logger=logger,
    )

    assert [(args, kwargs['owner_writable']) for args, kwargs in calls] == [
        ((str(shared_base), 'e3sm'), False),
        ((str(prefix), 'e3sm'), False),
        ((str(managed_dir), 'e3sm'), True),
        (([str(load_script), str(managed_file)], 'e3sm'), True),
        (([str(prefix / 'bin'), str(spack)], 'e3sm'), False),
    ]


def test_apply_deploy_permissions_keeps_repo_deployments_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo_root = tmp_path / 'repo'
    prefix = repo_root / 'pixi-env'
    (prefix / 'bin').mkdir(parents=True)

    calls = []

    def _fake_update_permissions(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(
        deploy_run, 'update_permissions', _fake_update_permissions
    )

    logger = deploy_run.logging.getLogger(
        'test-apply-deploy-permissions-repo-writable'
    )
    logger.handlers = [deploy_run.logging.NullHandler()]
    logger.propagate = False

    deploy_run._apply_deploy_permissions(
        repo_root=str(repo_root),
        prefix=str(prefix),
        extra_prefixes=None,
        load_script_paths=[],
        spack_paths=[],
        shared_artifacts=SharedDeployArtifacts(),
        group='e3sm',
        world_readable=True,
        owner_writable=False,
        logger=logger,
    )

    assert len(calls) == 2
    assert all(kwargs['owner_writable'] for _args, kwargs in calls)


@pytest.mark.parametrize('attach_environments', [False, True])
def test_pixi_install_writes_project_local_pixi_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attach_environments: bool,
):
    calls = []

    def _fake_check_call(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(deploy_run, 'check_call', _fake_check_call)

    project_dir = tmp_path / 'prefix'
    project_dir.mkdir()

    deploy_run._pixi_install(
        pixi_exe='/usr/bin/pixi',
        project_dir=str(project_dir),
        recreate=False,
        log_filename=str(tmp_path / 'deploy.log'),
        quiet=True,
        attach_environments=attach_environments,
    )

    config_toml = project_dir / '.pixi' / 'config.toml'
    assert config_toml.is_file()
    text = config_toml.read_text(encoding='utf-8')
    assert '"https://conda.anaconda.org/conda-forge/label" = [' in text
    config = tomllib.loads(text)
    assert 'detached-environments' not in config['mirrors']
    # Load scripts must not source the env's bash completion scripts
    assert config['shell']['source-completion-scripts'] is False
    if attach_environments:
        # Shared envs stay in the prefix whatever the deployer's config says
        assert config['detached-environments'] is False
    else:
        # Other envs follow the deployer's own pixi config
        assert 'detached-environments' not in config
    assert len(calls) == 1


def test_get_deployed_spack_env_paths_includes_library_and_software_envs():
    spack_results = [
        deploy_run.SpackDeployResult(
            compiler='gnu',
            mpi='mpich',
            env_name='spack_env_gnu_mpich',
            spack_path='/opt/spack',
            view_path=(
                '/opt/spack/var/spack/environments/spack_env_gnu_mpich/'
                '.spack-env/view'
            ),
            activation='',
        )
    ]
    spack_software_env = deploy_run.SpackSoftwareEnvResult(
        compiler='gnu',
        mpi='mpich',
        env_name='myproj_software',
        spack_path='/opt/spack',
        view_path=(
            '/opt/spack/var/spack/environments/myproj_software/.spack-env/view'
        ),
        path_setup='',
    )

    assert deploy_run._get_deployed_spack_paths(
        spack_results=spack_results,
        spack_software_env=spack_software_env,
    ) == [
        '/opt/spack',
    ]


_BASH = shutil.which('bash')
_requires_bash = pytest.mark.skipif(
    _BASH is None, reason='bash is not available'
)


def _write_posix_probe_load_script(tmp_path: Path) -> Path:
    """Render a load script whose activation needs non-POSIX bash."""

    # A stand-in for pixi whose `shell-hook` output uses process substitution,
    # the way the bash-completion files in a real deployed environment do.
    return _write_fake_pixi_load_script(
        tmp_path,
        shell_hook='while read -r _line; do :; done < <(printf "hook\\n")',
    )


def _write_fake_pixi_load_script(tmp_path: Path, shell_hook: str) -> Path:
    """Render a load script for a fake pixi that prints ``shell_hook``."""

    prefix = tmp_path / 'compute'
    (prefix / '.pixi' / 'envs' / 'default' / 'conda-meta').mkdir(parents=True)
    (prefix / '.pixi' / 'envs' / 'default' / 'conda-meta' / 'pixi').write_text(
        '{}\n', encoding='utf-8'
    )

    pixi = tmp_path / 'bin' / 'pixi'
    pixi.parent.mkdir(parents=True, exist_ok=True)
    pixi.write_text(
        f'#!/bin/bash\nprintf "%s\\n" {shlex.quote(shell_hook)}\n',
        encoding='utf-8',
    )
    pixi.chmod(0o755)

    script_path = deploy_run._write_load_script(
        load_script_name='load_polaris',
        prefix=str(prefix),
        login_env=None,
        pixi_exe=str(pixi),
        branch_path=None,
        load_script_pixi_exe=_explicit_load_script_pixi(str(pixi)),
        software='polaris',
        software_version='1.0.0',
        runtime_version_cmd=None,
        machine='chrysalis',
        compute_pixi_mpi='nompi',
        toolchain_compiler=None,
        toolchain_mpi=None,
        spack_library_view=None,
        spack_activation='',
    )
    return Path(script_path).resolve()


def _source_load_script(
    script_path: Path, *, posix: bool
) -> subprocess.CompletedProcess:
    command = [str(_BASH)]
    if posix:
        command.append('--posix')
    command += [
        '-c',
        f'source {shlex.quote(str(script_path))} && echo SOURCE-OK && '
        'if [[ -o posix ]]; then echo POSIX-ON; else echo POSIX-OFF; fi',
    ]
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
    )


@_requires_bash
def test_load_script_survives_being_sourced_in_posix_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.chdir(tmp_path)
    script_path = _write_posix_probe_load_script(tmp_path)

    result = _source_load_script(script_path, posix=True)

    assert result.returncode == 0, result.stderr
    assert 'SOURCE-OK' in result.stdout
    # The caller started in POSIX mode, so the script must hand it back that
    # way.
    assert 'POSIX-ON' in result.stdout


@_requires_bash
def test_load_script_leaves_posix_mode_off_when_caller_had_it_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.chdir(tmp_path)
    script_path = _write_posix_probe_load_script(tmp_path)

    result = _source_load_script(script_path, posix=False)

    assert result.returncode == 0, result.stderr
    assert 'SOURCE-OK' in result.stdout
    assert 'POSIX-OFF' in result.stdout


@_requires_bash
def test_load_script_disables_pkgconf_define_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('PKG_CONFIG_DONT_DEFINE_PREFIX', raising=False)
    script_path = _write_posix_probe_load_script(tmp_path)

    result = subprocess.run(
        [
            str(_BASH),
            '-c',
            f'source {shlex.quote(str(script_path))} && '
            'echo "PKGCONF=${PKG_CONFIG_DONT_DEFINE_PREFIX:-unset}"',
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert 'PKGCONF=1' in result.stdout


@_requires_bash
def test_load_script_unloads_conda_module_before_activating_pixi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('CONDA_PREFIX', raising=False)
    env_prefix = tmp_path / 'compute' / '.pixi' / 'envs' / 'default'
    script_path = _write_fake_pixi_load_script(
        tmp_path,
        shell_hook=f'export CONDA_PREFIX={shlex.quote(str(env_prefix))}',
    )

    # Unloading a conda module (e.g. NERSC's) runs `conda deactivate`, which
    # clears CONDA_PREFIX.  That must not undo the pixi activation.
    fake_module = (
        'module() { '
        'if [[ "$1" == unload && "$2" == conda ]]; then unset CONDA_PREFIX; '
        'fi; }'
    )
    result = subprocess.run(
        [
            str(_BASH),
            '-c',
            f'{fake_module}; source {shlex.quote(str(script_path))} && '
            'echo "CONDA_PREFIX=${CONDA_PREFIX:-unset}"',
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert f'CONDA_PREFIX={env_prefix}' in result.stdout
