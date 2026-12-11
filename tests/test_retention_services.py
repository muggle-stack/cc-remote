"""Explicit pins and current service inputs define release dependencies."""
from __future__ import annotations

import json
from pathlib import Path
import plistlib

import pytest

from deploy import release_retention as retention, retention_services as reviews


def test_user_home_specifier_only_resolves_in_that_users_own_units(tmp_path):
    home = tmp_path.resolve()
    unit = home / '.config/systemd/user/worker.service'
    raw = b'[Service]\nEnvironmentFile=%h/.config/worker.env\n'
    assert reviews.environment_files(unit, raw, home=home) == [(home / '.config/worker.env', False)]
    with pytest.raises(ValueError, match='dynamic or ambiguous service environment'):
        reviews.environment_files(Path('/usr/lib/systemd/user/worker.service'), raw, home=home)


def test_plist_argument_with_spaces_retains_intermediate_alias_owner(tmp_path):
    old = tmp_path.resolve() / 'old'
    old.mkdir()
    (old / 'payload').write_text('runtime')
    alias = tmp_path.resolve() / 'resource with spaces'
    alias.symlink_to(old / 'payload')
    service = tmp_path.resolve() / 'worker.plist'
    service.write_bytes(plistlib.dumps({'ProgramArguments': ['/usr/bin/cat', str(alias)]}))
    assert retention.inspect_service_files({service}, [old]) == [str(old)]


def test_dependency_matching_respects_components_and_nested_candidates():
    candidates = list(map(Path, ['/srv/build', '/srv/build/runtime', '/srv/build-copy', '/srv/other']))
    references = list(map(Path, ['/srv/build/runtime/lib/module.py', '/srv/build-copycat/file']))
    assert reviews.referenced_candidates(references, candidates) == {'/srv/build', '/srv/build/runtime'}


@pytest.fixture
def site(tmp_path, monkeypatch):
    root = tmp_path / 'install'
    old = root / 'releases/old'
    old.mkdir(parents=True)
    (old / 'payload').write_text('runtime')
    units = tmp_path / 'units'
    transient = tmp_path / 'run/transient'
    units.mkdir()
    transient.mkdir(parents=True)
    service = units / 'legacy.service'
    service.write_text('[Service]\nExecStart=/bin/sh -c true\n')
    context = {'home': str(tmp_path)}
    monkeypatch.setattr(retention, 'service_roots', lambda row: [units, transient])

    def approve(protected=(), extras=()):
        value = reviews.draft(root, context, protected_paths=list(map(str, protected)),
                              extra_files=list(map(str, extras)), note='Inspected this legacy command and its inputs.')
        value['status'] = 'reviewed'
        path = root / reviews.REVIEW
        path.write_text(json.dumps(value))
        path.chmod(0o600)
        return {**context, 'review': str(path)}

    return root, old, units, transient, service, context, approve


def test_review_is_opt_in_and_does_not_silence_default_guard(site):
    _, old, _, _, _, context, approve = site
    with pytest.raises(ValueError, match='indirect service command'):
        retention.service_dependencies(context, [old])
    assert retention.service_dependencies(approve(), [old]) == []


@pytest.mark.parametrize('reviewed', [False, True])
@pytest.mark.parametrize('missing', ['/run/user/1000', '/run/systemd/transient/finished.service'])
def test_disappearing_runtime_inputs_trigger_complete_rediscovery(site, monkeypatch, reviewed, missing):
    _, old, _, transient, service, context, approve = site
    service.write_text('[Service]\nExecStart=/usr/bin/true\n')
    context = approve() if reviewed else context
    monkeypatch.setattr(retention.sys, 'platform', 'linux')
    original = retention.service_files
    calls = []

    def discover(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise FileNotFoundError(2, 'runtime manager exited', missing)
        (transient / 'new.service').write_text(f'[Service]\nExecStart=/usr/bin/cat {old}/payload\n')
        return original(*args, **kwargs)

    monkeypatch.setattr(retention, 'service_files', discover)
    assert retention.service_dependencies(context, [old]) == [str(old)]
    assert len(calls) == 2


@pytest.mark.parametrize('missing,attempts', [('/run/user/1000', 3), ('/etc/systemd/system/broken.service', 1)])
def test_persistent_or_unresolved_missing_inputs_still_defer(site, monkeypatch, missing, attempts):
    _, old, _, _, _, context, _ = site
    monkeypatch.setattr(retention.sys, 'platform', 'linux')
    calls = []

    def discover(*args):
        calls.append(1)
        raise FileNotFoundError(2, 'missing service input', missing)

    monkeypatch.setattr(retention, 'service_files', discover)
    with pytest.raises(FileNotFoundError):
        retention.service_dependencies(context, [old])
    assert old.is_dir() and len(calls) == attempts


def test_legacy_review_loads_pins_and_reinspects_runtime_units(site):
    root, old, _, transient, _, _, approve = site
    pinned = old.with_name('pinned')
    pinned.mkdir()
    context = approve(protected=[pinned])
    path = root / reviews.REVIEW
    value = json.loads(path.read_text())
    # An existing schema-1 review may carry historical fingerprints.
    value['snapshot']['roots'] = [str(transient)]
    value['runtime_inputs'] = {str(transient / 'departed.service'): {'sha256': 'old'}}
    path.write_text(json.dumps(value))
    assert retention.service_dependencies(context, [old, pinned]) == [str(pinned)]
    service = transient / 'new.service'
    service.write_text(f'[Service]\nExecStart={old}/payload\n')
    assert retention.service_dependencies(context, [old, pinned]) == [str(old), str(pinned)]
    service.unlink()
    assert retention.service_dependencies(context, [old, pinned]) == [str(pinned)]


def test_review_keeps_direct_references_even_when_candidate_was_not_declared(site):
    _, old, _, _, service, _, approve = site
    service.write_text(f'[Service]\nExecStart=/bin/sh -c "cat {old}/payload"\n')
    assert retention.service_dependencies(approve(), [old]) == [str(old)]


@pytest.mark.parametrize('declare_package_status', [False, True])
def test_unrelated_service_and_package_database_changes_leave_other_releases_eligible(site, declare_package_status):
    _, pinned, units, _, service, _, approve = site
    eligible = pinned.with_name('eligible')
    eligible.mkdir()
    package_status = units.parent / 'package-status'
    package_status.write_text('Package: sample\nVersion: 1\n')
    if declare_package_status:
        service.write_text('[Service]\nExecStart=/usr/bin/true\n')
    approved = approve(extras=[package_status] if declare_package_status else [])
    package_status.write_text('Package: sample\nDescription: sample\n Environment="unmatched\n')
    with package_status.open('ab') as stream:
        stream.write(b' ' * (4 * 1024 * 1024))
    (units / 'new.service').write_text('[Service]\nExecStart=/usr/bin/true\n')
    (units / 'new.service.d').mkdir()
    (units / 'new.service.d/env.conf').write_text('[Service]\nEnvironment=MODE=preview\n')
    (units / 'socket.d').mkdir()
    (units / 'socket.d/env.conf').write_text('[Socket]\nEnvironment=MODE=preview\n')
    (units / 'unrelated-label.service').write_text(f'[Service]\nExecStart={pinned}/payload\n')
    assert retention.service_dependencies(approved, [pinned, eligible]) == [str(pinned)]


@pytest.mark.parametrize('changed_input', [
    'new-unit', 'command', 'environment', 'drop-in', 'removed-drop-in', 'type-drop-in', 'script', 'script-config',
])
def test_review_cannot_approve_new_indirect_service_inputs(site, changed_input):
    _, old, units, _, service, _, approve = site
    env = units.parent / 'worker.env'
    env.write_text('MODE=one\n')
    script = units.parent / 'worker.sh'
    config = units.parent / 'worker.conf'
    config.write_text('MODE=one\n')
    script.write_text(f'#!/bin/sh\n. {config}\nexit 0\n')
    service.write_text(f'[Service]\nExecStart=/bin/sh -c "exec {script}"\nEnvironmentFile={env}\n')
    dropin = units / ('service.d' if changed_input == 'type-drop-in' else 'legacy.service.d') / 'extra.conf'
    if changed_input == 'removed-drop-in':
        dropin.parent.mkdir()
        dropin.write_text('[Service]\nEnvironment=MODE=one\n')
    context = approve(extras=[script, config])
    assert retention.service_dependencies(context, [old]) == []

    if changed_input == 'new-unit':
        (units / 'new.service').write_text(f'[Service]\nExecStart=/bin/sh -c "exec {script}"\n')
    elif changed_input == 'command':
        service.write_text('[Service]\nExecStart=/bin/sh -c "exec $WORKER"\n')
    elif changed_input == 'environment':
        env.write_text('MODE=two\n')
    elif changed_input in {'drop-in', 'type-drop-in'}:
        dropin.parent.mkdir()
        dropin.write_text('[Service]\nEnvironment=MODE=two\n')
    elif changed_input == 'removed-drop-in':
        dropin.unlink()
    elif changed_input == 'script':
        script.write_text(f'#!/bin/sh\nexec {old}/payload\n')
    else:
        config.write_text('MODE=two\n')

    with pytest.raises(ValueError, match='indirect service command'):
        retention.service_dependencies(context, [old])


@pytest.mark.parametrize(('unit_name', 'dropin_name', 'alias', 'change'), [
    ('worker@.service', 'worker@one.service.d', None, 'add'),
    ('worker@.service', 'worker@one.service.d', None, 'edit'),
    ('worker@.service', 'worker@one.service.d', None, 'environment-file'),
    ('worker@.service', 'alias@one.service.d', 'alias@.service', 'remove'),
    ('team-worker@.service', 'team-@one.service.d', None, 'add'),
    ('worker.socket', 'worker.socket.d', None, 'edit'),
    ('worker.socket', 'socket.d', None, 'edit'),
    ('worker@.socket', 'worker@one.socket.d', None, 'add'),
])
def test_scoped_approval_tracks_all_systemd_dropins(site, unit_name, dropin_name, alias, change):
    _, old, units, _, service, _, approve = site
    service.unlink()
    unit = units / unit_name
    socket = unit.suffix == '.socket'
    section = 'Socket' if socket else 'Service'
    launch = 'ExecStartPost' if socket else 'ExecStart'
    unit.write_text(f'[{section}]\n'
                    + ('ListenStream=127.0.0.1:18886\n' if socket else '')
                    + f'Environment=ROOT={old.parent} VERSION={old.name if change == "remove" else "current"}\n'
                    + f"""{launch}=/bin/sh -c 'exec "$ROOT/$VERSION/payload"'\n""")
    if alias:
        (units / alias).symlink_to(unit)
    override = units / dropin_name / '20-env.conf'
    env_file = units.parent / 'worker.env'
    if change != 'add':
        override.parent.mkdir()
        override_value = f'EnvironmentFile={env_file}' if change == 'environment-file' else 'Environment=VERSION=current'
        override.write_text(f'[{section}]\n{override_value}\n')
    if change == 'environment-file':
        env_file.write_text('VERSION=current\n')
    context = approve()
    assert retention.service_dependencies(context, [old]) == []

    if change == 'remove':
        override.unlink()
    elif change == 'environment-file':
        env_file.write_text(f'VERSION={old.name}\n')
    else:
        override.parent.mkdir(exist_ok=True)
        override.write_text(f'[{section}]\nEnvironment=VERSION={old.name}\n')

    with pytest.raises(ValueError, match='indirect service command'):
        retention.service_dependencies(context, [old])
    assert old.is_dir()


def test_review_cannot_reuse_an_opaque_unit_after_its_override_is_removed(site, monkeypatch):
    _, old, units, _, service, _, approve = site
    vendor = units.parent / 'vendor'
    vendor.mkdir()
    (vendor / service.name).write_text(
        f'[Service]\nEnvironment=ROOT={old.parent} VERSION={old.name}\n'
        """ExecStart=/bin/sh -c 'exec "$ROOT/$VERSION/payload"'\n""")
    service.write_text('[Service]\nExecStart=/usr/bin/true\n')
    monkeypatch.setattr(retention, 'service_roots', lambda _: [units, vendor])
    context = approve()
    assert retention.service_dependencies(context, [old]) == []

    service.unlink()
    with pytest.raises(ValueError, match='indirect service command'):
        retention.service_dependencies(context, [old])


def test_socket_stop_pre_rejects_an_unreviewed_indirect_command(site):
    _, old, units, _, service, context, _ = site
    service.unlink()
    (units / 'worker.socket').write_text(
        '[Socket]\nListenStream=127.0.0.1:18886\nExecStopPre=/bin/sh -c worker\n')
    with pytest.raises(ValueError, match='indirect service command'):
        retention.service_dependencies(context, [old])


def test_review_tracks_a_retargeted_unit_alias_in_its_previous_scope(site):
    _, old, units, _, service, _, approve = site
    alias = units / 'alias.service'
    alias.symlink_to(service)
    replacement = units / 'replacement.service'
    replacement.write_text('[Service]\nExecStart=/usr/bin/true\n')
    context = approve()
    assert retention.service_dependencies(context, [old]) == []

    alias.unlink()
    alias.symlink_to(replacement)
    with pytest.raises(ValueError, match='indirect service command'):
        retention.service_dependencies(context, [old])


@pytest.mark.parametrize('change', ['global', 'add-include', 'remove-include', 'retarget-include',
                                    'quoted-include-name', 'optional-env', 'legacy-review',
                                    'unrelated', 'literal-after-change'])
def test_supervisor_approval_covers_the_whole_configuration(site, monkeypatch, change):
    from deploy import linux_service

    root, old, units, _, _, context, approve = site
    supervisor = units.parent / 'supervisor'
    supervisor.mkdir()
    main = supervisor / 'supervisord.conf'
    worker = supervisor / 'program-worker.conf'
    extra = supervisor / 'program-extra.conf'
    env = supervisor / 'wrapper.env'
    current = supervisor / 'current.ini'
    current.write_text('[program:helper]\ncommand=/usr/bin/true\n')
    extra_pattern = " '*-extra.conf'" if change == 'quoted-include-name' else ''
    worker.write_text(f"""[program:worker]
command=/bin/sh -c 'exec "{old.parent}/$VERSION/payload"'
autostart=false
""")

    def configure(version):
        main.write_text(f'[supervisord]\nenvironment=VERSION="{version}"\n'
                        f'\n[include]\nfiles=program-*.conf{extra_pattern}\n')

    configure('current')
    if change in {'remove-include', 'retarget-include'}:
        extra.symlink_to(current)
    context['linux_service'] = dict(manager='supervisor', name='worker', user='root', home=str(root),
                                    service_file=str(worker), env_file=str(env), device_file=str(supervisor / 'device.json'),
                                    supervisor_config=str(main))
    monkeypatch.setattr(linux_service, 'trusted', lambda _: None)
    reviewed = approve()
    assert retention.service_dependencies(reviewed, [old]) == []

    if change == 'unrelated':
        (units / 'unrelated.service').write_text('[Service]\nExecStart=/usr/bin/true\n')
        assert retention.service_dependencies(reviewed, [old]) == []
        return
    if change == 'literal-after-change':
        configure(old.name)
        alias = supervisor / 'runtime'
        alias.symlink_to(old)
        worker.write_text(f'[program:worker]\ncommand=/usr/bin/cat {alias}/payload\n')
        assert retention.service_dependencies(reviewed, [old]) == [str(old)]
        return
    if change == 'global':
        configure(old.name)
    elif change == 'add-include':
        extra.symlink_to(current)
    elif change == 'quoted-include-name':
        extra.with_name("'program-extra.conf'").symlink_to(current)
    elif change == 'remove-include':
        extra.unlink()
    elif change == 'retarget-include':
        replacement = supervisor / 'replacement.ini'
        replacement.write_bytes(current.read_bytes())
        extra.unlink()
        extra.symlink_to(replacement)
    elif change == 'optional-env':
        env.write_text(f'VERSION={old.name}\n')
    else:
        path = root / reviews.REVIEW
        previous = json.loads(path.read_text())
        previous['snapshot'].pop('supervisor_inputs', None)
        path.write_text(json.dumps(previous))

    with pytest.raises(ValueError, match='indirect service command'):
        retention.service_dependencies(reviewed, [old])


@pytest.mark.parametrize('command', ['{script}', '/bin/sh {script}'])
def test_new_direct_script_retains_a_release_named_in_the_script(site, command):
    _, old, units, _, _, _, approve = site
    context = approve()
    script = units.parent / 'worker.sh'
    script.write_text(f'#!/bin/sh\nexec {old}/payload\n')
    (units / 'new.service').write_text('[Service]\nExecStart=' + command.format(script=script) + '\n')
    assert retention.service_dependencies(context, [old]) == [str(old)]


def test_launchd_bare_program_follows_the_standard_search_path(site, monkeypatch):
    _, old, units, _, service, context, _ = site
    service.unlink()
    directory = units.parent / 'launchd-bin'
    directory.mkdir()
    (old / 'payload').chmod(0o755)
    (directory / 'worker').symlink_to(old / 'payload')
    monkeypatch.setattr(retention, 'LAUNCHD_EXECUTABLE_PATHS', (directory,))
    (units / 'worker.plist').write_bytes(plistlib.dumps({'ProgramArguments': ['worker']}))
    assert retention.service_dependencies(context, [old]) == [str(old)]


@pytest.mark.parametrize('setting', [
    'ExecStart={alias}',
    'ExecStart=/usr/bin/python3 -I {alias}',
    'ExecStart={alias} --mode=$MODE',
    'ExecStart=/bin/sh -c "$COMMAND" {alias}',
    'WorkingDirectory={alias}',
    'Environment=CONFIG={alias}',
])
def test_review_preserves_literal_dependency_aliases_without_explicit_protect(site, setting):
    _, old, units, _, service, _, approve = site
    alias = units.parent / 'external-worker'
    alias.symlink_to(old / 'payload')
    service.write_text('[Service]\n' + setting.format(alias=alias) + '\n')
    assert retention.service_dependencies(approve(), [old]) == [str(old)]


def test_review_rescans_literal_aliases_including_intermediate_release_owners(site):
    _, old, units, _, service, _, approve = site
    outside = units.parent / 'other-worker'
    outside.write_text('outside runtime')
    alias = units.parent / 'external-worker'
    alias.symlink_to(outside)
    service.write_text(f'[Service]\nExecStart={alias}\n')
    context = approve()
    assert retention.service_dependencies(context, [old]) == []
    (old / 'indirect-worker').symlink_to(outside)
    alias.unlink()
    alias.symlink_to(old / 'indirect-worker')
    assert retention.service_dependencies(context, [old]) == [str(old)]
    outside.unlink()
    with pytest.raises(OSError):
        retention.service_dependencies(context, [old])


def test_review_preserves_environment_and_bare_executable_search_dependencies(site, monkeypatch):
    _, old, units, _, service, _, approve = site
    search = units.parent / 'bin'
    search.mkdir()
    (search / 'worker').symlink_to(old / 'payload')
    (old / 'payload').chmod(0o755)
    env = units.parent / 'legacy.env'
    env.write_text(f'PATH={search}:$OTHER_PATH\n')
    service.write_text(f'[Service]\nExecStart=worker\nEnvironmentFile={env}\n')
    monkeypatch.setattr(retention, 'systemd_executable_paths', lambda: [])
    assert retention.service_dependencies(approve(), [old]) == [str(old)]


def test_review_preserves_plist_program_and_argument_aliases(site):
    _, old, units, _, service, _, approve = site
    service.unlink()
    alias = units.parent / 'worker-script'
    alias.symlink_to(old / 'payload')
    (units / 'worker.plist').write_bytes(plistlib.dumps({
        'Label': 'worker', 'Program': '/usr/bin/python3',
        'ProgramArguments': ['python3', '-I', str(alias)],
    }))
    assert retention.service_dependencies(approve(), [old]) == [str(old)]


def test_review_tracks_prefix_environment_file_and_alias_superset(site):
    _, old, units, _, service, _, approve = site
    service.write_text(f'[Service]\nEnvironmentFile=-{units.parent}/%p.env\n')
    alias = units / 'other.service'
    alias.symlink_to(service)
    env = units.parent / 'legacy.env'
    env.write_text('VALUE=original\n')
    context = approve()
    assert retention.service_dependencies(context, [old]) == []
    (units.parent / 'other.env').write_text(f'VALUE={old}/payload\n')
    assert retention.service_dependencies(context, [old]) == [str(old)]


@pytest.mark.parametrize('value', ['%i', '%p/%i', '%%p', '$UNKNOWN'])
def test_new_dynamic_environment_defers_even_with_an_existing_review_and_pin(site, value):
    _, old, _, _, service, _, approve = site
    context = approve(protected=[old])
    service.write_text(f'[Service]\nEnvironmentFile=-/etc/{value}.env\n')
    with pytest.raises(ValueError, match='dynamic or ambiguous service environment'):
        retention.service_dependencies(context, [old])


@pytest.mark.parametrize('change', ['unit', 'new-file', 'environment', 'optional-created', 'extra', 'roots'])
def test_changed_service_inputs_are_rescanned_for_dependencies(site, monkeypatch, change):
    _, old, units, _, service, _, approve = site
    env = units.parent / 'service.env'
    extra = units.parent / 'legacy-script'
    extra.write_text('known script input')
    if change != 'optional-created':
        env.write_text('KEY=one\n')
    service.write_text(f'[Service]\nExecStart=/usr/bin/true\nEnvironmentFile=-{env}\n')
    context = approve(extras=[extra])
    assert retention.service_dependencies(context, [old]) == []
    if change == 'unit':
        service.write_text(f'[Service]\nExecStart=/bin/cat {old}/payload\n')
    elif change == 'new-file':
        (units / 'new.service').write_text(f'[Service]\nWorkingDirectory={old}\n')
    elif change in {'environment', 'optional-created'}:
        env.write_text(f'KEY={old}/payload\n')
    elif change == 'extra':
        extra.write_text(f'WORKER={old}/payload\n')
    else:
        new_root = units.parent / 'new-load-path'
        new_root.mkdir()
        (new_root / 'new.service').write_text(f'[Service]\nExecStart={old}/payload\n')
        original = retention.service_roots
        monkeypatch.setattr(retention, 'service_roots', lambda row: [*original(row), new_root])
    assert retention.service_dependencies(context, [old]) == [str(old)]


def test_reviewed_aliases_are_resolved_again_and_keep_their_runtime(site):
    _, old, units, _, _, _, approve = site
    alias = units.parent / 'worker-runtime'
    other = units.parent / 'other'
    other.mkdir()
    alias.symlink_to(other)
    context = approve(protected=[alias])
    assert retention.service_dependencies(context, [old]) == []
    alias.unlink()
    alias.symlink_to(old)
    assert retention.service_dependencies(context, [old]) == [str(old)]


def test_indirect_script_input_alias_is_resolved_again(site):
    _, old, units, _, service, _, approve = site
    service.write_text('[Service]\nExecStart=/usr/bin/true\n')
    original = units.parent / 'original-script'
    replacement = old / 'replacement-script'
    original.write_text('same content')
    replacement.write_text('same content')
    alias = units.parent / 'script-alias'
    alias.symlink_to(original)
    context = approve(extras=[alias])
    assert retention.service_dependencies(context, [old]) == []
    alias.unlink()
    alias.symlink_to(replacement)
    assert retention.service_dependencies(context, [old]) == [str(old)]


def test_extra_file_path_value_retains_its_alias_target(site):
    _, old, units, _, _, _, approve = site
    alias = units.parent / 'worker alias'
    alias.symlink_to(old / 'payload')
    extra = units.parent / 'worker-config'
    extra.write_text(f'WORKER="{alias}"\n')
    assert retention.service_dependencies(approve(extras=[extra]), [old]) == [str(old)]


@pytest.mark.parametrize('arguments', ['exec "{alias}"', 'exec "{alias}" --option="$OPTION"'])
def test_extra_script_retains_literal_alias_in_command_arguments(site, arguments):
    _, old, units, _, service, _, approve = site
    alias = units.parent / 'runtime alias'
    alias.symlink_to(old / 'payload')
    script = units.parent / 'worker.sh'
    script.write_text('#!/bin/sh\n' + arguments.format(alias=alias) + '\n')
    service.write_text(f'[Service]\nExecStart=/bin/sh -c "exec {script}"\n')
    approved = approve(extras=[script])

    assert retention.service_dependencies(approved, [old]) == [str(old)]


@pytest.mark.parametrize('argument', ['./worker.sh', './"$WORKER".sh'])
def test_changed_declared_input_disables_opaque_launch_approval(site, argument):
    _, old, units, _, service, _, approve = site
    outside = units.parent / 'outside'
    outside.mkdir()
    script = outside / 'worker.sh'
    script.write_text('#!/bin/sh\nexit 0\n')
    service.write_text(f"[Service]\nWorkingDirectory={outside}\n"
                       f"Environment=WORKER=worker\nExecStart=/bin/sh -c 'exec {argument}'\n")
    approved = approve(extras=[script])
    assert not retention.service_dependencies(approved, [old])

    script.write_text(f'#!/bin/sh\nroot={old.parent}\nrelease={old.name}\nexec "$root/$release/payload"\n')
    with pytest.raises(ValueError, match='indirect service command'):
        retention.service_dependencies(approved, [old])
    assert old.is_dir()
    assert retention.service_dependencies(approve(protected=[old], extras=[script]), [old]) == [str(old)]


def test_dangling_service_alias_is_rechecked_when_its_target_appears(site):
    _, old, units, _, _, _, approve = site
    target = units.parent / 'missing.service'
    (units / 'alias.service').symlink_to(target)
    context = approve()
    assert retention.service_dependencies(context, [old]) == []
    target.write_text(f'[Service]\nExecStart={old}/payload\n')
    assert retention.service_dependencies(context, [old]) == [str(old)]


def test_transient_units_are_inspected_even_after_a_review(site):
    _, old, _, transient, _, _, approve = site
    context = approve()
    service = transient / 'new.service'
    service.write_text(f'[Service]\nExecStart={old}/payload\n')
    assert retention.service_dependencies(context, [old]) == [str(old)]
    service.write_text('[Service]\nExecStart=/usr/bin/python3 -m unrelated_worker\n')
    with pytest.raises(ValueError, match='indirect service command'):
        retention.service_dependencies(context, [old])


def test_login_scope_churn_does_not_invalidate_review_but_keeps_references(site):
    _, old, _, transient, _, _, approve = site
    context = approve()
    scope = transient / 'session-1.scope'
    scope.write_text('[Scope]\nDescription=Login session\n')
    assert retention.service_dependencies(context, [old]) == []
    scope.write_text(f'[Scope]\nDescription=Process in {old}\n')
    assert retention.service_dependencies(context, [old]) == [str(old)]


@pytest.mark.parametrize('invalid', ['draft', 'mode', 'home', 'root', 'symlink', 'unreadable'])
def test_invalid_or_unreadable_review_never_allows_cleanup(site, monkeypatch, invalid):
    root, old, _, _, service, _, approve = site
    context = approve()
    path = root / reviews.REVIEW
    value = json.loads(path.read_text())
    if invalid == 'draft':
        value['status'] = 'draft'
    elif invalid == 'mode':
        path.chmod(0o644)
    elif invalid == 'home':
        value['home'] = '/different'
    elif invalid == 'root':
        value['installation_root'] = '/different'
    elif invalid == 'symlink':
        other = path.with_suffix('.other')
        path.rename(other)
        path.symlink_to(other)
    elif invalid == 'unreadable':
        original = Path.read_bytes

        def denied(p):
            if p == service:
                raise PermissionError('cannot inspect current service')
            return original(p)

        monkeypatch.setattr(Path, 'read_bytes', denied)
    if invalid in {'draft', 'home', 'root'}:
        path.write_text(json.dumps(value))
    with pytest.raises((ValueError, OSError, retention.retirement.CleanupError)):
        retention.service_dependencies(context, [old])
