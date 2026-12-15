import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import main as app
from upload_runner import UploadSession, upload_browser_needs_images


class BlankPageTests(unittest.TestCase):
    def test_dedbit_public_user_list_cannot_establish_login(self):
        cfg = {'name': 'DEDBIT', 'username': 'example'}
        public = '<div>Active users - example</div><form action="takelogin.php"><input type="password"></form>'
        logout = '<a href="/logout.php">Sign out</a>'
        self.assertFalse(app._site_session_active(public, cfg))
        self.assertFalse(app._site_session_active(public + logout, cfg))
        self.assertFalse(app._site_session_active('Active users - example', cfg))
        self.assertTrue(app._site_session_active(logout + '<form action="profile.php"><input type="password"></form>', cfg))

    def test_reuses_initial_tab(self):
        browser = SimpleNamespace(get=AsyncMock(return_value='page'))
        page = asyncio.run(app.get_blank_page(browser))
        self.assertEqual(page, 'page')
        browser.get.assert_awaited_once_with('about:blank')


class UploadBrowserImageTests(unittest.TestCase):
    def test_images_are_off_without_an_ocr_site(self):
        target = SimpleNamespace(CFG={'SITE': [{'name': 'BEARBIT', 'enable': True}]})
        self.assertFalse(upload_browser_needs_images(target))

    def test_unlimitz_or_explicit_setting_enables_images(self):
        target = SimpleNamespace(CFG={'SITE': [{'name': 'UNLIMITZ', 'enable': True}]})
        self.assertTrue(upload_browser_needs_images(target))
        target.CFG = {'SITE': [{'name': 'BEARBIT', 'enable': True}],
                      'SETTING': {'browser_upload_images': True}}
        self.assertTrue(upload_browser_needs_images(target))


class UploadSessionTabTests(unittest.IsolatedAsyncioTestCase):
    def make_app(self, browser):
        sites = [
            {'name': name, 'enable': True, 'base_url': f'https://{name.lower()}.example',
             'target_urls': []}
            for name in ('BEARBIT', 'DEDBIT')
        ]
        return SimpleNamespace(
            CFG={'SITE': sites},
            launch_any_browser=AsyncMock(return_value=browser),
            ensure_site_logged_in=AsyncMock(return_value=True),
            kill_specific_browser=Mock(return_value=True),
            cleanup_profile=AsyncMock(return_value=True),
            kill_xvfb=Mock(),
        )

    async def test_sites_share_initial_tab_and_discard_old_form(self):
        page = SimpleNamespace(get=AsyncMock())
        browser = SimpleNamespace(get=AsyncMock(return_value=page))
        target = self.make_app(browser)
        session = UploadSession(target)
        with patch('upload_runner.BrowserSite', side_effect=lambda site, tab, **kw:
                   SimpleNamespace(site=site, tab=tab, form={'nonce': site})):
            first = await session.adapter('BEARBIT')
            second = await session.adapter('DEDBIT')
        browser.get.assert_awaited_once_with('about:blank')
        page.get.assert_awaited_once_with('about:blank')
        self.assertIs(first.tab, second.tab)
        self.assertIsNone(first.form)
        self.assertEqual(target.ensure_site_logged_in.await_count, 2)

    async def test_separate_tabs_remain_available_when_reuse_is_disabled(self):
        pages = [object(), object()]
        browser = SimpleNamespace(get=AsyncMock(side_effect=pages))
        target = self.make_app(browser)
        target.CFG['SETTING'] = {'browser_reuse_upload_tab': False}
        session = UploadSession(target)
        with patch('upload_runner.BrowserSite', side_effect=lambda site, tab, **kw:
                   SimpleNamespace(site=site, tab=tab, form='nonce')):
            first = await session.adapter('BEARBIT')
            second = await session.adapter('DEDBIT')
        self.assertEqual(browser.get.await_args_list,
                         [call('about:blank'), call('about:blank', new_tab=True)])
        self.assertIsNot(first.tab, second.tab)
        self.assertEqual(first.form, 'nonce')

    async def test_browser_launch_disables_images_for_normal_sites(self):
        browser = SimpleNamespace(get=AsyncMock(return_value=object()))
        target = self.make_app(browser)
        session = UploadSession(target, 'test_profile')
        with patch('upload_runner.BrowserSite', side_effect=lambda site, tab, **kw:
                   SimpleNamespace(site=site, tab=tab)):
            await session.adapter('BEARBIT')
        self.assertIs(target.launch_any_browser.await_args.kwargs['enable_images'], False)

    async def test_relaunching_browser_reuses_initial_tab_again(self):
        pages = [object(), object()]
        browser = SimpleNamespace(get=AsyncMock(side_effect=pages))
        target = self.make_app(browser)
        session = UploadSession(target)
        with patch('upload_runner.BrowserSite', side_effect=lambda site, tab, **kw:
                   SimpleNamespace(site=site, tab=tab)):
            await session.adapter('BEARBIT')
            session.browser = None
            dest = await session.adapter('DEDBIT')
        self.assertEqual(browser.get.await_args_list, [call('about:blank'), call('about:blank')])
        self.assertIs(dest.tab, pages[1])
        self.assertEqual(set(session.adapters), {'DEDBIT'})

    async def test_switching_back_preserves_adapter_without_relogin(self):
        page = SimpleNamespace(get=AsyncMock())
        browser = SimpleNamespace(get=AsyncMock(return_value=page))
        target = self.make_app(browser)
        session = UploadSession(target)
        with patch('upload_runner.BrowserSite', side_effect=lambda site, tab, **kw:
                   SimpleNamespace(site=site, tab=tab, form={'nonce': site})):
            source = await session.adapter('BEARBIT')
            dest = await session.adapter('DEDBIT')
            self.assertIs(await session.adapter('BEARBIT'), source)
            self.assertIsNone(dest.form)
            self.assertIs(await session.adapter('BEARBIT'), source)
        self.assertEqual(browser.get.await_count, 1)
        self.assertEqual(target.ensure_site_logged_in.await_count, 2)
        self.assertEqual(page.get.await_count, 2)

    async def test_same_site_keeps_current_form_and_dom(self):
        page = SimpleNamespace(get=AsyncMock())
        browser = SimpleNamespace(get=AsyncMock(return_value=page))
        target = self.make_app(browser)
        session = UploadSession(target)
        with patch('upload_runner.BrowserSite', return_value=SimpleNamespace(tab=page, form='nonce')):
            adapter = await session.adapter('BEARBIT')
            self.assertIs(await session.adapter('BEARBIT'), adapter)
        self.assertEqual(adapter.form, 'nonce')
        page.get.assert_not_awaited()

    async def test_failed_switch_does_not_login_or_create_destination_adapter(self):
        page = SimpleNamespace(get=AsyncMock(side_effect=RuntimeError('navigation failed')))
        browser = SimpleNamespace(get=AsyncMock(return_value=page))
        target = self.make_app(browser)
        session = UploadSession(target)
        with patch('upload_runner.BrowserSite', return_value=SimpleNamespace(tab=page, form='nonce')):
            await session.adapter('BEARBIT')
            with self.assertRaises(RuntimeError):
                await session.adapter('DEDBIT')
        self.assertEqual(browser.get.await_count, 1)
        self.assertEqual(target.ensure_site_logged_in.await_count, 1)
        self.assertEqual(set(session.adapters), {'BEARBIT'})
        self.assertEqual(session._active_site, 'BEARBIT')

    async def test_close_drops_shared_tab_reference(self):
        page = SimpleNamespace(get=AsyncMock())
        browser = SimpleNamespace(get=AsyncMock(return_value=page))
        target = self.make_app(browser)
        session = UploadSession(target)
        with patch('upload_runner.BrowserSite', return_value=SimpleNamespace(tab=page)):
            await session.adapter('BEARBIT')
            await session.close()
        self.assertIsNone(session._shared_tab)
        self.assertIsNone(session._active_site)
        self.assertEqual(session.adapters, {})


if __name__ == '__main__':
    unittest.main()
