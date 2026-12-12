import asyncio
import contextlib
import copy
from datetime import timedelta
import io
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import main as app
from auto_upload_retention import CleanerUploadChecks, observation
from cleaner_obligations import cleaner_evidence_cycle
from torrent_store import fresh, stamp, utcnow
import test_auto_upload_retention as retention_fixtures
from test_auto_upload_retention import details, peer_table, LISTING, ORIGIN


class CandidateChecksTests(unittest.IsolatedAsyncioTestCase):
    setUp = retention_fixtures.RetentionStoreTests.setUp
    application = retention_fixtures.RefreshTests.application

    async def asyncSetUp(self):
        self.application_state = self.application()
        self.flag = threading.Event()
        self.application_state.stop_event = self.flag
        content = Path(self.job['canonical_artifact']).read_bytes()
        self.adapter = SimpleNamespace(site='DEDBIT', origin=ORIGIN,
            open=AsyncMock(return_value=(details(), LISTING['details_url'])),
            tab=SimpleNamespace(send=AsyncMock(return_value=[SimpleNamespace(name='uid', value='10')])),
            _download_bytes=AsyncMock(return_value=peer_table(['10', '20'])),
            download_listing=AsyncMock(return_value=content))
        self.session = SimpleNamespace(adapter=AsyncMock(return_value=self.adapter), close=AsyncMock())
        self.checks = CleanerUploadChecks(self.application_state, self.session)
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    async def test_only_requested_target_is_inspected_and_proof_remains_hash_bound(self):
        self.session.adapter.assert_not_awaited()
        self.assertEqual(await self.checks.refresh(self.job['source_hash']), [])
        self.session.adapter.assert_not_awaited()
        result = await self.checks.refresh(self.target)
        self.assertEqual(result[0]['status'], 'ready')
        self.assertEqual(result[0]['target_hash'], self.target)
        self.assertTrue(self.store.upload_retention_status(self.target)[0])
        self.session.adapter.assert_awaited_once_with('DEDBIT')
        self.assertEqual(self.ledger.get(self.job['id'])['state'], 'seeding')

    async def test_fresh_positive_and_negative_observations_need_no_web_request(self):
        for proof in (retention_fixtures.RetentionStoreTests.ready(self), observation(self.job, 'held', 'completed_required')):
            self.store.record_upload_retention(self.job['id'], self.job, proof)
            self.assertEqual(await CleanerUploadChecks(self.application_state, self.session).refresh(self.target), [])
            self.assertEqual(self.ledger.get(self.job['id'])['retention_check'], proof)
        self.session.adapter.assert_not_awaited()

    async def test_repeated_guards_do_not_repeat_requests_or_extend_expired_proof(self):
        await self.checks.refresh(self.target)
        proof = self.ledger.get(self.job['id'])['retention_check']
        proof.update(checked_at=stamp(utcnow()-timedelta(seconds=400)),
                     expires_at=stamp(utcnow()-timedelta(seconds=100)))
        self.store.record_upload_retention(self.job['id'], self.job, proof)
        self.assertEqual(await self.checks.refresh(self.target), [])
        self.assertFalse(self.store.upload_retention_status(self.target)[0])
        self.adapter.open.assert_awaited_once()

    async def test_shared_listing_and_hash_reuse_observation_with_distinct_job_bindings(self):
        other = copy.deepcopy(self.job)
        other.update(id='f'*64, target_site='DEDBIT', listing=dict(LISTING))
        self.application_state._mapping_store = lambda: SimpleNamespace(read=lambda: {
            'upload_jobs': {self.job['id']: self.job, other['id']: other}})
        self.application_state._store_call = AsyncMock()
        proofs = await self.checks.refresh(self.target)
        self.assertEqual(len(proofs), 2)
        self.assertEqual(proofs[0]['checked_at'], proofs[1]['checked_at'])
        self.assertEqual(proofs[0]['expires_at'], proofs[1]['expires_at'])
        self.assertEqual([p['site'] for p in proofs], ['BITSUSE', 'DEDBIT'])
        self.assertNotEqual(proofs[0]['job_id'], proofs[1]['job_id'])
        self.assertTrue(all(p['status'] == 'ready' for p in proofs))
        self.adapter.open.assert_awaited_once()
        self.adapter.download_listing.assert_awaited_once()
        self.assertEqual(self.checks.reused, 1)

    async def test_failed_site_is_not_retried_for_every_candidate(self):
        other = copy.deepcopy(self.job)
        other.update(id='f'*64, target_hash='f'*40)
        self.application_state._mapping_store = lambda: SimpleNamespace(read=lambda: {
            'upload_jobs': {self.job['id']: self.job, other['id']: other}})
        self.application_state._store_call = AsyncMock()
        self.session.adapter.side_effect = RuntimeError('offline')
        first = await self.checks.refresh(self.target)
        second = await self.checks.refresh(other['target_hash'])
        self.assertEqual(first[0]['status'], 'failed')
        self.assertEqual(second[0]['status'], 'failed')
        self.session.adapter.assert_awaited_once()

    async def test_no_completed_download_skips_peer_and_canonical_requests(self):
        self.adapter.open.return_value = (details(completed=0), LISTING['details_url'])
        proof = (await self.checks.refresh(self.target))[0]
        self.assertEqual(proof['reason'], 'completed_required')
        self.adapter.tab.send.assert_not_awaited()
        self.adapter._download_bytes.assert_not_awaited()
        self.adapter.download_listing.assert_not_awaited()

    async def test_timed_out_inspection_is_cancelled_and_cannot_authorize_removal(self):
        cancelled = asyncio.Event()
        async def blocked_adapter(site):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.session.adapter.side_effect = blocked_adapter
        with patch('auto_upload_retention.INSPECTION_TIMEOUT_SECONDS', .01):
            proof = (await self.checks.refresh(self.target))[0]
        self.assertTrue(cancelled.is_set())
        self.assertEqual((proof['status'], proof['reason']), ('failed', 'fetch_failed'))
        self.assertFalse(self.store.upload_retention_status(self.target)[0])

    async def test_real_cleaner_checks_only_policy_candidates_and_retains_failed_peer_proof(self):
        self.adapter.open.return_value = (details(completed=0), LISTING['details_url'])
        node = SimpleNamespace(name='OnlyOne', free_gb=100,
            get_all_torrents_info=Mock(return_value=[
                {'hash':'e'*40, 'is_rt_complete':True, 'ts_finished':time.time()-60,
                 'ratio':0, 'up_speed':0, 'leechers':0},
                {'hash':self.target, 'is_rt_complete':True, 'ts_finished':time.time()-13*3600,
                 'ratio':3, 'up_speed':0, 'leechers':0}]),
            delete_torrent=Mock(), stop_torrent=Mock(), reannounce_torrent=Mock())
        cleaner = app.NodeCleaner(node, {'enable':True},
            {'enable':True, 'site_obligations':{'BITSUSE':'cleaner_policy'}})
        cleaner._purge_qbit_get_json = Mock()
        with patch.object(app, '_mapping_store', lambda:self.store), patch.object(app, 'stop_event', self.flag):
            await self.checks.run_cleaner(cleaner)
        self.adapter.open.assert_awaited_once()
        self.assertEqual(self.checks.attempted, {self.target})
        cleaner._purge_qbit_get_json.assert_not_called()
        node.delete_torrent.assert_not_called()
        node.stop_torrent.assert_not_called()
        self.assertFalse(self.store.upload_retention_status(self.target)[0])

    async def test_ready_peer_proof_does_not_bypass_native_client_authorization(self):
        node = SimpleNamespace(name='OnlyOne', free_gb=100,
            get_all_torrents_info=Mock(return_value=[
                {'hash':self.target, 'is_rt_complete':True, 'ts_finished':time.time()-13*3600,
                 'ratio':3, 'up_speed':0, 'leechers':0}]),
            delete_torrent=Mock(), stop_torrent=Mock(), reannounce_torrent=Mock())
        cleaner = app.NodeCleaner(node, {'enable':True},
            {'enable':True, 'site_obligations':{'BITSUSE':'cleaner_policy'}})
        cleaner._purge_qbit_get_json = Mock(return_value=(None, 'UNAVAILABLE'))
        registry = SimpleNamespace(adapter_for=lambda n:SimpleNamespace(client_type='qbit', purge_reader=None))
        with patch.object(app, '_mapping_store', lambda:self.store), patch.object(app, 'stop_event', self.flag), \
                patch.object(app, 'CLIENTS', registry):
            await self.checks.run_cleaner(cleaner)
        self.assertTrue(self.store.upload_retention_status(self.target)[0])
        cleaner._purge_qbit_get_json.assert_called_once()
        node.delete_torrent.assert_not_called()
        node.stop_torrent.assert_not_called()

    async def test_concurrent_candidates_share_one_web_lane(self):
        other = copy.deepcopy(self.job)
        other.update(id='f'*64, target_hash='f'*40)
        self.application_state._mapping_store = lambda: SimpleNamespace(read=lambda: {
            'upload_jobs': {self.job['id']: self.job, other['id']: other}})
        self.application_state._store_call = AsyncMock()
        entered, release = asyncio.Event(), asyncio.Event()
        async def open_page(url):
            entered.set()
            await release.wait()
            return details(), LISTING['details_url']
        self.adapter.open.side_effect = open_page
        first = asyncio.create_task(self.checks.refresh(self.target))
        await asyncio.wait_for(entered.wait(), 2)
        second = asyncio.create_task(self.checks.refresh(other['target_hash']))
        await asyncio.sleep(.01)
        self.assertEqual(self.adapter.open.await_count, 1)
        release.set()
        one, two = await asyncio.gather(first, second)
        self.assertEqual(self.adapter.open.await_count, 2)
        self.assertEqual(one[0]['status'], 'ready')
        self.assertEqual(two[0]['reason'], 'canonical_hash_mismatch')

    async def test_unverified_obligations_skip_peer_work_before_native_client_checks(self):
        node = SimpleNamespace(name='OnlyOne', get_all_torrents_info=Mock(return_value=[
            {'hash':self.target, 'is_rt_complete':True, 'ts_finished':time.time()-13*3600,
             'ratio':3, 'up_speed':0, 'leechers':0}]))
        cleaner = app.NodeCleaner(node, {'enable':True}, {'enable':True})
        cleaner._purge_qbit_get_json = Mock()
        with patch.object(app, '_mapping_store', lambda:self.store), patch.object(app, 'stop_event', self.flag):
            await self.checks.run_cleaner(cleaner)
        self.session.adapter.assert_not_awaited()
        cleaner._purge_qbit_get_json.assert_not_called()
        self.assertEqual(self.checks.attempted, set())

    async def test_cancel_waits_for_worker_before_closing_shared_browser(self):
        started, finished = threading.Event(), threading.Event()
        def process(**kwargs):
            started.set()
            while not self.flag.is_set(): time.sleep(.01)
            finished.set()
        cleaner = SimpleNamespace(process=process)
        with patch('upload_runner.UploadSession', return_value=self.session), \
                patch('cleaner_obligations.refresh_before_cleaner', new=AsyncMock()):
            async def run():
                async with cleaner_evidence_cycle(self.application_state) as checks:
                    await checks.run_cleaner(cleaner)
            task = asyncio.create_task(run())
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            self.session.close.assert_not_awaited()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(finished.is_set())
        self.session.close.assert_awaited_once()

    async def test_session_is_shared_from_obligations_until_candidate_work_finishes(self):
        with patch('upload_runner.UploadSession', return_value=self.session) as factory, \
                patch('cleaner_obligations.refresh_before_cleaner', new=AsyncMock()) as obligations:
            async with cleaner_evidence_cycle(self.application_state) as checks:
                self.session.close.assert_not_awaited()
                self.session.adapter.assert_not_awaited()
                await checks.refresh(self.target)
        factory.assert_called_once()
        obligations.assert_awaited_once_with(self.application_state, session=self.session)
        self.adapter.open.assert_awaited_once()
        self.session.close.assert_awaited_once()

    async def test_shutdown_does_not_begin_candidate_inspection(self):
        self.flag.set()
        self.assertEqual(await self.checks.refresh(self.target), [])
        self.session.adapter.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
