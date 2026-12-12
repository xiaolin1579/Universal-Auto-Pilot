import asyncio
import contextlib
import io
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

import main as app
from torrent_metainfo import bencode


DETAILS = 'https://tracker.example/details.php?id=1'
DOWNLOAD = 'https://tracker.example/download.php?id=1&passkey=private-test-key'
TORRENT = bencode({b'announce': b'https://tracker.example/announce', b'info': {
    b'name': b'example.bin', b'length': 1024, b'piece length': 1024,
    b'pieces': b'x' * 20,
}})


class ScanDownloadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tab = SimpleNamespace(get=AsyncMock(), evaluate=AsyncMock(), get_content=AsyncMock())
        self.wrapper = app.BrowserSessionWrapper(SimpleNamespace(main_tab=self.tab))
        self.output = io.StringIO()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(self.output))
        self.smart = self.stack.enter_context(patch.object(
            app, 'download_torrent_smart', new=AsyncMock(return_value=TORRENT)))

    async def fetch(self, session=None, **kwargs):
        return await app.fetch_scan_torrent(
            self.wrapper if session is None else session, self.tab, DETAILS, DOWNLOAD,
            stopped=kwargs.pop('stopped', lambda: False), **kwargs)

    async def test_attachment_bypasses_html_reader_and_returns_exact_bytes(self):
        with patch.object(self.wrapper, 'get', new=AsyncMock(side_effect=AssertionError(
                'Attachment navigation does not produce an HTML document'))) as get:
            self.assertEqual(await self.fetch(), TORRENT)
        get.assert_not_awaited()
        self.tab.evaluate.assert_not_awaited()
        self.smart.assert_awaited_once_with(self.tab, DETAILS, DOWNLOAD)

    async def test_valid_http_torrent_needs_no_browser_recovery(self):
        session = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(content=TORRENT)))
        self.assertEqual(await self.fetch(session, headers={'Referer': DETAILS}), TORRENT)
        session.get.assert_awaited_once_with(DOWNLOAD, headers={'Referer': DETAILS})
        self.smart.assert_not_awaited()

    async def test_empty_html_malformed_or_failed_http_request_reaches_recovery(self):
        for response in (None, SimpleNamespace(content=b'<html>login</html>'),
                         SimpleNamespace(content=b'd8:announce7:invalid'),
                         OSError('private-test-key')):
            get = AsyncMock(side_effect=response) if isinstance(response, Exception) else AsyncMock(return_value=response)
            self.smart.reset_mock()
            with self.subTest(response_type=type(response).__name__):
                self.assertEqual(await self.fetch(SimpleNamespace(get=get)), TORRENT)
                self.smart.assert_awaited_once()
        self.assertNotIn('private-test-key', self.output.getvalue())

    async def test_stalled_http_request_leaves_time_for_recovery(self):
        async def stall(*args, **kwargs):
            await asyncio.Event().wait()
        self.assertEqual(await self.fetch(SimpleNamespace(get=AsyncMock(side_effect=stall)),
                                         timeout=.1), TORRENT)
        self.smart.assert_awaited_once()

    async def test_invalid_recovery_is_never_returned_as_a_torrent(self):
        for content in (None, b'<html>login</html>', b'd8:announce7:invalid', 'not bytes'):
            self.smart.return_value = content
            with self.subTest(content_type=type(content).__name__):
                self.assertIsNone(await self.fetch())

    async def test_browser_timeout_is_bounded_and_cancels_request(self):
        cancelled = asyncio.Event()
        async def stall(*args):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.smart.side_effect = stall
        self.assertIsNone(await self.fetch(timeout=.01))
        self.assertTrue(cancelled.is_set())
        self.assertIn('TimeoutError', self.output.getvalue())
        self.assertNotIn('private-test-key', self.output.getvalue())

    async def test_shutdown_blocks_start_recovery_and_late_result(self):
        flag = threading.Event()
        flag.set()
        self.assertIsNone(await self.fetch(stopped=flag.is_set))
        self.smart.assert_not_awaited()
        flag.clear()
        async def stop_during_request(*args, **kwargs):
            flag.set()
            return SimpleNamespace(content=b'<html>login</html>')
        self.assertIsNone(await self.fetch(SimpleNamespace(get=AsyncMock(side_effect=stop_during_request)),
                                          stopped=flag.is_set))
        self.smart.assert_not_awaited()
        flag.clear()
        async def stop_during_recovery(*args):
            flag.set()
            return TORRENT
        self.smart.side_effect = stop_during_recovery
        self.assertIsNone(await self.fetch(stopped=flag.is_set))

    async def test_task_cancellation_propagates(self):
        self.smart.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.fetch()


class ScanDownloadIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_normal_scan_reaches_live_hash_check_without_html_download_navigation(self):
        html = '<table><tr><td class="bb-titlecell"><a href="details.php?id=1">Example torrent</a></td></tr></table>'
        tab = SimpleNamespace(get=AsyncMock(), get_content=AsyncMock(return_value=html))
        tab.evaluate = AsyncMock(side_effect=lambda expr: (
            tab.get.await_args.args[0] if 'location' in expr else 'complete'))
        browser = SimpleNamespace(get=AsyncMock(return_value=tab), update_targets=AsyncMock(), main_tab=tab)
        site = {'name': 'BEARBIT', 'base_url': 'https://bearbit.org', 'enable': True,
                'target_urls': [{'name': 'normal', 'url': '/viewno18sbx.php', 'enable': True}]}
        node = SimpleNamespace(name='test', is_torrent_exists=Mock(return_value=True),
                               sync_to_mapping=AsyncMock(return_value=True), add=Mock())
        extract = AsyncMock(return_value={'id': '1', 'title': 'Example torrent',
                            'download_url': DOWNLOAD, 'details_url': DETAILS, 'size_str': '1 GB'})
        seen = set()
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(output))
            for name, value in (
                ('launch_any_browser', AsyncMock(return_value=browser)),
                ('ensure_site_logged_in', AsyncMock(return_value=True)),
                ('ensure_active_page', AsyncMock(return_value=tab)),
                ('get_site_stats', AsyncMock(return_value='')),
                ('send_notify', AsyncMock()), ('save_data', Mock()),
                ('load_data', Mock(side_effect=lambda path: seen if 'seen' in str(path) else set())),
                ('extract_torrent_data', extract), ('is_fresh_and_racing', Mock(return_value=True)),
                ('check_pending_status', AsyncMock(return_value=False)),
                ('handle_thanks_click', AsyncMock()),
                ('download_torrent_smart', AsyncMock(return_value=TORRENT)),
            ):
                stack.enter_context(patch.object(app, name, value))
            wrapper_get = stack.enter_context(patch.object(app.BrowserSessionWrapper, 'get',
                new=AsyncMock(side_effect=AssertionError('HTML reader cannot download attachments'))))
            stack.enter_context(patch.object(app.asyncio, 'sleep', new=AsyncMock()))
            await app.scrape_site_search_nodriver(
                {'SITE': [site]}, {'FREELOAD_ENABLE': False}, [(node, {})], threading.Event(), {})
        node.is_torrent_exists.assert_called_once_with(app.extract_info_hash(TORRENT))
        node.sync_to_mapping.assert_awaited_once()
        node.add.assert_not_called()
        wrapper_get.assert_not_awaited()
        self.assertNotIn('เกิดข้อผิดพลาดขณะประมวลผล', output.getvalue())


if __name__ == '__main__':
    unittest.main()
