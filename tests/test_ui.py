"""Command lifecycle tests using minimal Fusion UI doubles; no Fusion imports."""
import importlib.util
import sys
import tempfile
import os
from pathlib import Path
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest.mock import patch
from test_adapter import Collection


class Inputs(dict):
    def itemById(self, key):
        return self.get(key)


class UITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('FBM_TEST_TMP'))
        self.addCleanup(self.temp.cleanup)
        adsk = ModuleType('adsk')
        adsk.core = ModuleType('adsk.core')
        adsk.fusion = ModuleType('adsk.fusion')
        for name in ('CommandCreatedEventHandler', 'CommandEventHandler', 'InputChangedEventHandler',
                     'ValidateInputsEventHandler', 'CustomEventHandler'):
            setattr(adsk.core, name, type(name, (), {}))
        self.fired = []
        self.project = NS(id='project', name='Project')
        self.app = NS(data=NS(activeProject=self.project), fireCustomEvent=self.fired.append)
        adsk.core.Application = NS(get=lambda: self.app)
        self.modules = patch.dict(sys.modules, {'adsk': adsk, 'adsk.core': adsk.core, 'adsk.fusion': adsk.fusion})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        path = Path(__file__).parents[1] / 'FusionBackupManager' / 'FusionBackupManager.py'
        spec = importlib.util.spec_from_file_location('FusionBackupManager.ui_test', path)
        self.ui = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.ui)
        self.ui._config = Path(self.temp.name) / 'settings.json'
        self.ui._projects = [self.project, NS(id='second', name='Second')]
        self.inputs = Inputs(cloud_f3z=NS(value=False), aps_client_id=NS(value=''), scope=NS(selectedItem=NS(index=1)),
                             projects=NS(listItems=Collection([NS(isSelected=True), NS(isSelected=True)])),
                             directory=NS(value=self.temp.name))
        for key in ('export_fusion_archive', 'export_step_for_assemblies', 'incremental'):
            self.inputs[key] = NS(value=True)
        self.inputs['export_step'] = NS(value=False)

    def test_execute_only_queues_then_destroy_fires_custom_event(self):
        self.ui.Execute().notify(NS(command=NS(commandInputs=self.inputs)))
        self.assertIsNotNone(self.ui._pending)
        self.assertEqual(self.fired, [])
        self.assertEqual(self.ui.settings()['project_ids'], ['project', 'second'])
        self.ui.Destroy().notify(NS())
        self.assertEqual(self.fired, [self.ui.EVENT])
        self.assertIsNone(self.ui._pending)
        self.assertIsNotNone(self.ui._queued)

    def test_current_and_all_scope(self):
        for index, expected in [(2, ['project']), (0, ['project', 'second'])]:
            self.inputs['scope'].selectedItem.index = index
            self.ui.Execute().notify(NS(command=NS(commandInputs=self.inputs)))
            self.assertEqual([x.id for x in self.ui._pending[1]], expected)

    def test_cancel_dialog_does_not_start_backup(self):
        self.ui.Destroy().notify(NS())
        self.assertEqual(self.fired, [])
        self.assertIsNone(self.ui._queued)

    def test_invalid_path_fails_execute_and_does_not_queue(self):
        self.inputs['directory'].value = 'relative'
        args = NS(command=NS(commandInputs=self.inputs))
        self.ui.Execute().notify(args)
        self.assertTrue(args.executeFailed)
        self.assertIsNone(self.ui._pending)

    def test_all_projects_uses_live_list_from_the_same_hub_for_both_passes(self):
        from test_project_resume import ProjectAdapter, projects

        initial = projects('A')
        refreshed = projects('AB')

        class Hub:
            id = 'hub'
            reads = 0

            @property
            def dataProjects(self):
                self.reads += 1
                entries = [None, *initial] if self.reads == 1 else refreshed
                return Collection(entries)

        hub = Hub()
        self.app.data.activeHub = hub
        progress = NS(wasCancelled=False, show=lambda *args: None, hide=lambda: None)
        reports = []
        self.app.userInterface = NS(allToolbarPanels=NS(itemById=lambda _: None),
                                    createProgressDialog=lambda: progress,
                                    messageBox=lambda message, *args: reports.append(message))
        sys.modules['adsk'].doEvents = lambda: None
        self.ui._queued = (dict(backup_directory=self.temp.name, backup_scope='all', incremental=True), initial)
        adapter = ProjectAdapter()
        with patch.object(self.ui, 'FusionAdapter', return_value=adapter):
            self.ui.Launch().notify(NS())
        self.assertEqual(hub.reads, 2)
        self.assertEqual(adapter.visits, ['A', 'A', 'B'])
        checkpoint = Path(self.temp.name) / '.backup-resume.json'
        self.assertIn('"hub_id": "hub"', checkpoint.read_text(encoding='utf-8'))
        self.assertIn('status: SUCCESS', reports[-1])
        self.assertFalse(self.ui._config.exists())

    def test_no_current_project_fails_safely(self):
        self.app.data.activeProject = None
        self.inputs['scope'].selectedItem.index = 2
        args = NS(command=NS(commandInputs=self.inputs))
        self.ui.Execute().notify(args)
        self.assertTrue(args.executeFailed)
        self.assertIsNone(self.ui._pending)

    def test_selection_validation_and_formats(self):
        args = NS(inputs=self.inputs)
        self.ui.Validate().notify(args)
        self.assertTrue(args.areInputsValid)
        for option in self.inputs['projects'].listItems.items:
            option.isSelected = False
        self.ui.Validate().notify(args)
        self.assertFalse(args.areInputsValid)
        self.inputs['scope'].selectedItem.index = 0
        self.inputs['export_fusion_archive'].value = False
        self.ui.Validate().notify(args)
        self.assertFalse(args.areInputsValid)
        self.inputs['export_step'].value = True
        self.ui.Validate().notify(args)
        self.assertTrue(args.areInputsValid)

    def test_corrupt_settings_not_silently_replaced(self):
        self.ui._config.write_text('{broken')
        with self.assertRaises(ValueError):
            self.ui.settings()
        self.assertEqual(self.ui._config.read_text(), '{broken')

    def test_launch_connects_detailed_activity_to_progress_dialog(self):
        from test_core import Adapter, item
        messages = []
        class Progress:
            wasCancelled = False
            def __setattr__(self, key, value):
                if key == 'message':
                    messages.append(value)
                object.__setattr__(self, key, value)
            def show(self, title, message, *args):
                self.message = message
            def hide(self):
                self.hidden = True
        progress = Progress()
        self.app.userInterface = NS(allToolbarPanels=NS(itemById=lambda _: None),
                                    createProgressDialog=lambda: progress, messageBox=lambda *args: 0)
        adsk = sys.modules['adsk']
        adsk.doEvents = lambda: None
        adsk.core.MessageBoxButtonTypes = NS(YesNoButtonType=1)
        adsk.core.DialogResults = NS(DialogYes=1)
        adapter = Adapter([item(folders=[('Parts', 'parts-id')])])
        original_enumerate = adapter.enumerate
        def factory(*args, **kwargs):
            def enumerate_files(projects, cancelled):
                kwargs['activity'](dict(phase='enumerating', project='Scanning Project', folder='Parts',
                                        discovered=1, project_index=1, project_total=1))
                return original_enumerate(projects, cancelled)
            adapter.enumerate = enumerate_files
            return adapter
        self.ui._queued = (dict(backup_directory=self.temp.name), [self.project])
        with patch.object(self.ui, 'FusionAdapter', side_effect=factory):
            self.ui.Launch().notify(NS())
        self.assertTrue(any('Scanning Project' in text and '発見済み 1 件' in text for text in messages))
        self.assertTrue(any('SHA-256 を検証中' in text and 'Part' in text and 'F3D' in text for text in messages))
        self.assertTrue(any('完了 1 / 1' in text for text in messages))
        self.assertTrue(progress.hidden)
        self.assertFalse(self.ui._running)

    def test_project_checkboxes_only_affect_selected_scope(self):
        for option in self.inputs['projects'].listItems.items:
            option.isSelected = False
        for scope, expected in [(0, ['project', 'second']), (2, ['project'])]:
            self.inputs['scope'].selectedItem.index = scope
            args = NS(command=NS(commandInputs=self.inputs))
            self.ui.Execute().notify(args)
            self.assertEqual([p.id for p in self.ui._pending[1]], expected)
        self.inputs['scope'].selectedItem.index = 1
        self.inputs['projects'].listItems.items[1].isSelected = True
        self.ui.Execute().notify(NS(command=NS(commandInputs=self.inputs)))
        self.assertEqual([p.id for p in self.ui._pending[1]], ['second'])

    def test_cloud_requires_archive_and_client_id_and_preserves_selection(self):
        self.inputs['cloud_f3z'].value = True
        args = NS(inputs=self.inputs)
        self.ui.Validate().notify(args)
        self.assertFalse(args.areInputsValid)
        self.inputs['aps_client_id'].value = 'public-client-id'
        self.ui.Validate().notify(args)
        self.assertTrue(args.areInputsValid)
        self.ui.Execute().notify(NS(command=NS(commandInputs=self.inputs)))
        self.assertTrue(self.ui._pending[0]['cloud_f3z'])
        self.assertEqual(self.ui._pending[0]['aps_client_id'], 'public-client-id')
        self.assertEqual(self.ui._pending[0]['backup_directory'], self.temp.name)
        self.inputs['export_fusion_archive'].value = False
        self.ui.Validate().notify(args)
        self.assertFalse(args.areInputsValid)

    def test_direct_f3d_option_requires_client_and_is_persisted(self):
        self.inputs['cloud_f3d'] = NS(value=True)
        args = NS(inputs=self.inputs)
        self.ui.Validate().notify(args)
        self.assertFalse(args.areInputsValid)
        self.inputs['aps_client_id'].value = 'public-client-id'
        self.ui.Validate().notify(args)
        self.assertTrue(args.areInputsValid)
        self.ui.Execute().notify(NS(command=NS(commandInputs=self.inputs)))
        self.assertTrue(self.ui._pending[0]['cloud_f3d'])
        self.assertFalse(self.ui._pending[0]['cloud_f3z'])

    def test_cloud_group_children_are_read_from_group_not_root(self):
        child_inputs=Inputs(cloud_f3z=NS(value=True),aps_client_id=NS(value='public-client-id'))
        self.inputs.pop('cloud_f3z'); self.inputs.pop('aps_client_id')
        self.inputs['aps_group']=NS(children=child_inputs)
        args=NS(inputs=self.inputs)
        self.ui.Validate().notify(args)
        self.assertTrue(args.areInputsValid)
        self.ui.Execute().notify(NS(command=NS(commandInputs=self.inputs)))
        self.assertTrue(self.ui._pending[0]['cloud_f3z'])
        self.assertEqual(self.ui._pending[0]['aps_client_id'],'public-client-id')
        child_inputs['aps_client_id'].value='not a client id'
        self.ui.Validate().notify(args)
        self.assertFalse(args.areInputsValid)
