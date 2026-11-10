import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import zipfile
from FusionBackupManager.aps import Archives, APSError, check_route, API
from test_aps import FakeTokens, Protocol
from test_core import item


def native_bytes(refs=None):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as z:
        z.writestr('Manifest.dat', b'root manifest')
        z.writestr('FusionAssetName[Active]/Manifest.dat', b'design manifest')
        z.writestr('ComponentReferenceData.json', json.dumps(refs or {}))
        z.writestr('FusionAssetName[Active]/BulkStream.dat', b'CAD payload')
    return output.getvalue()


class NativeProtocol(Protocol):
    def __init__(self):
        super().__init__()
        self.bytes = native_bytes()
        self.version = {'data': {'type': 'versions', 'id': 'file:version:1',
            'relationships': {'item': {'data': {'type': 'items', 'id': 'file'}},
                              'storage': {'data': {'type': 'objects', 'id': 'urn:adsk.objects:os.object:bucket/source.f3d'}}}}}
    def json(self, method, url, token=None, body=None, form=False):
        check_route(method, url)
        if '/versions/' in url:
            self.calls.append((method, url, token, body, form))
            return 200, {}, self.version
        return super().json(method, url, token, body, form)


class NativeCloudTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('FBM_TEST_TMP'))
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'part.f3d'
        self.http = NativeProtocol()
        self.client = Archives(FakeTokens(), self.http)
        self.item = item()
    def export(self):
        self.client.export_native(self.item, self.path, lambda: None, lambda phase: None)
    def test_exact_version_and_lineage_storage_download_without_jobs(self):
        self.export()
        self.assertTrue(self.path.exists())
        self.assertTrue(all(c[0] == 'GET' for c in self.http.calls))
        self.assertIn('file%3Aversion%3A1', self.http.calls[0][1])
        self.assertEqual(self.path.read_bytes(), native_bytes())
    def test_wrong_version_or_lineage_never_downloads(self):
        for field in ('version', 'lineage'):
            self.http = NativeProtocol(); self.client.http = self.http
            if field == 'version': self.http.version['data']['id'] = 'other'
            else: self.http.version['data']['relationships']['item']['data']['id'] = 'other'
            with self.assertRaisesRegex(APSError, 'does not match'): self.export()
            self.assertFalse(self.path.exists())
    def test_reference_design_refused_before_network(self):
        self.item.reference_state = 'external'
        with self.assertRaisesRegex(APSError, 'standalone'): self.export()
        self.assertEqual(self.http.calls, [])
    def test_reference_markers_inside_native_file_are_rejected(self):
        self.http.bytes = native_bytes({'external': 'reference'})
        with self.assertRaisesRegex(APSError, 'component references'): self.export()
    def test_non_f3d_storage_is_refused(self):
        self.http.version['data']['relationships']['storage']['data']['id'] = 'urn:adsk.objects:os.object:bucket/file.step'
        with self.assertRaisesRegex(APSError, 'not a native'): self.export()
        self.assertFalse(self.path.exists())
    def test_native_crc_failure_is_refused(self):
        self.http.bytes = native_bytes().replace(b'CAD payload', b'BAD payload')
        with self.assertRaisesRegex(APSError, 'CRC'): self.export()
    def test_html_or_unrelated_zip_is_refused(self):
        self.http.bytes = b'<html>error</html>'
        with self.assertRaisesRegex(APSError, 'structure'): self.export()
    def test_get_version_does_not_allow_version_writes(self):
        for method in ('POST', 'PATCH', 'DELETE'):
            with self.assertRaises(APSError): check_route(method, API + '/data/v1/projects/p/versions/v')
