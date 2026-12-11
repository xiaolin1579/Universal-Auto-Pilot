"""Bounded client lane and storage checks for overlapping web/recheck work."""
import hashlib
from pathlib import Path
import threading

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


def checking(state):
    return str(state).lower().replace(' ', '').replace('_', '').startswith(('checking', 'queuedforchecking'))


class StorageSeedGate:
    def __init__(self, app, ledger, active_nodes, access):
        self.ledger, self.access = ledger, access
        self.nodes = {node.name: node for node, _ in active_nodes}
        self.configs = {c['name']: c for c in app.CFG.get('NODES', []) if c.get('name')}
        for node, config in active_nodes:
            self.configs[node.name] = {**self.configs.get(node.name, {}), **config}
        # Unknown storage identity must serialize rather than invent isolation.
        self.unknown = any(not self.configs.get(name, {}).get('storage_id') for name in self.nodes)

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
        for other in pending:
            if stopped(): return 'stopped'
            node = self.nodes.get(other['source_node'])
            if node is None or not other.get('target_hash'):
                return 'storage_recheck_unverified'
            row = self.access.client(node).inventory(other['target_hash'], missing_ok=True)
            if row is None or checking(row.get('state')):
                return 'storage_recheck_busy'
            if not isinstance(row.get('state'), str) or row['state'].lower() in ('', 'unknown'):
                return 'storage_recheck_unverified'
            if other['state'] != 'rechecking' or other.get('recheck_observed') is not True:
                return 'storage_recheck_unverified'
        for node in self.nodes.values():
            if not self.shares(job['source_node'], node.name): continue
            if stopped(): return 'stopped'
            checker = getattr(self.access.client(node), 'checking_hashes', None)
            if callable(checker):
                hashes = checker()
                if not isinstance(hashes, (list, tuple, set)) or any(not infohash(h) for h in hashes):
                    return 'storage_inventory_unverified'
                if hashes: return 'storage_recheck_busy'
            else:
                rows = self.access.inventory(node)
                if not isinstance(rows, list) or any(not isinstance(r, dict) or not isinstance(r.get('state'), str)
                        or r['state'].lower() in ('', 'unknown') for r in rows):
                    return 'storage_inventory_unverified'
                if any(checking(r['state']) for r in rows): return 'storage_recheck_busy'
        return None

    def run(self, worker, key, client, resume, wait_seconds, stopped, operation=None):
        job = self.ledger.get(key)
        if stopped(): return job, 'stopped'
        storage = self.storage(job['source_node']) or 'unverified-shared-storage'
        directory = Path(self.ledger.artifacts) / '.recheck-locks'
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = MappingStore(directory / hashlib.sha256(storage.encode()).hexdigest())
        handle = lock.try_lock()
        if handle is None:
            return job, 'storage_recheck_busy'
        try:
            job = self.ledger.get(key)
            if operation is not None or job['state'] in ('verified', 'seed_uncertain', 'adding'):
                try:
                    reason = self.busy(job, stopped)
                except Exception:
                    reason = 'storage_inventory_unverified'
                if reason:
                    return job, reason
            if stopped(): return job, 'stopped'
            if operation is not None:
                return operation(), None
            return worker.seed(key, client, resume, wait_seconds=wait_seconds, stopped=stopped), None
        finally:
            lock.unlock(handle)
