"""Discover current service references and load explicit pins for indirect paths."""
from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy import cleanup, release_retention as retention
from deploy.macos_service_scan import read_service_bytes

REVIEW = '.retention-services.json'
SYSTEMD_UNIT_TYPES = frozenset({
    'service', 'socket', 'device', 'mount', 'automount', 'swap',
    'target', 'path', 'timer', 'slice', 'scope',
})


@dataclass
class ServiceObservation:
    definitions: set[Path]
    environment: set[Path]
    unit_environment: dict[Path, set[Path]]
    references: set[Path]
    inputs: dict[Path, bytes]
    records: dict[Path, dict]
    supervisor_configs: tuple[Path, ...]
    supervisor_inputs: list[Path]


def observe(path: Path, limit: int) -> tuple[dict, bytes, list[Path]]:
    """Keep intermediate aliases, including the owners of a dangling unit link."""
    pending = list(path.parts[1:])
    current = Path('/')
    links, references = [], []
    while pending:
        part = pending.pop(0)
        if part == '..':
            current = current.parent
            continue
        current /= part
        references.append(current)
        try:
            info = current.lstat()
        except FileNotFoundError:
            current = current.joinpath(*pending)
            break
        if stat.S_ISLNK(info.st_mode):
            target = os.readlink(current)
            links.append([str(current), target])
            retention.require(len(links) <= 64, 'cyclic service alias')
            next_path = Path(target)
            current = Path('/') if next_path.is_absolute() else current.parent
            pending = list(next_path.parts[1:] if next_path.is_absolute() else next_path.parts) + pending
    binding = {'resolved': str(current), 'links': links}
    try:
        info = current.stat()
    except FileNotFoundError:
        return {**binding, 'kind': 'missing'}, b'', references
    if current == Path('/dev/null') and stat.S_ISCHR(info.st_mode):
        return {**binding, 'kind': 'masked'}, b'', references
    retention.require(stat.S_ISREG(info.st_mode) and info.st_size <= limit,
                      f'service inventory file is not a bounded regular file: {path}')
    raw = read_service_bytes(current)
    retention.require(len(raw) <= limit, f'service inventory file exceeds limit: {path}')
    return {**binding, 'kind': 'file', 'sha256': hashlib.sha256(raw).hexdigest(),
            'mode': stat.S_IMODE(info.st_mode), 'uid': info.st_uid}, raw, references


def environment_files(path: Path, raw: bytes, *, home: Path | None = None,
                      user_roots: tuple[Path, ...] = ()) -> list[tuple[Path, bool]]:
    """Resolve literal environment files, including deterministic unit specifiers."""
    names = {path.name, path.resolve().name}
    if path.parent.name.endswith('.service.d'):
        names.add(path.parent.name.removesuffix('.d'))
    prefixes = {name.removesuffix('.service') for name in names
                if re.fullmatch(r'[A-Za-z0-9_.:-]+\.service', name)}
    user_unit = home is not None and any(path.is_relative_to(root)
                                         for root in user_roots or (home / '.config/systemd/user',))
    result = []
    for line in retention.service_lines(raw):
        key, separator, value = line.partition(b'=')
        if not separator or key.strip() != b'EnvironmentFile':
            continue
        values = ([value.replace(b'%p', prefix.encode()) for prefix in prefixes]
                  if b'%p' in value and prefixes else [value])
        for expanded in values:
            result.extend(retention.service_environment_files(key + b'=' + expanded, home=home if user_unit else None))
    return result


def supervisor_files(context: dict) -> tuple[tuple[Path, ...], list[Path]]:
    profile = context.get('linux_service')
    if not profile:
        return (), []
    from deploy.linux_service import config_files, validate
    validate(profile)
    configs = config_files(Path(profile['supervisor_config']), preserve_aliases=True)
    return tuple(configs), [Path(profile[key]) for key in ('env_file', 'device_file')]


def observe_inputs(context: dict, extra_files: set[Path], candidates: list[Path]) -> ServiceObservation:
    definitions = retention.service_files(context)
    home = Path(context['home'])
    user_roots = retention.user_unit_roots(context)
    supervisor_configs, supervisor_environment = supervisor_files(context)
    definitions.update(supervisor_configs)
    # Record absence as well, so creating an optional input invalidates the review.
    environment = set(supervisor_environment) - set(supervisor_configs)
    definitions -= environment
    markers = [(p, os.fsencode(p)) for p in candidates]
    references, inputs, records = set(), {}, {}
    environments = {}
    size = 0

    def read(path: Path, limit: int) -> bytes:
        nonlocal size
        record, raw, aliases = observe(path, min(limit, retention.MAX_SERVICE_INPUTS - size))
        size += len(raw)
        retention.require(len(inputs) < 8192, 'service inventory exceeds limit')
        references.update(aliases)
        references.update(p for p, marker in markers if marker in raw)
        inputs[path], records[path] = raw, record
        return raw

    for path in sorted(definitions):
        raw = read(path, retention.MAX_SERVICE_FILE)
        if path.suffix == '.plist' or path.name.endswith('.scope') or path.parent.name.endswith('.scope.d'):
            continue
        try:
            environments[path] = {p for p, _ in environment_files(path, raw, home=home, user_roots=user_roots)}
        except ValueError as error:
            raise ValueError(f'{path}: {error}') from error
        environment.update(environments[path])
    for path in sorted(environment - inputs.keys()):
        read(path, retention.MAX_SERVICE_FILE)
    # Declared data and scripts use the aggregate budget and a literal path
    # scan. Unit directive parsing only applies to service definitions.
    extra_paths_seen = set()
    for path in sorted(extra_files - inputs.keys()):
        raw = read(path, retention.MAX_SERVICE_INPUTS)
        if candidates and b'/' in raw:
            # Include literal operands in script commands and whole path
            # values, including filenames with spaces.
            for line in raw.splitlines():
                if b'/' not in line:
                    continue
                key, sep, value = line.partition(b'=')
                if sep and re.fullmatch(rb'(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*', key.strip()):
                    line = value
                value = os.fsdecode(line.strip())
                literal = retention.reviewed_literal_paths(value)
                if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                    value = value[1:-1]
                if value.startswith('/'):
                    literal.update(retention.reviewed_literal_paths(value, atomic=True))
                for dependency in literal - extra_paths_seen:
                    extra_paths_seen.add(dependency)
                    retention.require(len(extra_paths_seen) <= 8192, 'extra file path discovery exceeds limit')
                    references.update(map(Path, retention.service_path_dependencies(dependency, candidates)))
    return ServiceObservation(definitions, environment, environments, references, inputs, records,
                              supervisor_configs, [*supervisor_configs, *supervisor_environment])


def systemd_unit_family(name: str) -> str | None:
    stem, _, kind = name.rpartition('.')
    if not stem or kind not in SYSTEMD_UNIT_TYPES:
        return None
    prefix, template, _ = stem.partition('@')
    return f'{prefix}@.{kind}' if template else name


def systemd_dropin_families(family: str) -> set[str]:
    stem, _, kind = family.rpartition('.')
    prefix, template, _ = stem.partition('@')
    families = {family, kind}
    for index, char in enumerate(prefix):
        if char == '-' and index:
            truncated = prefix[:index + 1]
            families.add(f'{truncated}.{kind}')
            if template:
                families.add(f'{truncated}@.{kind}')
    return families


def systemd_scopes(definitions: set[Path], current: dict[Path, dict],
                   reviewed: dict[Path, dict]) -> Iterator[set[Path]]:
    """Group declarations and drop-ins that can contribute to one load."""
    units: dict[str, set[Path]] = defaultdict(set)
    dropins: dict[str, set[Path]] = defaultdict(set)
    targets: dict[tuple[str, str], set[str]] = defaultdict(set)
    for path in definitions:
        if path.suffix == '.conf' and path.parent.name.endswith('.d'):
            name = path.parent.name.removesuffix('.d')
            family = name if name in SYSTEMD_UNIT_TYPES else systemd_unit_family(name)
            if family:
                dropins[family].add(path)
            continue
        family = systemd_unit_family(path.name)
        if not family:
            continue
        units[family].add(path)
        # Keep both bindings so a removed or retargeted alias invalidates
        # approvals in the family that used to load its drop-ins too.
        for record in (current.get(path, {}), reviewed.get(path, {})):
            resolved = record.get('resolved')
            if not isinstance(resolved, str) or record.get('kind') == 'masked':
                continue
            target = Path(resolved)
            names = targets[resolved, path.suffix]
            names.add(family)
            canonical = systemd_unit_family(target.name)
            if canonical and target.suffix == path.suffix:
                names.add(canonical)

    aliases: dict[str, set[str]] = defaultdict(set)
    for names in targets.values():
        if len(names) > 1:
            anchor = next(iter(names))
            for alias in names - {anchor}:
                aliases[anchor].add(alias)
                aliases[alias].add(anchor)

    remaining = units.keys() | dropins.keys() | aliases.keys()
    while remaining:
        family = remaining.pop()
        related = {family}
        pending = [family]
        while pending:
            linked = remaining.intersection(aliases.get(pending.pop(), ()))
            remaining.difference_update(linked)
            related.update(linked)
            pending.extend(linked)
        scope = {path for name in related for path in units.get(name, ())}
        scope.update(path for name in related for group in systemd_dropin_families(name)
                     for path in dropins.get(group, ()))
        yield scope


def approved_inputs(observed: ServiceObservation, saved: dict[Path, dict], extra_files: set[Path],
                    reviewed_supervisor: object) -> frozenset[Path]:
    same = {path for path, record in observed.records.items() if saved.get(path) == record}
    # Schema 1 declares extra files for the whole review. An opaque command
    # can reach them through a relative path, a sourced script or variables.
    if not extra_files <= same:
        return frozenset()
    # A template may have instance drop-ins without any separate instance file.
    # Compare all possible inputs across review and current load paths.
    known_definitions = observed.definitions | (set(saved) - extra_files - observed.environment)
    unchanged = {path for path in observed.definitions & same
                 if same.issuperset(observed.unit_environment.get(path, ()))}
    blocked = set()
    for scope in systemd_scopes(known_definitions, observed.records, saved):
        if not scope <= unchanged:
            blocked.update(scope)
    # Supervisor merges one shared configuration in include order. An unchanged
    # program can inherit different settings from any member of the tree.
    if observed.supervisor_inputs and (
        reviewed_supervisor != [str(path) for path in observed.supervisor_inputs]
        or not same.issuperset(observed.supervisor_inputs)
    ):
        blocked.update(observed.supervisor_inputs)
    approved = unchanged - blocked
    unapproved_environment = {env for unit in observed.definitions - approved
                              for env in observed.unit_environment.get(unit, ())}
    return frozenset(approved | ((observed.environment & same) - unapproved_environment - blocked))


def draft(root: Path, context: dict, *, protected_paths: list[str], extra_files: list[str], note: str) -> dict:
    root = cleanup.absolute_path(str(root))
    for path in [*protected_paths, *extra_files]:
        retention.require(Path(path).is_absolute(), 'review paths must be absolute')
    retention.require(all(p == os.path.normpath(p) for p in extra_files),
                      'review inputs must be normalized')
    observed = observe_inputs(context, set(map(Path, extra_files)), [])
    snapshot = {'files': {str(path): record for path, record in observed.records.items()}}
    if observed.supervisor_inputs:
        snapshot['supervisor_inputs'] = list(map(str, observed.supervisor_inputs))
    return {'schema': 1, 'status': 'draft', 'installation_root': str(root), 'home': context['home'],
            'protected_paths': protected_paths, 'extra_files': extra_files,
            'note': note, 'snapshot': snapshot}


def referenced_candidates(references: set[Path] | list[Path], candidates: list[Path]) -> set[str]:
    """Match complete path components without a candidate × reference scan."""
    names = {str(p) for p in candidates}
    found = set()
    for reference in references:
        name = str(reference)
        while name:
            if name in names:
                found.add(name)
            if name == '/':
                break
            name = name.rpartition('/')[0] or '/'
    return found


def read_review(path: Path, home: str | None) -> tuple[dict, str]:
    root = path.parent
    info = path.stat()
    retention.require(path.name == REVIEW and info.st_uid == root.stat().st_uid
                      and not stat.S_IMODE(info.st_mode) & 0o077,
                      'service review must be private and owned by the installation owner')
    value, digest = cleanup.read_json(path, owner_uid=root.stat().st_uid)
    retention.require(value.get('schema') == 1 and value.get('status') == 'reviewed'
                      and value.get('installation_root') == str(root) and value.get('home') == home
                      and isinstance(value.get('note'), str) and bool(value['note'].strip()),
                      'service review is incomplete or belongs to another installation')
    for key in ('extra_files', 'protected_paths'):
        retention.require(isinstance(value.get(key), list) and len(value[key]) <= 128
                          and all(isinstance(p, str) and Path(p).is_absolute() for p in value[key]),
                          'invalid reviewed dependency paths')
    retention.require(all(p == os.path.normpath(p) for p in value['extra_files']),
                      'review inputs must be normalized')
    return value, digest


def dependencies(context: dict, candidates: list[Path]) -> list[str]:
    home = context.get('home')
    review = cleanup.absolute_path(context['review']) if context.get('review') else None
    if review is None or not (review.exists() or review.is_symlink()):
        files = retention.service_files(context)
        configs, environment = supervisor_files(context)
        files.update(configs)
        files.update(path for path in environment if path.exists())
        return retention.inspect_service_files(
            files, candidates, supervisor_configs=configs, user_home=Path(home) if home else None,
            user_roots=retention.user_unit_roots(context) if home else (),
        )
    pins, digest = read_review(review, home)
    extra_files = set(map(Path, pins['extra_files']))
    observed = observe_inputs(context, extra_files, candidates)
    snapshot = pins.get('snapshot', {})
    saved = {}
    for entries in (snapshot.get('files', {}) if isinstance(snapshot, dict) else {}, pins.get('runtime_inputs', {})):
        if isinstance(entries, dict):
            saved.update({Path(path): record for path, record in entries.items() if isinstance(record, dict)})
    reviewed_supervisor = snapshot.get('supervisor_inputs') if isinstance(snapshot, dict) else None
    approved = approved_inputs(observed, saved, extra_files, reviewed_supervisor)
    found = referenced_candidates(observed.references, candidates)
    # Login scopes group existing processes and cannot start a dormant command.
    units = {p for p in observed.definitions if not p.name.endswith('.scope') and not p.parent.name.endswith('.scope.d')}
    units.update(observed.supervisor_configs)
    found.update(retention.inspect_service_files(units | observed.environment, candidates, observed_inputs=observed.inputs,
                                                 approved_inputs=approved,
                                                 environment_inputs=frozenset(observed.environment),
                                                 supervisor_configs=observed.supervisor_configs))
    for dependency in pins['protected_paths']:
        found.update(retention.service_path_dependencies(Path(dependency), candidates))
    retention.require(read_review(review, home)[1] == digest, 'service review changed during inspection')
    return sorted(found)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--protect', action='append', default=[])
    parser.add_argument('--extra-file', action='append', default=[])
    parser.add_argument('--note', required=True)
    args = parser.parse_args()
    root = cleanup.absolute_path(str(args.root))
    rows = retention.read_ledger(root)['generations']
    row = next(r for r in rows if r['release'] == str((root / 'current').resolve()) and r['phase'] == 'committed')
    retention.require(not args.output.exists(), 'review output already exists')
    value = draft(root, row, protected_paths=args.protect, extra_files=args.extra_file, note=args.note)
    cleanup.write_journal(args.output, value)
    print('Draft saved. Verify the declared pins and inputs before marking it reviewed.')


if __name__ == '__main__':
    main()
