"""Warnings from verified storage telemetry, before safety buffers are deducted."""
import html
import math
import re
import time
from storage_pressure import WARN_PERCENT, STOP_PERCENT, CRITICAL_PERCENT


REMINDER_SECONDS = 3600
RETRY_SECONDS = 300


class StorageAlerts:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.next_attempt = {}
        self.levels = {}

    async def check(self, node, config, notify):
        source = getattr(node, 'storage_source', None)
        if source not in ('quota', 'mount'):
            return
        used = getattr(node, 'storage_used_gb', None)
        total = getattr(node, 'storage_total_gb', None)
        if any(isinstance(v, bool) or not isinstance(v, (int, float))
               or not math.isfinite(v) for v in (used, total)):
            return
        if total <= 0 or used < 0 or used > total:
            return
        # Shared clients should warn once for their common storage.
        identity = ('storage', config['storage_id']) if config.get('storage_id') else (
            'node', config.get('id') or node.name)
        key = (identity, source)
        percent = used / total * 100
        if percent < WARN_PERCENT:
            self.next_attempt.pop(key, None)
            self.levels.pop(key, None)
            return
        now = self.clock()
        level = CRITICAL_PERCENT if percent >= CRITICAL_PERCENT else (
            STOP_PERCENT if percent >= STOP_PERCENT else WARN_PERCENT)
        if (now < self.next_attempt.get(key, -math.inf)
                and level <= self.levels.get(key, 0)):
            return
        # Bound retries even when all configured notification transports fail.
        self.next_attempt[key] = now + RETRY_SECONDS
        self.levels[key] = max(level, self.levels.get(key, 0))
        name = re.sub(r'[\x00-\x1f\x7f]', ' ', str(node.name))[:80]
        print(f'[Storage Warning] node={name} source={source} '
              f'used_percent={percent:.2f} used_gib={used:.2f} '
              f'total_gib={total:.2f} threshold={level}', flush=True)
        label = '🚨 พื้นที่ใกล้เต็ม' if level == CRITICAL_PERCENT else '⚠️ พื้นที่ใช้งานสูง'
        action = ('พักรับงานดาวน์โหลดใหม่จนใช้พื้นที่ต่ำกว่า 80% และให้ Cleaner คืนพื้นที่ตามเงื่อนไข'
                  if level >= STOP_PERCENT else 'ลดการรับงานใหม่ และให้ Cleaner คืนพื้นที่ตามเงื่อนไข')
        message = (f'<b>{label} (ตั้งแต่ {level}%)</b>\n'
                   f'โหนด: {html.escape(name)}\n'
                   f'ใช้ไป: {percent:.2f}% ({used:.2f} / {total:.2f} GiB)\n'
                   f'คงเหลือ: {total-used:.2f} GiB\n'
                   f'แหล่งข้อมูล: {source}\n'
                   + action)
        try:
            if await notify(message):
                self.next_attempt[key] = now + REMINDER_SECONDS
        except Exception as exc:
            # Delivery failure must not interrupt Cleaner or node maintenance.
            print('[Storage Warning] notification_failed error_type=' + type(exc).__name__)


storage_alerts = StorageAlerts()
