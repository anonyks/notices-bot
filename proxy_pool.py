"""Outbound requests that rotate through proxies when something blocks them.

Proxies come from the DISCORD_PROXIES (or PROXIES) environment variable,
separated by commas, spaces or new lines. Either layout works, quotes or not:
    http://user:pass@host:port
    http://host:port:user:pass      (what Webshare's list export gives)
They can also sit in a file called proxies.txt in the private state Gist (the
repo is public, so never in the code). The bot reads both.
They hold passwords, so a proxy is only ever printed as "proxy 3/26".

send() tries another IP when:
  - the proxy itself fails (bad login, out of data, refused, unreachable)
  - the target answers 402, 403, 407 or 429 (blocked or rate limited)
It never resends a POST/PATCH/DELETE that may already have reached the
target (read timeouts, 5xx), so nothing gets posted twice.
"""
import os
import re
import time
from urllib.parse import quote

import httpx

TRY_MAX = 5  # proxies tried for one request
RETRY_STATUS = {402, 403, 407, 429}
SERVER_DOWN = {500, 502, 503, 504, 520, 521, 522, 523, 524}  # pass as also_retry for read-only calls only
PROXY_COOLDOWN = 900  # seconds a proxy rests after it failed to connect or log in
LIMIT_COOLDOWN = 120  # seconds it rests after the target blocked or limited it

_proxies = []
_next = 0
_resting = {}  # proxy -> time.monotonic() when it may be used again


def normalize(item):
    """One proxy as http://user:pass@host:port, or None if it is not one."""
    item = item.strip().strip('\'", ;')
    scheme, sep, rest = item.partition('://')
    if not sep:
        scheme, rest = 'http', item
    if scheme not in ('http', 'https') or not rest:
        return None
    if '@' in rest:
        return f'{scheme}://{rest}'
    parts = rest.split(':')
    if len(parts) == 4 and parts[1].isdigit():  # host:port:user:pass
        host, port, user, password = parts
        return f'{scheme}://{quote(user, safe="")}:{quote(password, safe="")}@{host}:{port}'
    if len(parts) == 2 and parts[1].isdigit():  # host:port, no login
        return f'{scheme}://{rest}'
    return None


GIST_FILE = 'proxies.txt'


def _from_gist():
    """The proxies kept in the private state Gist, as raw text."""
    token = (os.getenv('GITHUB_TOKEN') or '').strip()
    gist = (os.getenv('STATE_GIST_ID') or '').strip()
    if not token or not gist:
        return ''
    try:
        r = httpx.get(f'https://api.github.com/gists/{gist}', timeout=20, headers={
            'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json'})
        entry = (r.json().get('files') or {}).get(GIST_FILE) if r.status_code == 200 else None
        return (entry or {}).get('content') or ''
    except Exception as e:
        print(f'[PROXY] could not read {GIST_FILE} from the gist ({type(e).__name__})')
        return ''


def load():
    global _proxies
    raw = '\n'.join([os.getenv('DISCORD_PROXIES') or os.getenv('PROXIES') or '', _from_gist()])
    _proxies = list(dict.fromkeys(
        p for p in (normalize(x) for x in re.split(r'[\s,]+', raw)) if p))
    print(f'[PROXY] {len(_proxies)} available' if _proxies else '[PROXY] none set, sending direct')
    return len(_proxies)


def count():
    return len(_proxies)


def _pick(tries=TRY_MAX):
    """Up to `tries` proxies in rotation order, rested ones first."""
    global _next
    now = time.monotonic()
    ready = [p for p in _proxies if _resting.get(p, 0) <= now]
    pool = ready or list(_proxies)  # all resting: try them anyway
    picked = []
    for _ in range(min(tries, len(pool))):
        picked.append(pool[_next % len(pool)])
        _next += 1
    return list(dict.fromkeys(picked))


def _may_resend(method, exc):
    # these mean the request never reached the target, so resending is safe
    if isinstance(exc, (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout)):
        return True
    # a read-only request is harmless to repeat
    return method.upper() in ('GET', 'HEAD') and isinstance(exc, httpx.TransportError)


async def send(direct, method, url, *, direct_first=False, also_retry=(), tries=TRY_MAX, **kwargs):
    """direct: the normal httpx client. direct_first=True for sites that work
    without a proxy (try those directly, proxies only if blocked).
    also_retry: more statuses that should try another route, for requests that
    only read (a server error may be this address being turned away)."""
    retry_on = RETRY_STATUS | set(also_retry)  # tries: how many proxies to go through
    follow = kwargs.pop('follow_redirects', direct.follow_redirects)
    last_resp = None
    last_exc = None

    async def go_direct():
        return await direct.request(method, url, follow_redirects=follow, **kwargs)

    if direct_first or not _proxies:
        try:
            r = await go_direct()
        except httpx.TransportError as e:
            if not _proxies or not _may_resend(method, e):
                raise
            last_exc = e
        else:
            if not _proxies or r.status_code not in retry_on:
                return r
            last_resp = r
            print(f'[PROXY] direct got HTTP {r.status_code}, trying proxies')

    picked = _pick(tries)
    for proxy in picked:
        label = f'proxy {_proxies.index(proxy) + 1}/{len(_proxies)}'
        try:
            async with httpx.AsyncClient(
                    proxy=proxy, follow_redirects=follow,
                    limits=httpx.Limits(max_keepalive_connections=0)) as client:
                r = await client.request(method, url, **kwargs)
        except httpx.TransportError as e:
            if not _may_resend(method, e):
                raise
            _resting[proxy] = time.monotonic() + PROXY_COOLDOWN
            last_exc = e
            print(f'[PROXY] {label} failed ({type(e).__name__}), next')
            continue
        if r.status_code in retry_on:
            _resting[proxy] = time.monotonic() + LIMIT_COOLDOWN
            last_resp = r
            print(f'[PROXY] {label} got HTTP {r.status_code}, next')
            continue
        _resting.pop(proxy, None)
        return r

    # nothing worked through a proxy: one direct attempt if we haven't made it yet
    if not direct_first:
        try:
            return await go_direct()
        except httpx.TransportError:
            if last_resp is not None:
                return last_resp
            raise
    if last_resp is not None:
        return last_resp
    raise last_exc or httpx.ConnectError('no proxy worked')
