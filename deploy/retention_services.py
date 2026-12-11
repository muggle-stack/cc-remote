"""Discover current service references and load explicit pins for indirect paths."""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy import cleanup, release_retention as retention
from deploy.macos_service_scan import read_service_bytes

REVIEW = '.retention-services.json'


@dataclass
class ServiceObservation:
    definitions: set[Path]
    environment: set[Path]
    unit_environment: dict[Path, set[Path]]
    references: set[Path]
    inputs: dict[Path, bytes]
    records: dict[Path, dict]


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


def environment_files(path: Path, raw: bytes, *, home: Path | None = None) -> list[tuple[Path, bool]]:
    """Resolve literal environment files, including deterministic unit specifiers."""
    names = {path.name, path.resolve().name}
    if path.parent.name.endswith('.service.d'):
        names.add(path.parent.name.removesuffix('.d'))
    prefixes = {name.removesuffix('.service') for name in names
                if re.fullmatch(r'[A-Za-z0-9_.:-]+\.service', name)}
    result = []
    for line in retention.service_lines(raw):
        key, separator, value = line.partition(b'=')
        if not separator or key.strip() != b'EnvironmentFile':
            continue
        if home is not None and path.is_relative_to(home / '.config/systemd/user'):
            value = value.replace(b'%h', os.fsencode(home))
        values = ([value.replace(b'%p', prefix.encode()) for prefix in prefixes]
                  if b'%p' in value and prefixes else [value])
        for expanded in values:
            result.extend(retention.service_environment_files(key + b'=' + expanded))
    return result


def observe_inputs(context: dict, extra_files: set[Path], candidates: list[Path]) -> ServiceObservation:
    definitions = retention.service_files(context)
    home = Path(context['home'])
    profile = context.get('linux_service')
    environment = ({Path(profile[key]) for key in ('env_file', 'device_file')} & definitions
                   if profile else set())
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
            environments[path] = {p for p, _ in environment_files(path, raw, home=home)}
        except ValueError as error:
            raise ValueError(f'{path}: {error}') from error
        environment.update(environments[path])
    for path in sorted(environment - inputs.keys()):
        read(path, retention.MAX_SERVICE_FILE)
    # Extra files are literal path hints. They can include non-unit data such
    # as package indexes and use the aggregate read budget.
    extra_paths_seen = set()
    for path in sorted(extra_files - inputs.keys()):
        raw = read(path, retention.MAX_SERVICE_INPUTS)
        if candidates and b'/' in raw:
            # Recognize simple absolute path values and assignments in data.
            # Unit directives, quoting rules and other data are left alone.
            for line in raw.splitlines():
                if b'/' not in line:
                    continue
                key, sep, value = line.partition(b'=')
                if sep and re.fullmatch(rb'(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*', key.strip()):
                    line = value
                value = os.fsdecode(line.strip())
                if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                    value = value[1:-1]
                if not value.startswith('/'):
                    continue
                try:
                    literal = retention.service_literal_paths(value, atomic=True)
                except ValueError:
                    continue
                for dependency in literal - extra_paths_seen:
                    extra_paths_seen.add(dependency)
                    retention.require(len(extra_paths_seen) <= 8192, 'extra file path discovery exceeds limit')
                    references.update(map(Path, retention.service_path_dependencies(dependency, candidates)))
    return ServiceObservation(definitions, environment, environments, references, inputs, records)


def drop_in_names(name: str) -> set[str]:
    stem, suffix = name.removesuffix('.service'), '.service.d'
    prefix, marker, instance = stem.partition('@')
    names = {'service.d', name + '.d'}
    if marker and instance:
        names.add(prefix + '@' + suffix)
    names.update(prefix[:index + 1] + suffix for index, char in enumerate(prefix) if char == '-')
    return names


def approved_inputs(observed: ServiceObservation, saved: dict[Path, dict], extra_files: set[Path]) -> frozenset[Path]:
    same = {path for path, record in observed.records.items() if saved.get(path) == record}
    # Drop-ins share a unit's environment. Include reviewed paths that have
    # disappeared as well as new files, aliases, templates and type-wide rules.
    known_definitions = observed.definitions | (set(saved) - extra_files - observed.environment)
    drop_ins = defaultdict(set)
    aliases = defaultdict(set)
    for path in known_definitions:
        if path.suffix == '.conf' and path.parent.name.endswith('.d'):
            drop_ins[path.parent.name].add(path)
        if path.suffix == '.service':
            resolved = (observed.records.get(path) or saved.get(path, {})).get('resolved')
            if isinstance(resolved, str):
                aliases[resolved].add(path)

    scopes = defaultdict(set)
    for resolved, paths in aliases.items():
        related = paths | {
            drop
            for name in {Path(resolved).name, *(path.name for path in paths)}
            for directory in drop_in_names(name)
            for drop in drop_ins[directory]
        }
        for member in related:
            scopes[member].update(related)

    # A declared script can name another declared input. Refresh that closure
    # before allowing the opaque command, without binding unrelated extras.
    extra_markers = {path: {os.fsencode(path), os.fsencode(escape(str(path)))} for path in extra_files}

    def unchanged(path: Path) -> bool:
        related = {path, *scopes[path]}
        related.update(p for unit in tuple(related) for p in observed.unit_environment.get(unit, ()))
        if not related <= same:
            return False
        pending = list(related)
        while pending:
            raw = observed.inputs[pending.pop()]
            for extra, markers in extra_markers.items():
                if extra not in related and any(marker in raw for marker in markers):
                    if extra not in same:
                        return False
                    related.add(extra)
                    pending.append(extra)
        return True

    approved = {path for path in observed.definitions & same if unchanged(path)}
    unapproved_environment = {env for unit in observed.definitions - approved
                              for env in observed.unit_environment.get(unit, ())}
    return frozenset(approved | ((observed.environment & same) - unapproved_environment))


def draft(root: Path, context: dict, *, protected_paths: list[str], extra_files: list[str], note: str) -> dict:
    root = cleanup.absolute_path(str(root))
    for path in [*protected_paths, *extra_files]:
        retention.require(Path(path).is_absolute(), 'review paths must be absolute')
    retention.require(all(p == os.path.normpath(p) for p in extra_files),
                      'review inputs must be normalized')
    observed = observe_inputs(context, set(map(Path, extra_files)), [])
    return {'schema': 1, 'status': 'draft', 'installation_root': str(root), 'home': context['home'],
            'protected_paths': protected_paths, 'extra_files': extra_files,
            'note': note, 'snapshot': {'files': {str(path): record for path, record in observed.records.items()}}}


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
        return retention.inspect_service_files(retention.service_files(context), candidates)
    pins, digest = read_review(review, home)
    extra_files = set(map(Path, pins['extra_files']))
    observed = observe_inputs(context, extra_files, candidates)
    snapshot = pins.get('snapshot', {})
    saved = {}
    for entries in (snapshot.get('files', {}) if isinstance(snapshot, dict) else {}, pins.get('runtime_inputs', {})):
        if isinstance(entries, dict):
            saved.update({Path(path): record for path, record in entries.items() if isinstance(record, dict)})
    approved = approved_inputs(observed, saved, extra_files)
    found = referenced_candidates(observed.references, candidates)
    # Login scopes group existing processes and cannot start a dormant command.
    units = {p for p in observed.definitions if not p.name.endswith('.scope') and not p.parent.name.endswith('.scope.d')}
    found.update(retention.inspect_service_files(units | observed.environment, candidates, observed_inputs=observed.inputs,
                                                 approved_inputs=approved,
                                                 environment_inputs=frozenset(observed.environment)))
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
