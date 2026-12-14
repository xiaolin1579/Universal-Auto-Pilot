import asyncio
import contextlib
import copy
import io
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from auto_upload import UploadBlocked, UploadWorker
from torrent_metainfo import create_variant
from upload_client import RtorrentUploadClient
from upload_pipeline import ClientAccess, StorageSeedGate
from upload_runner import run_cycle
import test_single_cycle as cycle
from test_duplicate_recovery import RecoveryFixture


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    setUp = cycle.SingleCycleTests.setUp
    prepare = cycle.SingleCycleTests.prepare
    extra_job = cycle.SingleCycleTests.extra_job

    def jobs_and_client(self, count=2):
        jobs = [self.prepare()] + [self.extra_job(c) for c in 'bc'[:count-1]]
        inventories = {j['source_hash']: {**self.inventory, 'hash': j['source_hash']} for j in jobs}
        self.node.get_all_torrents_info.return_value = list(inventories.values())
        self.client.inventory = Mock(side_effect=lambda digest, **kw: copy.deepcopy(inventories[digest]))
        self.cfg['max_jobs_per_cycle'] = count
        canonical = {}
        async def submit(job):
            tid = str(jobs.index(next(j for j in jobs if j['id'] == job['id'])) + 10)
            source = Path(job['source_artifact']).read_bytes()
            canonical[tid] = create_variant(source, 'BITSUSE', 'special', '180', self.announce)
            return {'torrent_id': tid, 'details_url': 'https://www.bitsuse.com/bs_details.php?id=' + tid}
        self.site.submit.side_effect = submit
        self.site.download_listing.side_effect = lambda url: canonical[url.rsplit('=', 1)[1]]
        return jobs

    async def run_pipeline(self, seed):
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(output))
            stack.enter_context(patch('upload_runner.ledger_for', return_value=self.ledger))
            stack.enter_context(patch('upload_runner.client_for', return_value=self.client))
            factory = stack.enter_context(patch('upload_runner.UploadSession', return_value=self.session))
            stack.enter_context(patch.object(UploadWorker, 'seed', side_effect=seed))
            result = await run_cycle(self.app, [(self.node, {})])
            self.assertEqual(factory.call_count, 1)
        return result

    async def test_web_overlaps_seed_with_one_prefetched_job_and_one_client_worker(self):
        jobs = self.jobs_and_client(3)
        started, release = threading.Event(), threading.Event()
        second_web = asyncio.Event()
        state_lock = threading.Lock(); active = 0; peak = 0
        original_download = self.site.download_listing.side_effect
        async def download(url):
            if url.endswith('=11'):
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.assertFalse(release.is_set())
                second_web.set()
            return original_download(url)
        self.site.download_listing.side_effect = download
        def seed(key, client, resume, **kwargs):
            nonlocal active, peak
            with state_lock:
                active += 1; peak = max(active, peak)
            try:
                if key == jobs[0]['id']:
                    started.set()
                    if not release.wait(5): raise AssertionError('Web lane never progressed')
                return self.ledger.transition(key, {'verified'}, 'seeding')
            finally:
                with state_lock: active -= 1
        task = asyncio.create_task(self.run_pipeline(seed))
        try:
            await asyncio.wait_for(second_web.wait(), 3)
            await asyncio.sleep(.03)
            self.assertEqual(self.site.submit.await_count, 2)
            self.assertEqual(self.ledger.get(jobs[2]['id'])['state'], 'prepared')
        finally:
            release.set()
        result = await task
        self.assertEqual(len(result), 3)
        self.assertTrue(all(j['state'] == 'seeding' for j in result))
        self.assertEqual(peak, 1)
        self.session.close.assert_awaited_once()

    async def test_pending_seed_reserves_the_total_job_budget(self):
        jobs = self.jobs_and_client()
        self.cfg['max_jobs_per_cycle'] = 1
        result = await self.run_pipeline(lambda key, *a, **kw: self.ledger.transition(key, {'verified'}, 'seeding'))
        self.assertEqual(len(result), 1)
        self.assertEqual(self.site.submit.await_count, 1)
        self.assertEqual(self.ledger.get(jobs[1]['id'])['state'], 'prepared')

    async def test_two_rechecks_overlap_on_one_storage(self):
        jobs = self.jobs_and_client(3)
        self.cfg.update(max_rechecks_per_storage=2, max_jobs_per_cycle=2)
        self.app.CFG['NODES'] = [{'name': self.node.name, 'storage_id': 'shared'}]
        release = threading.Event()
        two_polling = threading.Event()
        lock = threading.Lock()
        active = set()
        inventory = self.client.inventory
        checking_rows = {}

        def live_row(target, **kwargs):
            with lock:
                row = checking_rows.get(target)
            return row if row is not None else inventory(target, **kwargs)

        self.client.inventory = Mock(side_effect=live_row)

        def seed(key, client, resume, *, wait_seconds, **kwargs):
            if wait_seconds == 0:
                job = self.ledger.transition(key, {'verified'}, 'rechecking', recheck_observed=True)
                with lock:
                    checking_rows[job['target_hash']] = {'state': 'checkingUP'}
                return job
            with lock:
                active.add(key)
                if len(active) == 2:
                    two_polling.set()
            if not release.wait(5):
                raise AssertionError('Second recheck did not start')
            return self.ledger.transition(key, {'rechecking'}, 'seeding')

        task = asyncio.create_task(self.run_pipeline(seed))
        try:
            self.assertTrue(await asyncio.to_thread(two_polling.wait, 3))
            self.assertEqual(self.site.submit.await_count, 2)
            self.assertEqual(self.ledger.get(jobs[2]['id'])['state'], 'prepared')
        finally:
            release.set()
            result = await task
        self.assertCountEqual([item['state'] for item in result], ['seeding', 'seeding'])
        self.session.close.assert_awaited_once()

    async def test_cancelled_cycle_joins_client_thread_before_closing_browser(self):
        self.jobs_and_client(1)
        started, finished = threading.Event(), threading.Event()
        def seed(key, client, resume, *, stopped, **kwargs):
            started.set()
            while not stopped(): time.sleep(.01)
            finished.set()
            return self.ledger.get(key)
        async def close(): self.assertTrue(finished.is_set())
        self.session.close.side_effect = close
        task = asyncio.create_task(self.run_pipeline(seed))
        self.assertTrue(await asyncio.to_thread(started.wait, 3))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertTrue(finished.is_set())
        self.assertEqual(self.client.calls, dict(add=0, recheck=0, resume=0))

    async def test_client_failure_during_cancel_does_not_swallow_cancellation(self):
        self.jobs_and_client(1)
        started = threading.Event()
        def seed(key, client, resume, *, stopped, **kwargs):
            started.set()
            while not stopped(): time.sleep(.01)
            raise RuntimeError('Client stopped during shutdown')
        task = asyncio.create_task(self.run_pipeline(seed))
        self.assertTrue(await asyncio.to_thread(started.wait, 3))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.session.close.assert_awaited_once()


class StorageGateTests(RecoveryFixture, unittest.TestCase):
    def make_gate(self, shared=True, limit=1):
        job = self.ledger.get(self.key)
        self.ledger.transition(self.key, {job['state']}, 'verified', target_hash=self.digest)
        first = SimpleNamespace(name='test', get_all_torrents_info=Mock(return_value=[]))
        second = SimpleNamespace(name='other', get_all_torrents_info=Mock(return_value=[]))
        app = SimpleNamespace(CFG={'AUTO_UPLOAD': {'max_rechecks_per_storage': limit}})
        active = [(first, {'storage_id': 'one'}), (second, {'storage_id': 'one' if shared else 'two'})]
        clients = {'test': self.client, 'other': SimpleNamespace(name='other', inventory=Mock())}
        self.access = ClientAccess(lambda node: clients[node.name])
        self.gate = StorageSeedGate(app, self.ledger, active, self.access)
        self.first, self.second = first, second
        self.worker = SimpleNamespace(seed=Mock(return_value=self.ledger.get(self.key)))
        return self.gate

    def run_gate(self):
        return self.gate.run(self.worker, self.key, self.access.client(self.first), True, 120, lambda: False)

    def test_active_recheck_on_another_client_of_same_storage_defers_without_mutation(self):
        self.make_gate()
        self.second.get_all_torrents_info.return_value = [{'hash': 'f' * 40, 'state': 'checkingUP'}]
        before = self.store.read()
        job, reason = self.run_gate()
        self.assertEqual(reason, 'storage_recheck_busy')
        self.assertEqual(job['state'], 'verified')
        self.assertEqual(self.store.read(), before)
        self.worker.seed.assert_not_called()
        self.client.add_paused.assert_not_called(); self.client.recheck.assert_not_called()

    def test_different_storage_is_not_blocked_by_another_clients_recheck(self):
        self.make_gate(shared=False)
        self.second.get_all_torrents_info.return_value = [{'hash': 'f' * 40, 'state': 'checkingUP'}]
        self.assertIsNone(self.run_gate()[1])
        self.worker.seed.assert_called_once()

    def test_unreadable_inventory_retains_verified_job_for_next_cycle(self):
        self.make_gate()
        self.first.get_all_torrents_info.return_value = None
        self.assertEqual(self.run_gate()[1], 'storage_inventory_unverified')
        self.worker.seed.assert_not_called()

    def test_previous_cycle_rechecking_job_keeps_storage_busy_after_worker_returned(self):
        self.make_gate()
        old = self.ledger.get(self.key)
        old.update(id='f' * 64, source_node='other', state='rechecking', recheck_observed=True)
        self.store.update(lambda data: data['upload_jobs'].update({old['id']: old}))
        other = self.access.client(self.second)
        other._client.inventory.return_value = {'state': 'checkingDL'}
        self.assertEqual(self.run_gate()[1], 'storage_recheck_busy')
        self.worker.seed.assert_not_called()
        other._client.inventory.return_value = {'state': 'stoppedUP'}
        self.assertIsNone(self.run_gate()[1])

    def test_storage_file_lock_blocks_another_gate_even_in_same_process(self):
        self.make_gate()
        entered, release = threading.Event(), threading.Event()
        def work(*args, **kwargs):
            entered.set(); release.wait(3)
            return self.ledger.get(self.key)
        self.worker.seed.side_effect = work
        thread = threading.Thread(target=self.run_gate)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.run_gate()[1], 'storage_recheck_busy')
            self.assertEqual(self.worker.seed.call_count, 1)
        finally:
            release.set(); thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_two_slot_gate_counts_each_live_torrent_only_once(self):
        self.make_gate(limit=2)
        running = self.ledger.get(self.key)
        running.update(id='f' * 64, source_node='other', target_hash='b' * 40,
                       state='rechecking', recheck_observed=True)
        self.store.update(lambda data: data['upload_jobs'].update({running['id']: running}))
        other = self.access.client(self.second)
        other._client.inventory.return_value = {'state': 'checkingDL'}
        self.second.get_all_torrents_info.return_value = [{'hash': 'b' * 40, 'state': 'checkingDL'}]
        self.assertIsNone(self.run_gate()[1])
        self.second.get_all_torrents_info.return_value.append({'hash': 'c' * 40, 'state': 'checkingUP'})
        self.assertEqual(self.run_gate()[1], 'storage_recheck_busy')
        self.worker.seed.assert_called_once()


class ClientSerializationTests(unittest.IsolatedAsyncioTestCase):
    def test_rtorrent_checks_hashing_flags_and_rejects_invalid_inventory(self):
        client = RtorrentUploadClient(SimpleNamespace(name='test'))
        client.capabilities = Mock()
        client.rpc = Mock(return_value=[['a' * 40, 2], ['b' * 40, 0]])
        self.assertEqual(client.checking_hashes(), {'a' * 40})
        client.rpc.assert_called_once_with('d.multicall2', '', 'main', 'd.hash=', 'd.hashing=')
        for response in (None, [['a' * 40, 'unknown']], [['a' * 40, 0], ['a' * 40, 0]]):
            client.rpc.return_value = response
            with self.assertRaises(UploadBlocked):
                client.checking_hashes()

    async def test_api_calls_share_a_per_node_lock_across_web_and_seed_threads(self):
        entered, release, second_called = threading.Event(), threading.Event(), threading.Event()
        def inventory():
            entered.set(); release.wait(2)
            return []
        raw = SimpleNamespace(inventory=inventory, files=lambda: second_called.set())
        node = SimpleNamespace(name='test')
        access = ClientAccess(lambda node: raw)
        client = access.client(node)
        first = asyncio.create_task(asyncio.to_thread(client.inventory))
        self.assertTrue(await asyncio.to_thread(entered.wait, 1))
        second = asyncio.create_task(asyncio.to_thread(client.files))
        await asyncio.sleep(.03)
        self.assertFalse(second_called.is_set())
        release.set()
        await asyncio.gather(first, second)
        self.assertTrue(second_called.is_set())


if __name__ == '__main__':
    unittest.main()
