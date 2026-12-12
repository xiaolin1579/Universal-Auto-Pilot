import asyncio
import contextlib
import copy
import io
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from websockets.exceptions import ConnectionClosedError

from auto_upload import UploadBlocked, UploadRejected
from torrent_metainfo import _extract_torrent_info_hash
from upload_browser_recovery import BrowserPreparationTimeout, browser_disconnected
from upload_runner import UploadSession
import test_single_cycle as fixtures


def disconnected():
    return ConnectionClosedError(None, None)


class SessionRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack(); self.addCleanup(self.stack.close)
        self.output = io.StringIO()
        self.stack.enter_context(contextlib.redirect_stdout(self.output))
        self.pages = [SimpleNamespace(get=AsyncMock()), SimpleNamespace(get=AsyncMock())]
        self.browsers = [SimpleNamespace(get=AsyncMock(return_value=page),
                                        _process=SimpleNamespace(returncode=None)) for page in self.pages]
        self.app = SimpleNamespace(CFG={'SITE': [
            {'name': site, 'enable': True, 'target_urls': []} for site in ('BEARBIT', 'DEDBIT')]},
            launch_any_browser=AsyncMock(side_effect=self.browsers),
            ensure_site_logged_in=AsyncMock(return_value=True),
            kill_specific_browser=Mock(return_value=True),
            cleanup_profile=AsyncMock(return_value=True), kill_xvfb=Mock())
        self.stack.enter_context(patch('upload_runner.BrowserSite',
            side_effect=lambda site, tab, **kw: SimpleNamespace(site=site, tab=tab, form={'nonce': 'old'})))
        self.session = UploadSession(self.app)

    async def test_read_failure_drops_all_cached_adapters_before_next_browser(self):
        old = await self.session.adapter('BEARBIT')
        self.assertTrue(await self.session.connection_failed(disconnected()))
        self.assertEqual(self.session.adapters, {})
        self.assertIsNone(self.session._shared_tab)
        new = await self.session.adapter('DEDBIT')
        self.assertIsNot(new.tab, old.tab)
        self.assertEqual(self.app.launch_any_browser.await_count, 2)
        self.app.cleanup_profile.assert_awaited_once()
        self.app.kill_xvfb.assert_called_once()

    async def test_only_constructor_login_navigation_is_retried_once(self):
        self.app.ensure_site_logged_in.side_effect = [disconnected(), True]
        adapter = await self.session.adapter('BEARBIT')
        self.assertIs(adapter.tab, self.pages[1])
        self.assertEqual(self.app.ensure_site_logged_in.await_count, 2)
        self.assertEqual(self.app.launch_any_browser.await_count, 2)

    async def test_cached_adapter_with_closed_socket_is_replaced_before_reuse(self):
        old = await self.session.adapter('BEARBIT')
        old.tab.socket = SimpleNamespace(close_code=1006)
        new = await self.session.adapter('BEARBIT')
        self.assertIsNot(new.tab, old.tab)
        self.assertEqual(self.app.launch_any_browser.await_count, 2)

    async def test_exited_process_is_detected_and_logged_without_exception_body(self):
        await self.session.adapter('BEARBIT')
        self.browsers[0]._process.returncode = -9
        await self.session.adapter('DEDBIT')
        self.assertIn('chrome_exited', self.output.getvalue())
        self.assertEqual(self.app.launch_any_browser.await_count, 2)

    async def test_repeated_disconnect_trips_budget_and_does_not_spawn_per_source(self):
        self.app.ensure_site_logged_in.side_effect = disconnected()
        with self.assertRaises(UploadBlocked):
            await self.session.adapter('BEARBIT')
        for _ in range(10):
            with self.assertRaises(UploadBlocked):
                await self.session.adapter('DEDBIT')
        self.assertTrue(self.session._web_unavailable)
        self.assertEqual(self.app.launch_any_browser.await_count, 2)
        self.assertEqual(self.app.kill_specific_browser.call_count, 2)
        self.assertIn('browser_unavailable', self.output.getvalue())

    async def test_cleanup_failure_blocks_relaunch_and_retains_browser_reference(self):
        await self.session.adapter('BEARBIT')
        self.app.kill_specific_browser.return_value = False
        await self.session.connection_failed(disconnected())
        with self.assertRaises(UploadBlocked):
            await self.session.adapter('DEDBIT')
        self.assertIs(self.session.browser, self.browsers[0])
        self.app.cleanup_profile.assert_not_awaited()
        self.assertEqual(self.app.launch_any_browser.await_count, 1)

    async def test_profile_cleanup_failure_also_blocks_relaunch(self):
        await self.session.adapter('BEARBIT')
        self.app.cleanup_profile.return_value = False
        await self.session.connection_failed(disconnected())
        self.assertTrue(self.session._web_unavailable)
        self.app.kill_xvfb.assert_not_called()
        self.assertEqual(self.app.launch_any_browser.await_count, 1)

    async def test_website_rejection_and_timeout_do_not_restart_browser(self):
        await self.session.adapter('BEARBIT')
        for error in (UploadRejected('title_too_long', 80), TimeoutError(), ValueError('invalid form')):
            self.assertFalse(await self.session.connection_failed(error))
        self.app.kill_specific_browser.assert_not_called()

    async def test_stalled_login_is_cancelled_before_a_single_replacement_is_started(self):
        cancelled = asyncio.Event()
        async def login(tab, config):
            if tab is self.pages[0]:
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            self.assertTrue(cancelled.is_set())
            self.app.kill_specific_browser.assert_called_once()
            return True
        self.app.ensure_site_logged_in.side_effect = login
        with patch('upload_runner.SESSION_PREPARE_TIMEOUT_SECONDS', .02):
            adapter = await self.session.adapter('BEARBIT')
        self.assertIs(adapter.tab, self.pages[1])
        self.assertEqual(self.app.launch_any_browser.await_count, 2)
        self.assertIn('session_timeout', self.output.getvalue())
        self.assertIn('cookies_and_login', self.output.getvalue())

    async def test_cookie_loading_deadline_cancels_before_navigation_and_recovers(self):
        import main
        cancelled = asyncio.Event()
        async def cookies(*args):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        async def login(tab, config):
            if tab is self.pages[0]:
                return await main.ensure_site_logged_in(tab, {**config, 'base_url':'https://bearbit.org'})
            return True
        self.app.ensure_site_logged_in.side_effect = login
        with patch.object(main, 'load_cookies_to_browser', new=AsyncMock(side_effect=cookies)), \
                patch('upload_runner.SESSION_PREPARE_TIMEOUT_SECONDS', .02):
            await self.session.adapter('BEARBIT')
        self.assertTrue(cancelled.is_set())
        self.pages[0].get.assert_not_awaited()
        self.app.kill_specific_browser.assert_called_once()

    async def test_partial_browser_launch_is_cleaned_even_before_browser_is_returned(self):
        cancelled = asyncio.Event()
        async def launch(*args, **kwargs):
            if self.app.launch_any_browser.await_count == 1:
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            self.assertTrue(cancelled.is_set())
            self.app.kill_specific_browser.assert_called_once()
            self.app.cleanup_profile.assert_awaited_once()
            return self.browsers[1]
        self.app.launch_any_browser.side_effect = launch
        with patch('upload_runner.SESSION_PREPARE_TIMEOUT_SECONDS', .02):
            adapter = await self.session.adapter('BEARBIT')
        self.assertIs(adapter.tab, self.pages[1])
        self.assertIn('launch_browser', self.output.getvalue())

    async def test_initial_blank_tab_wait_is_bounded(self):
        cancelled = asyncio.Event()
        async def blank(*args, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.browsers[0].get.side_effect = blank
        with patch('upload_runner.SESSION_PREPARE_TIMEOUT_SECONDS', .02):
            adapter = await self.session.adapter('BEARBIT')
        self.assertTrue(cancelled.is_set())
        self.assertIs(adapter.tab, self.pages[1])
        self.assertIn('open_tab', self.output.getvalue())

    async def test_site_switch_timeout_discards_cached_forms_before_retry(self):
        source = await self.session.adapter('BEARBIT')
        async def blank(*args, **kwargs):
            await asyncio.Event().wait()
        source.tab.get.side_effect = blank
        with patch('upload_runner.SESSION_PREPARE_TIMEOUT_SECONDS', .02):
            destination = await self.session.adapter('DEDBIT')
        self.assertIs(destination.tab, self.pages[1])
        self.assertEqual(set(self.session.adapters), {'DEDBIT'})
        self.assertIn('switch_site', self.output.getvalue())

    async def test_repeated_preparation_timeouts_exhaust_budget_and_do_not_retry_per_job(self):
        cancelled = []
        async def login(tab, config):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(tab)
        self.app.ensure_site_logged_in.side_effect = login
        with patch('upload_runner.SESSION_PREPARE_TIMEOUT_SECONDS', .02):
            for _ in range(6):
                with self.assertRaises(UploadBlocked):
                    await self.session.adapter('BEARBIT')
        self.assertEqual(len(cancelled), 2)
        self.assertEqual(self.app.launch_any_browser.await_count, 2)
        self.assertEqual(self.app.kill_specific_browser.call_count, 2)
        self.assertTrue(self.session._web_unavailable)

    async def test_cleanup_timeout_retains_pending_cleanup_and_refuses_replacement(self):
        async def blocked(*args, **kwargs):
            await asyncio.Event().wait()
        self.app.ensure_site_logged_in.side_effect = blocked
        self.app.cleanup_profile.side_effect = blocked
        with patch('upload_runner.SESSION_PREPARE_TIMEOUT_SECONDS', .02), \
                patch('upload_runner.SESSION_CLEANUP_TIMEOUT_SECONDS', .02):
            with self.assertRaises(UploadBlocked):
                await self.session.adapter('BEARBIT')
        self.assertEqual(self.app.launch_any_browser.await_count, 1)
        self.assertTrue(self.session._cleanup_pending)
        self.assertTrue(self.session._web_unavailable)
        self.app.kill_xvfb.assert_not_called()
        self.app.cleanup_profile.side_effect = None
        self.app.cleanup_profile.return_value = True
        await self.session.close()
        self.assertFalse(self.session._cleanup_pending)
        self.app.kill_xvfb.assert_called_once()

    async def test_external_cancellation_cleans_up_and_propagates_without_retry(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def login(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.app.ensure_site_logged_in.side_effect = login
        task = asyncio.create_task(self.session.adapter('BEARBIT'))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(cancelled.is_set())
        self.assertEqual(self.app.launch_any_browser.await_count, 1)
        self.app.cleanup_profile.assert_awaited_once()
        self.assertTrue(self.session._web_unavailable)

    def test_transport_recognizer_follows_wrapped_source_errors(self):
        error = UploadBlocked('destination form: ConnectionClosedError')
        error.__context__ = disconnected()
        self.assertTrue(browser_disconnected(error))
        self.assertTrue(browser_disconnected(ConnectionError('Connection closed')))
        self.assertTrue(browser_disconnected(ConnectionRefusedError("Connect call failed ('127.0.0.1', 1234)")))
        self.assertFalse(browser_disconnected(ValueError('ConnectionClosedError in page text')))
        self.assertTrue(browser_disconnected(BrowserPreparationTimeout()))
        self.assertFalse(browser_disconnected(TimeoutError()))


class CycleRecoveryTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.SingleCycleTests.setUp
    prepare = fixtures.SingleCycleTests.prepare
    job = fixtures.SingleCycleTests.job
    run_round = fixtures.SingleCycleTests.run_round

    async def test_disconnect_after_submit_stays_uncertain_without_replaying_post(self):
        self.prepare()
        error = disconnected()
        self.site.submit.side_effect = error
        self.session.connection_failed = AsyncMock(return_value=True)
        await self.run_round()
        self.assertEqual(self.job()['state'], 'publication_uncertain')
        self.session.connection_failed.assert_awaited_once_with(error)
        await self.run_round()
        self.assertEqual(self.site.submit.await_count, 1)
        self.assertEqual(self.client.calls['add'], 0)

    async def test_timeout_after_submit_never_replays_the_upload_post(self):
        self.prepare()
        self.site.submit.side_effect = BrowserPreparationTimeout('session interrupted after submit')
        self.session.connection_failed = AsyncMock(return_value=True)
        await self.run_round()
        self.assertEqual(self.job()['state'], 'publication_uncertain')
        await self.run_round()
        self.assertEqual(self.site.submit.await_count, 1)
        self.assertEqual(self.client.calls['add'], 0)

    async def test_browser_budget_skips_web_jobs_but_finishes_client_only_recheck(self):
        first = self.prepare()
        second = copy.deepcopy(first)
        canonical = self.root / 'canonical.torrent'; canonical.write_bytes(self.canonical)
        second.update(id='f' * 64, state='rechecking',
            target_hash=_extract_torrent_info_hash(self.canonical),
            canonical_artifact=str(canonical), recheck_observed=True,
            listing={'torrent_id': '20', 'details_url': 'https://www.bitsuse.com/bs_details.php?id=20'})
        self.store.update(lambda d: d['upload_jobs'].update({second['id']: second}))
        self.cfg['max_jobs_per_cycle'] = 5
        self.client.added = True; self.client.phases = ['pausedUP']
        self.session._web_unavailable = True
        await self.run_round()
        self.assertEqual(self.ledger.get(first['id'])['state'], 'prepared')
        self.assertEqual(self.ledger.get(second['id'])['state'], 'seeding')
        self.session.adapter.assert_not_awaited()
        self.site.submit.assert_not_awaited()
        self.assertEqual(self.client.calls['add'], 0)
        self.assertEqual(self.client.calls['resume'], 1)
        self.assertEqual(self.events[-1]['status'], 'browser_unavailable')


if __name__ == '__main__':
    unittest.main()
