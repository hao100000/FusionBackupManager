import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

from FusionBackupManager.core import Backup, FusionRestartRequired, Store
from test_core import Adapter, item


SETTINGS = {'backup_scope': 'all', 'aps_client_id': 'never-persist-this'}


def projects(order='ABC'):
    return [SimpleNamespace(id=name, name='Display ' + name) for name in order]


def design(root, identity, version=1):
    part = item(version, identity)
    part.project_id = root
    part.project_name = 'Display ' + root
    return part


class ProjectAdapter(Adapter):
    def __init__(self, pause=None, fail=(), warnings=None):
        super().__init__([], fail)
        referenced = design('C', 'reference')
        self.by_project = {
            'A': [design('A', 'a')],
            'B': [referenced, design('B', 'b1'), design('B', 'b2')],
            'C': [referenced, design('C', 'c')],
        }
        self.visits = []
        self.pause = pause or (lambda _: None)
        self.warnings_by_visit = warnings or {}

    def iter_project(self, project, cancelled, warning, seen, index, total):
        self.visits.append(project.id)
        for message in self.warnings_by_visit.get((project.id, self.visits.count(project.id)), ()):
            warning(message)
        for part in self.by_project[project.id]:
            if part.key() not in seen:
                seen.add(part.key())
                self.pause(part)
                yield part


def crash(root):
    def stop(part):
        if part.file_id == 'b2':
            os._exit(23)

    Backup(root, ProjectAdapter(pause=stop, fail=['a']), SETTINGS).run(projects())


class ResumeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get('FBM_TEST_TMP'))
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def run_scan(self, adapter, order='ABC', refresh=None, **options):
        return Backup(self.root, adapter, SETTINGS, **options).run(projects(order), refresh)

    def checkpoint(self):
        return json.loads((self.root / '.backup-resume.json').read_text(encoding='utf-8'))

    def test_safety_stop_resumes_root_id_and_refresh_finds_updates(self):
        def stop(part):
            if part.file_id == 'b2':
                raise FusionRestartRequired('Restart Fusion')

        initial = ProjectAdapter(pause=stop)
        result = self.run_scan(initial)
        self.assertEqual(result['status'], 'RESTART_REQUIRED')
        self.assertEqual(self.checkpoint()['current'], 'B')
        self.assertEqual(self.checkpoint()['attempted'], ['A'])
        self.assertNotIn('never-persist-this', json.dumps(self.checkpoint()))
        self.assertEqual(initial.visits, ['A', 'B'])

        resumed = ProjectAdapter()

        def refresh(warning):
            self.assertEqual(resumed.visits, ['B', 'C'])
            resumed.by_project['A'] = [design('A', 'a', 2), design('A', 'new')]
            return projects('ABC')

        result = self.run_scan(resumed, 'CAB', refresh)
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(resumed.visits, ['B', 'C', 'A', 'B', 'C'])
        self.assertEqual(resumed.calls, [((part.file_id, part.version_id), 'f3d') for part in
                                        [design('B', 'b2'), design('C', 'c'), *resumed.by_project['A']]])
        self.assertEqual(self.checkpoint()['phase'], 'complete')
        self.assertIn('SCAN phase=initial resumed=True first=B', Path(result['log_path']).read_text(encoding='utf-8'))
        next_run = ProjectAdapter()
        self.run_scan(next_run)
        self.assertEqual(next_run.visits, list('ABCABC'))

    def test_process_exit_releases_guard_and_preserves_checkpoint_and_errors(self):
        result = subprocess.run(
            [sys.executable, '-c', "import sys; sys.path.insert(0, 'tests'); "
             "from test_project_resume import crash; crash(sys.argv[1])", str(self.root)],
            capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertTrue((self.root / '.backup.lock').exists())
        self.assertEqual(self.checkpoint()['current'], 'B')
        resumed = ProjectAdapter(fail=['a'])
        result = self.run_scan(resumed, 'CBA')
        self.assertEqual(resumed.visits, list('BCCBA'))
        self.assertNotIn(('b1', 'b1:version:1'), [key for key, _ in resumed.calls])
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertEqual(result['failed'], 1)
        self.assertEqual(len(result['unresolved']), 1)
        self.assertFalse((self.root / '.backup.lock').exists())

    def test_difference_stop_preserves_unresolved_and_retries_only_pending_roots(self):
        adapter = ProjectAdapter(fail=['a'], warnings={('A', 1): ['temporary listing failure'],
                                                      ('C', 2): ['persistent listing failure']})
        stopped = False

        def pause(part):
            nonlocal stopped
            if part.file_id == 'b2' and adapter.visits.count('B') == 2:
                stopped = True

        adapter.pause = pause
        result = self.run_scan(adapter, cancelled=lambda: stopped)
        self.assertEqual(result['status'], 'CANCELLED')
        self.assertEqual(result['scan_phase'], 'difference')
        self.assertEqual(self.checkpoint()['current'], 'B')
        self.assertEqual(self.checkpoint()['attempted'], ['A'])
        self.assertEqual(result['failed'], 1)
        self.assertFalse(any('temporary' in error for error in result['errors']))

        second = ProjectAdapter(warnings={('C', 1): ['persistent listing failure']})
        result = self.run_scan(second, 'CBA')
        self.assertEqual(second.visits, ['B', 'C'])
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertEqual({issue['kind'] for issue in result['unresolved']}, {'enumeration', 'output'})

    def test_recoverable_output_is_removed_and_missing_project_is_reported(self):
        adapter = ProjectAdapter(fail=['a'])

        def refresh(warning):
            adapter.failures = []
            return projects('AB')

        result = self.run_scan(adapter, refresh=refresh)
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertEqual(result['failed'], 0)
        self.assertEqual([issue['project_id'] for issue in result['unresolved']], ['C'])

    def test_existing_manifest_corrupt_checkpoint_and_changed_settings(self):
        Backup(self.root, Adapter([design('A', 'a')])).run(projects('A'))
        path = self.root / '.backup-resume.json'
        self.assertFalse(path.exists())
        path.write_text('{broken', encoding='utf-8')
        adapter = ProjectAdapter()
        result = self.run_scan(adapter, 'A')
        self.assertIn('Invalid backup resume checkpoint', result['warnings'][0])
        self.assertFalse(adapter.calls)
        self.assertEqual(len(Store(self.root).data['files']), 1)
        saved = self.checkpoint()
        saved.update(phase='initial', attempted=['A'])
        path.write_text(json.dumps(saved), encoding='utf-8')
        for settings in ({'backup_scope': 'selected'}, {'backup_scope': 'all', 'incremental': False}):
            Backup(self.root, Adapter([design('A', 'a')]), settings).run(projects('A'))
            self.assertEqual(self.checkpoint(), saved)
        changed = ProjectAdapter()
        Backup(self.root, changed, dict(SETTINGS, export_step=True)).run(projects('A'))
        self.assertEqual(changed.visits, ['A', 'A'])
        self.assertIn((design('A', 'a').key(), 'step'), changed.calls)
