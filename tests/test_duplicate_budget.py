import asyncio
import contextlib
import inspect
import io
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from auto_upload import UploadBlocked
from torrent_metainfo import bencode, payload_signature
from upload_sites import BrowserSite
import test_single_cycle as fixtures


class DuplicateBudgetTests(unittest.TestCase):
    def test_default_budget_is_high_enough_for_full_search(self):
        params = inspect.signature(BrowserSite.check_duplicates).parameters
        self.assertEqual(params['max_pages'].default, 100)
        self.assertEqual(params['max_candidates'].default, 200)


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
        self.adapter.open = AsyncMock(return_value=('<input name="search"><p>No torrents found</p>',
            'https://www.bitsuse.com/bs_browse.php'))
        result = await self.adapter.check_duplicates(self.job)
        self.assertEqual((result['status'], result['complete']), ('clear', True))

    async def test_pagination_budget_remains_incomplete(self):
        html = ('<input name="search"><div id="content">No torrents found'
                '<a href="bs_browse.php?search=Sample&amp;incldead=1&amp;page=1">2</a></div>')
        self.adapter.open = AsyncMock(return_value=(html, 'https://www.bitsuse.com/bs_browse.php'))
        with patch('upload_sites.duplicate_search_keywords', return_value=['Sample']):
            result = await self.adapter.check_duplicates(self.job, max_pages=1)
        self.assertEqual((result['status'], result['complete']), ('unknown', False))
        self.assertEqual(result['reason'], 'page_budget_exceeded')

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
