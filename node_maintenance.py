"""Sequential node maintenance with measured stages and cancellable thread waits."""
import asyncio
from datetime import datetime
import json
import re

from upload_logging import THAI_TIME
from storage_alerts import storage_alerts
from storage_pressure import storage_pressure

STATUS_REUSE_SECONDS = 10


def log_stage(node, stage, status, elapsed):
    node = re.sub(r'[\x00-\x1f\x7f]', ' ', str(node))[:80]
    print('[Node Maintenance] ' + datetime.now(THAI_TIME).isoformat(timespec='seconds') + ' '
          + json.dumps({'node':node, 'stage':stage, 'status':status,
                        'elapsed_seconds':round(elapsed, 2)}, ensure_ascii=False), flush=True)


async def maintenance_step(node, stage, callback, *, threaded=False, stop=None):
    loop = asyncio.get_running_loop(); started = loop.time(); status = 'failed'
    task = asyncio.create_task(asyncio.to_thread(callback) if threaded else callback())
    try:
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if stop is not None:
                stop.set()
            try:
                await asyncio.shield(task)
            except Exception:
                pass
            raise
        status = 'failed' if result is False else 'ok'
        return result
    finally:
        log_stage(node, stage, status, loop.time()-started)


async def maintain_node(app, node, config, global_clean, upload_checks):
    loop = asyncio.get_running_loop(); started = loop.time(); status = 'failed'
    stop = app.stop_event
    async def step(stage, callback, threaded=False):
        return await maintenance_step(node.name, stage, callback, threaded=threaded, stop=stop)
    try:
        storage_pressure.bind(node, config)
        if stop.is_set() or not await step('login', node.login, True):
            return False
        if stop.is_set() or not await step('status_before', node.refresh_status, True):
            return False
        if stop.is_set():
            return False
        sampled = loop.time(); pre_free = node.free_gb
        storage_pressure.observe(node, config)
        notify = getattr(app, 'send_notify', None)
        if callable(notify):
            await storage_alerts.check(node, config, notify)
        if stop.is_set():
            return False
        cleaner = app.NodeCleaner(node, config, global_clean)
        await step('cleaner', lambda: upload_checks.run_cleaner(cleaner, force_emergency=pre_free < 15))
        if stop.is_set():
            return False
        changed = getattr(cleaner, 'client_changed', True)
        if changed:
            # Keep the settling interval for actual client mutations only.
            await asyncio.sleep(2)
        if stop.is_set():
            return False
        sweeper = getattr(node, '_sweeper_force_start', None)
        if callable(sweeper):
            if (config.get('allow_sweeper_auto_resume') is True
                    and storage_pressure.download_allowed(node, config)):
                changed = True
                await step('sweeper', sweeper, True)
            else:
                print('🔒 [' + node.name + '] Sweeper Auto-Resume skipped by config or storage policy')
        if stop.is_set():
            return False
        if changed or loop.time()-sampled >= STATUS_REUSE_SECONDS:
            if not await step('status_after', node.refresh_status, True):
                return False
        else:
            log_stage(node.name, 'status_after', 'reused_recent_sample', 0)
        if stop.is_set():
            return False
        storage_pressure.observe(node, config)
        if callable(notify):
            await storage_alerts.check(node, config, notify)
        if stop.is_set():
            return False
        await step('mapping_sync', node.sync_to_mapping)
        if stop.is_set():
            return False
        gained = node.free_gb-pre_free
        if gained > .01:
            print('✨ [' + node.name + '] Cleaned up: ' + format(gained, '.2f') + ' GB recovered!')
        await step('reannounce', lambda: app.update_trackers(node), True)
        status = 'ok'
        return True
    except Exception as exc:
        print('[Node Maintenance] failed error_type=' + type(exc).__name__)
        return False
    finally:
        log_stage(node.name, 'total', status, loop.time()-started)
