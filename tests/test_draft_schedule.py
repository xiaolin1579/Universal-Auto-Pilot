from datetime import timedelta
import unittest

import test_single_cycle as fixtures
from auto_upload import UploadBlocked
from torrent_store import stamp, utcnow
from upload_classifier import input_fingerprint
from upload_schedule import UploadSchedule


class DraftScheduleTests(unittest.IsolatedAsyncioTestCase):
    run_round = fixtures.SingleCycleTests.run_round
    job = fixtures.SingleCycleTests.job
    prepare = fixtures.SingleCycleTests.prepare
    extra_job = fixtures.SingleCycleTests.extra_job

    def setUp(self):
        fixtures.SingleCycleTests.setUp(self)
        self.spec.update(fields={name: {'required': True, 'options': None} for name in ('a', 'b')},
                         readiness={'ready': False, 'missing_fields': ['a', 'b']})

    def checks(self):
        return self.store.read()['auto_upload_runtime']['scheduler']['draft_checks']

    async def test_new_draft_checked_once_then_skipped_until_edited(self):
        self.cfg['category_review'] = {'enable': True}
        result = await self.run_round()
        self.assertEqual(result[0]['state'], 'draft')
        self.site.load_form.assert_awaited_once()
        job = self.job()
        checks = self.checks()
        self.session.adapter.reset_mock()
        self.assertEqual(await self.run_round(), [])
        self.assertEqual(self.events[-1]['skip_reasons']['draft_unchanged'], 1)
        self.session.adapter.assert_not_awaited()
        self.assertEqual(self.checks(), checks)
        self.assertEqual(self.job(), job)
        self.ledger.configure_job(job['id'], {'fields': {'a': 'value'}})
        self.assertEqual((await self.run_round())[0]['state'], 'draft')
        self.assertEqual(self.site.load_form.await_count, 2)
        self.assertEqual(await self.run_round(), [])
        self.site.submit.assert_not_awaited()
        self.ledger.configure_job(job['id'], {'fields': {'b': 'value'}})
        self.spec['readiness'] = {'ready': True}
        self.assertEqual((await self.run_round())[0]['state'], 'seeding')
        self.assertEqual(self.checks(), {})

    async def test_six_unchanged_drafts_leave_room_for_next_job(self):
        self.cfg['max_jobs_per_cycle'] = 8
        self.prepare()
        for marker in 'bcdef':
            self.extra_job(marker)
        self.assertEqual(len(await self.run_round()), 6)
        self.assertEqual(len(self.checks()), 6)
        self.spec.update(fields={}, readiness={'ready': True})
        next_job = self.extra_job('g')
        self.store.update(lambda d: d['auto_upload_runtime']['scheduler'].pop('last_job'))
        self.cfg['max_jobs_per_cycle'] = 1
        self.site.check_duplicates.side_effect = UploadBlocked('Duplicate search incomplete')
        result = await self.run_round()
        self.assertEqual([r['id'] for r in result], [next_job['id']])
        self.assertEqual(self.events[-1]['skip_reasons']['draft_unchanged'], 6)
        self.assertEqual(self.events[-1]['processed'], 1)
        self.assertEqual(len(self.checks()), 6)

    async def test_expired_drafts_staggered_across_cycles(self):
        self.cfg['max_jobs_per_cycle'] = 8
        first, second = self.prepare(), self.extra_job('b')
        await self.run_round()
        def expire(data):
            for check in data['auto_upload_runtime']['scheduler']['draft_checks'].values():
                check['checked_at'] = stamp(utcnow() - timedelta(days=2))
        self.store.update(expire)
        self.assertEqual([r['id'] for r in await self.run_round()], [first['id']])
        self.assertEqual(self.events[-1]['skip_reasons']['draft_retry_deferred'], 1)
        self.assertEqual([r['id'] for r in await self.run_round()], [second['id']])
        self.assertEqual(await self.run_round(), [])

    async def test_retry_does_not_cache_failed_live_review(self):
        self.cfg['category_review'] = {'enable': True}
        await self.run_round()
        job_id = self.job()['id']
        self.store.update(lambda d: d['auto_upload_runtime']['scheduler']['draft_checks'][
            job_id].update(checked_at=stamp(utcnow() - timedelta(days=2))))
        self.site.load_form.side_effect = TimeoutError()
        for _ in range(2):
            self.assertIn('TimeoutError', (await self.run_round())[0]['error'])
            self.assertEqual(self.checks(), {})

    async def test_retry_config(self):
        await self.run_round()
        self.cfg['draft_retry_seconds'] = 0
        self.assertEqual((await self.run_round())[0]['state'], 'draft')
        self.assertEqual(self.checks(), {})
        for value in (True, -1, 604801, '30'):
            self.cfg['draft_retry_seconds'] = value
            with self.assertRaisesRegex(UploadBlocked, 'Draft retry'):
                await self.run_round()

    def test_upgrade_only_imports_recent_matching_reviews(self):
        job = self.prepare()
        settings = {'enable': True, 'auto_fix': True}
        review = {'version': 1, 'issues': [], 'applied_fields': {},
                  'status': 'review_required', 'job_fingerprint': input_fingerprint(job),
                  'checked_at': stamp(), 'auto_fix': True}
        def reason(**changes):
            self.store.update(lambda d: d['upload_jobs'][job['id']].update(category_review={**review, **changes}))
            return UploadSchedule(self.store, settings).draft_skip_reason(job)
        self.assertEqual(reason(), 'draft_unchanged')
        self.assertIsNone(reason(status='ready'))
        self.assertIsNone(reason(checked_at='invalid'))
        self.assertIsNone(reason(checked_at=stamp(utcnow() + timedelta(days=1))))
        self.assertIsNone(reason(job_fingerprint='0' * 64))
        self.assertIsNone(reason(auto_fix=False))
        settings['musicbrainz'] = True
        self.assertIsNone(reason())

    def test_changes_in_local_inputs_invalidate_check(self):
        job = self.prepare()
        catalog = self.root / 'catalog.json'
        catalog.write_text('[]')
        settings = {'enable': True, 'catalog_file': str(catalog)}
        schedule = UploadSchedule(self.store, settings)
        schedule.record_draft(job)
        schedule.finish(False)
        def reason(**fields):
            return UploadSchedule(self.store, settings).draft_skip_reason({**job, **fields})
        self.assertEqual(reason(updated_at='later', notifications={'x': 1}), 'draft_unchanged')
        for key in ('metadata', 'form_schema', 'category_auto_fields', 'rule', 'field_overrides'):
            self.assertIsNone(reason(**{key: {'changed': True}}))
        self.assertIsNone(reason(prepare_revision=2))
        self.assertIsNone(UploadSchedule(self.store, {**settings, 'auto_fix': True}).draft_skip_reason(job))
        catalog.write_text('{"records": []}')
        self.assertIsNone(reason())
        catalog.unlink()
        self.assertIsNone(reason())

    def test_category_hold_and_provider_failures(self):
        job = self.prepare()
        job['readiness'] = {'ready': False, 'category_issues': ['multiple_release_codes']}
        for flag in ('catalog_file_unavailable', 'musicbrainz_unavailable', 'metadata_cache_unavailable', None):
            job['classification'] = {'review_flags': [flag] if flag else []}
            schedule = UploadSchedule(self.store, {'enable': True})
            schedule.record_draft(job)
            self.assertEqual(schedule.draft_skip_reason(job), None if flag else 'draft_unchanged')
