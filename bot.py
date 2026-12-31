import os
import re
import json
import time
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from threading import Thread
from urllib.parse import urlparse, parse_qs

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv

import store
import dates_npt as dn
import routine
import portal
import proxy_pool
from media_compress import fit_discord_attachment, DISCORD_SOFT_MAX
from tg_bot import (
    TgMenu,
    parse_chat_ids,
    format_from_site,
    format_reminder_bundle,
    most_recent_due_notice,
    reply_to_by_chat_from_notice,
    notice_label,
    reminder_already_sent_today,
    mark_reminder_sent_today,
)

UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36'
# check every 10 min (was 5) so we use less Render bandwidth
CHECK_EVERY = 600
# routine changes rarely, check every 30 min
ROUTINE_CHECK_EVERY = 1800
ROUTINE_RATE_LIMIT_WAIT = 3600  # after a 429, give the site a full hour


# simple health check server for Render
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        query = parse_qs(urlparse(self.path).query)
        source = query.get('test', [None])[0]
        if source in ('tcioe', 'exam', 'routine'):
            test_key = os.getenv('TEST_KEY')
            if test_key and query.get('key', [None])[0] != test_key:
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b'forbidden')
                return
            self._handle_test(source)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'OK')

    def _handle_test(self, source):
        """Diagnostic endpoint: hit /?test=tcioe, /?test=exam or /?test=routine
        to check live whether that fetch works from this deployment's IP,
        without waiting for the next poll cycle. Read-only, never writes
        state or sends Telegram/Discord. Set TEST_KEY to require ?key=... ."""
        started = datetime.now(timezone.utc)
        try:
            if source == 'tcioe':
                notices, method, detail = asyncio.run(_get_tcioe_notices())
                count = len(notices)
            elif source == 'exam':
                notices, detail = asyncio.run(_get_exam_notices())
                method = 'direct' if detail is None else None
                count = len(notices)
            else:
                count, detail = asyncio.run(_test_routine())
                method = 'direct' if detail is None else None
            elapsed = (datetime.now(timezone.utc) - started).total_seconds()
            result = {
                'ok': detail is None,
                'source': source,
                'method': method,
                'count': count,
                'detail': detail,
                'elapsed_s': round(elapsed, 2),
            }
            if source == 'routine':
                saved = store.load_routine_state()
                result['baseline_saved'] = bool(saved)
                result['baseline_cells'] = len(saved.get('cells') or []) if saved else 0
            body = json.dumps(result).encode()
        except Exception as e:
            body = json.dumps({'ok': False, 'source': source, 'error': str(e)}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def run_server():
    port = int(os.getenv('PORT', 10000))
    print(f'[HEALTH] Starting health check server on port {port}...')
    # threaded: a slow /?test= fetch must not block Render's health check
    ThreadingHTTPServer(('0.0.0.0', port), HealthHandler).serve_forever()


# keep files next to this script
script_dir = Path(__file__).parent
os.chdir(script_dir)
load_dotenv()

w1 = (os.getenv('DISCORD_WEBHOOK1') or '').strip()
w2 = (os.getenv('DISCORD_WEBHOOK2') or '').strip()
tg_token = (os.getenv('TELEGRAM_TOKEN') or '').strip()
tg_chat_ids = parse_chat_ids(os.getenv('TELEGRAM_CHAT_ID') or '')
# self-ping so Render free tier doesnt sleep (must hit public URL, not localhost)
# also add the same URL in UptimeRobot (external ping) — more reliable than self-ping alone
health_ping_url = (
    (os.getenv('HEALTH_PING_URL') or '').strip()
    or (os.getenv('RENDER_EXTERNAL_URL') or '').strip()
    or 'https://notices-bot.onrender.com'
)
# Render free spins down ~15 min without inbound HTTP — stay under that
KEEPALIVE_EVERY = int(os.getenv('KEEPALIVE_EVERY', '240'))  # 4 min

if not tg_token or not tg_chat_ids:
    print('ERROR: TELEGRAM_TOKEN or TELEGRAM_CHAT_ID not set!')
    print(f'Token: {tg_token[:20] if tg_token else "EMPTY"}...')
    print(f'Chats: {tg_chat_ids or "EMPTY"}')
    exit(1)

if not w1 and not w2:
    print('WARNING: DISCORD_WEBHOOK1/2 not set — Discord posting disabled')

offset = 0
http = None
menu = None
discord_lock = asyncio.Lock()
discord_cooldown_until = 0.0
scrape_error_state = {
    'exam': {'key': '', 'refs': []},
    'tcioe': {'key': '', 'refs': []},
}


def exc_str(e):
    """str(e) is blank for some httpx/network exceptions (e.g. during a
    deploy handoff); fall back to the exception type so logs stay useful."""
    return str(e) or type(e).__name__


def discord_escape(text):
    """Keep Discord from eating newlines / turning _expired_ into italics."""
    if not text:
        return text
    out = str(text)
    # backslash first
    out = out.replace('\\', '\\\\')
    for ch in ('`', '*', '_', '~', '|'):
        out = out.replace(ch, '\\' + ch)
    return out


def get_saved():
    return store.load_posted()


def save(link):
    store.append_posted(link)


async def notify_ops(text):
    """Send a short operator message to all Telegram chats."""
    if not menu:
        return False
    try:
        ok = await menu.send_all(text)
        return bool(ok)
    except Exception as e:
        print(f'[OPS] notify error: {e}')
        return False


async def notify_ops_tracked(text):
    """Like notify_ops, but returns the sent message refs so they can be
    deleted later (used to replace scrape-error notices instead of piling
    them up)."""
    if not menu:
        return []
    try:
        return await menu.send_all_tracked(text)
    except Exception as e:
        print(f'[OPS] notify error: {e}')
        return []


async def _delete_ops_refs(refs):
    if not menu or not refs:
        return
    for ref in refs:
        try:
            await menu._delete_msgs(ref['chat_id'], ref['message_ids'])
        except Exception as e:
            print(f'[OPS] cleanup old notice: {e}')


async def notify_scrape_error(source, detail):
    detail = (detail or '').strip()[:300]
    # Dedup on a normalized key: curl/timeout messages embed a millisecond
    # count that differs every call, so comparing the raw text never matches
    # and the same recurring error (e.g. upstream site down) re-notifies on
    # every single poll cycle instead of just once.
    key = re.sub(r'\d+', '#', detail)
    state = scrape_error_state.setdefault(source, {'key': '', 'refs': []})
    if state['key'] == key:
        return
    old_refs = state['refs']
    new_refs = await notify_ops_tracked(f'Scrape error: {source}\n{detail}')
    state['key'] = key
    state['refs'] = new_refs
    # Only one "Scrape error: <source>" notice should be visible at a time;
    # clear the previous one now that its replacement is posted.
    await _delete_ops_refs(old_refs)


def clear_scrape_error(source):
    state = scrape_error_state.get(source)
    if state and state['refs']:
        asyncio.ensure_future(_delete_ops_refs(state['refs']))
    scrape_error_state[source] = {'key': '', 'refs': []}


async def _get_exam_notices():
    """Self-contained (own client, no shared state) so the /?test=exam
    endpoint can call it from a different thread/event loop too."""
    try:
        async with httpx.AsyncClient() as client:
            r = await routine.get_with_retry(
                client,
                'https://exam.ioe.tu.edu.np/notices',
                headers={'User-Agent': UA},
            )
        s = BeautifulSoup(r.content, 'html.parser')
        notices = []
        seen = set()
        for a in s.find_all('a', href=lambda x: x and 'notices/' in str(x)):
            h = a.get('href')
            t = a.get_text().strip()
            if h and t and h not in seen:
                if not h.startswith('http'):
                    h = 'https://exam.ioe.tu.edu.np' + h
                notices.append({'link': h, 'title': t, 'medias': None})
                seen.add(h)
        return notices, None
    except Exception as e:
        return [], exc_str(e)


async def get_exam():
    notices, detail = await _get_exam_notices()
    if detail is not None:
        print(f'exam error: {detail}')
        await notify_scrape_error('exam', detail)
        return []
    print(f'exam: {len(notices)}')
    clear_scrape_error('exam')
    return notices


# department-approved includes every campus-approved notice, plus the ones only a
# department approved (exam schedules, defense schedules): campus-only missed those
TCIOE_API_URL = (
    'https://portal-api.tcioe.edu.np/api/v1/public/notice-mod/notices'
    '?offset=0&limit=10&is_approved_by_department=true&ordering=-published_at'
)


def _parse_tcioe(d):
    notices = []
    for i in d.get('results', []):
        notices.append({
            'link': f"https://tcioe.edu.np/notices/{i.get('slug', i.get('uuid'))}",
            'title': i.get('title', ''),
            'medias': i.get('medias', []),
        })
    return notices


TCIOE_HEADERS = {
    'User-Agent': UA,
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/jxl,image/avif,image/webp,image/apng,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.7',
    'Cache-Control': 'max-age=0',
    'Upgrade-Insecure-Requests': '1',
}


async def _get_tcioe_notices():
    """portal-api.tcioe.edu.np serves the same data the old cdn.tcioe.edu.np
    endpoint did. A bare httpx request (default headers) gets a 403 from
    Render's IP but a 200 from elsewhere; sending the full browser-style
    header set a real navigation sends (Accept-Language, Cache-Control,
    etc, not just Accept: */*) in case Cloudflare's scoring weighs header
    completeness together with IP reputation, not IP alone.
    Returns (notices, method, detail)."""
    try:
        async with httpx.AsyncClient() as client:
            r = await routine.get_with_retry(client, TCIOE_API_URL, headers=TCIOE_HEADERS)
        return _parse_tcioe(r.json()), 'direct', None
    except Exception as e:
        return [], None, exc_str(e)


async def get_tcioe():
    notices, method, detail = await _get_tcioe_notices()
    if detail is not None:
        print(f'tcioe: {detail}')
        await notify_scrape_error('tcioe', detail)
        return []
    print(f'tcioe: {len(notices)} (via {method})')
    clear_scrape_error('tcioe')
    return notices


async def _test_routine():
    """Self-contained fetch-only check for /?test=routine. Never touches
    store state or sends Telegram -- safe to hit anytime."""
    try:
        async with httpx.AsyncClient() as client:
            raw_cells = await routine.fetch_routine(client)
        return len(raw_cells), None
    except Exception as e:
        return 0, exc_str(e)


async def get_notice_attachments(url):
    """PDFs + images from the notice body only (not page chrome / other notices)."""
    try:
        r = await proxy_pool.send(http, 'GET', url, direct_first=True, headers={'User-Agent': UA}, timeout=10)
        r.raise_for_status()
        s = BeautifulSoup(r.content, 'html.parser')
        # exam.ioe detail body; never scan whole page (logos, sidebar, highlights)
        root = (
            s.select_one('.detail-page-inner')
            or s.select_one('.detail-page .ck-table')
            or s.select_one('article')
        )
        if not root:
            print(f'get_notice_attachments: no detail body on {url}')
            return []

        out = []
        seen = set()

        def norm_key(h):
            # treat http/https as the same file
            low = h.lower().split('?')[0].split('#')[0]
            if low.startswith('http://'):
                low = 'https://' + low[len('http://'):]
            return low

        def add(href, kind):
            if not href or href.startswith('data:'):
                return
            h = href.strip()
            if not h.startswith('http'):
                if h.startswith('/'):
                    h = 'https://portal.tu.edu.np' + h if '/medias/' in h else 'https://exam.ioe.tu.edu.np' + h
                else:
                    h = 'https://exam.ioe.tu.edu.np/' + h
            # prefer https when both exist
            if h.startswith('http://'):
                h = 'https://' + h[len('http://'):]
            key = norm_key(h)
            if key in seen:
                return
            seen.add(key)
            out.append({'url': h, 'kind': kind})

        for a in root.find_all('a', href=True):
            h = a['href']
            low = h.lower()
            if '.pdf' in low or '/medias/' in low:
                kind = 'image' if any(low.split('?')[0].endswith(ext) for ext in (
                    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp'
                )) else 'document'
                add(h, kind)

        for img in root.find_all('img', src=True):
            src = img['src']
            low = src.lower()
            # skip obvious chrome
            if any(x in low for x in ('logo', 'icon', 'avatar', 'sprite', 'favicon')):
                continue
            add(src, 'image')

        return prefer_pdf_over_images(out)
    except Exception as e:
        print(f'get_notice_attachments error ({url}): {e}')
        return []


def prefer_pdf_over_images(files):
    """If any PDF/document is present, skip images (notice scan of a PDF, etc.)."""
    docs = [f for f in files if f.get('kind') != 'image']
    if docs:
        return docs
    return files


def _attachments_from_medias(medias):
    """Normalize tcioe-style medias list."""
    out = []
    for m in medias or []:
        f = m.get('file')
        if not f:
            continue
        mt = (m.get('mediaType') or '').upper()
        if mt in ('IMAGE', 'PHOTO', 'IMG'):
            out.append({'url': f, 'kind': 'image'})
        else:
            out.append({'url': f, 'kind': 'document'})
    return prefer_pdf_over_images(out)


async def _discord_request(method, url, **kwargs):
    """Discord is the one that rejects Render's IP, so proxies go first, direct last."""
    return await proxy_pool.send(http, method, url, **kwargs)


async def _discord_post(url, *, json=None, data=None, files=None, timeout=30, tries=3):
    """Retry webhook posts with a one-at-a-time queue and rate-limit cooldown."""
    global discord_cooldown_until

    def retry_after_seconds(resp):
        retry_after = 2.0
        try:
            retry_after = float((resp.json() or {}).get('retry_after') or retry_after)
        except Exception:
            pass
        header_retry = resp.headers.get('Retry-After')
        if header_retry:
            try:
                retry_after = float(header_retry)
            except Exception:
                pass
        return min(max(retry_after, 1.0), 30.0)

    async with discord_lock:
        loop = asyncio.get_running_loop()
        last = None

        for attempt in range(1, tries + 1):
            wait = discord_cooldown_until - loop.time()
            if wait > 0:
                print(f'discord: cooldown {wait:.1f}s')
                await asyncio.sleep(wait)

            last = await _discord_request(
                'POST', url, json=json, data=data, files=files, timeout=timeout)
            if last.status_code != 429:
                return last

            retry_after = retry_after_seconds(last)
            discord_cooldown_until = max(discord_cooldown_until, loop.time() + retry_after)
            print(f'discord: 429 retry in {retry_after}s (try {attempt}/{tries})')
        return last


# errors raised before the request reached the server, so a retry can't duplicate
# the request never fully left, so nothing was posted and sending again is safe
# (a lost reply, like ReadError, is different: it may have arrived)
NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.WriteTimeout,
                   httpx.WriteError, httpx.PoolTimeout)


def _outcome(status_code):
    if status_code in (200, 201, 204):
        return 'sent'
    return 'retry' if status_code < 500 else 'unsure'


def _error_outcome(e):
    return 'retry' if isinstance(e, NOT_SENT_ERRORS) else 'unsure'


def _combine(results):
    """Anything delivered or possibly delivered must not be sent again."""
    for state in ('sent', 'unsure'):
        if state in results:
            return state
    return 'retry'


async def _download_media(url, timeout):
    try:
        r = await proxy_pool.send(http, 'GET', url, direct_first=True, headers={'User-Agent': UA}, timeout=timeout)
        if r.status_code == 200:
            return r.content
        print(f'media download HTTP {r.status_code}: {url}')
    except Exception as e:
        print(f'media download error: {exc_str(e)}')
    return None


def _media_name(item):
    return item['url'].split('/')[-1].split('?')[0] or (
        'image.png' if item['kind'] == 'image' else 'file.pdf'
    )


# text taken from college sites must never ping anyone
NO_MENTIONS = {'parse': []}


def _no_ping_form(form):
    """Multipart posts can only carry allowed_mentions inside payload_json."""
    return {'payload_json': json.dumps({**form, 'allowed_mentions': NO_MENTIONS})}


async def send_discord(webhook, msg, files):
    """Send one scraped notice to one webhook: 'sent', 'retry' or 'unsure'."""
    results = []
    text = msg[:1900]

    async def post(**kwargs):
        try:
            r = await _discord_post(webhook, **kwargs)
        except Exception as e:
            print(f'discord error: {type(e).__name__}')
            return _error_outcome(e), None
        if _outcome(r.status_code) != 'sent':
            print(f'discord HTTP {r.status_code}: {r.text[:200]}')
        return _outcome(r.status_code), r.status_code

    for item in files[:10]:
        data = await _download_media(item['url'], 60)
        if data is None:
            results.append('retry')
            continue
        try:
            body, fn, _ = fit_discord_attachment(data, _media_name(item))
        except Exception as e:
            print(f'discord file error: {e}')
            results.append('retry')
            continue
        if len(body) > DISCORD_SOFT_MAX + 512 * 1024:
            # still hopeless (>~9.5MB), send text + link only for this file
            print(f'discord: skip fat file {fn} ({len(body)/1024/1024:.1f}MB), link-only')
            state = 'skip'
            if text:
                state, _ = await post(json={'content': text, 'allowed_mentions': NO_MENTIONS}, timeout=10)
        else:
            state, status = await post(data=_no_ping_form({'content': text}), files={'file': (fn, body)}, timeout=60)
            if status == 413:
                print(f'discord 413 on {fn}, posting link only')
                state = 'skip'
                if text:
                    state, _ = await post(json={'content': text, 'allowed_mentions': NO_MENTIONS}, timeout=10)
        results.append(state)
        if state == 'sent':
            text = ''
    if not files:
        state, _ = await post(json={'content': text, 'allowed_mentions': NO_MENTIONS}, timeout=10)
        results.append(state)
    return _combine(results)


async def send_discord_text_file(caption, file_bytes=None, filename=None, reply_to_refs=None,
                                 only_webhooks=None, unsure=None, mentions=True):
    """Post to Discord webhooks. Returns [{webhook_url, message_id, ...}, ...] when possible.
    mentions=False stops @everyone and the like from pinging.
    only_webhooks limits which webhooks get it. unsure (a list) collects webhooks
    that may have posted even though no ref came back.
    reply_to_refs: optional published discord refs — reply under matching webhook's message.
    """
    reply_by_hook = {}
    for ref in reply_to_refs or []:
        base = (ref.get('webhook_url') or '').split('?')[0]
        if base and ref.get('message_id'):
            reply_by_hook[base] = ref

    refs = []
    for w in [w1, w2]:
        if not w or (only_webhooks is not None and w not in only_webhooks):
            continue
        try:
            # wait=true so Discord returns the message id (needed for edit/delete)
            url = w if 'wait=' in w else (w + ('&' if '?' in w else '?') + 'wait=true')
            base = w.split('?')[0]
            body = discord_escape(caption or '')
            reply = reply_by_hook.get(base)
            reply_mid = str(reply.get('message_id')) if reply else None

            # Discord webhooks: try message_reference (same-channel reply). If rejected, bare post.
            payload_extra = {}
            if reply_mid:
                payload_extra['message_reference'] = {
                    'message_id': reply_mid,
                    'fail_if_not_exists': False,
                }

            async def _post_json(content, extra=None):
                data = {'content': content[:1900]}
                if not mentions:
                    data['allowed_mentions'] = NO_MENTIONS
                if extra:
                    data.update(extra)
                return await _discord_post(url, json=data, timeout=10)

            if file_bytes and filename:
                file_payload, filename, _ = fit_discord_attachment(file_bytes, filename)
                if len(file_payload) > DISCORD_SOFT_MAX + 512 * 1024:
                    print(f'discord: skip fat file {filename}, caption only')
                    r = await _post_json(body, payload_extra or None)
                    if r.status_code not in (200, 201) and payload_extra:
                        print(f'discord reply-to rejected ({r.status_code}) — bare send')
                        r = await _post_json(body)
                else:
                    # multipart can't easily carry message_reference — caption first as reply, then file? 
                    # Prefer single post: try JSON reply without file fields via form... use JSON-only reply path for reminder (no file).
                    # Manual notices with files rarely need reminder reply; reminder path is text-only.
                    form = {'content': body[:1900]}
                    if reply_mid:
                        # Discord accepts message_reference as form field JSON string for multipart
                        form['message_reference'] = json.dumps({
                            'message_id': reply_mid,
                            'fail_if_not_exists': False,
                        })
                    r = await _discord_post(
                        url,
                        data=form if mentions else _no_ping_form(form),
                        files={'file': (filename, file_payload)},
                        timeout=60,
                    )
                    if r.status_code == 413:
                        print(f'discord 413 on {filename} — caption only')
                        r = await _post_json(body, payload_extra or None)
                        if r.status_code not in (200, 201) and payload_extra:
                            r = await _post_json(body)
                    elif r.status_code not in (200, 201) and payload_extra:
                        print(f'discord reply-to rejected ({r.status_code}) — bare send with file')
                        r = await _discord_post(
                            url,
                            data={'content': body[:1900]} if mentions else _no_ping_form({'content': body[:1900]}),
                            files={'file': (filename, file_payload)},
                            timeout=60,
                        )
            else:
                r = await _post_json(body, payload_extra or None)
                if r.status_code not in (200, 201) and payload_extra:
                    print(f'discord reply-to rejected ({r.status_code}) — bare send')
                    r = await _post_json(body)

            if unsure is not None and r.status_code >= 500:
                unsure.append(w.split('?')[0].split('/')[-2])
            if r.status_code in (200, 201):
                before = len(refs)
                try:
                    j = r.json()
                    mid = j.get('id')
                    if mid:
                        ref = {
                            'webhook_url': base,
                            'message_id': str(mid),
                        }
                        if j.get('channel_id'):
                            ref['channel_id'] = str(j['channel_id'])
                        if j.get('guild_id'):
                            ref['guild_id'] = str(j['guild_id'])
                        refs.append(ref)
                except Exception:
                    pass
                if unsure is not None and len(refs) == before:
                    unsure.append(w.split('?')[0].split('/')[-2])
                print('discord: manual/quick sent' + (' (reply)' if reply_mid else ''))
            else:
                print(f'discord manual HTTP {r.status_code}: {r.text[:200]}')
        except Exception as e:
            if unsure is not None and not isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
                unsure.append(w.split('?')[0].split('/')[-2])
            print(f'discord manual error: {e}')
    return refs


async def edit_discord_message(webhook_url, message_id, content):
    try:
        base = webhook_url.split('?')[0]
        r = await _discord_request(
            'PATCH', f'{base}/messages/{message_id}',
            json={'content': discord_escape(content or '')[:2000]},
            timeout=15,
        )
        return r.status_code in (200, 204)
    except Exception as e:
        print(f'discord edit error: {e}')
        return False


async def delete_discord_message(webhook_url, message_id):
    try:
        base = webhook_url.split('?')[0]
        r = await _discord_request('DELETE', f'{base}/messages/{message_id}', timeout=15)
        return r.status_code in (200, 204)
    except Exception as e:
        print(f'discord delete error: {e}')
        return False


TELEGRAM_UPLOAD_MAX = 50 * 1024 * 1024  # bot API upload cap
TELEGRAM_PHOTO_MAX = 10 * 1024 * 1024  # sendPhoto's own (lower) cap


async def send_telegram(chat_id, msg, files):
    """Send one scraped notice to one chat: 'sent', 'retry' or 'unsure'."""
    results = []
    caption = msg

    async def post(endpoint, **kwargs):
        try:
            r = await http.post(f'https://api.telegram.org/bot{tg_token}/{endpoint}', **kwargs)
        except Exception as e:
            print(f'telegram error: {type(e).__name__}')
            return _error_outcome(e)
        if _outcome(r.status_code) != 'sent':
            print(f'telegram HTTP {r.status_code}: {r.text[:200]}')
        return _outcome(r.status_code)

    for item in files[:3]:
        # Telegram fetching the source URL server-side is unreliable
        # (cloudflare-protected origins, missing headers, etc) - download
        # the bytes ourselves and upload them directly instead.
        body = await _download_media(item['url'], 30)
        if body is None:
            results.append('retry')
            continue
        if len(body) > TELEGRAM_UPLOAD_MAX:
            print(f'telegram: skip fat file ({len(body)/1024/1024:.1f}MB)')
            continue
        # sendPhoto rejects anything over 10MB; fall back to
        # sendDocument so oversized scans still get delivered.
        is_photo = item['kind'] == 'image' and len(body) <= TELEGRAM_PHOTO_MAX
        state = await post(
            'sendPhoto' if is_photo else 'sendDocument',
            data={'chat_id': chat_id, 'caption': caption},
            files={'photo' if is_photo else 'document': (_media_name(item), body)},
            timeout=60,
        )
        results.append(state)
        if state == 'sent':
            caption = ''
    if not results:
        # no files, or every file was too big to upload
        results.append(await post('sendMessage', data={'chat_id': chat_id, 'text': msg}, timeout=10))
    return _combine(results)


NOTICE_MAX_TRIES = 144  # about a day at one try per 10 minutes
NOTICE_TEXT_ONLY_AFTER = 3  # then stop waiting on attachments and send text + link
UNSURE_RETRIES = 2  # a lost reply may mean it arrived: send again as text and link, this many times at most
UNSURE_FOLLOWUPS = 5  # and look again every minute for this many minutes, not in ten
UNSURE_FOLLOWUP_WAIT = 60


def queue_notice(n):
    """Record a new notice with every destination still waiting for it."""
    store.append_scraped({
        'category': 'from_site',
        'title': n['title'],
        'link': n['link'],
        'posted_at': datetime.now(timezone.utc).isoformat(),
        'medias': n.get('medias'),
        'attempts': 0,
        'waiting': {
            'telegram': [str(c) for c in tg_chat_ids] if tg_token else [],
            'discord': [routine.webhook_id(w) for w in (w1, w2) if w],
        },
    })


async def _save_delivery(record):
    # push right away so a redeploy doesn't resend what already arrived
    store.update_scraped(record)
    await asyncio.to_thread(store.flush_gist_backup)


async def _deliver_notice(record):
    title, link = record.get('title'), record['link']
    record['attempts'] = record.get('attempts', 0) + 1
    waiting = record['waiting']
    files = []
    if record['attempts'] <= NOTICE_TEXT_ONLY_AFTER:
        medias = record.get('medias')
        files = _attachments_from_medias(medias) if medias else await get_notice_attachments(link)
    msg = format_from_site(title, link)
    hooks = {routine.webhook_id(w): w for w in (w1, w2) if w}
    chats = [str(c) for c in tg_chat_ids]
    targets = [('discord', d) for d in list(waiting.get('discord', []))]
    targets += [('telegram', c) for c in list(waiting.get('telegram', []))]

    for kind, dest in targets:
        if kind == 'discord':
            if dest not in hooks:
                waiting[kind].remove(dest)
                continue
            label = f'discord {list(hooks).index(dest) + 1}'
            state = await send_discord(hooks[dest], discord_escape(msg), files)
        else:
            if dest not in chats:
                waiting[kind].remove(dest)
                continue
            label = f'telegram {chats.index(dest) + 1}'
            state = await send_telegram(dest, msg, files)
        print(f'[MONITOR] {label}: {state} (try {record["attempts"]})')
        if state == 'unsure':
            # never settle for "unsure": only a confirmed send finishes a destination
            counts = record.setdefault('unsure', {})
            key = f'{kind}:{dest}'
            counts[key] = counts.get(key, 0) + 1
            if counts[key] <= UNSURE_RETRIES:
                state = 'retry'
                record['attempts'] = max(record['attempts'], NOTICE_TEXT_ONLY_AFTER)  # next try: no files
                print(f'[MONITOR] {label}: no confirmation, sending again as text and link')
        if state != 'retry':
            waiting[kind].remove(dest)
        await _save_delivery(record)

    left = len(waiting.get('telegram', [])) + len(waiting.get('discord', []))
    if left and record['attempts'] < NOTICE_MAX_TRIES:
        print(f'[MONITOR] {left} destination(s) will retry: {title}')
    else:
        for key in ('waiting', 'attempts', 'medias', 'unsure'):
            record.pop(key, None)
        if left:
            print(f'[MONITOR] giving up on {left} destination(s): {title}')
            await notify_ops(f'Notice not delivered to {left} destination(s) after a day:\n{title}\n{link}')
    await _save_delivery(record)


# Notices whose Telegram delivery came back unsure but never arrived: send once more,
# as text and link. Each is done once (the record remembers), so listing it stays harmless.
REQUEUE_TELEGRAM = ('https://exam.ioe.tu.edu.np/notices/16932',)


def requeue_telegram():
    if not tg_token:
        return
    for r in store.load_scraped():
        if r.get('link') in REQUEUE_TELEGRAM and not r.get('requeued') and not r.get('waiting'):
            r['requeued'] = True
            r['waiting'] = {'telegram': [str(c) for c in tg_chat_ids], 'discord': []}
            r['attempts'] = NOTICE_TEXT_ONLY_AFTER  # text and link first: the big file is what timed out
            store.update_scraped(r)
            print(f'[MONITOR] sending to Telegram again: {r.get("title")}')


async def deliver_notices_sure():
    """Deliver, and while a destination is unconfirmed look again every minute."""
    await deliver_notices()
    for _ in range(UNSURE_FOLLOWUPS):
        if not any(r.get('waiting') and r.get('unsure') for r in store.load_scraped()):
            return
        await asyncio.sleep(UNSURE_FOLLOWUP_WAIT)
        await deliver_notices()


async def deliver_notices():
    """Send queued notices, retrying only the destinations that failed. Older
    history has no 'waiting' entry, so it is never resent."""
    requeue_telegram()
    for record in [r for r in store.load_scraped() if r.get('waiting')]:
        try:
            await _deliver_notice(record)
        except Exception as e:
            print(f'[MONITOR] delivery error: {exc_str(e)}')


async def poll():
    global offset
    print('[BOT] Starting Telegram bot...')
    await menu.setup_commands()

    # getUpdates needs no webhook; also helps after accidental setWebhook
    try:
        r = await http.post(
            f'https://api.telegram.org/bot{tg_token}/deleteWebhook',
            params={'drop_pending_updates': 'false'},
            timeout=10,
        )
        data = r.json()
        if data.get('ok'):
            print('[BOT] webhook cleared (polling mode)')
        else:
            print(f'[BOT] deleteWebhook: {data.get("description", "unknown")}')
    except Exception as e:
        print(f'[BOT] deleteWebhook error: {e}')

    # skip backlog so we don't re-handle old commands on restart
    # Conflict = another instance still polling (common on Render redeploy) — retry
    for attempt in range(1, 8):
        try:
            r = await http.get(f'https://api.telegram.org/bot{tg_token}/getUpdates', timeout=5)
            data = r.json()
            if data.get('ok'):
                if data.get('result'):
                    offset = data['result'][-1]['update_id'] + 1
                    print(f'[BOT] Cleared {len(data["result"])} old msgs')
                else:
                    print('[BOT] No old messages')
                break
            desc = data.get('description') or 'unknown'
            if 'Conflict' in desc:
                print(f'[BOT] getUpdates conflict (other instance) — retry {attempt}/7')
                await asyncio.sleep(3)
                continue
            print(f'[BOT] API error: {desc}')
            break
        except Exception as e:
            print(f'[BOT] Clear error: {e}')
            await asyncio.sleep(2)

    print('[BOT] Ready - listening for commands...')
    while True:
        try:
            r = await http.get(
                f'https://api.telegram.org/bot{tg_token}/getUpdates',
                params={'offset': offset, 'timeout': 25},
                timeout=35,
            )
            data = r.json()
            if data.get('ok'):
                for update in data.get('result', []):
                    offset = update['update_id'] + 1
                    if 'message' in update:
                        txt = update['message'].get('text', '')
                        print(f'[BOT] >> {txt}')
                    elif 'callback_query' in update:
                        print(f"[BOT] >> cb {update['callback_query'].get('data')}")
                    await menu.handle_update(update)
            else:
                desc = data.get('description') or 'unknown'
                if 'Conflict' in desc:
                    print('[BOT] Conflict — waiting for other instance to stop')
                    await asyncio.sleep(5)
                else:
                    print(f'[BOT] API error: {desc}')
                    await asyncio.sleep(2)
        except Exception as e:
            print(f'[BOT] Poll error: {e}')
            await asyncio.sleep(2)


async def scheduled_loop():
    """Publish notices when their scheduled NPT time arrives."""
    print('[SCHEDULE] Loop started (checks every 30s)')
    while True:
        try:
            if menu:
                # every 30s so a deadline with a set time expires on time
                await menu.apply_expirations()
                n = await menu.publish_due_scheduled()
                if n:
                    print(f'[SCHEDULE] published {n} notice(s)')
                await menu.send_due_custom_reminders()
        except Exception as e:
            print(f'[SCHEDULE] error: {e}')
        await asyncio.sleep(30)


async def routine_loop():
    """Check the BCT 2081-AB sem5 routine for changes every 30 min."""
    print(f'[ROUTINE] Loop started (checks every {ROUTINE_CHECK_EVERY // 60} min)')
    while True:
        try:
            await routine.check_and_notify(
                http, tg_token, tg_chat_ids, send_discord_text_file, [w1, w2],
                delete_discord_message)
            clear_scrape_error('routine')
        except Exception as e:
            print(f'[ROUTINE] error: {exc_str(e)}')
            # same Telegram-only operator notice the other scrapers use
            await notify_scrape_error('routine', exc_str(e))
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 429:
                await asyncio.sleep(ROUTINE_RATE_LIMIT_WAIT)
                continue
        await asyncio.sleep(ROUTINE_CHECK_EVERY)


async def reminder_loop():
    """At 6:00 PM Nepal time, remind about deadlines today + tomorrow. No catch-up if missed."""
    print('[REMINDER] Deadline reminder loop started (6:00 PM NPT)')
    while True:
        try:
            now = dn.now_npt()
            # already inside today's 6pm hour (redeploy / early-wake recovery)
            in_window = now.hour == 18
            if not in_window:
                wait_s = dn.seconds_until_next_6pm_npt()
                print(f'[REMINDER] sleeping {wait_s}s until next 6pm NPT')
                await asyncio.sleep(wait_s)

                now = dn.now_npt()
                # sleep can wake slightly early (hour still 17) — wait into the real 18:00 window
                if now.hour < 18:
                    target = now.replace(hour=18, minute=0, second=0, microsecond=0)
                    extra = max(1, int((target - now).total_seconds()) + 1)
                    print(f'[REMINDER] woke early (hour={now.hour}) — waiting {extra}s more')
                    await asyncio.sleep(extra)
                    now = dn.now_npt()

                # missed the 6pm hour entirely (e.g. long stall) — no catch-up
                if now.hour != 18:
                    print(f'[REMINDER] skip — not 6pm window (hour={now.hour})')
                    await asyncio.sleep(70)
                    continue

            rows = store.load_manual()
            due = dn.deadlines_for_reminder(rows, now=now)
            rem = store.load_reminder_posts()
            # recovery: marked "sent" with no posts (old tomorrow-only empty mark) but dues exist
            empty_mark = reminder_already_sent_today() and not (
                rem.get('telegram') or rem.get('discord') or rem.get('notice_ids')
            )
            if reminder_already_sent_today() and not (empty_mark and due):
                print('[REMINDER] already sent today — skip')
                await asyncio.sleep(70)
                continue
            if empty_mark and due:
                print('[REMINDER] empty day-mark but dues exist — resending')

            if menu:
                await menu.apply_expirations()
            rows = store.load_manual()
            due = dn.deadlines_for_reminder(rows, now=now)
            if not due:
                mark_reminder_sent_today()  # empty day — don't re-check all night
                print('[REMINDER] nothing due today/tomorrow')
            else:
                text = format_reminder_bundle(due)
                titles = ', '.join((n.get('title') or 'Untitled') for n in due[:5])
                if len(due) > 5:
                    titles += f' (+{len(due) - 5} more)'
                # Telegram: reply under the most recently published due notice
                anchor = most_recent_due_notice(due)
                reply_map = reply_to_by_chat_from_notice(anchor)
                if anchor and reply_map:
                    print(f'[REMINDER] reply-to {notice_label(anchor)} in {len(reply_map)} chat(s)')
                tg_refs = await menu.send_all_tracked(text, reply_to_by_chat=reply_map)
                tg_ok = bool(tg_refs)
                disc_reply = (anchor.get('published') or {}).get('discord') if anchor else None
                if disc_reply:
                    print(f'[REMINDER] discord reply-to {notice_label(anchor)}')
                disc_refs = await send_discord_text_file(text, reply_to_refs=disc_reply)
                disc_ok = bool(disc_refs)
                if tg_ok or disc_ok:
                    mark_reminder_sent_today()  # only after a successful send attempt
                    store.save_reminder_posts({
                        'day': dn.today_npt().isoformat(),
                        'notice_ids': [n.get('id') for n in due if n.get('id')],
                        'telegram': tg_refs,
                        'discord': disc_refs or [],
                    })
                    # one reminder per notice/deadline — skip "due today" if already reminded as tomorrow
                    for n in due:
                        nid = n.get('id')
                        dl = n.get('deadline_ad')
                        if nid and dl:
                            store.update_manual(nid, reminded_for_deadline=dl)
                    print(f'[REMINDER] sent {len(due)} item(s)')
                    await notify_ops(
                        f'Reminder sent for {len(due)} item(s).\n{titles}\n'
                        f'TG={"ok" if tg_ok else "fail"} Discord={"ok" if disc_ok else "fail"}'
                    )
                else:
                    print('[REMINDER] send failed — will retry')
                    await notify_ops(f'Reminder FAILED for: {titles}')
                    await asyncio.sleep(70)
                    continue
        except Exception as e:
            print(f'[REMINDER] error: {e}')
        await asyncio.sleep(70)


async def run():
    print('[MONITOR] Starting notice monitor...')
    posted = get_saved()

    # first run: mark current notices posted so we don't spam old ones
    if not posted:
        try:
            print('[MONITOR] First run, saving existing...')
            exam, tcioe = await asyncio.gather(get_exam(), get_tcioe())
            links = [n['link'] for n in exam + tcioe]
            store.replace_posted(links)
            store.flush_gist_backup()
            posted = get_saved()
            print(f'[MONITOR] Saved {len(posted)} - wont post old notices')
            await asyncio.sleep(5)
        except Exception as e:
            print(f'[MONITOR] First run error: {e}')
            await asyncio.sleep(5)

    print('[MONITOR] Monitoring every 10 min...')
    while True:
        try:
            # expire old assignments: tag live posts + drop reminder
            if menu:
                await menu.apply_expirations()
            else:
                rows = store.load_manual()
                if dn.mark_expired_rows(rows):
                    store.save_manual(rows)

            exam, tcioe = await asyncio.gather(get_exam(), get_tcioe())
            for n in exam + tcioe:
                if n['link'] not in posted:
                    print(f"[MONITOR] NEW: {n['title']}")
                    queue_notice(n)
                    save(n['link'])
                    posted.append(n['link'])
            await deliver_notices_sure()
            await asyncio.sleep(CHECK_EVERY)
        except Exception as e:
            print(f'[MONITOR] error: {e}')
            await asyncio.sleep(CHECK_EVERY)


def _portal_discord_text(text):
    # escape like other notices, but leave the link line alone so it stays clickable
    return '\n'.join(
        line if line.startswith('https://') else discord_escape(line)
        for line in text.split('\n'))


async def portal_loop():
    """Portal notifications: one Telegram chat, plus Discord when on Render.
    Running locally never posts to Discord. Mentions are disabled by send_discord."""
    chat_id = (os.getenv('PORTAL_CHAT_ID') or '').strip() or (str(tg_chat_ids[0]) if tg_chat_ids else '')
    targets = [('telegram', lambda text: send_telegram(chat_id, text, []))] if chat_id else []
    if os.getenv('RENDER'):
        for hook in (w1, w2):
            if hook:
                targets.append((
                    'discord:' + routine.webhook_id(hook),
                    lambda text, hook=hook: send_discord(hook, _portal_discord_text(text), []),
                ))
    await portal.loop(targets, tg_token)


async def keepalive_loop():
    """Hit our public URL on a timer so Render free tier stays awake."""
    url = (health_ping_url or '').rstrip('/') + '/'
    if not url or url == '/':
        print('[HEALTH] keepalive off (no HEALTH_PING_URL)')
        return
    print(f'[HEALTH] keepalive every {KEEPALIVE_EVERY}s → {url}')
    # first ping soon after boot (don't wait a full interval)
    await asyncio.sleep(10)
    while True:
        try:
            r = await http.get(url, timeout=15)
            print(f'[HEALTH] ping {r.status_code}')
            wait = KEEPALIVE_EVERY
        except Exception as e:
            print(f'[HEALTH] ping failed: {e}')
            wait = 60  # retry sooner if wake ping failed
        await asyncio.sleep(wait)


async def _supervised(name, coro_fn):
    """Restart a background loop if it crashes — don't take down keepalive/poll together."""
    while True:
        try:
            await coro_fn()
            print(f'[{name}] exited cleanly — restarting in 5s')
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f'[{name}] crashed: {e} — restarting in 5s')
        await asyncio.sleep(5)


async def main():
    global http, menu
    proxy_pool.load()
    async with httpx.AsyncClient(follow_redirects=True) as client:
        http = client
        menu = TgMenu(
            http=http,
            token=tg_token,
            chat_ids=tg_chat_ids,
            discord_webhooks=[w1, w2],
            send_discord_text_file=send_discord_text_file,
            edit_discord_message=edit_discord_message,
            delete_discord_message=delete_discord_message,
        )
        await asyncio.gather(
            _supervised('MONITOR', run),
            _supervised('BOT', poll),
            _supervised('REMINDER', reminder_loop),
            _supervised('SCHEDULE', scheduled_loop),
            _supervised('HEALTH', keepalive_loop),
            _supervised('ROUTINE', routine_loop),
            _supervised('PORTAL', portal_loop),
        )


def warn_restore_failed():
    """Telegram-only operator warning; the async bot is not running yet."""
    for chat_id in tg_chat_ids:
        httpx.post(
            f'https://api.telegram.org/bot{tg_token}/sendMessage',
            data={'chat_id': chat_id, 'text': (
                'Bot paused: could not load saved state from the Gist. '
                'Retrying. Check the Render logs, GITHUB_TOKEN and STATE_GIST_ID.'
            )},
            timeout=15,
        )


# health server in background, then run monitor + telegram
Thread(target=run_server, daemon=True).start()

print('=' * 50)
print('NOTICES BOT STARTING...')
print('=' * 50)
store.init_storage(on_restore_fail=warn_restore_failed)
asyncio.run(main())
