import re
import subprocess
from pathlib import Path

import pytest
import requests

import mache.spack.install as spack_install
from mache.spack.install import (
    prologue_path,
    proxy_exports,
    render_install_script,
    spack_patches,
    write_prologue,
)
from mache.spack.pins import load_pins

# A patch in the form of those in mache/spack/patches, against a file the
# tests write themselves, so the patch step is tested whether or not mache
# currently carries any patches.
_EXAMPLE_PATCH_NAME = 'spack-00000-example.patch'
_EXAMPLE_PATCH = (
    'An example patch for the tests.\n'
    '\n'
    'diff --git a/lib/spack/spack/example.py b/lib/spack/spack/example.py\n'
    '--- a/lib/spack/spack/example.py\n'
    '+++ b/lib/spack/spack/example.py\n'
    '@@ -1 +1 @@\n'
    '-patched = False\n'
    '+patched = True'
)


def _render(pins, **kwargs):
    args = dict(
        spack_path='/opt/spack',
        env_name='dev_gnu_openmpi',
        yaml_path='/work/dev_gnu_openmpi.yaml',
        prologue='module load gcc\nexport TMPDIR=/tmp/build',
        pins=pins,
        work_dir='/work',
        environ={},
    )
    args.update(kwargs)
    return render_install_script(**args)


def test_render_with_tags():
    script = _render(load_pins())
    assert script.startswith('#!/bin/bash')
    assert 'module load gcc\nexport TMPDIR=/tmp/build' in script
    assert 'git clone https://github.com/spack/spack.git /opt/spack' in script
    assert 'git -C /opt/spack reset --hard refs/tags/v1.2.3' in script
    assert (
        'git -C /opt/spack/var/spack/package_repos/builtin reset --hard '
        'refs/tags/v2026.10.1'
    ) in script
    assert 'spack isolate --self' in script
    assert 'spack repo list' in script
    assert 'spack env create "$env_name" /work/dev_gnu_openmpi.yaml' in script
    assert 'spack install\n' in script
    assert (
        'cp "$env_dir/spack.lock" /work/dev_gnu_openmpi.spack.lock' in script
    )
    assert '/work/dev_gnu_openmpi.provenance.yaml' in script
    # search order: e3sm before builtin in repos.yaml and in the checkouts
    assert script.index('e3sm:') < script.index('builtin:')
    assert script.index('package_repos/e3sm') < script.index(
        'package_repos/builtin'
    )


@pytest.fixture
def example_patch(monkeypatch):
    patches = [(_EXAMPLE_PATCH_NAME, _EXAMPLE_PATCH)]
    monkeypatch.setattr(spack_install, 'spack_patches', lambda: patches)
    return patches


def test_render_applies_spack_patches(example_patch):
    patches = example_patch
    script = _render(load_pins())
    checkout = script.index('git -C /opt/spack reset --hard')
    check = script.index('git -C "$spack_path" apply --reverse --check')
    apply = script.index('| git -C "$spack_path" apply\n')
    assert checkout < check < apply < script.index('spack isolate --self')
    assert 'patches:${spack_patches_applied:- []}' in script
    for name, content in patches:
        assert 'diff --git a/lib/spack/' in content
        assert content in script
        assert f'  - {name}"' in script


def test_spack_patches_apply_to_pinned_spack(tmp_path: Path):
    # Every file a patch touches, at the pinned tag, fetched read-only from
    # GitHub; skipped when offline.
    pins = load_pins()
    tag = pins['spack']['tag']
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    for _name, content in spack_patches():
        for rel in re.findall(r'^diff --git a/(\S+) b/', content, re.M):
            url = f'https://raw.githubusercontent.com/spack/spack/{tag}/{rel}'
            try:
                response = requests.get(url, timeout=10)
                response.raise_for_status()
            except requests.RequestException:
                pytest.skip('cannot download the pinned Spack source')
            target = tmp_path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(response.text)
        subprocess.run(
            ['git', '-C', str(tmp_path), 'apply', '--check', '-'],
            input=content + '\n',
            text=True,
            check=True,
        )


def test_render_without_spack_patches(monkeypatch):
    monkeypatch.setattr(spack_install, 'spack_patches', lambda: [])
    script = _render(load_pins())
    assert 'apply --reverse --check' not in script
    assert 'patches:' not in script


def test_rendered_patch_step_skips_applied_patch(
    tmp_path: Path, example_patch
):
    # Run the rendered patch step twice: the first run applies each patch,
    # the second finds it already there and skips it.
    spack_path = tmp_path / 'spack'
    subprocess.run(['git', 'init', '-q', str(spack_path)], check=True)
    target = spack_path / 'lib' / 'spack' / 'spack' / 'example.py'
    target.parent.mkdir(parents=True)
    target.write_text('patched = False\n')

    script = _render(load_pins())
    start = script.index('spack_patches_applied=""')
    end = script.index('# Package repositories')
    step = (
        f'set -e\nspack_path={spack_path}\n{script[start:end]}'
        'echo "applied:${spack_patches_applied:- []}"\n'
    )
    names = [name for name, _ in example_patch]

    first = subprocess.run(
        ['bash', '-c', step], capture_output=True, text=True, check=True
    )
    for name in names:
        assert f'  - {name}' in first.stdout
    assert 'already contains' not in first.stdout

    second = subprocess.run(
        ['bash', '-c', step], capture_output=True, text=True, check=True
    )
    for name in names:
        assert f'Spack already contains {name}' in second.stdout
    assert 'applied: []' in second.stdout
    assert target.read_text() == 'patched = True\n'


def test_render_with_commit_and_branch():
    pins = load_pins(
        {
            'spack': {'commit': '0123abcd'},
            'repos': {'e3sm': {'branch': 'my-fix'}},
        }
    )
    script = _render(pins)
    assert 'git -C /opt/spack reset --hard 0123abcd' in script
    assert (
        'git -C /opt/spack/var/spack/package_repos/e3sm reset --hard '
        'origin/my-fix'
    ) in script


def test_render_options():
    script = _render(
        load_pins(),
        mirror='/mirrors/spack',
        custom_spack='spack find\n',
        build_jobs=8,
    )
    assert 'spack mirror add spack_mirror file:///mirrors/spack' in script
    assert 'spack install -j 8' in script
    assert script.rstrip().endswith('spack find')


def test_legacy_check_present_and_old_names_gone():
    script = _render(load_pins())
    assert 'lib/spack/spack/__init__.py' in script
    assert 'Choose a new spack_path' in script
    assert 'spack_for_mache' not in script
    assert 'SPACK_PYTHON' not in script
    assert 'E3SM-Project/spack.git' not in script


@pytest.mark.parametrize(
    'version, refused',
    [('0.23.1', True), ('0.9', True), ('1.2.2', False), ('2.0.0', False)],
)
def test_legacy_check_runs(tmp_path: Path, version, refused):
    """The refusal runs before any git command, so it can be exercised by
    running the script with a fake checkout and no network."""
    spack_path = tmp_path / 'spack'
    init = spack_path / 'lib' / 'spack' / 'spack'
    init.mkdir(parents=True)
    (init / '__init__.py').write_text(f'__version__ = "{version}"\n')
    script = _render(
        load_pins(), spack_path=str(spack_path), prologue='', work_dir=''
    )
    # stop right after the check
    script = script.split('# Spack itself')[0] + 'echo PASSED_CHECK\n'
    result = subprocess.run(
        ['bash', '-c', script], capture_output=True, text=True
    )
    if refused:
        assert result.returncode == 1
        assert 'Choose a new spack_path' in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert 'PASSED_CHECK' in result.stdout


@pytest.mark.parametrize(
    'spack_body, leftover',
    [
        # a clean removal
        ('rm -rf "$env_dir"', False),
        # the NFS failure: spack.yaml goes, .spack-env stays, spack fails
        ('rm -f "$env_dir/spack.yaml"; return 1', True),
        # an environment a previous attempt left without spack.yaml
        ('echo "Environment does not exist" >&2; return 1', True),
    ],
)
def test_recreate_removes_env_dir(tmp_path: Path, spack_body, leftover):
    """Run the environment-removal step against a fake ``spack`` and check
    that the environment directory is gone whatever ``spack env remove``
    does."""
    env_dir = tmp_path / 'var' / 'spack' / 'environments' / 'dev'
    (env_dir / '.spack-env' / 'view').mkdir(parents=True)
    (env_dir / 'spack.yaml').write_text('spack: {}\n')
    (env_dir / 'spack.lock').write_text('{}\n')

    script = _render(load_pins(), spack_path=str(tmp_path), env_name='dev')
    start = script.index('env_dir=')
    end = script.index('spack env create')
    step = (
        f'set -e\nspack_path={tmp_path}\nenv_name=dev\n'
        f'spack() {{ {spack_body}; }}\n{script[start:end]}'
    )
    result = subprocess.run(
        ['bash', '-c', step], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert 'recreating environment: dev' in result.stdout
    assert ('left' in result.stdout) == leftover
    assert not env_dir.exists()


def test_write_prologue(tmp_path: Path):
    path = write_prologue(str(tmp_path), 'env', '\nmodule load x\n')
    assert path == prologue_path(str(tmp_path), 'env')
    assert Path(path).name == 'env.prologue.sh'
    assert Path(path).read_text() == 'module load x\n'


def test_proxy_exports_keeps_only_proxy_variables():
    environ = {
        'PATH': '/opt/conda/bin:/usr/bin',
        'CONDA_PREFIX': '/opt/conda',
        'HTTPS_PROXY': 'http://proxy.alcf.anl.gov:3128',
        'no_proxy': 'localhost, 127.0.0.1',
    }
    assert proxy_exports(environ) == (
        "export no_proxy='localhost, 127.0.0.1'\n"
        'export HTTPS_PROXY=http://proxy.alcf.anl.gov:3128'
    )
    assert proxy_exports({'PATH': '/usr/bin'}) == ''


def test_render_exports_proxy_after_prologue():
    environ = {'https_proxy': 'http://proxy:3128'}
    script = _render(load_pins(), environ=environ)
    prologue_end = script.index('export TMPDIR=/tmp/build')
    proxy = script.index('export https_proxy=http://proxy:3128')
    assert prologue_end < proxy < script.index('set -e')

    script = _render(load_pins(), environ={})
    assert 'proxy' not in script.lower()
