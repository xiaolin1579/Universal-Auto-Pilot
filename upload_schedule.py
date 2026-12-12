"""Persistent queue rotation and a discovery turn after a full upload cycle."""


class UploadSchedule:
    def __init__(self, store):
        self.store = store
        self.state = store.read().get('auto_upload_runtime', {}).get('scheduler', {})
        self._source_cursor = None
        self._source_attempts = 0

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
        self.store.update(update)
