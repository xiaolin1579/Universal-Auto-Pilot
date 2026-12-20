import contextlib
import io
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bs4 import BeautifulSoup

import main as app
from auto_upload import UploadBlocked
from cleaner_obligations import parse_obligation_page, sync_site
from torrent_metainfo import bencode, _extract_torrent_info_hash
from torrent_store import MappingStore

ORIGIN = 'https://bearbit.org'
AUTH = '<a href="/logout.php">Logout</a>'
A, B, C = ('a' * 40, 'b' * 40, 'c' * 40)


def vip_page(pending=True, banner=True):
    first = ('<tr><td><a href="details.php?id=1">Example prior download</a></td>'
             '<td><span class="bd pause">พัก</span></td></tr>' if pending else
             '<tr><td colspan="6" class="empty">ไม่มีไฟล์ค้างจากก่อนเป็น VIP</td></tr>')
    return (AUTH + '<div id="myhr"><h1>สถานะ Hit &amp; Run ของฉัน</h1>'
            + ('<div class="vipbox">คุณเป็น VIP</div>' if banner else '')
            + '<div class="lhead">ไฟล์ที่โหลดไว้ก่อนเป็น VIP และยัง seed ไม่ครบ</div>'
            '<table class="t"><tr><th>ไฟล์</th><th>สถานะ</th></tr>' + first + '</table>'
            '<div class="lhead">ไฟล์ที่โหลดระหว่างเป็น VIP (ยกเว้น H&amp;R แล้ว)</div>'
            '<div class="muted">ไม่มีภาระต้อง seed · แสดง 20 ไฟล์</div>'
            '<table class="t"><tr><th>ไฟล์</th><th>สถานะ</th></tr>'
            '<tr><td><a href="details.php?id=2">Example exempt download</a></td>'
            '<td><span class="bd ok">กำลัง seed อยู่</span> <span class="muted">ยกเว้น</span></td></tr>'
            '<tr><td colspan="4">และอีก <b>733</b> ไฟล์</td></tr></table></div>')


class VipParserTests(unittest.TestCase):
    def parse(self, html):
        return parse_obligation_page('BEARBIT', 'hr', html, ORIGIN + '/myhr.php')

    def test_paused_pre_vip_is_required_and_exempt_sample_is_not_required(self):
        page = self.parse(vip_page())
        self.assertEqual(page.required, {'1'})
        self.assertEqual(page.exempt, {'2'})

    def test_empty_pre_vip_table_does_not_make_the_entire_page_empty(self):
        page = self.parse(vip_page(False).encode('ascii', 'xmlcharrefreplace').decode())
        self.assertEqual(page.required, set())
        self.assertEqual(page.exempt, {'2'})

    def test_exempt_section_survives_absence_of_current_vip_banner(self):
        self.assertEqual(self.parse(vip_page(banner=False)).exempt, {'2'})

    def test_badge_status_does_not_depend_on_html_quote_style(self):
        for css, status in [('bd hit', 'danger'), ('bd warn', 'warning'), ('bd pause', 'warning')]:
            row = BeautifulSoup('<tr><td><span class="' + css + '">Status</span></td></tr>', 'html.parser')
            self.assertEqual(app.extract_hr_status(row), status)

    def test_non_vip_guardian_tables_are_not_treated_as_hr_obligations(self):
        html = (AUTH + '<div id="myhr"><h1>สถานะ Hit &amp; Run ของฉัน</h1>'
                '<div class="lhead">ไฟล์ขาดคนปล่อยที่คุณช่วยอยู่สัปดาห์นี้ (122 ไฟล์)</div>'
                '<table class="t"><tr><th>ไฟล์</th></tr>'
                '<tr><td><a href="details.php?id=100">Guardian this week</a></td></tr></table>'
                '<div class="lhead">ไฟล์ขาดคนปล่อยที่คุณเคยโหลดจบ แต่ตอนนี้ไม่ได้ปล่อย</div>'
                '<table class="t"><tr><th>ไฟล์</th></tr>'
                '<tr><td><a href="details.php?id=101">Guardian not seeding</a></td></tr></table>'
                '<div class="lhead">ไฟล์ที่ยัง seed ไม่ครบ (H&amp;R ค้าง 0 / เพดาน 18 รายการ)</div>'
                '<table class="t"><tr><th>ไฟล์</th></tr>'
                '<tr><td><a href="details.php?id=4137487">FC2PPV-4137487</a></td></tr></table></div>')
        page = self.parse(html)
        self.assertEqual(page.required, {'4137487'})
        self.assertIsNone(page.exempt)

    def test_unknown_vip_layout_missing_badge_conflicts_and_truncated_required_table_fail(self):
        for html in (AUTH + '<div class="vipbox">VIP</div>',
                     vip_page().replace('>ยกเว้น</span>', '>ไม่ทราบ</span>'),
                     vip_page().replace('>ยกเว้น</span>', '>ไม่ได้ยกเว้น</span>'),
                     vip_page().replace('details.php?id=2', 'details.php?id=1'),
                     vip_page().replace('Example prior download', 'และอีก 5 ไฟล์'),
                     vip_page().replace('details.php?id=1', 'unidentified.php'),
                     vip_page() + '<a href="?offset=" rel="next">Next</a>',
                     vip_page().replace('ก่อนเป็น VIP และยัง seed ไม่ครบ', 'ไม่ทราบประเภท')):
            with self.subTest(html_length=len(html)), self.assertRaises(UploadBlocked):
                self.parse(html)


class VipFixture:
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.store = MappingStore(Path(temp.name) / 'mapping.json'); self.store.initialize()
        self.store.record_required_snapshot('BEARBIT', 'hr', ['1', '2', '3'])
        for tid, digest in [('1', A), ('2', B), ('3', C)]:
            self.store.bind_obligation_listing('BEARBIT', tid, digest)
        self.store.record_required_snapshot('BEARBIT', 'quest_seed', [])
        self.store.finalize_required_snapshot('BEARBIT', 'quest_seed')

    def scoped(self, required=('1',), clear=('2',)):
        self.store.record_required_snapshot('BEARBIT', 'hr', required, 900, clear)
        return self.store.finalize_required_snapshot('BEARBIT', 'hr')


class VipStoreTests(VipFixture, unittest.TestCase):
    def test_only_explicit_exemption_clears_and_unlisted_required_stays_protected(self):
        self.assertTrue(self.scoped())
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'PROTECTED')
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'NORMAL')
        self.assertEqual(self.store.protection_status(C, ['BEARBIT']), 'PROTECTED')
        self.assertEqual(self.store.protection_status('d' * 40, ['BEARBIT']), 'UNKNOWN')
        self.assertTrue(self.store.read()['site_records']['BEARBIT:1']['legacy_state']['hr'])
        self.assertFalse(self.store.read()['site_records']['BEARBIT:2']['legacy_state']['hr'])

    def test_omitted_previously_clear_listing_does_not_receive_new_clear_proof(self):
        self.store.record_required_snapshot('BEARBIT', 'hr', [])
        self.store.finalize_required_snapshot('BEARBIT', 'hr')
        self.scoped()
        self.assertEqual(self.store.protection_status(C, ['BEARBIT']), 'UNKNOWN')

    def test_unfinalized_scope_cannot_authorize_removal(self):
        self.store.record_required_snapshot('BEARBIT', 'hr', ['1'], 900, ['2'])
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'UNKNOWN')
        self.store.finalize_required_snapshot('BEARBIT', 'hr')
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'NORMAL')

    def test_quest_and_manual_holds_remain_protected(self):
        self.scoped()
        self.store.record_required_snapshot('BEARBIT', 'quest_seed', ['2'])
        self.store.finalize_required_snapshot('BEARBIT', 'quest_seed')
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'PROTECTED')
        self.store.record_required_snapshot('BEARBIT', 'quest_seed', [])
        self.store.finalize_required_snapshot('BEARBIT', 'quest_seed')
        self.store.set_manual_hold('BEARBIT', '2', True)
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'PROTECTED')

    def test_unresolved_pre_vip_listing_and_failed_refresh_block_clearance(self):
        self.store.record_required_snapshot('BEARBIT', 'hr', ['4'], 900, ['2'])
        self.assertFalse(self.store.finalize_required_snapshot('BEARBIT', 'hr'))
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'UNKNOWN')
        self.store.bind_obligation_listing('BEARBIT', '4', A)
        self.assertTrue(self.store.finalize_required_snapshot('BEARBIT', 'hr'))
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'NORMAL')
        self.store.record_failure('BEARBIT', 'hr')
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'UNKNOWN')

    def test_conflicting_scope_is_rejected_without_writing(self):
        before = self.store.path.read_bytes()
        with self.assertRaises(ValueError):
            self.scoped(clear=('1',))
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_later_legacy_save_does_not_turn_old_hr_marker_into_manual_hold(self):
        self.store.update(lambda d: d['site_records']['BEARBIT:2']['legacy_state'].update(status='PROTECTED'))
        self.scoped()
        view = self.store.site_view('BEARBIT')
        self.store.save_site_view('BEARBIT', view)
        self.assertEqual(view['2']['status'], 'COMPLETED')
        self.assertFalse(self.store.read()['site_records']['BEARBIT:2'].get('manual_hold'))
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'NORMAL')

    def test_expired_scope_and_duplicate_hash_with_required_listing_remain_blocked(self):
        self.scoped()
        self.store.update(lambda d: d['site_sync']['BEARBIT']['hr'].update(
            expires_at='2000-01-01T00:00:00+00:00'))
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'UNKNOWN')
        self.store.update(lambda d: d['site_records']['BEARBIT:1'].update(infohash=B))
        self.scoped()
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'PROTECTED')


class VipSyncTests(VipFixture, unittest.IsolatedAsyncioTestCase):
    def application(self):
        async def call(method, *args):
            return getattr(self.store, method)(*args)
        return SimpleNamespace(_store_call=call, _mapping_store=lambda: self.store)

    async def test_cleaner_collector_excludes_exempt_and_preserves_unlisted(self):
        async def open_page(url):
            return (AUTH + '<ul class="bbx-qlist"></ul>' if 'mybonus.php' in url else vip_page()), url
        adapter = SimpleNamespace(site='BEARBIT', origin=ORIGIN,
            open=AsyncMock(side_effect=open_page), download_listing=AsyncMock())
        with contextlib.redirect_stdout(io.StringIO()):
            result = await sync_site(self.application(), adapter)
        self.assertEqual(result['hr']['required'], 1)
        self.assertEqual(result['hr']['exempt'], 1)
        self.assertEqual(result['hr']['scope'], 'explicit_listings')
        adapter.download_listing.assert_not_awaited()
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'NORMAL')
        self.assertEqual(self.store.protection_status(C, ['BEARBIT']), 'PROTECTED')

    async def test_vip_collector_binds_visible_exemption_when_another_listing_times_out(self):
        # Both explicit exemptions start without a local hash binding.
        page = vip_page(pending=False).replace(
            '<tr><td colspan="4">', '<tr><td><a href="details.php?id=4">Other sample</a></td>'
            '<td><span>ยกเว้น</span></td></tr><tr><td colspan="4">')
        self.store.update(lambda d: d['site_records']['BEARBIT:2'].update(infohash=None))
        content = bencode({b'info': {b'name': b'file', b'length': 1, b'piece length': 1, b'pieces': b'x'*20}})
        digest = _extract_torrent_info_hash(content)
        adapter = SimpleNamespace(site='BEARBIT', origin=ORIGIN,
            open=AsyncMock(return_value=(page, ORIGIN + '/myhr.php')),
            download_listing=AsyncMock(side_effect=[TimeoutError(), content]))
        with contextlib.redirect_stdout(io.StringIO()):
            result = await sync_site(self.application(), adapter, kinds=('hr',))
        self.assertEqual(result['hr']['exempt_bound'], 1)
        self.assertEqual(result['hr']['exempt_unbound'], 1)
        self.assertEqual(self.store.protection_status(digest, ['BEARBIT']), 'NORMAL')
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'UNKNOWN')
        self.assertEqual(self.store.protection_status(C, ['BEARBIT']), 'PROTECTED')
        self.assertEqual([call.args[0] for call in adapter.download_listing.await_args_list],
                         [ORIGIN + '/details.php?id=4', ORIGIN + '/details.php?id=2'])

    async def test_legacy_vip_sync_never_runs_absence_cleanup_or_downloads(self):
        page = SimpleNamespace(get=AsyncMock(), get_content=AsyncMock(return_value=vip_page()),
            evaluate=AsyncMock(return_value=ORIGIN + '/myhr.php'))
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(patch.object(app, '_store_call', self.application()._store_call))
            stack.enter_context(patch.object(app.asyncio, 'sleep', new=AsyncMock()))
            stack.enter_context(patch.object(app, 'send_notify', new=AsyncMock()))
            cleanup = stack.enter_context(patch.object(app, 'perform_hr_cleanup', new=AsyncMock()))
            download = stack.enter_context(patch.object(app, 'trigger_download_if_needed', new=AsyncMock()))
            await app.sync_hr_with_web('BEARBIT', page, ORIGIN, SimpleNamespace())
        cleanup.assert_not_awaited(); download.assert_not_awaited()
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'PROTECTED')
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'NORMAL')
        self.assertEqual(self.store.protection_status(C, ['BEARBIT']), 'PROTECTED')

    async def test_failed_vip_pagination_keeps_previously_required_exempt_listing(self):
        async def open_page(url):
            if 'page=2' in url:
                raise TimeoutError()
            return (AUTH + '<ul class="bbx-qlist"></ul>' if 'mybonus.php' in url else
                    vip_page() + '<a href="myhr.php?page=2">Next</a>'), url
        adapter = SimpleNamespace(site='BEARBIT', origin=ORIGIN,
            open=AsyncMock(side_effect=open_page), download_listing=AsyncMock())
        with contextlib.redirect_stdout(io.StringIO()):
            result = await sync_site(self.application(), adapter)
        self.assertEqual(result['hr']['status'], 'failed')
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'PROTECTED')

    async def test_expired_vip_continues_required_tasks_without_global_absence_cleanup(self):
        self.store.update(lambda d: [r['legacy_state'].update(status='PROTECTED')
                                    for r in d['site_records'].values()])
        page = SimpleNamespace(get=AsyncMock(), get_content=AsyncMock(return_value=vip_page(banner=False)),
            evaluate=AsyncMock(return_value=ORIGIN + '/myhr.php'))
        node = SimpleNamespace(name='test', is_torrent_exists=Mock(return_value=True))
        async def load(site): return self.store.site_view(site)
        async def save(site, view): self.store.save_site_view(site, view)
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            for name, value in (
                    ('_store_call', self.application()._store_call),
                    ('async_load_db', load), ('async_save_db', save),
                    ('send_notify', AsyncMock())):
                stack.enter_context(patch.object(app, name, value))
            stack.enter_context(patch.object(app.asyncio, 'sleep', new=AsyncMock()))
            cleanup = stack.enter_context(patch.object(app, 'perform_hr_cleanup', new=AsyncMock()))
            observe = stack.enter_context(patch.object(app, '_record_obligation_observation', new=AsyncMock()))
            await app.sync_hr_with_web('BEARBIT', page, ORIGIN, SimpleNamespace(active_nodes=[(node, {})]))
        node.is_torrent_exists.assert_called_once_with(A)
        cleanup.assert_not_awaited(); observe.assert_not_awaited()
        self.assertEqual(self.store.protection_status(A, ['BEARBIT']), 'PROTECTED')
        self.assertEqual(self.store.protection_status(B, ['BEARBIT']), 'NORMAL')
        self.assertEqual(self.store.protection_status(C, ['BEARBIT']), 'PROTECTED')


if __name__ == '__main__':
    unittest.main()
