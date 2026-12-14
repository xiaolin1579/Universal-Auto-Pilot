"""Bounded client lane and storage checks for overlapping web/recheck work."""
import hashlib
from pathlib import Path
import threading
import time

from auto_upload import UploadBlocked, is_rechecking_state
from torrent_store import MappingStore, infohash


class ClientAccess:
    def __init__(self, factory):
        self.factory = factory
        self.clients = {}
        self.locks = {}
        self._registry = threading.RLock()

    def lock(self, node):
        with self._registry:
            return self.locks.setdefault(node.name, threading.RLock())

    def client(self, node):
        with self._registry:
            if node.name not in self.clients:
                self.clients[node.name] = SerializedClient(self.factory(node), self.lock(node))
            return self.clients[node.name]

    def inventory(self, node):
        with self.lock(node):
            return node.get_all_torrents_info()


class SerializedClient:
    def __init__(self, client, lock):
        self._client, self._lock = client, lock

    def __getattr__(self, name):
        value = getattr(self._client, name)
        if not callable(value):
            return value
        def call(*args, **kwargs):
            with self._lock:
                return value(*args, **kwargs)
        return call


class StorageSeedGate:
    def __init__(self, app, ledger, active_nodes, access):
        self.ledger, self.access = ledger, access
        self.nodes = {node.name: node for node, _ in active_nodes}
        self.configs = {c['name']: c for c in app.CFG.get('NODES', []) if c.get('name')}
        for node, config in active_nodes:
            self.configs[node.name] = {**self.configs.get(node.name, {}), **config}
        # Unknown storage identity must serialize rather than invent isolation.
        self.unknown = any(not self.configs.get(name, {}).get('storage_id') for name in self.nodes)
        limit = app.CFG.get('AUTO_UPLOAD', {}).get('max_rechecks_per_storage', 1)
        if type(limit) is not int or limit not in (1, 2):
            raise UploadBlocked('Recheck limit per storage must be 1 or 2')
        self.max_rechecks = 1 if self.unknown else limit

    def storage(self, name):
        return None if self.unknown else self.configs.get(name, {}).get('storage_id')

    def shares(self, one, two):
        left, right = self.storage(one), self.storage(two)
        return left is None or right is None or left == right

    def busy(self, job, stopped):
        data = self.ledger.store.read()
        pending = [{k: other.get(k) for k in ('id', 'state', 'source_node', 'target_hash', 'recheck_observed')}
                   for other in data['upload_jobs'].values()
                   if other['id'] != job['id'] and other['state'] in ('adding', 'rechecking', 'seed_uncertain')
                   and self.shares(job['source_node'], other['source_node'])]
        del data
        active = set()
        for other in pending:
            if stopped(): return 'stopped'
            node = self.nodes.get(other['source_node'])
            target = infohash(other.get('target_hash'))
            if node is None or not target:
                return 'storage_recheck_unverified'
            row = self.access.client(node).inventory(target, missing_ok=True)
            if row is None:
                return 'storage_recheck_busy'
            state = row.get('state')
            if not isinstance(state, str) or state.lower() in ('', 'unknown'):
                return 'storage_recheck_unverified'
            if is_rechecking_state(state) or (other['state'] == 'rechecking' and other.get('recheck_observed') is not True):
                # An accepted recheck can still be waiting for the client to
                # report its checking state. Reserve its slot in the meantime.
                active.add((node.name, target))
            elif other['state'] != 'rechecking':
                return 'storage_recheck_unverified'
            if len(active) >= self.max_rechecks:
                return 'storage_recheck_busy'
        for node in self.nodes.values():
            if not self.shares(job['source_node'], node.name): continue
            if stopped(): return 'stopped'
            checker = getattr(self.access.client(node), 'checking_hashes', None)
            if callable(checker):
                hashes = checker()
                if not isinstance(hashes, (list, tuple, set)) or any(not infohash(h) for h in hashes):
                    return 'storage_inventory_unverified'
            else:
                rows = self.access.inventory(node)
                if not isinstance(rows, list) or any(not isinstance(r, dict) or not isinstance(r.get('state'), str)
                        or r['state'].lower() in ('', 'unknown') for r in rows):
                    return 'storage_inventory_unverified'
                hashes = [r.get('hash') for r in rows if is_rechecking_state(r['state'])]
                if any(not infohash(h) for h in hashes):
                    return 'storage_inventory_unverified'
            active.update((node.name, infohash(h)) for h in hashes)
            if len(active) >= self.max_rechecks:
                return 'storage_recheck_busy'
        return None

    def run(self, worker, key, client, resume, wait_seconds, stopped, operation=None):
        job = self.ledger.get(key)
        if type(wait_seconds) is not int or not 0 <= wait_seconds <= 1800:
            raise UploadBlocked('Recheck wait must be an integer from 0 to 1800 seconds')
        if stopped():
            return job, 'stopped'
        directory = Path(self.ledger.artifacts) / '.recheck-locks'
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        job_lock = MappingStore(directory / ('job-' + hashlib.sha256(key.encode()).hexdigest()))
        job_handle = job_lock.try_lock()
        if job_handle is None:
            return job, 'storage_recheck_busy'
        try:
            job = self.ledger.get(key)
            if operation is not None or job['state'] in ('verified', 'seed_uncertain', 'adding'):
                job, reason = self._start(worker, key, job, directory, client, resume, stopped, operation)
                if reason:
                    return job, reason
                if operation is not None or not resume or not wait_seconds or job['state'] != 'rechecking':
                    return job, None
            if stopped():
                return job, 'stopped'
            return worker.seed(key, client, resume, wait_seconds=wait_seconds, stopped=stopped), None
        finally:
            job_lock.unlock(job_handle)

    def _start(self, worker, key, job, directory, client, resume, stopped, operation):
        storage = self.storage(job['source_node']) or 'unverified-shared-storage'
        lock = MappingStore(directory / hashlib.sha256(storage.encode()).hexdigest())
        deadline = time.monotonic() + 60
        handle = lock.try_lock()
        while handle is None and not stopped() and time.monotonic() < deadline:
            time.sleep(0.2)
            handle = lock.try_lock()
        if handle is None:
            return job, 'stopped' if stopped() else 'storage_recheck_busy'
        try:
            try:
                reason = self.busy(job, stopped)
            except Exception:
                reason = 'storage_inventory_unverified'
            if reason or stopped():
                return job, reason or 'stopped'
            if operation is not None:
                return operation(), None
            # Keep admission and the recheck request atomic across workers.
            # The ledger/client now account for the slot while polling proceeds
            # outside this lock, so a second verified job can be admitted.
            return worker.seed(key, client, resume, wait_seconds=0, stopped=stopped), None
        finally:
            lock.unlock(handle)
