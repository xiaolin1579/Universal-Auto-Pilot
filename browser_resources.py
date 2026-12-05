"""Release nodriver objects after the caller has verified Chrome has exited."""
import asyncio
import os


def _profile(value):
    return os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(value))))


async def release_stopped_profile(profile_path, *, timeout=5):
    """Forget only this stopped profile; never terminate processes or remove files.

    nodriver registers Browser instances in a strong global set. Killing Chrome
    alone leaves those instances, their tabs and recent CDP responses reachable.
    The caller must verify process exit before invoking this function.
    """
    from nodriver.core.util import get_registered_instances

    registry = get_registered_instances()
    expected = _profile(profile_path)
    browsers = []
    for browser in tuple(registry):
        path = getattr(getattr(browser, 'config', None), 'user_data_dir', None)
        if path and _profile(path) == expected:
            browsers.append(browser)
    if not browsers:
        return True

    connections = []
    seen = set()
    pending = list(browsers)
    while pending:
        connection = pending.pop()
        if id(connection) in seen:
            continue
        seen.add(id(connection))
        connections.append(connection)
        pending.extend(getattr(connection, '_targets', ()) or ())
        child = getattr(connection, 'connection', None)
        if child is not None:
            pending.append(child)

    async def close_connections():
        for connection in reversed(connections):
            close = getattr(connection, 'aclose', None)
            if callable(close):
                await close()

    try:
        await asyncio.wait_for(close_connections(), timeout=timeout)
    except (Exception, asyncio.CancelledError) as exc:
        # Keep references for retry if cancellation/connection shutdown fails.
        if isinstance(exc, asyncio.CancelledError):
            raise
        return False

    for connection in connections:
        for field in ('_transactions', '_tx_by_id', '_mapper', 'handlers', '_targets'):
            value = getattr(connection, field, None)
            if isinstance(value, (list, dict, set)):
                value.clear()
        for field in ('parent', 'connection', '_cookies', '_http', '_process', '_process_pid'):
            if hasattr(connection, field):
                setattr(connection, field, None)
    for browser in browsers:
        registry.discard(browser)
    print(f"🧹 [Memory] Released {len(browsers)} stopped nodriver Browser(s)")
    return True
