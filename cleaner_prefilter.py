"""A compact per-pass ledger snapshot that can skip work, never permit deletion."""
from collections import Counter
import json
import re
from time import monotonic

from torrent_store import MappingStore, infohash


class CleanerDenyFilter:
    def __init__(self, store, policies, node, *, resolve_site=None):
        self.store = store
        self.policies = {site for site in ('DEDBIT', 'BITSUSE') if policies.get(site) == 'cleaner_policy'}
        self.node = re.sub(r'[\x00-\x1f\x7f]', ' ', str(node))[:80]
        self.snapshot = None
        self.resolve_site = resolve_site
        self.known_sites = {}
        self.unavailable = False
        self.reasons = Counter()
        self.checked = 0
        self.started = monotonic()

    def __enter__(self):
        return self

    def reason(self, target):
        self.checked += 1
        if self.snapshot is None and not self.unavailable:
            try:
                data = self.store.read()
                self.snapshot = {
                    'upload_jobs': {key:{k:j.get(k) for k in ('state', 'source_hash', 'target_hash')}
                                    for key,j in data['upload_jobs'].items()},
                    'site_records': {key:{k:r.get(k) for k in ('site', 'torrent_id', 'infohash', 'manual_hold', 'obligations')}
                                     for key,r in data['site_records'].items()},
                    'site_sync': data['site_sync'],
                }
                if self.resolve_site is not None:
                    for row in data['torrents']:
                        digest = infohash(row['client_info'].get('hash'))
                        if not digest:
                            continue
                        sites = row.get('known_sites') or ()
                        if not isinstance(sites, (list, tuple, set)):
                            continue
                        canonical = {self.resolve_site(value) for value in sites}
                        canonical.discard('')
                        if canonical:
                            self.known_sites.setdefault(digest, set()).update(canonical)
                del data
            except Exception:
                self.unavailable = True
        if self.unavailable:
            reason = 'ledger_unverified'
        else:
            try:
                status = MappingStore.protection_from_snapshot(
                    self.snapshot, target, self.known_sites.get(infohash(target), ()),
                    policy_sites=self.policies)
            except Exception:
                status = 'UNKNOWN'
            reason = {'PROTECTED':'obligations_protected', 'UNKNOWN':'obligations_unverified'}.get(status)
        if reason:
            self.reasons[reason] += 1
        return reason

    def __exit__(self, *args):
        self.snapshot = None
        self.known_sites.clear()
        print('[Cleaner Filter] ' + json.dumps({'node':self.node, 'checked':self.checked,
            'skipped':sum(self.reasons.values()), 'reasons':dict(self.reasons),
            'elapsed_seconds':round(monotonic()-self.started, 2)}, ensure_ascii=False), flush=True)
