import contextlib
import io
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import test_single_cycle as fixtures
from upload_notifications import UploadNotifications


class SummaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = fixtures.SingleCycleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.ledger = self.fixture.ledger
        self.job = self.fixture.prepare()
        self.app = self.fixture.app
        self.app.send_notify = AsyncMock(return_value=True)
        self.now = datetime(2026, 11, 18, 10, tzinfo=timezone.utc)
        self.addCleanup(patch.stopall)
        patch('upload_notifications.utcnow', side_effect=lambda: self.now).start()
        patch('upload_notifications.stamp', side_effect=lambda value=None: (value or self.now).isoformat()).start()
        self.notices = UploadNotifications(self.app, self.ledger)

    def note(self):
        return self.ledger.store.read().get('auto_upload_runtime', {}).get('notifications', {})

    def record(self, **kw):
        self.notices.record_summary(processed=1, discovered=0, skipped={}, status='completed', **kw)

    async def test_summary_is_throttled_across_restarts_and_repeats_when_still_held(self):
        self.record(); await self.notices.flush()
        self.assertEqual(self.app.send_notify.await_count, 1)
        self.assertNotIn('pending', self.note())
        self.now += timedelta(seconds=3599)
        self.notices = UploadNotifications(self.app, self.ledger)
        self.record(); await self.notices.flush()
        self.assertEqual(self.app.send_notify.await_count, 1)
        self.now += timedelta(seconds=1)
        self.record(); await self.notices.flush()
        self.assertEqual(self.app.send_notify.await_count, 2)

    async def test_failed_delivery_is_durable_and_reports_only_confirmed_delivery(self):
        self.app.send_notify.return_value = False
        self.record()
        output = io.StringIO()
        with contextlib.redirect_stdout(output): await self.notices.flush()
        self.assertIn('not_delivered', output.getvalue())
        self.assertIn('pending', self.note()); self.assertNotIn('sent_at', self.note())
        self.app.send_notify.return_value = True
        self.notices = UploadNotifications(self.app, self.ledger)
        with contextlib.redirect_stdout(output): await self.notices.flush()
        self.assertNotIn('pending', self.note())
        self.assertIn('sent_at', self.note())
        self.assertEqual(self.ledger.get(self.job['id'])['state'], 'prepared')

    async def test_summary_contains_hold_reasons_without_job_titles_or_credentials(self):
        self.ledger.transition(self.job['id'], {'prepared'}, 'draft',
            readiness={'missing_fields': ['c100cat']},
            category_review={'version': 1, 'status': 'review_required', 'issues': ['origin_requires_review'],
                             'applied_fields': {}, 'auto_fix': True, 'job_fingerprint': 'a' * 64},
            duplicate_check={'status': 'unknown'},
            metadata={'title': 'private title token=secret'})
        self.notices.record_summary(processed=0, discovered=0, skipped={'draft_unchanged': 1}, status='completed')
        message = self.note()['pending']['message']
        self.assertIn('พัก Draft ที่ข้อมูลเดิม 1 งานโดยไม่ใช้โควตา', message)
        self.assertIn('ค้าง 1 งาน', message)
        for phrase in ('ข้อมูลฟอร์ม', 'หมวดหมู่ต้องตรวจสอบ', 'การตรวจงานซ้ำ'):
            self.assertIn(phrase, message)
        self.assertNotIn('private title', message); self.assertNotIn('secret', message)

    async def test_disabling_summary_preserves_job_notices_and_discards_stale_summary(self):
        self.record(); self.assertIn('pending', self.note())
        self.app.CFG['AUTO_UPLOAD']['summary_interval_seconds'] = 0
        self.record(); self.notices.record(self.job)
        await self.notices.flush()
        self.assertEqual(self.app.send_notify.await_count, 1)
        self.assertIn('พร้อมอัปโหลด', self.app.send_notify.await_args.args[0])
        self.assertNotIn('pending', self.note())

    async def test_no_summary_when_all_jobs_are_terminal(self):
        self.record()
        self.ledger.transition(self.job['id'], {'prepared'}, 'cancelled')
        self.record(); await self.notices.flush()
        self.app.send_notify.assert_not_awaited()

    async def test_job_error_deduplication_is_unchanged(self):
        self.notices.record(self.job, 'Duplicate search incomplete: page budget exceeded')
        await self.notices.flush()
        self.notices = UploadNotifications(self.app, self.ledger)
        self.notices.record(self.job, 'Duplicate search incomplete: page budget exceeded')
        await self.notices.flush()
        self.assertEqual(self.app.send_notify.await_count, 1)

    async def test_disabling_summary_is_respected_by_direct_command_flush(self):
        self.record()
        self.app.CFG['AUTO_UPLOAD']['summary_interval_seconds'] = 0
        await self.notices.flush()
        self.app.send_notify.assert_not_awaited()


class ReportTests(unittest.TestCase):
    def summary(self, jobs, **options):
        from upload_report import summary_message
        args = dict(processed=0, limit=8, discovered=0, skipped={}, status='completed')
        args.update(options)
        return summary_message(jobs, datetime(2026, 12, 15, 5, 30, tzinfo=timezone.utc), **args)

    def job(self, key, state='draft', **fields):
        return {'id': key * 64, 'state': state, 'target_site': 'DEDBIT', **fields}

    def test_latest_cycle_separate_from_held_queue(self):
        jobs = [self.job('a', 'verified'), self.job('b', 'rechecking')]
        message = self.summary(jobs, processed=4, discovered=1, elapsed_seconds=136.02,
            outcomes=[{'state': 'seeding'}, {'state': 'rechecking'}, {'state': 'cancelled'},
                      {'state': 'prepared', 'error': 'private'}],
            skipped={'storage_recheck_busy': 1, 'terminal_state': 200}, status='browser_unavailable')
        for text in ('15/12/2026 12:30', 'เบราว์เซอร์ไม่พร้อม', '2 นาที 16 วินาที', '4/8 งาน', 'พบใหม่ 1',
                     'เริ่ม seed 1', 'ยกเลิก 1', 'ติดปัญหา 1', 'ค้าง 2 งาน', 'รอคิว recheck'):
            self.assertIn(text, message)
        self.assertNotIn('private', message)
        self.assertNotIn('200', message)

    def test_prioritize_exhausted_checks_and_manual_jobs(self):
        jobs = [self.job('b', 'publication_uncertain', publication_check={'attempts': 2}),
                self.job('a', 'publication_uncertain', publication_check={'attempts': 6}),
                self.job('c', 'prepared', publication_retry={'manual_publish_required': True}),
                self.job('d', 'prepared', duplicate_check={'status': 'unknown'})]
        message = self.summary(jobs)
        for text in ('ต้องตรวจสอบ 2 งาน', 'อยู่ในคิว 2 งาน', '6/6', '2/6', 'รอคำสั่ง publish', 'รอตรวจงานซ้ำ'):
            self.assertIn(text, message)
        self.assertLess(message.index('a'*12), message.index('b'*12))
        self.assertNotIn('a'*13, message)

    def test_group_draft_fields_without_private_text(self):
        jobs = [self.job(key, readiness={'missing_fields': ['c3dub', 'c3sub']}) for key in 'abcde']
        jobs.append(self.job('f', readiness={'missing_fields': ['<private>'], 'category_issues': [
            'multiple_release_codes', 'existing_value_conflicts_with_evidence:token=private']},
            metadata={'title': 'private'}, target_site='private'))
        message = self.summary(jobs, skipped={'draft_unchanged': 5, 'draft_retry_deferred': 1})
        for text in ('DEDBIT ×5', 'ภาษาเสียง, ภาษาคำบรรยาย', 'และอีก 2 งาน', 'พบหลายรหัส', '6 งานโดยไม่ใช้โควตา'):
            self.assertIn(text, message)
        self.assertNotIn('private', message)
        self.assertNotIn('d'*12, message)

    def test_large_report_truncates_whole_groups(self):
        from itertools import combinations
        jobs = [self.job('a', readiness={'missing_fields': list(names)})
                for size in range(1, 6) for names in combinations(('c3dub','c3sub','c35res','c41type','c4genre'), size)]
        message = self.summary(jobs + [self.job('b', 'publication_uncertain', publication_check={'attempts': 6})])
        self.assertIn('ยังมีอีก', message)
        self.assertIn('b'*12, message)
        self.assertEqual(message.count('<b>'), message.count('</b>'))
        self.assertLess(len(message.encode('utf-16-le')) // 2, 1900)

    def test_job_notice_preserves_full_id_and_corrected_title(self):
        from upload_notifications import message_for
        job = self.job('a', field_overrides={'title': 'Corrected <title>'}, metadata={'title': 'old'},
                       readiness={'missing_fields': ['c35res'], 'invalid_fields': ['c3dub'],
                                  'category_issues': ['existing_value_conflicts_with_evidence:c3dub']})
        message = message_for(job, 'Category review requires attention: existing_value_conflicts_with_evidence:c3dub')
        for text in ('Corrected &lt;title&gt;', 'ความละเอียด (c35res)', 'ค่าไม่ถูกต้อง', 'ภาษาเสียง (c3dub)',
                     'ค่าในฟอร์มขัดกับหลักฐาน', job['id']):
            self.assertIn(text, message)
        self.assertNotIn('old', message)

    def test_uncertain_notice_changes_only_when_manual_check_is_needed(self):
        from upload_notifications import message_for
        def notice(attempts):
            return message_for(self.job('a', 'publication_uncertain', publication_check={'attempts': attempts}),
                               'Publication result is still unconfirmed; no POST was repeated')
        self.assertEqual(notice(1), notice(5))
        self.assertIn('ไม่ส่งอัปโหลดซ้ำ', notice(5))
        self.assertIn('ครบ 6 ครั้ง', notice(6))

    def test_uncertain_notice_shows_sanitized_failure_detail(self):
        from upload_notifications import message_for
        job = self.job('a', 'publication_uncertain', last_publication_failure={
            'stage': 'await_result', 'page_path': '/takeupload.php',
            'failure_detail': 'reason token=secret https://example.com/x password=hidden'})
        message = message_for(job, 'Publication result is still unconfirmed; no POST was repeated')
        self.assertIn('รายละเอียดจากเว็บ:', message)
        self.assertIn('[REDACTED]', message)
        self.assertNotIn('secret', message)
        self.assertNotIn('hidden', message)
        self.assertNotIn('example.com', message)
