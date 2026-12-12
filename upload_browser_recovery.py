"""Recognize lost browser transports; never classify website rejections as retries."""
from websockets.exceptions import ConnectionClosed


class BrowserPreparationTimeout(TimeoutError):
    """Only a timed-out session constructor may trigger browser replacement."""


def browser_disconnected(error):
    seen = set()
    while isinstance(error, BaseException) and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (ConnectionClosed, BrowserPreparationTimeout)):
            return True
        if isinstance(error, ConnectionRefusedError) and any(
                host in str(error) for host in ('127.0.0.1', '::1', 'localhost')):
            return True
        if isinstance(error, ConnectionError) and str(error).casefold() in (
                'connection closed', 'connection closing', 'connection reset by peer'):
            return True
        if isinstance(error, RuntimeError) and str(error) == 'WebSocket is not connected':
            return True
        error = error.__cause__ or error.__context__
    return False


async def recover_browser(session, error):
    if not browser_disconnected(error):
        return False
    handler = getattr(session, 'connection_failed', None)
    # Some CLI/test sessions expose only adapter()/close().
    import inspect
    if inspect.iscoroutinefunction(handler):
        return await handler(error)
    return False
