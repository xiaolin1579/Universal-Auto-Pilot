"""Persistent queue rotation, draft retries and discovery turns."""

from datetime import datetime
import hashlib
import json
from pathlib import Path

from torrent_store import stamp, utcnow
from upload_classifier import input_fingerprint


def _checked_at(value):
    try:
        checked = datetime.fromisoformat(value)
        if checked.tzinfo is not None and checked <= utcnow():
            return checked
    except (TypeError, ValueError, OverflowError):
        pass
    return None


class UploadSchedule:
    def __init__(self, store, settings=None, draft_retry=86400):
        self.store = store
        data = store.read()
        self.state = data.get('auto_upload_runtime', {}).get('scheduler', {})
        self.draft_retry = draft_retry
        self._retry_taken = False
        self._settings = settings or {}
        self._catalog_mtime = 0
        self._catalog_size = 0
        catalog = self._settings.get('catalog_file')
        if self._settings.get('enable') and catalog:
            try:
                stat = Path(catalog).stat()
                self._catalog_mtime = stat.st_mtime_ns
                self._catalog_size = stat.st_size
            except (OSError, ValueError):
                self._catalog_mtime = None
        checks = self.state.get('draft_checks')
        self._draft_checks = dict(checks) if draft_retry and isinstance(checks, dict) else {}
        # On upgrade, reuse only confirmed, still current live reviews. Do not
        # reconstruct a check after a later failed retry or configuration change.
        if draft_retry and 'draft_checks' not in self.state and self._settings.get('enable'):
            for job in data.get('upload_jobs', {}).values():
                if job['state'] == 'draft':
                    self._import_review(job)
        self._source_cursor = None
        self._source_attempts = 0

    def _import_review(self, job):
        review = job.get('category_review') or {}
        checked = _checked_at(review.get('checked_at'))
        if (checked and review.get('status') == 'review_required'
                and review.get('job_fingerprint') == input_fingerprint(job)
                and review.get('auto_fix') == self._settings.get('auto_fix', False)
                and not self._settings.get('musicbrainz')
                and self._catalog_mtime is not None
                and self._catalog_mtime <= checked.timestamp() * 1e9):
            self.record_draft(job, checked)

    def _draft_fingerprint(self, job):
        # Exclude volatile timestamps, notification delivery and queue position.
        inputs = [input_fingerprint(job), job.get('prepare_revision'), job.get('category_auto_fields'),
                  job.get('readiness'), self._settings, self._catalog_mtime, self._catalog_size]
        return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()

    def record_draft(self, job, checked=None):
        readiness = job.get('readiness') or {}
        if not self.draft_retry or job['state'] != 'draft' or readiness.get('ready') is not False:
            return
        if not any(readiness.get(k) for k in ('missing_fields', 'invalid_fields', 'unknown_fields', 'category_issues')):
            return
        if self._settings.get('enable'):
            flags = (job.get('classification') or {}).get('review_flags', [])
            if self._catalog_mtime is None or set(flags or ()).intersection({
                    'catalog_file_unavailable', 'metadata_cache_unavailable', 'musicbrainz_unavailable',
                    'destination_schema_unavailable'}):
                return
        self._draft_checks[job['id']] = {'fingerprint': self._draft_fingerprint(job), 'checked_at': stamp(checked)}

    def draft_skip_reason(self, job):
        previous = self._draft_checks.pop(job['id'], None)
        if not isinstance(previous, dict) or previous.get('fingerprint') != self._draft_fingerprint(job):
            return None
        checked = _checked_at(previous.get('checked_at'))
        if not checked:
            return None
        if (utcnow() - checked).total_seconds() < self.draft_retry:
            reason = 'draft_unchanged'
        elif self._retry_taken:
            reason = 'draft_retry_deferred'
        else:
            # Drop the old check before trying again. Only another completed
            # check can renew it, never a network or browser error.
            self._retry_taken = True
            return None
        self._draft_checks[job['id']] = previous
        return reason

    def ordered(self, jobs):
        cursor = self.state.get('last_job')
        index = next((i + 1 for i, job in enumerate(jobs) if job['id'] == cursor), 0)
        return jobs[index:] + jobs[:index]

    @property
    def discovery_first(self):
        return self.state.get('discovery_first') is True

    def attempted(self, job):
        def update(data):
            state = data.setdefault('auto_upload_runtime', {}).setdefault('scheduler', {})
            state['last_job'] = job['id']
        self.store.update(update)

    @staticmethod
    def source_key(candidate):
        node, record, zone = candidate
        return [node.name, record['infohash'], record['torrent_id'], zone]

    def source_order(self, candidates):
        candidates = sorted(candidates, key=self.source_key)
        cursor = self.state.get('source_cursor')
        if not isinstance(cursor, list) or len(cursor) != 4 or not all(isinstance(v, str) for v in cursor):
            return candidates
        # A successfully queued source disappears from the next candidate list.
        # Continue at its successor rather than restarting from the beginning.
        index = next((i for i, candidate in enumerate(candidates) if self.source_key(candidate) > cursor), 0)
        return candidates[index:] + candidates[:index]

    def source_attempted(self, candidate):
        self._source_cursor = self.source_key(candidate)
        self._source_attempts += 1
        if self._source_attempts >= 5:
            self.flush_sources()

    def flush_sources(self):
        if self._source_cursor is None:
            return
        cursor = self._source_cursor
        def update(data):
            state = data.setdefault('auto_upload_runtime', {}).setdefault('scheduler', {})
            state['source_cursor'] = cursor
        self.store.update(update)
        self.state['source_cursor'] = cursor
        self._source_cursor = None
        self._source_attempts = 0

    def finish(self, saturated):
        def update(data):
            state = data.setdefault('auto_upload_runtime', {}).setdefault('scheduler', {})
            state['discovery_first'] = saturated
            jobs = data.get('upload_jobs', {})
            state['draft_checks'] = {key: check for key, check in self._draft_checks.items()
                                     if jobs.get(key, {}).get('state') == 'draft'}
        self.store.update(update)
