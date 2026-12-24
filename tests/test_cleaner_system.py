import asyncio
import contextlib
import io
import json
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock, patch

import main as app
from auto_upload import UploadBlocked
from cleaner_obligations import parse_snapshot, sync_site
from torrent_store import MappingStore, stamp, utcnow
from torrent_metainfo import bencode, _extract_torrent_info_hash

A = 'a' * 40
B = 'b' * 40
ORIGIN = 'https://bearbit.org'
AUTH = '<a href="/logout.php">Logout</a>'
HR_EMPTY = AUTH + '<table class="t"><tr><td class="empty">Empty</td></tr></table>'
QUEST_EMPTY = AUTH + '<ul class="bbx-qlist"></ul>'


class CleanerSwitchTests(unittest.TestCase):
    def setUp(self):
        now = time.time()
        self.row = {'hash': A, 'progress': 1, 'amount_left': 0, 'size_bytes': 2*1024**3,
                    'ratio': 1, 'added_on': now-7200, 'ts_finished': now-7200, 'up_speed': 0, 'leechers': 0}
        self.node = SimpleNamespace(name='fake', allow_space_reclaim=True, free_gb=0,
            refresh_status=Mock(return_value=True), get_all_torrents_info=Mock(return_value=[self.row]))
        self.output = io.StringIO()
        self.capture = contextlib.redirect_stdout(self.output); self.capture.__enter__()
        self.addCleanup(self.capture.__exit__, None, None, None)
        self.stop = patch.object(app, 'stop_event', SimpleNamespace(is_set=lambda: False)); self.stop.start()
        self.addCleanup(self.stop.stop)

    def cleaner(self, node=True, master=True):
        c = app.NodeCleaner(self.node, {'enable': node}, {'enable': master})
        c.check_torrent_permission = Mock(return_value='NORMAL')
        c._hard_purge_sequence = Mock(return_value=False)
        return c

    def test_every_disabled_switch_blocks_normal_and_emergency_reclaim(self):
        for node, master in [(False, True), (True, False), (False, False)]:
            for emergency in [False, True]:
                c = self.cleaner(node, master)
                self.assertFalse(c.smart_reclaim_process(10, emergency))
                c._hard_purge_sequence.assert_not_called()
        self.node.refresh_status.assert_not_called()
        self.node.get_all_torrents_info.assert_not_called()

    def test_allow_reclaim_is_separate_explicit_opt_in(self):
        self.node.allow_space_reclaim = False
        c = self.cleaner(); self.assertFalse(c.smart_reclaim_process(10, True))
        self.node.refresh_status.assert_not_called()

    def test_emergency_already_has_enough_space_does_not_scan(self):
        self.node.free_gb = 30
        self.assertTrue(self.cleaner().smart_reclaim_process(10, True))
        self.node.get_all_torrents_info.assert_not_called()

    def test_reclaim_stops_after_confirmed_target_reached(self):
        self.node.get_all_torrents_info.return_value = [self.row, {**self.row, 'hash': B}]
        def refresh():
            if self.node.refresh_status.call_count > 1: self.node.free_gb = 20
            return True
        self.node.refresh_status.side_effect = refresh
        c = self.cleaner(); c._hard_purge_sequence.return_value = True
        self.assertTrue(c.smart_reclaim_process(10, True))
        c._hard_purge_sequence.assert_called_once()

    def test_shutdown_stops_before_any_remote_action(self):
        with patch.object(app, 'stop_event', SimpleNamespace(is_set=lambda: True)):
            self.assertFalse(self.cleaner().smart_reclaim_process(10, True))
        self.node.refresh_status.assert_not_called()

    def test_final_purge_gate_also_honors_disabled_switch(self):
        c = app.NodeCleaner(self.node, {'enable': False}, {'enable': True})
        c._check_purge_authorization = Mock()
        self.assertFalse(c._hard_purge_sequence(A))
        c._check_purge_authorization.assert_not_called()

    def test_expired_evidence_during_file_scan_prevents_any_mutation(self):
        c=app.NodeCleaner(self.node,{'enable':True},{'enable':True})
        c._check_purge_authorization=Mock(side_effect=[(True,'ok',{},['BEARBIT']),(False,'stale',{},[])])
        c._can_delete_data=Mock(return_value=True)
        self.node.reannounce_torrent=Mock(); self.node.stop_torrent=Mock()
        self.assertFalse(c._hard_purge_sequence(A))
        self.node.reannounce_torrent.assert_not_called(); self.node.stop_torrent.assert_not_called()

    def test_new_obligation_after_stop_prevents_delete(self):
        c=app.NodeCleaner(self.node,{'enable':True},{'enable':True})
        c._check_purge_authorization=Mock(side_effect=[(True,'ok',{},['BEARBIT']),(True,'ok',{},['BEARBIT']),(False,'required',{},[])])
        c._can_delete_data=Mock(return_value=True)
        self.node.reannounce_torrent=Mock(); self.node.stop_torrent=Mock(return_value=True); self.node.delete_torrent=Mock()
        self.assertFalse(c._hard_purge_sequence(A))
        self.node.delete_torrent.assert_not_called()

    def test_active_old_torrent_is_not_removed_by_legacy_expiry(self):
        self.assertFalse(self.cleaner()._should_remove(2,721,100000,1))


class QbitSweeperTests(unittest.TestCase):
    def run_sweep(self, torrents, post_responses=None):
        node = object.__new__(app.QbitNode)
        node.name = 'fake'
        node.url = 'https://client.example'
        responses = [SimpleNamespace(status_code=200, json=lambda: torrents)]
        responses.extend(post_responses or [SimpleNamespace(status_code=200, text='')])
        node._execute_request = Mock(side_effect=responses)
        app.QbitNode._sweeper_force_start(node)
        return node

    def test_provider_stopped_states_are_resumed_and_cross_seed_exempt(self):
        # Regression 2026-12: OnlyOne's qBittorrent reports stoppedUP/stoppedDL
        # (not pausedUP/pausedDL); the old filter resumed nothing. Cross-seed
        # tagged torrents stay exempt, active torrents stay untouched.
        torrents = [
            {'hash': A, 'state': 'stoppedUP', 'tags': '', 'category': ''},
            {'hash': B, 'state': 'stoppedDL', 'tags': '', 'category': ''},
            {'hash': 'c' * 40, 'state': 'pausedUP', 'tags': '', 'category': ''},
            {'hash': 'd' * 40, 'state': 'uploading', 'tags': '', 'category': ''},
            {'hash': 'e' * 40, 'state': 'stoppedUP', 'tags': 'cross-seed', 'category': ''},
        ]
        node = self.run_sweep(torrents)
        self.assertEqual(node._execute_request.call_count, 2)
        resume = node._execute_request.call_args_list[1]
        # qBittorrent 5 serves /start; /resume is only the legacy fallback.
        self.assertTrue(resume.args[1].endswith('/start'))
        self.assertEqual(sorted(resume.kwargs['data']['hashes'].split('|')),
                         sorted([A, B, 'c' * 40]))

    def test_sweeper_falls_back_to_legacy_resume_on_explicit_404(self):
        # Regression 2026-12: OnlyOne's qBittorrent v5.2.4 answers 404 for
        # /resume; the sweeper must fall back instead of resuming nothing.
        torrents = [{'hash': A, 'state': 'stoppedUP', 'tags': '', 'category': ''}]
        node = self.run_sweep(torrents, post_responses=[
            SimpleNamespace(status_code=404, text='Endpoint does not exist'),
            SimpleNamespace(status_code=200, text='')])
        self.assertEqual(node._execute_request.call_count, 3)
        legacy = node._execute_request.call_args_list[2]
        self.assertTrue(legacy.args[1].endswith('/resume'))

    def test_sweeper_does_not_retry_after_non_404_failure(self):
        torrents = [{'hash': A, 'state': 'stoppedUP', 'tags': '', 'category': ''}]
        node = self.run_sweep(torrents, post_responses=[
            SimpleNamespace(status_code=500, text='boom')])
        self.assertEqual(node._execute_request.call_count, 2)

    def test_sweeper_sends_no_resume_when_nothing_matches(self):
        node = self.run_sweep([
            {'hash': A, 'state': 'uploading', 'tags': '', 'category': ''},
            {'hash': B, 'state': 'stoppedUP', 'tags': 'Cross_Seed', 'category': ''},
        ])
        self.assertEqual(node._execute_request.call_count, 1)


class QbitStopTests(unittest.TestCase):
    def run_purge(self, state):
        node=object.__new__(app.QbitNode)
        node.name='fake'
        node.reannounce_torrent=Mock(return_value=True)
        node.stop_torrent=Mock(return_value=True)
        node.delete_torrent=Mock(return_value=True)
        cleaner=app.NodeCleaner(node,{'enable':True},{'enable':True})
        cleaner._check_purge_authorization=Mock(return_value=(True,'verified',{'state':state},['BEARBIT']))
        cleaner._can_delete_data=Mock(return_value=True)
        cleaner._update_db_status=Mock()
        with patch.object(app,'stop_event',SimpleNamespace(is_set=lambda:False)),contextlib.redirect_stdout(io.StringIO()):
            result=cleaner._hard_purge_sequence(A)
        return result,node

    def test_stop_ack_without_observed_stopped_state_never_deletes(self):
        result,node=self.run_purge('uploading')
        self.assertFalse(result)
        node.delete_torrent.assert_not_called()

    def test_confirmed_stopped_state_allows_final_deletion(self):
        for state in ('pausedUP','stoppedUP'):
            result,node=self.run_purge(state)
            self.assertTrue(result)
            node.delete_torrent.assert_called_once_with(A,delete_files=True)

    def test_current_endpoint_and_no_content_success(self):
        node=SimpleNamespace(name='fake',url='https://client.example',_execute_request=Mock(return_value=SimpleNamespace(status_code=204)))
        self.assertTrue(app.QbitNode.stop_torrent(node,A))
        self.assertTrue(node._execute_request.call_args.args[1].endswith('/stop'))
        self.assertTrue(node._execute_request.call_args.kwargs['verify'])

    def test_legacy_fallback_only_after_explicit_404(self):
        node=SimpleNamespace(name='fake',url='https://client.example',_execute_request=Mock(side_effect=[SimpleNamespace(status_code=404),SimpleNamespace(status_code=200)]))
        self.assertTrue(app.QbitNode.stop_torrent(node,A))
        self.assertTrue(node._execute_request.call_args.args[1].endswith('/pause'))
        for status in [None,401,403,500]:
            node._execute_request=Mock(return_value=None if status is None else SimpleNamespace(status_code=status))
            self.assertFalse(app.QbitNode.stop_torrent(node,A))
            self.assertEqual(node._execute_request.call_count,1)


class StoreFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.store = MappingStore(Path(tmp.name) / 'mapping.json'); self.store.initialize()

    def observe(self, hr=(), quest=()):
        for kind, ids in [('hr', hr), ('quest_seed', quest)]:
            self.store.record_required_snapshot('BEARBIT', kind, ids)
            self.store.finalize_required_snapshot('BEARBIT', kind)


class ObligationProofTests(StoreFixture):
    def test_complete_empty_pages_prove_absence_without_listing_guess(self):
        self.observe()
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'NORMAL')
        self.assertEqual(self.store.read()['site_records'], {})

    def test_unresolved_required_listing_blocks_the_entire_site(self):
        self.observe(hr=['1'])
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'UNKNOWN')
        self.store.bind_obligation_listing('BEARBIT', '1', B)
        self.assertTrue(self.store.finalize_required_snapshot('BEARBIT', 'hr'))
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'NORMAL')
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'PROTECTED')

    def test_stale_or_failed_snapshot_never_clears(self):
        self.observe()
        self.store.record_failure('BEARBIT', 'hr')
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'UNKNOWN')
        self.observe()
        def expire(data): data['site_sync']['BEARBIT']['hr']['expires_at'] = stamp(utcnow()-timedelta(seconds=1))
        self.store.update(expire)
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'UNKNOWN')

    def test_other_sites_still_require_their_own_proof(self):
        self.observe()
        self.assertEqual(self.store.protection_status(A, ['BEARBIT', 'DEDBIT']), 'UNKNOWN')

    def test_manual_hold_survives_complete_empty_snapshots(self):
        self.observe(hr=['1']); self.store.bind_obligation_listing('BEARBIT', '1', A)
        self.store.set_manual_hold('BEARBIT', '1', True)
        self.observe()
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'PROTECTED')

    def test_conflicting_bound_hash_never_changes(self):
        self.observe(hr=['1']); self.store.bind_obligation_listing('BEARBIT', '1', A)
        with self.assertRaises(ValueError): self.store.bind_obligation_listing('BEARBIT', '1', B)
        self.assertEqual(self.store.read()['site_records']['BEARBIT:1']['infohash'], A)

    def test_legacy_verified_full_parser_also_produces_hash_proof(self):
        self.store.record_observation('BEARBIT', 'hr', [])
        self.store.record_observation('BEARBIT', 'quest_seed', [])
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'NORMAL')

    def test_hash_snapshot_schema_rejects_invalid_hash(self):
        self.observe()
        def mutate(data): data['site_sync']['BEARBIT']['hr']['required_hashes'] = ['invalid']
        with self.assertRaises(ValueError): self.store.update(mutate)

    def test_explicit_site_policy_does_not_forge_obligation_evidence(self):
        self.assertEqual(self.store.protection_status(A,['DEDBIT'],policy_sites=['DEDBIT']),'NORMAL')
        self.assertEqual(self.store.read()['site_sync'],{})
        self.assertEqual(self.store.protection_status(A,['DEDBIT']),'UNKNOWN')

    def test_site_policy_does_not_override_required_or_manual_hold(self):
        self.store.record_required_snapshot('DEDBIT','hr',['1'])
        self.store.bind_obligation_listing('DEDBIT','1',A)
        self.assertEqual(self.store.protection_status(A,['DEDBIT'],policy_sites=['DEDBIT']),'PROTECTED')
        self.store.record_required_snapshot('DEDBIT','hr',[])
        self.store.set_manual_hold('DEDBIT','1',True)
        self.assertEqual(self.store.protection_status(A,['DEDBIT'],policy_sites=['DEDBIT']),'PROTECTED')

    def test_policy_never_waives_a_second_sites_obligations(self):
        self.assertEqual(self.store.protection_status(A,['DEDBIT','BEARBIT'],policy_sites=['DEDBIT','BEARBIT']),'UNKNOWN')


class ListingReconciliationTests(StoreFixture):
    def add(self, digest=A, verified=True, site='DEDBIT', tid='1', url=None):
        listing = {'site_key':site, 'torrent_id':tid, 'verified':verified,
                   'details_url':url or 'https://www.dedbit.com/details.php?id='+tid}
        self.store.update(lambda d:d['torrents'].append({'client_info':{'hash':digest},'site_listings':[listing]}))

    def test_verified_listing_repairs_binding_but_does_not_clear_obligations(self):
        self.add(); result = self.store.reconcile_verified_listings()
        self.assertEqual(result['created'], 1)
        self.assertEqual(self.store.read()['site_records']['DEDBIT:1']['infohash'], A)
        self.assertEqual(self.store.protection_status(A, ['DEDBIT']), 'UNKNOWN')
        self.assertEqual(self.store.reconcile_verified_listings()['created'], 0)

    def test_unverified_or_wrong_origin_listing_is_not_adopted(self):
        self.add(verified=False); self.add(B, url='https://other.example/details.php?id=1')
        self.assertEqual(self.store.reconcile_verified_listings()['created'], 0)

    def test_ambiguous_identity_is_not_bound_to_first_seen_hash(self):
        self.add(); self.add(B)
        self.assertEqual(self.store.reconcile_verified_listings()['conflicts'], 1)
        self.assertEqual(self.store.read()['site_records'], {})

    def test_existing_protection_is_preserved_when_hash_is_bound(self):
        self.add(site='BEARBIT',url=ORIGIN+'/details.php?id=1')
        self.store.record_required_snapshot('BEARBIT', 'hr', ['1'])
        self.store.set_manual_hold('BEARBIT', '1', True)
        self.assertEqual(self.store.reconcile_verified_listings()['bound'], 1)
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'PROTECTED')


class ObligationParserTests(unittest.TestCase):
    def test_empty_and_vip_pages(self):
        self.assertEqual(parse_snapshot('BEARBIT','hr',HR_EMPTY,ORIGIN+'/myhr.php')[0],set())
        with self.assertRaises(UploadBlocked):
            parse_snapshot('BEARBIT','hr',AUTH+'<div class="vipbox">VIP</div>',ORIGIN+'/myhr.php')
        self.assertEqual(parse_snapshot('BEARBIT','quest_seed',QUEST_EMPTY,ORIGIN+'/mybonus.php')[0],set())

    def test_unrecognized_or_logged_out_pages_are_not_empty_proof(self):
        for html in ['<h1>404</h1>', AUTH+'<h1>H&R</h1>', '<table class="t"><td class="empty">Empty</td></table>']:
            with self.assertRaises(UploadBlocked): parse_snapshot('BEARBIT','hr',html,ORIGIN+'/myhr.php')

    def test_seed_quest_finished_chip_is_clear_but_unknown_chip_is_required(self):
        html = AUTH+'<ul class="bbx-qlist"><li><a href="details.php?id=1">one</a><span class="bbx-chip">ครบแล้ว</span></li><li><a href="details.php?id=2">two</a></li></ul>'
        self.assertEqual(parse_snapshot('BEARBIT','quest_seed',html,ORIGIN+'/mybonus.php')[0],{'2'})

    def test_pagination_is_collected_and_external_origins_rejected(self):
        html = HR_EMPTY+'<a href="myhr.php?page=2">2</a>'
        self.assertEqual(parse_snapshot('BEARBIT','hr',html,ORIGIN+'/myhr.php')[1],{ORIGIN+'/myhr.php?page=2'})
        with self.assertRaises(UploadBlocked): parse_snapshot('BEARBIT','hr',HR_EMPTY,ORIGIN+'/index.php')
        with self.assertRaises(UploadBlocked): parse_snapshot('BEARBIT','hr',HR_EMPTY+'<a href="https://other.example/myhr.php?page=2">2</a>',ORIGIN+'/myhr.php')


class LiveGuardTests(StoreFixture):
    def guard(self, host, snapshot=True):
        self.store.update(lambda d:d['torrents'].append({'client_info':{'hash':A}}))
        if snapshot: self.observe()
        node = SimpleNamespace(name='fake')
        cleaner = app.NodeCleaner(node, {'enable':True}, {'enable':True})
        def request(endpoint, params):
            if endpoint.endswith('/info'): return [{'hash':A,'progress':1,'amount_left':0}], 'OK'
            return [{'url':'https://'+host+'/announce.php?passkey=do-not-log'}], 'OK'
        cleaner._purge_qbit_get_json = request
        return cleaner

    def test_bearbit_cc_can_pass_only_after_complete_fresh_evidence(self):
        c = self.guard('files.bit-sv.cc')
        with patch.object(app,'CLIENTS',SimpleNamespace(adapter_for=lambda n:SimpleNamespace(client_type='qbit',purge_reader=None))), patch.object(app,'MAPPING_FILE',str(self.store.path)), patch.object(app,'_mapping_store',lambda:self.store):
            self.assertTrue(c._check_purge_authorization(A)[0])
            self.store.record_failure('BEARBIT','hr')
            self.assertFalse(c._check_purge_authorization(A)[0])

    def test_host_suffix_is_not_equivalent_to_an_exact_verified_alias(self):
        c = self.guard('other.files.bit-sv.cc')
        with patch.object(app,'CLIENTS',SimpleNamespace(adapter_for=lambda n:SimpleNamespace(client_type='qbit',purge_reader=None))),patch.object(app,'_mapping_store',lambda:self.store):
            self.assertFalse(c._check_purge_authorization(A)[0])

    def test_dedbit_policy_checks_fresh_age_ratio_and_activity_even_for_emergency_candidates(self):
        c=self.guard('tracker.cab',snapshot=False)
        c.clean_settings.update(min_ratio=1.5,min_time=720,max_time=1440)
        c.global_cfg['site_obligations']={'DEDBIT':'cleaner_policy'}
        original=c._purge_qbit_get_json
        metadata={'ratio':2,'completion_on':time.time()-13*3600,'upspeed':0,'num_leechs':0}
        def request(endpoint,params):
            rows,error=original(endpoint,params)
            if endpoint.endswith('/info'): rows=[{**r,**metadata} for r in rows]
            return rows,error
        c._purge_qbit_get_json=request
        with patch.object(app,'CLIENTS',SimpleNamespace(adapter_for=lambda n:SimpleNamespace(client_type='qbit',purge_reader=None))),patch.object(app,'MAPPING_FILE',str(self.store.path)),patch.object(app,'_mapping_store',lambda:self.store):
            self.assertTrue(c._check_purge_authorization(A)[0])
            metadata['completion_on']=time.time()-2*3600
            self.assertFalse(c._check_purge_authorization(A)[0])
            metadata['completion_on']=time.time()-13*3600; metadata['ratio']=1
            self.assertFalse(c._check_purge_authorization(A)[0])
            metadata['ratio']=2; metadata['upspeed']=100000
            self.assertFalse(c._check_purge_authorization(A)[0])
            metadata['upspeed']=0; metadata['completion_on']=0
            self.assertFalse(c._check_purge_authorization(A)[0])


class SnapshotSyncTests(unittest.IsolatedAsyncioTestCase):
    setUp = StoreFixture.setUp

    def application(self):
        async def call(method, *args): return getattr(self.store, method)(*args)
        return SimpleNamespace(_mapping_store=lambda:self.store, _store_call=call)

    async def test_every_pagination_page_is_read_before_clear_is_recorded(self):
        self.store.record_required_snapshot('BEARBIT','hr',['1','2'])
        self.store.bind_obligation_listing('BEARBIT','1',A)
        self.store.bind_obligation_listing('BEARBIT','2',B)
        first = AUTH+'<table class="t"><tr><td><a href="details.php?id=1">one</a></td></tr></table><a href="myhr.php?page=2">Next</a>'
        second = AUTH+'<table class="t"><tr><td><a href="details.php?id=2">two</a></td></tr></table>'
        pages = {ORIGIN+'/myhr.php':first,ORIGIN+'/myhr.php?page=2':second,ORIGIN+'/mybonus.php':QUEST_EMPTY}
        async def open_page(url): return pages[url],url
        adapter=SimpleNamespace(site='BEARBIT',origin=ORIGIN,open=AsyncMock(side_effect=open_page),download_listing=AsyncMock())
        with contextlib.redirect_stdout(io.StringIO()): result=await sync_site(self.application(),adapter)
        self.assertEqual(result['hr']['pages'],2)
        self.assertEqual(self.store.protection_status(A,['BEARBIT']),'PROTECTED')
        self.assertEqual(self.store.protection_status('c'*40,['BEARBIT']),'NORMAL')
        adapter.download_listing.assert_not_called()

    async def test_failed_second_page_does_not_clear_previous_required_tasks(self):
        self.store.record_required_snapshot('BEARBIT','hr',['1'])
        self.store.bind_obligation_listing('BEARBIT','1',A)
        async def open_page(url):
            if 'page=2' in url: raise TimeoutError()
            if '/mybonus.php' in url: return QUEST_EMPTY,url
            return HR_EMPTY+'<a href="myhr.php?page=2">Next</a>',url
        adapter=SimpleNamespace(site='BEARBIT',origin=ORIGIN,open=open_page)
        with contextlib.redirect_stdout(io.StringIO()): result=await sync_site(self.application(),adapter)
        self.assertEqual(result['hr']['status'],'failed')
        self.assertEqual(self.store.protection_status(A,['BEARBIT']),'PROTECTED')

    async def test_unresolved_metainfo_retains_protection(self):
        async def open_page(url):
            if '/mybonus.php' in url: return QUEST_EMPTY,url
            return AUTH+'<table class="t"><tr><td><a href="details.php?id=1">one</a></td></tr></table>',url
        adapter=SimpleNamespace(site='BEARBIT',origin=ORIGIN,open=open_page,download_listing=AsyncMock(side_effect=TimeoutError()))
        with contextlib.redirect_stdout(io.StringIO()): result=await sync_site(self.application(),adapter)
        self.assertEqual(result['hr']['status'],'failed')
        self.assertEqual(self.store.protection_status(A,['BEARBIT']),'UNKNOWN')

    async def test_quest_does_not_release_an_id_required_on_another_page_or_in_an_ambiguous_chip(self):
        self.store.record_required_snapshot('BEARBIT', 'hr', [])
        self.store.finalize_required_snapshot('BEARBIT', 'hr')
        self.store.save_site_view('BEARBIT', {'1': {'hash': A}, '2': {'hash': B}})
        first = AUTH + ('<ul class="bbx-qlist">'
            '<li><a href="details.php?id=1">one</a><span class="bbx-chip">ครบแล้ว</span></li>'
            '<li><a href="details.php?id=2">two</a><span class="bbx-chip">ยังไม่ครบแล้ว</span></li>'
            '</ul><a href="?page=2" rel="next">Next</a>')
        second = AUTH + ('<ul class="bbx-qlist">'
            '<li><a href="details.php?id=1">one</a><span class="bbx-chip">พัก</span></li>'
            '<li><a href="details.php?id=3">three</a><span class="bbx-chip">ครบแล้ว <b>✔</b></span></li></ul>')
        adapter = SimpleNamespace(site='BEARBIT', origin=ORIGIN, open=AsyncMock(
            side_effect=lambda url: (second if '?page=2' in url else first, url)),
            download_listing=AsyncMock())
        result = await sync_site(self.application(), adapter, kinds=('quest_seed',))
        self.assertEqual(result['quest_seed']['required'], 2)
        self.assertEqual(result['quest_seed']['completed'], 1)
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'PROTECTED')
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'PROTECTED')
        adapter.download_listing.assert_not_awaited()

    async def test_quest_wrong_pagination_identity_keeps_previous_required_tasks(self):
        self.store.record_required_snapshot('BEARBIT', 'quest_seed', ['1'])
        self.store.bind_obligation_listing('BEARBIT', '1', A)
        first = QUEST_EMPTY + '<a href="?page=2">Next</a>'
        adapter = SimpleNamespace(site='BEARBIT', origin=ORIGIN,
            open=AsyncMock(return_value=(first, ORIGIN + '/mybonus.php')))
        result = await sync_site(self.application(), adapter, kinds=('quest_seed',))
        self.assertEqual(result['quest_seed']['status'], 'failed')
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'PROTECTED')

    async def test_quest_hash_failure_keeps_other_verified_bindings_and_blocks_removal(self):
        self.store.record_required_snapshot('BEARBIT', 'hr', [])
        self.store.finalize_required_snapshot('BEARBIT', 'hr')
        self.store.save_site_view('BEARBIT', {'3': {'hash': A}})
        html = AUTH + '<ul class="bbx-qlist">' + ''.join(
            f'<li><a href="details.php?id={tid}">item</a></li>' for tid in (1, 2)) + '</ul>'
        content = bencode({b'info': {b'name': b'file', b'length': 1, b'piece length': 1, b'pieces': b'x'*20}})
        adapter = SimpleNamespace(site='BEARBIT', origin=ORIGIN,
            open=AsyncMock(return_value=(html, ORIGIN + '/mybonus.php')),
            download_listing=AsyncMock(side_effect=[TimeoutError(), content]))
        result = await sync_site(self.application(), adapter, kinds=('quest_seed',))
        self.assertEqual(result['quest_seed']['status'], 'unresolved_hashes')
        self.assertEqual(result['quest_seed']['unresolved'], 1)
        self.assertEqual(self.store.read()['site_records']['BEARBIT:2']['infohash'], _extract_torrent_info_hash(content))
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'UNKNOWN')

    async def test_quest_stats_reuses_fresh_cleaner_snapshot_without_opening_browser(self):
        self.store.record_required_snapshot('BEARBIT', 'quest_seed', ['1'], 900, None, ['2'])
        self.store.bind_obligation_listing('BEARBIT', '1', A)
        self.store.finalize_required_snapshot('BEARBIT', 'quest_seed')
        notify = AsyncMock()
        with patch.object(app, '_mapping_store', return_value=self.store), \
                patch.object(app, 'send_notify', notify), patch('upload_sites.BrowserSite') as browser:
            await app.sync_seed_quest_with_web('BEARBIT', None, ORIGIN, None)
        browser.assert_not_called()
        self.assertIn('ยังต้อง seed 1 งาน', notify.await_args.args[0])
        self.assertIn('ครบแล้วตามหน้าเว็บ 1 งาน', notify.await_args.args[0])

    async def test_quest_with_known_hashes_finalizes_in_one_write_and_distinguishes_absence(self):
        self.store.record_required_snapshot('BEARBIT', 'hr', [])
        self.store.finalize_required_snapshot('BEARBIT', 'hr')
        self.store.record_required_snapshot('BEARBIT', 'quest_seed', ['1', '2', '3'])
        self.store.bind_obligation_listings('BEARBIT', {'1': A, '2': B, '3': 'c'*40})
        self.store.save_site_view('BEARBIT', {
            '2': {'status': 'PROTECTED', 'seed_quest': True},
            '3': {'status': 'PROTECTED', 'seed_quest': True},
        })
        html = AUTH + ('<ul class="bbx-qlist"><li><a href="details.php?id=1">one</a></li>'
                       '<li><a href="details.php?id=2">two</a><span class="bbx-chip">ครบแล้ว ✔</span></li></ul>')
        adapter = SimpleNamespace(site='BEARBIT', origin=ORIGIN,
            open=AsyncMock(return_value=(html, ORIGIN + '/mybonus.php')), download_listing=AsyncMock())
        application = self.application()
        application._store_call = AsyncMock(wraps=application._store_call)
        application._mapping_store = Mock(side_effect=AssertionError('Unexpected separate mapping read'))
        result = await sync_site(application, adapter, kinds=('quest_seed',))
        self.assertEqual(result['quest_seed']['status'], 'ok')
        self.assertEqual(result['quest_seed']['attempts'], 0)
        self.assertEqual([call.args[0] for call in application._store_call.await_args_list],
                         ['record_failure', 'record_required_snapshot'])
        adapter.download_listing.assert_not_awaited()
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'PROTECTED')
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'NORMAL')
        records = self.store.read()['site_records']
        self.assertEqual(records['BEARBIT:2']['legacy_state']['seed_state'], 'completed')
        self.assertEqual(records['BEARBIT:3']['legacy_state']['seed_state'], 'not_listed')
        self.assertEqual(records['BEARBIT:3']['legacy_state']['status'], 'NORMAL')
        self.assertNotIn('seed_quest_completed_at', records['BEARBIT:3']['legacy_state'])

    async def test_quest_missing_hash_cursor_moves_past_timeouts_across_rounds(self):
        html = AUTH + '<ul class="bbx-qlist">' + ''.join(
            f'<li><a href="details.php?id={tid}">item</a></li>' for tid in (1, 2, 3)) + '</ul>'
        content = bencode({b'info': {b'name': b'file', b'length': 1, b'piece length': 1, b'pieces': b'x'*20}})
        adapter = SimpleNamespace(site='BEARBIT', origin=ORIGIN,
            open=AsyncMock(return_value=(html, ORIGIN + '/mybonus.php')),
            download_listing=AsyncMock(side_effect=[TimeoutError(), content, TimeoutError(), content]))
        for expected_remaining in (3, 2, 2, 1):
            result = await sync_site(self.application(), adapter, max_resolve=1, kinds=('quest_seed',))
            self.assertEqual(result['quest_seed']['unresolved'], expected_remaining)
        self.assertEqual([call.args[0].rsplit('=', 1)[1] for call in adapter.download_listing.await_args_list],
                         ['1', '2', '3', '1'])

    async def test_stale_quest_resolution_cannot_modify_newer_observation(self):
        first = self.store.record_required_snapshot('BEARBIT', 'quest_seed', ['1'], 900, None, [])
        second = self.store.record_required_snapshot('BEARBIT', 'quest_seed', ['2'], 900, None, [])
        self.assertIsNone(self.store.finish_quest_resolution('BEARBIT', first['snapshot_id'], {'1': A}, '1'))
        data = self.store.read()
        self.assertIsNone(data['site_records']['BEARBIT:1']['infohash'])
        proof = data['site_sync']['BEARBIT']['quest_seed']
        self.assertEqual(proof['snapshot_id'], second['snapshot_id'])
        self.assertNotIn('resolve_cursor', proof)

    async def test_worker_thread_notification_is_scheduled_on_the_event_loop(self):
        cleaner=app.NodeCleaner(SimpleNamespace(name='fake'),{'enable':True},{'enable':True})
        notify=AsyncMock()
        with patch.object(app,'send_notify',notify):
            await asyncio.to_thread(cleaner._notify_results,{'Target Reached':{'header':'done','torrents':['neutral job']}})
            await asyncio.sleep(0)
        notify.assert_awaited_once()

if __name__ == '__main__': unittest.main()
