"""Storage admission and recovery thresholds shared by the scheduler and Cleaner."""
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import tempfile
import threading


WARN_PERCENT = 85
STOP_PERCENT = 90
CRITICAL_PERCENT = 95
RESUME_PERCENT = 80
REUSE_RESERVE_GIB = 1


def number(value):
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and value >= 0)


def storage_sample(node):
    if getattr(node, 'storage_source', None) not in ('quota', 'mount'):
        return None
    used, total = (getattr(node, 'storage_' + field + '_gb', None)
                   for field in ('used', 'total'))
    if not number(used) or not number(total) or total <= 0 or used > total:
        return None
    return used, total


def pending_downloads(node):
    if getattr(node, 'preallocated_downloads_accounted_in_free_space', False) is True:
        return 0
    rows = node.get_all_torrents_info()
    if not isinstance(rows, list) or any(not isinstance(r, dict)
            or not number(r.get('amount_left')) for r in rows):
        raise ValueError('Pending download inventory unverified')
    return sum(r['amount_left'] for r in rows) / 1024**3


@dataclass(frozen=True)
class Pressure:
    percent: float | None
    blocked: bool

    @property
    def critical(self):
        return self.percent is not None and self.percent >= CRITICAL_PERCENT

    @property
    def reclaim(self):
        return self.blocked or (self.percent is not None and self.percent >= WARN_PERCENT)


class StoragePressure:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else None
        self.blocked = set()
        self.loaded = False
        self.failed = False
        self.lock = threading.RLock()

    @staticmethod
    def bind(node, config):
        node._storage_pressure_config = {k: config[k] for k in ('id', 'name', 'storage_id') if k in config}

    def key(self, node, config=None):
        config = config if config is not None else getattr(node, '_storage_pressure_config', {})
        if config.get('storage_id'):
            return 'storage:' + str(config['storage_id'])
        return 'node:' + str(config.get('id') or node.name)

    def _load(self):
        if self.loaded:
            return
        self.loaded = True
        if self.path is None:
            return
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if (not isinstance(data, dict) or data.get('version') != 1
                    or not isinstance(data.get('blocked'), list)
                    or any(not isinstance(v, str) for v in data['blocked'])):
                raise ValueError('Invalid storage pressure state')
            self.blocked = set(data['blocked'])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            self.failed = True
            print('[Storage Pressure] state_unreadable; new downloads blocked', flush=True)

    def _save(self):
        if self.path is None:
            return
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent,
                                             prefix=self.path.name + '.', suffix='.tmp', delete=False) as f:
                temporary = f.name
                json.dump({'version': 1, 'blocked': sorted(self.blocked)}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, self.path)
        except OSError:
            self.failed = True
            print('[Storage Pressure] state_write_failed; new downloads blocked', flush=True)
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def observe(self, node, config=None):
        with self.lock:
            self._load()
            key = self.key(node, config)
            sample = storage_sample(node)
            percent = sample[0] / sample[1] * 100 if sample else None
            previous = key in self.blocked
            if percent is not None:
                if percent >= STOP_PERCENT:
                    self.blocked.add(key)
                elif percent < RESUME_PERCENT:
                    self.blocked.discard(key)
            if previous != (key in self.blocked):
                self._save()
                action = 'downloads_paused' if self.failed or key in self.blocked else 'downloads_resumed'
                print(f'[Storage Pressure] {action} used_percent={percent:.2f}', flush=True)
            return Pressure(percent, self.failed or key in self.blocked)

    def download_allowed(self, node, config=None, *, required_gib=0, pending_gib=0):
        pressure = self.observe(node, config)
        if pressure.blocked or not number(required_gib) or not number(pending_gib):
            return False
        sample = storage_sample(node)
        if sample is None:
            # Legacy clients retain their existing capacity checks. A configured
            # panel reader must never bypass unreadable quota telemetry.
            return not (getattr(node, 'provider_sso', False)
                        or getattr(node, 'storage_api', '') == 'swizzin')
        used, total = sample
        return (used + pending_gib + required_gib) / total * 100 < STOP_PERCENT

    def reclaim_target(self, node):
        sample = storage_sample(node)
        buffer = getattr(node, 'storage_safety_buffer_gb', 15)
        if sample is None or not number(buffer):
            return None
        # Effective free space already excludes the safety buffer. Require a
        # little more than 20% raw free so the strict <80% resume gate passes.
        return max(0, sample[1] * (1 - RESUME_PERCENT / 100) + 1 - buffer)


def require_reuse_space(node):
    """Run only after proving complete existing files; this is not a download permit."""
    try:
        verified = node.refresh_status()
    except Exception:
        verified = False
    if not verified:
        raise ValueError('Storage status verification failed')
    storage_pressure.observe(node)
    free = getattr(node, 'free_gb', None)
    pending = pending_downloads(node)
    if not number(free) or free - pending < REUSE_RESERVE_GIB:
        raise ValueError('Insufficient temporary storage space for existing-file seed')


class UploadStorageGuard:
    def check_reuse_space(self):
        require_reuse_space(self.node)


storage_pressure = StoragePressure(Path(__file__).with_name('storage_pressure.json'))
