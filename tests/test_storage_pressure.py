import contextlib
import io
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import main as app
from auto_upload import UploadBlocked
from storage_pressure import StoragePressure, pending_downloads, require_reuse_space
from torrent_metainfo import bencode
import test_single_cycle as cycle
import test_cleaner_speed as maintenance
from test_cross_seed_fixes import CrossSeedFixture


class PressureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'pressure.json'
        self.policy = StoragePressure(self.path)
        self.node = SimpleNamespace(name='one', storage_source='quota', storage_used_gb=85,
            storage_total_gb=100, storage_safety_buffer_gb=2, free_gb=13,
            refresh_status=Mock(return_value=True),
            get_all_torrents_info=Mock(return_value=[]), add=Mock(return_value=True))
        self.policy.bind(self.node, {'storage_id': 'shared'})
        self.content = bencode({b'info': {b'name': b'payload.bin', b'length': 1024**3,
            b'piece length': 1024**3, b'pieces': b'a'*20}})
        capture = contextlib.redirect_stdout(io.StringIO()); capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def test_stop_at_90_and_resume_strictly_below_80(self):
        for used, blocked in ((89.999, False), (90, True), (95, True), (89, True), (80, True), (79.999, False)):
            self.node.storage_used_gb = used
            self.assertEqual(self.policy.observe(self.node).blocked, blocked)

    def test_hold_survives_restart_and_is_shared_by_clients(self):
        self.node.storage_used_gb = 90
        self.policy.observe(self.node)
        self.node.storage_used_gb = 88
        restarted = StoragePressure(self.path)
        other = SimpleNamespace(**vars(self.node)); other.name = 'two'
        self.assertTrue(restarted.observe(other).blocked)
        other.storage_used_gb = 79
        self.assertFalse(restarted.observe(other).blocked)
        self.assertFalse(StoragePressure(self.path).observe(self.node).blocked)

    def test_unknown_samples_cannot_clear_a_hold(self):
        self.node.storage_used_gb = 95
        self.policy.observe(self.node)
        self.node.storage_source = None
        self.assertTrue(self.policy.observe(self.node).blocked)
        self.node.storage_source = 'quota'
        for used in (None, True, -1, float('nan'), float('inf'), 101):
            self.node.storage_used_gb = used
            self.assertTrue(self.policy.observe(self.node).blocked)

    def test_shared_storage_has_one_hold_and_other_storage_is_independent(self):
        self.node.storage_used_gb = 95
        self.policy.observe(self.node)
        self.node.storage_used_gb = 85
        self.assertTrue(self.policy.observe(self.node, {'storage_id': 'shared'}).blocked)
        self.assertFalse(self.policy.observe(self.node, {'storage_id': 'other'}).blocked)

    def test_pending_and_new_payload_are_included_before_admission(self):
        self.assertTrue(self.policy.download_allowed(self.node, required_gib=1, pending_gib=3))
        self.assertFalse(self.policy.download_allowed(self.node, required_gib=1, pending_gib=4))
        self.assertFalse(self.policy.observe(self.node).blocked)  # Projection does not invent actual usage.
        for invalid in (-1, None, float('inf'), True):
            self.assertFalse(self.policy.download_allowed(self.node, pending_gib=invalid))

    def test_missing_provider_telemetry_never_allows_new_payload(self):
        self.node.storage_source = None
        self.node.provider_sso = True
        self.assertFalse(self.policy.download_allowed(self.node))

    def test_corrupt_or_unwritable_state_blocks_downloads(self):
        self.path.write_text('not JSON')
        self.assertTrue(self.policy.observe(self.node).blocked)
        self.path.unlink()
        policy = StoragePressure(Path(self.temp.name)/'missing'/'pressure.json')
        self.node.storage_used_gb = 95
        self.assertTrue(policy.observe(self.node).blocked)
        self.node.storage_used_gb = 70
        self.assertTrue(policy.observe(self.node).blocked)

    def test_reclaim_target_accounts_for_buffer_and_strict_resume_gate(self):
        self.assertAlmostEqual(self.policy.reclaim_target(self.node), 19)
        self.node.storage_source = None
        self.assertIsNone(self.policy.reclaim_target(self.node))

    def test_high_pressure_blocks_normal_add_but_complete_reuse_still_has_space(self):
        self.node.storage_used_gb = 97
        self.node.free_gb = 1
        with patch.object(app, 'storage_pressure', self.policy), patch('storage_pressure.storage_pressure', self.policy):
            self.assertFalse(app.safe_add_torrent(self.node, self.content, 'TEST'))
            require_reuse_space(self.node)
            self.node.free_gb = .999
            with self.assertRaisesRegex(ValueError, 'temporary storage'):
                require_reuse_space(self.node)
        self.node.add.assert_not_called()

    def test_final_add_checks_shared_pending_and_retains_all_existing_torrents(self):
        peer = SimpleNamespace(get_all_torrents_info=Mock(return_value=[{'amount_left': 4*1024**3}]))
        config = {'storage_id': 'shared'}
        with patch.object(app, 'storage_pressure', self.policy):
            self.assertFalse(app.safe_add_torrent(self.node, self.content, 'TEST',
                node_config=config, active_nodes=[(self.node, config), (peer, config)]))
            self.node.add.assert_not_called()
            peer.get_all_torrents_info.return_value = [{'amount_left': 3*1024**3}]
            self.assertTrue(app.safe_add_torrent(self.node, self.content, 'TEST',
                node_config=config, active_nodes=[(self.node, config), (peer, config)]))
        self.node.add.assert_called_once()

    def test_incomplete_pending_inventory_and_failed_status_prevent_add(self):
        with patch.object(app, 'storage_pressure', self.policy):
            for rows in (None, {}, [{}], [{'amount_left': -1}], [{'amount_left': float('nan')}]):
                self.node.get_all_torrents_info.return_value = rows
                self.assertFalse(app.safe_add_torrent(self.node, self.content, 'TEST'))
            self.node.refresh_status.return_value = False
            self.assertFalse(app.safe_add_torrent(self.node, self.content, 'TEST'))
        self.node.add.assert_not_called()

    def test_preallocated_pending_is_not_subtracted_twice(self):
        self.node.preallocated_downloads_accounted_in_free_space = True
        self.node.get_all_torrents_info.return_value = None
        self.assertEqual(pending_downloads(self.node), 0)
        self.node.get_all_torrents_info.assert_not_called()

    def test_existing_file_seed_reserves_room_after_unfinished_downloads(self):
        self.node.free_gb = 3
        self.node.get_all_torrents_info.return_value = [{'amount_left': 3*1024**3}]
        with patch('storage_pressure.storage_pressure', self.policy):
            with self.assertRaisesRegex(ValueError, 'temporary storage'):
                require_reuse_space(self.node)
            self.node.get_all_torrents_info.return_value = None
            with self.assertRaisesRegex(ValueError, 'inventory unverified'):
                require_reuse_space(self.node)

    def test_warning_reduces_capacity_and_recovery_band_keeps_it_zero(self):
        self.node.quota_gb = 100; self.node.pending_gb = 0
        with patch.object(app, 'storage_pressure', self.policy):
            self.node.storage_used_gb = 84; self.node.free_gb = 14
            normal, _ = app.get_node_dynamic_cap(self.node, 'HYBRID')
            self.node.storage_used_gb = 85; self.node.free_gb = 13
            warning, _ = app.get_node_dynamic_cap(self.node, 'HYBRID')
            self.assertEqual(warning, normal//2)
            for used in (90, 95, 85, 80):
                self.node.storage_used_gb = used
                self.assertEqual(app.get_node_dynamic_cap(self.node, 'HYBRID')[0], 0)
            self.node.storage_used_gb = 79
            self.assertGreater(app.get_node_dynamic_cap(self.node, 'HYBRID')[0], 0)
            self.node.refresh_status.return_value = False
            self.assertEqual(app.get_node_dynamic_cap(self.node, 'HYBRID')[0], 0)

    def test_cleaner_requests_recovery_at_85_and_critical_95_without_enabling_itself(self):
        self.node.allow_space_reclaim = True
        cleaner = app.NodeCleaner(self.node, {'enable': True}, {'enable': True})
        cleaner.smart_reclaim_process = Mock(return_value=False)
        cleaner._clean_normal = Mock(return_value={})
        with patch.object(app, 'storage_pressure', self.policy), patch.object(app, 'stop_event', threading.Event()):
            cleaner.process()
            args, kwargs = cleaner.smart_reclaim_process.call_args
            self.assertAlmostEqual(args[0], 16.5)
            self.assertFalse(kwargs['is_emergency'])
            self.node.storage_used_gb = 95
            cleaner.process()
            self.assertTrue(cleaner.smart_reclaim_process.call_args.kwargs['is_emergency'])
            cleaner._clean_normal.assert_not_called()
            cleaner.smart_reclaim_process.reset_mock()
            cleaner.node_enable = False
            cleaner.process()
            cleaner.smart_reclaim_process.assert_not_called()

    def test_reclaim_measures_real_space_after_keep_files_removal_and_stops_at_target(self):
        self.node.storage_used_gb = 95; self.node.free_gb = 3
        self.node.allow_space_reclaim = True
        self.policy.observe(self.node)
        now = time.time()
        self.node.get_all_torrents_info.return_value = [
            {'hash': ch*40, 'progress': 1, 'amount_left': 0, 'size_bytes': 2*1024**3,
             'ratio': 2, 'added_on': now-7200, 'ts_finished': now-7200, 'up_speed': 0, 'leechers': 0}
            for ch in 'abc']
        def refresh():
            if self.node.refresh_status.call_count >= 3:
                self.node.storage_used_gb = 77; self.node.free_gb = 21
            return True
        self.node.refresh_status.side_effect = refresh
        cleaner = app.NodeCleaner(self.node, {'enable': True}, {'enable': True})
        cleaner._hard_purge_sequence = Mock(return_value=True)
        with patch.object(app, 'storage_pressure', self.policy), patch.object(app, 'stop_event', threading.Event()), \
                patch.object(app, 'CleanerDenyFilter') as denied:
            denied.return_value.__enter__.return_value.reason.return_value = None
            self.assertTrue(cleaner.smart_reclaim_process(14, is_emergency=True))
        self.assertEqual(cleaner._hard_purge_sequence.call_count, 2)
        self.assertFalse(self.policy.observe(self.node).blocked)


class MaintenancePressureTests(unittest.IsolatedAsyncioTestCase):
    setUp = maintenance.NodeMaintenanceTests.setUp
    run_node = maintenance.NodeMaintenanceTests.run_node

    async def test_opted_in_sweeper_cannot_restart_downloads_while_storage_is_held(self):
        self.node.storage_source = 'quota'
        self.node.storage_used_gb = 95; self.node.storage_total_gb = 100
        self.node._sweeper_force_start = Mock()
        with patch('node_maintenance.storage_pressure', StoragePressure()):
            self.assertTrue(await self.run_node({'allow_sweeper_auto_resume': True}))
        self.node._sweeper_force_start.assert_not_called()


class CrossSeedPressureTests(CrossSeedFixture, unittest.TestCase):
    def test_97_percent_allows_verified_existing_files_only_as_paused_recheck(self):
        self.node.storage_source = 'quota'
        self.node.storage_used_gb = 97
        self.node.storage_total_gb = 100
        self.node.free_gb = 1
        with patch('storage_pressure.storage_pressure', StoragePressure()):
            output = self.execute()
        self.assertIn('PAUSED_ADD_RECHECK_REQUESTED', output)
        self.assertTrue(self.node.add.call_args.kwargs['paused'])
        self.assertFalse(self.node.add.call_args.kwargs['skip_checking'])
        self.node.resume_torrent.assert_not_called()

    def test_insufficient_temporary_space_never_adds_rechecks_or_resumes(self):
        self.node.free_gb = 0
        self.execute()
        self.node.add.assert_not_called()
        self.node.resume_torrent.assert_not_called()
        self.assertFalse(any(call.args[0] == 'POST' for call in self.node._execute_request.call_args_list))


class UploadPressureTests(unittest.IsolatedAsyncioTestCase):
    setUp = cycle.SingleCycleTests.setUp
    prepare = cycle.SingleCycleTests.prepare
    job = cycle.SingleCycleTests.job
    run_round = cycle.SingleCycleTests.run_round

    async def test_storage_failure_before_publication_keeps_job_prepared(self):
        self.prepare()
        self.client.check_reuse_space = Mock(side_effect=ValueError('Storage status verification failed'))
        result = await self.run_round()
        self.assertEqual(result[0]['state'], 'prepared')
        self.site.submit.assert_not_awaited()
        self.assertEqual(self.client.calls, dict(add=0, recheck=0, resume=0))

    async def test_storage_failure_before_add_preserves_verified_job_and_no_uncertain_mutation(self):
        self.prepare()
        self.client.check_reuse_space = Mock(side_effect=[None, None, ValueError('Storage status verification failed')])
        result = await self.run_round()
        self.assertEqual(result[0]['state'], 'verified')
        self.site.submit.assert_awaited_once()
        self.assertEqual(self.client.calls, dict(add=0, recheck=0, resume=0))

    async def test_storage_failure_before_resume_keeps_completed_target_stopped(self):
        self.prepare()
        self.client.check_reuse_space = Mock(side_effect=[None, None, None,
            ValueError('Insufficient temporary storage space for existing-file seed')])
        result = await self.run_round()
        self.assertEqual(result[0]['state'], 'rechecking')
        self.assertEqual(self.client.calls, dict(add=1, recheck=1, resume=0))
        self.assertFalse(self.client.started)

    async def test_space_lost_during_web_checks_blocks_post_and_keeps_prepared(self):
        self.prepare()
        self.client.check_reuse_space = Mock(side_effect=[None, ValueError('Storage status verification failed')])
        result = await self.run_round()
        self.assertEqual(result[0]['state'], 'prepared')
        self.site.fill.assert_awaited_once()
        self.site.submit.assert_not_awaited()
        self.assertEqual(self.client.calls, dict(add=0, recheck=0, resume=0))


if __name__ == '__main__':
    unittest.main()
