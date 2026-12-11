import copy
from datetime import timedelta
import unittest

from auto_upload import UploadBlocked
from torrent_store import stamp, utcnow
from upload_notifications import message_for
from upload_ownership import uploader_ownership, confirmed_other_duplicate
from test_duplicate_recovery import RecoveryFixture
import test_single_cycle as cycle_fixtures


ORIGIN = 'https://www.dedbit.com'
URL = ORIGIN + '/details.php?id=123'
LISTING = {'torrent_id': '123', 'details_url': URL}
AUTH = '<a href="logout.php">Logout</a>'
HEADER = ('<div id="header"><div id="userinfo"><table><tr><td>Welcome back, '
          '<a href="userdetails.php?id=10">Account</a></td></tr></table></div></div>')


def owner_page(uid='20'):
    return (AUTH + HEADER + '<table class="detailsinfo"><tr><td>by '
            '<a href="userdetails.php?id=' + uid + '">Uploader</a></td></tr></table>'
            '<table><tr><td>Thanks by: <a href="userdetails.php?id=10">Account</a></td></tr>'
            '<tr><td>#123 by <a href="userdetails.php?id=30">Commenter</a></td></tr></table>')


def proof(status='other'):
    now = utcnow()
    return {'status': status, 'method': 'authenticated_uploader_uid',
            'checked_at': stamp(now), 'expires_at': stamp(now + timedelta(seconds=300))}


class OwnershipTests(unittest.TestCase):
    def test_actual_detailsinfo_uploader_is_distinct_from_account_thanks_and_comments(self):
        self.assertEqual(uploader_ownership('DEDBIT', owner_page(), URL, LISTING), 'other')
        self.assertEqual(uploader_ownership('DEDBIT', owner_page('10'), URL, LISTING), 'own')

    def test_labelled_uploader_and_cookie_identity_work_without_welcome_header(self):
        html = AUTH + '<dl><dt>Uploaded by:</dt><dd><a href="userdetails.php?id=20">Uploader</a></dd></dl>'
        self.assertEqual(uploader_ownership('DEDBIT', html, URL, LISTING, '10'), 'other')
        self.assertEqual(uploader_ownership('DEDBIT', html, URL, LISTING), 'unknown')

    def test_anonymous_missing_ambiguous_foreign_or_wrong_page_owner_is_unknown(self):
        for html in (AUTH + HEADER, owner_page().replace('>Uploader</a>', '>Uploader</a><a href="userdetails.php?id=40">Other</a>'),
                     owner_page().replace('userdetails.php?id=20', 'https://other.example/userdetails.php?id=20'),
                     owner_page().replace(AUTH, ''),
                     owner_page().replace('id="header"', 'id="description"'),
                     owner_page() + '<input type="password">',
                     owner_page().replace('by <a href="userdetails.php?id=20">Uploader</a>', 'Anonymous')):
            self.assertEqual(uploader_ownership('DEDBIT', html, URL, LISTING), 'unknown')
        self.assertEqual(uploader_ownership('DEDBIT', owner_page(), URL, LISTING, '99'), 'unknown')
        self.assertEqual(uploader_ownership('DEDBIT', owner_page(), ORIGIN + '/details.php?id=124', LISTING), 'unknown')

    def test_possible_incomplete_stale_or_unknown_ownership_never_cancels(self):
        evidence = {'status': 'duplicate', 'complete': True,
                    'method': 'authenticated_search_and_payload', 'ownership': proof()}
        self.assertTrue(confirmed_other_duplicate(evidence))
        for change in ({'status': 'possible_duplicate'}, {'complete': False},
                       {'ownership': proof('own')}, {'ownership': proof('unknown')},
                       {'ownership': {**proof(), 'expires_at': '2000-01-01T00:00:00+00:00'}},
                       {'ownership': []}, {'method': 'unverified'}):
            self.assertFalse(confirmed_other_duplicate({**evidence, **change}))


class CancellationTests(RecoveryFixture, unittest.TestCase):
    def confirmed(self):
        job = self.ledger.get(self.key)
        evidence = {**job['duplicate_check'], 'method': 'authenticated_search_and_payload', 'ownership': proof()}
        self.ledger.record_check(self.key, job, evidence)
        return self.ledger.get(self.key)

    def test_cancellation_changes_only_queue_entry_and_preserves_protection_and_files(self):
        job = self.confirmed()
        self.store.save_site_view('BEARBIT', {'1': {'hash': self.live['hash']}})
        self.store.set_manual_hold('BEARBIT', '1', True)
        before = self.store.read()
        artifacts = {str(p): p.read_bytes() for p in self.root.rglob('*.torrent')}
        result = self.ledger.cancel_other_duplicate(self.key, job)
        self.assertEqual(result['state'], 'cancelled')
        self.assertEqual(result['cancellation']['reason'], 'duplicate_existing_other_uploader')
        self.assertIsNone(result.get('listing')); self.assertIsNone(result.get('target_hash'))
        after = self.store.read()
        self.assertEqual(before['site_records'], after['site_records'])
        self.assertEqual(before['torrents'], after['torrents'])
        self.assertEqual(before['content_groups'], after['content_groups'])
        self.assertEqual(artifacts, {str(p): p.read_bytes() for p in self.root.rglob('*.torrent')})
        self.assertIn('ยกเลิกงานซ้ำของผู้อื่น', message_for(result))
        self.assertIn('cancellation', self.ledger.review(self.key))

    def test_submission_history_repack_target_or_state_change_prevent_cancellation(self):
        for change in ({'submission_started_at': stamp()}, {'publication_history': [{}]},
                       {'repack': {'provider': 'test'}}, {'target_hash': self.digest},
                       {'state': 'publication_uncertain'}, {'updated_at': 'changed'}):
            job = self.confirmed()
            changed = copy.deepcopy(job); changed.update(change)
            # Intercept the transaction to simulate a concurrent state/config change.
            before = self.store.path.read_bytes()
            original = self.ledger.store.update
            def update(fn):
                data = self.store.read(); data['upload_jobs'][self.key] = changed
                return fn(data)
            self.ledger.store.update = update
            try:
                with self.assertRaises(UploadBlocked):
                    self.ledger.cancel_other_duplicate(self.key, job)
            finally:
                self.ledger.store.update = original
            self.assertEqual(self.store.path.read_bytes(), before)


class AutoCancelRoundTests(unittest.IsolatedAsyncioTestCase):
    setUp = cycle_fixtures.SingleCycleTests.setUp
    prepare = cycle_fixtures.SingleCycleTests.prepare
    job = cycle_fixtures.SingleCycleTests.job
    run_round = cycle_fixtures.SingleCycleTests.run_round

    async def test_confirmed_other_duplicate_is_cancelled_before_any_post_or_client_add(self):
        self.prepare()
        self.site.check_duplicates.return_value = {
            'status': 'duplicate', 'complete': True,
            'method': 'authenticated_search_and_payload',
            'listing': {'torrent_id': '123', 'details_url': 'https://www.bitsuse.com/bs_details.php?id=123'},
            'ownership': proof(),
        }
        await self.run_round()
        self.assertEqual(self.job()['state'], 'cancelled')
        self.site.submit.assert_not_awaited(); self.site.fill.assert_not_awaited()
        for action in ('add', 'recheck', 'resume'):
            self.assertEqual(self.client.calls[action], 0)
        self.site.check_duplicates.reset_mock()
        await self.run_round()
        self.site.check_duplicates.assert_not_awaited()

    async def test_owned_or_unknown_duplicate_stays_held_without_posting(self):
        self.prepare()
        for status in ('own', 'unknown'):
            self.site.check_duplicates.return_value = {
                'status': 'duplicate', 'complete': True,
                'method': 'authenticated_search_and_payload',
                'listing': {'torrent_id': '123', 'details_url': 'https://www.bitsuse.com/bs_details.php?id=123'},
                'ownership': proof(status),
            }
            await self.run_round()
            self.assertEqual(self.job()['state'], 'prepared')
        self.site.submit.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
