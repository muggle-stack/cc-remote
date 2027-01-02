"""Real temporary-tree retirement with stubbed OS/health observations; no model."""
from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib

import pytest

from deploy import cleanup, release_retention as retention
from deploy.install_lock import acquire_install_lock

SERVICE_DEPENDENCIES = retention.service_dependencies


@pytest.fixture(params=['environment-file', 'environment', 'plist'])
def timezone_service(tmp_path, request):
    root = tmp_path.resolve()

    def write(environment):
        if request.param == 'plist':
            path = root / 'timezone.plist'
            path.write_bytes(plistlib.dumps({
                'ProgramArguments': ['/usr/bin/true'], 'EnvironmentVariables': environment,
            }))
        else:
            path = root / 'timezone.service'
            if request.param == 'environment-file':
                env = root / 'timezone.env'
                env.write_text(''.join(f'{key}={json.dumps(value)}\n'
                                       for key, value in environment.items()))
                settings = f'EnvironmentFile={env}\n'
            else:
                settings = ''.join(f'Environment={json.dumps(f"{key}={value}")}\n'
                                   for key, value in environment.items())
            path.write_text('[Service]\nExecStart=/usr/bin/true\n' + settings)
        return path

    return write


@pytest.mark.parametrize('timezone', [
    'America/Los_Angeles', ':America/Los_Angeles', 'Etc/GMT+8',
    'EST5EDT,M3.2.0/2,M11.1.0/2', '<-02>+2<-01>,M3.5.0/-1,M10.5.0/0', '', 'UTC0',
])
def test_timezone_configuration_allows_service_inspection(tmp_path, timezone_service, timezone):
    unit = timezone_service({'TZ': timezone})
    assert retention.inspect_service_files({unit}, [tmp_path.resolve() / 'unused']) == []


@pytest.mark.parametrize('reference', ['absolute', 'colon-absolute', 'default-zone', 'custom-zone', 'posix-rules'])
def test_timezone_files_retain_their_release(tmp_path, monkeypatch, timezone_service, reference):
    root = tmp_path.resolve()
    old = root / 'old release'
    old.mkdir()
    payload = old / 'timezone data'
    payload.write_text('installed timezone bytes')
    if reference == 'absolute':
        environment = {'TZ': str(payload)}
    elif reference == 'colon-absolute':
        alias = root / 'timezone alias'
        alias.symlink_to(payload)
        environment = {'TZ': ':' + str(alias)}
    else:
        directory = root / 'zoneinfo'
        name = 'posixrules' if reference == 'posix-rules' else 'America/Los_Angeles'
        alias = directory / name
        alias.parent.mkdir(parents=True)
        alias.symlink_to(payload)
        environment = {'TZ': 'EST5EDT' if reference == 'posix-rules' else name}
        if reference == 'default-zone':
            monkeypatch.setattr(retention, 'DEFAULT_TZDIR', directory)
        else:
            environment['TZDIR'] = str(directory)
    unit = timezone_service(environment)
    assert retention.inspect_service_files({unit}, [old]) == [str(old)]
    reviewed = {unit: unit.read_bytes()}
    if unit.suffix == '.service' and (root / 'timezone.env').exists():
        env = root / 'timezone.env'
        reviewed[env] = env.read_bytes()
    assert retention.inspect_service_files(set(reviewed), [old], observed_inputs=reviewed) == [str(old)]


def test_empty_timezone_directory_uses_system_zoneinfo(tmp_path, monkeypatch, timezone_service):
    root = tmp_path.resolve()
    old = root / 'old'
    old.mkdir()
    payload = old / 'timezone'
    payload.write_text('installed timezone bytes')
    directory = root / 'zoneinfo'
    alias = directory / 'America/Los_Angeles'
    alias.parent.mkdir(parents=True)
    alias.symlink_to(payload)
    monkeypatch.setattr(retention, 'DEFAULT_TZDIR', directory)
    unit = timezone_service({'TZ': 'America/Los_Angeles', 'TZDIR': ''})
    assert retention.inspect_service_files({unit}, [old]) == [str(old)]


def test_timezone_inspection_keeps_unrelated_relative_paths_strict(tmp_path, timezone_service):
    unit = timezone_service({'TZ': 'America/Los_Angeles', 'CONFIG': 'relative/path'})
    with pytest.raises(ValueError, match='ambiguous service paths'):
        retention.inspect_service_files({unit}, [tmp_path.resolve() / 'unused'])


@pytest.mark.parametrize('key', list(retention.SYSTEMD_DIRECTORIES))
@pytest.mark.parametrize('reviewed', [False, True])
def test_systemd_directory_names_keep_their_actual_runtime(tmp_path, monkeypatch, key, reviewed):
    root = tmp_path.resolve()
    old = root / 'old'
    old.mkdir()
    directory = root / 'managed'
    directory.mkdir()
    (directory / 'worker').symlink_to(old)
    monkeypatch.setitem(retention.SYSTEMD_DIRECTORIES, key, directory)
    monkeypatch.setattr(retention, 'SYSTEMD_SYSTEM_ROOTS', (root,))
    unit = root / 'system.service'
    unit.write_bytes(b'[Service]\nExecStart=/usr/bin/true\n' + key + b'=worker/nested\n')
    kwargs = {'observed_inputs': {unit: unit.read_bytes()}} if reviewed else {}
    assert retention.inspect_service_files({unit}, [old], **kwargs) == [str(old)]


@pytest.mark.parametrize('value', ['/absolute', '../escape', 'foo/../escape', '%i/path', '$ROOT/path', 'a:b'])
def test_dynamic_systemd_directory_names_require_inspection(tmp_path, value):
    unit = tmp_path.resolve() / 'system.service'
    unit.write_text('[Service]\nRuntimeDirectory=' + value + '\n')
    with pytest.raises(ValueError, match='explicit retention inventory'):
        retention.inspect_service_files({unit}, [])


@pytest.mark.parametrize('path', ['/run/user/1000/systemd/transient/helper.service',
                                 '/etc/systemd/user/helper.service', '/custom/unit-path/helper.service'])
def test_directory_directives_never_assume_a_user_managers_prefix(path):
    with pytest.raises(ValueError, match='directory environment'):
        retention.systemd_directory_paths(b'RuntimeDirectory', 'helper', Path(path))
    assert retention.systemd_directory_paths(b'RuntimeDirectory', '', Path(path)) == set()


@pytest.mark.parametrize('directory', ['relative/zoneinfo', 'zoneinfo', '${TZ_ROOT}/zoneinfo'])
def test_unresolved_timezone_directory_defers_retirement(tmp_path, timezone_service, directory):
    unit = timezone_service({'TZ': 'America/Los_Angeles', 'TZDIR': directory})
    with pytest.raises(ValueError, match='explicit retention inventory'):
        retention.inspect_service_files({unit}, [tmp_path.resolve() / 'unused'])


@pytest.mark.parametrize('variable', ['TZ', 'TZDIR'])
def test_inherited_timezone_requires_review(tmp_path, variable):
    unit = tmp_path.resolve() / 'timezone.service'
    unit.write_text(f'[Service]\nExecStart=/usr/bin/true\nPassEnvironment={variable}\n')
    with pytest.raises(ValueError, match='inherited service timezone'):
        retention.inspect_service_files({unit}, [])
    observed = {unit: unit.read_bytes()}
    with pytest.raises(ValueError, match='inherited service timezone'):
        retention.inspect_service_files({unit}, [], observed_inputs=observed)
    assert retention.inspect_service_files({unit}, [], observed_inputs=observed,
                                           approved_inputs=frozenset({unit})) == []


@pytest.mark.parametrize('platform', ['linux', 'darwin'])
def test_default_installer_templates_pass_actual_service_scanner(tmp_path, platform):
    root = tmp_path.resolve() / 'install'
    root.mkdir()
    config = root / 'config'
    config.mkdir()
    (config / 'wrapper.env').write_text('')
    (config / 'device.env').write_text('')
    source = Path(retention.__file__).parent
    if platform == 'linux':
        text = (source / 'cc-remote-wrapper.service').read_text()
        text = text.replace('/path/to/cc-remote', str(root)).replace('/etc/cc-remote', str(config))
        path = root / 'wrapper.service'
    else:
        text = (source / 'com.muggle.cc-remote.wrapper.plist.in').read_text()
        for name in ['CURRENT', 'HOME', 'CLAUDE_WORK_ROOT', 'CODEX_WORK_ROOT', 'LOG_DIR']:
            text = text.replace('__' + name + '__', str(root))
        path = root / 'wrapper.plist'
    path.write_text(text)
    assert retention.inspect_service_files({path}, [root / 'unused']) == []


@pytest.mark.parametrize('kind', ['append', 'file', 'truncate'])
def test_systemd_typed_log_paths_retain_their_release(tmp_path, kind):
    old = tmp_path.resolve() / 'old'
    old.mkdir()
    unit = tmp_path.resolve() / 'worker.service'
    unit.write_text(f'[Service]\nExecStart=/usr/bin/true\nStandardOutput={kind}:{old}/out.log\n')
    assert retention.inspect_service_files({unit}, [old]) == [str(old)]


def test_dormant_native_account_configuration_retains_its_runtime(tmp_path, monkeypatch):
    from deploy import work_registry_snapshot
    home = tmp_path.resolve()
    state = home / 'state'
    state.mkdir()
    account = home / 'codex-account'
    account.mkdir()
    old = home / 'old'
    old.mkdir()
    alias = home / 'account runtime'
    alias.symlink_to(old)
    (state / 'codex-readiness.json').write_text(json.dumps({'profiles': [{'home': str(account)}]}))
    config = account / 'config.toml'
    config.write_text(f'[mcp_servers.cc_remote_tasks]\ncwd = "{alias}"\n')
    monkeypatch.setattr(work_registry_snapshot, 'resolve_wrapper_state_dir', lambda *a, **kw: state)
    context = {'home': str(home), 'service_file': str(home / 'wrapper.service')}
    assert retention.native_configuration_dependencies(context, [old]) == [str(old)]
    config.write_text('[mcp_servers.cc_remote_tasks]\ncwd = "/unrelated"\n')
    assert retention.native_configuration_dependencies(context, [old]) == []


@pytest.fixture
def systemd_paths(tmp_path, monkeypatch):
    from types import SimpleNamespace

    filesystem = tmp_path.resolve() / 'systemd'
    home = filesystem / 'home/operator'
    home.mkdir(parents=True)
    account = SimpleNamespace(pw_dir=str(home), pw_uid=1000, pw_name='operator')
    paths = {
        'system': [filesystem / p for p in (
            'run/systemd/system', 'run/systemd/generator.early',
            'run/systemd/generator', 'run/systemd/generator.late',
            'etc/systemd/system.control', 'run/systemd/transient')],
        'global': [filesystem / p for p in (
            'etc/systemd/user', 'usr/lib/systemd/user', 'usr/local/lib/systemd/user')],
        'user': [home / '.config/systemd/user', home / '.local/share/systemd/user',
                 filesystem / 'run/user/1000/systemd/user'],
        'live-system': [filesystem / 'custom-system-units'],
        'live-user': [filesystem / 'custom-user-units'],
    }
    monkeypatch.setattr(retention.sys, 'platform', 'linux')
    monkeypatch.setattr(retention, 'os', SimpleNamespace(**{**vars(os), 'geteuid': lambda: 0}))
    monkeypatch.setattr(retention.pwd, 'getpwall', lambda: [account])
    calls = []

    def command(argv):
        calls.append(argv)
        if 'unit-paths' in argv:
            scope = next(s for s in ('system', 'global', 'user') if '--' + s in argv)
            if scope == 'user':
                assert 'HOME=' + str(home) in argv
                assert 'XDG_RUNTIME_DIR=/run/user/1000' in argv
            return '\n'.join(map(str, paths[scope])) + '\n'
        if 'list-units' in argv:
            return 'user@1000.service loaded active running User Manager for UID 1000\n'
        if '--user' in argv:
            assert argv[:3] == ['runuser', '-u', 'operator']
            return ' '.join(map(str, paths['live-user'])) + '\n'
        return ' '.join(map(str, paths['live-system'])) + '\n'

    monkeypatch.setattr(retention, 'command', command)
    return home, paths, calls


@pytest.mark.parametrize("setting", ["unit", "env", "drop-in", "home", "home-drop-in"])
def test_dormant_user_service_uses_bound_xdg_not_callers(systemd_paths, monkeypatch, setting):
    from deploy import retention_services
    home, paths, _ = systemd_paths
    command = retention.command
    monkeypatch.setattr(retention, "command", lambda argv: "" if "list-units" in argv else command(argv))
    config = home / "custom config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "unrelated"))
    user_unit = setting.startswith("home")
    wrapper = paths["user" if user_unit else "system"][0] / "wrapper.service"
    wrapper.parent.mkdir(parents=True)
    if setting == "unit":
        wrapper.write_text(f'[Service]\nEnvironment="XDG_CONFIG_HOME={config}"\n')
    else:
        env = home / "wrapper.env"
        env.write_text(f'XDG_CONFIG_HOME="{config}"\n')
        target = wrapper
        if setting in {"drop-in", "home-drop-in"}:
            wrapper.write_text("[Service]\n")
            target = wrapper.with_suffix(".service.d") / "user.conf"
            target.parent.mkdir()
        source = "%h/wrapper.env" if user_unit else str(env)
        target.write_text(f'[Service]\nEnvironmentFile={source}\n')
    context = {"home": str(home), "service_file": str(wrapper)}
    units = config / "systemd/user"
    units.mkdir(parents=True)
    old = home / "old"
    old.mkdir()
    worker_env = home / "worker.env"
    worker_env.write_text(f"ENGINE_HOME={old}\n")
    unit = units / "worker.service"
    unit.write_text("[Service]\nEnvironmentFile=%h/worker.env\n")
    roots = retention.service_roots(context)
    assert units in roots and units.with_name("user.control") in roots
    assert home / ".config/systemd/user" in roots
    assert home / "unrelated/systemd/user" not in roots
    assert retention.service_dependencies(context, [old]) == [str(old)]
    observed = retention_services.observe_inputs(context, set(), [old])
    assert observed.unit_environment[unit] == {worker_env}
    assert old in observed.references


def test_bound_user_unit_accepts_root_declared_by_later_drop_in(systemd_paths):
    home, _, _ = systemd_paths
    config = home / "custom"
    unit = config / "systemd/user/wrapper.service"
    drop_in = unit.with_suffix(".service.d") / "config.conf"
    drop_in.parent.mkdir(parents=True)
    unit.write_text("[Service]\nEnvironmentFile=%h/wrapper.env\n")
    drop_in.write_text(f"[Service]\nEnvironment=XDG_CONFIG_HOME={config}\n")
    (home / "wrapper.env").write_text(f"XDG_CONFIG_HOME={home}/other\n")
    roots = retention.user_unit_roots({"home": str(home), "service_file": str(unit)})
    assert unit.parent in roots and home / "other/systemd/user" in roots


@pytest.mark.parametrize("scope", ["system", "global"])
def test_bound_system_units_do_not_expand_service_user_home(systemd_paths, scope):
    home, paths, _ = systemd_paths
    unit = paths[scope][0] / "wrapper.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\nEnvironmentFile=%h/wrapper.env\n")
    (home / "wrapper.env").write_text(f"XDG_CONFIG_HOME={home}/unrelated\n")
    with pytest.raises(ValueError, match="dynamic or ambiguous service environment"):
        retention.user_unit_roots({"home": str(home), "service_file": str(unit)})


@pytest.mark.parametrize('scope,index', [
    ('system', 0), ('system', 1), ('system', 2), ('system', 3),
    ('system', 4), ('system', 5), ('global', 0), ('global', 1),
    ('global', 2), ('user', 1), ('user', 2), ('live-system', 0), ('live-user', 0),
])
def test_dormant_units_in_all_load_paths_protect_old_releases(
    fleet, systemd_paths, monkeypatch, scope, index,
):
    root, _, activate = fleet
    home, paths, _ = systemd_paths
    old, _ = activate('first')
    activate('second')
    activate('third')
    units = paths[scope][index]
    units.mkdir(parents=True, exist_ok=True)
    (units / 'dormant.service').write_text(f'[Service]\nExecStart={old}/payload\n')
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    report = prune(root)
    assert report['status'] == 'deferred'
    assert old.is_dir()
    assert all(p in retention.service_roots({'home': str(home)}) for group in paths.values() for p in group)


@pytest.mark.parametrize('failure', ['unavailable', 'empty', 'relative', 'global-unavailable',
                                     'unknown-user', 'user-manager-unavailable'])
def test_incomplete_unit_path_discovery_never_deletes(fleet, systemd_paths, monkeypatch, failure):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')

    discover = retention.command

    def incomplete(argv):
        if failure == 'unavailable':
            raise OSError('unit path discovery unavailable')
        if failure == 'global-unavailable' and '--global' in argv:
            raise OSError('global unit path discovery unavailable')
        if failure == 'unknown-user' and 'list-units' in argv:
            return 'user@2000.service loaded active running User Manager for UID 2000\n'
        if failure == 'user-manager-unavailable' and '--user' in argv and 'show' in argv:
            raise ValueError('user manager not reachable')
        if failure in {'empty', 'relative'}:
            return '' if failure == 'empty' else 'relative/unit/path\n'
        return discover(argv)

    monkeypatch.setattr(retention, 'command', incomplete)
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    with pytest.raises((ValueError, OSError)):
        prune(root)
    assert old.is_dir()


@pytest.mark.parametrize('next_state', ['exited', 'replaced', 'unreachable'])
def test_user_manager_transition_restarts_complete_discovery(systemd_paths, monkeypatch, next_state):
    home, paths, _ = systemd_paths
    discover = retention.command
    inventories = 0
    queries = 0

    def changing(argv):
        nonlocal inventories, queries
        if 'list-units' in argv:
            inventories += 1
            if inventories > 1 and next_state == 'exited':
                return ''
        if argv[0] == 'runuser':
            queries += 1
            if inventories == 1 or next_state == 'unreachable':
                raise ValueError('user manager is stopping')
        return discover(argv)

    monkeypatch.setattr(retention, 'command', changing)
    monkeypatch.setattr(retention.time, 'sleep', lambda delay: None)
    if next_state == 'unreachable':
        with pytest.raises(ValueError, match='user manager is stopping'):
            retention.service_roots({'home': str(home)})
        assert inventories == queries == 3
    else:
        roots = retention.service_roots({'home': str(home)})
        assert inventories == 2
        assert all(p in roots for scope in ['system', 'global', 'user', 'live-system'] for p in paths[scope])
        assert all((p in roots) == (next_state == 'replaced') for p in paths['live-user'])


@pytest.mark.parametrize('failure', ['permission', 'dangling-directory'])
def test_unreadable_unit_directory_never_deletes(fleet, systemd_paths, monkeypatch, failure):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    _, paths, _ = systemd_paths
    directory = paths['global'][0]
    directory.parent.mkdir(parents=True)
    if failure == 'permission':
        directory.mkdir()
        original = Path.stat

        def unreadable(path, *args, **kwargs):
            if path == directory:
                raise PermissionError('cannot inspect unit directory')
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, 'stat', unreadable)
    else:
        directory.symlink_to(directory.with_name('missing'))
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    with pytest.raises((ValueError, OSError)):
        prune(root)
    assert old.is_dir()


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "install"
    (root / "releases").mkdir(parents=True)
    service = tmp_path.resolve() / "wrapper.service"
    service.write_text("operator-owned service settings\n")
    monkeypatch.setattr(retention, "acceptance", lambda *a: None)
    monkeypatch.setattr(retention, "service_identity", lambda row: {"pid": "123", "runs": "1"})
    monkeypatch.setattr(retention, "service_dependencies", lambda *a: [])
    monkeypatch.setattr(cleanup, "process_references", lambda paths: {p: [] for p in paths})
    monkeypatch.setattr(cleanup, "run_checks", lambda plan: None)

    def activate(name):
        release = root / "releases" / name
        release.mkdir()
        (release / "payload").write_text("installed bytes")
        (release / "release-manifest.json").write_text(json.dumps({
            "schema": 1, "product_version": "4.0.9", "protocol_version": 74,
            "git_sha": "a" * 40, "role": "wrapper", "os": "linux", "arch": "x86_64",
            "python": "3.13.9", "uv": "0.11.16",
        }))
        link = root / "current"
        previous = str(link.resolve()) if link.exists() else ""
        identity = retention.begin(root, release, previous, role="wrapper", home=root,
                                   service="wrapper", service_file=service, configs=[])
        snapshot = root / "rollback-data" / identity
        snapshot.mkdir(parents=True)
        (snapshot / "private-state").write_text("recover the previous data")
        if link.is_symlink():
            link.unlink()
        link.symlink_to(release)
        retention.commit(root, identity, str(snapshot))
        return release, retention.generation(root, identity)[1]

    return root, service, activate


def prune(root):
    fd = acquire_install_lock(root)
    try:
        return retention.prune(root, fd)
    finally:
        os.close(fd)


def test_reconnect_acceptance_retries_only_until_ready(fleet, monkeypatch):
    root, _, activate = fleet
    _, row = activate('first')
    attempts = []

    def acceptance(*args):
        attempts.append(args)
        if len(attempts) < 3:
            raise ValueError('updated Wrapper has not reconnected')

    monkeypatch.setattr(retention, 'acceptance', acceptance)
    monkeypatch.setattr(retention.time, 'sleep', lambda seconds: None)
    retention.wait_for_acceptance(root, row, 10)
    assert len(attempts) == 3
    monkeypatch.setattr(retention, 'acceptance', lambda *a: (_ for _ in ()).throw(ValueError('snapshot mismatch')))
    with pytest.raises(ValueError, match='snapshot mismatch'):
        retention.wait_for_acceptance(root, row, 10)


def test_completed_first_install_staging_is_retired(fleet, monkeypatch):
    from deploy import retention_staging as stages
    root, _, activate = fleet
    stage = stages.create(root)
    (stage / 'archive.tar.gz').write_bytes(b'uploaded release')
    unknown = stage.parent / 'historical-upload'
    unknown.mkdir()
    monkeypatch.setenv('CC_REMOTE_DEPLOY_STAGE', str(stage))
    current, row = activate('first')
    stages.finish(root, stage)
    report = prune(root)
    assert report['status'] == 'complete'
    assert not stage.exists() and unknown.exists() and current.exists()
    assert Path(row['backup']).exists() and Path(row['snapshot']).exists()
    assert stages.records(root)['stages'] == []


def test_deferred_staging_and_runtime_are_collected_by_maintenance(fleet, monkeypatch):
    from deploy import retention_job, retention_staging as stages
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    stage = stages.create(root)
    monkeypatch.setenv('CC_REMOTE_DEPLOY_STAGE', str(stage))
    current, _ = activate('third')
    stages.finish(root, stage)
    monkeypatch.setattr(cleanup, 'process_references', lambda paths: {
        path: ['pid 123: cwd'] if path in {stage, old} else [] for path in paths})
    report = prune(root)
    assert report['status'] == 'deferred' and stage.exists() and old.exists()
    monkeypatch.setattr(cleanup, 'process_references', lambda paths: {path: [] for path in paths})
    retention_job.run(root)
    assert not stage.exists() and not old.exists() and current.exists()
    assert json.loads((root / retention.STATUS).read_text())['status'] == 'complete'


def test_maintenance_retires_only_unreferenced_releases_after_unrelated_service_changes(fleet, tmp_path, monkeypatch):
    from deploy import retention_services

    root, _, activate = fleet
    obsolete, _ = activate('obsolete')
    used, _ = activate('used-by-dormant-service')
    previous, _ = activate('previous')
    current, row = activate('current')
    units = tmp_path / 'units'
    units.mkdir()
    (units / 'external.service').write_text(f'[Service]\nExecStart={used}/payload\n')
    package_status = tmp_path / 'package-status'
    package_status.write_text('Package: sample\nVersion: 1\n')
    monkeypatch.setattr(retention, 'service_roots', lambda context: [units])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    monkeypatch.setattr(retention, 'native_configuration_dependencies', lambda *args: [])
    review = retention_services.draft(root, row, protected_paths=[],
                                      extra_files=[str(package_status)], note='Installed service dependencies')
    cleanup.write_journal(root / retention_services.REVIEW, {**review, 'status': 'reviewed'})
    package_status.write_text('Package: sample\nVersion: 2\n')
    (units / 'added.service').write_text('[Service]\nExecStart=/usr/bin/true\n')
    script = tmp_path / 'worker.sh'
    script.write_text(f'#!/bin/sh\nexec {obsolete}/payload\n')
    unreviewed = units / 'indirect.service'
    unreviewed.write_text(f'[Service]\nExecStart=/bin/sh -c "exec {script}"\n')
    with pytest.raises(ValueError, match='indirect service command'):
        prune(root)
    assert obsolete.is_dir() and used.is_dir()
    unreviewed.unlink()

    report = prune(root)

    assert not obsolete.exists()
    assert used.is_dir() and previous.is_dir() and current.is_dir()
    assert next(item for item in report['candidates'] if item['path'] == str(used))['state'] == 'deferred'


def test_unfinished_or_replaced_deployment_staging_is_retained(fleet):
    from deploy import retention_staging as stages
    root, _, activate = fleet
    stage = stages.create(root)
    activate('first')
    prune(root)
    assert stage.exists()
    assert json.loads((root / retention.STATUS).read_text())['reason_code'] == 'waiting_staging'
    stage.rename(stage.with_name('retained-copy'))
    stage.mkdir()
    with pytest.raises(ValueError, match='replaced'):
        prune(root)


@pytest.mark.parametrize('replace_on_call', [1, 2])
def test_stage_replacement_between_registration_preview_and_apply_is_rejected(fleet, monkeypatch, replace_on_call):
    from deploy import retention_staging as stages
    root, _, activate = fleet
    activate('first')
    stage = stages.create(root)
    monkeypatch.setenv('CC_REMOTE_DEPLOY_STAGE', str(stage))
    activate('second')
    stages.finish(root, stage)
    original = cleanup.cleanup
    calls = 0

    def replace(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == replace_on_call:
            stage.rename(stage.with_name('original-upload'))
            stage.mkdir()
            (stage / 'personal-file').write_text('preserve replacement data')
        return original(*args, **kwargs)

    monkeypatch.setattr(cleanup, 'cleanup', replace)
    with pytest.raises(cleanup.CleanupError, match='registered candidate was replaced'):
        prune(root)
    assert (stage / 'personal-file').read_text() == 'preserve replacement data'
    assert stage.with_name('original-upload').is_dir()


def test_completed_maintenance_does_not_repeat_acceptance(fleet, monkeypatch):
    from deploy import retention_job
    root, _, activate = fleet
    activate('first')
    prune(root)
    monkeypatch.setattr(retention, 'prune', lambda *a, **kw: pytest.fail('already complete'))
    retention_job.run(root)


def test_maintenance_recovers_finish_after_committed_activation(fleet, monkeypatch):
    from deploy import retention_job, retention_staging as stages
    root, _, activate = fleet
    activate('first')
    prune(root)
    stage = stages.create(root)
    monkeypatch.setenv('CC_REMOTE_DEPLOY_STAGE', str(stage))
    activate('second')
    # Simulate a disconnected caller before the explicit finish callback.
    retention_job.run(root)
    assert not stage.exists() and stages.records(root)['stages'] == []


def test_invalid_stage_does_not_create_unrecoverable_generation(fleet, monkeypatch):
    root, _, activate = fleet
    monkeypatch.setenv('CC_REMOTE_DEPLOY_STAGE', str(root / 'unknown'))
    with pytest.raises(ValueError, match='stage is not available'):
        activate('first')
    assert retention.read_ledger(root)['generations'] == []


def test_maintenance_does_not_overlap_installer_or_unknown_cleanup(fleet, monkeypatch):
    from deploy import retention_job
    root, _, activate = fleet
    activate('first')
    monkeypatch.setattr(retention, 'prune', lambda *a, **kw: pytest.fail('cleanup must wait'))
    descriptor = acquire_install_lock(root)
    try:
        retention_job.run(root)
    finally:
        os.close(descriptor)
    retention.record_retention(root, retention.read_ledger(root), status='complete')
    cleanup.write_journal(root / cleanup.JOURNAL, {'schema': 1, 'status': 'quarantining'})
    retention_job.run(root)
    assert json.loads((root / retention.STATUS).read_text())['status'] == 'deferred'
    assert json.loads((root / cleanup.JOURNAL).read_text())['status'] == 'quarantining'


@pytest.mark.parametrize('phase,version,changes', [
    ('succeeded', '4.0.9', True), ('installing', '4.0.9', False), ('succeeded', '4.0.8', False),
])
def test_maintenance_refreshes_only_current_completed_ui_receipt(fleet, phase, version, changes):
    from deploy import retention_job
    from cc_remote.update_jobs import UpdateJobs, JOBS, public_job
    root, _, activate = fleet
    current, _ = activate('first')
    (root / JOBS).mkdir()
    store = UpdateJobs(root)
    with store.lock():
        job, _ = store.create('a' * 32, version, '4.0.7')
        store.save({**job, 'phase': phase, 'cleanup_pending': True})
    retention_job.publish_status(root, {'current_release': str(current), 'status': 'complete'})
    observed = public_job(store.active())
    assert observed['cleanup_pending'] is not changes
    assert observed['cleanup_reason'] == ('complete' if changes else None)


@pytest.mark.parametrize('appears_during_cleanup', [False, True])
def test_timezone_retirement_revalidates_file_aliases(fleet, tmp_path, monkeypatch, appears_during_cleanup):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units = tmp_path / 'units'
    units.mkdir()
    directory = tmp_path / 'zoneinfo'
    alias = directory / 'America/Los_Angeles'
    alias.parent.mkdir(parents=True)
    env = tmp_path / 'timezone.env'
    env.write_text(f'TZ=America/Los_Angeles\nTZDIR={directory}\n')
    (units / 'timezone.service').write_text(f'[Service]\nEnvironmentFile={env}\n')
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    checks = 0

    def acceptance(plan):
        nonlocal checks
        checks += 1
        if appears_during_cleanup and checks == 2:
            alias.symlink_to(old / 'payload')

    monkeypatch.setattr(cleanup, 'run_checks', acceptance)
    if appears_during_cleanup:
        with pytest.raises((cleanup.CleanupError, OSError)):
            prune(root)
        assert checks == 2 and old.is_dir()
        assert not list(root.rglob('.cc-remote-retired-*'))
    else:
        assert prune(root)['status'] == 'complete'
        assert not old.exists()


def test_three_upgrades_keep_current_and_complete_previous_recovery(fleet):
    root, service, activate = fleet
    first, old = activate("first")
    second, middle = activate("second")
    third, latest = activate("third")
    unknown = root / "releases/unknown-legacy"
    unknown.mkdir()
    report = prune(root)
    assert report["status"] == "complete"
    assert third.is_dir() and second.is_dir() and not first.exists()
    assert unknown.is_dir()  # no filename/mtime guessing
    summary = json.loads((root / retention.STATUS).read_text())
    assert summary['status'] == 'complete'
    assert summary['untracked_release_count'] == 1
    assert summary['untracked_releases'] == [str(unknown)]
    assert summary['removed_count'] > 0 and summary['available_bytes_after'] > 0
    assert isinstance(summary['available_change_bytes'], int)
    assert Path(latest["snapshot"]).is_dir() and Path(latest["backup"]).is_dir()
    assert (Path(latest["backup"]) / "0").read_bytes() == service.read_bytes()
    assert Path(latest["backup"]).stat().st_mode & 0o777 == 0o700
    for row in (old, middle):
        assert not Path(row["backup"]).exists() and not Path(row["snapshot"]).exists()


@pytest.mark.parametrize('verified', [False, True])
def test_only_verified_recovered_failures_can_retire(fleet, verified):
    root, service, activate = fleet
    previous, _ = activate('first')
    failed = root / 'releases/failed'
    failed.mkdir()
    (failed / 'release-manifest.json').write_bytes((previous / 'release-manifest.json').read_bytes())
    identity = retention.begin(root, failed, str(previous), role='wrapper', home=root,
                               service='wrapper', service_file=service, configs=[])
    retention.abort(root, identity, rollback_verified=verified)
    activate('second')
    activate('third')
    prune(root)
    assert failed.exists() == (not verified)


def test_fully_retired_duplicate_rollback_claims_do_not_exhaust_ledger(fleet):
    root, service, activate = fleet
    activate('first')
    current, _ = activate('second')
    data = retention.read_ledger(root)
    for index in range(100):
        identity = f'{index:032x}'
        data['generations'].append({'id': identity, 'phase': 'aborted', 'previous': str(current),
                                    'release': str(root / 'releases' / f'missing-{index}'),
                                    'backup': str(root / retention.BACKUPS / identity), 'artifacts': {}})
    cleanup.write_journal(root / retention.LEDGER, data)
    activate('third')
    assert len(retention.read_ledger(root)['generations']) == 3


@pytest.mark.parametrize('when', ['inventory', 'preview', 'before-rename', 'quarantined', 'before-delete'])
@pytest.mark.parametrize('kind', [
    'systemd', 'launchd', 'supervisor', 'environment', 'optional-environment', 'native-configuration',
])
def test_new_service_dependency_during_retirement_preserves_artifacts(fleet, tmp_path, monkeypatch, when, kind):
    import plistlib
    from deploy import linux_service

    root, _, activate = fleet
    old, _ = activate('first')
    previous, _ = activate('second')
    current, _ = activate('third')
    units = tmp_path / 'units'
    units.mkdir()
    if kind == 'native-configuration':
        (root / '.codex').mkdir()
    environment = tmp_path / 'external.env'
    if kind in {'environment', 'optional-environment'}:
        (units / 'dormant.service').write_text(f'[Service]\nEnvironmentFile=-{environment}\n')
        if kind == 'environment':
            environment.write_text('WORKER=/bin/true\n')
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units] if kind != 'supervisor' else [])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    if kind == 'supervisor':
        # Exercise the saved binding and a newly added include, outside systemd
        # discovery, rather than pretending Supervisor is a systemd directory.
        main = tmp_path / 'supervisord.conf'
        main.write_text(f'[include]\nfiles={units}/late.conf\n')
        profile = dict(manager='supervisor', name='wrapper', user='root', home=str(root),
                       service_file=str(units / 'wrapper.conf'), env_file=str(environment),
                       device_file=str(tmp_path / 'device.json'), supervisor_config=str(main))
        data = retention.read_ledger(root)
        data['generations'][-1]['linux_service'] = profile
        cleanup.write_journal(root / retention.LEDGER, data)
        monkeypatch.setattr(linux_service, 'trusted', lambda path: None)
        monkeypatch.setattr(linux_service, 'environment', lambda _: {'HOME': str(root)})
    injected = False

    def add_reference():
        nonlocal injected
        assert not injected
        injected = True
        if kind == 'systemd':
            (units / 'late.service').write_text(f'[Service]\nExecStart={old}/payload\n')
        elif kind == 'launchd':
            (units / 'late.plist').write_bytes(plistlib.dumps({'ProgramArguments': [str(old / 'payload')]}))
        elif kind == 'supervisor':
            (units / 'late.conf').write_text(f'[program:late]\ncommand={old}/payload\n')
        elif kind == 'native-configuration':
            (root / '.codex/config.toml').write_text(f'[mcp_servers.worker]\ncwd = "{old}"\n')
        else:
            environment.write_text(f'WORKER={old}/payload\n')

    if when == 'inventory':
        original = retention.inventory

        def inventory(*args):
            result = original(*args)
            add_reference()
            return result

        monkeypatch.setattr(retention, 'inventory', inventory)
    elif when == 'preview':
        original = cleanup.cleanup

        def after_preview(*args, **kwargs):
            result = original(*args, **kwargs)
            if not kwargs.get('apply'):
                add_reference()
            return result

        monkeypatch.setattr(cleanup, 'cleanup', after_preview)
    elif when == 'before-delete':
        original = cleanup.artifact_entries

        def entries(path):
            yield from original(path)
            if path.name.startswith('.cc-remote-retired-') and not injected:
                add_reference()

        monkeypatch.setattr(cleanup, 'artifact_entries', entries)
    else:
        checks = 0

        def acceptance(plan):
            nonlocal checks
            checks += 1
            if checks == (1 if when == 'before-rename' else 2):
                add_reference()

        monkeypatch.setattr(cleanup, 'run_checks', acceptance)
    with pytest.raises(cleanup.CleanupError, match='service dependencies changed'):
        prune(root)
    assert injected and (old / 'payload').read_text() == 'installed bytes'
    assert previous.is_dir() and current.is_dir()
    assert not list(root.rglob('.cc-remote-retired-*'))
    plan = json.loads((root / retention.INVENTORY).read_text())
    assert plan['service_context']['home'] == str(root)
    if kind == 'supervisor':
        assert plan['service_context']['linux_service'] == profile
    # No artifact (including old rollback snapshots) may be lost in these races.
    assert all(Path(p).exists() for p in plan['candidates'])


@pytest.mark.parametrize('failure', ['unreadable', 'new-load-path', 'retargeted-alias'])
def test_service_rediscovery_after_quarantine_retains_runtime_closure(fleet, tmp_path, monkeypatch, failure):
    root, _, activate = fleet
    runtime, _ = activate('first')
    worker, _ = activate('second')
    (worker / 'runtime').symlink_to(runtime)
    activate('third')
    activate('fourth')
    units = tmp_path / 'units'
    units.mkdir()
    extra = tmp_path / 'extra-units'
    extra.mkdir()
    executable = tmp_path / 'external-worker'
    executable.write_text('external')
    alias = tmp_path / 'alias'
    alias.symlink_to(executable)
    if failure == 'retargeted-alias':
        (units / 'worker.service').write_text(f'[Service]\nExecStart={alias}\n')
    checks = 0

    def roots(row):
        if checks >= 2 and failure == 'unreadable':
            raise PermissionError('service discovery incomplete')
        return [units, extra] if checks >= 2 else [units]

    def acceptance(plan):
        nonlocal checks
        checks += 1
        if checks == 2:
            if failure == 'retargeted-alias':
                alias.unlink()
                alias.symlink_to(worker / 'payload')
            else:
                (extra / 'worker.service').write_text(f'[Service]\nExecStart={worker}/payload\n')

    monkeypatch.setattr(retention, 'service_roots', roots)
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    monkeypatch.setattr(cleanup, 'run_checks', acceptance)
    with pytest.raises((cleanup.CleanupError, OSError)):
        prune(root)
    assert runtime.is_dir() and worker.is_dir()
    assert (worker / 'runtime').resolve(strict=True) == runtime
    assert not list(root.rglob('.cc-remote-retired-*'))


def test_first_preledger_release_becomes_eligible_only_after_next_success(fleet):
    root, _, activate = fleet
    first = root / "releases/pre-ledger"
    first.mkdir()
    (root / "current").symlink_to(first)
    second, _ = activate("second")
    assert prune(root) is None
    assert first.is_dir()
    third, _ = activate("third")
    prune(root)
    assert not first.exists() and second.exists() and third.exists()


def test_live_old_release_survives_then_same_version_prune_retries(fleet, monkeypatch):
    root, _, activate = fleet
    first, _ = activate("first")
    activate("second")
    activate("third")
    monkeypatch.setattr(cleanup, "process_references", lambda paths: {
        p: ["pid 55: cwd"] if p == first else [] for p in paths})
    assert prune(root)["status"] == "deferred"
    assert first.exists()
    monkeypatch.setattr(cleanup, "process_references", lambda paths: {p: [] for p in paths})
    assert prune(root)["status"] == "complete"
    assert not first.exists()


def test_transitive_runtime_of_previous_release_is_not_removed(fleet):
    root, _, activate = fleet
    first, _ = activate("first")
    second, _ = activate("second")
    (second / "runtime").symlink_to(first, target_is_directory=True)
    activate("third")
    report = prune(root)
    assert first.exists()
    assert any("symlink dependency" in reason for row in report["candidates"]
               if row["path"] == str(first) for reason in row["reasons"])


@pytest.mark.parametrize("failure", ["health", "visibility", "pending", "replaced", "unknown_cleanup"])
def test_uncertain_acceptance_never_deletes(fleet, monkeypatch, failure):
    root, _, activate = fleet
    first, _ = activate("first")
    activate("second")
    _, row = activate("third")
    if failure == "health":
        def fail(*args):
            raise ValueError("health failed")
        monkeypatch.setattr(retention, "acceptance", fail)
    elif failure == "visibility":
        def invisible(*args):
            raise cleanup.CleanupError("process visibility incomplete")
        monkeypatch.setattr(cleanup, "process_references", invisible)
    elif failure == "pending":
        data = retention.read_ledger(root)
        data["generations"][0]["phase"] = "prepared"
        cleanup.write_journal(root / retention.LEDGER, data)
    elif failure == "replaced":
        first.rename(first.with_name("original"))
        first.mkdir()
    else:
        cleanup.write_journal(root / cleanup.JOURNAL, {"status": "requires_inspection"})
    with pytest.raises(ValueError):
        prune(root)
    assert first.exists() and Path(row["snapshot"]).exists()


def test_post_quarantine_failure_restores_original_paths(fleet, monkeypatch):
    root, _, activate = fleet
    first, _ = activate("first")
    activate("second")
    activate("third")
    calls = []

    def checks(plan):
        calls.append(first.exists())
        if len(calls) == 2:
            raise cleanup.CleanupError("fresh config read failed")

    monkeypatch.setattr(cleanup, "run_checks", checks)
    with pytest.raises(ValueError, match="fresh config"):
        prune(root)
    assert first.is_dir() and (first / "payload").read_text() == "installed bytes"
    assert json.loads((root / cleanup.JOURNAL).read_text())["status"] == "aborted"


def test_failed_activation_does_not_create_deletable_generation(fleet):
    root, _, activate = fleet
    first, _ = activate("first")
    second, row = activate("second")
    data = retention.read_ledger(root)
    data["generations"][-1]["phase"] = "prepared"
    cleanup.write_journal(root / retention.LEDGER, data)
    (root / "current").unlink()
    (root / "current").symlink_to(first)
    retention.abort(root, row["id"])
    third, _ = activate("third")
    prune(root)
    assert first.exists() and second.exists() and third.exists()
    assert Path(row["snapshot"]).exists()


def test_copy_failure_leaves_explicit_unfinished_record(fleet):
    root, service, activate = fleet
    activate("first")
    service.unlink()
    service.symlink_to(root / "releases/first/payload")
    with pytest.raises(ValueError, match="symlink"):
        activate("second")
    assert retention.read_ledger(root)["generations"][-1]["phase"] == "prepared"
    with pytest.raises(ValueError, match="unfinished"):
        activate("third")


def test_legacy_outside_root_is_kept_for_explicit_migration_acceptance(fleet, tmp_path):
    root, service, _ = fleet
    legacy = tmp_path.resolve() / "legacy/release"
    legacy.mkdir(parents=True)
    release = root / "releases/new"
    release.mkdir()
    # Reuse the normal fixture manifest without installing another generation.
    manifest = {"schema": 1, "product_version": "4.0.9", "protocol_version": 74,
                "git_sha": "a" * 40, "role": "wrapper", "os": "linux", "arch": "x86_64",
                "python": "3.13.9", "uv": "0.11.16"}
    (release / "release-manifest.json").write_text(json.dumps(manifest))
    identity = retention.begin(root, release, str(legacy), role="wrapper", home=root,
                               service="wrapper", service_file=service, configs=[])
    (root / "current").symlink_to(release)
    retention.commit(root, identity)
    with pytest.raises(ValueError, match="legacy rollback"):
        prune(root)
    assert legacy.is_dir()


def test_dormant_service_and_environment_dependencies(tmp_path, monkeypatch):
    services = tmp_path / 'units'
    services.mkdir()
    old = tmp_path / 'release-old'
    old.mkdir()
    env = tmp_path / 'daemon.env'
    env.write_text(f'CONFIG={old}/settings.json\n')
    (services / 'idle.service').write_text(f'[Service]\nEnvironmentFile={env}\n')
    (services / 'masked.service').symlink_to('/dev/null')
    monkeypatch.setattr(retention, 'service_roots', lambda row: [services])
    assert retention.service_dependencies({}, [old]) == [str(old)]
    (services / 'idle.service').write_text('[Service]\nEnvironmentFile=/private/%i.env\n')
    with pytest.raises(ValueError, match='dynamic'):
        retention.service_dependencies({}, [old])


def test_systemd_metadata_and_calendar_are_not_file_dependencies(tmp_path):
    unit = tmp_path / 'example.timer'
    unit.write_text('[Unit]\nDescription=Status (/dev/%I) and "/opt/runtime"\n'
                    'Documentation=man:example(5) https://example.test/docs\n'
                    '[Timer]\nOnCalendar=*-*-* *:00/10:00\n')
    assert retention.inspect_service_files({unit}, []) == []
    unit.write_text(unit.read_text() + '[Service]\nExecStart=/opt/%i/worker\n')
    with pytest.raises(ValueError, match='nonliteral service'):
        retention.inspect_service_files({unit}, [])


@pytest.mark.parametrize('name', ['Description', 'Documentation', 'OnCalendar'])
def test_metadata_named_environment_values_still_protect_dependencies(tmp_path, name):
    old = tmp_path / 'old'
    old.mkdir()
    alias = tmp_path / 'alias'
    alias.symlink_to(old, target_is_directory=True)
    env = tmp_path / 'worker.env'
    env.write_text(f'{name}={alias}/config\n')
    unit = tmp_path / 'worker.service'
    unit.write_text(f'[Unit]\nDescription=Worker\n[Service]\nEnvironmentFile={env}\n')
    assert retention.inspect_service_files({unit}, [old]) == [str(old)]


@pytest.mark.parametrize('kind', [
    'executable', 'relative-chain', 'directory', 'argument', 'environment',
    'environment-file', 'intermediate-owner', 'plist', 'plist-spaces', 'supervisor',
])
def test_dormant_service_alias_keeps_release(fleet, tmp_path, monkeypatch, kind):
    import plistlib

    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units = tmp_path / 'units'
    units.mkdir()
    alias = tmp_path / 'stable-worker'
    alias.symlink_to(old / 'payload')
    service = units / 'dormant.service'
    text = f'[Service]\nExecStart={alias}\n'
    if kind == 'relative-chain':
        next_alias = tmp_path / 'second-alias'
        next_alias.symlink_to(alias.name)
        text = f'[Service]\nExecStart=-@{next_alias} worker\n'
    elif kind == 'directory':
        alias.unlink()
        alias.symlink_to(old, target_is_directory=True)
        text = f'[Service]\nExecStart={alias}/payload\nWorkingDirectory={alias}\n'
    elif kind == 'argument':
        text = f'[Service]\nExecStart=/bin/true --config={alias}\n'
    elif kind == 'environment':
        env = tmp_path / 'external.env'
        env.write_text(f'WORKER="{alias}"\n')
        text = f'[Service]\nEnvironmentFile={env}\n'
    elif kind == 'environment-file':
        text = f'[Service]\nEnvironmentFile={alias}\n'
    elif kind == 'intermediate-owner':
        external = tmp_path / 'external-worker'
        external.write_text('worker')
        (old / 'payload').unlink()
        (old / 'payload').symlink_to(external)
    elif kind in {'plist', 'plist-spaces'}:
        if kind == 'plist-spaces':
            directory = tmp_path / 'Application Support'
            directory.mkdir()
            alias = directory / 'worker'
            alias.symlink_to(old / 'payload')
        service = units / 'dormant.plist'
        service.write_bytes(plistlib.dumps({'ProgramArguments': [str(alias), '--serve']}))
    elif kind == 'supervisor':
        service = units / 'worker.conf'
        text = f'[program:worker]\ncommand={alias} --serve\n'
    if kind not in {'plist', 'plist-spaces'}:
        service.write_text(text)
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    assert prune(root)['status'] == 'deferred'
    assert old.is_dir()
    assert alias.resolve(strict=True).exists()


@pytest.mark.parametrize('failure', ['broken', 'cycle', 'permission', 'expansion', 'escaped', 'bare-command'])
def test_unresolved_service_alias_never_deletes(fleet, tmp_path, monkeypatch, failure):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units = tmp_path / 'units'
    units.mkdir()
    alias = tmp_path / 'worker'
    alias.symlink_to(old / 'payload')
    command = str(alias)
    if failure == 'broken':
        alias.unlink()
        alias.symlink_to(tmp_path / 'missing')
    elif failure == 'cycle':
        alias.unlink()
        alias.symlink_to(alias.name)
    elif failure == 'permission':
        original = Path.lstat

        def unreadable(path, *args, **kwargs):
            if path == alias:
                raise PermissionError('cannot inspect service alias')
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, 'lstat', unreadable)
    elif failure == 'expansion':
        command = str(alias.parent / '${WORKER}')
    elif failure == 'escaped':
        command = str(alias).replace('worker', r'wor\x6ber')
    else:
        command = 'worker'
    (units / 'dormant.service').write_text(f'[Service]\nExecStart={command}\n')
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    with pytest.raises((ValueError, OSError, RuntimeError)):
        prune(root)
    assert old.is_dir()


def test_unrelated_service_alias_allows_retirement(fleet, tmp_path, monkeypatch):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units = tmp_path / 'units'
    units.mkdir()
    worker = tmp_path / 'external-worker'
    worker.write_text('worker')
    alias = tmp_path / 'stable-worker'
    alias.symlink_to(worker)
    (units / 'dormant.service').write_text(f'[Service]\nExecStart={alias}\n')
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    assert prune(root)['status'] == 'complete'
    assert not old.exists() and alias.resolve(strict=True) == worker


@pytest.mark.parametrize('kind', ['systemd', 'supervisor', 'launchd', 'launchd-program'])
def test_indirect_service_command_never_deletes(fleet, tmp_path, monkeypatch, kind):
    import plistlib
    import subprocess

    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    # This directory exists only in the service manager's environment. The
    # updater cannot infer its PATH from its own environment or unit text.
    inherited_bin = tmp_path / 'manager-bin'
    inherited_bin.mkdir()
    (old / 'payload').write_text('#!/bin/sh\nexit 0\n')
    (old / 'payload').chmod(0o755)
    (inherited_bin / 'worker').symlink_to(old / 'payload')
    monkeypatch.setenv('PATH', '/usr/bin:/bin')
    manager_env = {**os.environ, 'PATH': f'{inherited_bin}:/usr/bin:/bin'}
    subprocess.run(['/bin/sh', '-c', 'worker'], env=manager_env, check=True)
    units = tmp_path / 'units'
    units.mkdir()
    if kind.startswith('launchd'):
        payload = {'ProgramArguments': ['/bin/sh', '-c', 'worker']}
        if kind == 'launchd-program':
            payload['Program'] = '/bin/sh'
            payload['ProgramArguments'][0] = 'custom-argv-zero'
        (units / 'worker.plist').write_bytes(plistlib.dumps(payload))
    elif kind == 'supervisor':
        (units / 'worker.conf').write_text('[program:worker]\ncommand=/bin/sh -c worker\n')
    else:
        (units / 'worker.service').write_text('[Service]\nExecStart=/bin/sh -c worker\n')
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    with pytest.raises(ValueError, match='indirect service command'):
        prune(root)
    assert old.is_dir() and (inherited_bin / 'worker').resolve(strict=True).exists()
    assert not list(root.rglob('.cc-remote-retired-*'))
    subprocess.run(['/bin/sh', '-c', 'worker'], env=manager_env, check=True)


@pytest.fixture
def executable_units(tmp_path, monkeypatch):
    units = tmp_path / 'units'
    units.mkdir()
    paths = [tmp_path / 'local-bin', tmp_path / 'bin']
    for directory in paths:
        directory.mkdir()
    calls = []

    def discover(argv):
        calls.append(argv)
        assert argv == ['env', '-i', 'PATH=/usr/sbin:/usr/bin:/sbin:/bin',
                        'systemd-path', 'search-binaries-default']
        return ':'.join(map(str, paths)) + '\n'

    monkeypatch.setattr(retention, 'command', discover)
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    return units, paths, calls


@pytest.mark.parametrize('directive,prefix', [
    ('ExecStart', ''), ('ExecStartPre', '-'), ('ExecStartPost', '+'),
    ('ExecCondition', ':'), ('ExecReload', '@'), ('ExecStop', '!'), ('ExecStopPost', '-@'),
])
def test_systemd_bare_executable_allows_retirement(
    fleet, executable_units, tmp_path, monkeypatch, directive, prefix,
):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units, paths, calls = executable_units
    binary = paths[-1] / 'systemd-tmpfiles'
    binary.write_text('must never execute the discovered service')
    binary.chmod(0o755)
    ambient = tmp_path / 'updater-bin'
    ambient.mkdir()
    (ambient / binary.name).symlink_to(old / 'payload')
    monkeypatch.setenv('PATH', str(ambient))
    (units / 'tmpfiles.service').write_text(
        f'[Service]\n{directive} = {prefix}{binary.name} --create --remove --boot\n')
    assert prune(root)['status'] == 'complete'
    assert not old.exists() and binary.exists()
    assert len(calls) > 1, 'each destructive boundary rediscovers the native search path'


@pytest.mark.parametrize('lookup', ['default', 'drop-in', 'environment', 'environment-file'])
def test_systemd_bare_executable_alias_keeps_release(fleet, executable_units, tmp_path, lookup):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    (old / 'payload').chmod(0o755)
    units, paths, _ = executable_units
    custom = tmp_path / 'custom-bin'
    custom.mkdir()
    directory = paths[0] if lookup == 'default' else custom
    (directory / 'worker').symlink_to(old / 'payload')
    # A second match must not hide an alias used under a different service
    # user, search-path override, or effective drop-in precedence.
    (paths[-1] / 'worker').write_text('unrelated binary')
    (paths[-1] / 'worker').chmod(0o755)
    config = '[Service]\nExecStart=-@worker worker --serve\n'
    if lookup == 'drop-in':
        drop_in = units / 'worker.service.d'
        drop_in.mkdir()
        (drop_in / 'path.conf').write_text(f'[Service]\nExecSearchPath={custom}:{paths[-1]}\n')
    elif lookup == 'environment':
        config += f'Environment="PATH={custom}:{paths[-1]}"\n'
    elif lookup == 'environment-file':
        env = tmp_path / 'worker.env'
        env.write_text(f'PATH="{custom}:{paths[-1]}"\n')
        config += f'EnvironmentFile = {env}\n'
    (units / 'worker.service').write_text(config)
    assert prune(root)['status'] == 'deferred'
    assert old.is_dir() and (directory / 'worker').resolve(strict=True).exists()


@pytest.mark.parametrize('change', ['alias', 'search-path'])
def test_bare_executable_rediscovery_restores_quarantined_artifacts(
    fleet, executable_units, tmp_path, monkeypatch, change,
):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units, paths, _ = executable_units
    worker = paths[-1] / 'worker'
    worker.write_text('unrelated binary')
    worker.chmod(0o755)
    (units / 'worker.service').write_text('[Service]\nExecStart=worker\n')
    checks = 0

    def acceptance(plan):
        nonlocal checks
        checks += 1
        if checks == 2:
            directory = paths[0]
            if change == 'search-path':
                directory = tmp_path / 'new-systemd-bin'
                directory.mkdir()
                paths.insert(0, directory)
            (directory / 'worker').symlink_to(old / 'payload')

    monkeypatch.setattr(cleanup, 'run_checks', acceptance)
    with pytest.raises((cleanup.CleanupError, OSError)):
        prune(root)
    plan = json.loads((root / retention.INVENTORY).read_text())
    assert checks == 2 and all(Path(p).exists() for p in plan['candidates'])
    assert not list(root.rglob('.cc-remote-retired-*'))


@pytest.mark.parametrize('failure', [
    'discovery', 'empty-path', 'relative-path', 'missing', 'non-executable', 'broken',
    'custom-root', 'inherited-path', 'relative-command', 'shell-prefix', 'supervisor',
])
def test_unresolved_bare_executable_never_deletes(fleet, executable_units, monkeypatch, failure):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units, paths, _ = executable_units
    worker = paths[0] / 'worker'
    worker.write_text('binary')
    worker.chmod(0o755)
    config = '[Service]\nExecStart=worker\n'
    if failure == 'discovery':
        def unavailable(argv):
            raise OSError('systemd-path unavailable')
        monkeypatch.setattr(retention, 'command', unavailable)
    elif failure in {'empty-path', 'relative-path'}:
        monkeypatch.setattr(retention, 'command', lambda argv: '' if failure == 'empty-path' else 'relative/bin')
    elif failure in {'missing', 'broken'}:
        worker.unlink()
        if failure == 'broken':
            worker.symlink_to(old / 'missing')
    elif failure == 'non-executable':
        worker.chmod(0o644)
    elif failure == 'custom-root':
        config += f'RootDirectory={paths[0]}\n'
    elif failure == 'inherited-path':
        config += 'PassEnvironment=PATH\n'
    elif failure == 'relative-command':
        config = '[Service]\nExecStart=bin/worker\n'
    elif failure == 'shell-prefix':
        config = '[Service]\nExecStart=|worker\n'
    elif failure == 'supervisor':
        config = '[program:worker]\ncommand=worker\n'
    (units / 'worker.service').write_text(config)
    with pytest.raises((ValueError, OSError)):
        prune(root)
    assert old.is_dir()


@pytest.mark.parametrize('command', [
    '/bin/sh -c worker', '/bin/bash -lc worker', '-@/bin/sh custom-name -c worker',
    '/usr/bin/env worker', '/usr/bin/env -S "sh -c worker"',
    '/usr/bin/nohup worker', '/usr/bin/nice -n 5 worker', '/usr/bin/timeout 10 worker',
    '/usr/bin/busybox sh -c worker', '/usr/bin/python3.13 -c worker',
    '/usr/bin/python3 -I -m worker', '/usr/bin/node --eval worker',
    '/usr/bin/perl -e worker', '/usr/bin/ruby -e worker',
    '/bin/bash worker', '/bin/sh', '/usr/bin/python3 -',
    'shell-alias -c worker', '{alias} -c worker',
])
def test_interpreter_and_launcher_indirection_defers_retirement(
    fleet, executable_units, tmp_path, command,
):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units, paths, _ = executable_units
    shell = tmp_path / 'sh'
    shell.write_text('must never execute the service command')
    shell.chmod(0o755)
    alias = paths[0] / 'shell-alias'
    alias.symlink_to(shell)
    (units / 'worker.service').write_text(
        '[Service]\nExecStart=' + command.format(alias=alias) + '\n')
    with pytest.raises(ValueError, match='indirect service command'):
        prune(root)
    assert old.is_dir()


@pytest.mark.parametrize('command', [
    '/bin/sh {script}', '/bin/bash -- {script}',
    '/usr/bin/python3 -I -B {script}', '/usr/bin/node {script}',
    '/bin/true -c worker',
])
def test_literal_service_payloads_still_allow_retirement(
    fleet, executable_units, tmp_path, command,
):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units, _, _ = executable_units
    script = tmp_path / 'worker-script'
    script.write_text('must never execute this script')
    (units / 'worker.service').write_text(
        '[Service]\nExecStart=' + command.format(script=script) + '\n')
    assert prune(root)['status'] == 'complete'
    assert not old.exists() and script.exists()


def test_direct_interpreter_script_alias_keeps_release(fleet, executable_units, tmp_path):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units, _, _ = executable_units
    script = tmp_path / 'worker-script'
    script.symlink_to(old / 'payload')
    (units / 'worker.service').write_text(f'[Service]\nExecStart=/usr/bin/python3 -I -B {script}\n')
    assert prune(root)['status'] == 'deferred'
    assert old.exists() and script.resolve(strict=True).exists()


def test_late_interpreter_indirection_restores_quarantined_artifacts(
    fleet, executable_units, monkeypatch,
):
    root, _, activate = fleet
    activate('first')
    activate('second')
    activate('third')
    units, _, _ = executable_units
    service = units / 'worker.service'
    service.write_text('[Service]\nExecStart=/bin/true\n')
    checks = 0

    def acceptance(plan):
        nonlocal checks
        checks += 1
        if checks == 2:
            service.write_text('[Service]\nExecStart=/bin/sh -c worker\n')

    monkeypatch.setattr(cleanup, 'run_checks', acceptance)
    with pytest.raises(ValueError, match='indirect service command'):
        prune(root)
    plan = json.loads((root / retention.INVENTORY).read_text())
    assert checks == 2 and all(Path(p).exists() for p in plan['candidates'])
    assert not list(root.rglob('.cc-remote-retired-*'))


def test_dormant_alias_preserves_transitive_release_dependencies(fleet, tmp_path, monkeypatch):
    root, _, activate = fleet
    runtime, _ = activate('first')
    worker, _ = activate('second')
    (worker / 'runtime').symlink_to(runtime, target_is_directory=True)
    activate('third')
    activate('fourth')
    units = tmp_path / 'units'
    units.mkdir()
    alias = tmp_path / 'worker'
    alias.symlink_to(worker / 'payload')
    (units / 'dormant.service').write_text(f'[Service]\nExecStart={alias}\n')
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    assert prune(root)['status'] == 'deferred'
    assert worker.is_dir() and runtime.is_dir()


@pytest.mark.parametrize('assignment', [
    'EnvironmentFile={env}',
    'EnvironmentFile = {env}',
    '\tEnvironmentFile\t=\t{env}\t',
    'EnvironmentFile = -{env}',
    'EnvironmentFile = \\\n# ignored during continuation\n; also ignored\n  {env}',
    'EnvironmentFile \\\n = {env}',
    'EnvironmentFile = {env}\nEnvironmentFile =',
    'EnvironmentFile = {env}\r\n',
])
def test_environment_assignments_keep_dormant_release(fleet, tmp_path, monkeypatch, assignment):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units = tmp_path / 'units'
    dropin = units / 'dormant.service.d'
    dropin.mkdir(parents=True)
    (units / 'dormant.service').write_text('[Service]\nExecStart=/bin/true\n')
    env = tmp_path / 'external.env'
    env.write_text(f'CONFIG={old}/payload\n')
    (dropin / 'override.conf').write_text('[Service]\n' + assignment.format(env=env) + '\n')
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    assert prune(root)['status'] == 'deferred'
    assert old.is_dir() and (old / 'payload').read_text() == 'installed bytes'


@pytest.mark.parametrize('continued', [False, True])
def test_environment_path_with_spaces_is_one_filename(fleet, tmp_path, monkeypatch, continued):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units = tmp_path / 'units'
    units.mkdir()
    env = tmp_path / 'external settings.env'
    env.write_text(f'CONFIG={old}/payload\n')
    name = str(env).replace('external settings', 'external\\\nsettings') if continued else str(env)
    (units / 'dormant.service').write_text(f'[Service]\nEnvironmentFile=-{name}\n')
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    assert prune(root)['status'] == 'deferred'
    assert old.is_dir()


@pytest.mark.parametrize('value', [
    '-{env}\\x20suffix', '-"{env}"', "-'{env}'", '-{env}/%i', '-{env}/*',
    '-{env}/$NAME', '-relative.env', '--{env}',
])
def test_unresolved_environment_assignment_never_deletes(fleet, tmp_path, monkeypatch, value):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units = tmp_path / 'units'
    units.mkdir()
    (units / 'dormant.service').write_text(
        '[Service]\nEnvironmentFile = ' + value.format(env=tmp_path / 'external.env') + '\n')
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    with pytest.raises(ValueError, match='environment'):
        prune(root)
    assert old.is_dir()


def test_optional_missing_environment_and_empty_assignment_allow_retirement(fleet, tmp_path, monkeypatch):
    root, _, activate = fleet
    old, _ = activate('first')
    activate('second')
    activate('third')
    units = tmp_path / 'units'
    units.mkdir()
    (units / 'dormant.service').write_text(
        '[Service]\nEnvironmentFile =\n'
        f'EnvironmentFile = -{tmp_path}/missing.env\n'
        '# EnvironmentFile = /comment/missing.env\n'
        '; EnvironmentFile = /comment/missing.env\n')
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units])
    monkeypatch.setattr(retention, 'service_dependencies', SERVICE_DEPENDENCIES)
    assert prune(root)['status'] == 'complete'
    assert not old.exists()


@pytest.mark.parametrize('failure', ['none', 'wrong-protocol', 'offline', 'restarted', 'native-config'])
def test_wrapper_acceptance_binds_service_owner_public_route_and_fresh_config(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace
    from cc_remote import update_relay
    from deploy import work_registry_snapshot
    import dotenv

    root = tmp_path.resolve()
    release = root / 'releases/current'
    release.mkdir(parents=True)
    (release / 'release-manifest.json').write_text(json.dumps({
        'schema': 1, 'product_version': '4.0.9', 'protocol_version': 74,
        'git_sha': 'a' * 40, 'role': 'wrapper', 'os': 'linux', 'arch': 'x86_64',
        'python': '3.13.9', 'uv': '0.11.16',
    }))
    (root / 'installation.json').write_text(json.dumps({'schema': 1, 'user': 'service-owner'}))
    (root / 'current').symlink_to(release)
    row = {'release': str(release), 'role': 'wrapper', 'home': str(root),
           'service_file': '/etc/wrapper.service', 'started_at': 123, 'snapshot': str(root / 'snapshot')}
    calls = []
    identities = iter([{'pid': 1}, {'pid': 2 if failure == 'restarted' else 1}])
    monkeypatch.setattr(retention.sys, 'platform', 'linux')
    monkeypatch.setattr(retention, 'os', SimpleNamespace(geteuid=lambda: 0))
    monkeypatch.setattr(retention.pwd, 'getpwnam', lambda _: SimpleNamespace(pw_name='service-owner', pw_uid=1000))
    monkeypatch.setattr(retention, 'service_identity', lambda row: next(identities))
    monkeypatch.setattr(retention.time, 'sleep', lambda _: None)
    monkeypatch.setattr(dotenv, 'dotenv_values', lambda _: {'CC_REMOTE_MACHINE_ID': 'fixture-machine'})
    monkeypatch.setattr(work_registry_snapshot, 'resolve_wrapper_state_dir', lambda *a, **k: root / 'private')
    monkeypatch.setattr(update_relay, 'relay_origin', lambda _: 'https://relay.test')
    monkeypatch.setattr(update_relay, '_get_json', lambda _: {'machines': [] if failure == 'offline' else ['fixture-machine']})
    monkeypatch.setattr(update_relay, 'relay_release', lambda _: {'version': '4.0.9', 'protocol': 75 if failure == 'wrong-protocol' else 74})
    def command(argv):
        calls.append(argv)
        if failure == 'native-config':
            raise ValueError('native config failed')
        return ''
    monkeypatch.setattr(retention, 'command', command)
    if failure == 'none':
        retention.acceptance(root, row)
        assert any('verify' in call and str(root / 'snapshot') in call for call in calls)
    else:
        with pytest.raises(ValueError):
            retention.acceptance(root, row)
    assert calls[0][:4] == ['runuser', '-u', 'service-owner', '--']
    assert calls[0][-3:] == ['--live-config', '--state-dir', str(root / 'private')]


def test_stopped_independent_service_pointer_keeps_its_old_release(fleet):
    root, _, activate = fleet
    first, _ = activate('first')
    (root / 'service-current').symlink_to(first)
    activate('second')
    activate('third')
    assert prune(root)['status'] == 'deferred'
    assert first.is_dir()


def test_desktop_browser_markers_do_not_block_managed_retention(fleet, browser_singletons):
    root, _, activate = fleet
    first, _ = activate('first')
    second, _ = activate('second')
    third, _ = activate('third')
    browser_singletons(root)
    report = prune(root)
    assert report['status'] == 'complete'
    assert not first.exists() and second.is_dir() and third.is_dir()
    assert all((root / name).is_symlink() for name in
               ['SingletonCookie', 'SingletonLock', 'SingletonSocket'])


@pytest.mark.parametrize('name', ['SingletonCookie', 'SingletonLock', 'SingletonSocket'])
def test_browser_marker_names_do_not_exempt_actual_runtime_pointers(fleet, name):
    root, _, activate = fleet
    first, _ = activate('first')
    activate('second')
    activate('third')
    (root / name).symlink_to(first)
    assert prune(root)['status'] == 'deferred'
    assert first.is_dir()
