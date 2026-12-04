import contextlib
import gc
import io
import threading
import unittest
import weakref
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from auto_upload import UploadBlocked
from upload_cache import SourceCache
from upload_runner import run_cycle, UploadSession


class WeakDict(dict):
    pass


class SourceCacheTests(unittest.TestCase):
    def test_cache_stays_within_budget_and_evicts_old_entries(self):
        cache = SourceCache(16000)
        for i in range(100):
            cache.put(str(i), ({'description': 'x' * 400}, bytes([i]) * 1000))
            self.assertLessEqual(cache.bytes_used, cache.max_bytes)
        self.assertIsNone(cache.get('0'))
        self.assertIsNotNone(cache.get('99'))

    def test_recently_used_entry_survives_eviction(self):
        cache = SourceCache(4000)
        cache.put('a', ({}, b'a' * 1200)); cache.put('b', ({}, b'b' * 1200))
        self.assertIsNotNone(cache.get('a'))
        cache.put('c', ({}, b'c' * 1200))
        self.assertIsNone(cache.get('b'))
        self.assertIsNotNone(cache.get('a')); self.assertIsNotNone(cache.get('c'))

    def test_metadata_is_included_in_budget_and_oversized_source_remains_usable(self):
        cache = SourceCache(1000)
        original = ({'description': 'x' * 2000}, b'usable torrent')
        cache.put('big', original)
        self.assertIsNone(cache.get('big')); self.assertEqual(cache.bytes_used, 0)
        self.assertEqual(original[1], b'usable torrent')

    def test_disabled_cache_retains_nothing(self):
        cache = SourceCache(0)
        cache.put('key', ({}, b'source'))
        self.assertIsNone(cache.get('key')); self.assertEqual(cache.bytes_used, 0)

    def test_replacement_and_clear_release_metadata(self):
        cache = SourceCache(10000)
        value = WeakDict(title='old')
        ref = weakref.ref(value)
        cache.put('key', (value, b'source')); del value
        cache.put('key', ({'title': 'new'}, b'new source'))
        gc.collect(); self.assertIsNone(ref())
        cache.clear(); self.assertEqual(cache.bytes_used, 0); self.assertIsNone(cache.get('key'))


class UploadCacheIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_budget_is_rejected_before_clients_or_browser(self):
        for value in (-1, 129, True, '16', None):
            with self.subTest(value=value), patch('upload_runner.ledger_for') as ledger:
                app = SimpleNamespace(CFG={'AUTO_UPLOAD': {'enable': True, 'source_cache_max_mb': value}})
                with self.assertRaises(UploadBlocked): await run_cycle(app, [])
                ledger.assert_not_called()

    async def test_disabling_cache_rereads_source_without_losing_node_preparation(self):
        digest = 'a' * 40
        rule = {'enable': True, 'source_zone': 'normal', 'target_site': 'DEDBIT'}
        app = SimpleNamespace(CFG={'AUTO_UPLOAD': {'enable': True, 'rules': [rule], 'source_cache_max_mb': 0}},
            BASE_DIR='/tmp', stop_event=threading.Event(),
            CLIENTS=SimpleNamespace(adapter_for=lambda n: SimpleNamespace(upload_factory=object())))
        ledger = Mock()
        ledger.store.read.return_value = {'upload_jobs': {}, 'site_records': {
            'BEARBIT:1': {'site': 'BEARBIT', 'torrent_id': '1', 'infohash': digest}}}
        notices = SimpleNamespace(record=Mock(), record_summary=Mock(), flush=AsyncMock())
        reader = SimpleNamespace(read_source=AsyncMock(return_value=({'title': 'source'}, b'torrent')))
        session = SimpleNamespace(close=AsyncMock(), adapter=AsyncMock(return_value=reader))
        nodes = [(SimpleNamespace(name=name, get_all_torrents_info=Mock(return_value=[{
            'hash': digest, 'progress': 1, 'amount_left': 0}])), {}) for name in ('one', 'two')]
        with patch('upload_runner.ledger_for', return_value=ledger), \
             patch('upload_runner.UploadNotifications', return_value=notices), \
             patch('upload_runner.UploadSession', return_value=session), \
             patch('upload_runner.select_rules', return_value=[rule]), \
             patch('upload_runner.client_for', side_effect=lambda a, n: n), \
             patch('upload_runner._prepare_destination', new=AsyncMock(side_effect=UploadBlocked('unavailable'))) as prepare, \
             contextlib.redirect_stdout(io.StringIO()):
            await run_cycle(app, nodes)
        self.assertEqual(reader.read_source.await_count, 2)
        self.assertEqual(prepare.await_count, 2)
        session.close.assert_awaited_once()

    async def test_session_drops_adapter_references_after_successful_stop(self):
        app = SimpleNamespace(kill_specific_browser=Mock(return_value=True),
                              cleanup_profile=AsyncMock(return_value=True), kill_xvfb=Mock())
        session = UploadSession(app); session.browser = object()
        session.adapters['site'] = object(); session._first_tab_used = True
        with contextlib.redirect_stdout(io.StringIO()): await session.close()
        self.assertIsNone(session.browser); self.assertEqual(session.adapters, {})
        self.assertFalse(session._first_tab_used); app.kill_xvfb.assert_called_once()

    async def test_failed_session_stop_keeps_profile_and_browser_references(self):
        app = SimpleNamespace(kill_specific_browser=Mock(return_value=False),
                              cleanup_profile=AsyncMock(), kill_xvfb=Mock())
        session = UploadSession(app); session.browser = object()
        session.adapters['site'] = object()
        with contextlib.redirect_stdout(io.StringIO()): await session.close()
        self.assertIsNotNone(session.browser); self.assertIn('site', session.adapters)
        app.cleanup_profile.assert_not_awaited(); app.kill_xvfb.assert_not_called()
