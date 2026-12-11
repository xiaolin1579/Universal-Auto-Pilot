"""Read uploader ownership without treating missing edit controls as proof."""
from datetime import timedelta
import re
from urllib.parse import urljoin, urlsplit, parse_qs

from bs4 import BeautifulSoup

from torrent_store import fresh, stamp, utcnow


def uploader_ownership(site, html, current, listing, own_uid=None):
    from upload_sites import authenticated, listing_identity, trusted_url
    if (site not in ('DEDBIT', 'BITSUSE') or not isinstance(html, str)
            or len(html) > 4 * 1024**2):
        return 'unknown'
    try:
        identity = listing_identity(site, current)
    except (ValueError, TypeError):
        return 'unknown'
    if identity != listing:
        return 'unknown'
    soup = BeautifulSoup(html, 'html.parser')
    if soup.select_one('input[type="password"]'):
        return 'unknown'
    try:
        authenticated(soup, site, current)
    except ValueError:
        return 'unknown'
    def profile_ids(element):
        found = set()
        for link in element.select('a[href]'):
            url = urljoin(current, link['href'])
            if urlsplit(url).path not in ('/userdetails.php', '/bs_userdetails.php'):
                continue
            try:
                trusted_url(site, url)
            except (ValueError, TypeError):
                return set()
            values = parse_qs(urlsplit(url).query).get('id', [])
            if len(values) != 1 or not re.fullmatch(r'[1-9][0-9]{0,19}', values[0]):
                return set()
            found.add(values[0])
        return found
    headers = [td for td in soup.select('#header #userinfo td') if td.get_text(' ', strip=True).startswith('Welcome back,')
               and len(td.select('a[href*="userdetails.php"]')) == 1]
    header_uid = next(iter(profile_ids(headers[0])), None) if len(headers) == 1 else None
    if own_uid is None:
        own_uid = header_uid
    elif header_uid is not None and header_uid != own_uid:
        return 'unknown'
    if not isinstance(own_uid, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', own_uid):
        return 'unknown'
    labels = {'uploaded by', 'uploader', 'uploaded', 'ผู้อัปโหลด', 'ผู้อัพโหลด',
              'อัปโหลดโดย', 'อัพโหลดโดย', 'ผู้เผยแพร่'}
    fields = []
    for label in soup.find_all(['dt', 'td', 'th']):
        text = ' '.join(label.get_text(' ', strip=True).casefold().rstrip(':').split())
        if text not in labels:
            continue
        value = label.find_next_sibling('dd' if label.name == 'dt' else 'td')
        if value is not None:
            fields.append(value)
    # Dedbit's actual uploader is a single "by <profile>" row in the
    # detailsinfo table. Thanks and comment authors live outside this table.
    for td in soup.select('table.detailsinfo td'):
        links = td.select('a[href*="userdetails.php"]')
        if len(links) == 1 and td.get_text(' ', strip=True) == 'by ' + links[0].get_text(' ', strip=True):
            fields.append(td)
    if len(fields) != 1:
        return 'unknown'
    uids = profile_ids(fields[0])
    if len(uids) != 1:
        return 'unknown'
    return 'own' if own_uid in uids else 'other'


async def inspect_ownership(adapter, listing):
    try:
        import nodriver as uc
        html, current = await adapter.open(listing['details_url'])
        cookies = await adapter.tab.send(uc.cdp.network.get_cookies(urls=[adapter.origin + '/']))
        ids = {c.value for c in cookies if c.name == 'uid'}
        status = (uploader_ownership(adapter.site, html, current, listing, ids.pop() if ids else None)
                  if len(ids) <= 1 else 'unknown')
    except Exception:
        status = 'unknown'
    now = utcnow()
    return {'status': status, 'method': 'authenticated_uploader_uid',
            'checked_at': stamp(now), 'expires_at': stamp(now + timedelta(seconds=300))}


def confirmed_other_duplicate(evidence):
    if not isinstance(evidence, dict):
        return False
    owner = evidence.get('ownership') or {}
    if not isinstance(owner, dict):
        return False
    return (evidence.get('status') == 'duplicate' and evidence.get('complete') is True
            and evidence.get('method') == 'authenticated_search_and_payload'
            and owner.get('status') == 'other'
            and owner.get('method') == 'authenticated_uploader_uid' and fresh(owner))
