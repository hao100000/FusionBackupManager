import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from FusionBackupManager.core import (Backup, FusionRestartRequired, Item, Store, atomic_json, component,
                                      fingerprint, verify, formats, DEFAULTS, publish)


def item(version=1, identity='file', **kwargs):
    return Item(identity, f'{identity}:version:{version}', version, 'Part', 'project', 'Project', **kwargs)


class Adapter:
    def __init__(self, items, failures=(), warnings=()):
        self.items, self.failures, self.warnings = items, failures, list(warnings)
        self.calls = []

    def enumerate(self, projects, cancelled):
        return self.items, self.warnings

    def export(self, source, fmt, path):
        self.calls.append((source.key(), fmt))
        path.write_bytes((source.version_id + ':' + fmt).encode())
        if source.file_id in self.failures:
            raise ConnectionError('offline')


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('FBM_TEST_TMP'))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def run_backup(self, items=None, **kwargs):
        adapter = Adapter(items or [item()])
        return Backup(self.root, adapter, **kwargs).run(['project']), adapter

    def test_initial_incremental_versions_and_cloud_deletion(self):
        first, adapter = self.run_backup()
        self.assertEqual(first['status'], 'SUCCESS')
        self.assertEqual(len(adapter.calls), 1)
        original = Store(self.root).data['files'][0]
        old_bytes = (self.root / original['local_path']).read_bytes()
        second, adapter = self.run_backup()
        self.assertEqual(second['skipped'], 1)
        self.assertEqual(adapter.calls, [])
        third, _ = self.run_backup([item(5)])
        self.assertEqual(third['exported'], 1)
        self.assertEqual(len(Store(self.root).data['files']), 2)
        self.assertEqual((self.root / original['local_path']).read_bytes(), old_bytes)
        Backup(self.root, Adapter([])).run([])
        self.assertEqual(len(Store(self.root).data['files']), 2)

    def test_missing_and_corrupted_files_reexport_without_overwrite(self):
        self.run_backup()
        entry = Store(self.root).data['files'][0]
        target = self.root / entry['local_path']
        target.unlink()
        result, adapter = self.run_backup()
        self.assertEqual(result['exported'], 1)
        target.write_bytes(b'damage')
        result, _ = self.run_backup()
        self.assertEqual(result['exported'], 1)
        self.assertEqual(target.read_bytes(), b'damage')
        self.assertEqual(len(list(self.root.rglob('*.f3d'))), 2)

    def test_failure_continues_and_does_not_publish_temporary_file(self):
        adapter = Adapter([item(identity='bad'), item(identity='good')], ['bad'])
        result = Backup(self.root, adapter).run([])
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertEqual((result['failed'], result['exported']), (1, 1))
        self.assertEqual(len(Store(self.root).data['files']), 1)
        self.assertFalse(list(self.root.rglob('.export-*')))
        self.assertIn('offline', Path(result['log_path']).read_text(encoding='utf-8'))

    def test_restart_pause_preserves_exports_and_resume_skips_them(self):
        items = [item(identity='first'), item(identity='second')]
        adapter = Adapter(items)
        export = adapter.export

        def export_until_limit(source, fmt, path):
            if source.file_id == 'second':
                raise FusionRestartRequired('Restart Fusion')
            export(source, fmt, path)

        adapter.export = export_until_limit
        result = Backup(self.root, adapter).run([])
        self.assertEqual(result['status'], 'RESTART_REQUIRED')
        self.assertEqual(result['restart_reason'], 'Restart Fusion')
        self.assertEqual((result['completed'], result['exported'], result['failed']), (1, 1, 0))
        self.assertFalse((self.root / '.backup.lock').exists())
        saved = json.loads((self.root / 'last-result.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['status'], 'RESTART_REQUIRED')
        resumed, adapter = self.run_backup(items)
        self.assertEqual((resumed['exported'], resumed['skipped']), (1, 1))
        self.assertEqual(adapter.calls, [(items[1].key(), 'f3d')])

    def test_all_failed_status(self):
        result = Backup(self.root, Adapter([item()], ['file'])).run([])
        self.assertEqual(result['status'], 'FAILED')

    def test_empty_export_rejected(self):
        adapter = Adapter([item()])
        adapter.export = lambda source, fmt, path: path.touch()
        result = Backup(self.root, adapter).run([])
        self.assertEqual(result['failed'], 1)
        self.assertEqual(Store(self.root).data['files'], [])

    def test_cancel_keeps_finished_file(self):
        stop = [False]
        def progress(result, name):
            if result['completed'] == 1:
                stop[0] = True
        result, adapter = self.run_backup([item(identity='a'), item(identity='b')],
                                           progress=progress, cancelled=lambda: stop[0])
        self.assertEqual(result['status'], 'CANCELLED')
        self.assertEqual(result['completed'], 1)
        self.assertEqual(len(Store(self.root).data['files']), 1)
        self.assertFalse((self.root / '.backup.lock').exists())

    def test_external_reference_graph_and_manual_status(self):
        child = item(identity='child')
        parent = item(reference_state='external', references=[dict(file_id=child.file_id,
                      version_id=child.version_id, version=1, project_id='other')])
        result, adapter = self.run_backup([parent, child])
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertEqual(adapter.calls[0][1], 'step')
        self.assertTrue(result['references'][0]['backed_up'])
        self.assertEqual(len(result['manual']), 1)
        second, adapter = self.run_backup([parent, child])
        self.assertEqual(second['status'], 'PARTIAL')
        self.assertEqual(second['skipped'], 2)
        self.assertEqual(adapter.calls, [])

    def test_unknown_references_use_cloud_archive_without_claiming_standalone(self):
        uncertain = item(reference_state='unknown')
        settings = dict(DEFAULTS, cloud_f3z=True, export_step_for_assemblies=False)
        self.assertEqual(formats(uncertain, settings), ['f3z'])
        settings['cloud_f3z'] = False
        self.assertEqual(formats(uncertain, settings), [])

    def test_assemblies_with_all_outputs_disabled_are_skipped_not_failed(self):
        adapter = Adapter([item(reference_state='external')])
        result = Backup(self.root, adapter, settings={
            'export_step_for_assemblies': False,
            'export_step': False,
        }).run(['project'])
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertEqual(result['failed'], 0)
        self.assertEqual(result['skipped'], 1)
        self.assertEqual(len(result['manual']), 1)
        self.assertEqual(adapter.calls, [])
        self.assertIn('SKIP no export format enabled', Path(result['log_path']).read_text(encoding='utf-8'))

    def test_unknown_references_never_native_success(self):
        result, adapter = self.run_backup([item(reference_state='unknown')])
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertEqual(adapter.calls[0][1], 'step')

    def test_enumeration_warning_prevents_success(self):
        result = Backup(self.root, Adapter([], warnings=['permission denied'])).run([])
        self.assertEqual(result['status'], 'PARTIAL')

    def test_corrupt_manifest_is_preserved_and_no_export(self):
        path = self.root / 'manifest.json'
        path.write_text('{broken')
        result, adapter = self.run_backup()
        self.assertEqual(result['status'], 'FAILED')
        self.assertEqual(adapter.calls, [])
        self.assertEqual(path.read_text(), '{broken')
        self.assertFalse((self.root / '.backup.lock').exists())

    def test_manifest_schema_rejected(self):
        for data in [{'schema_version': 99, 'files': [], 'runs': []},
                     {'schema_version': 1, 'files': [{}], 'runs': []}]:
            atomic_json(self.root / 'manifest.json', data)
            result, adapter = self.run_backup()
            self.assertEqual(result['status'], 'FAILED')
            self.assertEqual(adapter.calls, [])

    def test_repeated_references_are_hashed_once_at_finalization(self):
        child = item(identity='child')
        ref = dict(file_id=child.file_id, version_id=child.version_id, version=1)
        parent = item(reference_state='external', references=[dict(ref) for _ in range(100)])
        original = Store.valid
        with patch.object(Store, 'valid', autospec=True, side_effect=original) as checked:
            result, _ = self.run_backup([parent, child], settings={'export_step_for_assemblies': False})
        self.assertEqual(len(result['references']), 100)
        self.assertTrue(all(r['backed_up'] for r in result['references']))
        self.assertEqual(checked.call_count, 1)

    def test_previous_manifest_preserves_exact_durable_bytes(self):
        store = Store(self.root)
        store.save()
        previous = store.path.read_bytes()
        store.data['runs'].append({'status': 'TEST'})
        store.save()
        self.assertEqual((self.root / 'manifest.previous.json').read_bytes(), previous)
        self.assertEqual(json.loads(store.path.read_text())['runs'][-1]['status'], 'TEST')

    def test_previous_manifest_is_retained(self):
        self.run_backup()
        self.assertTrue((self.root / 'manifest.previous.json').is_file())
        self.assertEqual(json.loads((self.root / 'manifest.previous.json').read_text())['schema_version'], 1)

    def test_atomic_json_failure_preserves_existing_manifest(self):
        path = self.root / 'manifest.json'
        atomic_json(path, {'old': True})
        with patch('FusionBackupManager.core.os.replace', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                atomic_json(path, {'new': True})
        self.assertEqual(json.loads(path.read_text()), {'old': True})
        self.assertFalse(list(self.root.glob('*.tmp')))

    def test_disk_full_and_link_failure_never_claim_verified(self):
        with patch('FusionBackupManager.core.publish', side_effect=OSError('disk full')):
            result, _ = self.run_backup()
        self.assertEqual(result['status'], 'FAILED')
        self.assertEqual(Store(self.root).data['files'], [])
        self.assertFalse(list(self.root.rglob('*.f3d')))

    def test_exclusive_lock_is_not_removed_by_second_run(self):
        path = self.root / '.backup.lock'
        path.write_text('other run')
        with self.assertRaises(FileExistsError):
            self.run_backup()
        self.assertEqual(path.read_text(), 'other run')

    def test_path_escape_is_refused(self):
        store = Store(self.root)
        for path in ('../escape', str(self.root.parent / 'escape'), '', '.'):
            with self.assertRaises(ValueError):
                store.safe_path(path)

    def test_windows_names_and_collisions(self):
        for name in ('CON', 'nul.txt', 'COM1', 'LPT9', '...', 'a<>:"/\\|?*\x00'):
            value = component(name, 'id')
            self.assertFalse(any(c in value for c in '<>:"/\\|?*\x00'))
            self.assertNotIn(value.split('.')[0].upper(), ['CON', 'COM1'])
        self.assertEqual(component('same', 'a'), 'same')
        self.assertEqual(component('same', 'a'), component('same', 'a'))

    def test_incremental_false_keeps_previous_copy(self):
        self.run_backup()
        result, _ = self.run_backup(settings={'incremental': False})
        self.assertEqual(result['exported'], 1)
        self.assertEqual(len(list(self.root.rglob('*.f3d'))), 2)

    def test_verifier_reports_damage(self):
        self.run_backup()
        self.assertTrue(verify(self.root)[0]['valid'])
        entry = Store(self.root).data['files'][0]
        (self.root / entry['local_path']).write_bytes(b'damage')
        self.assertFalse(verify(self.root)[0]['valid'])

    def test_native_non_design_and_unsupported_types(self):
        result, adapter = self.run_backup([item(extension='txt')])
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(adapter.calls[0][1], 'txt')
        for extension in ('f2d', 'fsch', '../f3d', ''):
            with self.assertRaises(ValueError):
                formats(item(extension=extension), DEFAULTS)

    def test_step_option_and_format_change(self):
        self.run_backup()
        result, adapter = self.run_backup(settings={'export_step': True})
        self.assertEqual(result['exported'], 1)
        self.assertEqual([x[1] for x in adapter.calls], ['step'])

    def test_publish_never_overwrites_existing_file(self):
        source = self.root / 'temp'
        target = self.root / 'existing'
        source.write_bytes(b'new')
        target.write_bytes(b'old')
        with self.assertRaises(FileExistsError):
            publish(source, target)
        self.assertEqual(target.read_bytes(), b'old')

    def test_cancel_between_formats_retains_export_count(self):
        adapter = Adapter([item()])
        original = adapter.export
        stop = [False]
        def export(source, fmt, path):
            original(source, fmt, path)
            stop[0] = True
        adapter.export = export
        result = Backup(self.root, adapter, settings={'export_step': True}, cancelled=lambda: stop[0]).run([])
        self.assertEqual(result['status'], 'CANCELLED')
        self.assertEqual(result['exported'], 1)
        self.assertEqual(len(Store(self.root).data['files']), 1)

    def test_step_only_is_explicitly_partial(self):
        result, _ = self.run_backup(settings={'export_fusion_archive': False, 'export_step': True})
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertTrue(result['warnings'])

    def test_final_report_write_failure_is_failed(self):
        original = atomic_json
        def write(path, data):
            if Path(path).name == 'last-result.json':
                raise OSError('disk full')
            return original(path, data)
        with patch('FusionBackupManager.core.atomic_json', side_effect=write):
            result, _ = self.run_backup()
        self.assertEqual(result['status'], 'FAILED')
        self.assertTrue(result['errors'])
        self.assertEqual(len(Store(self.root).data['files']), 1)

    def test_destination_path_limit_fails_before_export(self):
        deep = item(folders=[('Long folder ' + 'x' * 60, str(i)) for i in range(6)])
        result, adapter = self.run_backup([deep])
        self.assertEqual(result['status'], 'FAILED')
        self.assertEqual(adapter.calls, [])
        self.assertTrue(any('too long' in value for value in result['errors']))
        self.assertFalse(any('_deep__' in str(p) for p in self.root.rglob('*')))

    def test_readable_repair_never_replaces_existing_file(self):
        source = item(folders=[('Parts', 'parts')])
        self.run_backup([source])
        entry = Store(self.root).data['files'][0]
        original = self.root / entry['local_path']
        original.write_bytes(b'damage')
        result, _ = self.run_backup([source])
        self.assertEqual(result['exported'], 1)
        self.assertEqual(original.read_bytes(), b'damage')
        self.assertNotEqual(Store(self.root).data['files'][-1]['local_path'], entry['local_path'])

    def test_cleanup_sharing_violation_preserves_success_and_manifest(self):
        import shutil
        real_remove = shutil.rmtree
        calls = []
        def remove(path, *args, **kwargs):
            if Path(path).name.startswith('.export-'):
                calls.append(str(path))
                raise PermissionError('sharing violation')
            return real_remove(path, *args, **kwargs)
        with patch('FusionBackupManager.core.shutil.rmtree', side_effect=remove), patch('FusionBackupManager.core.time.sleep'):
            result, _ = self.run_backup()
        self.assertEqual(result['failed'], 0)
        self.assertEqual(result['exported'], 1)
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertTrue(result['warnings'])
        self.assertEqual(len(calls), 3)
        self.assertTrue(verify(self.root)[0]['valid'])

    def test_readable_names_preserve_full_name(self):
        store = Store(self.root)
        source = item()
        source.name = 'A long original name ' + 'x' * 35
        self.assertEqual(store.relative_destination(source, 'f3d').as_posix(),
                         'Project/' + source.name + '_v1.f3d')

    def test_case_and_sanitization_collisions_keep_ids_across_reload(self):
        a, b = item(identity='a'), item(identity='b')
        a.name, b.name = 'Part?', 'part*'
        result, _ = self.run_backup([a, b])
        self.assertEqual(result['exported'], 2)
        entries = Store(self.root).data['files']
        self.assertEqual(entries[0]['local_path'], 'Project/Part__v1.f3d')
        self.assertRegex(entries[1]['local_path'], r'Project/part__v1__[0-9a-f]{8}\.f3d')
        result, adapter = self.run_backup([a, b])
        self.assertEqual(result['skipped'], 2)
        self.assertEqual(adapter.calls, [])

    def test_folder_collision_is_persistent_and_keeps_files_separate(self):
        a = item(identity='a', folders=[('Parts', 'folder-a')])
        b = item(identity='b', folders=[('parts', 'folder-b')])
        result, _ = self.run_backup([a, b])
        self.assertEqual(result['exported'], 2)
        store = Store(self.root)
        self.assertEqual(store.data['files'][0]['local_path'], 'Project/Parts/Part_v1.f3d')
        self.assertRegex(store.data['files'][1]['local_path'], r'Project/parts__[0-9a-f]{8}/Part_v1\.f3d')
        c = item(version=2, identity='b', folders=[('parts', 'folder-b')])
        target = store.relative_destination(c, 'f3d')
        self.assertEqual(target.parent.as_posix(), str(Path(store.data['files'][1]['local_path']).parent).replace('\\', '/'))

    def test_same_version_number_with_different_version_id_is_not_overwritten(self):
        first, second = item(), item()
        second.version_id = 'another-full-version-id'
        result, _ = self.run_backup([first, second])
        self.assertEqual(result['exported'], 2)
        entries = Store(self.root).data['files']
        self.assertNotEqual(entries[0]['local_path'], entries[1]['local_path'])
        self.assertEqual(entries[1]['version_id'], second.version_id)
        self.assertEqual((self.root / entries[0]['local_path']).read_bytes(), b'file:version:1:f3d')

    def test_same_project_name_uses_separate_directories_by_full_id(self):
        first, second = item(), item(identity='other-file')
        second.project_id = 'other-project'
        result, _ = self.run_backup([first, second])
        self.assertEqual(result['exported'], 2)
        entries = Store(self.root).data['files']
        self.assertEqual(entries[0]['local_path'], 'Project/Part_v1.f3d')
        self.assertRegex(entries[1]['local_path'], r'Project__[0-9a-f]{8}/Part_v1\.f3d')

    def test_hash_prefix_collision_extends_hash(self):
        store = Store(self.root)
        with patch('FusionBackupManager.core.hashlib.sha256') as digest:
            digest.return_value.hexdigest.return_value = 'a' * 64
            first = store.relative_destination(item(identity='a'), 'f3d')
            second = store.relative_destination(item(identity='b'), 'f3d')
            third = store.relative_destination(item(identity='c'), 'f3d')
        self.assertEqual(first.name, 'Part_v1.f3d')
        self.assertEqual(second.name, 'Part_v1__aaaaaaaa.f3d')
        self.assertEqual(third.name, 'Part_v1__aaaaaaaaaaaa.f3d')

    def test_unmanaged_directory_and_metadata_names_are_preserved(self):
        (self.root / 'Project').mkdir()
        (self.root / 'Project' / 'keep.txt').write_text('keep')
        result, _ = self.run_backup()
        self.assertEqual(result['exported'], 1)
        entry = Store(self.root).data['files'][0]
        self.assertRegex(entry['local_path'], r'Project__[0-9a-f]{8}/Part_v1\.f3d')
        self.assertEqual((self.root / 'Project' / 'keep.txt').read_text(), 'keep')
        source = item()
        source.project_name = 'logs'
        source.project_id = 'another-project'
        self.assertRegex(Store(self.root).relative_destination(source, 'f3d').as_posix(), r'logs__[0-9a-f]{8}/')

    def test_legacy_manifest_without_name_registry_still_skips_verified_file(self):
        self.run_backup()
        store = Store(self.root)
        entry = store.data['files'][0]
        old = self.root / entry['local_path']
        legacy = self.root / 'legacy__0123456789abcdef_v1__0123456789abcdef.f3d'
        old.rename(legacy)
        entry['local_path'] = legacy.name
        store.data.pop('path_names')
        store.save()
        result, adapter = self.run_backup()
        self.assertEqual(result['skipped'], 1)
        self.assertEqual(adapter.calls, [])
        self.assertTrue(legacy.exists())

    def test_detailed_activity_tracks_real_export_steps_and_context(self):
        events = []
        source = item(folders=[('Parts', 'parts-id')])
        result, _ = self.run_backup([source], activity=lambda event: events.append(event))
        self.assertEqual(result['status'], 'SUCCESS')
        phases = [event['phase'] for event in events]
        for phase in ('preparing', 'checking', 'exporting', 'verifying', 'publishing', 'recording', 'file_done', 'finalizing'):
            self.assertIn(phase, phases)
        self.assertLess(phases.index('exporting'), phases.index('verifying'))
        self.assertLess(phases.index('verifying'), phases.index('publishing'))
        export = next(event for event in events if event['phase'] == 'exporting')
        self.assertEqual((export['project'], export['folder'], export['file'], export['format']), ('Project', 'Parts', 'Part', 'f3d'))
        self.assertEqual(events[-1]['counts']['completed'], 1)
        self.assertTrue(events[-1]['counts']['total_known'])
        events.clear()
        self.run_backup([source], activity=lambda event: events.append(event))
        self.assertIn('skipped', [event['phase'] for event in events])
        self.assertNotIn('exporting', [event['phase'] for event in events])

    def test_deep_folder_id_chains_remain_distinct(self):
        store = Store(self.root)
        a = item(folders=[('same', 'a' + str(i)) for i in range(12)])
        b = item(folders=[('same', 'b' + str(i)) for i in range(12)])
        self.assertNotEqual(store.relative_destination(a, 'f3d'), store.relative_destination(b, 'f3d'))

    def test_streaming_saves_before_reading_later_cloud_metadata(self):
        outer = self
        class Streaming(Adapter):
            def iter_items(self, projects, cancelled, warnings):
                yield self.items[0]
                outer.assertTrue(Store(outer.root).current(self.items[0], 'f3d'))
                warnings.append('later cloud folder unavailable')
        adapter = Streaming([item()])
        result = Backup(self.root, adapter).run([])
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertEqual((result['exported'], result['completed'], result['total']), (1, 1, 1))
        self.assertTrue(result['total_known'])

    def test_streaming_cancel_keeps_committed_file_and_does_not_read_next(self):
        next_read = []
        class Streaming(Adapter):
            def iter_items(self, projects, cancelled, warnings):
                yield self.items[0]
                next_read.append(True)
                yield self.items[1]
        adapter = Streaming([item(identity='a'), item(identity='b')])
        stop = [False]
        def progress(result, name):
            if result['completed'] == 1:
                stop[0] = True
        result = Backup(self.root, adapter, progress=progress, cancelled=lambda: stop[0]).run([])
        self.assertEqual(result['status'], 'CANCELLED')
        self.assertEqual(next_read, [])
        self.assertEqual(len(Store(self.root).data['files']), 1)
        self.assertFalse(result['total_known'])

    def test_streaming_partial_files_survive_unexpected_iterator_error(self):
        class Streaming(Adapter):
            def iter_items(self, projects, cancelled, warnings):
                yield self.items[0]
                raise ConnectionError('cloud listing failed')
        result = Backup(self.root, Streaming([item()])).run([])
        self.assertEqual(result['status'], 'FAILED')
        self.assertEqual(result['exported'], 1)
        self.assertTrue(verify(self.root)[0]['valid'])
        self.assertFalse((self.root / '.backup.lock').exists())

    def test_streaming_trace_is_persisted_and_detached_after_run(self):
        class Streaming(Adapter):
            def set_trace(self, trace):
                self.trace = trace
            def iter_items(self, projects, cancelled, warnings):
                self.trace(dict(phase='listing_files', project='Project', folder='Parts'))
                yield self.items[0]
        adapter = Streaming([item()])
        result = Backup(self.root, adapter).run([])
        self.assertIn('listing_files', Path(result['log_path']).read_text(encoding='utf-8'))
        self.assertIsNone(adapter.trace)


if __name__ == '__main__':
    unittest.main()


class MetadataSharingLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('FBM_TEST_TMP'))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root/'manifest.json'
        atomic_json(self.path, {'old': True})
        self.original = self.path.read_bytes()

    def sharing_error(self, code):
        error = PermissionError('sharing lock')
        error.winerror = code
        return error

    def test_transient_windows_locks_preserve_old_metadata_until_success(self):
        real_replace = os.replace
        calls = []
        def replace(source, target):
            calls.append(str(target))
            if len(calls) <= 3:
                self.assertEqual(self.path.read_bytes(), self.original)
                raise self.sharing_error((5, 32, 33)[len(calls)-1])
            return real_replace(source, target)
        with patch('FusionBackupManager.core.os.replace', side_effect=replace), \
                patch('FusionBackupManager.core.time.sleep') as sleep:
            atomic_json(self.path, {'new': True})
        self.assertEqual(json.loads(self.path.read_text()), {'new': True})
        self.assertEqual(len(calls), 4)
        self.assertEqual(sleep.call_count, 3)
        self.assertEqual(list(self.root.glob('*.tmp')), [])

    def test_permanent_lock_is_bounded_and_preserves_prior_json(self):
        with patch('FusionBackupManager.core.os.replace', side_effect=self.sharing_error(5)) as replace, \
                patch('FusionBackupManager.core.time.sleep') as sleep:
            with self.assertRaises(PermissionError):
                atomic_json(self.path, {'new': True})
        self.assertEqual(replace.call_count, 5)
        self.assertEqual(sum(c.args[0] for c in sleep.call_args_list), 0.75)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(list(self.root.glob('*.tmp')), [])

    def test_other_storage_errors_fail_immediately(self):
        with patch('FusionBackupManager.core.os.replace', side_effect=OSError('disk full')) as replace, \
                patch('FusionBackupManager.core.time.sleep') as sleep:
            with self.assertRaises(OSError):
                atomic_json(self.path, {'new': True})
        self.assertEqual(replace.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(self.path.read_bytes(), self.original)
