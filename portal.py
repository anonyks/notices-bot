"""Forward portal.tcioe.edu.np notifications to Telegram (and Discord on Render).

The portal has no public API: its page calls a Next.js server action
("fetchNotifications") with your login session. We do the same call, and
never touch the "mark read" actions.

    python3 portal.py cookie file.har | pbcopy    # value for PORTAL_COOKIE
    PORTAL_COOKIE=... python3 portal.py check     # list only, sends nothing

With PORTAL_USER, PORTAL_PASSWORD and PORTAL_TOTP_SECRET set, the bot signs in
again by itself (password, then the authenticator code) before the 3-day
session runs out, so nobody has to paste a new cookie.

    python3 portal.py totp     # the current code, to compare with your app
    python3 portal.py login    # sign in once to test, sends nothing

The portal only accepts password sign-ins from some addresses (a home network,
not Render), so the sign-in can run on a Mac instead:

    python3 portal.py mac-setup   # once: asks for the login, installs a schedule

It signs in there about once a day and leaves the session in the private state
Gist; the bot on Render picks it up at its next hourly check.
"""
import asyncio
import base64
import hashlib
import hmac
import html as htmllib
import json
import os
import re
import struct
import subprocess
import sys
import time
from urllib.parse import urljoin, urlparse

import httpx

import proxy_pool
import store

try:
    from tg_bot import with_top_gap
except ImportError:  # the Mac refresh job only carries portal.py, proxy_pool.py and store.py
    def with_top_gap(text):
        return text

BASE = 'https://portal.tcioe.edu.np'
SESSION = '__Secure-authjs.session-token'
KEEP_COOKIES = (SESSION, 'portal_device', 'portal_device_synced')
CHECK_EVERY = 3600  # hourly; each check also renews the 3-day session
SEEN_MAX = 500
RETRY_EVERY = 600  # when a send is still waiting
OUTAGE_RETRY = 60  # when the portal does not answer: look again every minute...
OUTAGE_RETRIES = 30  # ...up to this many times, then back to the routine hourly check
DOWN_AFTER = 10  # failed checks in a row (10 min) before you are told the portal is down
PORTAL_PROXIES = 12  # proxies to go through when the direct route is failing
# the portal ends a session about 3 days after sign-in, whatever the renewals
# (seen twice in the logs), so ask for a fresh cookie before that happens
WARN_AFTER = 54 * 3600
RELOGIN_AFTER = 48 * 3600  # with credentials set, sign in again this long after the last sign-in
# after a failed sign-in wait this long: repeated wrong passwords can lock the account
LOGIN_BACKOFF = 6 * 3600
LOGIN_SPACING = 1800  # and never sign in more often than this
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36'

_action_id = None


class SessionExpired(Exception):
    pass


class LoginFailed(Exception):
    """The message is safe to log and send: it never holds a credential."""


# ---- cookie handling ----

def _wanted(name):
    # large auth.js sessions are split into name.0, name.1
    return name in KEEP_COOKIES or name.startswith(SESSION + '.')


def parse_cookies(text):
    """PORTAL_COOKIE as a 'name=value; name=value' string, or as JSON: a cookie
    export (list of {"name", "value"} objects) or a {"name": "value"} object."""
    text = (text or '').strip()
    out = {}
    if text[:1] in '[{':
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get('cookies'), list):
            data = data['cookies']
        if isinstance(data, dict):
            data = [{'name': k, 'value': v} for k, v in data.items()]
        if isinstance(data, list):
            for c in data:
                if not isinstance(c, dict):
                    continue
                name, value = c.get('name'), c.get('value')
                domain = str(c.get('domain') or 'tcioe.edu.np')
                if isinstance(name, str) and isinstance(value, str) and value \
                        and _wanted(name) and 'tcioe.edu.np' in domain:
                    out[name] = value
            return out
    for part in text.split(';'):
        name, sep, value = part.strip().partition('=')
        if sep and _wanted(name):
            out[name] = value
    return out


def cookie_header(jar):
    return '; '.join(f'{k}={v}' for k, v in jar.items())


def _keystream(key, nonce, length):
    out = b''
    counter = 0
    while len(out) < length:
        out += hashlib.sha256(key + nonce + counter.to_bytes(4, 'big')).digest()
        counter += 1
    return out[:length]


def seal(text, secret):
    """The renewed session is kept in the state Gist, so don't store it readable."""
    data = text.encode()
    nonce = os.urandom(16)
    stream = _keystream(hashlib.sha256(secret.encode()).digest(), nonce, len(data))
    return base64.b64encode(nonce + bytes(a ^ b for a, b in zip(data, stream))).decode()


def unseal(blob, secret):
    try:
        raw = base64.b64decode(blob)
        nonce, data = raw[:16], raw[16:]
        stream = _keystream(hashlib.sha256(secret.encode()).digest(), nonce, len(data))
        return bytes(a ^ b for a, b in zip(data, stream)).decode()
    except Exception:
        return ''


def _absorb(jar, response, everything=False):
    """Keep the renewed session cookie the portal hands back."""
    for header in response.headers.get_list('set-cookie'):
        name, sep, value = header.split(';', 1)[0].partition('=')
        name = name.strip()
        if not sep or not (everything or _wanted(name)):
            continue
        if value and value != '""':
            jar[name] = value
        else:
            jar.pop(name, None)


# ---- the server action ----

def parse_flight(raw):
    """Parse a React server action reply (bytes) and return the action's result."""
    rows = {}
    i = 0
    while i < len(raw):
        colon = raw.find(b':', i)
        if colon < 0:
            break
        key = raw[i:colon].decode()
        i = colon + 1
        if raw[i:i + 1] == b'T':
            # long strings: T<hex byte length>,<bytes> with no newline after
            comma = raw.index(b',', i)
            end = comma + 1 + int(raw[i + 1:comma], 16)
            rows[key] = raw[comma + 1:end].decode('utf-8', 'replace')
            i = end
            continue
        end = raw.find(b'\n', i)
        end = len(raw) if end < 0 else end
        try:
            rows[key] = json.loads(raw[i:end])
        except ValueError:
            pass
        i = end + 1

    def resolve(value):
        if isinstance(value, dict):
            return {k: resolve(v) for k, v in value.items()}
        if isinstance(value, list):
            return [resolve(v) for v in value]
        if isinstance(value, str) and value.startswith('$'):
            if value.startswith('$$'):
                return value[1:]
            if value == '$undefined':
                return None
            ref = value[1:].lstrip('@')
            if ref in rows:
                return resolve(rows[ref])
        return value

    head = rows.get('0')
    if not isinstance(head, dict) or 'a' not in head:
        raise ValueError('unexpected reply from the portal')
    return resolve(head['a'])


async def _get(client, jar, path):
    r = await proxy_pool.send(client, 'GET', BASE + path, direct_first=True, also_retry=proxy_pool.SERVER_DOWN, tries=PORTAL_PROXIES,
                              headers={'Cookie': cookie_header(jar), 'User-Agent': UA})
    if r.status_code in (301, 302, 303, 307, 308, 401):
        raise SessionExpired()
    r.raise_for_status()
    _absorb(jar, r)
    return r


async def _find_action_id(client, jar):
    """The action id changes on every portal deploy, so look it up by name."""
    page = (await _get(client, jar, '/dashboard')).text
    pattern = re.compile(r'createServerReference\)\("([0-9a-f]{30,})"[^)]{0,200}?"fetchNotifications"\)')
    for src in dict.fromkeys(re.findall(r'/_next/static/chunks/[^"\'\\ ]+?\.js', page)):
        r = await proxy_pool.send(client, 'GET', BASE + src, direct_first=True, also_retry=proxy_pool.SERVER_DOWN, tries=PORTAL_PROXIES, headers={'User-Agent': UA})
        found = pattern.search(r.text) if r.status_code == 200 else None
        if found:
            return found.group(1)
    raise ValueError('fetchNotifications not found on the portal')


async def fetch_notifications(client, jar):
    global _action_id
    # this call is what renews the session
    try:
        session = (await _get(client, jar, '/api/auth/session')).json()
        if not session or not session.get('user'):
            raise SessionExpired()
    except (httpx.HTTPStatusError, httpx.TransportError) as e:
        if isinstance(e, httpx.HTTPStatusError) and e.response.status_code < 500:
            raise
        # the session endpoint is down but the notifications call may not be: go on
        print(f'[PORTAL] session check unavailable ({_why(e)}), asking for the notifications anyway')
    for attempt in (1, 2):
        if not _action_id:
            _action_id = await _find_action_id(client, jar)
        r = await proxy_pool.send(client, 'POST', BASE + '/dashboard', direct_first=True, also_retry=proxy_pool.SERVER_DOWN, tries=PORTAL_PROXIES,
                                  content='[]', headers={
            'Cookie': cookie_header(jar),
            'User-Agent': UA,
            'Accept': 'text/x-component',
            'Content-Type': 'text/plain;charset=UTF-8',
            'Next-Action': _action_id,
            'Origin': BASE,
            'Referer': BASE + '/dashboard',
        })
        if r.status_code == 404 and attempt == 1:
            _action_id = None  # portal was redeployed
            continue
        if r.status_code in (301, 302, 303, 307, 308, 401):
            raise SessionExpired()
        r.raise_for_status()
        _absorb(jar, r)
        result = parse_flight(r.content)
        if not isinstance(result, dict) or not isinstance(result.get('notifications'), list):
            raise SessionExpired()
        return result['notifications']


# the only kinds that are ever forwarded; anything else (security, new kinds) is dropped
WANTED_SOURCES = ('classroom', 'portal')


def is_account_alert(n):
    """Account security alerts (a sign-in from a new device, a passkey added and the
    like) are private: they must never be forwarded anywhere."""
    path = urlparse(str(n.get('link') or '')).path.rstrip('/')
    title = str(n.get('title') or '').lower()
    kind = f"{n.get('source') or ''} {n.get('category') or ''}".lower()
    return (path in ('/activity', '/account/security') or path.startswith('/account')
            or 'security' in kind or title.startswith('sign-in') or 'new device' in title
            or 'passkey' in title or 'password' in title)


def is_wanted(n):
    """Forward only classroom and portal notices, and never an account alert."""
    return str(n.get('source') or '').lower() in WANTED_SOURCES and not is_account_alert(n)


def format_notification(n):
    body = (n.get('body') or '').replace('\r\n', '\n')
    # posts are written in markdown; drop the markers Telegram would show raw
    body = re.sub(r'\*\*|__|^#{1,6}\s+', '', body, flags=re.M).strip()
    if len(body) > 1500:
        body = body[:1500].rstrip() + '...'
    title = str(n.get('title') or '').strip() or '(no title)'
    link = n.get('link') or ''
    if link.startswith('/'):
        link = BASE + link
    # same layout as the bot's other notices
    header = '📝 ASSIGNMENT' if title.lower().startswith('new assignment') else 'GENERAL NOTICE'
    lines = [header, '━━━━━━━━━━━━━━━━', title]
    if body:
        lines += ['', body]
    if link:
        lines += ['', link]
    return with_top_gap('\n'.join(lines))


# ---- loop ----

# ---- signing in by itself ----

def totp_code(secret, at=None):
    """The 6-digit authenticator code (RFC 6238). Takes the base32 key or the
    otpauth:// link that the QR code holds."""
    secret = (secret or '').strip()
    link = re.search(r'secret=([A-Za-z2-7=]+)', secret)
    if link:
        secret = link.group(1)
    secret = re.sub(r'[\s-]', '', secret).upper()
    try:
        key = base64.b32decode(secret + '=' * (-len(secret) % 8))
    except ValueError:
        raise LoginFailed('PORTAL_TOTP_SECRET is not a valid authenticator key')
    mac = hmac.new(key, struct.pack('>Q', int((time.time() if at is None else at) // 30)), 'sha1').digest()
    offset = mac[-1] & 15
    return f'{(struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7fffffff) % 10 ** 6:06d}'


def _hidden_fields(page, needs):
    """The hidden inputs of the form that has these fields. The portal's forms
    work without JavaScript: the hidden $ACTION_ values pick the server action."""
    for form in re.findall(r'<form\b.*?</form>', page, re.S):
        if not all(re.search(r'name="%s"' % re.escape(n), form) for n in needs):
            continue
        fields = []
        for tag in re.findall(r'<input\b[^>]*>', form):
            name = re.search(r'name="([^"]*)"', tag)
            if name and 'type="hidden"' in tag:
                value = re.search(r'value="([^"]*)"', tag)
                fields.append((htmllib.unescape(name.group(1)),
                               htmllib.unescape(value.group(1)) if value else ''))
        return fields
    return None


async def _step(client, cookies, method, url, referer=None, fields=None, proxied=False):
    kwargs = {}
    if fields is not None:
        kwargs['files'] = [(k, (None, v)) for k, v in fields]  # multipart form
    r = await proxy_pool.send(client, method, url, direct_first=not proxied, headers={
        'Cookie': cookie_header(cookies), 'User-Agent': UA,
        'Origin': BASE, 'Referer': referer or BASE + '/login'}, **kwargs)
    _absorb(cookies, r, everything=True)
    return r


def _redirect(r):
    """Where a form post sent us on, or None. Never leaves the portal."""
    if r.status_code not in (301, 302, 303, 307, 308):
        return None
    url = urljoin(BASE + '/', r.headers.get('location', ''))
    return url if url.startswith(BASE + '/') else None


def _has_session(cookies):
    return any(k == SESSION or k.startswith(SESSION + '.') for k in cookies)


async def login(client, user, password, totp_secret, proxied=False, device=None):
    """Sign in like the browser does without JavaScript: the password form,
    then the authenticator code form. Returns the cookies to keep."""
    cookies = dict(device or {})  # the device cookie of the last sign-in, if any
    page = await _step(client, cookies, 'GET', BASE + '/login', proxied=proxied)
    fields = _hidden_fields(page.text, ['username', 'password']) if page.status_code == 200 else None
    if fields is None:
        raise LoginFailed('the login form was not found, the portal may have changed')
    r = await _step(client, cookies, 'POST', BASE + '/login',
                    fields=fields + [('username', user), ('password', password)], proxied=proxied)
    verify = _redirect(r)
    if _has_session(cookies) and verify and '/login/verify' not in verify:
        return {k: v for k, v in cookies.items() if _wanted(k)}  # no code asked for
    if not verify or '/login/verify' not in verify:
        why = re.search(r'[?&]error=(\w+)', r.headers.get('location', ''))
        if why and why.group(1) == 'GeoBlocked':
            raise LoginFailed("the portal blocks sign-ins from this server's location (GeoBlocked)")
        raise LoginFailed('the portal rejected the username or password'
                          + (f' ({why.group(1)})' if why else f' (status {r.status_code})'))
    for attempt in (1, 2):
        left = 30 - (time.time() % 30)
        if left < 4:  # too close to the next code, wait for it
            await asyncio.sleep(left + 1)
        page = await _step(client, cookies, 'GET', verify, referer=BASE + '/login', proxied=proxied)
        fields = _hidden_fields(page.text, ['code']) if page.status_code == 200 else None
        if fields is None:
            raise LoginFailed('the authenticator code page was not available')
        r = await _step(client, cookies, 'POST', verify, referer=verify,
                        fields=fields + [('code', totp_code(totp_secret))], proxied=proxied)
        if _redirect(r) and _has_session(cookies):
            return {k: v for k, v in cookies.items() if _wanted(k)}
        if attempt == 1:
            await asyncio.sleep(31 - (time.time() % 30))  # try the next code
    raise LoginFailed('the portal did not accept the authenticator code')


async def login_any(client, user, password, totp_secret):
    """Direct first. If the portal rejects the password step from this server,
    try once through a proxy: some portals refuse data-centre addresses."""
    try:
        return await login(client, user, password, totp_secret)
    except LoginFailed as first:
        if not any(k in str(first) for k in ('rejected the username or password', 'GeoBlocked')) or not proxy_pool.count():
            raise
        try:
            jar = await login(client, user, password, totp_secret, proxied=True)
        except Exception:
            raise first
        print('[PORTAL] direct sign-in was rejected but it worked through a proxy')
        return jar


def _credentials():
    got = [(os.getenv(k) or '').strip() for k in ('PORTAL_USER', 'PORTAL_PASSWORD', 'PORTAL_TOTP_SECRET')]
    return tuple(got) if all(got) else None


# ---- sign-in on another machine, handed over through the state Gist ----

HANDOFF_FILE = 'portal_session.json'
REFRESH_DIR = os.path.expanduser('~/.portal-refresh')
REFRESH_ENV = os.path.join(REFRESH_DIR, 'login.env')
REFRESH_STATE = os.path.join(REFRESH_DIR, 'state.json')
REFRESH_EVERY = 20 * 3600  # sign in on the Mac this often
PLIST_LABEL = 'com.notices-bot.portal-refresh'


def _handoff_key(totp_secret):
    # both sides know the authenticator key, so it also seals the handed-over session
    return 'portal-handoff|' + re.sub(r'[\s-]', '', totp_secret or '').upper()


def read_handoff(totp_secret):
    """The session another machine signed in and left in the state Gist, or None."""
    token, gist_id = store._gist_config()
    if not token or not gist_id:
        return None
    try:
        r = httpx.get(f'https://api.github.com/gists/{gist_id}', timeout=20, headers={
            'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json'})
        entry = (r.json().get('files') or {}).get(HANDOFF_FILE) if r.status_code == 200 else None
        if not entry:
            return None
        data = json.loads(entry['content'])
        jar = parse_cookies(unseal(data['cookie'], _handoff_key(totp_secret)))
        return {'at': float(data['at']), 'jar': jar} if _has_session(jar) else None
    except Exception:
        return None


RELAY_FILE = 'portal_notifications.json'
RELAY_MAX_AGE = 3 * 3600  # the bot only trusts a list this fresh


def read_relay(max_age=RELAY_MAX_AGE):
    """The notifications your Mac fetched and left in the state Gist, if recent."""
    token, gist_id = store._gist_config()
    if not token or not gist_id:
        return None
    try:
        r = httpx.get(f'https://api.github.com/gists/{gist_id}', timeout=20, headers={
            'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json'})
        entry = (r.json().get('files') or {}).get(RELAY_FILE) if r.status_code == 200 else None
        data = json.loads(entry['content']) if entry else None
        if not data or time.time() - float(data['at']) > max_age or not isinstance(data['items'], list):
            return None
        return data
    except Exception:
        return None


def _load_login_env():
    try:
        with open(REFRESH_ENV, encoding='utf-8') as f:
            lines = f.read().splitlines()
    except OSError:
        return
    for line in lines:
        key, sep, value = line.partition('=')
        if sep and key.strip() and not os.getenv(key.strip()):
            os.environ[key.strip()] = value


def _refresh_state():
    try:
        with open(REFRESH_STATE, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_refresh_state(**changes):
    os.makedirs(REFRESH_DIR, exist_ok=True)
    with open(REFRESH_STATE, 'w', encoding='utf-8') as f:
        json.dump({**_refresh_state(), **changes}, f)


def _find_gist():
    found = (os.getenv('STATE_GIST_ID') or '').strip()
    if found:
        return found
    out = subprocess.run(['gh', 'api', 'gists', '--paginate', '--jq',
                          '.[] | select(.files["bot_state.json"]) | .id'],
                         capture_output=True, text=True, timeout=90)
    ids = out.stdout.split()
    return ids[0] if ids else ''


def _why(e):
    """What went wrong, with the step and status but never a query string or a value."""
    if isinstance(e, LoginFailed):
        return str(e)
    if isinstance(e, httpx.HTTPStatusError):
        return f'HTTP {e.response.status_code} from {urlparse(str(e.request.url)).path}'
    return type(e).__name__


def _gist_write(files):
    """Write {filename: content} into the state Gist with gh. (ok, error text)."""
    ok, err = False, ''
    try:
        gist = _find_gist()
        args = []
        for name, content in files.items():
            args += ['-f', f'files[{name}][content]={content}']
        for attempt in range(4):  # the bot writes to the same Gist too; a clash answers 409
            out = subprocess.run(['gh', 'api', '-X', 'PATCH', f'gists/{gist}', *args],
                                 capture_output=True, text=True, timeout=90)
            ok = bool(gist) and out.returncode == 0
            err = (out.stderr or out.stdout).strip()[:160]
            if ok or '409' not in err:
                break
            time.sleep(3 * (attempt + 1))
    except (OSError, subprocess.SubprocessError) as e:
        err = type(e).__name__
    return ok, err


def _gist_read(name):
    """One file from the state Gist, read with gh (the Mac has no token variable)."""
    try:
        out = subprocess.run(['gh', 'api', f'gists/{_find_gist()}', '--jq', f'.files["{name}"].content'],
                             capture_output=True, text=True, timeout=90)
        return out.stdout if out.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        return ''


def _mac_session(totp_secret):
    try:
        jar = parse_cookies(unseal(json.loads(_gist_read(HANDOFF_FILE))['cookie'], _handoff_key(totp_secret)))
        return jar if _has_session(jar) else None
    except Exception:
        return None


async def relay(creds):
    """Fetch the notifications from here and leave them for the bot, which needs them
    when the portal will not answer its server. False only when the portal says the
    session has ended, so a new sign-in is needed."""
    jar = await asyncio.to_thread(_mac_session, creds[2])
    if not jar:
        print('refresh: could not read the session from the Gist')
        return True  # not a reason to sign in again
    got = {'jar': jar}
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            items = await fetch_notifications(client, got['jar'])
    except SessionExpired:
        return False
    except Exception as e:
        print('refresh: could not fetch the notifications:', _why(e))
        return True  # the portal itself is having trouble: nothing to sign in again for
    ok, err = _gist_write({RELAY_FILE: json.dumps({'at': time.time(), 'items': items})})
    print(f'refresh: left {len(items)} notifications for the bot' if ok else f'refresh: could not write the Gist {err}')
    return True


async def refresh(if_due=False):
    """Sign in from this machine and leave the session for the bot."""
    _load_login_env()
    creds = _credentials()
    if not creds:
        print('refresh: set PORTAL_USER, PORTAL_PASSWORD and PORTAL_TOTP_SECRET (python3 portal.py mac-setup)')
        return False
    state, now = _refresh_state(), time.time()
    if if_due and (now - state.get('ok', 0) < REFRESH_EVERY or now - state.get('fail', 0) < LOGIN_BACKOFF):
        print('refresh: not due yet')
        if await relay(creds):
            return True
        if now - state.get('fail', 0) < LOGIN_BACKOFF:
            return False  # a recent sign-in failed: wait out the backoff
        print('refresh: the session ended early, signing in again')
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            jar = await login(client, *creds, device=state.get('device'))
            items = await fetch_notifications(client, jar)  # proves the session works, and renews it
    except Exception as e:
        _save_refresh_state(fail=now)
        print('refresh: sign-in failed:', _why(e))
        return False
    blob = json.dumps({'at': now, 'cookie': seal(cookie_header(jar), _handoff_key(creds[2]))})
    ok, err = _gist_write({HANDOFF_FILE: blob, RELAY_FILE: json.dumps({'at': now, 'items': items})})
    if not ok:
        _save_refresh_state(fail=now)
        print('refresh: could not write the Gist (is gh signed in?)', err)
        return False
    _save_refresh_state(ok=now, device={k: v for k, v in jar.items() if k.startswith('portal_device')})
    print('refresh: signed in and left the session for the bot')
    return True


def _plist(python, script):
    return {
        'Label': PLIST_LABEL,
        'ProgramArguments': [python, script, 'refresh', '--if-due'],
        'RunAtLoad': True,
        'StartInterval': 3600,  # checks hourly, signs in only when it is due
        'WorkingDirectory': REFRESH_DIR,
        'StandardOutPath': os.path.expanduser('~/Library/Logs/portal-refresh.log'),
        'StandardErrorPath': os.path.expanduser('~/Library/Logs/portal-refresh.log'),
        'EnvironmentVariables': {'PATH': '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin',
                                 'HOME': os.path.expanduser('~')},
    }


def mac_setup():
    import getpass
    import plistlib
    import shutil
    have = _credentials()  # already in this shell: no questions
    if have:
        user, password, key = have
    else:
        user = input('portal username: ').strip()
        password = getpass.getpass('portal password (hidden): ').strip()
        key = getpass.getpass('authenticator key (hidden): ').strip()
    if not (user and password and key):
        print('all three are needed')
        return
    os.makedirs(REFRESH_DIR, exist_ok=True)
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ('portal.py', 'proxy_pool.py', 'store.py'):  # a copy outside ~/Documents, which launchd may not read
        shutil.copy(os.path.join(here, name), os.path.join(REFRESH_DIR, name))
    fd = os.open(REFRESH_ENV, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(f'PORTAL_USER={user}\nPORTAL_PASSWORD={password}\nPORTAL_TOTP_SECRET={key}\n')
    agent = os.path.expanduser(f'~/Library/LaunchAgents/{PLIST_LABEL}.plist')
    os.makedirs(os.path.dirname(agent), exist_ok=True)
    with open(agent, 'wb') as f:
        plistlib.dump(_plist(sys.executable, os.path.join(REFRESH_DIR, 'portal.py')), f)
    domain = f'gui/{os.getuid()}'
    subprocess.run(['launchctl', 'bootout', domain, agent], capture_output=True)
    boot = subprocess.run(['launchctl', 'bootstrap', domain, agent], capture_output=True, text=True)
    print('schedule installed' if boot.returncode == 0 else f'schedule not installed: {boot.stderr.strip()[:160]}')
    os.environ.update(PORTAL_USER=user, PORTAL_PASSWORD=password, PORTAL_TOTP_SECRET=key)
    asyncio.run(refresh())


async def loop(targets, secret):
    """targets: [(name, send)], send(text) -> 'sent' | 'retry' | 'unsure'.

    The first target is the private one and also gets the session warnings.
    Each target keeps its own sent list, so a newly added one gets the whole
    current list without the others receiving it twice."""
    configured = (os.getenv('PORTAL_COOKIE') or '').strip()
    creds = _credentials()
    if not (configured or creds) or not targets:
        print('[PORTAL] off (PORTAL_COOKIE not set)')
        while True:
            await asyncio.sleep(3600)

    fingerprint = hashlib.sha256((configured or 'login:' + creds[0]).encode()).hexdigest()[:16]
    state = store.load_portal_state()
    # a newly pasted PORTAL_COOKIE wins over the renewed one we stored
    stored = unseal(state.get('cookie') or '', secret) if state.get('from') == fingerprint else ''
    jar = parse_cookies(stored or configured)
    if not _has_session(jar) and not creds:
        print('[PORTAL] PORTAL_COOKIE has no session token')
    print(f'[PORTAL] checking every {CHECK_EVERY // 60} min'
          + (', signing in by itself' if creds else ''))
    if creds:
        # only sizes and stray quotes, never the values
        quoted = [n for n, v in zip(('user', 'password', 'key'), creds) if v[:1] in '"\'' or v[-1:] in '"\'']
        print('[PORTAL] sign-in values: ' + ', '.join(
            f'{n} {len(v)} chars #{hashlib.sha256(v.encode()).hexdigest()[:6]}'
            for n, v in zip(('user', 'password', 'key'), creds))
              + (f', quotes around: {", ".join(quoted)}' if quoted else ''))
    warned = False
    login_warned = False
    cred_hash = hashlib.sha256('|'.join(('v2',) + (creds or ())).encode()).hexdigest()[:12]
    # a failed sign-in is not repeated after a restart either, unless the credentials changed
    login_retry_at = float(state.get('login_retry_at') or 0) if state.get('login_creds') == cred_hash else 0.0
    # when this PORTAL_COOKIE was first used, and whether the age warning went out
    fresh = state.get('from') != fingerprint or not state.get('since')
    since = time.time() if fresh else float(state['since'])
    age_warned = False if fresh else bool(state.get('age_warned'))
    # the first start with credentials signs in once right away, to prove it works
    self_login = bool(state.get('self_login'))
    handoff_at = float(state.get('handoff_at') or 0)  # when the last handed-over session was signed in
    handoff_exists = bool(handoff_at)

    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:

        async def adopt(force=False):
            """Take the session your Mac signed in, when it is newer than ours."""
            nonlocal since, age_warned, warned, login_warned, self_login, handoff_at, handoff_exists
            if not creds:
                return False
            got = await asyncio.to_thread(read_handoff, creds[2])
            handoff_exists = handoff_exists or bool(got)
            if not got or got['at'] <= handoff_at:
                return False
            if got['at'] <= since and _has_session(jar) and not force:
                return False  # ours is newer and may still work
            jar.clear()
            jar.update(got['jar'])
            since, age_warned, login_warned, self_login = got['at'], False, False, True
            handoff_at, warned = got['at'], False
            print('[PORTAL] using the session signed in on another machine')
            return True

        async def fetch():
            """The live list; or the one the Mac fetched, if the portal will not talk to this server."""
            try:
                return await fetch_notifications(client, jar)
            except (httpx.HTTPStatusError, httpx.TransportError) as e:
                got = await asyncio.to_thread(read_relay)
                if not got:
                    raise
                mins = int((time.time() - float(got['at'])) // 60)
                print(f'[PORTAL] portal not reachable from here ({type(e).__name__}), '
                      f'using the list your Mac fetched {mins} min ago')
                return got['items']

        async def sign_in():
            """True once a new session has replaced the old one."""
            nonlocal since, age_warned, warned, login_warned, login_retry_at, self_login, state
            if not creds or time.time() < login_retry_at:
                return False
            try:
                new = await login_any(client, *creds)
            except Exception as e:
                login_retry_at = time.time() + LOGIN_BACKOFF
                state = {**state, 'login_retry_at': login_retry_at, 'login_creds': cred_hash}
                store.save_portal_state(state)
                await asyncio.to_thread(store.flush_gist_backup)
                why = str(e) if isinstance(e, LoginFailed) else type(e).__name__
                print(f'[PORTAL] sign-in failed: {why}')
                if not login_warned:
                    login_warned = warned = await targets[0][1](
                        f'Portal automatic sign-in failed: {why}. If the portal only accepts '
                        'logins from your home network, run python3 portal.py mac-setup on '
                        'your Mac. Otherwise paste a fresh PORTAL_COOKIE on Render.') != 'retry'
                return False
            login_retry_at = time.time() + LOGIN_SPACING
            jar.clear()
            jar.update(new)
            since, age_warned, login_warned, self_login = time.time(), False, False, True
            print('[PORTAL] signed in again')
            return True

        fails, down_since, down_told = 0, None, False  # the portal itself not answering

        while True:
            pending, outage = False, False
            try:
                before = cookie_header(jar)
                # nothing saved for a target means everything listed, old ones too
                sent = dict(state.get('sent') or {})
                if 'seen' in state:  # state written before there were several targets
                    sent.setdefault(targets[0][0], state['seen'])
                delivered = 0

                def remember():
                    nonlocal state
                    state = {
                        'from': fingerprint,
                        'cookie': seal(cookie_header(jar), secret),
                        'sent': {k: list(v) for k, v in sent.items()},
                        'since': since,
                        'age_warned': age_warned,
                        'self_login': self_login,
                        'login_retry_at': login_retry_at,
                        'login_creds': cred_hash,
                        'handoff_at': handoff_at,
                    }
                    store.save_portal_state(state)

                if await adopt():
                    remember()
                first = not self_login and not handoff_exists  # prove the login works, unless a Mac does it
                # when a Mac signs in for us, the server never tries: the portal turns its location away
                if creds and (first or (not handoff_exists and time.time() - since >= RELOGIN_AFTER)) and await sign_in():
                    remember()
                try:
                    items = await fetch()
                except SessionExpired:
                    if not (await adopt(force=True) or await sign_in()):
                        raise
                    remember()
                    items = await fetch()
                warned = False
                dropped = [n for n in items if not is_wanted(n)]
                if dropped:
                    # kinds only, never the text: so a new kind that gets blocked is visible
                    kinds = sorted({f"{n.get('source')}/{n.get('category')}" for n in dropped})
                    print(f'[PORTAL] not forwarded: {len(dropped)} ({", ".join(kinds)})')
                items = [n for n in items if is_wanted(n)]

                for name, send in targets:
                    done = list(sent.get(name) or [])
                    for n in reversed(items):  # oldest first
                        nid = str(n.get('id'))
                        if nid in done:
                            continue
                        if await send(format_notification(n)) == 'retry':
                            # rate limited or down: leave the rest, keep their order
                            pending = True
                            break
                        done = (done + [nid])[-SEEN_MAX:]
                        delivered += 1
                        sent[name] = done
                        print(f'[PORTAL] {name.split(":")[0]}: sent {nid}')
                        remember()
                        # upload now: a redeploy inside the debounce window would resend
                        await asyncio.to_thread(store.flush_gist_backup)
                        await asyncio.sleep(2)  # stay under the rate limits
                    sent[name] = done
                if (cookie_header(jar) != before or sent != state.get('sent')
                        or state.get('from') != fingerprint or 'since' not in state):
                    remember()
                print(f'[PORTAL] checked: {len(items)} notifications, {delivered} sent'
                      + (', retrying soon' if pending else ''))
                if down_told and targets[0][0] == 'telegram':
                    mins = int((time.time() - down_since) // 60)
                    await targets[0][1](f'Portal is back after {mins} min. Checked {len(items)} '
                                        f'notifications, {delivered} new sent.')
                fails, down_since, down_told = 0, None, False
                if (not creds or handoff_exists) and not age_warned and time.time() - since >= WARN_AFTER:
                    hours = int((time.time() - since) // 3600)
                    text = (f'Portal session is {hours} hours old and your Mac has not refreshed it. '
                            'Forwarding stops at about 72 hours. Wake the Mac. If the sign-in job is not '
                            'running, load it with: launchctl bootstrap gui/$(id -u) '
                            '~/Library/LaunchAgents/com.notices-bot.portal-refresh.plist'
                            if handoff_exists else
                            f'Portal session is {hours} hours old. Sessions have stopped working '
                            'after about 3 days, so sign in to the portal again and update '
                            'PORTAL_COOKIE on Render soon.')
                    if await targets[0][1](text) != 'retry':
                        age_warned = True
                        remember()
                        print('[PORTAL] sent the session age warning')
            except SessionExpired:
                print('[PORTAL] session expired')
                if not warned:
                    warned = await targets[0][1](
                        'Portal session expired. Sign in to the portal again and '
                        'update PORTAL_COOKIE on Render.') != 'retry'
            except Exception as e:
                print(f'[PORTAL] error: {type(e).__name__}: {str(e)[:200]}')
                if not (isinstance(e, httpx.TransportError) or (
                        isinstance(e, httpx.HTTPStatusError) and e.response.status_code >= 500)):
                    pending = True  # something else went wrong: look again in 10 minutes
                else:
                    fails += 1
                    outage = fails <= OUTAGE_RETRIES
                    down_since = down_since or time.time()
                    if fails >= DOWN_AFTER and not down_told and targets[0][0] == 'telegram':
                        why = (f'HTTP {e.response.status_code}' if isinstance(e, httpx.HTTPStatusError)
                               else type(e).__name__)
                        mins = int((time.time() - down_since) // 60)
                        down_told = await targets[0][1](
                            f'Portal has not answered for {mins} min ({why}). Nothing is lost: I check '
                            f'every minute for {OUTAGE_RETRIES} minutes, then hourly, and send anything '
                            'new once it is back.') != 'retry'
            if fails == OUTAGE_RETRIES + 1:
                print(f'[PORTAL] still down after {OUTAGE_RETRIES} retries, back to checking every {CHECK_EVERY // 60} min')
            await asyncio.sleep(RETRY_EVERY if pending else OUTAGE_RETRY if outage else CHECK_EVERY)


# ---- command line helpers ----

def cookie_from_har(path):
    with open(path, encoding='utf-8') as f:
        entries = json.load(f)['log']['entries']
    jar = {}
    for e in entries:
        if not e['request']['url'].startswith(BASE + '/'):
            continue
        for c in e['request'].get('cookies', []):
            if c['name'] in KEEP_COOKIES or c['name'].startswith(SESSION + '.'):
                jar[c['name']] = c['value']
        for h in e['response']['headers']:
            if h['name'].lower() != 'set-cookie':
                continue
            for line in h['value'].split('\n'):
                name, sep, value = line.split(';', 1)[0].partition('=')
                if sep and value and (name in KEEP_COOKIES or name.startswith(SESSION + '.')):
                    jar[name] = value
    return cookie_header(jar)


def _shape(v):
    """Describe a value without revealing it."""
    if isinstance(v, dict):
        return {k: _shape(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_shape(x) for x in v[:5]]
    return f'<{type(v).__name__} {len(str(v))}>'


def _scrub(text, limit=240):
    text = re.sub(r'[A-Za-z0-9_\-\.%+/=]{16,}', '<long>', text)
    return text[:limit].replace('\n', ' ')


def outline_from_har(path):
    """The steps of a sign-in with every value hidden: only methods, paths,
    field names, statuses and cookie names, so it is safe to share."""
    with open(path, encoding='utf-8') as f:
        entries = json.load(f)['log']['entries']
    out = []
    for e in entries:
        req, res = e['request'], e['response']
        url = req['url']
        if not url.startswith(BASE) or '/_next/static/' in url or '/_next/image' in url:
            continue
        path_only = url[len(BASE):].split('?')[0]
        if re.search(r'\.(png|jpg|jpeg|svg|ico|css|woff2?|js|webp)$', path_only):
            continue
        qs = [q['name'] for q in req.get('queryString', [])]
        line = [f"{req['method']} {path_only}" + (f" ?{','.join(qs)}" if qs else '') + f" -> {res['status']}"]
        names = {h['name'].lower() for h in req['headers']}
        for h in req['headers']:
            if h['name'].lower() in ('next-action', 'next-router-state-tree'):
                line.append(f"  header {h['name'].lower()} present")
        post = req.get('postData') or {}
        if post:
            line.append(f"  body type: {post.get('mimeType', '')}")
            if post.get('params'):
                for prm in post['params']:
                    n = prm['name']
                    line.append(f"  field {n if n.startswith('$ACTION') else n}"
                                f" = {'<' + str(len(prm.get('value') or '')) + ' chars>'}")
            elif post.get('text'):
                try:
                    line.append(f"  json shape: {json.dumps(_shape(json.loads(post['text'])))}")
                except ValueError:
                    line.append(f"  text: {len(post['text'])} chars")
        loc = next((h['value'] for h in res['headers'] if h['name'].lower() == 'location'), '')
        if loc:
            line.append(f"  redirect to: {loc.split('?')[0].replace(BASE, '')}")
        sc = [h['value'].split('=')[0] for h in res['headers'] if h['name'].lower() == 'set-cookie']
        if sc:
            line.append(f"  sets cookies: {', '.join(sorted(set(sc)))}")
        body = (res.get('content') or {}).get('text') or ''
        if body and 'json' in (res['content'].get('mimeType') or ''):
            try:
                line.append(f"  reply shape: {json.dumps(_shape(json.loads(body)))[:300]}")
            except ValueError:
                pass
        elif body and 'x-component' in (res['content'].get('mimeType') or ''):
            line.append(f"  flight: {_scrub(body)}")
        out.append('\n'.join(line))
    return '\n'.join(out)


async def _login_test():
    creds = _credentials()
    if not creds:
        print('set PORTAL_USER, PORTAL_PASSWORD and PORTAL_TOTP_SECRET first')
        return
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        try:
            jar = await login(client, *creds)
            items = await fetch_notifications(client, jar)
        except (LoginFailed, SessionExpired) as e:
            print('sign-in failed:', e or 'the new session was not accepted')
            return
    print(f'signed in by itself, {len(items)} notifications listed, nothing sent')


async def _check():
    jar = parse_cookies(os.getenv('PORTAL_COOKIE') or '')
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        try:
            items = await fetch_notifications(client, jar)
        except SessionExpired:
            print('session expired or cookie incomplete')
            return
    print(f'{len(items)} notifications, nothing sent:')
    for n in items:
        print('-', n.get('id'), n.get('title'))


if __name__ == '__main__':
    if sys.argv[1:2] == ['cookie'] and len(sys.argv) == 3:
        sys.stdout.write(cookie_from_har(sys.argv[2]))
    elif sys.argv[1:2] == ['outline'] and len(sys.argv) == 3:
        print(outline_from_har(sys.argv[2]))
    elif sys.argv[1:2] == ['refresh']:
        sys.exit(0 if asyncio.run(refresh('--if-due' in sys.argv)) else 1)
    elif sys.argv[1:2] == ['mac-setup']:
        mac_setup()
    elif sys.argv[1:2] == ['totp']:
        print(totp_code(os.getenv('PORTAL_TOTP_SECRET')))
    elif sys.argv[1:2] == ['login']:
        asyncio.run(_login_test())
    elif sys.argv[1:2] == ['check']:
        asyncio.run(_check())
    else:
        print(__doc__)
