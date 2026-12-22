"""Authenticated website evidence for retiring a published Auto Upload torrent.

Never infer other seeders from the total count or persist account IDs/IPs.
An unreadable, anonymous or stale peer list keeps the uploaded torrent held.
"""
import asyncio
from datetime import timedelta
import os
import re
from urllib.parse import urljoin, urlsplit, parse_qs

from bs4 import BeautifulSoup

from auto_upload import UploadBlocked
from torrent_metainfo import _extract_torrent_info_hash
from torrent_store import fresh, stamp, utcnow
from upload_sites import SITES, authenticated, listing_identity, trusted_url

TTL_SECONDS = 300
INSPECTION_TIMEOUT_SECONDS = 90
NUMBER = r'(?:0|[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+)'
CROSS_SITE_VERIFY = {'BITSUSE': 'DEDBIT'}
CROSS_SITE_METHOD = 'authenticated_cross_site_listing_and_peers'
DIRECT_METHOD = 'authenticated_listing_and_peers'


def verification_target(job):
    """Return (site, listing) whose authenticated peer list proves this job.

    Dedbit and Bitsuse share torrent/peer rows. Bitsuse hides the peer endpoint
    on its own listing, so published Bitsuse jobs are verified through the
    matching Dedbit details page. The canonical infohash check still binds the
    evidence to this job's exact target hash.
    """
    site = job.get('target_site')
    verify_site = CROSS_SITE_VERIFY.get(site)
    listing = job.get('listing')
    if not verify_site or not isinstance(listing, dict) or not listing.get('torrent_id'):
        return site, listing
    tid = listing['torrent_id']
    return verify_site, {
        'torrent_id': tid,
        'details_url': SITES[verify_site][0] + '/details.php?id=' + tid,
    }


class RetentionUnverified(UploadBlocked):
    def __init__(self, reason):
        self.reason = reason
        super().__init__('Auto Upload retention: ' + reason)


def listing_stats(site, html, current, expected):
    if site not in ('DEDBIT', 'BITSUSE'):
        raise RetentionUnverified('unsupported_site')
    if listing_identity(site, current) != {k: expected.get(k) for k in ('torrent_id', 'details_url')}:
        raise RetentionUnverified('page_unverified')
    if not isinstance(html, str) or len(html) > 4 * 1024**2:
        raise RetentionUnverified('page_unverified')
    soup = BeautifulSoup(html, 'html.parser')
    authenticated(soup, site, current)

    completed = None
    seeders = None
    leechers = None

    # --- Try old UI format (English labels: Snatched/Peers) ---
    values = {}
    for label in ('Snatched', 'Peers'):
        fields = [dt for dt in soup.select('dt') if dt.get_text(' ', strip=True) == label]
        if len(fields) == 1 and fields[0].find_next_sibling('dd') is not None:
            values[label] = fields[0].find_next_sibling('dd')
    if 'Snatched' in values and 'Peers' in values:
        # The "last 20 snatched" navigation is not the completed counter.
        direct = ' '.join(values['Snatched'].find_all(string=True, recursive=False)).strip()
        match = re.fullmatch(r'(' + NUMBER + r')\s+time\(s\)', direct)
        if match:
            completed = int(match[1].replace(',', ''))
        peers = ' '.join(values['Peers'].get_text(' ', strip=True).split())
        match = re.fullmatch(r'(' + NUMBER + r') seed, (' + NUMBER + r') leech\s*\((' + NUMBER
                             + r') peers total\)(?:\s*\[See full list\])?', peers)
        if match:
            seeders, leechers, total = [int(v.replace(',', '')) for v in match.groups()]
            if seeders + leechers == total:
                pass  # valid
            else:
                seeders = leechers = None
        else:
            seeders = leechers = None

    # --- Fall back to new UI format (Thai labels) ---
    if completed is None or seeders is None:
        dt_map = {}
        for dt in soup.select('dt'):
            label = dt.get_text(' ', strip=True)
            dd = dt.find_next_sibling('dd')
            if dd is not None:
                dt_map[label] = dd.get_text(' ', strip=True)
        # โหลดเสร็จแล้ว = "downloaded completed" (e.g. "0 ครั้ง")
        if completed is None and 'โหลดเสร็จแล้ว' in dt_map:
            match = re.fullmatch(r'(' + NUMBER + r')\s*ครั้ง', dt_map['โหลดเสร็จแล้ว'])
            if match:
                completed = int(match[1].replace(',', ''))
        # Seed / Leech counts
        if seeders is None and 'Seed' in dt_map:
            match = re.fullmatch(r'(' + NUMBER + r')', dt_map['Seed'])
            if match:
                seeders = int(match[1].replace(',', ''))
        if leechers is None and 'Leech' in dt_map:
            match = re.fullmatch(r'(' + NUMBER + r')', dt_map['Leech'])
            if match:
                leechers = int(match[1].replace(',', ''))

    if completed is None or seeders is None:
        raise RetentionUnverified('page_unverified')

    tid = expected['torrent_id']
    # Only follow the endpoint actually advertised by this listing. Bitsuse
    # currently hides the identities; its aggregate count cannot pass this guard.
    # New UI may not embed ajaxpeers in inline scripts; construct from torrent ID
    # only when NO ajaxpeers endpoint is found at all (not when a wrong ID is found).
    endpoint = None
    any_ajaxpeers = False
    pattern = r'["\'](ajaxpeers\.php\?id=' + re.escape(tid) + r'&type=seed)["\']'
    any_pattern = r'ajaxpeers\.php\?id='
    for script in soup.find_all('script', src=False):
        text = script.get_text()
        if re.search(any_pattern, text):
            any_ajaxpeers = True
        found = re.search(pattern, text)
        if found:
            endpoint = urljoin(current, found[1])
            trusted_url(site, endpoint)
            break
    if endpoint is None and not any_ajaxpeers:
        # New UI: no ajaxpeers in inline scripts; construct peer endpoint from torrent ID
        endpoint = urljoin(current, 'ajaxpeers.php?id=' + tid + '&type=seed')
        trusted_url(site, endpoint)
    return {'completed': completed, 'seeders': seeders, 'peer_url': endpoint}


def other_seeders(fragment, site, current, own_uid, expected_total):
    if not isinstance(own_uid, str) or not re.fullmatch(r'[1-9][0-9]*', own_uid):
        raise RetentionUnverified('peer_identity_unverified')
    if not isinstance(fragment, bytes) or len(fragment) > 2 * 1024**2:
        raise RetentionUnverified('peer_identity_unverified')
    try:
        text = fragment.decode('utf-8')
    except UnicodeDecodeError:
        raise RetentionUnverified('peer_identity_unverified') from None
    lines = text.lstrip().splitlines()
    if not lines or lines[0].strip() != 'success':
        raise RetentionUnverified('peer_identity_unverified')
    soup = BeautifulSoup('\n'.join(lines[1:]), 'html.parser')
    recognized = []
    for table in soup.find_all('table'):
        rows = table.find_all('tr')
        if not rows: continue
        headings = [c.get_text(' ', strip=True).casefold()
                    for c in rows[0].find_all(['th', 'td'], recursive=False)]
        if headings.count('user/ip') == 1 and headings.count('complete') == 1:
            recognized.append((rows, headings))
    if len(recognized) != 1: raise RetentionUnverified('peer_identity_unverified')
    rows, headings = recognized[0]
    row_uids = []
    for row in rows[1:]:
        cells = row.find_all(['th', 'td'], recursive=False)
        if len(cells) != len(headings): raise RetentionUnverified('peer_identity_unverified')
        complete = re.sub(r'\s+', '', cells[headings.index('complete')].get_text())
        if not re.fullmatch(r'100(?:\.0+)?%', complete):
            raise RetentionUnverified('peer_identity_unverified')
        identities = set()
        for anchor in cells[headings.index('user/ip')].select('a[href]'):
            url = urljoin(current, anchor['href']); parsed = urlsplit(url)
            if parsed.path != '/userdetails.php': continue
            trusted_url(site, url)
            ids = parse_qs(parsed.query).get('id', [])
            if len(ids) == 1 and re.fullmatch(r'[1-9][0-9]*', ids[0]): identities.add(ids[0])
        if len(identities) != 1: raise RetentionUnverified('peer_identity_unverified')
        row_uids.append(identities.pop())
    own_rows = sum(1 for uid in row_uids if uid == own_uid)
    others = {uid for uid in row_uids if uid != own_uid}
    # Trackers differ on whether the advertised seed count includes our own
    # connection, and the AJAX list can drift by one row while the page loads.
    # A one-row drift is only trusted when at least two other accounts are
    # fully identified; a short list with one other account stays held.
    exact = (len(row_uids) == expected_total
             or len(row_uids) - own_rows == expected_total)
    drift = abs(len(row_uids) - expected_total) == 1 and len(others) >= 2
    if not (exact or drift):
        raise RetentionUnverified('peer_identity_unverified')
    return len(others)


def observation(job, status='checking', reason='checking', *, method=DIRECT_METHOD,
                verification_site=None):
    checked = utcnow()
    proof = {'version': 1, 'job_id': job['id'], 'target_hash': job['target_hash'],
             'site': job['target_site'], 'torrent_id': job['listing']['torrent_id'],
             'method': method, 'status': status, 'reason': reason,
             'checked_at': stamp(checked), 'expires_at': stamp(checked + timedelta(seconds=TTL_SECONDS)),
             'completed': None, 'other_seeders': None, 'own_peers_excluded': False,
             'canonical_hash_verified': False}
    if verification_site:
        proof['verification_site'] = verification_site
    return proof


async def inspect_upload(adapter, job, listing=None, *, method=DIRECT_METHOD,
                         verification_site=None):
    listing = listing or job['listing']
    proof = observation(job, method=method, verification_site=verification_site)
    try:
        html, current = await adapter.open(listing['details_url'])
        stats = listing_stats(adapter.site, html, current, listing)
        proof['completed'] = stats['completed']
        if proof['completed'] < 1:
            proof.update(status='held', reason='completed_required')
            return proof
        if stats['seeders'] == 0:
            proof.update(other_seeders=0, own_peers_excluded=True)
        else:
            if not stats['peer_url']: raise RetentionUnverified('peer_identity_unverified')
            import nodriver as uc
            cookies = await adapter.tab.send(uc.cdp.network.get_cookies(urls=[adapter.origin + '/']))
            ids = {c.value for c in cookies if c.name == 'uid'}
            if len(ids) != 1: raise RetentionUnverified('peer_identity_unverified')
            fragment = await adapter._download_bytes(stats['peer_url'])
            proof['other_seeders'] = other_seeders(fragment, adapter.site, current, ids.pop(), stats['seeders'])
            proof['own_peers_excluded'] = True
        if proof['completed'] < 1:
            proof.update(status='held', reason='completed_required')
        elif proof['other_seeders'] < 1:
            proof.update(status='held', reason='other_seeders_required')
        else:
            canonical = await adapter.download_listing(listing['details_url'])
            if _extract_torrent_info_hash(canonical) != job['target_hash']:
                raise RetentionUnverified('canonical_hash_mismatch')
            proof.update(canonical_hash_verified=True, status='ready', reason='ready')
    except RetentionUnverified as exc:
        proof.update(status='held', reason=exc.reason)
    except Exception:
        proof.update(status='failed', reason='fetch_failed')
    return proof


class CleanerUploadChecks:
    """Inspect candidates on demand while the Cleaner thread waits for proof.

    All browser work stays on the event loop, serialized in the shared session.
    A failed website is tried once per cycle; unknown evidence never permits purge.
    """
    def __init__(self, app, session):
        self.app, self.session = app, session
        self.lock = asyncio.Lock()
        self.attempted = set()
        self.failed_sites = set()
        self.observations = {}
        self.inspected = 0
        self.reused = 0

    def stopping(self):
        stop = getattr(self.app, 'stop_event', None)
        return stop is not None and stop.is_set()

    async def refresh(self, target):
        async with self.lock:
            if self.stopping() or target in self.attempted:
                return []
            self.attempted.add(target)
            data = await asyncio.to_thread(self.app._mapping_store().read)
            jobs = [j for j in data['upload_jobs'].values()
                    if j.get('target_hash') == target and j.get('listing') and j.get('state') == 'seeding']
            del data
            result = []
            for job in jobs:
                if self.stopping():
                    break
                old = job.get('retention_check') or {}
                if old.get('status') in ('ready', 'held', 'failed') and fresh(old):
                    continue
                site, listing = verification_target(job)
                method = DIRECT_METHOD if site == job['target_site'] else CROSS_SITE_METHOD
                verify_site = None if method == DIRECT_METHOD else site
                proof = observation(job, method=method, verification_site=verify_site)
                await self.app._store_call('record_upload_retention', job['id'], job, proof)
                key = (site, listing['torrent_id'], target)
                cached = self.observations.get(key)
                if cached is not None and fresh(cached):
                    # Bind shared observations to each job; never renew their age.
                    for field in ('status', 'reason', 'checked_at', 'expires_at', 'completed',
                                  'other_seeders', 'own_peers_excluded', 'canonical_hash_verified'):
                        proof[field] = cached[field]
                    self.reused += 1
                elif site not in ('DEDBIT', 'BITSUSE'):
                    proof.update(status='held', reason='unsupported_site')
                elif site in self.failed_sites:
                    proof.update(status='failed', reason='fetch_failed')
                else:
                    async def inspect():
                        adapter = await self.session.adapter(site)
                        return await inspect_upload(adapter, job, listing,
                            method=method, verification_site=verify_site)
                    try:
                        proof = await asyncio.wait_for(inspect(), timeout=INSPECTION_TIMEOUT_SECONDS)
                    except Exception:
                        proof.update(status='failed', reason='fetch_failed')
                    self.inspected += 1
                    if proof['status'] == 'failed':
                        self.failed_sites.add(site)
                    self.observations[key] = dict(proof)
                await self.app._store_call('record_upload_retention', job['id'], job, proof)
                result.append(proof)
                cross = '' if verify_site is None else ' verify=' + str(verify_site)
                print('[Cleaner Upload] site=' + job['target_site'] + cross + ' job=' + job['id'][:12]
                      + ' status=' + proof['status'] + ' reason=' + proof['reason']
                      + ' other_seeders=' + str(proof['other_seeders'])
                      + ' completed=' + str(proof['completed']), flush=True)
            return result

    async def run_cleaner(self, cleaner, *, force_emergency=False):
        cleaner.upload_retention_refresher = self.refresh
        task = asyncio.create_task(asyncio.to_thread(cleaner.process, force_emergency=force_emergency))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            self.app.stop_event.set()
            # Keep the session alive until the thread leaves the purge path.
            try:
                await asyncio.shield(task)
            except Exception:
                pass
            raise


async def refresh_upload_retention(app, *, session=None):
    global_cfg = app.CFG.get('GLOBAL_CLEAN', {})
    stopping = lambda: getattr(app, 'stop_event', None) is not None and app.stop_event.is_set()
    if stopping(): return []
    if not any(n.get('enable') is True and app.NodeCleaner(None, n, global_cfg).enabled()
               for n in app.CFG.get('NODES', [])):
        return []
    data = await asyncio.to_thread(app._mapping_store().read)
    jobs = [j for j in data['upload_jobs'].values() if j.get('target_hash') and j.get('listing')
            and j.get('state') == 'seeding'
            and not ((j.get('retention_check') or {}).get('status') in ('ready', 'held', 'failed')
                     and fresh(j['retention_check']))]
    del data
    if not jobs: return []
    from upload_runner import UploadSession
    owns_session = session is None
    if owns_session: session = UploadSession(app, 'upload_retention_' + str(os.getpid()))
    result = []
    try:
        groups = {}
        for job in jobs:
            verify_site, listing = verification_target(job)
            method = DIRECT_METHOD if verify_site == job['target_site'] else CROSS_SITE_METHOD
            proof = observation(job, method=method, verification_site=verify_site)
            if method == DIRECT_METHOD:
                proof.pop('verification_site', None)
            await app._store_call('record_upload_retention', job['id'], job, proof)
            groups.setdefault(verify_site, []).append((job, listing, method, verify_site))
        for site, batch in groups.items():
            if stopping(): break
            adapter = None
            if site in ('DEDBIT', 'BITSUSE'):
                try: adapter = await session.adapter(site)
                except Exception: pass
            for job, listing, method, verify_site in batch:
                if stopping(): break
                if adapter:
                    proof = await inspect_upload(
                        adapter, job, listing,
                        method=method,
                        verification_site=None if method == DIRECT_METHOD else verify_site,
                    )
                else:
                    proof = observation(
                        job, 'failed', 'fetch_failed',
                        method=method,
                        verification_site=None if method == DIRECT_METHOD else verify_site,
                    )
                await app._store_call('record_upload_retention', job['id'], job, proof)
                result.append(proof)
                cross = '' if method == DIRECT_METHOD else ' verify=' + str(verify_site)
                print('[Cleaner Upload] site=' + job['target_site'] + cross + ' job=' + job['id'][:12]
                      + ' status=' + proof['status'] + ' reason=' + proof['reason']
                      + ' other_seeders=' + str(proof['other_seeders'])
                      + ' completed=' + str(proof['completed']), flush=True)
    finally:
        if owns_session:
            try: await session.close()
            except Exception as exc:
                print('[Cleaner Upload] browser_cleanup=failed error_type=' + type(exc).__name__)
    return result
