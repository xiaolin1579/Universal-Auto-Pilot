"""Bounded browser reads and conservative prefilters for normal scans."""
import asyncio
import re
from urllib.parse import parse_qs, urljoin, urlsplit


def _identity(url):
    parsed = urlsplit(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    query.pop('random', None)
    port = parsed.port or {'https': 443, 'http': 80}.get(parsed.scheme.lower())
    return (parsed.scheme.lower(), parsed.hostname, port,
            parsed.path or '/', sorted(query.items()))


async def read_loaded_page(tab, url, *, timeout=15, stopped=lambda: False,
                           is_challenge=lambda html: False):
    """Return only the requested complete document; timeout is a bound, not a sleep."""
    if stopped():
        return None
    expected = _identity(url)
    deadline = asyncio.get_running_loop().time() + timeout

    async def read():
        await tab.get(url)
        while not stopped() and asyncio.get_running_loop().time() < deadline:
            current = await tab.evaluate('window.location.href')
            ready = await tab.evaluate('document.readyState')
            if _identity(current) == expected and ready == 'complete':
                content = await tab.get_content()
                if (content and not stopped() and not is_challenge(content)
                        and await tab.evaluate('window.location.href') == current):
                    return content
            await asyncio.sleep(0.2)
        return None

    return await asyncio.wait_for(read(), timeout=timeout)


def known_row_id(row, base_url):
    """Return one unambiguous same-host listing ID, otherwise leave parsing alone."""
    origin = urlsplit(base_url)
    ids = set()
    for anchor in row.select('a[href]'):
        parsed = urlsplit(urljoin(base_url.rstrip('/') + '/', anchor['href']))
        if (parsed.scheme not in ('http', 'https') or parsed.netloc.lower() != origin.netloc.lower()
                or not re.fullmatch(r'/(?:bs_)?details(?:new)?\.php', parsed.path, re.I)):
            continue
        values = parse_qs(parsed.query).get('id', [])
        if len(values) == 1 and re.fullmatch(r'[0-9]+', values[0]):
            ids.add(values[0])
    return next(iter(ids)) if len(ids) == 1 else None


def log_scan(site, stage, elapsed, **counts):
    from datetime import datetime
    import json
    from upload_logging import THAI_TIME
    fields = {'site':re.sub(r'[\x00-\x1f\x7f]', ' ', str(site))[:60], 'stage':stage,
              'elapsed_seconds':round(elapsed, 2)}
    fields.update({k:v for k,v in counts.items() if type(v) is int and v >= 0})
    print('[Normal Search] ' + datetime.now(THAI_TIME).isoformat(timespec='seconds') + ' '
          + json.dumps(fields, ensure_ascii=False), flush=True)
