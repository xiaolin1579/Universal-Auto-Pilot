import unittest
from unittest.mock import AsyncMock, patch

from auto_upload import UploadBlocked
from torrent_metainfo import _extract_torrent_info_hash, bencode, payload_signature
from upload_profile import PROFILE_UPLOADS, profile_upload_ids, read_profile_uploads
from upload_sites import BrowserSite


AUTH = '<a href="/logout.php">Log out</a>'
MENU = '<a id="profile-menu-torrents" class="menu-active">My Uploads</a>'


def profile(rows):
    return AUTH + MENU + '<div id="profile-main"><table class="torrenttable">' + rows + '</table></div>'


class UploadProfileTests(unittest.IsolatedAsyncioTestCase):
    def test_only_unambiguous_ids_in_authenticated_upload_table(self):
        html = profile(
            '<tr><td><a href="/details.php?id=20&amp;hit=1">A</a>'
            '<a href="/details.php?id=20&amp;tocomm=1">Comments</a></td></tr>'
            '<tr><td><a href="https://www.bitsuse.com/bs_details.php?id=31">B</a></td></tr>'
            '<tr><td><a href="/details.php?id=41">C</a><a href="/details.php?id=42">D</a></td></tr>'
            '<tr><td><a href="https://example.org/details.php?id=51">External</a></td></tr>'
        ) + '<a href="/details.php?id=61">Outside the uploads table</a>'
        self.assertEqual(profile_upload_ids(html, PROFILE_UPLOADS), ['31', '20'])
        self.assertIsNone(profile_upload_ids(html.replace('menu-active', ''), PROFILE_UPLOADS))
        with self.assertRaises(UploadBlocked):
            profile_upload_ids(html.replace(AUTH, ''), PROFILE_UPLOADS)
        with self.assertRaises(UploadBlocked):
            profile_upload_ids(html, PROFILE_UPLOADS.replace('www.dedbit.com', 'example.org'))

    async def test_waits_for_profile_uploads_to_load(self):
        adapter = AsyncMock()
        adapter.open.return_value = (AUTH + MENU, PROFILE_UPLOADS)
        adapter.tab.evaluate.return_value = PROFILE_UPLOADS
        adapter.tab.get_content.return_value = profile(
            '<tr><td><a href="/details.php?id=31">A</a></td></tr>')
        with patch('upload_profile.asyncio.sleep', new=AsyncMock()):
            self.assertEqual(await read_profile_uploads(adapter), ['31'])
        adapter.open.assert_awaited_once_with(PROFILE_UPLOADS)

    async def test_shared_ids_are_verified_on_the_job_destination(self):
        canonical = bencode({b'info': {b'name': b'demo.txt', b'length': 1,
                            b'piece length': 16384, b'pieces': b'a' * 20}})
        job = {'prepared_hash': _extract_torrent_info_hash(canonical),
               'content_group_id': payload_signature(canonical)}
        for site, prefix in [('DEDBIT', ''), ('BITSUSE', 'bs_')]:
            with self.subTest(site=site):
                adapter = BrowserSite(site, AsyncMock())
                adapter.read_my_uploads = AsyncMock(return_value=['31', '20'])
                details = adapter.origin + '/' + prefix + 'details.php?id='
                download = '/' + prefix + 'download.php?id=20'
                adapter.open = AsyncMock(side_effect=[
                    ('<a href="/' + prefix + 'edit.php?id=99">Other</a>', details + '31'),
                    ('<a href="/' + prefix + 'edit.php?id=20">Edit</a>'
                     '<a href="' + download + '">Download</a>', details + '20'),
                ])
                adapter.fetch_torrent = AsyncMock(return_value=canonical)
                adapter.check_duplicates = AsyncMock()
                self.assertEqual(await adapter.resolve_publication(job),
                                 {'torrent_id': '20', 'details_url': details + '20'})
                adapter.fetch_torrent.assert_awaited_once_with(adapter.origin + download)
                adapter.check_duplicates.assert_not_awaited()

    async def test_hash_mismatch_falls_back_to_browse(self):
        canonical = bencode({b'info': {b'name': b'demo.txt', b'length': 1,
                            b'piece length': 16384, b'pieces': b'a' * 20}})
        job = {'prepared_hash': '0' * 40, 'content_group_id': payload_signature(canonical)}
        adapter = BrowserSite('DEDBIT', AsyncMock())
        adapter.read_my_uploads = AsyncMock(return_value=['20'])
        adapter.open = AsyncMock(return_value=(
            '<a href="/edit.php?id=20">Edit</a><a href="/download.php?id=20">Download</a>',
            adapter.origin + '/details.php?id=20'))
        adapter.fetch_torrent = AsyncMock(return_value=canonical)
        adapter.check_duplicates = AsyncMock(return_value={'status': 'clear', 'complete': True})
        self.assertIsNone(await adapter.resolve_publication(job))
        adapter.check_duplicates.assert_awaited_once_with(job)
