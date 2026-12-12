import asyncio
import contextlib
import io
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web

import main as app
from scan_http import browser_http_get, ScanResponse
from test_scan_downloads import TORRENT

AUTH = '<a href="#top">Top</a><a href="javascript:void(0)">More</a><a href="/logout.php">Logout</a>'


class NormalHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []; self.scopes = []; self.blocked = asyncio.Event(); self.release = asyncio.Event()
        self.flag = threading.Event()
        self.stack = contextlib.ExitStack(); self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(patch.object(app, 'stop_event', self.flag))
        application = web.Application(); application.router.add_get('/{path:.*}', self.serve)
        self.runner = web.AppRunner(application); await self.runner.setup()
        self.server = web.TCPSite(self.runner, '127.0.0.1', 0); await self.server.start()
        port = self.server._server.sockets[0].getsockname()[1]
        self.base = 'http://127.0.0.1:' + str(port)
        self.tab = SimpleNamespace(evaluate=AsyncMock(return_value='TestBrowser/1'),
            get=AsyncMock(), get_content=AsyncMock(), add_handler=Mock(), remove_handler=Mock())
        def cookies(command):
            self.scopes.append(command.gi_frame.f_locals.get('urls'))
            return [SimpleNamespace(name='SID', value='private-test-cookie')]
        self.tab.send = AsyncMock(side_effect=cookies)
        self.wrapper = app.BrowserSessionWrapper(SimpleNamespace(main_tab=self.tab))
        self.wrapper.configure_http(self.base, enabled=True)

    async def asyncTearDown(self):
        self.release.set()
        await self.runner.cleanup()

    async def serve(self, request):
        self.calls.append({'path':request.path, 'cookie':request.cookies.get('SID'),
                           'agent':request.headers.get('User-Agent'), 'auth':request.headers.get('Authorization')})
        if request.path == '/slow':
            self.blocked.set(); await self.release.wait()
        if request.path == '/download.php':
            return web.Response(body=TORRENT, content_type='application/x-bittorrent')
        if request.path == '/download-start.php':
            raise web.HTTPFound('/download.php?id=1')
        if request.path == '/outside':
            raise web.HTTPFound('http://localhost:' + str(self.server._server.sockets[0].getsockname()[1]) + '/leak')
        if request.path == '/login.php':
            return web.Response(text='<form><input name="password"></form>', content_type='text/html')
        if request.path == '/wrong-listing':
            raise web.HTTPFound('/details.php?id=2')
        if request.path == '/challenge':
            return web.Response(text='<title>Just a moment</title>' + AUTH, content_type='text/html')
        if request.path == '/corrupt-encoding':
            return web.Response(body=AUTH.encode()+b'\xff', content_type='text/html')
        if request.path == '/forbidden':
            raise web.HTTPForbidden()
        if request.path == '/large':
            return web.Response(body=b'x'*1024, content_type='application/octet-stream')
        if request.path == '/fake-logout':
            return web.Response(text='<a href="https://other.example/logout.php">Logout</a>', content_type='text/html')
        return web.Response(text=AUTH+'<p>Example authenticated listing</p>', content_type='text/html')

    async def test_authenticated_html_uses_scoped_cookies_without_browser_navigation(self):
        url = self.base+'/details.php?id=1'
        response = await self.wrapper.get(url, headers={'Cookie':'must-not-be-forwarded', 'Authorization':'private'})
        self.assertIn('Example authenticated listing', response.text)
        self.assertFalse(response.from_browser)
        self.assertEqual(self.calls[0]['cookie'], 'private-test-cookie')
        self.assertEqual(self.calls[0]['agent'], 'TestBrowser/1')
        self.assertIsNone(self.calls[0]['auth'])
        self.assertEqual(self.scopes, [[url]])
        self.tab.get.assert_not_awaited(); self.tab.get_content.assert_not_awaited()

    async def test_binary_download_reaches_hash_validation_without_html_navigation(self):
        with patch.object(app, 'download_torrent_smart', new=AsyncMock()) as browser_download:
            content = await app.fetch_scan_torrent(self.wrapper, self.tab,
                self.base+'/details.php?id=1', self.base+'/download.php?id=1')
        self.assertEqual(content, TORRENT)
        browser_download.assert_not_awaited(); self.tab.get.assert_not_awaited()
        self.assertEqual(self.wrapper.http_counts['hits'], 1)

    async def test_same_origin_binary_redirect_refreshes_url_scoped_cookies(self):
        start = self.base+'/download-start.php?id=1'
        response = await browser_http_get(self.tab, self.base, start, referer=self.base+'/details.php?id=1')
        self.assertEqual(response.content, TORRENT)
        self.assertEqual(self.scopes, [[start], [self.base+'/download.php?id=1']])

    async def test_cross_origin_redirect_is_not_followed(self):
        response = await browser_http_get(self.tab, self.base, self.base+'/outside')
        self.assertIsNone(response)
        self.assertEqual([c['path'] for c in self.calls], ['/outside'])
        self.assertEqual(len(self.scopes), 1)

    async def test_untrusted_origin_is_refused_before_cookie_or_network_access(self):
        self.assertIsNone(await browser_http_get(self.tab, self.base, 'http://localhost:1/download.php'))
        self.tab.send.assert_not_awaited(); self.tab.evaluate.assert_not_awaited()
        self.assertEqual(self.calls, [])

    async def test_incorrect_login_or_challenge_html_reaches_browser_fallback(self):
        for path in ('/login.php', '/challenge', '/fake-logout', '/wrong-listing', '/corrupt-encoding'):
            self.wrapper.configure_http(self.base, enabled=True)
            with patch('scan_reads.read_loaded_page', new=AsyncMock(return_value='browser recovery')) as recovery:
                response = await self.wrapper.get(self.base+path)
            self.assertEqual(response.text, 'browser recovery')
            self.assertTrue(response.from_browser)
            recovery.assert_awaited_once()

    async def test_failed_http_kind_is_not_retried_for_every_row(self):
        with patch('scan_reads.read_loaded_page', new=AsyncMock(return_value='browser recovery')) as recovery:
            await self.wrapper.get(self.base+'/forbidden')
            await self.wrapper.get(self.base+'/details.php?id=1')
        self.assertEqual([c['path'] for c in self.calls], ['/forbidden'])
        self.assertEqual(recovery.await_count, 2)
        self.assertEqual(self.wrapper.http_counts, {'attempts':1, 'hits':0, 'fallbacks':2})

    async def test_non_torrent_response_falls_back_without_using_html_attachment_navigation(self):
        with patch.object(app, 'download_torrent_smart', new=AsyncMock(return_value=TORRENT)) as recovery:
            content = await app.fetch_scan_torrent(self.wrapper, self.tab,
                self.base+'/details.php?id=1', self.base+'/login.php')
        self.assertEqual(content, TORRENT)
        recovery.assert_awaited_once()
        self.assertIn('torrent', self.wrapper.http_failed)

    async def test_response_limit_never_returns_partial_content(self):
        self.assertIsNone(await browser_http_get(self.tab, self.base, self.base+'/large', max_bytes=32))

    async def test_duplicate_cookie_names_use_browser_instead_of_guessing_order(self):
        self.tab.send.return_value = [SimpleNamespace(name='SID', value='one'), SimpleNamespace(name='SID', value='two')]
        self.tab.send.side_effect = None
        self.assertIsNone(await browser_http_get(self.tab, self.base, self.base+'/details.php?id=1'))
        self.assertEqual(self.calls, [])

    async def test_timeout_cancels_http_read(self):
        with self.assertRaises(TimeoutError):
            await browser_http_get(self.tab, self.base, self.base+'/slow', timeout=.03)
        self.assertTrue(self.blocked.is_set())

    async def test_shutdown_avoids_request_and_drops_late_result(self):
        self.flag.set()
        self.assertIsNone(await browser_http_get(self.tab, self.base, self.base+'/details.php?id=1', stopped=self.flag.is_set))
        self.tab.send.assert_not_awaited()
        self.flag.clear()
        task = asyncio.create_task(browser_http_get(self.tab, self.base, self.base+'/slow', stopped=self.flag.is_set))
        await asyncio.wait_for(self.blocked.wait(), 2)
        self.flag.set(); self.release.set()
        self.assertIsNone(await task)

    async def test_cancellation_propagates_without_attempting_browser_download(self):
        task = asyncio.create_task(self.wrapper.http_read(self.base+'/slow', kind='html'))
        await asyncio.wait_for(self.blocked.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.tab.get.assert_not_awaited()

    async def test_disabled_http_mode_keeps_existing_browser_path(self):
        self.wrapper.configure_http(self.base, enabled=False)
        with patch('scan_reads.read_loaded_page', new=AsyncMock(return_value='browser only')):
            response = await self.wrapper.get(self.base+'/details.php?id=1')
        self.assertEqual(response.text, 'browser only')
        self.tab.send.assert_not_awaited(); self.assertEqual(self.calls, [])

    def test_thai_charset_and_binary_lazy_decoding(self):
        text = 'ข้อความไทย'
        response = ScanResponse(text.encode('cp874'), self.base, {'content-type':'text/html; charset=windows-874'})
        self.assertEqual(response.text, text)
        binary = ScanResponse(TORRENT, self.base, {'Content-Type':'application/x-bittorrent'})
        self.assertIsNone(binary._text)
        self.assertEqual(binary.content, TORRENT)


class NormalFilterOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_probe_does_not_select_a_disabled_zone(self):
        tab = SimpleNamespace(get=AsyncMock(), get_content=AsyncMock(return_value=AUTH+'x'*1200))
        site = {'name':'BEARBIT','username':'test-member','base_url':'https://bearbit.org',
                'target_urls':[{'url':'/disabled.php','enable':False}]}
        with patch.object(app,'load_cookies_to_browser',new=AsyncMock()), \
                patch.object(app.asyncio,'sleep',new=AsyncMock()), contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(await app.ensure_site_logged_in(tab,site))
        tab.get.assert_awaited_once_with('https://bearbit.org/')

    async def run_scan(self, *, metadata=None, free=0, fresh=True, repeat=False, enabled=True):
        row = ('<tr><td class="bb-titlecell"><a href="details.php?id=1">Example feature release</a></td>'
               '<td nowrap>1 GB</td><td>2026-12-12 00:00:00</td>'
               '<td>0</td><td>1</td><td>2</td><td>member</td></tr>')
        html = '<table>'+row+(row.replace('member', 'other member') if repeat else '')+'</table>'
        tab = SimpleNamespace(get=AsyncMock(), get_content=AsyncMock(return_value=html))
        tab.evaluate = AsyncMock(side_effect=lambda expr:tab.get.await_args.args[0] if 'location' in expr else 'complete')
        browser = SimpleNamespace(get=AsyncMock(return_value=tab), update_targets=AsyncMock(), main_tab=tab)
        site = {'name':'BEARBIT', 'base_url':'https://bearbit.org', 'enable':True,
                'target_urls':[{'name':'normal','url':'/viewno18sbx.php','enable':enabled}]}
        node = SimpleNamespace(name='test', is_torrent_exists=Mock(return_value=True),
                               sync_to_mapping=AsyncMock(return_value=True), add=Mock())
        pending = AsyncMock(return_value=False)
        extract = AsyncMock(side_effect=metadata) if metadata else app.extract_torrent_data
        check_free = Mock(return_value=free)
        download = AsyncMock(return_value=TORRENT)
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            for name,value in (
                ('launch_any_browser',AsyncMock(return_value=browser)),
                ('ensure_site_logged_in',AsyncMock(return_value=True)),
                ('ensure_active_page',AsyncMock(return_value=tab)),
                ('get_site_stats',AsyncMock(return_value='')), ('send_notify',AsyncMock()),
                ('handle_thanks_click',AsyncMock()),
                ('load_data',Mock(return_value=set())), ('save_data',Mock()),
                ('is_fresh_and_racing',Mock(return_value=fresh)), ('check_pending_status',pending),
                ('check_freeload_status',check_free), ('fetch_scan_torrent',download),
                ('extract_torrent_data',extract)):
                stack.enter_context(patch.object(app,name,value))
            wrapper_get = stack.enter_context(patch.object(app.BrowserSessionWrapper,'get',
                new=AsyncMock(side_effect=AssertionError('No detail read before row filtering'))))
            stack.enter_context(patch.object(app.asyncio,'sleep',new=AsyncMock()))
            await app.scrape_site_search_nodriver({'SITE':[site]}, {'FREELOAD_ENABLE':True,'MIN_FREE_PERCENT':100},
                                                  [(node,{})], threading.Event(), {})
        return SimpleNamespace(node=node, pending=pending, extract=extract, free=check_free,
                               download=download, wrapper_get=wrapper_get, tab=tab)

    async def test_non_free_missing_link_is_rejected_without_deep_scan_or_pending_read(self):
        result = await self.run_scan(free=0)
        result.free.assert_called_once()
        result.wrapper_get.assert_not_awaited(); result.pending.assert_not_awaited()
        result.download.assert_not_awaited(); result.node.add.assert_not_called()

    async def test_eligible_missing_link_is_resolved_only_after_filters(self):
        first = {'id':'1','title':'Example feature release','details_url':'https://bearbit.org/details.php?id=1',
                 'download_url':None,'size_str':'1 GB'}
        second = {**first,'download_url':'https://bearbit.org/download.php?id=1'}
        result = await self.run_scan(metadata=[first,second], free=100)
        self.assertEqual(result.extract.await_count,2)
        self.assertIsNone(result.extract.await_args_list[0].args[2])
        self.assertIsInstance(result.extract.await_args_list[1].args[2],app.BrowserSessionWrapper)
        result.pending.assert_awaited_once(); result.download.assert_awaited_once()
        result.node.is_torrent_exists.assert_called_once_with(app.extract_info_hash(TORRENT))
        result.node.add.assert_not_called()

    async def test_resolved_details_must_keep_the_same_listing_identity(self):
        first = {'id':'1','title':'Example feature release','details_url':'https://bearbit.org/details.php?id=1',
                 'download_url':None,'size_str':'1 GB'}
        second = {**first,'id':'2','download_url':'https://bearbit.org/download.php?id=2'}
        result = await self.run_scan(metadata=[first,second], free=100)
        self.assertEqual(result.extract.await_count,2)
        result.pending.assert_not_awaited(); result.download.assert_not_awaited()
        result.node.add.assert_not_called()

    async def test_deep_scan_http_response_is_not_replaced_by_stale_browser_dom(self):
        from bs4 import BeautifulSoup
        row = BeautifulSoup('<tr><td class="bb-titlecell"><a href="details.php?id=1">Example release</a></td>'
            '<td nowrap>1 GB</td><td>date</td><td>0</td><td>1</td><td>2</td><td>member</td></tr>', 'html.parser')
        text = AUTH+'<p>'+('x'*600)+'</p><a href="download.php?id=1">ดาวน์โหลด</a>'
        response = ScanResponse(text.encode(), 'https://bearbit.org/details.php?id=1', {'Content-Type':'text/html; charset=utf-8'})
        tab = SimpleNamespace(get_content=AsyncMock(return_value='stale browse page'))
        wrapper = app.BrowserSessionWrapper(SimpleNamespace(main_tab=tab))
        wrapper.get = AsyncMock(return_value=response)
        with contextlib.redirect_stdout(io.StringIO()):
            result = await app._extract_bearbit_logic(row, 'https://bearbit.org', wrapper, {}, set())
        self.assertEqual(result['download_url'], 'https://bearbit.org/download.php?id=1')
        tab.get_content.assert_not_awaited()

    async def test_repeated_rows_are_extracted_once_even_when_not_marked_seen(self):
        data = {'id':'1','title':'Example feature release','details_url':'https://bearbit.org/details.php?id=1',
                'download_url':'https://bearbit.org/download.php?id=1','size_str':'1 GB'}
        result = await self.run_scan(metadata=[data], fresh=False, repeat=True)
        result.extract.assert_awaited_once()
        result.pending.assert_not_awaited(); result.download.assert_not_awaited()

    async def test_disabled_zone_does_not_navigate_or_extract_rows(self):
        result = await self.run_scan(enabled=False)
        result.tab.get.assert_not_awaited(); result.tab.get_content.assert_not_awaited()
        result.pending.assert_not_awaited(); result.download.assert_not_awaited()
