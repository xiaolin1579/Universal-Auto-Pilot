import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from auto_upload import UploadBlocked, upload_title
from torrent_metainfo import bencode
from upload_sites import BrowserSite
from upload_titles import TitleError, format_title, torrent_filename, units


METADATA = {
    'title': ('The Northern Lighthouse (2026) S01E10 '
              '[4K WEB-DL H.265 HDR10+ DV 60fps] [Soundtrack บรรยายไทย]'),
    'root_name': 'The.Northern.Lighthouse.2026.S01E10.2160p.WEB-DL.HEVC.HDR10+.DV.60fps.mkv',
    'description': 'Example description',
}


class UploadTitleLimitTests(unittest.TestCase):
    def test_bitsuse_shortens_optional_tags_without_changing_identity_or_metadata(self):
        metadata = copy.deepcopy(METADATA)
        self.assertGreater(units(format_title(metadata, 'ARTIFACT')), 80)
        title = format_title(metadata, 'BITSUSE')
        self.assertLessEqual(units(title), 80)
        for value in ('The Northern Lighthouse', '(2026)', 'S01E10', '4K', 'ซับไทย'):
            self.assertIn(value, title)
        self.assertNotIn('60fps', title)
        self.assertNotIn('H.265', title)
        self.assertEqual(metadata, METADATA)

    def test_short_title_keeps_all_available_details(self):
        metadata = {'title': 'Harbor (2026) S01E10 [1080p WEB-DL H.264 60fps]',
                    'root_name': 'Harbor.2026.S01E10.1080p.WEB-DL.H264.60fps.mkv'}
        self.assertEqual(format_title(metadata, 'BITSUSE'), format_title(metadata, 'ARTIFACT'))

    def test_bitsuse_override_limit_counts_utf16_units(self):
        for title in ('ก' * 80, '😀' * 40):
            with self.subTest(units=units(title)):
                self.assertEqual(format_title({}, 'BITSUSE', title), title)
        for title in ('ก' * 81, '😀' * 40 + 'ก'):
            with self.subTest(units=units(title)), self.assertRaises(TitleError):
                format_title({}, 'BITSUSE', title)

    def test_unshortenable_identity_requires_explicit_title(self):
        metadata = {'title': 'Lighthouse ' * 9, 'root_name': ''}
        with self.assertRaises(TitleError):
            format_title(metadata, 'BITSUSE')
        job = {'target_site': 'BITSUSE', 'metadata': metadata}
        with self.assertRaises(UploadBlocked):
            upload_title(job)
        job['field_overrides'] = {'title': 'The Lighthouse Collection'}
        self.assertEqual(upload_title(job), 'The Lighthouse Collection')

    def test_other_sites_keep_their_limits_and_artifact_name_is_independent(self):
        self.assertEqual(format_title({}, 'DEDBIT', 'A' * 80), 'A' * 80)
        with self.assertRaises(TitleError):
            format_title({}, 'DEDBIT', 'A' * 81)
        self.assertEqual(format_title({}, 'TORRENTDD', 'A' * 200), 'A' * 200)
        with self.assertRaises(TitleError):
            format_title({}, 'TORRENTDD', 'A' * 201)
        self.assertIn('S01E10', torrent_filename(METADATA, 'BITSUSE'))
        self.assertIn('The.Northern.Lighthouse.2026', torrent_filename(METADATA, 'BITSUSE'))


class BrowserTitleLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_fill_uses_bounded_title_and_refuses_oversized_override_before_browser_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory) / 'example.torrent'
            content = bencode({b'info': {b'name': b'example.bin', b'length': 1,
                                       b'piece length': 1, b'pieces': b'a' * 20}})
            artifact.write_bytes(content)
            tab = SimpleNamespace(evaluate=AsyncMock(return_value=True),
                send=AsyncMock(side_effect=[SimpleNamespace(node_id=1), 2, None]))
            adapter = BrowserSite('BITSUSE', tab)
            adapter.form = {'acknowledgements': []}
            job = {'target_site': 'BITSUSE', 'target_category': 'example',
                   'metadata': copy.deepcopy(METADATA), 'rule': {'fields': {}}}
            await adapter.fill(job, str(artifact))
            script = tab.evaluate.await_args.args[0]
            values = json.JSONDecoder().raw_decode(script.split('values = ', 1)[1])[0]
            self.assertLessEqual(units(values['name']), 80)
            self.assertIn('S01E10', values['name'])
            self.assertEqual(artifact.read_bytes(), content)
            tab.evaluate.reset_mock()
            tab.send.reset_mock()
            job['field_overrides'] = {'title': 'A' * 81}
            with self.assertRaises(UploadBlocked):
                await adapter.fill(job, str(artifact))
            tab.evaluate.assert_not_awaited()
            tab.send.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
