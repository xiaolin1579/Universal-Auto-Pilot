"""Read-only, complete obligation snapshots before Cleaner considers removal.

Missing endpoints, login redirects, pagination failures and unresolved hashes
retain protection. This collector never downloads payloads or changes tasks.
"""
import asyncio
from bisect import bisect_right
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urljoin, urlsplit, parse_qs

from bs4 import BeautifulSoup

from auto_upload import UploadBlocked
from torrent_metainfo import _extract_torrent_info_hash
from torrent_store import KINDS, fresh, utcnow
from upload_sites import authenticated, listing_identity, navigation_query, trusted_url

PATHS = {'hr': '/myhr.php', 'quest_seed': '/mybonus.php'}
QUEST_SYNC_SECONDS = 75
MIN_CLEANER_PROOF_LIFETIME = timedelta(minutes=5)
COMPLETED_QUEST_CHIP = re.compile(r'ครบแล้ว(?:\s*✔\ufe0f?)?')
VIP_EXEMPT_SUMMARY = re.compile(r'และอีก\s+[0-9,]+\s+ไฟล์')
VIP_BIND_LIMIT = 4
VIP_BIND_SECONDS = 18


@dataclass(frozen=True)
class ObligationPage:
    required: frozenset
    pages: frozenset
    exempt: frozenset | None = None
    completed: frozenset = frozenset()


GUARDIAN_HEADING_MARKERS = ('ขาดคนปล่อย', 'ผู้พิทักษ์', 'สัปดาห์นี้')


def _is_guardian_table(table):
    heading = table.find_previous('div', class_='lhead')
    text = heading.get_text(' ', strip=True) if heading else ''
    return any(marker in text for marker in GUARDIAN_HEADING_MARKERS)


def _hr_tables(soup):
    root = soup.select_one('#myhr')
    tables = (root or soup).select('table.t')
    headings = root.select('.lhead') if root else []
    scoped = soup.select_one('div.vipbox') is not None or any(
        'ระหว่าง' in h.get_text() and 'VIP' in h.get_text() for h in headings)
    if not scoped:
        return [(table, False) for table in tables if not _is_guardian_table(table)], None
    if root is None:
        raise UploadBlocked('VIP H&R sections are unverified')
    sections = {}
    for table in root.select('table.t'):
        if _is_guardian_table(table):
            continue
        heading = table.find_previous('div', class_='lhead')
        text = heading.get_text(' ', strip=True) if heading else ''
        if 'ก่อน' in text and 'VIP' in text and 'seed' in text:
            exempt = False
        elif 'ระหว่าง' in text and 'VIP' in text and 'ยกเว้น' in text:
            exempt = True
        else:
            raise UploadBlocked('VIP H&R table identity is unverified')
        if exempt in sections:
            raise UploadBlocked('VIP H&R table identity is ambiguous')
        if not exempt and 'และอีก' in table.get_text(' ', strip=True):
            raise UploadBlocked('Pre-VIP obligations are truncated')
        if not table.select_one('a[href*="details.php"], td.empty'):
            raise UploadBlocked('VIP H&R table has no verified rows or empty marker')
        sections[exempt] = table
    if set(sections) != {False, True}:
        raise UploadBlocked('VIP H&R sections are incomplete')
    return [(table, exempt) for exempt, table in sections.items()], set()


def parse_obligation_page(site, kind, html, current):
    if site != 'BEARBIT' or kind not in PATHS:
        raise UploadBlocked('No verified obligation page adapter for this site')
    trusted_url(site, current)
    if urlsplit(current).path != PATHS[kind]:
        raise UploadBlocked('Obligation page identity changed')
    soup = BeautifulSoup(html, 'html.parser')
    authenticated(soup, site, current)
    page_text = soup.get_text(' ', strip=True)
    if any(text in page_text for text in ('ระบบกำลัง อัพเดทข้อมูล', 'กรุณารอสักครู่')):
        raise UploadBlocked('Obligation page is not ready')
    ids = set(); exempt_ids = None; completed = set()
    if kind == 'hr':
        containers, exempt_ids = _hr_tables(soup)
        empty = any(table.select_one('td.empty') is not None for table, _ in containers)
        rows = [(row, exempt) for table, exempt in containers for row in table.select('tr')
                if not row.find('th') and not row.select_one('td.empty')]
        if not containers and not empty:
            raise UploadBlocked('H&R page structure is unverified')
    else:
        containers = soup.select('ul.bbx-qlist')
        if not containers:
            raise UploadBlocked('Seed Quest page structure is unverified')
        rows = [(row, False) for container in containers for row in container.select('li')]
        empty = not rows
    for row, exempt in rows:
        links = [a for a in row.select('a[href]') if urlsplit(urljoin(current, a['href'])).path == '/details.php']
        if not links:
            if exempt and VIP_EXEMPT_SUMMARY.fullmatch(row.get_text(' ', strip=True)):
                continue
            raise UploadBlocked('Obligation listing could not be identified')
        row_ids = {listing_identity(site, urljoin(current, a['href']))['torrent_id'] for a in links}
        if len(row_ids) != 1:
            raise UploadBlocked('Obligation listing identity is ambiguous')
        if exempt:
            if not any(span.get_text(' ', strip=True) == 'ยกเว้น' for span in row.select('span')):
                raise UploadBlocked('VIP exemption row is unverified')
            exempt_ids.update(row_ids)
            continue
        if kind == 'quest_seed':
            chips = {chip.get_text(' ', strip=True) for chip in row.select('span.bbx-chip')}
            if chips and all(COMPLETED_QUEST_CHIP.fullmatch(chip) for chip in chips):
                completed.update(row_ids)
                continue
        ids.update(row_ids)
    if exempt_ids is not None and ids & exempt_ids:
        raise UploadBlocked('Conflicting VIP exemption identity')
    if kind == 'hr' and not ids and not empty and exempt_ids is None:
        raise UploadBlocked('H&R page has no verified rows or empty marker')
    pages = set()
    for a in soup.select('a[href]'):
        url = urljoin(current, a['href']); parsed = urlsplit(url)
        if parsed.path != PATHS[kind]: continue
        query = parse_qs(parsed.query, keep_blank_values=True)
        paged = any(k in query for k in ('page', 'p', 'offset'))
        if 'next' in a.get('rel', []) and not paged:
            raise UploadBlocked('Obligation next page is unverified')
        if paged:
            trusted_url(site, url)
            if not set(query) <= {'page', 'p', 'offset'} or any(len(v) != 1 or not v[0].isdigit() for v in query.values()):
                raise UploadBlocked('Obligation pagination is unverified')
            pages.add(url)
    return ObligationPage(frozenset(ids), frozenset(pages),
                          None if exempt_ids is None else frozenset(exempt_ids),
                          frozenset(completed - ids))


def parse_snapshot(site, kind, html, current):
    page = parse_obligation_page(site, kind, html, current)
    return set(page.required), set(page.pages)


async def sync_site(app, adapter, max_pages=20, max_resolve=30, *, kinds=KINDS):
    site = adapter.site
    result = {}
    def stopping():
        stop = getattr(app, 'stop_event', None)
        return stop is not None and stop.is_set()
    for kind in kinds:
        if stopping(): return result
        path = PATHS[kind]
        quest = kind == 'quest_seed'
        deadline = asyncio.get_running_loop().time() + QUEST_SYNC_SECONDS

        async def read(callback, url, timeout):
            if not quest:
                return await callback(url)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError('Seed Quest read budget exhausted')
            return await asyncio.wait_for(callback(url), min(timeout, remaining))

        await app._store_call('record_failure', site, kind)
        stage = 'read_pages'
        try:
            if site != 'BEARBIT':
                raise UploadBlocked('No verified obligation page adapter for this site')
            pending = [adapter.origin + path]; visited = set(); required = set(); exempt = None
            completed = set()
            while pending:
                if stopping(): raise UploadBlocked('Obligation read interrupted by shutdown')
                if len(visited) >= max_pages:
                    raise UploadBlocked('Obligation pagination exceeds the read limit')
                url = pending.pop(0)
                if url in visited: continue
                html, current = await read(adapter.open, url, 25)
                if (urlsplit(current).path != urlsplit(url).path
                        or navigation_query(current) != navigation_query(url)):
                    raise UploadBlocked('Obligation pagination identity changed')
                page = parse_obligation_page(site, kind, html, current)
                if visited and (exempt is None) != (page.exempt is None):
                    raise UploadBlocked('Obligation page scope changed during pagination')
                if page.exempt is not None:
                    if exempt is None: exempt = set()
                    exempt.update(page.exempt)
                visited.add(url); required.update(page.required)
                completed.update(page.completed)
                pending.extend(sorted(page.pages - visited - set(pending)))
            stage = 'record_snapshot'
            completed.difference_update(required)
            if quest:
                snapshot = await app._store_call(
                    'record_required_snapshot', site, kind, required, 900, None, completed)
                missing = snapshot['missing_ids']
                offset = bisect_right(missing, snapshot['resolve_cursor']) if snapshot['resolve_cursor'] else 0
                unresolved = missing[offset:] + missing[:offset]
                exempt_unbound = []
            else:
                if exempt is None:
                    await app._store_call('record_required_snapshot', site, kind, required)
                else:
                    await app._store_call('record_required_snapshot', site, kind, required, 900, exempt)
                data = await asyncio.to_thread(app._mapping_store().read)
                unresolved = [tid for tid in sorted(required)
                              if not data['site_records'][site + ':' + tid].get('infohash')]
                exempt_unbound = [tid for tid in sorted(exempt or (), key=int, reverse=True)
                                  if not data['site_records'][site + ':' + tid].get('infohash')]
                del data
            stage = 'resolve_hashes'
            resolved = {}
            last_attempted = None
            attempts = 0
            for tid in unresolved[:max_resolve]:
                if stopping(): raise UploadBlocked('Obligation read interrupted by shutdown')
                if quest and asyncio.get_running_loop().time() >= deadline:
                    break
                last_attempted = tid
                attempts += 1
                try:
                    content = await read(adapter.download_listing, adapter.origin + '/details.php?id=' + tid, 20)
                    digest = _extract_torrent_info_hash(content)
                    if not digest:
                        raise UploadBlocked('Invalid obligation metainfo')
                except Exception:
                    if not quest:
                        raise
                    continue
                if quest:
                    resolved[tid] = digest
                else:
                    await app._store_call('bind_obligation_listing', site, tid, digest)
            if stopping(): raise UploadBlocked('Obligation read interrupted by shutdown')
            if quest:
                missing = (await app._store_call('finish_quest_resolution', site, snapshot['snapshot_id'],
                                                 resolved, last_attempted)
                           if last_attempted is not None else unresolved)
                complete = missing == []
            else:
                complete = await app._store_call('finalize_required_snapshot', site, kind)
            result[kind] = {'status': 'ok' if complete else 'unresolved_hashes',
                            'required': len(required), 'pages': len(visited)}
            if exempt is not None:
                # Approved exemption rows can be bound using the exact listing's
                # metainfo. Missing optional bindings do not invalidate others.
                stage = 'resolve_exempt_hashes'
                bound = {}
                if complete and exempt_unbound:
                    remaining_slots = min(VIP_BIND_LIMIT, max(0, max_resolve - len(unresolved)))
                    loop = asyncio.get_running_loop()
                    exempt_deadline = loop.time() + VIP_BIND_SECONDS
                    for tid in exempt_unbound[:remaining_slots]:
                        if stopping():
                            break
                        remaining = exempt_deadline - loop.time()
                        if remaining <= 0:
                            break
                        try:
                            content = await asyncio.wait_for(
                                adapter.download_listing(adapter.origin + '/details.php?id=' + tid),
                                timeout=min(6, remaining))
                            digest = _extract_torrent_info_hash(content)
                        except Exception:
                            continue
                        if digest:
                            bound[tid] = digest
                    if stopping():
                        raise UploadBlocked('Obligation read interrupted by shutdown')
                    if bound:
                        await app._store_call('bind_obligation_listings', site, bound)
                result[kind].update(exempt=len(exempt), scope='explicit_listings',
                                    exempt_bound=len(exempt) - len(exempt_unbound) + len(bound),
                                    exempt_unbound=len(exempt_unbound) - len(bound))
            if quest:
                if missing is None:
                    result[kind] = {'status': 'failed', 'stage': 'snapshot_changed'}
                else:
                    result[kind].update(completed=len(completed), attempts=attempts,
                                        resolved=len(resolved), unresolved=len(missing))
        except Exception as exc:
            await app._store_call('record_failure', site, kind)
            result[kind] = {'status': 'failed', 'stage': stage, 'error_type': type(exc).__name__}
        details = ' '.join(f'{key}={value}' for key, value in result[kind].items())
        print(f'[Cleaner Sync] site={site} kind={kind} {details}', flush=True)
    return result


async def refresh_before_cleaner(app, *, session=None):
    global_cfg = app.CFG.get('GLOBAL_CLEAN', {})
    if not any(n.get('enable') is True and app.NodeCleaner(None, n, global_cfg).enabled()
               for n in app.CFG.get('NODES', [])):
        return {}
    repaired = await app._store_call('reconcile_verified_listings')
    print('[Cleaner Ledger] created={created} bound={bound} conflicts={conflicts}'.format(**repaired))
    data = await asyncio.to_thread(app._mapping_store().read)
    configs = {s.get('name', '').upper(): s for s in app.CFG.get('SITE', []) if s.get('enable') is True}
    result = {}
    # A missing website implementation is not evidence that obligations are clear.
    for site in ('DEDBIT', 'BITSUSE', 'TORRENTDD'):
        if site in configs:
            mode = global_cfg.get('site_obligations', {}).get(site)
            result[site] = {'status': 'configured_cleaner_policy' if mode == 'cleaner_policy'
                            and site in ('DEDBIT', 'BITSUSE') else 'unsupported_obligations_retained'}
    if 'BEARBIT' not in configs:
        return result
    proofs = data['site_sync'].get('BEARBIT', {})
    required_until = utcnow() + MIN_CLEANER_PROOF_LIFETIME
    needs = tuple(k for k in KINDS if not (
        proofs.get(k, {}).get('status') == 'ok' and fresh(proofs[k], required_until)
        and (k != 'quest_seed' or 'completed_count' in proofs[k])
        and proofs[k].get('verification_method') == 'authenticated_complete_site_page_hashes'))
    if not needs:
        result['BEARBIT'] = {'status': 'fresh'}
        return result
    from upload_runner import UploadSession
    owns_session = session is None
    if owns_session: session = UploadSession(app, 'cleaner_' + str(os.getpid()))
    try:
        adapter = await session.adapter('BEARBIT')
        result['BEARBIT'] = await sync_site(app, adapter, kinds=needs)
    except Exception as exc:
        for kind in needs: await app._store_call('record_failure', 'BEARBIT', kind)
        result['BEARBIT'] = {'status': 'failed', 'error_type': type(exc).__name__}
        print('[Cleaner Sync] site=BEARBIT status=failed error_type=' + type(exc).__name__)
    finally:
        if owns_session:
            try:
                await session.close()
            except Exception as exc:
                print('[Cleaner Sync] browser_cleanup=failed error_type=' + type(exc).__name__)
    return result


@asynccontextmanager
async def cleaner_evidence_cycle(app):
    """Share a session from obligation sync through candidate-only peer checks."""
    from upload_runner import UploadSession
    from auto_upload_retention import CleanerUploadChecks
    from node_maintenance import maintenance_step
    session = UploadSession(app, 'cleaner_' + str(os.getpid()))
    checks = CleanerUploadChecks(app, session)
    try:
        if not checks.stopping():
            await maintenance_step('all', 'obligations', lambda: refresh_before_cleaner(app, session=session),
                                   stop=getattr(app, 'stop_event', None))
        yield checks
    finally:
        try:
            closed = await maintenance_step('all', 'browser_cleanup', session.close,
                                            stop=getattr(app, 'stop_event', None))
            if closed is False:
                raise UploadBlocked('Cleaner browser cleanup was not confirmed')
        except Exception as exc:
            raise UploadBlocked('Cleaner browser cleanup failed: ' + type(exc).__name__) from None
        print('[Cleaner Upload Summary] targets=' + str(len(checks.attempted))
              + ' inspected=' + str(checks.inspected) + ' reused=' + str(checks.reused)
              + ' failed_sites=' + str(len(checks.failed_sites)), flush=True)


async def refresh_cleaner_evidence(app):
    """Share one browser for obligation and upload-peer checks in this cycle."""
    stop = getattr(app, 'stop_event', None)
    if stop is not None and stop.is_set():
        return {'obligations': {}, 'uploads': []}
    from upload_runner import UploadSession
    from auto_upload_retention import refresh_upload_retention
    session = UploadSession(app, 'cleaner_' + str(os.getpid()))
    try:
        obligations = await refresh_before_cleaner(app, session=session)
        uploads = [] if stop is not None and stop.is_set() else await refresh_upload_retention(app, session=session)
        return {'obligations': obligations, 'uploads': uploads}
    finally:
        try:
            await session.close()
        except Exception as exc:
            raise UploadBlocked('Cleaner browser cleanup failed: ' + type(exc).__name__) from None
