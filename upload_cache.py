"""A cycle-local LRU bounded by estimated retained Python object bytes."""
from collections import OrderedDict
import sys


def _size(value, seen=None):
    seen = set() if seen is None else seen
    if id(value) in seen:
        return 0
    seen.add(id(value))
    total = sys.getsizeof(value)
    if isinstance(value, dict):
        total += sum(_size(k, seen) + _size(v, seen) for k, v in value.items())
    elif isinstance(value, (tuple, list, set, frozenset)):
        total += sum(_size(item, seen) for item in value)
    return total


class SourceCache:
    def __init__(self, max_bytes):
        self.max_bytes = max_bytes
        self._entries = OrderedDict()
        self._payload_bytes = 0
        self._empty_bytes = sys.getsizeof(self._entries)

    @property
    def bytes_used(self):
        return self._payload_bytes + sys.getsizeof(self._entries) - self._empty_bytes

    def get(self, key):
        entry = self._entries.get(key)
        if entry is None:
            return None
        self._entries.move_to_end(key)
        return entry[0]

    def put(self, key, value):
        old = self._entries.pop(key, None)
        if old is not None:
            self._payload_bytes -= old[1]
        weight = _size((key, value)) + sys.getsizeof(0)
        if self.max_bytes == 0 or weight > self.max_bytes:
            if not self._entries:
                self.clear()
            return
        self._entries[key] = (value, weight)
        self._payload_bytes += weight
        while self._entries and self.bytes_used > self.max_bytes:
            _, (_, removed) = self._entries.popitem(last=False)
            self._payload_bytes -= removed
        if not self._entries:
            self.clear()

    def clear(self):
        self._entries.clear()
        self._payload_bytes = 0
