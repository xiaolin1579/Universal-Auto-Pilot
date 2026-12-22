"""Read-only same-origin HTTP using URL-scoped browser cookies.

A failed/ambiguous response falls back to the existing browser path. Nothing here
adds torrents, changes tracker state, or persists credentials.
"""
import asyncio
from contextlib import nullcontext
import re
from urllib.parse import urljoin, urlsplit

import aiohttp
import nodriver as uc

MAX_TORRENT_BYTES = 16 * 1024**2
MAX_HTML_BYTES = 4 * 1024**2


def origin(url):
    try:
        parsed = urlsplit(str(url or ''))
    except ValueError:
        return None
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname
            or parsed.username or parsed.password or parsed.fragment):
        return None
    return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == 'https' else 80)


class ScanResponse:
    def __init__(self, content, url, headers):
        self.content, self.url = content, url
        self.headers = {str(k).lower():v for k,v in headers.items()}
        self.status_code = 200
        self.from_browser = False
        self._text = None

    @property
    def text(self):
        if self._text is not None:
            return self._text
        charset = re.search(r'charset\s*=\s*["\']?([\w-]+)', self.headers.get('content-type', ''), re.I)
        encoding = charset[1] if charset else 'utf-8'
        if encoding.lower().replace('-', '') == 'windows874':
            encoding = 'cp874'
        # Corrupt text could hide the Thai pending-approval marker. Let the
        # caller fall back to Chrome rather than guessing or replacing bytes.
        try:
            self._text = self.content.decode(encoding)
        except (UnicodeError, LookupError):
            self._text = self.content.decode('utf-8', errors='replace')
        return self._text


async def browser_http_get(tab, base, url, *, referer=None, headers=None, timeout=5,
                           max_bytes=MAX_HTML_BYTES, stopped=lambda: False, session=None):
    expected = origin(base)
    if origin(url) != expected or (referer and origin(referer) != expected) or stopped():
        return None

    async def read():
        try:
            request_headers = {k:v for k,v in (headers or {}).items()
                               if k.lower() not in ('cookie', 'authorization', 'proxy-authorization', 'host', 'referer', 'user-agent')}
            request_headers['User-Agent'] = await tab.evaluate('navigator.userAgent')
            if not isinstance(request_headers['User-Agent'], str):
                return None
            request_headers['Referer'] = referer or base
            current = url
            connection = (nullcontext(session) if session is not None else
                          aiohttp.ClientSession(trust_env=True, cookie_jar=aiohttp.DummyCookieJar(),
                                                timeout=aiohttp.ClientTimeout(total=timeout)))
            async with connection as client:
                for _ in range(4):
                    if stopped() or origin(current) != expected:
                        return None
                    scoped = await tab.send(uc.cdp.network.get_cookies(urls=[current]))
                    cookies = {}
                    for cookie in scoped:
                        # Duplicate names with different paths need browser ordering.
                        if cookie.name in cookies or not isinstance(cookie.value, str):
                            return None
                        cookies[cookie.name] = cookie.value
                    async with client.get(current, cookies=cookies, headers=request_headers, allow_redirects=False) as response:
                        if response.status in (301, 302, 303, 307, 308):
                            location = response.headers.get('Location')
                            if not location:
                                return None
                            current = urljoin(current, location)
                            continue
                        if response.status != 200 or stopped():
                            return None
                        content = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            if stopped():
                                return None
                            content.extend(chunk)
                            if len(content) > max_bytes:
                                return None
                        if stopped():
                            return None
                        return ScanResponse(bytes(content), current, response.headers)
        except (ValueError, UnicodeError, OSError, aiohttp.ClientError, asyncio.TimeoutError):
            return None
        return None
    return await asyncio.wait_for(read(), timeout=timeout)


def authenticated_html(response, requested, is_challenge):
    if response is None:
        return False
    from bs4 import BeautifulSoup
    from scan_reads import _identity
    if _identity(response.url) != _identity(requested):
        return False
    content_type = response.headers.get('content-type', '').lower()
    try:
        text = response.text
    except (UnicodeError, LookupError):
        return False
    if 'html' not in content_type or not text.strip():
        return False
    soup = BeautifulSoup(text, 'html.parser')
    if is_challenge(soup):
        return False
    for anchor in soup.select('a[href]'):
        href = urljoin(response.url, anchor['href'])
        try:
            same_origin = origin(href) == origin(requested)
        except ValueError:
            continue
        if not same_origin:
            continue
        if urlsplit(href).path in ('/logout.php', '/user/account/logout', '/user/account/logout/'):
            return True
    return False
