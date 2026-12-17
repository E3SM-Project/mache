from __future__ import annotations

import argparse
import logging
import os
import shlex
import shutil
from configparser import ConfigParser
from importlib import resources
from pathlib import Path
from typing import Any

from jinja2 import Template
from yaml import safe_load

from mache.jigsaw import deploy_jigsawpy
from mache.permissions import restore_owner_write, update_permissions

from .bootstrap import (
    _format_pixi_version_specifier,
    _write_bootstrap_pixi_config,
    add_github_https_rewrites,
    build_pixi_env,
    build_pixi_shell_hook_prefix,
    check_call,
    check_location,
    install_dev_mache,
    merge_pixi_toml_dependencies,
)
from .conda import get_conda_platform_and_system
from .hooks import DeployContext, configparser_to_nested_dict, load_hooks
from .machine import get_machine, get_machine_config
from .shared import (
    SharedDeployArtifacts,
    create_shared_deploy_artifacts,
    resolve_shared_base_path,
)
from .spack import (
    SpackDeployResult,
    SpackSoftwareEnvResult,
    capture_spack_activations,
    deploy_spack_envs,
    deploy_spack_software_env,
    find_spack_path,
    get_effective_spack_config,
    load_existing_spack_envs,
    load_existing_spack_software_env,
    spack_disabled_for_run,
    spack_should_deploy_for_run,
)


def run_deploy(args: argparse.Namespace) -> None:
    """
    Run the full deployment workflow for the current project.

    This is the main entry point for ``mache deploy run``. It renders the
    deployment configuration, validates the target software location,
    provisions pixi and optional Spack environments, and writes load scripts.
    Optional deploy hooks are executed at the documented lifecycle stages.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed command-line options for the deploy run. Expected attributes
        include ``quiet`` and may include deploy overrides such as machine,
        pixi path, pixi executable, toolchain values, and Spack options.
    """
    check_location()
    add_github_https_rewrites()

    pins = _read_pins('deploy/pins.cfg')
    platform, system = get_conda_platform_and_system()
    replacements: dict[str, Any] = {
        'platform': platform,
        'system': system,
    }

    _add_pins_to_replacements(
        replacements, pins, sections=['pixi', 'spack', 'all']
    )
    config = _render_config_yaml('deploy/config.yaml.j2', replacements)

    software = str(config.get('project', {}).get('software', '')).strip()
    if not software:
        raise ValueError(
            "'software' not found or empty in [project] section of "
            'deploy/config.yaml.j2'
        )

    install_dev_software = config.get('pixi', {}).get(
        'install_dev_software', False
    )

    quiet = args.quiet

    machine, machine_config = _get_machine_and_config(
        config=config,
        args=args,
        platform=platform,
        quiet=quiet,
    )

    os.makedirs('deploy_tmp', exist_ok=True)
    os.makedirs('deploy_tmp/logs', exist_ok=True)
    log_filename = 'deploy_tmp/logs/mache_deploy_run.log'

    logger = _get_deploy_logger(log_filename=log_filename, quiet=args.quiet)

    if not _is_deploy_enabled(config):
        return

    repo_root = os.path.abspath(os.getcwd())
    deploy_dir = os.path.join(repo_root, 'deploy')
    work_dir = os.path.join(repo_root, 'deploy_tmp')

    # Hooks are optional and only run during `mache deploy run`.
    # Publication hooks are invoked only on success.
    hook_registry = load_hooks(
        config=config,
        repo_root=repo_root,
        logger=logger,
    )

    pixi_exe = _get_pixi_executable(getattr(args, 'pixi', None))

    using_mache_fork = (
        getattr(args, 'mache_fork', None) is not None
        and getattr(args, 'mache_branch', None) is not None
    )

    pixi_cfg = config.get('pixi')
    if not isinstance(pixi_cfg, dict):
        raise ValueError(
            "'pixi' section missing or invalid in deploy/config.yaml.j2"
        )

    ctx = DeployContext(
        software=software,
        machine=machine,
        repo_root=repo_root,
        deploy_dir=deploy_dir,
        work_dir=work_dir,
        config=config,
        pins=configparser_to_nested_dict(pins),
        machine_config=machine_config,
        args=args,
        logger=logger,
    )

    hook_registry.run_hook('pre_pixi', ctx)

    prefix = _resolve_pixi_prefix(
        args=args,
        config=config,
        runtime=ctx.runtime,
    )

    toolchain_pairs = _resolve_toolchain_pairs(
        config=config,
        runtime=ctx.runtime,
        machine=machine,
        machine_config=machine_config,
        args=args,
        quiet=quiet,
    )
    # Make toolchain selection available to hooks and future Spack stages.
    ctx.runtime.setdefault('toolchain', {})
    ctx.runtime['toolchain']['pairs'] = [
        {'compiler': c, 'mpi': m} for c, m in toolchain_pairs
    ]

    # Runtime overrides (v1): hooks can override specific values via
    # ctx.runtime, falling back to rendered config.
    software_version = _resolve_software_version(
        config=config,
        runtime=ctx.runtime,
    )
    runtime_version_cmd = _resolve_runtime_version_cmd(
        config=config,
        runtime=ctx.runtime,
    )
    branch_path = _resolve_load_script_branch_path(
        config=config,
        runtime=ctx.runtime,
        repo_root=repo_root,
    )
    load_script_pixi_exe = _resolve_load_script_pixi_exe(
        config=config,
        runtime=ctx.runtime,
        pixi_exe=pixi_exe,
    )
    mpi, mpi_prefix = _resolve_pixi_mpi(
        pixi_cfg=pixi_cfg,
        runtime=ctx.runtime,
    )
    login_env = _resolve_login_pixi_env(
        prefix=prefix,
        pixi_cfg=pixi_cfg,
        runtime=ctx.runtime,
        compute_mpi=mpi,
    )
    ctx.runtime.setdefault('pixi', {})
    ctx.runtime['pixi']['prefix'] = prefix
    ctx.runtime['pixi']['mpi'] = mpi
    if login_env is not None:
        ctx.runtime['pixi']['login_prefix'] = login_env['prefix']
        ctx.runtime['pixi']['login_mpi'] = login_env['mpi']

    python_version = _resolve_pixi_python_version(args=args, pins=pins)
    channels = _resolve_pixi_channels(pixi_cfg=pixi_cfg, runtime=ctx.runtime)
    extra_dependencies = _resolve_pixi_extra_dependencies(
        pixi_cfg=pixi_cfg, runtime=ctx.runtime
    )
    omit_dependencies = _resolve_pixi_omit_dependencies(
        pixi_cfg=pixi_cfg, runtime=ctx.runtime
    )

    jigsaw_enabled = bool(config.get('jigsaw', {}).get('enabled'))

    # Determine which mache to put in the deployed environment.
    # - If using a fork/branch, do NOT install conda-forge mache; we'll install
    #   mache from source into the environment after creation.
    # - Otherwise, include a pinned conda-forge mache.
    mache_version_arg = getattr(args, 'mache_version', None)
    if mache_version_arg is not None and str(mache_version_arg).strip():
        replacements['mache'] = _format_pixi_version_specifier(
            str(mache_version_arg).strip()
        )

    include_mache = not using_mache_fork
    if include_mache and not str(replacements.get('mache', '')).strip():
        raise ValueError(
            'mache version is required to include mache in the deployed pixi '
            'environment. Set it in deploy/pins.cfg ([pixi] mache = ...) or '
            'pass --mache-version.'
        )

    # First, install a base environment without jigsawpy.
    replacements.update(
        {
            'python': python_version,
            'software_version': software_version,
            'pixi_channels': channels,
            'mpi': mpi,
            'mpi_prefix': mpi_prefix,
            'include_mache': include_mache,
            'extra_dependencies': extra_dependencies,
            'omit_dependencies': omit_dependencies,
            'include_jigsaw': False,
        }
    )

    # A previous deployment may have left these read-only for the owner.
    # The shared base goes first, since it may contain the prefixes.
    owner_write_paths = []
    shared_base_path = resolve_shared_base_path(
        config=config,
        runtime=ctx.runtime,
        repo_root=repo_root,
    )
    if shared_base_path is not None:
        owner_write_paths.append(shared_base_path)
    owner_write_paths.append(prefix)
    if login_env is not None:
        owner_write_paths.append(login_env['prefix'])
    restore_owner_write(owner_write_paths)

    _deploy_target_pixi_env(
        prefix=prefix,
        replacements=replacements,
        using_mache_fork=using_mache_fork,
        pixi_exe=pixi_exe,
        recreate=args.recreate,
        log_filename=log_filename,
        quiet=quiet,
        attach_environments=_permission_path_is_within(
            prefix, shared_base_path
        ),
    )

    if login_env is not None:
        login_replacements = dict(replacements)
        login_replacements.update(
            {
                'mpi': login_env['mpi'],
                'mpi_prefix': login_env['mpi_prefix'],
            }
        )
        if (
            login_env['prefix'] != prefix
            or login_env['mpi'] != mpi
            or login_env['mpi_prefix'] != mpi_prefix
        ):
            _deploy_target_pixi_env(
                prefix=login_env['prefix'],
                replacements=login_replacements,
                using_mache_fork=using_mache_fork,
                pixi_exe=pixi_exe,
                recreate=args.recreate,
                log_filename=log_filename,
                quiet=quiet,
                attach_environments=_permission_path_is_within(
                    login_env['prefix'], shared_base_path
                ),
            )

    _maybe_deploy_jigsaw(
        enabled=jigsaw_enabled,
        config=config,
        pixi_exe=pixi_exe,
        python_version=python_version,
        prefix=prefix,
        log_filename=log_filename,
        quiet=quiet,
    )

    hook_registry.run_hook('post_pixi', ctx)

    # Future wiring: spack stages (no-ops unless implemented/configured)
    hook_registry.run_hook('pre_spack', ctx)

    if getattr(args, 'deploy_spack', False) and getattr(
        args, 'no_spack', False
    ):
        raise ValueError(
            'Cannot combine --deploy-spack and --no-spack in the same run.'
        )

    spack_cfg = get_effective_spack_config(ctx=ctx)
    deploy_spack = spack_should_deploy_for_run(ctx=ctx, spack_cfg=spack_cfg)

    if spack_disabled_for_run(ctx=ctx):
        spack_results = []
        spack_software_env = None
    elif deploy_spack:
        spack_path = find_spack_path(ctx=ctx, spack_cfg=spack_cfg)
        if spack_path is not None:
            restore_owner_write(spack_path)

        spack_results = deploy_spack_envs(
            ctx=ctx,
            toolchain_pairs=toolchain_pairs,
            log_filename=log_filename,
            quiet=quiet,
        )

        spack_software_env = deploy_spack_software_env(
            ctx=ctx,
            log_filename=log_filename,
            quiet=quiet,
        )
    else:
        spack_results = load_existing_spack_envs(
            ctx=ctx,
            toolchain_pairs=toolchain_pairs,
        )

        spack_software_env = load_existing_spack_software_env(
            ctx=ctx,
        )

    ctx.runtime.setdefault('spack', {})
    ctx.runtime['spack']['results'] = [
        {
            'compiler': result.compiler,
            'mpi': result.mpi,
            'env_name': result.env_name,
            'spack_path': result.spack_path,
            'view_path': result.view_path,
            # the dynamic form (setup-env + spack env activate), which hooks
            # can source before the activation is captured below
            'activation': result.activation,
        }
        for result in spack_results
    ]
    if spack_software_env is None:
        ctx.runtime['spack']['software_result'] = None
    else:
        ctx.runtime['spack']['software_result'] = {
            'compiler': spack_software_env.compiler,
            'mpi': spack_software_env.mpi,
            'env_name': spack_software_env.env_name,
            'spack_path': spack_software_env.spack_path,
            'view_path': spack_software_env.view_path,
            'path_setup': spack_software_env.path_setup,
        }

    hook_registry.run_hook('post_spack', ctx)

    # after post_spack so that hooks' changes to the environments are
    # reflected in the captured activation the load scripts source
    if deploy_spack and not spack_disabled_for_run(ctx=ctx):
        capture_spack_activations(ctx=ctx, results=spack_results)

    if install_dev_software:
        _install_software_in_dev_mode(
            pixi_exe=pixi_exe,
            prefix=prefix,
            log_filename=log_filename,
            quiet=quiet,
        )

    # after the Spack hooks, so that they can name the load scripts, e.g.
    # for a variant of the environments
    load_script_name = _resolve_load_script_name(
        config=config,
        runtime=ctx.runtime,
        software=software,
    )
    load_script_paths = _write_load_scripts(
        load_script_name=load_script_name,
        prefix=prefix,
        login_env=login_env,
        pixi_exe=pixi_exe,
        branch_path=branch_path,
        load_script_pixi_exe=load_script_pixi_exe,
        software=software,
        software_version=software_version,
        runtime_version_cmd=runtime_version_cmd,
        machine=machine,
        compute_pixi_mpi=mpi,
        toolchain_pairs=toolchain_pairs,
        spack_results=spack_results,
        spack_software_env=spack_software_env,
        quiet=quiet,
    )
    ctx.runtime['load_scripts'] = load_script_paths

    hook_registry.run_hook('pre_publish', ctx)

    shared_artifacts = create_shared_deploy_artifacts(
        config=config,
        runtime=ctx.runtime,
        repo_root=repo_root,
        load_script_paths=load_script_paths,
        logger=logger,
    )

    permissions_group, world_readable, owner_writable = (
        _resolve_deploy_permissions(
            config=config,
            runtime=ctx.runtime,
            machine_config=machine_config,
        )
    )
    _apply_deploy_permissions(
        repo_root=repo_root,
        prefix=prefix,
        extra_prefixes=(
            [login_env['prefix']]
            if login_env is not None and login_env['prefix'] != prefix
            else []
        ),
        load_script_paths=load_script_paths,
        spack_paths=(
            _get_deployed_spack_paths(
                spack_results=spack_results,
                spack_software_env=spack_software_env,
            )
            if deploy_spack
            else []
        ),
        shared_artifacts=shared_artifacts,
        group=permissions_group,
        world_readable=world_readable,
        owner_writable=owner_writable,
        logger=logger,
    )

    hook_registry.run_hook('post_publish', ctx)


def _get_deploy_logger(*, log_filename: str, quiet: bool) -> logging.Logger:
    """Get a logger for deploy-run messages.

    We keep this lightweight: hooks get a standard ``logging.Logger`` while
    the rest of the deploy flow continues to use the existing `check_call`
    logging-to-file behavior.
    """

    logger = logging.getLogger('mache.deploy.run')
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not logger.handlers:
        fmt = logging.Formatter(
            fmt='%(message)s',
        )

        file_handler = logging.FileHandler(log_filename)
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(fmt)
        logger.addHandler(file_handler)

        if not quiet:
            stream_handler = logging.StreamHandler()
            stream_handler.setLevel(logging.INFO)
            stream_handler.setFormatter(fmt)
            logger.addHandler(stream_handler)

    return logger


def _resolve_pixi_python_version(
    *,
    args: argparse.Namespace,
    pins: ConfigParser,
) -> str:
    python_version = args.python
    if python_version is not None:
        return python_version

    if not pins.has_section('pixi') or not pins.has_option('pixi', 'python'):
        raise ValueError(
            'Python version is required to deploy the pixi environment. '
            'Set it in deploy/pins.cfg ([pixi] python = ...) or pass '
            '--python.'
        )
    python_version = pins.get('pixi', 'python')
    return python_version


def _resolve_pixi_prefix(
    *,
    args: argparse.Namespace,
    config: dict[str, Any],
    runtime: dict[str, Any],
) -> str:
    prefix = getattr(args, 'pixi_path', None)
    if prefix is None:
        # Backward compatibility for older callers still constructing
        # namespaces with the legacy attribute name.
        prefix = getattr(args, 'prefix', None)
    if prefix is None:
        runtime_pixi = runtime.get('pixi')
        if isinstance(runtime_pixi, dict):
            prefix = runtime_pixi.get('prefix')
    if prefix is None:
        prefix = config.get('pixi', {}).get('prefix')
    if not prefix:
        raise ValueError(
            "'prefix' not found in [pixi] section of deploy/config.yaml.j2 "
            'and neither --pixi-path nor the deprecated --prefix was '
            'provided'
        )
    return os.path.abspath(os.path.expanduser(os.path.expandvars(str(prefix))))


def _resolve_pixi_channels(
    *, pixi_cfg: dict[str, Any], runtime: dict[str, Any]
) -> list[str]:
    runtime_pixi = runtime.get('pixi')
    if (
        isinstance(runtime_pixi, dict)
        and runtime_pixi.get('channels') is not None
    ):
        channels = runtime_pixi.get('channels')
    else:
        if 'channels' not in pixi_cfg:
            raise ValueError(
                "'channels' not found in [pixi] section of "
                'deploy/config.yaml.j2'
            )
        channels = pixi_cfg.get('channels')

    if (
        not isinstance(channels, list)
        or not channels
        or not all(isinstance(c, str) and c.strip() for c in channels)
    ):
        raise ValueError('pixi.channels must be a non-empty list of strings')

    return channels


def _resolve_pixi_extra_dependencies(
    *, pixi_cfg: dict[str, Any], runtime: dict[str, Any]
) -> list[str]:
    runtime_pixi = runtime.get('pixi')
    if isinstance(runtime_pixi, dict) and 'extra_dependencies' in runtime_pixi:
        extra_dependencies = runtime_pixi.get('extra_dependencies')
    else:
        extra_dependencies = pixi_cfg.get('extra_dependencies')

    return _normalize_string_list(
        extra_dependencies,
        field_name='pixi.extra_dependencies',
    )


def _resolve_pixi_omit_dependencies(
    *, pixi_cfg: dict[str, Any], runtime: dict[str, Any]
) -> list[str]:
    runtime_pixi = runtime.get('pixi')
    if isinstance(runtime_pixi, dict) and 'omit_dependencies' in runtime_pixi:
        omit_dependencies = runtime_pixi.get('omit_dependencies')
    else:
        omit_dependencies = pixi_cfg.get('omit_dependencies')

    return _normalize_string_list(
        omit_dependencies,
        field_name='pixi.omit_dependencies',
    )


def _resolve_login_pixi_env(
    *,
    prefix: str,
    pixi_cfg: dict[str, Any],
    runtime: dict[str, Any],
    compute_mpi: str | None,
) -> dict[str, str] | None:
    runtime_pixi = runtime.get('pixi')
    if not isinstance(runtime_pixi, dict):
        runtime_pixi = {}

    if 'login_mpi' in runtime_pixi:
        login_mpi_raw = runtime_pixi.get('login_mpi')
    else:
        login_mpi_raw = pixi_cfg.get('login_mpi')

    login_mpi = _normalize_optional_token(login_mpi_raw)
    if login_mpi is None:
        return None

    resolved_login_mpi, login_mpi_prefix = _get_mpi_settings(
        pixi_cfg={'mpi': login_mpi}
    )
    if resolved_login_mpi is None or login_mpi_prefix is None:
        raise ValueError('login_mpi must resolve to a non-empty MPI setting')

    if 'login_prefix' in runtime_pixi:
        login_prefix_raw = runtime_pixi.get('login_prefix')
    else:
        login_prefix_raw = pixi_cfg.get('login_prefix')

    if login_prefix_raw is None:
        if resolved_login_mpi == compute_mpi:
            login_prefix_raw = prefix
        else:
            login_prefix_raw = f'{prefix}_login'

    login_prefix = os.path.abspath(
        os.path.expanduser(os.path.expandvars(str(login_prefix_raw)))
    )
    return {
        'prefix': login_prefix,
        'mpi': resolved_login_mpi,
        'mpi_prefix': login_mpi_prefix,
    }


def _deploy_target_pixi_env(
    *,
    prefix: str,
    replacements: dict[str, Any],
    using_mache_fork: bool,
    pixi_exe: str,
    recreate: bool,
    log_filename: str,
    quiet: bool,
    attach_environments: bool = False,
) -> None:
    _write_pixi_toml(
        template_path='deploy/pixi.toml.j2',
        replacements=replacements,
        output_dir=prefix,
    )

    if using_mache_fork:
        merge_pixi_toml_dependencies(
            target_pixi_toml=os.path.join(
                os.path.abspath(prefix),
                'pixi.toml',
            ),
            source_repo_dir=os.path.join(
                os.path.abspath('deploy_tmp'),
                'build_mache',
                'mache',
            ),
            python_version=str(replacements['python']),
        )

    _pixi_install(
        pixi_exe=pixi_exe,
        project_dir=prefix,
        recreate=recreate,
        attach_environments=attach_environments,
        log_filename=log_filename,
        quiet=quiet,
    )

    if using_mache_fork:
        prefix_pixi_toml = os.path.join(os.path.abspath(prefix), 'pixi.toml')
        pixi_shell_hook_prefix = build_pixi_shell_hook_prefix(
            pixi_exe=pixi_exe,
            pixi_toml=prefix_pixi_toml,
        )
        install_dev_mache(
            pixi_shell_hook_prefix=pixi_shell_hook_prefix,
            log_filename=log_filename,
            quiet=quiet,
        )


def _maybe_deploy_jigsaw(
    *,
    enabled: bool,
    config: dict[str, Any],
    pixi_exe: str,
    python_version: str,
    prefix: str,
    log_filename: str,
    quiet: bool,
) -> None:
    if not enabled:
        return

    jigsaw_cfg = config.get('jigsaw')
    if not isinstance(jigsaw_cfg, dict):
        raise ValueError(
            "'jigsaw' section missing or invalid in deploy/config.yaml.j2"
        )
    jigsaw_python_path = jigsaw_cfg.get('jigsaw_python_path')
    if not isinstance(jigsaw_python_path, str) or not jigsaw_python_path:
        raise ValueError(
            'jigsaw.jigsaw_python_path must be a non-empty string'
        )

    deploy_jigsawpy(
        pixi_exe=pixi_exe,
        python_version=python_version,
        jigsaw_python_path=jigsaw_python_path,
        repo_root='.',
        log_filename=log_filename,
        quiet=quiet,
        backend='pixi',
        pixi_manifest=os.path.join(
            os.path.abspath(prefix),
            'pixi.toml',
        ),
    )


def _get_machine_and_config(
    *,
    config: dict[str, Any],
    args: argparse.Namespace,
    platform: str,
    quiet: bool,
) -> tuple[str | None, ConfigParser]:
    machines_path = None
    machines_cfg = config.get('machines')
    if isinstance(machines_cfg, dict):
        machines_path = machines_cfg.get('path')

    if machines_path is not None:
        machines_path = os.path.abspath(
            os.path.expanduser(os.path.expandvars(str(machines_path)))
        )

    requested_machine = _resolve_requested_machine(config=config, args=args)

    machine = get_machine(
        requested_machine=requested_machine,
        machines_path=machines_path,
        quiet=quiet,
    )

    machine_config = get_machine_config(
        machine=machine,
        machines_path=machines_path,
        platform=platform,
        quiet=quiet,
    )

    return machine, machine_config


def _normalize_machine_request(value: Any) -> str | None:
    if value is None:
        return None

    candidate = str(value).strip()
    if candidate.lower() in ('', 'none', 'null', 'dynamic'):
        return None

    return candidate


def _resolve_requested_machine(
    *,
    config: dict[str, Any],
    args: argparse.Namespace,
) -> str | None:
    """Resolve machine selection input.

    Priority:
    1. CLI `--machine` (if provided)
    2. config['project']['machine']
    3. None (auto-detect)
    """

    cli_raw = getattr(args, 'machine', None)
    if cli_raw is not None:
        return _normalize_machine_request(cli_raw)

    project_cfg = config.get('project')
    project_machine = None
    if isinstance(project_cfg, dict):
        project_machine = project_cfg.get('machine')

    return _normalize_machine_request(project_machine)


def _resolve_software_version(
    *,
    config: dict[str, Any],
    runtime: dict[str, Any],
) -> str:
    override = None
    runtime_project = runtime.get('project')
    if isinstance(runtime_project, dict):
        override = runtime_project.get('version')
    if override is not None:
        value = str(override).strip()
    else:
        value = str(config.get('project', {}).get('version', '')).strip()

    if not value:
        raise ValueError(
            'Software version is required. Set project.version in '
            "deploy/config.yaml.j2 or provide runtime['project']['version'] "
            'from a pre_pixi hook.'
        )

    return value


def _resolve_runtime_version_cmd(
    *,
    config: dict[str, Any],
    runtime: dict[str, Any],
) -> str | None:
    """Resolve an optional runtime version probe command.

    If provided, this is embedded into the generated load script and executed
    via a pixi shell-hook before activation.

    Priority:
    1. runtime['project']['runtime_version_cmd'] (set by hooks)
    2. config['project']['runtime_version_cmd']
    3. None
    """

    override = None
    runtime_project = runtime.get('project')
    if isinstance(runtime_project, dict):
        override = runtime_project.get('runtime_version_cmd')

    if override is not None:
        value = str(override).strip()
    else:
        value = str(
            config.get('project', {}).get('runtime_version_cmd', '')
        ).strip()

    return value or None


def _resolve_load_script_branch_path(
    *,
    config: dict[str, Any],
    runtime: dict[str, Any],
    repo_root: str,
) -> str | None:
    """Resolve an optional ``<SOFTWARE>_BRANCH`` export for load scripts.

    Priority:
    1. runtime['project']['branch_path'] (set by hooks)
    2. config['project']['branch_path']
    3. repo_root (legacy default for downstream compatibility)
    """

    runtime_project = runtime.get('project')
    if isinstance(runtime_project, dict) and 'branch_path' in runtime_project:
        value = runtime_project.get('branch_path')
    else:
        project_cfg = config.get('project')
        if isinstance(project_cfg, dict) and 'branch_path' in project_cfg:
            value = project_cfg.get('branch_path')
        else:
            value = repo_root

    if value is None:
        return None

    candidate = str(value).strip()
    if candidate.lower() in ('', 'none', 'null'):
        return None

    return os.path.abspath(os.path.expanduser(os.path.expandvars(candidate)))


def _resolve_load_script_name(
    *,
    config: dict[str, Any],
    runtime: dict[str, Any],
    software: str,
) -> str:
    """Resolve the name of generated load scripts, without ``.sh``.

    Toolchain-specific load scripts append
    ``_<machine>_<compiler>_<mpi>`` to this name.

    Priority:
    1. runtime['project']['load_script_name'] (set by hooks)
    2. config['project']['load_script_name']
    3. ``load_<software>``
    """

    runtime_project = runtime.get('project')
    if (
        isinstance(runtime_project, dict)
        and runtime_project.get('load_script_name') is not None
    ):
        value = runtime_project.get('load_script_name')
    else:
        project_cfg = config.get('project')
        value = None
        if isinstance(project_cfg, dict):
            value = project_cfg.get('load_script_name')

    candidate = '' if value is None else str(value).strip()
    if candidate.lower() in ('', 'none', 'null'):
        return f'load_{software}'

    if '/' in candidate or candidate.endswith('.sh'):
        raise ValueError(
            f'Invalid load script name {candidate!r}: give a file name '
            f'without a directory or the ".sh" extension.'
        )
    return candidate


def _resolve_load_script_pixi_exe(
    *,
    config: dict[str, Any],
    runtime: dict[str, Any],
    pixi_exe: str,
) -> dict[str, str]:
    """Resolve how generated load scripts should find ``pixi``.

    Priority:
    1. runtime['pixi']['load_script_exe'] (set by hooks)
    2. config['pixi']['load_script_exe']
    3. pixi_exe passed to ``mache deploy run`` (legacy default)

    Supported values:
    - ``shared``: stage the pixi executable into the deployed prefix/prefixes
    - ``path`` / ``null`` / ``none`` / empty: use ``$PIXI`` or ``pixi`` on PATH
    - any other non-empty string: use that explicit path in the load script
    """

    runtime_pixi = runtime.get('pixi')
    if isinstance(runtime_pixi, dict) and 'load_script_exe' in runtime_pixi:
        value = runtime_pixi.get('load_script_exe')
    else:
        pixi_cfg = config.get('pixi')
        if isinstance(pixi_cfg, dict) and 'load_script_exe' in pixi_cfg:
            value = pixi_cfg.get('load_script_exe')
        else:
            value = pixi_exe

    if value is None:
        return {'mode': 'path', 'path': ''}

    candidate = str(value).strip()
    if candidate.lower() in ('', 'none', 'null', 'path'):
        return {'mode': 'path', 'path': ''}
    if candidate.lower() == 'shared':
        return {'mode': 'shared', 'path': ''}

    return {
        'mode': 'explicit',
        'path': os.path.abspath(
            os.path.expanduser(os.path.expandvars(candidate))
        ),
    }


def _resolve_pixi_mpi(
    *,
    pixi_cfg: dict[str, Any],
    runtime: dict[str, Any],
) -> tuple[str | None, str | None]:
    mpi_cfg = pixi_cfg
    runtime_pixi = runtime.get('pixi')
    if isinstance(runtime_pixi, dict):
        if 'mpi' in runtime_pixi:
            mpi_cfg = {'mpi': runtime_pixi.get('mpi')}
    return _get_mpi_settings(pixi_cfg=mpi_cfg)


def _coerce_optional_bool(
    value: Any,
    *,
    field_name: str,
) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in ('true', 'yes', 'on', '1'):
            return True
        if candidate in ('false', 'no', 'off', '0'):
            return False
        if candidate in ('', 'none', 'null', 'dynamic'):
            return None
    raise ValueError(f'{field_name} must be a boolean if provided')


def _resolve_deploy_permissions(
    *,
    config: dict[str, Any],
    runtime: dict[str, Any],
    machine_config: ConfigParser,
) -> tuple[str | None, bool, bool]:
    """Resolve shared-deployment permission settings.

    Priority:
      1. runtime['permissions'] (hooks)
      2. config['permissions']
      3. merged machine config [deploy]

    If no group is resolved, permission updates are skipped.  Returns the
    group and whether deployed files are world-readable and stay writable
    by their owner.
    """

    runtime_permissions = runtime.get('permissions')
    if runtime_permissions is None:
        runtime_permissions = {}
    if not isinstance(runtime_permissions, dict):
        raise ValueError('runtime.permissions must be a mapping if provided')

    config_permissions = config.get('permissions')
    if config_permissions is None:
        config_permissions = {}
    if not isinstance(config_permissions, dict):
        raise ValueError('permissions section must be a mapping if provided')

    group = _normalize_optional_token(runtime_permissions.get('group'))
    if group is None:
        group = _normalize_optional_token(config_permissions.get('group'))
    if group is None and machine_config.has_option('deploy', 'group'):
        group = _normalize_optional_token(
            machine_config.get('deploy', 'group')
        )

    world_readable = _coerce_optional_bool(
        runtime_permissions.get('world_readable'),
        field_name='runtime.permissions.world_readable',
    )
    if world_readable is None:
        world_readable = _coerce_optional_bool(
            config_permissions.get('world_readable'),
            field_name='permissions.world_readable',
        )
    if world_readable is None and machine_config.has_option(
        'deploy', 'world_readable'
    ):
        world_readable = machine_config.getboolean('deploy', 'world_readable')

    owner_writable = _coerce_optional_bool(
        runtime_permissions.get('owner_writable'),
        field_name='runtime.permissions.owner_writable',
    )
    if owner_writable is None:
        owner_writable = _coerce_optional_bool(
            config_permissions.get('owner_writable'),
            field_name='permissions.owner_writable',
        )
    if owner_writable is None and machine_config.has_option(
        'deploy', 'owner_writable'
    ):
        owner_writable = machine_config.getboolean('deploy', 'owner_writable')

    return (
        group,
        True if world_readable is None else world_readable,
        False if owner_writable is None else owner_writable,
    )


def _apply_deploy_permissions(
    *,
    repo_root: str,
    prefix: str,
    extra_prefixes: list[str] | None,
    load_script_paths: list[str],
    spack_paths: list[str],
    shared_artifacts: SharedDeployArtifacts,
    group: str | None,
    world_readable: bool,
    owner_writable: bool,
    logger: logging.Logger,
) -> None:
    """Apply post-deploy file permissions when configured.

    Unless ``owner_writable``, the deployed environments (the shared base,
    pixi prefixes and Spack checkouts) are made read-only for their owner as
    well, except where they lie inside the repo checkout.  Load scripts and
    other shared artifacts stay owner-writable, since later deployments and
    hooks update them in place.
    """

    if group is None:
        logger.info('Skipping deploy permission update: no group configured.')
        return

    prefix_abs = os.path.abspath(
        os.path.expanduser(os.path.expandvars(str(prefix)))
    )
    logger.info(
        'Updating deployment permissions: group=%s world_readable=%s '
        'owner_writable=%s',
        group,
        world_readable,
        owner_writable,
    )

    # A declared shared base absorbs permission management for any descendant
    # artifacts, so we update it first and then only handle out-of-tree paths.
    shared_base_path = _normalize_permission_path(shared_artifacts.base_path)
    if shared_base_path is not None:
        update_permissions(
            shared_base_path,
            group,
            show_progress=True,
            group_writable=False,
            other_readable=world_readable,
            recursive=True,
            owner_writable=_keeps_owner_write(
                shared_base_path, owner_writable, repo_root
            ),
        )

    prefixes = [prefix_abs]
    if extra_prefixes:
        for extra_prefix in extra_prefixes:
            extra_prefix_abs = _normalize_permission_path(extra_prefix)
            if (
                extra_prefix_abs is not None
                and extra_prefix_abs not in prefixes
            ):
                prefixes.append(extra_prefix_abs)

    permission_roots = [
        (path, _keeps_owner_write(path, owner_writable, repo_root))
        for path in prefixes
    ]
    permission_roots.extend(
        (path, True) for path in shared_artifacts.managed_dirs
    )
    permission_roots = [
        (path, root_owner_writable)
        for path, root_owner_writable in dict(permission_roots).items()
        if not _permission_path_is_within(path, shared_base_path)
    ]

    for managed_prefix, root_owner_writable in permission_roots:
        update_permissions(
            managed_prefix,
            group,
            group_writable=False,
            other_readable=world_readable,
            recursive=False,
            owner_writable=root_owner_writable,
        )

    # (path, whether it is part of a deployed environment), in the order
    # they are updated
    candidates: list[tuple[str | None, bool]] = [
        (_normalize_permission_path(path), False) for path in load_script_paths
    ]
    for managed_prefix in prefixes:
        prefix_path = Path(managed_prefix)
        if prefix_path.is_dir():
            candidates.extend(
                (str(path), True) for path in prefix_path.iterdir()
            )
        elif prefix_path.exists():
            candidates.append((managed_prefix, True))
    candidates.extend(
        (_normalize_permission_path(path), True) for path in spack_paths
    )
    candidates.extend(
        (_normalize_permission_path(path), False)
        for path in shared_artifacts.managed_recursive_dirs
        + shared_artifacts.managed_files
    )

    writable_paths: list[str] = []
    read_only_paths: list[str] = []
    for path, deployed in candidates:
        if path is None or _permission_path_is_within(path, shared_base_path):
            continue
        if deployed and not _keeps_owner_write(
            path, owner_writable, repo_root
        ):
            read_only_paths.append(path)
        else:
            writable_paths.append(path)

    for managed_paths, paths_owner_writable in (
        (writable_paths, True),
        (read_only_paths, False),
    ):
        managed_paths = list(dict.fromkeys(managed_paths))
        if managed_paths:
            update_permissions(
                managed_paths,
                group,
                show_progress=True,
                group_writable=False,
                other_readable=world_readable,
                recursive=True,
                owner_writable=paths_owner_writable,
            )

    root_group_writable_dirs = [
        path
        for path in (
            _normalize_permission_path(path)
            for path in shared_artifacts.root_group_writable_dirs
        )
        if path is not None
    ]
    root_group_writable_dirs = list(dict.fromkeys(root_group_writable_dirs))

    if root_group_writable_dirs:
        update_permissions(
            root_group_writable_dirs,
            group,
            show_progress=True,
            group_writable=True,
            other_readable=world_readable,
            recursive=False,
        )


def _keeps_owner_write(
    path: str, owner_writable: bool, repo_root: str
) -> bool:
    """Whether a deployed path keeps owner write: a deployment inside the
    repo checkout is the developer's own, so it always does."""
    return owner_writable or _permission_path_is_within(
        path, _normalize_permission_path(repo_root)
    )


def _normalize_permission_path(path: str | None) -> str | None:
    if path is None:
        return None
    return os.path.abspath(os.path.expanduser(os.path.expandvars(str(path))))


def _permission_path_is_within(
    path: str,
    base_path: str | None,
) -> bool:
    if base_path is None:
        return False

    normalized_path = _normalize_permission_path(path)
    if normalized_path is None:
        return False

    try:
        return os.path.commonpath([normalized_path, base_path]) == base_path
    except ValueError:
        return False


def _get_deployed_spack_paths(
    *,
    spack_results: list[SpackDeployResult],
    spack_software_env: SpackSoftwareEnvResult | None,
) -> list[str]:
    """Return absolute base Spack checkout paths for deployed envs."""

    paths = [result.spack_path for result in spack_results]

    if spack_software_env is not None:
        paths.append(spack_software_env.spack_path)

    return list(dict.fromkeys(paths))


def _normalize_optional_token(value: Any) -> str | None:
    """Normalize optional string-ish config/CLI values.

    Treats common sentinels as None: '', 'none', 'null', 'dynamic'.
    """

    if value is None:
        return None

    candidate = str(value).strip()
    if not candidate:
        return None

    if candidate.lower() in ('none', 'null', 'dynamic'):
        return None

    return candidate


def _normalize_optional_tokens(value: Any) -> list[str] | None:
    """Normalize a CLI/config value into a list of strings.

    Accepts:
      - None
      - a single string
      - a list/tuple of strings

    Treats '', 'none', 'null', 'dynamic' as empty/None.
    """

    if value is None:
        return None

    if isinstance(value, (list, tuple)):
        tokens: list[str] = []
        for item in value:
            t = _normalize_optional_token(item)
            if t is not None:
                tokens.append(t)
        return tokens or None

    token = _normalize_optional_token(value)
    if token is None:
        return None
    return [token]


def _normalize_string_list(value: Any, *, field_name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        candidate = value.strip()
        if not candidate:
            return []
        return [candidate]
    if isinstance(value, list):
        normalized: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError(f'{field_name} entries must be strings')
            candidate = item.strip()
            if not candidate:
                continue
            normalized.append(candidate)
        return normalized
    raise ValueError(f'{field_name} must be a string or list of strings')


def _sanitize_script_tag(value: str) -> str:
    """Make a filesystem-safe token for use in script filenames."""

    v = str(value).strip()
    if not v:
        return 'unknown'

    out_chars: list[str] = []
    for ch in v:
        if ch.isalnum() or ch in ('-', '_', '.'):
            out_chars.append(ch)
        else:
            out_chars.append('_')

    tag = ''.join(out_chars)
    while '__' in tag:
        tag = tag.replace('__', '_')
    return tag.strip('_') or 'unknown'


def _format_token_list(tokens: list[str]) -> str:
    """Format tokens for human-readable error messages."""

    return ', '.join(f"'{token}'" for token in tokens)


def _derive_machine_default_mpis(
    *,
    compilers: list[str],
    machine: str | None,
    machine_config: ConfigParser,
) -> tuple[list[str] | None, list[str]]:
    """Derive per-compiler MPI defaults from machine config."""

    derived: list[str] = []
    missing_mpi_details: list[str] = []

    for compiler in compilers:
        compiler_underscore = compiler.replace('-', '_')
        mpi_key = f'mpi_{compiler_underscore}'
        if machine is None:
            missing_mpi_details.append(
                f'{compiler} (no machine selected to read [deploy] defaults)'
            )
            continue

        if machine_config.has_option('deploy', mpi_key):
            mpi_val = _normalize_optional_token(
                machine_config.get('deploy', mpi_key)
            )
            if mpi_val is None:
                missing_mpi_details.append(
                    f'{compiler} ([deploy] {mpi_key} is empty)'
                )
                continue
        elif machine_config.has_option('deploy', 'mpi'):
            mpi_val = _normalize_optional_token(
                machine_config.get('deploy', 'mpi')
            )
            if mpi_val is None:
                missing_mpi_details.append(
                    f'{compiler} ([deploy] mpi is empty)'
                )
                continue
        else:
            missing_mpi_details.append(
                f'{compiler} (missing [deploy] {mpi_key} and [deploy] mpi)'
            )
            continue

        derived.append(mpi_val)

    if missing_mpi_details:
        return None, missing_mpi_details

    return derived or None, []


def _resolve_toolchain_pairs(
    *,
    config: dict[str, Any],
    runtime: dict[str, Any],
    machine: str | None,
    machine_config: ConfigParser,
    args: argparse.Namespace,
    quiet: bool,
) -> list[tuple[str, str]]:
    """Resolve toolchain compiler/MPI pairs.

    Priority order for each dimension:
        1. CLI flags (--compiler/--mpi)
        2. runtime overrides from hooks (runtime['toolchain'])
        3. rendered deploy/config.yaml.j2 (config['toolchain'])
        4. merged machine config [deploy] when a machine is selected

    Pairing rules:
        - If both lists have the same length, they are zipped.
        - If one list has length 1, it is broadcast across the other.
        - If MPI is omitted, default MPI is resolved per-compiler via:
                mpi_<compiler> (preferred), else mpi.

    If no compiler is resolved, returns an empty list.
    """

    # 1) CLI
    cli_compilers = _normalize_optional_tokens(getattr(args, 'compiler', None))
    cli_mpis = _normalize_optional_tokens(getattr(args, 'mpi', None))
    compiler_from_cli = cli_compilers is not None

    # 2) runtime overrides (set by hooks)
    rt_toolchain = runtime.get('toolchain')
    rt_compilers = None
    rt_mpis = None
    if isinstance(rt_toolchain, dict):
        rt_compilers = _normalize_optional_tokens(rt_toolchain.get('compiler'))
        rt_mpis = _normalize_optional_tokens(rt_toolchain.get('mpi'))

    # 3) rendered config
    cfg_toolchain = config.get('toolchain')
    cfg_compilers = None
    cfg_mpis = None
    if isinstance(cfg_toolchain, dict):
        cfg_compilers = _normalize_optional_tokens(
            cfg_toolchain.get('compiler')
        )
        cfg_mpis = _normalize_optional_tokens(cfg_toolchain.get('mpi'))

    compilers = cli_compilers or rt_compilers or cfg_compilers
    mpis = cli_mpis or rt_mpis or cfg_mpis

    # 4) machine-config defaults (only meaningful when a machine is selected)
    if (
        machine is not None
        and compilers is None
        and machine_config.has_option('deploy', 'compiler')
    ):
        default_comp = _normalize_optional_token(
            machine_config.get('deploy', 'compiler')
        )
        compilers = [default_comp] if default_comp else None

    if not compilers:
        # pixi-only deployments can legitimately skip toolchain
        return []

    missing_mpi_details: list[str] = []
    if mpis is None:
        mpis, missing_mpi_details = _derive_machine_default_mpis(
            compilers=compilers,
            machine=machine,
            machine_config=machine_config,
        )

    if not mpis:
        requested_compilers = _format_token_list(compilers)
        msg = 'Toolchain MPI library is not set.'
        if missing_mpi_details:
            machine_msg = (
                f" Machine: '{machine}'."
                if machine is not None
                else ' No machine was selected.'
            )
            unresolved = '; '.join(missing_mpi_details)
            msg = (
                'Toolchain MPI library is not set for all requested '
                f'compilers. Requested compiler(s): {requested_compilers}.'
                f'{machine_msg} Unresolved compiler/MPI settings: '
                f'{unresolved}.'
            )
        msg = (
            f'{msg} Provide --mpi (or set toolchain.mpi), or set [deploy] '
            'mpi_<compiler> (or mpi) in machine config.'
        )
        if compiler_from_cli and cli_mpis is None:
            raise ValueError(msg)
        if not quiet:
            print(f'Warning: {msg}')
        return []

    # Pairing
    if len(compilers) == len(mpis):
        return list(zip(compilers, mpis, strict=False))

    if len(compilers) == 1 and len(mpis) > 1:
        return [(compilers[0], mpi) for mpi in mpis]

    if len(mpis) == 1 and len(compilers) > 1:
        return [(compiler, mpis[0]) for compiler in compilers]

    raise ValueError(
        'Cannot pair compilers and MPI libraries: got '
        f'{len(compilers)} compiler(s) and {len(mpis)} mpi value(s). '
        'Provide equal-length lists, or a single value for one side to '
        'broadcast across the other.'
    )


def _get_pixi_executable(pixi: str | None) -> str:
    if not pixi:
        raise ValueError(
            'pixi executable must be passed explicitly to mache deploy run.'
        )

    pixi = os.path.abspath(os.path.expanduser(pixi))
    if not os.path.exists(pixi):
        raise FileNotFoundError(f'pixi executable not found: {pixi}')
    return pixi


def _stage_pixi_executable(*, prefix: str, pixi_exe: str) -> str:
    """Copy the pixi executable into the deployed prefix for shared reuse."""

    prefix_abs = os.path.abspath(
        os.path.expanduser(os.path.expandvars(prefix))
    )
    staged_pixi = os.path.join(prefix_abs, 'bin', 'pixi')
    staged_dir = os.path.dirname(staged_pixi)
    os.makedirs(staged_dir, exist_ok=True)

    source_pixi = os.path.abspath(os.path.expanduser(pixi_exe))
    if os.path.abspath(staged_pixi) != source_pixi:
        shutil.copy2(source_pixi, staged_pixi)

    current_mode = os.stat(staged_pixi).st_mode
    os.chmod(staged_pixi, current_mode | 0o111)
    return staged_pixi


def _stage_target_load_snippet(*, prefix: str) -> str:
    """Copy the optional target load snippet into the deployed prefix."""

    source_path = os.path.join(
        os.path.abspath(os.getcwd()),
        'deploy',
        'load.sh',
    )
    if not os.path.isfile(source_path):
        return ''

    prefix_abs = os.path.abspath(
        os.path.expanduser(os.path.expandvars(prefix))
    )
    staged_snippet = os.path.join(
        prefix_abs,
        'share',
        'mache',
        'deploy',
        'load.sh',
    )
    os.makedirs(os.path.dirname(staged_snippet), exist_ok=True)
    shutil.copy2(source_path, staged_snippet)
    return staged_snippet


def _resolve_rendered_load_script_pixi_exe(
    *,
    mode: str,
    configured_path: str,
    prefix: str,
    pixi_exe: str,
) -> str:
    """Resolve the pixi executable path used by a generated load script."""

    if mode == 'shared':
        return _stage_pixi_executable(prefix=prefix, pixi_exe=pixi_exe)
    if mode == 'path':
        return ''
    return configured_path


def _write_load_script(
    *,
    load_script_name: str,
    prefix: str,
    login_env: dict[str, str] | None,
    pixi_exe: str,
    branch_path: str | None,
    load_script_pixi_exe: dict[str, str],
    software: str,
    software_version: str,
    runtime_version_cmd: str | None,
    machine: str | None,
    compute_pixi_mpi: str | None,
    toolchain_compiler: str | None,
    toolchain_mpi: str | None,
    spack_library_view: str | None,
    spack_activation: str,
) -> str:
    """
    Write a simple "load" script for activating the pixi environment.

    Unlike conda, pixi doesn't currently have a universally supported way to
    "activate" into the *current* shell without eval/shell-hook support.
    The generated script is intended to be *sourced* (not executed) so that
    it can use ``pixi shell-hook`` + ``eval`` to activate the environment in
    the calling shell.
    """

    prefix_abs = os.path.abspath(
        os.path.expanduser(os.path.expandvars(prefix))
    )
    pixi_toml = os.path.join(prefix_abs, 'pixi.toml')
    compute_pixi_exe = _resolve_rendered_load_script_pixi_exe(
        mode=load_script_pixi_exe['mode'],
        configured_path=load_script_pixi_exe['path'],
        prefix=prefix_abs,
        pixi_exe=pixi_exe,
    )
    compute_target_load_snippet = _stage_target_load_snippet(prefix=prefix_abs)
    login_prefix_abs = ''
    login_pixi_toml = ''
    login_pixi_mpi = ''
    login_pixi_exe = ''
    login_target_load_snippet = ''
    if login_env is not None:
        login_prefix_abs = os.path.abspath(
            os.path.expanduser(os.path.expandvars(login_env['prefix']))
        )
        login_pixi_toml = os.path.join(login_prefix_abs, 'pixi.toml')
        login_pixi_mpi = str(login_env['mpi'])
        if login_prefix_abs == prefix_abs:
            login_pixi_exe = compute_pixi_exe
            login_target_load_snippet = compute_target_load_snippet
        else:
            login_pixi_exe = _resolve_rendered_load_script_pixi_exe(
                mode=load_script_pixi_exe['mode'],
                configured_path=load_script_pixi_exe['path'],
                prefix=login_prefix_abs,
                pixi_exe=pixi_exe,
            )
            login_target_load_snippet = _stage_target_load_snippet(
                prefix=login_prefix_abs
            )

    if toolchain_compiler and toolchain_mpi:
        if machine is None:
            raise ValueError(
                'Cannot include toolchain in load script name without machine.'
                ' Set a machine in deploy/config.yaml.j2 or pass --machine.'
            )
        machine_tag = _sanitize_script_tag(machine)
        compiler_tag = _sanitize_script_tag(toolchain_compiler)
        mpi_tag = _sanitize_script_tag(toolchain_mpi)
        script_path = (
            f'{load_script_name}_{machine_tag}_{compiler_tag}_{mpi_tag}.sh'
        )
    else:
        script_path = f'{load_script_name}.sh'

    template_text = (
        resources.files(__package__)
        .joinpath('templates/load.sh.j2')
        .read_text(encoding='utf-8')
    )
    tmpl = Template(template_text, keep_trailing_newline=True)

    software_upper = software.upper().replace('-', '_')

    rendered = tmpl.render(
        software=software,
        software_upper=software_upper,
        prefix=prefix_abs,
        pixi_toml=pixi_toml,
        compute_pixi_exe=compute_pixi_exe,
        compute_target_load_snippet=compute_target_load_snippet,
        branch_path=branch_path or '',
        software_version=software_version,
        runtime_version_cmd_sh=shlex.quote(runtime_version_cmd or ''),
        machine=machine or '',
        load_script=os.path.abspath(script_path),
        compute_pixi_mpi=compute_pixi_mpi or '',
        login_prefix=login_prefix_abs,
        login_pixi_toml=login_pixi_toml,
        login_pixi_mpi=login_pixi_mpi,
        login_pixi_exe=login_pixi_exe,
        login_target_load_snippet=login_target_load_snippet,
        toolchain_compiler=toolchain_compiler or '',
        toolchain_mpi=toolchain_mpi or '',
        spack_library_view=spack_library_view or '',
        spack_activation=spack_activation,
    )

    os.makedirs(prefix_abs, exist_ok=True)
    with open(script_path, 'w', encoding='utf-8') as file_handle:
        file_handle.write(rendered)

    # Intentionally *not* executable: developers should `source` this script.
    # Also clear any existing exec bits from previous generations.
    os.chmod(script_path, 0o644)
    return script_path


def _write_load_scripts(
    *,
    load_script_name: str,
    prefix: str,
    login_env: dict[str, str] | None,
    pixi_exe: str,
    branch_path: str | None,
    load_script_pixi_exe: dict[str, str],
    software: str,
    software_version: str,
    runtime_version_cmd: str | None,
    machine: str | None,
    compute_pixi_mpi: str | None,
    toolchain_pairs: list[tuple[str, str]],
    spack_results: Any,
    spack_software_env: Any,
    quiet: bool,
) -> list[str]:
    """Write one load script per toolchain pair, or a single default script."""

    software_setup = ''
    if spack_software_env is not None:
        software_setup = str(
            getattr(spack_software_env, 'path_setup', '') or ''
        )

    spack_snippet_by_pair: dict[tuple[str, str], str] = {}
    spack_view_by_pair: dict[tuple[str, str], str] = {}
    if spack_results is not None:
        for result in spack_results:
            key = (result.compiler, result.mpi)
            spack_snippet_by_pair[key] = result.load_activation
            spack_view_by_pair[key] = result.view_path

    paths: list[str] = []
    if toolchain_pairs:
        for compiler, mpilib in toolchain_pairs:
            spack_activation = spack_snippet_by_pair.get(
                (compiler, mpilib), ''
            )
            spack_library_view = spack_view_by_pair.get((compiler, mpilib), '')

            combined_spack = ''
            if software_setup:
                combined_spack += software_setup.rstrip() + '\n'
            if spack_activation:
                combined_spack += spack_activation.rstrip() + '\n'

            paths.append(
                _write_load_script(
                    load_script_name=load_script_name,
                    prefix=prefix,
                    login_env=login_env,
                    pixi_exe=pixi_exe,
                    branch_path=branch_path,
                    load_script_pixi_exe=load_script_pixi_exe,
                    software=software,
                    software_version=software_version,
                    runtime_version_cmd=runtime_version_cmd,
                    machine=machine,
                    compute_pixi_mpi=compute_pixi_mpi,
                    toolchain_compiler=compiler,
                    toolchain_mpi=mpilib,
                    spack_library_view=spack_library_view,
                    spack_activation=combined_spack,
                )
            )
    else:
        combined_spack = ''
        if software_setup:
            combined_spack += software_setup.rstrip() + '\n'
        paths.append(
            _write_load_script(
                load_script_name=load_script_name,
                prefix=prefix,
                login_env=login_env,
                pixi_exe=pixi_exe,
                branch_path=branch_path,
                load_script_pixi_exe=load_script_pixi_exe,
                software=software,
                software_version=software_version,
                runtime_version_cmd=runtime_version_cmd,
                machine=machine,
                compute_pixi_mpi=compute_pixi_mpi,
                toolchain_compiler=None,
                toolchain_mpi=None,
                spack_library_view=None,
                spack_activation=combined_spack,
            )
        )

    if not quiet:
        for p in paths:
            print(f'Wrote load script: {p}')

    return paths


def _read_pins(pins_path: str) -> ConfigParser:
    """Read pins configuration from a file."""
    pins = ConfigParser()
    pins.read(pins_path)
    return pins


def _add_pins_to_replacements(
    replacements: dict[str, Any],
    pins: ConfigParser,
    sections: list[str],
) -> None:
    """Convert a ConfigParser section into a Jinja2 replacements mapping."""
    for section in sections:
        if section not in pins:
            continue
        section_obj = pins[section]
        replacements.update(
            {key: str(section_obj[key]) for key in section_obj}
        )


def _render_config_yaml(
    template_path: str,
    replacements: dict[str, Any],
) -> dict:
    """Render a YAML Jinja2 template and parse the resulting YAML."""
    with open(template_path, 'r', encoding='utf-8') as file_handle:
        config_tmpl = Template(file_handle.read())
    rendered = config_tmpl.render(**replacements)
    return safe_load(rendered)


def _is_deploy_enabled(config: dict) -> bool:
    """Return True if deploy is enabled in the rendered config."""
    pixi_config = config.get('pixi', {})
    if 'deploy' not in pixi_config:
        raise ValueError(
            "'deploy' not found in [pixi] section of deploy/config.yaml.j2"
        )
    return bool(pixi_config.get('deploy'))


def _write_pixi_toml(
    template_path: str,
    replacements: dict[str, Any],
    output_dir: str,
) -> None:
    with open(template_path, 'r', encoding='utf-8') as file_handle:
        pixi_tmpl = Template(file_handle.read())
    rendered = pixi_tmpl.render(**replacements)

    os.makedirs(output_dir, exist_ok=True)
    output_path = os.path.join(output_dir, 'pixi.toml')
    with open(output_path, 'w', encoding='utf-8') as file_handle:
        file_handle.write(rendered)


def _pixi_install(
    pixi_exe: str,
    project_dir: str,
    recreate: bool,
    log_filename: str,
    quiet: bool,
    attach_environments: bool = False,
) -> None:
    project_dir = os.path.abspath(project_dir)

    pixi_dir = os.path.join(project_dir, '.pixi')
    if recreate and os.path.exists(pixi_dir):
        shutil.rmtree(pixi_dir)

    # A shared environment must live in its prefix, where other users load
    # it and permissions are set, even if the deployer's own pixi config
    # detaches environments.  Other environments follow that config.
    _write_bootstrap_pixi_config(
        bootstrap_dir=Path(project_dir),
        attach_environments=attach_environments,
    )

    # build_pixi_env() pins PIXI_CACHE_DIR to a local disk by default (see
    # default_pixi_cache_dir()) to suppress parallel-filesystem warnings on
    # HPC. Users/admins can override it by setting PIXI_CACHE_DIR before
    # invoking the deploy script.
    cmd = [pixi_exe, 'install']
    check_call(
        cmd,
        log_filename=log_filename,
        quiet=quiet,
        cwd=project_dir,
        env=build_pixi_env(),
    )


def _get_mpi_settings(
    pixi_cfg: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Determine MPI-related template replacements.

    Returns
    -------
    mpi : str or None
        The conda package name for MPI (e.g. "mpich", "openmpi", or "nompi").
    mpi_prefix : str or None
        The conda-forge variant prefix used in build-string selectors
        (e.g. "nompi", "mpi_mpich", "mpi_openmpi").
    """

    if 'mpi' not in pixi_cfg:
        return None, None

    mpi = _normalize_optional_token(pixi_cfg.get('mpi'))
    if mpi is None:
        return None, None

    mpi = mpi.lower()
    if any(ch.isspace() for ch in mpi):
        raise ValueError(
            "'mpi' in [pixi] section of deploy/config.yaml.j2 must not "
            'contain whitespace'
        )

    # Conda-forge build-string prefixes:
    #   - nompi -> "nompi"
    #   - hpc   -> "hpc"
    #   - otherwise -> "mpi_<mpi>" (e.g. mpi_mpich, mpi_openmpi)
    if mpi in ('nompi', 'hpc'):
        mpi_prefix = mpi
    else:
        mpi_prefix = f'mpi_{mpi}'

    return mpi, mpi_prefix


def _install_software_in_dev_mode(
    *,
    pixi_exe: str,
    prefix: str,
    log_filename: str,
    quiet: bool,
) -> None:
    """Install the target software in development mode into the pixi env."""
    prefix_pixi_toml = os.path.join(os.path.abspath(prefix), 'pixi.toml')
    pixi_shell_hook_prefix = build_pixi_shell_hook_prefix(
        pixi_exe=pixi_exe,
        pixi_toml=prefix_pixi_toml,
    )

    cmd_install_software = (
        f'{pixi_shell_hook_prefix} '
        f'pip install --no-deps --no-build-isolation -e .'
    )

    check_call(
        cmd_install_software,
        log_filename=log_filename,
        quiet=quiet,
        env=build_pixi_env(),
    )
