import unittest
from unittest.mock import AsyncMock, patch

from auto_upload import UploadBlocked, UploadRejected, publication_failure
from upload_sites import BrowserSite, known_upload_rejection, upload_failure_detail


class UploadFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_server_failure_stays_uncertain(self):
        # Server failures can follow a partly completed POST: never treat an
        # unrecognized failure page as permission to submit again.
        adapter = BrowserSite('BITSUSE', AsyncMock())
        adapter.tab.evaluate.side_effect = [None, 'https://www.bitsuse.com/takeupload.php']
        adapter.tab.get_content.return_value = (
            '<title>Upload failed!</title><h1>Upload failed!</h1>'
            '<p>An unrecognized server error with token=secret</p>')
        with patch('upload_sites.asyncio.sleep', new=AsyncMock()):
            with self.assertRaises(UploadBlocked) as result:
                await adapter.submit({})
        self.assertNotIsInstance(result.exception, UploadRejected)
        failure = publication_failure(adapter, result.exception)
        self.assertEqual(failure['response_code'], 'upload_failed_unclassified')
        self.assertEqual(failure['stage'], 'await_result')
        self.assertNotIn('secret', str(failure))
        self.assertNotIn('secret', str(result.exception))

    async def test_bitsuse_browse_redirect_resolves_a_late_listing_without_reposting(self):
        adapter = BrowserSite('BITSUSE', AsyncMock())
        listing = {'torrent_id': '687121',
                   'details_url': 'https://www.bitsuse.com/bs_details.php?id=687121'}
        adapter.tab.evaluate.side_effect = [None, 'https://www.bitsuse.com/bs_browse.php']
        adapter.resolve_publication = AsyncMock(side_effect=[None, listing])
        with patch('upload_sites.asyncio.sleep', new=AsyncMock()) as sleep:
            result = await adapter.submit({'id': 'a' * 64})
        self.assertEqual(result, listing)
        self.assertEqual(adapter.resolve_publication.await_count, 2)
        self.assertEqual(adapter._publication_context['stage'], 'resolve_listing')
        self.assertEqual(adapter._publication_context['page_path'], '/bs_browse.php')
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [1, 5])
        adapter.tab.evaluate.assert_any_await(
            "document.getElementById('frmupload').requestSubmit()")

    async def test_dedbit_browse_redirect_uses_profile_recovery_once(self):
        adapter = BrowserSite('DEDBIT', AsyncMock())
        adapter.tab.evaluate.side_effect = [None, 'https://www.dedbit.com/browse.php']
        adapter.read_my_uploads = AsyncMock(return_value=[])
        adapter.check_duplicates = AsyncMock(return_value={'status': 'clear', 'complete': True})
        with patch('upload_sites.asyncio.sleep', new=AsyncMock()):
            with self.assertRaisesRegex(UploadBlocked, 'Publication result unconfirmed'):
                await adapter.submit({})
        adapter.read_my_uploads.assert_awaited_once()
        adapter.check_duplicates.assert_awaited_once_with({})
        self.assertEqual(adapter.tab.evaluate.await_count, 2)

    async def test_confirmed_title_limit_remains_explicit_rejection(self):
        error = known_upload_rejection(
            '<title>Upload failed!</title><h1>Upload failed!</h1>'
            '<p>Torrent name รับได้ไม่เกิน 80</p>')
        self.assertIsInstance(error, UploadRejected)
        self.assertEqual((error.code, error.title_limit), ('title_too_long', 80))

    async def test_failure_text_without_failure_heading_is_not_rejection(self):
        self.assertIsNone(known_upload_rejection(
            '<title>Upload</title><p>Upload failed! Torrent name รับได้ไม่เกิน 80</p>'))

    async def test_unknown_failure_detail_is_sanitized_and_bounded(self):
        filler = 'detail ' * 80
        adapter = BrowserSite('BITSUSE', AsyncMock())
        adapter.tab.evaluate.side_effect = [None, 'https://www.bitsuse.com/takeupload.php']
        adapter.tab.get_content.return_value = (
            '<title>Upload failed!</title><script>var secret="hidden-script"</script>'
            '<h1>Upload failed!</h1><p>Upload failed! token=secret '
            'https://www.bitsuse.com/takeupload.php?passkey=hidden-passkey ' + filler + '</p>')
        with patch('upload_sites.asyncio.sleep', new=AsyncMock()):
            with self.assertRaises(UploadBlocked):
                await adapter.submit({})
        context = adapter._publication_context
        self.assertEqual(context['response_code'], 'upload_failed_unclassified')
        self.assertIn('failure_detail', context)
        detail = context['failure_detail']
        self.assertLessEqual(len(detail), 200)
        self.assertNotIn('hidden-script', detail)
        self.assertNotIn('hidden-passkey', detail)
        self.assertNotIn('secret', detail)
        self.assertIn('[REDACTED]', detail)
        self.assertIn('[URL]', detail)
        failure = publication_failure(adapter, UploadBlocked('x'))
        self.assertEqual(failure['failure_detail'], detail)

    async def test_generic_failure_page_has_no_noisy_detail(self):
        adapter = BrowserSite('BITSUSE', AsyncMock())
        adapter.tab.evaluate.side_effect = [None, 'https://www.bitsuse.com/takeupload.php']
        adapter.tab.get_content.return_value = (
            '<title>Upload failed!</title><h1>Upload failed!</h1><p>Upload failed!</p>')
        with patch('upload_sites.asyncio.sleep', new=AsyncMock()):
            with self.assertRaises(UploadBlocked):
                await adapter.submit({})
        self.assertNotIn('failure_detail', adapter._publication_context)
        self.assertNotIn('failure_detail', publication_failure(adapter, UploadBlocked('x')))
        self.assertIsNone(upload_failure_detail(
            '<title>Upload failed!</title><h1>Upload failed!</h1>'))

    async def test_publication_failure_resanitizes_injected_detail(self):
        adapter = type('Adapter', (), {'_publication_context': {
            'response_code': 'upload_failed_unclassified', 'stage': 'await_result',
            'page_path': '/takeupload.php',
            'failure_detail': 'reason token=secret https://example.com/x\npassword=hidden'}})()
        failure = publication_failure(adapter, RuntimeError('token=secret'))
        self.assertNotIn('secret', str(failure))
        self.assertNotIn('hidden', str(failure))
        self.assertNotIn('example.com', str(failure))
        self.assertIn('[REDACTED]', failure['failure_detail'])
        self.assertIn('[URL]', failure['failure_detail'])

    async def test_diagnostics_only_accept_controlled_codes(self):
        adapter = type('Adapter', (), {'_publication_context': {
            'response_code': 'token=secret', 'page_path': '/takeupload.php?token=secret',
            'stage': 'token=secret'}})()
        failure = publication_failure(adapter, RuntimeError('token=secret'))
        self.assertEqual(failure['response_code'], 'unknown')
        self.assertEqual(failure['page_path'], 'unknown')
        self.assertNotIn('secret', str(failure))


if __name__ == '__main__':
    unittest.main()
