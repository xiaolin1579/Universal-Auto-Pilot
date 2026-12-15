"""Opt-in runtime integration. No website publication unless enable_publish is true."""
from auto_upload import DraftBlocked, UploadBlocked
import asyncio
import threading
from collections import Counter
from copy import deepcopy
from time import monotonic
from upload_logging import log_event
import os
from pathlib import Path
from urllib.parse import urlsplit
from auto_upload import (UploadLedger, UploadWorker, select_rule, select_rules, compatible_prepared_rule, PUBLISH_CONFIRMATIONS,
                         MAX_PUBLICATION_RECONCILIATIONS)
from torrent_metainfo import verify_completed
from upload_sites import BrowserSite
from upload_notifications import UploadNotifications, safe_error
from upload_schedule import UploadSchedule
from upload_pipeline import ClientAccess, StorageSeedGate
from upload_cache import SourceCache
from upload_browser_recovery import BrowserPreparationTimeout, browser_disconnected, recover_browser

SESSION_PREPARE_TIMEOUT_SECONDS = 120
SESSION_CLEANUP_TIMEOUT_SECONDS = 30


def upload_browser_needs_images(app):
    """ภาพใน browser อัปโหลดจำเป็นเฉพาะไซต์ที่ใช้ captcha OCR เท่านั้น"""
    setting = (app.CFG.get('SETTING') or {}).get('browser_upload_images')
    if setting is not None:
        return bool(setting)
    return any(
        str(site.get('name', '')).upper() == 'UNLIMITZ' and site.get('enable') is True
        for site in app.CFG.get('SITE', [])
    )


def ledger_for(app):
    cfg = app.CFG.get('AUTO_UPLOAD', {})
    directory = Path(cfg.get('artifact_dir') or Path(app.BASE_DIR) / 'upload_artifacts')
    if not directory.is_absolute(): directory = Path(app.BASE_DIR) / directory
    return UploadLedger(app._mapping_store(), directory)


def client_for(app, node):
    factory = app.CLIENTS.adapter_for(node).upload_factory
    if factory is None:
        raise UploadBlocked('This client does not support inventory/files/paused-add/recheck/resume capabilities for upload')
    return factory(node)


class UploadSession:
    def __init__(self, app, profile_name='auto_upload'):
        self.app = app
        self.profile_name = profile_name
        self.browser = None
        self.adapters = {}
        self._first_tab_used = False
        self._shared_tab = None
        self._active_site = None
        self._restart_remaining = 1
        self._web_unavailable = False
        self._prepare_stage = None
        self._cleanup_pending = False
        self._profile_adapter = None
        self._profile_login_attempted = False
        settings = (getattr(app, 'CFG', {}) or {}).get('SETTING') or {}
        self._reuse_tab = settings.get('browser_reuse_upload_tab', True) is True

    async def _activate_site(self, site):
        # Callers finish one site's operation before requesting another adapter.
        # Keep cookies in the profile, but discard the previous site's DOM/form.
        if self._reuse_tab and self._shared_tab is not None and self._active_site != site:
            self._prepare_stage = 'switch_site'
            await asyncio.wait_for(self._shared_tab.get('about:blank'), timeout=10)
            for adapter in self.adapters.values():
                adapter.form = None
        self._active_site = site

    async def _read_my_uploads(self, adapter):
        from shared_user_stats import shared_account_key
        from upload_profile import read_profile_uploads

        if adapter.site == 'DEDBIT':
            return await read_profile_uploads(adapter)
        configs = {entry['name'].upper(): entry for entry in self.app.CFG.get('SITE', [])
                   if entry.get('enable') is True and entry.get('name')}
        dedbit, bitsuse = configs.get('DEDBIT', {}), configs.get('BITSUSE', {})
        account = shared_account_key('DEDBIT', dedbit.get('username'))
        if account is None or account != shared_account_key('BITSUSE', bitsuse.get('username')):
            return []
        if self._profile_adapter is None:
            if self._profile_login_attempted or self.browser is None:
                return []
            self._profile_login_attempted = True
            # Check the shared profile without taking the active BITSUSE tab
            # away from its submission result.
            tab = await self.browser.get('about:blank', new_tab=True)
            if not await self.app.ensure_site_logged_in(tab, dedbit):
                return []
            self._profile_adapter = BrowserSite('DEDBIT', tab)
        return await read_profile_uploads(self._profile_adapter)

    async def adapter(self, site):
        # Retrying this constructor can only repeat navigation/login, never a
        # worker's publication or client operation.
        for attempt in range(2):
            if self._web_unavailable:
                raise UploadBlocked('Browser connection unavailable until the next cycle')
            try:
                self._prepare_stage = 'check_session'
                prepare_started = monotonic()
                try:
                    return await asyncio.wait_for(self._adapter(site), timeout=SESSION_PREPARE_TIMEOUT_SECONDS)
                except TimeoutError:
                    log_event('session_timeout', site=site, stage=self._prepare_stage,
                              reason='preparation_timeout', elapsed_seconds=round(monotonic()-prepare_started, 2))
                    raise BrowserPreparationTimeout('Site session preparation timed out') from None
            except asyncio.CancelledError:
                # The caller may stop during cookies/login or a partial launch.
                # Cancel preparation before closing; never reuse its half-ready tab.
                self._web_unavailable = True
                try:
                    await self.close()
                except Exception as cleanup_error:
                    log_event('browser_unavailable', reason='cancel_cleanup_failed',
                              error_type=type(cleanup_error).__name__)
                raise
            except Exception as error:
                if not browser_disconnected(error):
                    raise
                await self.connection_failed(error)
                if attempt or self._web_unavailable:
                    raise UploadBlocked('Browser connection unavailable until the next cycle') from error

    async def connection_failed(self, error):
        if not browser_disconnected(error):
            return False
        if self._web_unavailable:
            return True
        process = getattr(self.browser, '_process', None)
        state = ('unverified' if process is None else
                 'chrome_running' if process.returncode is None else 'chrome_exited')
        log_event('browser_failure', error_type=type(error).__name__, status=state,
                  counts={'restart_remaining': self._restart_remaining})
        try:
            closed = await self.close()
        except Exception as cleanup_error:
            self._web_unavailable = True
            log_event('browser_unavailable', reason='cleanup_failed', error_type=type(cleanup_error).__name__)
            return True
        if not closed or self._restart_remaining == 0:
            self._web_unavailable = True
            log_event('browser_unavailable', reason='restart_budget_exhausted' if closed else 'cleanup_unverified')
        else:
            self._restart_remaining -= 1
            log_event('browser_recovery', reason='fresh_session_before_next_read')
        return True

    async def _adapter(self, site):
        if self.browser is not None:
            process = getattr(self.browser, '_process', None)
            code = getattr(process, 'returncode', None)
            tabs = [adapter.tab for adapter in self.adapters.values()]
            if self._shared_tab is not None: tabs.append(self._shared_tab)
            if (type(code) is int or any(type(getattr(getattr(tab, 'socket', None), 'close_code', None)) is int
                                        for tab in tabs)):
                raise ConnectionError('Connection closed')
        if self.browser is None:
            self.adapters.clear()
            self._shared_tab = None
            self._active_site = None
            self._profile_adapter = None
            self._profile_login_attempted = False
        if site in self.adapters:
            await self._activate_site(site)
            return self.adapters[site]
        config = next((s for s in self.app.CFG.get('SITE', [])
                       if s.get('name', '').upper() == site and s.get('enable') is True), None)
        if config is None: raise UploadBlocked('Site is not enabled: ' + site)
        if self.browser is None:
            log_event('browser_start', site=site)
            self._prepare_stage = 'launch_browser'
            # launch_any_browser tracks Chrome/profile before start() completes.
            self._cleanup_pending = True
            args = ['--proxy-server=' + os.environ['HTTPS_PROXY']] if os.environ.get('HTTPS_PROXY') else []
            self.browser = await self.app.launch_any_browser(
                self.profile_name, args,
                enable_images=upload_browser_needs_images(self.app),
            )
            self._first_tab_used = False
        await self._activate_site(site)
        if self._reuse_tab and self._shared_tab is not None:
            tab = self._shared_tab
        elif self._first_tab_used:
            self._prepare_stage = 'open_tab'
            tab = await self.browser.get('about:blank', new_tab=True)
        else:
            # nodriver starts with a chrome://newtab page; navigate it instead
            # of leaving it open and creating another blank tab.
            self._prepare_stage = 'open_tab'
            tab = await self.browser.get('about:blank')
            self._first_tab_used = True
        if self._reuse_tab:
            self._shared_tab = tab
        log_event('site_login', site=site)
        self._prepare_stage = 'cookies_and_login'
        if not await self.app.ensure_site_logged_in(tab, config):
            raise RuntimeError('Site login failed: ' + site)
        async def tab_factory():
            if self.browser is None:
                raise RuntimeError('Browser is not available')
            return await self.browser.get('about:blank', new_tab=True)
        adapter = BrowserSite(site, tab, enabled_paths={urlsplit(z.get('url', '')).path
                    for z in config.get('target_urls', []) if isinstance(z, dict) and z.get('enable', True)},
                    cfg=self.app.CFG, tab_factory=tab_factory)
        if site in ('DEDBIT', 'BITSUSE'):
            adapter.read_my_uploads = lambda: self._read_my_uploads(adapter)
        log_event('site_ready', site=site)
        self.adapters[site] = adapter
        return adapter

    async def close(self):
        if self.browser is not None or self._cleanup_pending:
            log_event('browser_close')
            if not self.app.kill_specific_browser():
                return False
            self.adapters.clear()
            self._shared_tab = None
            self._profile_adapter = None
            self._profile_login_attempted = False
            self._active_site = None
            self.browser = None
            self._first_tab_used = False
            self._cleanup_pending = True
            cleanup_started = monotonic()
            try:
                cleaned = await asyncio.wait_for(self.app.cleanup_profile(), timeout=SESSION_CLEANUP_TIMEOUT_SECONDS)
            except TimeoutError:
                log_event('session_timeout', stage='cleanup_profile', reason='cleanup_deadline',
                          elapsed_seconds=round(monotonic()-cleanup_started, 2))
                raise
            if cleaned:
                self.app.kill_xvfb()
                self._cleanup_pending = False
            else:
                return False
        return True


async def prepare_job(app, session, node, source_hash, details_url, zone, target_site=None):
    client = client_for(app, node)
    source_adapter = await session.adapter('BEARBIT')
    metadata, content = await source_adapter.read_source(details_url, source_hash, zone)
    rule = select_rule(app.CFG.get('AUTO_UPLOAD', {}).get('rules', []), metadata, target_site)
    return await _prepare_destination(app, session, client, source_hash, metadata, content, rule)


async def _prepare_destination(app, session, client, source_hash, metadata, content, rule):
    stage = 'source inventory'
    log_event('prepare_stage', source_hash=source_hash, node=client.name, site=rule['target_site'], stage=stage)
    try:
        inventory, files = await asyncio.to_thread(lambda: (client.inventory(source_hash), client.files(source_hash)))
        stage = 'source manifest'
        log_event('prepare_stage', source_hash=source_hash, node=client.name, site=rule['target_site'], stage=stage)
        verify_completed(content, inventory, files)
        stage = 'destination login'
        log_event('prepare_stage', source_hash=source_hash, node=client.name, site=rule['target_site'], stage=stage)
        dest = await session.adapter(rule['target_site'])
        stage = 'destination form'
        log_event('prepare_stage', source_hash=source_hash, node=client.name, site=rule['target_site'], stage=stage)
        spec = await dest.load_form({'target_site': rule['target_site'], 'target_zone': metadata['zone'], 'metadata': metadata,
                                    'target_category': str(rule['target_category']), 'rule': rule}, require_ready=False)
        stage = 'prepare artifacts'
        log_event('prepare_stage', source_hash=source_hash, node=client.name, site=rule['target_site'], stage=stage)
        ledger = ledger_for(app)
        job = await asyncio.to_thread(ledger.prepare, content, inventory, files, metadata, rule,
                                       spec['announce'], readiness=spec['readiness'], form_schema=spec)
        from category_review import category_settings, review_categories
        settings = category_settings(app.CFG.get('AUTO_UPLOAD', {}), app.BASE_DIR)
        if settings.get('enable') is True and job['state'] in ('draft', 'prepared'):
            stage = 'category review'
            job = await review_categories(ledger, job['id'], spec, content, settings, settings['cache_dir'])
        if (app.CFG.get('AUTO_UPLOAD', {}).get('enable_publish') is True
                and job['state'] in ('draft', 'prepared')
                and not job.get('category_review', {}).get('issues')):
            stage = 'publication confirmations'
            log_event('prepare_stage', source_hash=source_hash, node=client.name, site=rule['target_site'], stage=stage)
            await asyncio.to_thread(ledger.confirm_for_publish, job['id'])
            job = ledger.get(job['id'])
        log_event('prepare_result', job)
        return job
    except Exception as exc:
        safe_reasons = {
            'Auto-upload currently supports v1 torrents only': 'v2/hybrid source unsupported; Auto Upload requires v1',
            **{text: text for text in (
                'Missing v1 piece hashes', 'Piece count does not match file sizes',
                'Symlinks need a dedicated client adapter',
                'Source is incomplete or does not match the exported torrent',
                'Source file inventory unavailable',
                'One or more source files are incomplete, including deselected files',
                'Source client file paths or sizes do not match metainfo',
                'Unsupported upload route or category', 'Unrecognized target announce',
                'Variant did not preserve payload with a distinct hash')},
        }
        reason = str(exc) if isinstance(exc, UploadBlocked) else safe_reasons.get(str(exc), type(exc).__name__)
        raise UploadBlocked(stage + ': ' + reason) from None


def enabled_rule(cfg, job):
    # Disabling or changing a rule invalidates publication of its older prepared jobs.
    def normalized(rule):
        if not isinstance(rule, dict):
            return None
        result = dict(rule)
        if cfg.get('enable_publish') is True:
            confirmations = result.get('confirmations', {})
            if (not isinstance(confirmations, dict)
                    or set(confirmations) - PUBLISH_CONFIRMATIONS.get(job['target_site'], set())
                    or any(type(value) is not bool for value in confirmations.values())):
                return None
            result.pop('confirmations', None)
        return result
    expected = normalized(job['rule'])
    return expected is not None and any(isinstance(r, dict) and r.get('enable') is True
        and normalized(r) == expected for r in cfg.get('rules', []))


async def run_cycle(app, active_nodes):
    cfg = app.CFG.get('AUTO_UPLOAD', {})
    if cfg.get('enable') is not True:
        log_event('cycle_disabled')
        return []
    recheck_wait = cfg.get('recheck_wait_seconds', 120)
    if type(recheck_wait) is not int or not 0 <= recheck_wait <= 1800:
        raise UploadBlocked('Recheck wait must be an integer from 0 to 1800 seconds')
    cache_mb = cfg.get('source_cache_max_mb', 16)
    if type(cache_mb) is not int or not 0 <= cache_mb <= 128:
        raise UploadBlocked('Source cache budget must be an integer from 0 to 128 MiB')
    draft_retry = cfg.get('draft_retry_seconds', 86400)
    if type(draft_retry) is not int or not 0 <= draft_retry <= 604800:
        raise UploadBlocked('Draft retry must be an integer from 0 to 604800 seconds')
    discovery_sources = cfg.get('discovery_max_sources', 20)
    discovery_seconds = cfg.get('discovery_max_seconds', 120)
    if type(discovery_sources) is not int or not 1 <= discovery_sources <= 200:
        raise UploadBlocked('Discovery source budget must be an integer from 1 to 200')
    if type(discovery_seconds) is not int or not 1 <= discovery_seconds <= 600:
        raise UploadBlocked('Discovery time budget must be an integer from 1 to 600 seconds')
    started = monotonic()
    ledger = ledger_for(app)
    notices = UploadNotifications(app, ledger)
    from category_review import category_settings
    settings = category_settings(cfg, getattr(app, 'BASE_DIR', '.'))
    worker = UploadWorker(ledger, enable_publish=cfg.get('enable_publish') is True, category_review=settings)
    session = UploadSession(app)
    access = ClientAccess(lambda node: client_for(app, node))
    seed_gate = StorageSeedGate(app, ledger, active_nodes, access)
    seed_tasks = {}
    seed_stop = threading.Event()
    nodes = {node.name: node for node, _ in active_nodes}
    outcomes = []
    skipped = Counter()
    considered = 0
    discovered = 0
    queued = 0
    status = 'completed'
    source_cache = SourceCache(cache_mb * 1024 * 1024)
    source_errors = set()
    completed_by_node = {}
    schedule = UploadSchedule(ledger.store, settings, draft_retry)
    discovery = None
    reserved_discovery = False
    def stopping():
        event = getattr(app, 'stop_event', None)
        return seed_stop.is_set() or (event is not None and event.is_set())
    limit = max(1, min(int(cfg.get('max_jobs_per_cycle', 1)), 10))
    log_event('cycle_start', nodes=len(nodes), max_jobs=limit,
              publish=cfg.get('enable_publish') is True, seed=cfg.get('enable_seed') is True,
              resume=cfg.get('enable_resume') is True, recheck_wait_seconds=recheck_wait,
              max_rechecks_per_storage=seed_gate.max_rechecks)

    def skip(job, reason, detail=True):
        skipped[reason] += 1
        if detail:
            log_event('job_skip', job, reason=reason)

    def at_limit():
        if len(outcomes) + len(seed_tasks) >= limit:
            log_event('cycle_limit', processed=len(outcomes), max_jobs=limit, remaining=max(0, queued-considered))
            return True
        return False

    def record_result(job, job_started, *, completed=None, deferred=None):
        notices.record(job)
        outcome = {'id': job['id'], 'state': job['state']}
        if deferred:
            outcome['deferred'] = deferred
            skip(job, deferred)
        outcomes.append(outcome)
        log_event('job_result', job, elapsed_seconds=round((completed or monotonic())-job_started, 2))

    async def record_error(job, exc, job_started, *, web=True):
        if isinstance(exc, DraftBlocked):
            schedule.record_draft(exc.job)
        elif web:
            await recover_browser(session, exc)
        current = ledger.get(job['id'])
        reason = safe_error(exc, current)
        log_event('job_error', current, reason=reason, error_type=type(exc).__name__,
                  elapsed_seconds=round(monotonic()-job_started, 2))
        notices.record(current, reason)
        outcome = {'id': job['id'], 'state': current['state'], 'error': reason}
        if current['state'] == 'publication_uncertain' and current.get('last_publication_failure'):
            outcome['publication_failure'] = current['last_publication_failure']
        outcomes.append(outcome)

    async def finish_seed(task):
        nonlocal status
        job, job_started = seed_tasks[task]
        try:
            result, deferred, completed = await asyncio.shield(task)
        except Exception as exc:
            await record_error(job, exc, job_started, web=False)
        else:
            record_result(result, job_started, completed=completed, deferred=deferred)
        del seed_tasks[task]
        if stopping():
            status = 'stopped'

    async def drain_seeds():
        async def drain():
            results = await asyncio.gather(
                *(finish_seed(task) for task in seed_tasks), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result

        cleanup = asyncio.create_task(drain())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            seed_stop.set()
            await asyncio.shield(cleanup)
            raise

    async def seed_in_background(job, client, job_started):
        # Keep the client workers bounded and allow one web job ahead.
        if len(seed_tasks) >= seed_gate.max_rechecks:
            await asyncio.wait(seed_tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in tuple(seed_tasks):
            if task.done():
                await finish_seed(task)
        if stopping():
            record_result(ledger.get(job['id']), job_started)
            return
        log_event('job_start', job, stage='seed')
        log_event('seed_queued', job)
        async def run_seed():
            result, deferred = await asyncio.to_thread(seed_gate.run, worker, job['id'], client,
                cfg.get('enable_resume') is True, recheck_wait, stopping)
            return result, deferred, monotonic()
        seed_tasks[asyncio.create_task(run_seed())] = (job, job_started)
        await asyncio.sleep(0)

    async def process_job(job, node, *, newly_prepared=False):
        nonlocal status
        job_started = monotonic()
        if stopping():
            status = 'stopped'
            if newly_prepared:
                notices.record(job)
                outcomes.append({'id': job['id'], 'state': job['state']})
                log_event('job_result', job, elapsed_seconds=round(monotonic()-job_started, 2))
            return
        try:
            if (cfg.get('category_review', {}).get('enable') is True and job['state'] in ('draft', 'prepared')):
                from upload_classifier import origin_requires_review
                if origin_requires_review(job):
                    job = await worker.review_categories(job['id'], None, None)
                    schedule.record_draft(job)
                    skip(job, 'category_origin_requires_review')
                    notices.record(job, 'Category review requires attention: origin_requires_review')
                    if newly_prepared:
                        outcomes.append({'id': job['id'], 'state': job['state']})
                        log_event('job_result', job, elapsed_seconds=round(monotonic()-job_started, 2))
                    return
            client = access.client(node)
            acted = newly_prepared
            if job['state'] in ('draft', 'prepared') and cfg.get('enable_publish') is True and not stopping():
                # Discovery just loaded the form, reviewed categories and confirmed
                # factual fields. An incomplete draft cannot advance by doing it twice.
                if newly_prepared and job['state'] == 'draft':
                    raise DraftBlocked(job)
                # A missing client entry is not proof of deleted files. Defer it
                # without opening the site or spending a slot on this cycle.
                if (job['state'] == 'prepared' and not newly_prepared
                        and job['source_hash'] not in completed_by_node.get(node.name, ())):
                    source = await asyncio.to_thread(client.inventory, job['source_hash'], missing_ok=True)
                    if source is None:
                        skip(job, 'source_torrent_missing')
                        return
                log_event('job_start', job, stage='publish')
                adapter = await session.adapter(job['target_site'])
                if not stopping():
                    acted = True
                    job = await worker.publish(job['id'], adapter, client)
            elif job['state'] in ('published', 'verification_failed') and not stopping():
                log_event('job_start', job, stage='verify_canonical')
                adapter = await session.adapter(job['target_site'])
                if not stopping():
                    acted = True
                    job = await worker.verify_publication(job['id'], adapter)
            if job['state'] in ('verified', 'rechecking', 'seed_uncertain') and cfg.get('enable_seed') is True and not stopping():
                await seed_in_background(job, client, job_started)
                return
            if stopping(): status = 'stopped'
            if acted:
                record_result(job, job_started)
            elif not stopping():
                skip(job, 'seed_disabled' if job['state'] in ('verified', 'rechecking', 'seed_uncertain') else 'publish_disabled')
        except Exception as exc:
            await record_error(job, exc, job_started)

    async def discover_jobs():
        nonlocal discovered, status
        discovery_started = monotonic()
        deadline = discovery_started + discovery_seconds
        paused = 0
        attempts = 0
        first_discovered = discovered
        reason = 'exhausted'
        try:
            # Retain only source identities while web/client work overlaps.
            data = ledger.store.read()
            existing = {(j['source_hash'], j['target_site']) for j in data['upload_jobs'].values()}
            records = [{k: r.get(k) for k in ('site', 'torrent_id', 'infohash')}
                       for r in data['site_records'].values() if r.get('site') == 'BEARBIT' and r.get('infohash')]
            del data
            configured = [r for r in cfg.get('rules', []) if isinstance(r, dict) and r.get('enable') is True]
            zones = sorted({r.get('source_zone') for r in configured if r.get('source_zone') in ('normal', 'special')})
            supported = []
            for node in nodes.values():
                if app.CLIENTS.adapter_for(node).upload_factory is None:
                    log_event('inventory', node=node.name, reason='client_unsupported')
                else:
                    supported.append(node)
            candidates = [(node, record, zone) for node in supported for record in records for zone in zones
                          if any(r.get('source_zone') == zone and (record['infohash'], r.get('target_site')) not in existing
                                 for r in configured)]
            for candidate in schedule.source_order(candidates):
                node, record, zone = candidate
                if stopping():
                    status = 'stopped'; reason = 'stopped'
                    return
                if getattr(session, '_web_unavailable', False) is True:
                    skipped['browser_unavailable'] += 1
                    reason = 'browser_unavailable'
                    return
                if attempts >= discovery_sources or monotonic() >= deadline:
                    reason = 'source_budget' if attempts >= discovery_sources else 'time_budget'
                    log_event('discovery_limit', reason=reason, processed=attempts)
                    return
                source_hash = record['infohash']
                pending = {r.get('target_site') for r in configured if r.get('source_zone') == zone
                           and (source_hash, r.get('target_site')) not in existing}
                if not pending:
                    continue
                if node.name not in completed_by_node:
                    log_event('inventory', node=node.name, stage='read')
                    inventory = await asyncio.to_thread(access.inventory, node)
                    if not isinstance(inventory, list):
                        log_event('inventory', node=node.name, reason='inventory_unavailable')
                        completed_by_node[node.name] = set()
                    else:
                        completed_by_node[node.name] = {str(t.get('hash', '')).lower() for t in inventory
                                                       if t.get('progress') == 1 and t.get('amount_left') == 0}
                        log_event('inventory', node=node.name, total=len(inventory), completed=len(completed_by_node[node.name]))
                    inventory = None
                if source_hash not in completed_by_node[node.name]:
                    continue
                cache_key = (source_hash, record['torrent_id'], zone)
                if cache_key in source_errors:
                    skipped['source_already_checked'] += 1
                    continue
                schedule.source_attempted(candidate)
                url = 'https://bearbit.org/details.php?id=' + record['torrent_id']
                try:
                    log_event('stage', node=node.name, source_hash=source_hash, stage='read_source_' + zone)
                    client = access.client(node)
                    source_adapter = await session.adapter('BEARBIT')
                    cached = source_cache.get(cache_key)
                    if cached is None:
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            reason = 'time_budget'
                            log_event('discovery_limit', reason=reason, processed=attempts)
                            return
                        attempts += 1
                        try:
                            metadata, content = await asyncio.wait_for(
                                source_adapter.read_source(url, source_hash, zone), timeout=remaining)
                        except TimeoutError:
                            if monotonic() < deadline:
                                raise
                            reason = 'time_budget'
                            log_event('discovery_limit', reason=reason, processed=attempts)
                            return
                        source_cache.put(cache_key, (deepcopy(metadata), content))
                    else:
                        metadata, content = cached
                    cached = None
                    metadata = deepcopy(metadata)
                    rules = select_rules(cfg.get('rules', []), metadata)
                except Exception as exc:
                    await recover_browser(session, exc)
                    if isinstance(exc, UploadBlocked) and str(exc) in (
                            'Source category is not present in this BearBit zone',
                            'An explicit category rule is required for this BearBit category'):
                        source_errors.add(cache_key)
                    log_event('source_error', node=node.name, source_hash=source_hash,
                              reason=safe_error(exc), error_type=type(exc).__name__)
                    continue
                for rule in rules:
                    if stopping():
                        status = 'stopped'; reason = 'stopped'
                        return
                    pair = (source_hash, rule['target_site'])
                    if pair in existing:
                        continue
                    try:
                        job = await _prepare_destination(app, session, client, source_hash, metadata, content, rule)
                    except Exception as exc:
                        await recover_browser(session, exc)
                        log_event('source_error', node=node.name, source_hash=source_hash, site=rule['target_site'],
                                  stage='prepare_destination', reason=safe_error(exc), error_type=type(exc).__name__)
                        if getattr(session, '_web_unavailable', False) is True:
                            reason = 'browser_unavailable'
                            return
                        continue
                    discovered += 1
                    existing.add(pair)
                    yielded = monotonic()
                    reason = 'cycle_end'
                    try:
                        yield job, node
                    finally:
                        # Also exclude publication time when the caller closes
                        # the generator immediately after reaching its job quota.
                        pause = monotonic() - yielded
                        paused += pause
                        deadline += pause
                    reason = 'exhausted'
        finally:
            schedule.flush_sources()
            log_event('discovery_summary', processed=attempts, discovered=discovered-first_discovered,
                      reason=reason, elapsed_seconds=round(monotonic()-discovery_started-paused, 2))

    async def discover_one():
        try:
            job, node = await discovery.__anext__()
        except StopAsyncIteration:
            return False
        await process_job(job, node, newly_prepared=True)
        return True

    try:
        if stopping():
            status = 'stopped'
            return outcomes
        jobs = schedule.ordered(list(ledger.store.read()['upload_jobs'].values()))
        jobs.sort(key=lambda job: job['state'] != 'rechecking')
        queued = len(jobs)
        log_event('queue', queued=queued, counts=dict(Counter(job['state'] for job in jobs)))
        discovery = discover_jobs()
        # Start existing client work before a reserved discovery turn can wait
        # on website navigation. The pending worker still reserves the job quota.
        early_job = next((job for job in jobs if cfg.get('enable_seed') is True
            and job['state'] in ('rechecking', 'verified', 'seed_uncertain')
            and job.get('publication_retry', {}).get('manual_publish_required') is not True
            and job['source_node'] in nodes and enabled_rule(cfg, job)), None)
        if early_job is not None:
            considered += 1
            schedule.attempted(early_job)
            await process_job(early_job, nodes[early_job['source_node']])
        if schedule.discovery_first and jobs and not at_limit() and not stopping():
            reserved_discovery = await discover_one()
        # Ambiguous publication/in-flight adds stay held. Uncertain seed jobs
        # can only recover an existing verified target; they never repeat add.
        for job in jobs:
            if early_job is not None and job['id'] == early_job['id']:
                continue
            if stopping():
                status = 'stopped'
                return outcomes
            if at_limit(): return outcomes
            considered += 1
            if (getattr(session, '_web_unavailable', False) is True and job['state'] in
                    ('draft', 'prepared', 'published', 'verification_failed', 'publication_uncertain')):
                skip(job, 'browser_unavailable')
                continue
            if (job['state'] == 'publication_uncertain' and not job.get('listing') and not job.get('target_hash')):
                check = job.get('publication_check') or {}
                attempts = check.get('attempts') if type(check.get('attempts')) is int else 0
                if attempts < MAX_PUBLICATION_RECONCILIATIONS:
                    schedule.attempted(job)
                    reconcile_started = monotonic()
                    acted = False
                    try:
                        log_event('job_start', job, stage='reconcile_publication')
                        adapter = await session.adapter(job['target_site'])
                        job = await worker.reconcile_publication(job['id'], adapter)
                        acted = True
                    except Exception as exc:
                        await recover_browser(session, exc)
                        reason = safe_error(exc, ledger.get(job['id']))
                        log_event('job_error', ledger.get(job['id']), stage='reconcile_publication', reason=reason)
                        notices.record(ledger.get(job['id']), reason)
                        skip(job, 'reconciliation_required')
                    if acted:
                        notices.record(job)
                        outcomes.append({'id': job['id'], 'state': job['state']})
                        log_event('job_result', job, elapsed_seconds=round(monotonic() - reconcile_started, 2))
                    continue
            if job['state'] in ('publication_uncertain', 'submitting', 'adding'):
                skip(job, 'reconciliation_required')
                notices.record(job)
                continue
            if job['state'] in ('seeding', 'cancelled'):
                skip(job, 'terminal_state', detail=False)
                continue
            if job.get('publication_retry', {}).get('manual_publish_required') is True:
                skip(job, 'manual_publish_required')
                notices.record(job)
                continue
            if job['state'] == 'draft' and cfg.get('enable_publish') is not True:
                skip(job, 'publish_disabled')
                continue
            node = nodes.get(job['source_node'])
            if node is None:
                skip(job, 'source_node_unavailable')
                continue
            if not enabled_rule(cfg, job):
                rules = cfg.get('rules', [])
                if cfg.get('enable_publish') is not True or not compatible_prepared_rule(job, rules):
                    skip(job, 'rule_disabled_or_changed')
                    continue
                try:
                    job = await asyncio.to_thread(ledger.refresh_prepared_rule, job, rules)
                except UploadBlocked:
                    skip(job, 'rule_refresh_conflict')
                    continue
                log_event('stage', job, stage='refresh_prepared_rule')
            if job['state'] == 'draft':
                reason = schedule.draft_skip_reason(job)
                if reason:
                    skip(job, reason)
                    continue
            schedule.attempted(job)
            await process_job(job, node)
        if at_limit(): return outcomes
        if stopping():
            status = 'stopped'
            return outcomes
        while not at_limit() and await discover_one():
            pass
        return outcomes
    except BaseException as exc:
        seed_stop.set()
        status = 'failed'
        log_event('cycle_error', error_type=type(exc).__name__)
        raise
    finally:
        try:
            try:
                try:
                    try:
                        await drain_seeds()
                    finally:
                        if discovery is not None:
                            await discovery.aclose()
                finally:
                    source_cache.clear()
                    await session.close()
            except BaseException:
                status = 'failed'
                raise
            finally:
                try:
                    if status == 'completed':
                        schedule.finish(len(outcomes) >= limit and not (limit == 1 and reserved_discovery))
                finally:
                    if status == 'completed' and getattr(session, '_web_unavailable', False) is True:
                        status = 'browser_unavailable'
                    notices.record_summary(processed=len(outcomes), discovered=discovered,
                                           skipped=dict(skipped), status=status, outcomes=outcomes,
                                           limit=limit, elapsed_seconds=monotonic() - started)
                    await notices.flush()
        except BaseException as exc:
            status = 'failed'
            log_event('cycle_error', stage='cleanup', error_type=type(exc).__name__)
            raise
        finally:
            log_event('cycle_summary', status=status, queued=queued, processed=len(outcomes),
                      discovered=discovered, skipped=sum(skipped.values()), skip_reasons=dict(skipped),
                      remaining=max(0, queued-considered), elapsed_seconds=round(monotonic()-started, 2),
                      counts=dict(Counter(item['state'] for item in outcomes)))
