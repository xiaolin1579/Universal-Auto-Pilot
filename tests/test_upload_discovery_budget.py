import asyncio
import copy
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from auto_upload import UploadBlocked, UploadWorker
from upload_schedule import UploadSchedule
from upload_runner import run_cycle
import test_single_cycle as fixtures


class DiscoveryBudgetTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.SingleCycleTests.setUp
    run_round = fixtures.SingleCycleTests.run_round
    prepare = fixtures.SingleCycleTests.prepare
    job = fixtures.SingleCycleTests.job
    extra_job = fixtures.SingleCycleTests.extra_job
    existing_target = fixtures.SingleCycleTests.existing_target
    install_recheck = fixtures.SingleCycleTests.install_recheck

    def sources(self):
        rows = [{'hash': c*40, 'progress':1, 'amount_left':0} for c in 'abc']
        template = copy.deepcopy(self.store.read()['site_records']['BEARBIT:1'])
        records = {f'BEARBIT:{i}':{**copy.deepcopy(template), 'torrent_id':str(i), 'infohash':row['hash']}
                   for i, row in enumerate(rows, 1)}
        self.store.update(lambda d:d.update(site_records=records))
        self.node.get_all_torrents_info.return_value = rows
        self.reader.read_source.side_effect = UploadBlocked('Source category is not present in this BearBit zone')

    async def test_source_limit_rotates_past_rejections_across_new_cycle_instances(self):
        self.sources(); self.cfg['discovery_max_sources'] = 1
        for expected in 'abc':
            self.assertEqual(await self.run_round(), [])
            self.assertEqual(self.reader.read_source.await_args.args[1], expected*40)
            state = self.store.read()['auto_upload_runtime']['scheduler']
            self.assertEqual(state['source_cursor'][1], expected*40)
        self.assertEqual(self.reader.read_source.await_count, 3)
        self.site.submit.assert_not_awaited()

    async def test_reservation_budget_does_not_consume_the_existing_queue_quota(self):
        first, second = self.extra_job('d'), self.extra_job('e')
        self.sources(); self.cfg.update(discovery_max_sources=1, max_jobs_per_cycle=2)
        self.store.update(lambda d:d.setdefault('auto_upload_runtime', {}).update(scheduler={'discovery_first':True}))
        self.site.check_duplicates.side_effect = UploadBlocked('Duplicate search incomplete: page budget exceeded')
        result = await self.run_round()
        self.assertEqual({r['id'] for r in result}, {first['id'], second['id']})
        self.reader.read_source.assert_awaited_once()
        self.site.submit.assert_not_awaited()

    async def test_elapsed_discovery_budget_returns_to_existing_work(self):
        old = self.extra_job('d')
        self.sources(); self.cfg.update(discovery_max_seconds=2, max_jobs_per_cycle=1)
        self.store.update(lambda d:d.setdefault('auto_upload_runtime', {}).update(scheduler={'discovery_first':True}))
        clock = [0]
        async def read(*args):
            clock[0] += 3
            raise UploadBlocked('Source category is not present in this BearBit zone')
        self.reader.read_source.side_effect = read
        with patch('upload_runner.monotonic', side_effect=lambda:clock[0]):
            result = await self.run_round()
        self.assertEqual([r['id'] for r in result], [old['id']])
        self.reader.read_source.assert_awaited_once()
        self.assertTrue(any(e['event']=='discovery_limit' and e['reason']=='time_budget' for e in self.events))

    async def test_stalled_read_is_cancelled_and_checkpoint_is_saved_without_publishing(self):
        self.sources(); self.cfg['discovery_max_seconds'] = 1
        cancelled = asyncio.Event()
        async def read(*args):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.reader.read_source.side_effect = read
        self.assertEqual(await self.run_round(), [])
        self.assertTrue(cancelled.is_set())
        self.reader.read_source.assert_awaited_once()
        self.assertEqual(self.store.read()['auto_upload_runtime']['scheduler']['source_cursor'][1], 'a'*40)
        self.site.submit.assert_not_awaited()
        self.session.close.assert_awaited_once()

    async def test_client_recheck_starts_before_a_reserved_web_discovery_turn(self):
        job = self.existing_target('rechecking')
        # Preserve another discoverable source independent of the existing job.
        self.sources(); self.cfg.update(max_jobs_per_cycle=2, discovery_max_sources=1)
        self.store.update(lambda d:d.setdefault('auto_upload_runtime', {}).update(scheduler={'discovery_first':True}))
        started, release = threading.Event(), threading.Event()
        def seed(key, *args, **kwargs):
            started.set()
            if not release.wait(3):raise AssertionError('Web lane never progressed')
            return self.ledger.transition(key, {'rechecking'}, 'seeding')
        async def read(*args):
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                raise UploadBlocked('Source category is not present in this BearBit zone')
            finally:
                release.set()
        self.reader.read_source.side_effect = read
        try:
            with patch.object(UploadWorker, 'seed', side_effect=seed):
                result = await self.run_round()
        finally:
            release.set()
        self.assertEqual(result[0]['state'], 'seeding')
        self.assertEqual(self.ledger.get(job['id'])['state'], 'seeding')
        self.reader.read_source.assert_awaited_once()
        self.site.submit.assert_not_awaited()

    async def test_single_job_quota_finishes_client_work_before_starting_discovery(self):
        self.existing_target('rechecking')
        self.store.update(lambda d:d.setdefault('auto_upload_runtime', {}).update(scheduler={'discovery_first':True}))
        self.client.phases = ['pausedUP']
        self.client.proof = True
        result = await self.run_round()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['state'], 'seeding')
        self.reader.read_source.assert_not_awaited()

    async def test_client_priority_preserves_an_explicit_manual_publication_gate(self):
        job = self.existing_target('verified')
        self.ledger.transition(job['id'], {'verified'}, 'verified',
                               publication_retry={'manual_publish_required':True})
        self.assertEqual(await self.run_round(), [])
        self.assertEqual(self.client.calls, dict(add=0, recheck=0, resume=0))

    async def test_invalid_discovery_settings_are_rejected_before_browser_or_clients(self):
        for key in ('discovery_max_sources', 'discovery_max_seconds'):
            for value in (True, 0, -1, 1000, '20', None):
                with self.subTest(key=key, value=value):
                    cfg = {'enable':True, key:value}
                    with patch('upload_runner.ledger_for') as ledger:
                        with self.assertRaises(UploadBlocked):
                            await run_cycle(SimpleNamespace(CFG={'AUTO_UPLOAD':cfg}), [])
                    ledger.assert_not_called()


class SourceCursorTests(unittest.TestCase):
    def setUp(self):
        self.state = {'auto_upload_runtime': {'scheduler': {}}}
        self.store = SimpleNamespace(read=lambda:copy.deepcopy(self.state), update=lambda fn:fn(self.state))
        self.candidates = [(SimpleNamespace(name='node'), {'infohash':c*40, 'torrent_id':str(i)}, 'special')
                           for i,c in enumerate('abc', 1)]

    def test_cursor_continues_after_source_disappears_from_pending_candidates(self):
        schedule = UploadSchedule(self.store)
        schedule.source_attempted(self.candidates[1]); schedule.flush_sources()
        after_restart = UploadSchedule(self.store)
        ordered = after_restart.source_order([self.candidates[0], self.candidates[2]])
        self.assertEqual(ordered, [self.candidates[2], self.candidates[0]])

    def test_checkpoint_batches_mapping_writes_and_flushes_last_attempt(self):
        update = Mock(side_effect=self.store.update); self.store.update = update
        schedule = UploadSchedule(self.store)
        for i in range(4):schedule.source_attempted(self.candidates[i%3])
        update.assert_not_called()
        schedule.source_attempted(self.candidates[1]); update.assert_called_once()
        schedule.source_attempted(self.candidates[2]); schedule.flush_sources()
        self.assertEqual(update.call_count, 2)
        self.assertEqual(self.state['auto_upload_runtime']['scheduler']['source_cursor'][1], 'c'*40)

    def test_malformed_cursor_cannot_block_discovery(self):
        self.state['auto_upload_runtime']['scheduler']['source_cursor'] = [1, 2]
        self.assertEqual(UploadSchedule(self.store).source_order(self.candidates), self.candidates)


if __name__ == '__main__':unittest.main()
