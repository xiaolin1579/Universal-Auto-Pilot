import asyncio
import contextlib
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import unittest
from unittest.mock import AsyncMock, patch

from auto_upload import UploadBlocked
from scan_http import ScanResponse
from torrent_metainfo import bencode, payload_signature, _extract_torrent_info_hash
from upload_sites import BrowserSite, candidate_relevant, duplicate_search_keywords
import test_single_cycle as fixtures


class DuplicateDeadlineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.adapter = BrowserSite('BITSUSE', SimpleNamespace(), cfg={
            'AUTO_UPLOAD':{'duplicate_check_timeout_seconds':1}})
        self.job = {'id':'a'*64, 'target_site':'BITSUSE', 'target_zone':'special',
                    'metadata':{'root_name':'Sample.Feature.2020.1080p'}, 'content_group_id':'b'*64}
        self.capture = contextlib.redirect_stdout(io.StringIO()); self.capture.__enter__()
        self.addCleanup(self.capture.__exit__, None, None, None)

    async def test_timeout_is_unknown_and_cancels_read_instead_of_declaring_clear(self):
        cancelled = asyncio.Event()
        async def search(*args):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.adapter._check_duplicates = AsyncMock(side_effect=search)
        result = await self.adapter.check_duplicates(self.job)
        self.assertEqual(result, {'status':'unknown', 'complete':False, 'reason':'time_budget_exceeded'})
        self.assertTrue(cancelled.is_set())

    async def test_matching_payload_is_still_detected(self):
        canonical = bencode({b'info':{b'name':b'sample.bin', b'length':4,
            b'piece length':4, b'pieces':b'a'*20, b'private':1}})
        self.job['content_group_id'] = payload_signature(canonical)
        html = ('<input name="search"><table class="torrenttable"><tr><td>'
                '<a href="bs_details.php?id=123">Sample Feature 2020</a></td></tr></table>')
        self.adapter.open = AsyncMock(return_value=(html, 'https://www.bitsuse.com/bs_browse.php'))
        self.adapter.download_listing = AsyncMock(return_value=canonical)
        result = await self.adapter.check_duplicates(self.job)
        self.assertEqual((result['status'], result['complete']), ('duplicate', True))
        self.assertEqual(result['listing']['torrent_id'], '123')

    async def test_complete_empty_search_still_confirms_clear(self):
        self.adapter.open = AsyncMock(return_value=('<input name="search"><h3>Nothing found!</h3>',
            'https://www.bitsuse.com/bs_browse.php'))
        result = await self.adapter.check_duplicates(self.job)
        self.assertEqual((result['status'], result['complete']), ('clear', True))

    async def test_pagination_budget_remains_incomplete(self):
        html = ('<input name="search"><div id="content"><h3>Nothing found!</h3>'
                '<a href="bs_browse.php?search=Sample&amp;incldead=1&amp;page=1">2</a></div>')
        self.adapter.open = AsyncMock(return_value=(html, 'https://www.bitsuse.com/bs_browse.php'))
        with patch('upload_sites.duplicate_search_keywords', return_value=['Sample']):
            result = await self.adapter.check_duplicates(self.job, max_pages=1)
        self.assertEqual((result['status'], result['complete']), ('unknown', False))
        self.assertEqual(result['reason'], 'page_budget_exceeded')

    async def test_bitsuse_finds_duplicate_after_the_old_page_limit(self):
        canonical = bencode({b'info': {b'name': b'sample.bin', b'length': 4,
                            b'piece length': 4, b'pieces': b'a' * 20}})
        self.job['content_group_id'] = payload_signature(canonical)
        self.adapter.cfg['AUTO_UPLOAD']['duplicate_check_timeout_seconds'] = 10

        async def page_response(url):
            query = parse_qs(urlsplit(url).query)
            page = int(query.get('page', ['0'])[0])
            title = 'Sample Feature 2020' if page == 100 else 'Unrelated'
            next_page = (f'<a href="?page={page + 1}&amp;incldead=1&amp;search=Sample">Next</a>'
                         if page < 100 else '')
            return ('<input name="search"><div><table class="torrenttable">'
                    f'<tr><td><a href="bs_details.php?id={page + 1}">{title}</a></td></tr>'
                    '</table><a href="?incldead=1&amp;page=0&amp;search=Sample">First</a>'
                    f'{next_page}</div>', url)

        self.adapter.open = AsyncMock(side_effect=page_response)
        self.adapter.download_listing = AsyncMock(return_value=canonical)
        with patch('upload_sites.duplicate_search_keywords', return_value=['Sample']):
            result = await self.adapter.check_duplicates(self.job)
        self.assertEqual((result['status'], result['listing']['torrent_id']), ('duplicate', '101'))
        self.assertEqual(self.adapter.open.await_count, 101)
        self.adapter.download_listing.assert_awaited_once()

    async def test_bitsuse_notice_without_result_table_is_not_a_verified_empty_search(self):
        html = '<input name="search"><div class="search-notice">ไม่พบผลที่ตรงทุกคำ แสดงผลใกล้เคียง</div>'
        self.adapter.open = AsyncMock(return_value=(html, self.adapter.origin + '/bs_browse.php'))
        result = await self.adapter.check_duplicates(self.job)
        self.assertEqual(result['reason'], 'empty_result_section_unverified')
        self.assertFalse(result['complete'])

    async def test_bitsuse_http_reuses_session_and_falls_back_on_unverified_page(self):
        self.adapter.tab.send = AsyncMock()
        self.adapter.open = AsyncMock(side_effect=lambda url: ('<input name="search"><h3>Nothing found!</h3>', url))
        sessions = []

        async def read(_tab, _origin, url, *, session):
            sessions.append(session)
            keyword = parse_qs(urlsplit(url).query)['search'][0]
            value = 'different search' if len(sessions) == 2 else keyword
            html = f'<a href="/logout.php">Log out</a><input name="search" value="{value}"><h3>Nothing found!</h3>'
            return ScanResponse(html.encode(), url, {'Content-Type': 'text/html; charset=UTF-8'})

        with patch('upload_sites.duplicate_search_keywords', return_value=['First', 'Second', 'Third']), \
             patch('scan_http.browser_http_get', side_effect=read):
            result = await self.adapter.check_duplicates(self.job)
        self.assertEqual((result['status'], result['pages']), ('clear', 3))
        self.assertEqual(len(sessions), 2)
        self.assertIs(sessions[0], sessions[1])
        self.assertTrue(sessions[0].closed)
        self.assertEqual(self.adapter.open.await_count, 2)

    async def test_bitsuse_reads_two_pagination_links_in_parallel(self):
        self.adapter.tab.send = AsyncMock()
        both_reading = asyncio.Event()
        reading = set()
        self.adapter.cfg['AUTO_UPLOAD']['duplicate_check_timeout_seconds'] = 5

        async def read(_tab, _origin, url, *, session):
            page = int(parse_qs(urlsplit(url).query).get('page', ['0'])[0])
            pager = ''
            if page:
                reading.add(page)
                if len(reading) == 2:
                    both_reading.set()
                await both_reading.wait()
            else:
                pager = ''.join(f'<a href="?search=Sample&amp;incldead=1&amp;page={n}">{n}</a>' for n in (1, 2))
            html = ('<a href="/logout.php">Log out</a><input name="search" value="Sample"><div>'
                    '<table class="torrenttable"><tr><td>'
                    f'<a href="bs_details.php?id={page + 1}">Unrelated</a></td></tr></table>{pager}</div>')
            return ScanResponse(html.encode(), url, {'Content-Type': 'text/html'})

        with patch('upload_sites.duplicate_search_keywords', return_value=['Sample']), \
             patch('scan_http.browser_http_get', side_effect=read):
            result = await self.adapter.check_duplicates(self.job)
        self.assertTrue(both_reading.is_set())
        self.assertEqual((result['status'], result['pages']), ('clear', 3))

    async def test_invalid_deadline_cannot_start_search(self):
        self.adapter._check_duplicates = AsyncMock()
        for value in (True, 0, -1, 601, '120', None):
            self.adapter.cfg['AUTO_UPLOAD']['duplicate_check_timeout_seconds'] = value
            with self.assertRaises(UploadBlocked):
                await self.adapter.check_duplicates(self.job)
        self.adapter._check_duplicates.assert_not_awaited()

    async def test_early_transport_timeout_is_not_reported_as_exhausted_budget(self):
        self.adapter._check_duplicates = AsyncMock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            await self.adapter.check_duplicates(self.job)


class DedbitDuplicateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.adapter = BrowserSite('DEDBIT', SimpleNamespace())
        root = 'Sample Artist - 2006 - Album Title (FLAC, Dizi) (Wind - Instrumental)'
        self.metadata = {'title': '[Flac]-' + root, 'root_name': root}
        self.job = {'id': 'c' * 64, 'target_site': 'DEDBIT', 'target_zone': 'normal',
                    'metadata': self.metadata, 'content_group_id': 'd' * 64}
        self.adapter.download_listing = AsyncMock()

    def test_release_year_and_format_notes_are_not_standalone_searches(self):
        for metadata in (self.metadata, {'root_name': self.metadata['root_name']}):
            self.assertEqual(duplicate_search_keywords(metadata, 'DEDBIT'),
                             ['"Sample Artist"', '"Album Title"'])
            self.assertFalse(candidate_relevant(metadata, 'Different Record (2006)', 'DEDBIT'))
            self.assertTrue(candidate_relevant(metadata, 'Album Title [Lossless]', 'DEDBIT'))

    def test_year_as_movie_title_is_preserved(self):
        metadata = {'title': '[Movie]-1917 (2019)', 'root_name': '1917.2019.1080p'}
        self.assertEqual(duplicate_search_keywords(metadata, 'DEDBIT'), ['"1917"'])
        self.assertTrue(candidate_relevant(metadata, '1917 (2019)', 'DEDBIT'))

    async def test_second_phrase_finds_album_without_artist_or_year(self):
        canonical = bencode({b'info': {b'name': b'sample.bin', b'length': 4,
                            b'piece length': 4, b'pieces': b'a' * 20}})
        self.job['content_group_id'] = payload_signature(canonical)
        self.adapter.download_listing.return_value = canonical

        async def page(url):
            keyword = parse_qs(urlsplit(url).query)['search'][0]
            if keyword == '"Sample Artist"':
                return '<input name="search"><h3>Nothing found!</h3>', url
            self.assertEqual(keyword, '"Album Title"')
            return ('<input name="search"><table class="torrenttable">'
                    '<tr><td><a href="details.php?id=11">Other Music 2006</a></td></tr>'
                    '<tr><td><a href="details.php?id=12">Album Title</a></td></tr></table>', url)

        self.adapter.open = AsyncMock(side_effect=page)
        result = await self.adapter.check_duplicates(self.job)
        self.assertEqual((result['status'], result['listing']['torrent_id']), ('duplicate', '12'))
        self.adapter.download_listing.assert_awaited_once_with('https://www.dedbit.com/details.php?id=12')

    async def test_incomplete_dedbit_page_cannot_clear_a_job(self):
        html = '<input name="search"><div>ไม่พบผลที่ตรงทุกคำ แสดงผลใกล้เคียง</div>'
        self.adapter.open = AsyncMock(side_effect=lambda url: (html, url))
        result = await self.adapter.check_duplicates(self.job)
        self.assertEqual(result['reason'], 'empty_result_section_unverified')
        self.assertFalse(result['complete'])
        self.adapter.download_listing.assert_not_awaited()

    async def test_candidate_progress_is_visible_before_page_ten_and_budget_still_blocks(self):
        rows = ''.join(f'<tr><td><a href="details.php?id={i}">Sample Artist</a></td></tr>'
                       for i in range(1, 12))
        html = f'<input name="search"><table class="torrenttable">{rows}</table>'
        self.adapter.open = AsyncMock(side_effect=lambda url: (html, url))
        self.adapter.download_listing.return_value = bencode({b'info': {
            b'name': b'other.bin', b'length': 4, b'piece length': 4, b'pieces': b'x' * 20}})
        with patch('upload_logging.log_event') as log:
            result = await self.adapter.check_duplicates(self.job, max_candidates=10)
        log.assert_any_call('duplicate_progress', self.job, pages=1, candidates_checked=10)
        self.assertFalse(result['complete'])
        self.assertEqual(result['reason'], 'candidate_budget_exceeded')
        self.assertEqual(self.adapter.download_listing.await_count, 10)

    async def test_only_definitely_smaller_rows_skipped_for_single_file(self):
        def row(i, size):
            return (f'<tr><td class="catpic"></td><td><a href="details.php?id={i}">Album Title</a></td>'
                    f'<td></td><td></td><td>2010-02-19<br>00:18:36</td><td></td><td>{size}</td>'
                    '<td></td><td></td><td></td><td></td></tr>')
        html = ('<input name="search"><table class="torrenttable">' +
                ''.join(row(i, s) for i, s in enumerate(['1.50 GB', '3.15 GB', 'unknown', '8.43 GB'], 1))
                + '</table>')
        self.adapter.open = AsyncMock(side_effect=lambda url: (html, url))
        self.adapter.download_listing.return_value = bencode({b'info': {
            b'name': b'different.bin', b'length': 4, b'piece length': 4, b'pieces': b'b' * 20}})
        size = 3392044687
        for multi in (True, False):
            layout = {b'files': [{b'path': [b'one'], b'length': size}]} if multi else {b'length': size}
            source = bencode({b'info': {b'name': b'album', **layout,
                              b'piece length': 2**24, b'pieces': b'a' * (20 * ((size + 2**24 - 1) // 2**24))}})
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'source.torrent'
                path.write_bytes(source)
                self.job.update(source_artifact=str(path), source_hash=_extract_torrent_info_hash(source),
                                content_group_id=payload_signature(source))
                self.adapter.download_listing.reset_mock()
                result = await self.adapter.check_duplicates(self.job)
            self.assertEqual(result['status'], 'clear')
            checked = [call.args[0].split('=')[-1] for call in self.adapter.download_listing.await_args_list]
            self.assertEqual(checked, ['1', '2', '3', '4'] if multi else ['2', '3', '4'])


class DuplicatePublicationGateTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.SingleCycleTests.setUp
    prepare = fixtures.SingleCycleTests.prepare
    run_round = fixtures.SingleCycleTests.run_round

    async def test_deadline_persists_incomplete_evidence_and_never_fills_or_posts(self):
        job = self.prepare()
        adapter = BrowserSite('BITSUSE', SimpleNamespace(), cfg={
            'AUTO_UPLOAD':{'duplicate_check_timeout_seconds':1}})
        async def search(*args):
            await asyncio.Event().wait()
        adapter._check_duplicates = AsyncMock(side_effect=search)
        self.site.check_duplicates = adapter.check_duplicates
        result = await self.run_round()
        self.assertEqual(result[0]['state'], 'prepared')
        proof = self.ledger.get(job['id'])['duplicate_check']
        self.assertEqual((proof['status'], proof['complete']), ('unknown', False))
        self.assertEqual(proof['reason'], 'time_budget_exceeded')
        self.site.fill.assert_not_awaited(); self.site.submit.assert_not_awaited()
        self.assertEqual(self.client.calls['add'], 0)
