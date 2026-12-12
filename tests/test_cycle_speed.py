import asyncio
import contextlib
import copy
import io
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bs4 import BeautifulSoup
import main as app
from scan_reads import known_row_id, read_loaded_page
from torrent_store import MappingStore

A, B = 'a' * 40, 'b' * 40
URL = 'https://bearbit.org/details.php?id=1'


class LoadedPageTests(unittest.IsolatedAsyncioTestCase):
    def page(self):
        return SimpleNamespace(get=AsyncMock(), get_content=AsyncMock(return_value='<html>ready</html>'),
            evaluate=AsyncMock(side_effect=lambda expr: URL if 'location' in expr else 'complete'),
            wait=AsyncMock(side_effect=AssertionError('No fixed wait')),
            add_handler=Mock(), remove_handler=Mock())

    async def test_complete_requested_page_returns_without_fixed_sleep(self):
        tab = self.page()
        with patch('scan_reads.asyncio.sleep', new=AsyncMock()) as sleep:
            result = await read_loaded_page(tab, URL)
        self.assertEqual(result, '<html>ready</html>')
        sleep.assert_not_awaited(); tab.wait.assert_not_awaited()

    async def test_old_document_and_wrong_query_are_never_returned(self):
        for current in ('https://bearbit.org/details.php?id=2', 'https://other.example/details.php?id=1'):
            tab = self.page()
            tab.evaluate.side_effect = lambda expr: current if 'location' in expr else 'complete'
            with self.subTest(current=current), self.assertRaises(TimeoutError):
                await read_loaded_page(tab, URL, timeout=.01)
            tab.get_content.assert_not_awaited()

    async def test_navigation_during_content_read_is_rejected(self):
        tab = self.page(); locations = iter((URL, 'https://bearbit.org/login.php'))
        last = [URL]
        def evaluate(expr):
            if 'location' not in expr: return 'complete'
            last[0] = next(locations, last[0]); return last[0]
        tab.evaluate.side_effect = evaluate
        with self.assertRaises(TimeoutError): await read_loaded_page(tab, URL, timeout=.01)
        tab.get_content.assert_awaited_once()

    async def test_loading_document_is_not_read_as_complete(self):
        tab = self.page()
        tab.evaluate.side_effect = lambda expr: URL if 'location' in expr else 'loading'
        with self.assertRaises(TimeoutError): await read_loaded_page(tab, URL, timeout=.01)
        tab.get_content.assert_not_awaited()

    async def test_default_port_and_site_cache_buster_keep_same_identity(self):
        tab = self.page()
        tab.evaluate.side_effect = lambda expr: 'https://bearbit.org:443/details.php?id=1&random=123' if 'location' in expr else 'complete'
        self.assertEqual(await read_loaded_page(tab, URL), '<html>ready</html>')

    async def test_challenge_is_waited_out_and_shutdown_does_not_start_navigation(self):
        tab = self.page(); tab.get_content.side_effect = ['challenge', '<html>ready</html>']
        with patch('scan_reads.asyncio.sleep', new=AsyncMock()):
            self.assertEqual(await read_loaded_page(tab, URL, is_challenge=lambda html: html=='challenge'), '<html>ready</html>')
        tab.get.reset_mock()
        self.assertIsNone(await read_loaded_page(tab, URL, stopped=lambda: True))
        tab.get.assert_not_awaited()

    async def test_navigation_timeout_and_callback_cleanup_are_bounded(self):
        tab = self.page()
        async def get(url): await asyncio.Event().wait()
        tab.get.side_effect = get
        wrapper = app.BrowserSessionWrapper(SimpleNamespace(main_tab=tab))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(await wrapper.get(URL, timeout=.01))
        tab.add_handler.assert_called_once(); tab.remove_handler.assert_called_once()


class EarlyHistoryTests(unittest.IsolatedAsyncioTestCase):
    def test_row_id_requires_same_host_and_one_listing_identity(self):
        def row(html): return BeautifulSoup(html, 'html.parser')
        self.assertEqual(known_row_id(row('<a href="details.php?id=12">x</a>'), 'https://bearbit.org'), '12')
        for html in ('<a href="https://other.example/details.php?id=12">x</a>',
                     '<a href="userdetails.php?id=12">x</a>',
                     '<a href="details.php?id=12&id=13">x</a>',
                     '<a href="details.php?id=12">x</a><a href="details.php?id=13">y</a>'):
            self.assertIsNone(known_row_id(row(html), 'https://bearbit.org'))

    async def test_normal_scan_skips_seen_row_before_detail_extraction(self):
        html = '<table>' + ''.join('<tr><td class="bb-titlecell"><a href="details.php?id='+tid+'">Example listing '+tid+'</a></td></tr>' for tid in ('1','2')) + '</table>'
        page = SimpleNamespace(get=AsyncMock(), get_content=AsyncMock(return_value=html))
        page.evaluate = AsyncMock(side_effect=lambda expr: (
            page.get.await_args.args[0] if 'location' in expr else 'complete'))
        browser = SimpleNamespace(get=AsyncMock(return_value=page), update_targets=AsyncMock())
        site = {'name':'BEARBIT','base_url':'https://bearbit.org','enable':True,
                'target_urls':[{'name':'normal','url':'/viewno18sbx.php','enable':True}]}
        extract = AsyncMock(return_value={'id':'2','title':'Example listing 2','download_url':'https://bearbit.org/download.php?id=2',
                                        'details_url':'https://bearbit.org/details.php?id=2','size_str':'1 GB'})
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            for name, value in (
                ('launch_any_browser', AsyncMock(return_value=browser)),
                ('ensure_site_logged_in', AsyncMock(return_value=True)),
                ('ensure_active_page', AsyncMock(return_value=page)),
                ('get_site_stats', AsyncMock(return_value='')),
                ('send_notify', AsyncMock()), ('save_data', Mock()),
                ('load_data', Mock(return_value={'1'})),
                ('extract_torrent_data', extract), ('is_fresh_and_racing', Mock(return_value=False))):
                stack.enter_context(patch.object(app, name, value))
            stack.enter_context(patch.object(app.asyncio, 'sleep', new=AsyncMock()))
            await app.scrape_site_search_nodriver({'SITE':[site]}, {}, [], threading.Event(), {})
        extract.assert_awaited_once()
        self.assertEqual(known_row_id(extract.await_args.args[0], site['base_url']), '2')


class BatchMappingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.seq = MappingStore(self.root/'seq.json'); self.batch = MappingStore(self.root/'batch.json')
        self.seq.initialize(); self.batch.initialize()
        self.flag = threading.Event()
        self.stack = contextlib.ExitStack(); self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(patch.object(app, 'stop_event', self.flag))
        self.stack.enter_context(patch.object(app, 'CFG', {'SITE':[{
            'name':'BEARBIT','base_url':'https://bearbit.org',
            'target_urls':[{'name':'normal','url':'https://bearbit.org/viewno18sbx.php','enable':True}]}]}))

    def updates(self):
        return [{'client_data':{'hash':digest,'client_type':'qbittorrent','name':'example','state':'seeding','ratio':2},
                 'web_data':{},'node_data':{'seedbox_host':'one','save_path':'/data',
                                          'verification_method':'live_qbittorrent_inventory'}} for digest in (A,B)]

    async def test_batch_matches_sequential_merge_and_writes_once(self):
        seed = {'torrents':[{'client_info':{'hash':A,'name':'old'}, 'source_site':'BEARBIT',
            'source_site_verified':True,'known_sites':['BEARBIT'], 'custom_protection':'preserve',
            'node_locations':[{'seedbox_host':'other','save_path':'/other','present':True,
                               'inventory_verified':True,'verification_method':'live_qbittorrent_inventory'}]}]}
        self.seq.write(copy.deepcopy(seed)); self.batch.write(copy.deepcopy(seed))
        with patch.object(app, 'MAPPING_FILE', str(self.seq.path)):
            for update in self.updates(): self.assertTrue(await app.add_or_update_torrent(**update))
        with patch.object(app, 'MAPPING_FILE', str(self.batch.path)), \
             patch.object(app, 'save_mapping', wraps=app.save_mapping) as save:
            self.assertTrue(await app.add_or_update_torrents(self.updates()))
        save.assert_awaited_once()
        self.assertEqual(self.seq.read(), self.batch.read())
        row=self.batch.read()['torrents'][0]
        self.assertTrue(row['source_site_verified']); self.assertEqual(row['custom_protection'],'preserve')
        self.assertEqual({loc['seedbox_host'] for loc in row['node_locations']}, {'one','other'})

    async def test_bad_update_or_shutdown_never_commits_partial_batch(self):
        before = self.batch.path.read_bytes()
        with patch.object(app, 'MAPPING_FILE', str(self.batch.path)):
            with self.assertRaises(ValueError):
                await app.add_or_update_torrents([self.updates()[0], {'client_data':{}}])
            self.assertEqual(self.batch.path.read_bytes(), before)
            self.flag.set()
            self.assertFalse(await app.add_or_update_torrents(self.updates()))
            self.assertEqual(self.batch.path.read_bytes(), before)

    async def test_qbit_validates_whole_inventory_before_using_batch(self):
        node = SimpleNamespace(name='one', is_connected=True, get_all_torrents_info=Mock(return_value=[{'hash':A},{'hash':B}]))
        with patch.object(app, 'add_or_update_torrents', new=AsyncMock(return_value=True)) as batch:
            self.assertTrue(await app.QbitNode.sync_to_mapping(node))
            batch.assert_awaited_once()
            batch.reset_mock(); node.get_all_torrents_info.return_value=[{'hash':A},{'hash':'bad'}]
            self.assertFalse(await app.QbitNode.sync_to_mapping(node)); batch.assert_not_awaited()
            node.get_all_torrents_info.return_value=[{'hash':A},{'hash':A}]
            self.assertFalse(await app.QbitNode.sync_to_mapping(node)); batch.assert_not_awaited()

    async def test_custom_mapper_keeps_its_existing_per_record_contract(self):
        node = SimpleNamespace(name='one', is_connected=True, get_all_torrents_info=Mock(return_value=[{'hash':A},{'hash':B}]))
        mapper=AsyncMock(return_value=True)
        with patch.object(app, 'add_or_update_torrents', new=AsyncMock()) as batch:
            self.assertTrue(await app.QbitNode.sync_to_mapping(node, mapper_func=mapper))
        self.assertEqual(mapper.await_count,2); batch.assert_not_awaited()
