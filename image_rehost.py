"""Best-effort rehost of imgbb.ws / i.ibb.co image links for auto-upload descriptions.

Primary: Postimages official API when an API key is configured.
Fallback: Postimages web "upload by URL" page via nodriver when API is missing,
rejected, or quota-limited.

Failures never inject secrets into logs. On any failure the original URL is kept
so uploads are not blocked by an image-host outage.
"""
from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
import re
import time
import xml.etree.ElementTree as ET
from html import unescape
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlsplit

import requests

IMGBB_HOSTS = {'imgbb.ws', 'www.imgbb.ws', 'i.imgbb.ws', 's1.imgbb.ws', 's2.imgbb.ws', 's3.imgbb.ws',
               'i.ibb.co', 'ibb.co', 'www.ibb.co'}
IMG_URL_RE = re.compile(r"https?://[^\s\"'<>\[\]]+", re.I)
IMG_EXT_RE = re.compile(r"\.(?:jpe?g|png|gif|bmp|webp|avif)(?:\?|#|$)", re.I)
UPLOAD_BY_URL = 'https://postimages.org/web'
API_URL = 'https://api.postimage.org/1/upload'


class ImageRehostError(RuntimeError):
    pass


class ImageRehostQuotaError(ImageRehostError):
    pass


def _is_imgbb_image_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except Exception:
        return False
    host = (parts.hostname or '').lower()
    if host not in IMGBB_HOSTS and not host.endswith('.imgbb.ws') and not host.endswith('.ibb.co'):
        return False
    # Only direct image URLs. Page links (e.g. https://imgbb.ws/abc) are not uploadable.
    return bool(IMG_EXT_RE.search(parts.path))


def extract_imgbb_urls(text: str) -> list[str]:
    if not isinstance(text, str) or not text:
        return []
    seen = set()
    out = []
    for match in IMG_URL_RE.finditer(text):
        url = match.group(0).rstrip('"\')]>')
        if _is_imgbb_image_url(url) and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def resolve_image_page_url(url: str, timeout: int = 20) -> str | None:
    """Direct image URL for an image-host page link; None when it cannot be resolved.

    Image hosts publish a page link (e.g. https://imgbb.ws/abc) next to the file
    itself. A page link is not embeddable, so read the page's declared image.
    """
    try:
        parts = urlsplit(url)
    except Exception:
        return None
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
        return None
    if IMG_EXT_RE.search(parts.path):
        return url
    host = (parts.hostname or '').lower()
    # Only known image hosts may be fetched: screenshot rows are other users'
    # content and must not steer this client at arbitrary internal addresses.
    if host not in IMGBB_HOSTS and not host.endswith('.imgbb.ws') and not host.endswith('.ibb.co'):
        return None
    try:
        response = requests.get(url, timeout=timeout, headers={'User-Agent': 'Mozilla/5.0'})
        response.raise_for_status()
        page = response.text or ''
    except Exception:
        return None
    candidates = []
    for tag in re.findall(r'<meta\b[^>]*>', page, re.I):
        if 'og:image' not in tag.lower():
            continue
        match = re.search(r'content\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        if match:
            candidates.append(match.group(1))
    match = re.search(r'<img\b[^>]*\bsrc\s*=\s*["\']([^"\']+)["\']', page, re.I)
    if match:
        candidates.append(match.group(1))
    for candidate in candidates:
        resolved = urljoin(url, unescape(candidate).strip())
        try:
            parts = urlsplit(resolved)
        except Exception:
            continue
        if parts.scheme in ('http', 'https') and parts.hostname and IMG_EXT_RE.search(parts.path):
            return resolved
    return None


def _api_upload_url(image_url: str, api_key: str, api_url: str | None = None) -> str:
    """Download remote image and upload it to Postimages API (urlencoded + base64 image field)."""
    img_response = requests.get(image_url, timeout=30, headers={
        'User-Agent': 'Mozilla/5.0'
    })
    img_response.raise_for_status()

    parsed_path = urlsplit(image_url).path
    filename = os.path.basename(parsed_path) or 'upload.jpg'
    name, ext = os.path.splitext(filename)
    if not ext:
        content_type = img_response.headers.get('Content-Type', 'image/jpeg')
        ext = mimetypes.guess_extension(content_type.split(';')[0].strip()) or '.jpg'
        filename = f'{name}{ext}'

    image_b64 = base64.b64encode(img_response.content).decode('ascii')
    payload = {
        'key': api_key,
        'gallery': '',
        'o': '2b819584285c102318568238c7d4a4c7',
        'm': '59c2ad4b46b0c1e12d5703302bff0120',
        'version': '1.0.1',
        'portable': '1',
        'name': name,
        'type': ext.lstrip('.').lower(),
        'image': image_b64,
    }
    headers = {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8'}
    upload_response = requests.post(api_url or API_URL, data=payload, headers=headers, timeout=60)
    upload_response.raise_for_status()

    text = upload_response.text or ''
    # XML response
    try:
        root = ET.fromstring(text)
        links = root.find('links')
        if links is not None:
            for tag in ('hotlink', 'direct', 'page'):
                value = (links.findtext(tag) or '').strip()
                if value.startswith('http'):
                    return value
        err = root.findtext('error') or ''
        if err:
            lowered = err.lower()
            if any(s in lowered for s in ('quota', 'limit', 'too many', 'exceeded', 'invalid account api key')):
                raise ImageRehostQuotaError(err)
            raise ImageRehostError(err)
    except ImageRehostError:
        raise
    except Exception:
        pass

    lowered = text.lower()
    if any(s in lowered for s in ('quota', 'limit', 'too many', 'exceeded', 'invalid account api key')):
        raise ImageRehostQuotaError('api quota/key error')
    raise ImageRehostError(f'unexpected_api_response_{upload_response.status_code}')


async def _nodriver_upload_urls(urls: list[str], tab_factory: Callable[[], Awaitable[object]]) -> dict[str, str]:
    if not urls:
        return {}
    tab = await tab_factory()
    await tab.get(UPLOAD_BY_URL)
    # Wait for the form.
    for _ in range(30):
        ready = await tab.evaluate("() => !!document.getElementById('webupload') && !!document.getElementById('weblist')")
        if ready:
            break
        await tab.sleep(0.5)
    else:
        raise ImageRehostError('postimages web form not ready')

    # Fill URLs and trigger upload.
    urls_text = json.dumps('\n'.join(urls))
    ok = await tab.evaluate(f"""() => {{
        const t = document.getElementById('weblist');
        const b = document.getElementById('webinput');
        if (!t || !b) return false;
        t.value = {urls_text};
        t.dispatchEvent(new Event('input', {{bubbles:true}}));
        b.click();
        return true;
    }}""")
    if not ok:
        raise ImageRehostError('postimages web input not found')

    # Wait for completion.
    deadline = time.monotonic() + 120
    mapping: dict[str, str] = {}
    while time.monotonic() < deadline:
        data = await tab.evaluate("""() => {
            const items = Array.from(document.querySelectorAll('#webqueue .list-group-item'));
            return items.map(item => {
                const name = item.querySelector('[data-dd-name]');
                const msg = item.querySelector('[data-dd-message]');
                const link = item.querySelector('a[href]');
                const progress = item.querySelector('.progress');
                return {
                    name: name ? (name.textContent || '') : '',
                    href: link ? (link.getAttribute('href') || '') : '',
                    msg: msg ? (msg.textContent || '') : '',
                    progressHidden: !!(progress && progress.style && progress.style.display === 'none'),
                    danger: !!(name && name.classList && name.classList.contains('text-danger')),
                };
            });
        }""")
        if isinstance(data, list) and data:
            # Try to map by original URL presence in row name/text.
            for row in data:
                if not isinstance(row, dict):
                    continue
                name = str(row.get('name') or '')
                href = str(row.get('href') or '')
                for src in urls:
                    if src in name and href.startswith('http'):
                        mapping[src] = href
            if len(mapping) >= len(urls):
                return mapping
            # If all items finished (progress hidden) but some missing, break.
            all_done = all(bool(r.get('progressHidden')) for r in data if isinstance(r, dict))
            any_danger = any(bool(r.get('danger')) for r in data if isinstance(r, dict))
            if all_done and (any_danger or len(mapping) < len(urls)):
                break
        await tab.sleep(1)
    if mapping:
        return mapping
    raise ImageRehostError('postimages web upload did not return links')


async def rehost_imgbb_urls(text: str, *, api_key: str | None = None,
                            api_url: str | None = None,
                            tab_factory: Callable[[], Awaitable[object]] | None = None,
                            logger=print) -> str:
    urls = extract_imgbb_urls(text)
    if not urls:
        return text
    replacements: dict[str, str] = {}

    # Primary: API
    if api_key:
        remaining = []
        for url in urls:
            try:
                replacements[url] = await asyncio.to_thread(_api_upload_url, url, api_key, api_url)
            except ImageRehostQuotaError as exc:
                logger(f"⚠️ [ImageRehost] Postimages API unavailable/quota ({type(exc).__name__}); fallback to web")
                remaining = [u for u in urls if u not in replacements]
                break
            except Exception as exc:
                logger(f"⚠️ [ImageRehost] Postimages API failed for one image ({type(exc).__name__}); trying web fallback")
                remaining = [u for u in urls if u not in replacements]
                break
        else:
            remaining = []
        urls = remaining if remaining else []

    # Fallback: nodriver web
    if urls and tab_factory is not None:
        try:
            web_map = await _nodriver_upload_urls(urls, tab_factory)
            replacements.update(web_map)
        except Exception as exc:
            logger(f"⚠️ [ImageRehost] Postimages web fallback failed ({type(exc).__name__}); keeping original links")
    elif urls and not api_key:
        # No key and no browser available.
        logger("⚠️ [ImageRehost] No Postimages API key and no browser fallback available; keeping original links")

    new_text = text
    for src, dst in replacements.items():
        if src != dst and dst.startswith('http'):
            new_text = new_text.replace(src, dst)
    changed = sum(1 for s in replacements if replacements[s] != s)
    if changed:
        logger(f"🖼️ [ImageRehost] Rehosted {changed}/{len(extract_imgbb_urls(text))} imgbb image link(s) to Postimages")
    return new_text
