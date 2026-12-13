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
from cleaner_prefilter import CleanerDenyFilter
from node_maintenance import maintain_node
from torrent_store import utcnow
import test_cleaner_system as fixtures

A, B = 'a'*40, 'b'*40


def data_for_filter():
    return {'torrents':[], 'upload_jobs':{}, 'site_records':{}, 'site_sync':{}}


class DenyFilterTests(unittest.TestCase):
    setUp = fixtures.StoreFixture.setUp
    observe = fixtures.StoreFixture.observe

    def capture(self):
        output = contextlib.redirect_stdout(io.StringIO()); output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def test_194_candidates_read_ledger_once_and_skip_185_before_live_guard(self):
        self.capture(); data=data_for_filter(); rows=[]
        for i in range(194):
            digest=format(i+1, '040x')
            rows.append({'hash':digest,'is_rt_complete':True,'ts_finished':time.time()-48*3600,
                         'added_on':time.time()-49*3600,'progress':1,'amount_left':0,
                         'size_bytes':2*1024**3,'ratio':2,'up_speed':0,'leechers':0})
            if i < 185:
                data['site_records']['BEARBIT:'+str(i+1)] = {'site':'BEARBIT','torrent_id':str(i+1),
                    'infohash':digest,'obligations':{},'manual_hold':i<55,
                    'legacy_state':{'large':'x'*1000}}
        store=SimpleNamespace(read=Mock(return_value=data))
        node=SimpleNamespace(name='test',get_all_torrents_info=Mock(return_value=rows),
                             free_gb=0,allow_space_reclaim=True,refresh_status=Mock(return_value=True))
        cleaner=app.NodeCleaner(node,{'enable':True},{'enable':True})
        cleaner._hard_purge_sequence=Mock(return_value=False)
        with patch.object(app,'_mapping_store',return_value=store),patch.object(app,'stop_event',threading.Event()):
            cleaner._clean_normal()
        store.read.assert_called_once()
        self.assertEqual(cleaner._hard_purge_sequence.call_count, 9)
        cleaner._hard_purge_sequence.reset_mock(); store.read.reset_mock()
        with patch.object(app,'_mapping_store',return_value=store),patch.object(app,'stop_event',threading.Event()):
            self.assertFalse(cleaner.smart_reclaim_process(10,True))
        store.read.assert_called_once()
        self.assertEqual(cleaner._hard_purge_sequence.call_count, 9)

    def test_snapshot_discards_payload_metadata_and_is_released_after_pass(self):
        self.capture(); data=data_for_filter()
        data['torrents']=[{'large':'irrelevant'}]
        data['site_records']['BEARBIT:1']={'site':'BEARBIT','torrent_id':'1','infohash':A,
            'obligations':{},'manual_hold':True,'legacy_state':{'large':'irrelevant'}}
        with CleanerDenyFilter(SimpleNamespace(read=lambda:data),{},'test') as denied:
            self.assertIsNotNone(denied.reason(A))
            self.assertNotIn('torrents',denied.snapshot)
            self.assertNotIn('legacy_state',denied.snapshot['site_records']['BEARBIT:1'])
        self.assertIsNone(denied.snapshot)

    def test_vip_known_site_without_listing_is_denied_before_client_while_other_sites_are_checked(self):
        self.capture()
        self.store.update(lambda d: d['torrents'].extend([
            {'client_info': {'hash': A}, 'known_sites': ['bearbit']},
            {'client_info': {'hash': B}, 'known_sites': ['DEDBIT']},
        ]))
        self.observe()
        self.store.record_required_snapshot('BEARBIT', 'hr', [], 900, ['1'])
        self.store.finalize_required_snapshot('BEARBIT', 'hr')
        now = time.time()
        rows = [{'hash': digest, 'progress': 1, 'amount_left': 0, 'ratio': 2,
                 'size_bytes': size * 1024**3, 'added_on': now-45_000, 'ts_finished': now-44_000,
                 'up_speed': 0, 'leechers': 0} for digest, size in ((A, 30), (B, 2))]
        node = SimpleNamespace(name='test-vip', free_gb=0, allow_space_reclaim=True,
                               refresh_status=Mock(return_value=True), get_all_torrents_info=Mock(return_value=rows))
        cleaner = app.NodeCleaner(node, {'enable': True},
                                  {'enable': True, 'site_obligations': {'DEDBIT': 'cleaner_policy'}})
        cleaner._hard_purge_sequence = Mock(return_value=False)
        with patch.object(app, '_mapping_store', return_value=self.store), \
                patch.object(app, 'CFG', {'SITE': [{'name': 'BEARBIT'}, {'name': 'DEDBIT'}]}), \
                patch.object(app, 'stop_event', threading.Event()):
            self.assertFalse(cleaner.smart_reclaim_process(10))
        cleaner._hard_purge_sequence.assert_called_once_with(B)

    def test_reclaim_checks_following_candidates_in_next_pass_with_same_node_name(self):
        self.capture()
        now = time.time()
        hashes = [f'{i:040x}' for i in range(1, 9)]
        rows = [{'hash': digest, 'progress': 1, 'amount_left': 0, 'ratio': 2,
                 'size_bytes': (20-i) * 1024**3, 'added_on': now-45_000, 'ts_finished': now-44_000,
                 'up_speed': 0, 'leechers': 0} for i, digest in enumerate(hashes)]
        for expected in (hashes[:6], hashes[6:] + hashes[:4]):
            node = SimpleNamespace(name='test-rotate', free_gb=0, allow_space_reclaim=True,
                                   refresh_status=Mock(return_value=True), get_all_torrents_info=Mock(return_value=rows))
            cleaner = app.NodeCleaner(node, {'enable': True}, {'enable': True})
            cleaner._hard_purge_sequence = Mock(return_value=False)
            with patch.object(app, '_mapping_store', return_value=self.store), \
                    patch.object(app, 'stop_event', threading.Event()):
                self.assertFalse(cleaner.smart_reclaim_process(10))
            self.assertEqual([call.args[0] for call in cleaner._hard_purge_sequence.call_args_list], expected)

    def test_unreadable_ledger_is_tried_once_and_never_passes_candidates(self):
        self.capture(); store=SimpleNamespace(read=Mock(side_effect=ValueError('invalid')))
        with CleanerDenyFilter(store,{},'test') as denied:
            self.assertEqual(denied.reason(A),'ledger_unverified')
            self.assertEqual(denied.reason(B),'ledger_unverified')
        store.read.assert_called_once()

    def test_no_eligible_candidate_does_not_read_mapping(self):
        self.capture(); store=SimpleNamespace(read=Mock())
        node=SimpleNamespace(name='test',get_all_torrents_info=Mock(return_value=[{
            'hash':A,'is_rt_complete':True,'ts_finished':time.time()-60,'ratio':0,'up_speed':0,'leechers':0}]))
        cleaner=app.NodeCleaner(node,{'enable':True},{'enable':True})
        cleaner._hard_purge_sequence=Mock()
        with patch.object(app,'_mapping_store',return_value=store),patch.object(app,'stop_event',threading.Event()):
            cleaner._clean_normal()
        store.read.assert_not_called(); cleaner._hard_purge_sequence.assert_not_called()

    def test_pending_upload_source_and_target_remain_protected(self):
        self.capture(); data=data_for_filter()
        data['upload_jobs']['job']={'state':'verified','source_hash':A,'target_hash':B}
        with CleanerDenyFilter(SimpleNamespace(read=lambda:data),{},'test') as denied:
            self.assertEqual(denied.reason(A),'obligations_protected')
            self.assertEqual(denied.reason(B),'obligations_protected')

    def test_no_hr_site_still_requires_explicit_cleaner_policy(self):
        self.capture(); data=data_for_filter()
        data['site_records']['DEDBIT:1']={'site':'DEDBIT','torrent_id':'1','infohash':A,'obligations':{}}
        store=SimpleNamespace(read=lambda:data)
        with CleanerDenyFilter(store,{},'test') as denied:
            self.assertEqual(denied.reason(A),'obligations_unverified')
        with CleanerDenyFilter(store,{'DEDBIT':'cleaner_policy'},'test') as denied:
            self.assertIsNone(denied.reason(A))

    def test_expired_proof_is_not_kept_as_positive_cache(self):
        self.capture(); self.store.save_site_view('BEARBIT',{'1':{'hash':A}}); self.observe()
        with CleanerDenyFilter(self.store,{},'test') as denied:
            self.assertIsNone(denied.reason(A))
            with patch('torrent_store.utcnow',return_value=utcnow()+timedelta(hours=1)):
                self.assertEqual(denied.reason(A),'obligations_unverified')

    def test_old_negative_snapshot_can_only_delay_removal_until_next_pass(self):
        self.capture(); self.store.save_site_view('BEARBIT',{'1':{'hash':A}}); self.observe()
        self.store.set_manual_hold('BEARBIT','1',True)
        with CleanerDenyFilter(self.store,{},'test') as denied:
            self.assertEqual(denied.reason(A),'obligations_protected')
            self.store.set_manual_hold('BEARBIT','1',False)
            self.assertEqual(denied.reason(A),'obligations_protected')
        with CleanerDenyFilter(self.store,{},'test') as denied:
            self.assertIsNone(denied.reason(A))

    def test_new_manual_hold_after_prefilter_still_blocks_final_live_guard(self):
        self.capture(); self.store.save_site_view('BEARBIT',{'1':{'hash':A}}); self.observe()
        self.store.update(lambda d:d['torrents'].append({'client_info':{'hash':A}}))
        node=SimpleNamespace(name='test',reannounce_torrent=Mock(),stop_torrent=Mock(),delete_torrent=Mock())
        cleaner=app.NodeCleaner(node,{'enable':True},{'enable':True})
        def get(endpoint,params):
            return ([{'hash':A,'progress':1,'amount_left':0}] if endpoint.endswith('/info')
                    else [{'url':'https://files.bit-sv.cc/announce.php'}]),'OK'
        cleaner._purge_qbit_get_json=get
        registry=SimpleNamespace(adapter_for=lambda n:SimpleNamespace(client_type='qbit',purge_reader=None))
        with CleanerDenyFilter(self.store,{},'test') as denied:
            self.assertIsNone(denied.reason(A))
            self.store.set_manual_hold('BEARBIT','1',True)
            with patch.object(app,'_mapping_store',return_value=self.store),patch.object(app,'CLIENTS',registry), \
                    patch.object(app,'MAPPING_FILE',str(self.store.path)),patch.object(app,'stop_event',threading.Event()):
                self.assertFalse(cleaner._hard_purge_sequence(A))
        node.delete_torrent.assert_not_called(); node.stop_torrent.assert_not_called()
        node.reannounce_torrent.assert_not_called()


class NodeMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.flag=threading.Event()
        self.cleaner=SimpleNamespace(client_changed=False)
        self.app=SimpleNamespace(stop_event=self.flag,NodeCleaner=Mock(return_value=self.cleaner),
                                  update_trackers=Mock(return_value=True))
        self.node=SimpleNamespace(name='test',free_gb=100,login=Mock(return_value=True),
                                  refresh_status=Mock(return_value=True),sync_to_mapping=AsyncMock(return_value=True))
        self.checks=SimpleNamespace(run_cleaner=AsyncMock())
        capture=contextlib.redirect_stdout(io.StringIO()); capture.__enter__()
        self.addCleanup(capture.__exit__,None,None,None)

    async def run_node(self,config=None):
        return await maintain_node(self.app,self.node,config or {},{'enable':True},self.checks)

    async def test_unchanged_fast_pass_reuses_status_and_has_no_settling_sleep(self):
        with patch('node_maintenance.asyncio.sleep',new=AsyncMock()) as sleep:
            self.assertTrue(await self.run_node())
        self.node.refresh_status.assert_called_once(); sleep.assert_not_awaited()
        self.node.sync_to_mapping.assert_awaited_once(); self.app.update_trackers.assert_called_once()

    async def test_any_client_mutation_requires_new_status_and_settling_interval(self):
        self.cleaner.client_changed=True
        with patch('node_maintenance.asyncio.sleep',new=AsyncMock()) as sleep:
            self.assertTrue(await self.run_node())
        self.assertEqual(self.node.refresh_status.call_count,2); sleep.assert_awaited_once_with(2)

    async def test_old_status_is_refetched_even_without_a_mutation(self):
        with patch('node_maintenance.STATUS_REUSE_SECONDS',0):
            self.assertTrue(await self.run_node())
        self.assertEqual(self.node.refresh_status.call_count,2)

    async def test_disabled_sweeper_is_not_run(self):
        self.node._sweeper_force_start=Mock()
        self.assertTrue(await self.run_node())
        self.node._sweeper_force_start.assert_not_called()
        self.node.refresh_status.assert_called_once()

    async def test_enabled_sweeper_invalidates_status_sample(self):
        self.node._sweeper_force_start=Mock(return_value=True)
        self.assertTrue(await self.run_node({'allow_sweeper_auto_resume':True}))
        self.node._sweeper_force_start.assert_called_once()
        self.assertEqual(self.node.refresh_status.call_count,2)

    async def test_failed_login_stops_before_status_or_cleaner(self):
        self.node.login.return_value=False
        self.assertFalse(await self.run_node())
        self.node.refresh_status.assert_not_called(); self.checks.run_cleaner.assert_not_awaited()
        self.node.sync_to_mapping.assert_not_awaited(); self.app.update_trackers.assert_not_called()

    async def test_failed_initial_status_is_not_treated_as_verified_zero_free_space(self):
        self.node.refresh_status.return_value=False
        self.assertFalse(await self.run_node())
        self.checks.run_cleaner.assert_not_awaited(); self.node.sync_to_mapping.assert_not_awaited()
        self.app.update_trackers.assert_not_called()

    async def test_failed_final_status_does_not_enable_node_for_search(self):
        self.cleaner.client_changed=True
        self.node.refresh_status.side_effect=[True,False]
        with patch('node_maintenance.asyncio.sleep',new=AsyncMock()):
            self.assertFalse(await self.run_node())
        self.node.sync_to_mapping.assert_not_awaited(); self.app.update_trackers.assert_not_called()

    async def test_shutdown_during_status_does_not_schedule_cleaner(self):
        def status(): self.flag.set(); return True
        self.node.refresh_status.side_effect=status
        self.assertFalse(await self.run_node())
        self.checks.run_cleaner.assert_not_awaited()

    async def test_cancelled_http_stage_finishes_before_caller_can_close_client(self):
        entered,finished=threading.Event(),threading.Event()
        def login():
            entered.set()
            while not self.flag.is_set():time.sleep(.01)
            finished.set(); return False
        self.node.login.side_effect=login
        task=asyncio.create_task(self.run_node())
        self.assertTrue(await asyncio.to_thread(entered.wait,2))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertTrue(finished.is_set())
        self.node.refresh_status.assert_not_called(); self.checks.run_cleaner.assert_not_awaited()


if __name__=='__main__':unittest.main()
