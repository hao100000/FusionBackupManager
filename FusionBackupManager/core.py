"""Backup engine. No Fusion imports, credentials, or source design writes."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from contextlib import contextmanager


def now():
    return datetime.now(timezone.utc).isoformat()


def component(name, identity):
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(name)).strip(' .') or 'Untitled'
    if stem.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(10)), *(f'LPT{i}' for i in range(10))}:
        stem = '_' + stem
    return stem


def fingerprint(path):
    digest = hashlib.sha256()
    size = 0
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
            size += len(block)
    if not size:
        raise ValueError('Empty backup file')
    return size, digest.hexdigest()


def publish(source, target):
    """Atomic no-overwrite publication on the same volume."""
    if os.name == 'nt':
        # On Windows rename fails if the destination exists (unlike POSIX).
        os.rename(source, target)
    else:
        os.link(source, target)


@contextmanager
def staging_directory(parent, warning):
    """A cleanup failure must not discard a successfully published export."""
    parent = Path(parent).resolve()
    temporary = Path(tempfile.mkdtemp(prefix='.export-', dir=parent)).resolve()
    if temporary.parent != parent or not temporary.name.startswith('.export-'):
        raise ValueError('Unsafe staging directory')
    try:
        yield temporary
    finally:
        for attempt in range(3):
            try:
                shutil.rmtree(temporary)
                break
            except FileNotFoundError:
                break
            except OSError as exc:
                if attempt == 2:
                    warning('Temporary cleanup deferred (backup output is retained): ' + str(temporary) + ': ' + str(exc))
                else:
                    time.sleep(0.1 * (attempt + 1))


def replace_metadata(source, target):
    """Bounded retries for transient Windows sharing locks; never delete the target."""
    for attempt, delay in enumerate((0.05, 0.1, 0.2, 0.4, 0)):
        try:
            os.replace(source, target)
            return
        except OSError as exc:
            if attempt == 4 or getattr(exc, 'winerror', None) not in (5, 32, 33):
                raise
            time.sleep(delay)


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name, suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        replace_metadata(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


@contextmanager
def backup_lock(root):
    # Keep the guard inode in place so all processes lock the same file.
    guard = root / '.backup-guard'
    marker = root / '.backup.lock'
    signature = 'FBM guarded lock v1\n'
    with guard.open('a+b') as stream:
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise FileExistsError('Backup destination is locked: ' + str(root)) from exc
        if marker.is_file():
            with marker.open('rb') as owner:
                stale = owner.read(len(signature)) == signature.encode('ascii')
            if stale:
                marker.unlink()
        fd, temporary = tempfile.mkstemp(prefix='.backup-owner-', dir=root)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as owner:
                owner.write(signature + f'pid={os.getpid()} started={now()}')
            (os.rename if os.name == 'nt' else os.link)(temporary, marker)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        try:
            yield
        finally:
            marker.unlink()


@dataclass
class Item:
    file_id: str
    version_id: str
    version: int
    name: str
    project_id: str
    project_name: str
    folders: list = field(default_factory=list)  # [(original name, folder id)]
    modified: object = None
    extension: str = 'f3d'
    references: list = field(default_factory=list)
    reference_state: str = 'none'  # none, external, unknown
    warnings: list = field(default_factory=list)
    source: object = field(default=None, repr=False)

    def metadata(self):
        return {k: v for k, v in vars(self).items() if k != 'source'}

    def key(self):
        return self.file_id, self.version_id

    def location(self):
        return '/'.join([self.project_name] + [f[0] for f in self.folders] + [self.name])


DEFAULTS = dict(backup_directory='', backup_scope='selected', project_ids=[],
                export_fusion_archive=True, export_step_for_assemblies=True,
                export_step=False, incremental=True, keep_versions=True, cloud_f3z=False, cloud_f3d=False, aps_client_id='')


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.path = self.root / 'manifest.json'
        self.data = {'schema_version': 1, 'files': [], 'runs': []}
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding='utf-8'))
            if (self.data.get('schema_version') != 1 or not isinstance(self.data.get('files'), list)
                    or not isinstance(self.data.get('runs'), list)):
                raise ValueError('Invalid manifest schema; preserve it and follow doc/TESTING.md recovery')
            for entry in self.data['files']:
                if not isinstance(entry, dict) or not all(k in entry for k in ('file_id', 'version_id', 'local_path', 'sha256', 'size', 'format')):
                    raise ValueError('Invalid manifest entry')
                self.safe_path(entry['local_path'])
        names = self.data.get('path_names', {})
        if not isinstance(names, dict):
            raise ValueError('Invalid path name registry')
        for key, entry in names.items():
            if (not isinstance(entry, dict) or not isinstance(entry.get('identity'), str)
                    or not isinstance(entry.get('directory'), bool)
                    or not isinstance(entry.get('path'), str)
                    or entry['path'].casefold() != key):
                raise ValueError('Invalid path name reservation')
            self.safe_path(entry['path'])

    def safe_path(self, relative):
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
            raise ValueError('Invalid relative backup path')
        path = (self.root / relative).resolve()
        if self.root not in path.parents:
            raise ValueError('Backup path escapes destination')
        return path

    def valid(self, entry):
        try:
            return (entry.get('status') == 'verified' and
                    fingerprint(self.safe_path(entry['local_path'])) == (entry['size'], entry['sha256']))
        except (OSError, ValueError, KeyError):
            return False

    def current(self, item, fmt):
        return any(e['file_id'] == item.file_id and e['version_id'] == item.version_id
                   and e['format'] == fmt and self.valid(e) for e in self.data['files'])

    def save(self):
        if self.path.exists():
            # Preserve the previous on-disk revision before replacing the current one.
            # Copy the exact durable revision without parsing and serializing it again.
            fd, temporary = tempfile.mkstemp(prefix='.manifest.previous.', suffix='.tmp', dir=self.root)
            try:
                with os.fdopen(fd, 'wb') as output, self.path.open('rb') as source:
                    shutil.copyfileobj(source, output, 1024 * 1024)
                    output.flush()
                    os.fsync(output.fileno())
                replace_metadata(temporary, self.root / 'manifest.previous.json')
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        atomic_json(self.path, self.data)

    def _allocate_name(self, parent, label, identity, directory=False, extension=''):
        """Reserve readable paths by full identity, using hashes only on collision."""
        names = self.data.setdefault('path_names', {})
        # Directory identities keep their assigned path across reloads and renames.
        for entry in names.values():
            path = Path(entry['path'])
            if (entry['identity'] == identity and path.parent == parent
                    and entry['directory'] == directory
                    and (not (self.root / path).exists()
                         or (directory and (self.root / path).is_dir()))):
                return path
        occupied = {p.name.casefold() for p in (self.root / parent).iterdir()} if (self.root / parent).is_dir() else set()
        digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()
        suffixes = [''] + ['__' + digest[:n] for n in range(8, 65, 4)]
        index = 0
        while True:
            suffix = suffixes[index] if index < len(suffixes) else '__' + digest + '_' + str(index - len(suffixes) + 2)
            candidate = parent / (label + suffix + extension)
            key = candidate.as_posix().casefold()
            # Metadata names are reserved even before they exist on disk.
            reserved = parent == Path('.') and candidate.name.casefold() in {
                'logs', 'manifest.json', 'manifest.previous.json', 'last-result.json', '.backup.lock',
                '.backup-guard', '.backup-resume.json'}
            if not reserved and key not in names and candidate.name.casefold() not in occupied:
                names[key] = dict(path=candidate.as_posix(), identity=identity, directory=directory)
                return candidate
            index += 1

    def relative_destination(self, item, fmt, reserve=0):
        identity = lambda *parts: json.dumps(parts, ensure_ascii=False)
        relative = self._allocate_name(Path('.'), component(item.project_name, item.project_id),
                                       identity('project', item.project_id), directory=True)
        chain = [item.project_id]
        for name, ident in item.folders:
            chain.append(ident)
            relative = self._allocate_name(relative, component(name, ident),
                                           identity('folder', chain), directory=True)
        relative = self._allocate_name(relative, component(item.name, item.file_id) + f'_v{item.version}',
                                       identity('file', item.project_id, chain, item.file_id, item.version_id, fmt),
                                       extension='.' + fmt)
        # Keep the source hierarchy intact. Reserve room for export staging as well.
        units = lambda value: len(str(value).encode('utf-16-le')) // 2
        parent_length = units(self.root / relative.parent) + len('/.export-12345678/payload.' + fmt)
        if max(units(self.root / relative) + reserve, parent_length) > 240 or any(units(part) > 255 for part in relative.parts):
            raise ValueError('Destination path too long; choose a shorter backup directory. '
                             '保存先を短くしてください（元の階層は自動短縮しません）: ' + str(self.root / relative))
        return relative

    def destination(self, item, fmt):
        path = self.safe_path(self.relative_destination(item, fmt).as_posix())
        path.parent.mkdir(parents=True, exist_ok=True)
        return path



def formats(item, settings):
    if item.extension not in ('f3d', 'f3z'):
        # Fusion drawings/electronics are not generic downloadable files.
        if item.extension in ('f2d', 'fsch', 'fbrd', 'flbr') or not re.fullmatch(r'[a-z0-9]{1,12}', item.extension):
            raise ValueError('Unsupported Fusion file type: ' + item.extension)
        return [item.extension]
    result = []
    if item.reference_state == 'none' and settings['export_fusion_archive']:
        result.append('f3d')
    if settings.get('export_step') or (item.reference_state != 'none' and settings['export_step_for_assemblies']):
        result.append('step')
    # Keep STEP if the optional cloud archive fails; it is committed first.
    if (settings.get('cloud_f3z') and settings['export_fusion_archive']
            and item.reference_state in ('external', 'unknown')):
        result.append('f3z')
    return result


class Cancelled(Exception):
    pass


class FusionRestartRequired(Exception):
    """Pause before another local export can open a Fusion document."""


class ProjectScan:
    def __init__(self, backup, result):
        self.backup = backup
        self.result = result
        self.path = backup.root / '.backup-resume.json'
        settings = {key: backup.settings[key] for key in (
            'backup_scope', 'incremental', 'export_fusion_archive', 'export_step_for_assemblies',
            'export_step', 'keep_versions', 'cloud_f3z', 'cloud_f3d')}
        settings['hub_id'] = backup.settings.get('hub_id')
        self.state = dict(schema_version=1, settings=settings, phase='initial', current=None,
                          known=[], attempted=[], issues={}, manual={}, listing=[])
        self.pending_manual = {}
        self.resumed = False
        if self.path.exists():
            try:
                saved = json.loads(self.path.read_text(encoding='utf-8'))
                self.validate(saved)
                if saved['settings'] == settings and saved['phase'] != 'complete':
                    self.state = saved
                    self.resumed = True
                elif saved['settings'] != settings:
                    backup.log('SCAN checkpoint settings changed; starting a new scan')
            except (ValueError, TypeError, KeyError) as exc:
                message = 'Invalid backup resume checkpoint; starting a full scan: ' + str(exc)
                result['warnings'].append(message)
                backup.log('WARNING ' + message)
        self.save()

    @staticmethod
    def validate(state):
        def ids(values):
            return (isinstance(values, list)
                    and all(isinstance(value, str) and value for value in values)
                    and len(set(values)) == len(values))

        if (not isinstance(state, dict) or state['schema_version'] != 1
                or state['phase'] not in ('initial', 'difference', 'complete')
                or not isinstance(state['settings'], dict) or not isinstance(state['issues'], dict)
                or not isinstance(state['manual'], dict)
                or not isinstance(state['listing'], list)
                or not all(isinstance(message, str) for message in state['listing'])
                or not all(isinstance(entry, dict)
                           and all(isinstance(entry.get(key), str)
                                   for key in ('file_id', 'version_id', 'location', 'reason'))
                           for entry in state['manual'].values())
                or not ids(state['known']) or not ids(state['attempted'])
                or not set(state['attempted']).issubset(state['known'])
                or (state['current'] is not None and
                    (state['current'] not in state['known'] or state['current'] in state['attempted']))
                or not all(isinstance(issue, dict)
                           and issue.get('kind') in ('output', 'enumeration', 'project')
                           and issue.get('project_id') in state['known']
                           and isinstance(issue.get('message'), str)
                           and (issue['kind'] != 'output'
                                or all(isinstance(issue.get(key), str)
                                       for key in ('file_id', 'version_id', 'format')))
                           for issue in state['issues'].values())):
            raise ValueError('Invalid resume checkpoint schema')

    def save(self):
        atomic_json(self.path, self.state)

    def issue(self, kind, project_id, identity, message, **details):
        key = json.dumps([kind, *identity], ensure_ascii=False)
        value = dict(kind=kind, project_id=project_id, message=message, **details)
        if self.state['issues'].get(key) != value:
            self.state['issues'][key] = value
            self.save()
        self.backup.log('SCAN ' + kind + ' ' + message)
        return key

    def output(self, item, fmt, error=None):
        identity = (*item.key(), fmt)
        if error is not None:
            label = item.location() + (f' [{fmt.upper()}]' if fmt else '')
            self.issue('output', self.state['current'], identity, label + ': ' + str(error),
                       file_id=item.file_id, version_id=item.version_id, format=fmt)
        elif self.state['issues'].pop(json.dumps(['output', *identity], ensure_ascii=False), None):
            self.save()

    def items(self, projects, refresh):
        if self.state['phase'] == 'initial':
            yield from self.phase(projects)
            self.state.update(phase='difference', attempted=[])
            self.save()
        yield from self.phase(refresh or projects)

    def phase(self, projects):
        state, backup = self.state, self.backup
        self.result['scan_phase'] = state['phase']
        backup.progress(self.result, '')
        if backup.cancelled():
            raise Cancelled()
        if callable(projects):
            listing = []
            try:
                projects = projects(listing.append)
            finally:
                if listing:
                    state['listing'] = list(dict.fromkeys(state['listing'] + listing))
                    for message in listing:
                        backup.log('SCAN project listing ' + message)
                    self.save()
            if not listing:
                state['listing'] = []
        available = {project.id: project for project in projects}
        state['known'].extend(project_id for project_id in available if project_id not in state['known'])
        self.save()
        current = state['current']
        order = list(available)
        if current in available:
            order.remove(current)
            order.insert(0, current)
        pending = [project_id for project_id in order if project_id not in state['attempted']]
        backup.log(f"SCAN phase={state['phase']} resumed={self.resumed} first={pending[0] if pending else '-'}")
        for project_id in state['known']:
            key = json.dumps(['project', project_id], ensure_ascii=False)
            if project_id not in available:
                self.issue('project', project_id, (project_id,), 'Project unavailable: ' + project_id)
            else:
                state['issues'].pop(key, None)
        # An unavailable project stays unresolved, even though other projects can proceed.
        if current not in available:
            state['current'] = None
        self.save()
        seen = set()
        for index, project_id in enumerate(pending, 1):
            if backup.cancelled():
                raise Cancelled()
            state['current'] = project_id
            self.save()
            project = available[project_id]
            backup.log(f"SCAN project phase={state['phase']} id={project_id}")
            previous = {key for key, issue in state['issues'].items()
                        if issue['kind'] == 'enumeration' and issue['project_id'] == project_id}
            def warning(message):
                key = self.issue('enumeration', project_id, (project_id, message), message)
                previous.discard(key)
            items = backup.adapter.iter_project(project, backup.cancelled, warning, seen, index, len(pending))
            for item in items:
                for message in item.warnings:
                    warning(message)
                yield item
            if backup.cancelled():
                raise Cancelled()
            state['manual'] = self.manual_entries()
            self.pending_manual.clear()
            for key in previous:
                del state['issues'][key]
            state['attempted'].append(project_id)
            state['current'] = None
            self.save()

    def summarize(self):
        issues = list(self.state['issues'].values())
        issues.extend(dict(kind='project', project_id=None, message=message) for message in self.state['listing'])
        self.result.update(scan_phase=self.state['phase'], unresolved=issues)
        self.result['failed'] = len({(issue['file_id'], issue['version_id'])
                                     for issue in issues if issue['kind'] == 'output'})
        self.result['errors'].extend(issue['message'] for issue in issues)
        self.result['manual'] = list(self.manual_entries().values())

    def manual_entries(self):
        manual = dict(self.state['manual'])
        for key, entry in self.pending_manual.items():
            if entry is None:
                manual.pop(key, None)
            else:
                manual[key] = entry
        return manual


class Backup:
    def __init__(self, root, adapter, settings=None, progress=None, cancelled=None, activity=None):
        self.root = Path(root).resolve()
        self.adapter = adapter
        self.settings = dict(DEFAULTS, **(settings or {}))
        self.progress = progress or (lambda result, name: None)
        self.cancelled = cancelled or (lambda: False)
        self.activity = activity or (lambda event: None)

    def report(self, result, phase, item=None, fmt=''):
        self.activity(dict(phase=phase, project=item.project_name if item else '',
                           folder='/'.join(f[0] for f in item.folders) or 'プロジェクト直下' if item else '',
                           file=item.name if item else '', format=fmt,
                           counts={k: result[k] for k in ('total', 'total_known', 'completed', 'exported', 'skipped', 'failed')}))
        self.progress(result, item.name if item else '')

    def export(self, store, result, item, fmt):
        target = store.destination(item, fmt)
        # Export into an isolated sibling directory, with the real extension.
        def cleanup_warning(message):
            result['warnings'].append(message)
            self.log('WARNING ' + message)
        with staging_directory(target.parent, cleanup_warning) as temporary:
            temp = temporary / ('payload.' + fmt)
            self.report(result, 'exporting', item, fmt)
            if self.cancelled():
                raise Cancelled()
            self.adapter.export(item, fmt, temp)
            self.report(result, 'verifying', item, fmt)
            size, digest = fingerprint(temp)
            self.report(result, 'publishing', item, fmt)
            if fmt == 'f3z' and self.cancelled():
                raise Cancelled()
            publish(temp, target)
        entry = dict(item.metadata(), local_path=target.relative_to(self.root).as_posix(),
                     format=fmt, size=size, sha256=digest, status='verified',
                     verification='bytes_sha256_only; Fusion restore untested', backed_up_at=now())
        if fmt == 'f3z':
            entry.update(archive_origin='aps_downloads', restore_tested=False,
                         verification='bytes_sha256_and_zip_crc_structure_only; Fusion restore untested')
        if fmt == 'f3d' and getattr(self.adapter, 'cloud_native', False):
            entry.update(archive_origin='aps_storage', restore_tested=False,
                         verification='aps_version_lineage_storage_and_zip_crc; Fusion restore untested')
        store.data['files'].append(entry)
        try:
            self.report(result, 'recording', item, fmt)
            store.save()
        except Exception:
            store.data['files'].pop()
            raise
        return entry

    def run(self, projects, refresh_projects=None):
        self.root.mkdir(parents=True, exist_ok=True)
        with backup_lock(self.root):
            return self._run(projects, refresh_projects)

    def _run(self, projects, refresh_projects):
        result = dict(started=now(), ended=None, status='FAILED', total=0, total_known=False, completed=0,
                      exported=0, skipped=0, failed=0, manual=[], warnings=[], errors=[], references=[])
        log_dir = self.root / 'logs'
        log = None
        scan = None
        scan_finished = False
        try:
            log_dir.mkdir(exist_ok=True)
            log_path = log_dir / (datetime.now().strftime('%Y-%m-%d_%H%M%S') + '_' + uuid.uuid4().hex[:8] + '.log')
            result['log_path'] = str(log_path)
            log = log_path.open('w', encoding='utf-8')
            self.log = lambda msg: (log.write(now() + ' ' + msg + '\n'), log.flush())
            self.log('START destination=' + str(self.root))
            self.report(result, 'preparing')
            store = Store(self.root)  # malformed manifest fails before any export
            set_trace = getattr(self.adapter, 'set_trace', None)
            if callable(set_trace):
                set_trace(lambda event: self.log('ACTIVITY ' + json.dumps(event, ensure_ascii=False)))
            stream = getattr(self.adapter, 'iter_items', None)
            streaming = callable(stream)
            if self.settings['backup_scope'] == 'all' and self.settings['incremental']:
                scan = ProjectScan(self, result)
                streaming = True
                source = projects if callable(projects) else tuple(projects)
                items = scan.items(source, refresh_projects)
            elif streaming:
                items = stream(projects, self.cancelled, result['warnings'])
            else:
                items, warnings = self.adapter.enumerate(projects, self.cancelled)
                result['warnings'].extend(warnings)
                result['total'] = len(items)
                result['total_known'] = True
            for item in items:
                if self.cancelled():
                    raise Cancelled()
                if streaming:
                    result['total'] += 1
                for ref in item.references:
                    result['references'].append(dict(source_file_id=item.file_id, source_version_id=item.version_id, **ref))
                self.report(result, 'checking', item)
                self.log('FILE ' + json.dumps(item.metadata(), ensure_ascii=False))
                if not scan:
                    result['warnings'].extend(item.warnings)
                if item.extension in ('f3d', 'f3z') and not self.settings['export_fusion_archive']:
                    result['warnings'].append(item.location() + ': native archive disabled; STEP preserves shape only')
                manual_entry = None
                if item.reference_state != 'none':
                    manual_entry = dict(file_id=item.file_id, version_id=item.version_id,
                                        location=item.location(), reason='Manual F3Z export and restore test required; references=' + item.reference_state)
                if scan:
                    key = json.dumps(item.key(), ensure_ascii=False)
                    if manual_entry is not None or key in scan.state['manual']:
                        scan.pending_manual[key] = manual_entry
                elif manual_entry is not None:
                    result['manual'].append(manual_entry)
                changed = False
                file_failed = False
                def record_failure(fmt, exc):
                    result['failed'] += 1
                    if scan:
                        scan.output(item, fmt, exc)
                    else:
                        result['errors'].append(item.location() + ': ' + str(exc))
                        self.log('ERROR ' + result['errors'][-1])

                try:
                    wanted = formats(item, self.settings)
                except ValueError as exc:
                    wanted = []
                    file_failed = True
                    record_failure('', exc)
                if not wanted and not file_failed:
                    self.log('SKIP no export format enabled')
                    self.report(result, 'skipped', item)
                for fmt in wanted:
                    self.report(result, 'checking', item, fmt)
                    if self.cancelled():
                        raise Cancelled()
                    try:
                        if self.settings['incremental'] and store.current(item, fmt):
                            self.log('SKIP verified ' + fmt)
                            self.report(result, 'skipped', item, fmt)
                            entry = None
                        else:
                            entry = self.export(store, result, item, fmt)
                    except (Cancelled, FusionRestartRequired):
                        raise
                    except Exception as exc:
                        if not file_failed:
                            record_failure(fmt, exc)
                        elif scan:
                            scan.output(item, fmt, exc)
                        file_failed = True
                        if not scan:
                            break
                        continue
                    if scan:
                        scan.output(item, fmt)
                    if entry:
                        if not changed:
                            result['exported'] += 1
                        changed = True
                        self.log('EXPORTED ' + entry['local_path'])
                if manual_entry is not None and store.current(item, 'f3z'):
                    manual_entry['reason'] = 'F3Z downloaded; manual Fusion restore test required'
                if not changed and not file_failed:
                    result['skipped'] += 1
                result['completed'] += 1
                self.report(result, 'file_error' if file_failed else 'file_done', item)
                if self.cancelled():
                    raise Cancelled()
            result['total_known'] = True
            if self.cancelled():
                raise Cancelled()
            scan_finished = scan is not None
            result['status'] = ('FAILED' if result['failed'] and result['failed'] == result['total'] and not scan
                                else 'PARTIAL' if result['failed'] or result['manual'] or result['warnings'] else 'SUCCESS')
        except FusionRestartRequired as exc:
            result['status'] = 'RESTART_REQUIRED'
            result['restart_reason'] = str(exc)
            self.log('PAUSE ' + str(exc))
        except Cancelled:
            result['status'] = 'CANCELLED'
        except Exception as exc:
            result['errors'].append(str(exc))
            result['status'] = 'FAILED'
        finally:
            result['ended'] = now()
            try:
                if scan:
                    scan.summarize()
                    if scan_finished:
                        result['scan_phase'] = 'complete'
                        result['status'] = ('PARTIAL' if result['unresolved'] or result['manual'] or result['warnings']
                                            else 'SUCCESS')
                if 'store' in locals():
                    self.report(result, 'finalizing')
                    entries_by_version = {}
                    for entry in store.data['files']:
                        if entry['format'] == 'f3d':
                            entries_by_version.setdefault((entry['file_id'], entry['version_id']), []).append(entry)
                    verified_references = {}
                    for ref in result['references']:
                        key = (ref['file_id'], ref['version_id'])
                        if key not in verified_references:
                            verified_references[key] = any(store.valid(e) for e in entries_by_version.get(key, ()))
                        ref['backed_up'] = verified_references[key]
                    store.data['runs'].append(result)
                    store.save()
                atomic_json(self.root / 'last-result.json', result)
                if scan_finished:
                    scan.state.update(phase='complete')
                    scan.save()
                if log:
                    self.log('END ' + json.dumps(result, ensure_ascii=False))
            except Exception as exc:
                result['status'] = 'FAILED'
                result['errors'].append('Could not persist final report: ' + str(exc))
                if log:
                    self.log('FAILED final report persistence: ' + str(exc))
                try:
                    atomic_json(self.root / 'last-result.json', result)
                except OSError:
                    pass  # The returned UI result and error log still report this failure.
            finally:
                if 'items' in locals() and callable(getattr(items, 'close', None)):
                    items.close()
                if callable(getattr(self.adapter, 'set_trace', None)):
                    self.adapter.set_trace(None)
                if log:
                    log.close()
        return result


def verify(root):
    store = Store(root)
    return [dict(local_path=e['local_path'], valid=store.valid(e), format=e['format'])
            for e in store.data['files']]
