"""Read candidate IDs from the authenticated shared account's My Uploads tab."""
import asyncio
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

from auto_upload import UploadBlocked
from upload_sites import SITES, authenticated, trusted_url


PROFILE_UPLOADS = SITES['DEDBIT'][0] + '/profile.php#torrents'
MAX_PROFILE_CANDIDATES = 8


def profile_upload_ids(html, current):
    """Return recent listing IDs, or None while the upload table is loading."""
    trusted_url('DEDBIT', current)
    parsed = urlsplit(current)
    if (parsed.path, parsed.query, parsed.fragment) != ('/profile.php', '', 'torrents'):
        raise UploadBlocked('My Uploads profile tab is unverified')
    soup = BeautifulSoup(html, 'html.parser')
    authenticated(soup, 'DEDBIT', current)
    if soup.select_one('input[type="password"]'):
        raise UploadBlocked('My Uploads profile is not authenticated')
    if not soup.select_one('#profile-menu-torrents.menu-active'):
        return None
    tables = soup.select('#profile-main table.torrenttable')
    if not tables:
        return None
    if len(tables) != 1:
        raise UploadBlocked('My Uploads profile table is ambiguous')

    ids = set()
    for row in tables[0].select('tr'):
        row_ids = set()
        for link in row.select('a[href]'):
            url = urljoin(current, link['href'])
            detail = urlsplit(url)
            if detail.path not in ('/details.php', '/bs_details.php'):
                continue
            try:
                trusted_url('DEDBIT' if detail.path == '/details.php' else 'BITSUSE', url)
            except (ValueError, TypeError):
                continue
            values = parse_qs(detail.query, keep_blank_values=True).get('id', [])
            if len(values) == 1 and re.fullmatch(r'[1-9][0-9]{0,19}', values[0]):
                row_ids.add(values[0])
        if len(row_ids) == 1:
            ids.update(row_ids)
    return sorted(ids, key=int, reverse=True)[:MAX_PROFILE_CANDIDATES]


async def read_profile_uploads(adapter):
    html, current = await adapter.open(PROFILE_UPLOADS)
    ids = profile_upload_ids(html, current)
    if ids is not None:
        return ids
    for _ in range(12):
        await asyncio.sleep(0.5)
        current = await adapter.tab.evaluate('window.location.href')
        html = await adapter.tab.get_content()
        if await adapter.tab.evaluate('window.location.href') != current:
            raise UploadBlocked('My Uploads page changed while it was read')
        ids = profile_upload_ids(html, current)
        if ids is not None:
            return ids
    raise UploadBlocked('My Uploads table did not load')
