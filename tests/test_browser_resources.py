import asyncio
import contextlib
import gc
import io
import tempfile
import unittest
import weakref
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from nodriver.core.browser import Browser
from nodriver.core.config import Config
from nodriver.core.connection import Connection
from nodriver.core.util import get_registered_instances

from browser_resources import release_stopped_profile


class Payload(dict):
    pass


class BrowserResourceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.registry = get_registered_instances()
        self.browsers = []
        self.addCleanup(lambda: self.registry.difference_update(self.browsers))
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def browser(self, name='profile'):
        profile = Path(self.temp.name) / name
        browser = Browser(Config(user_data_dir=str(profile), browser_executable_path='/bin/true'))
        self.registry.add(browser)
        self.browsers.append(browser)
        return browser, profile

    async def test_registry_and_cdp_history_release_payload_and_browser(self):
        browser, profile = self.browser()
        tab = Connection(parent=browser)
        browser._targets.append(tab)
        payload = Payload(html='x' * 1048576)
        tab._transactions.append(payload)
        tab._tx_by_id[1] = payload
        payload_ref, browser_ref = weakref.ref(payload), weakref.ref(browser)
        self.browsers.remove(browser)
        del payload, browser, tab
        gc.collect()
        self.assertIsNotNone(payload_ref())  # Strong registry reproduces retention.
        self.assertTrue(await release_stopped_profile(profile))
        gc.collect()
        self.assertIsNone(payload_ref())
        self.assertIsNone(browser_ref())

    async def test_only_exact_profile_is_released_without_stop_or_file_deletion(self):
        browser, profile = self.browser()
        other, _ = self.browser('profile-other')
        profile.mkdir(exist_ok=True)
        marker = profile / 'keep'; marker.write_text('still here')
        browser.stop = Mock(side_effect=AssertionError('Must not terminate processes'))
        self.assertTrue(await release_stopped_profile(profile / '..' / profile.name))
        self.assertNotIn(browser, self.registry)
        self.assertIn(other, self.registry)
        self.assertTrue(marker.exists())
        browser.stop.assert_not_called()

    async def test_closes_unique_tabs_and_browser_connection_before_clearing_handlers(self):
        browser, profile = self.browser()
        tab = Connection(parent=browser)
        browser._targets.extend([tab, tab])
        browser.connection = tab
        order = []
        async def close_tab():
            self.assertTrue(tab.handlers)
            order.append('tab')
        tab.handlers['event'].append(object())
        tab.aclose = AsyncMock(side_effect=close_tab)
        browser.aclose = AsyncMock(side_effect=lambda: order.append('browser'))
        self.assertTrue(await release_stopped_profile(profile))
        self.assertEqual(order, ['tab', 'browser'])
        tab.aclose.assert_awaited_once()
        self.assertEqual(tab.handlers, {})
        self.assertIsNone(tab.parent)

    async def test_native_close_finishes_listener_and_pending_request(self):
        browser, profile = self.browser()
        ready = asyncio.Event()
        async def listener(): await ready.wait()
        task = asyncio.create_task(listener())
        future = asyncio.get_running_loop().create_future()
        browser._listener_task = task
        browser._mapper[1] = future
        self.assertTrue(await release_stopped_profile(profile))
        self.assertTrue(task.done())
        self.assertIsInstance(future.exception(), ConnectionError)
        self.assertIsNone(browser._listener_task)
        self.assertEqual(browser._mapper, {})

    async def test_failed_close_keeps_registry_and_history_for_retry(self):
        browser, profile = self.browser()
        browser._transactions.append('retained')
        browser.aclose = AsyncMock(side_effect=RuntimeError('close failed'))
        self.assertFalse(await release_stopped_profile(profile))
        self.assertIn(browser, self.registry)
        self.assertEqual(browser._transactions, ['retained'])

    async def test_timeout_is_bounded_and_keeps_browser_for_retry(self):
        browser, profile = self.browser()
        async def close(): await asyncio.Event().wait()
        browser.aclose = close
        self.assertFalse(await release_stopped_profile(profile, timeout=0.01))
        self.assertIn(browser, self.registry)

    async def test_missing_matching_browser_is_idempotent(self):
        self.assertTrue(await release_stopped_profile(Path(self.temp.name) / 'missing'))


class ProfileCleanupIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_connections_are_released_only_after_verified_process_exit(self):
        import main as app
        with tempfile.TemporaryDirectory() as root, contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(patch.object(app, '_current_profile_path', root))
            terminate = stack.enter_context(patch.object(app, '_terminate_chrome_for_profile', return_value=False))
            release = stack.enter_context(patch.object(app, 'release_stopped_profile', new=AsyncMock(return_value=False)))
            self.assertFalse(await app.cleanup_profile())
            release.assert_not_awaited()
            terminate.return_value = True
            self.assertFalse(await app.cleanup_profile())
            self.assertTrue(Path(root).exists())
            release.assert_awaited_once_with(root)

    async def test_deleted_profile_still_releases_python_resources(self):
        import main as app
        with tempfile.TemporaryDirectory() as root, contextlib.ExitStack() as stack:
            path = str(Path(root) / 'already-deleted')
            stack.enter_context(patch.object(app, '_current_profile_path', path))
            terminate = stack.enter_context(patch.object(app, '_terminate_chrome_for_profile', return_value=True))
            release = stack.enter_context(patch.object(app, 'release_stopped_profile', new=AsyncMock(return_value=True)))
            self.assertTrue(await app.cleanup_profile())
            terminate.assert_called_once_with(path)
            release.assert_awaited_once_with(path)
            self.assertIsNone(app._current_profile_path)
