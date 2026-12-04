import asyncio
import contextlib
import gc
import io
import threading
import unittest
import weakref
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import main as app


class BrowserCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.kill = self.stack.enter_context(patch.object(app, 'kill_specific_browser', return_value=True))
        self.profile = self.stack.enter_context(patch.object(app, 'cleanup_profile', new=AsyncMock(return_value=True)))
        self.display = self.stack.enter_context(patch.object(app, 'kill_xvfb'))

    async def test_idle_browser_is_closed_before_profile_and_display(self):
        order = []
        self.kill.side_effect = lambda: order.append('browser') or True
        async def profile(): order.append('profile'); return True
        self.profile.side_effect = profile
        self.display.side_effect = lambda: order.append('display')
        self.assertTrue(await app.close_cycle_browser())
        self.assertEqual(order, ['browser', 'profile', 'display'])

    async def test_running_browser_task_is_kept_without_cancelling_it(self):
        flag = asyncio.Event()
        async def handle_thanks_click(): await flag.wait()
        task = asyncio.create_task(handle_thanks_click())
        try:
            with patch.object(app.asyncio, 'wait', new=AsyncMock(return_value=(set(), {task}))) as wait:
                self.assertFalse(await app.close_cycle_browser())
            wait.assert_awaited_once_with([task], timeout=10)
            self.assertFalse(task.cancelled())
            self.kill.assert_not_called(); self.profile.assert_not_awaited(); self.display.assert_not_called()
        finally:
            flag.set(); await task

    async def test_browser_task_is_allowed_to_finish_before_cleanup(self):
        async def handle_thanks_click(): await asyncio.sleep(0)
        task = asyncio.create_task(handle_thanks_click())
        self.assertTrue(await app.close_cycle_browser())
        self.assertTrue(task.done()); self.kill.assert_called_once()

    async def test_failed_browser_stop_does_not_remove_profile_or_display(self):
        self.kill.return_value = False
        self.assertFalse(await app.close_cycle_browser())
        self.profile.assert_not_awaited(); self.display.assert_not_called()

    async def test_failed_profile_cleanup_keeps_display(self):
        self.profile.return_value = False
        self.assertFalse(await app.close_cycle_browser())
        self.display.assert_not_called()

    async def test_cleanup_exception_is_nonfatal(self):
        self.kill.side_effect = RuntimeError('stop failed')
        self.assertFalse(await app.close_cycle_browser())
        self.profile.assert_not_awaited(); self.display.assert_not_called()


class WeakDict(dict):
    pass


class WeakList(list):
    pass


class CycleScopeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.flag = threading.Event()
        self.stack.enter_context(patch.object(app, 'stop_event', self.flag))
        self.stack.enter_context(patch.object(app, 'CFG', {'AUTO_UPLOAD': {'enable': True}, 'SITE': []}))
        self.close = self.stack.enter_context(patch.object(app, 'close_cycle_browser', new=AsyncMock(return_value=True)))

    async def test_large_search_objects_are_released_before_upload(self):
        refs = {}
        digest = 'a' * 40
        async def mapping():
            value = WeakDict(torrents=[])
            refs['mapping'] = weakref.ref(value)
            return value
        def inventory():
            value = WeakList([{'hash': digest, 'size_bytes': 4, 'amount_left': 0,
                               'progress': 1, 'save_path': '/data'}])
            refs['inventory'] = weakref.ref(value)
            return value
        def targets(data, **kwargs):
            return [{'keyword': 'sample', 'source_site': 'Unknown',
                     'live_source_candidates': kwargs['source_inventory'][digest.upper()]}]
        async def scan(*args):
            self.assertIsNone(refs['mapping']())
            self.assertIsNone(refs['inventory']())
            value = WeakList([{'torrent_content': b'large metainfo'}])
            value.append(value)  # GC must reclaim cycles as well as direct references.
            refs['matches'] = weakref.ref(value)
            return value
        async def audit(*args): pass
        def execute(*args): pass
        async def upload(*args):
            self.assertTrue(self.close.await_count >= 1)
            self.assertIsNone(refs['matches']())
        node = SimpleNamespace(name='test', get_all_torrents_info=inventory)
        with patch.object(app, 'load_mapping', new=mapping), \
             patch.object(app, 'build_cross_seed_targets', new=targets), \
             patch.object(app, 'scan_cross_seed_targets', new=scan), \
             patch.object(app, 'audit_cross_seed_execution_plan', new=audit), \
             patch.object(app, 'run_opt_in_new_hash_cross_seed', new=execute), \
             patch('upload_runner.run_cycle', new=AsyncMock(side_effect=upload)) as worker:
            self.assertEqual(await app.run_browser_cycle([(node, {})], {}, {}, 'cross_seed', 0), ('normal', 0))
        worker.assert_awaited_once(); self.assertEqual(self.close.await_count, 2)

    async def test_normal_scan_does_not_load_cross_seed_mapping_or_inventory(self):
        node = SimpleNamespace(name='test', get_all_torrents_info=Mock(side_effect=AssertionError('not needed')))
        with patch.object(app, 'load_mapping', new=AsyncMock(side_effect=AssertionError('not needed'))) as reader, \
             patch.object(app, 'scrape_site_search_nodriver', new=AsyncMock(return_value=True)) as scan:
            await app.run_search_cycle([(node, {})], {}, {}, 'normal')
        reader.assert_not_awaited(); node.get_all_torrents_info.assert_not_called(); scan.assert_awaited_once()

    async def test_search_failure_closes_browser_and_preserves_retry_mode(self):
        with patch.object(app, 'run_search_cycle', new=AsyncMock(side_effect=RuntimeError('failed'))), \
             patch('upload_runner.run_cycle', new=AsyncMock()) as worker:
            self.assertEqual(await app.run_browser_cycle([], {}, {}, 'normal', 0), ('normal', 1))
        self.close.assert_awaited_once(); worker.assert_not_awaited()

    async def test_busy_browser_defers_upload_without_forcing_cleanup(self):
        self.close.return_value = False
        with patch.object(app, 'run_search_cycle', new=AsyncMock()), \
             patch('upload_runner.run_cycle', new=AsyncMock()) as worker:
            await app.run_browser_cycle([], {}, {}, 'normal', 0)
        worker.assert_not_awaited(); self.assertEqual(self.close.await_count, 2)

    async def test_shutdown_during_search_still_closes_browser_and_skips_upload(self):
        async def search(*args): self.flag.set()
        with patch.object(app, 'run_search_cycle', new=search), \
             patch('upload_runner.run_cycle', new=AsyncMock()) as worker:
            await app.run_browser_cycle([], {}, {}, 'normal', 0)
        worker.assert_not_awaited(); self.assertEqual(self.close.await_count, 2)


class IdleWaitCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def run_wait_case(self, fail):
        flag = threading.Event()
        config = {'SETTING': {}, 'NODES': [], 'AUTO_UPLOAD': {'enable': False}}
        close = AsyncMock(return_value=True)
        expected_wait = 30 if fail else 60
        async def sleep(seconds):
            if seconds == expected_wait:
                self.assertTrue(close.await_count >= 1)
                flag.set()
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(patch.object(app, 'stop_event', flag))
            stack.enter_context(patch.object(app, 'CFG', {}))
            stack.enter_context(patch.object(app, 'browser_instance', None, create=True))
            stack.enter_context(patch.object(app, '_active_browser_instance', None))
            stack.enter_context(patch.object(app, 'load_full_config', return_value=config))
            stack.enter_context(patch.object(app, 'initialize_mapping', new=AsyncMock()))
            stack.enter_context(patch('cleaner_obligations.refresh_cleaner_evidence', new=AsyncMock(
                side_effect=RuntimeError('failed') if fail else None)))
            stack.enter_context(patch.object(app, 'send_notify', new=AsyncMock()))
            stack.enter_context(patch.object(app, 'close_cycle_browser', new=close))
            stack.enter_context(patch.object(app, 'release_free_memory', return_value=0))
            stack.enter_context(patch.object(app, 'kill_specific_browser', return_value=True))
            stack.enter_context(patch.object(app, 'cleanup_profile', new=AsyncMock(return_value=True)))
            stack.enter_context(patch.object(app, 'kill_xvfb'))
            stack.enter_context(patch.object(app.asyncio, 'sleep', new=AsyncMock(side_effect=sleep)))
            loop = asyncio.get_running_loop()
            stack.enter_context(patch.object(loop, 'add_signal_handler'))
            await app.main()
        self.assertTrue(flag.is_set())

    async def test_no_active_node_closes_browser_before_waiting(self):
        await self.run_wait_case(False)

    async def test_failure_outside_search_closes_browser_before_backoff(self):
        await self.run_wait_case(True)
