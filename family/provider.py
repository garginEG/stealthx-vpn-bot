"""Private family access via the MHSanaei/3x-ui v3.11.0 clients API.

PanelConfig(base_url, token, inbound_ids): HTTPS *scoped gateway* base (with
optional base path, no /panel/api), a distinct operator-issued scoped bearer,
and existing dedicated VLESS inbound IDs: two on RU, one on PL. Preconfigure
host rules producing exactly one share link per inbound. Use independent local
(non-managed-node) inbounds. No configuration edits, new routes or transit keys.

Native v3.11.0 monitor/node-sync/node-admin tokens do NOT span all required
client endpoints. DO NOT use an administrator panel token in this process.
An operator-managed gateway must authenticate this token, validate paths AND
client/inbound ownership and bodies, and restrict it to the operations below.
No sign-in or scope escalation fallback exists. An opaque bearer cannot attest
its own scope. Pin the upstream version when configuring the gateway. Sources:
https://github.com/MHSanaei/3x-ui/blob/v3.11.0/internal/web/controller/client.go
https://github.com/MHSanaei/3x-ui/blob/v3.11.0/internal/web/controller/api.go

subscription_url_template: public, verified TLS URL ending in '/{sub_id}',
with one literal placeholder and no query. subscription_hosts, pl_node_hosts:
explicit trusted hostnames, no suffix matching. Public subscription endpoint
must return a plain or Base64 newline-separated URI list to the bot's GET.
No Authorization header is sent to that endpoint. identity_secret: persistent
random secret of >=32 bytes, shared with the restricted gateway and held
outside source; changing it loses lookup of existing users. The gateway must
independently verify derived UUID/subId against the opaque email and role. user_ref is a stable per-grant reference: when issuing after
revocation, use a NEW generation/reference so copied old keys stay revoked.
One owner worker per grant across processes; application must persist pending
work and retry revocation across downtime. Readback proves panel state, not a
live device traffic test. Never log request bodies, response bodies or URLs.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit

import aiohttp


class ProviderError(RuntimeError):
    """Intentionally safe for diagnostics; never includes a URL or credentials."""


class _Temporary(ProviderError):
    pass


class _Missing(ProviderError):
    pass


def _url(url: str):
    try:
        p = urlsplit(url)
        if (p.scheme != 'https' or not p.hostname or p.username is not None or p.password is not None
                or p.query or p.fragment or '?' in url or '#' in url or '\\' in url or '%' in url
                or any(c.isspace() or ord(c) < 33 or ord(c) > 126 for c in url)
                or any(s in ('.', '..') for s in p.path.split('/')) or '//' in p.path
                or p.port == 0):
            raise ValueError
        return p
    except (TypeError, ValueError, UnicodeError):
        raise ValueError('invalid HTTPS endpoint') from None


@dataclass(frozen=True, repr=False)
class PanelConfig:
    base_url: str = field(repr=False)
    token: str = field(repr=False)
    inbound_ids: tuple[int, ...]

    def __post_init__(self):
        p = _url(self.base_url)
        if ('/panel/api' in p.path or '{' in self.base_url or '}' in self.base_url
                or not isinstance(self.token, str) or not re.fullmatch(r'[!-~]+', self.token)
                or not self.inbound_ids or any(type(i) is not int or i <= 0 for i in self.inbound_ids)
                or len(set(self.inbound_ids)) != len(self.inbound_ids)):
            raise ValueError('invalid scoped panel configuration')
        object.__setattr__(self, 'inbound_ids', tuple(self.inbound_ids))
        object.__setattr__(self, 'base_url', self.base_url.rstrip('/'))


def _hosts(values):
    if isinstance(values, str) or not values:
        raise ValueError('explicit host allowlist required')
    result = set()
    for value in values:
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*', value) or '..' in value:
            raise ValueError('invalid host allowlist')
        result.add(value.lower())
    return frozenset(result)


_EMAIL = r'sx_[0-9a-f]{32}'
_ROUTES = {
    'GET': re.compile(r'(?:get|links)/' + _EMAIL),
    'POST': re.compile(r'(?:add|update/' + _EMAIL + '|' + _EMAIL + '/externalLinks)'),
}


class FamilyProvider:
    def __init__(self, ru: PanelConfig, pl: PanelConfig, *, subscription_url_template: str,
                 subscription_hosts: tuple[str, ...], pl_node_hosts: tuple[str, ...], identity_secret: str):
        self.ru, self.pl = ru, pl
        self._hosts = _hosts(subscription_hosts)
        self._pl_hosts = _hosts(pl_node_hosts)
        if (ru.base_url == pl.base_url or ru.token == pl.token or len(ru.inbound_ids) != 2 or len(pl.inbound_ids) != 1
                or not subscription_url_template.endswith('/{sub_id}') or subscription_url_template.count('{') != 1
                or subscription_url_template.count('}') != 1 or not isinstance(identity_secret, str)
                or len(identity_secret.encode()) < 32 or _url(subscription_url_template).hostname not in self._hosts):
            raise ValueError('invalid family provisioning configuration')
        self._template = subscription_url_template
        self._key = identity_secret.encode()
        self._session = None
        self._locks = tuple(asyncio.Lock() for _ in range(64))

    async def close(self):
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _identity(self, role, ref):
        if not isinstance(ref, str) or not 1 <= len(ref) <= 256:
            raise ValueError('invalid grant reference')
        def derive(label, subject):
            return hmac.digest(self._key, ('family-v1\0' + role + '\0' + label + '\0' + subject).encode(), 'sha256')
        # Gateway can independently authenticate credentials using the shared
        # identity secret and opaque email; it does not receive grant references.
        email = 'sx_' + derive('lookup', ref)[:16].hex()
        return {'email': email, 'id': str(uuid.UUID(bytes=derive('vless', email)[:16], version=4)),
                'subId': derive('sub', email).hex(), 'comment': 'stealthx-family-v1'}

    async def _http(self, method, url, token=None, body=None):
        if self._session is None:
            self._session = aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                                                  timeout=aiohttp.ClientTimeout(total=10))
        headers = {'Authorization': 'Bearer ' + token} if token is not None else {'Cache-Control': 'no-cache'}
        try:
            async with self._session.request(method, url, headers=headers, json=body, allow_redirects=False) as response:
                if response.status >= 500 or response.status in (408, 429):
                    raise _Temporary('endpoint temporarily unavailable')
                if response.status != 200:
                    raise ProviderError('endpoint refused request; verify restricted gateway and exact paths')
                data = bytearray()
                async for part in response.content.iter_chunked(8192):
                    data.extend(part)
                    if len(data) > 65536:
                        raise ProviderError('oversized endpoint response')
                return bytes(data)
        except (aiohttp.ClientError, TimeoutError, OSError):
            raise _Temporary('endpoint transport failed') from None

    async def _api(self, panel, method, path, body=None):
        if panel not in (self.ru, self.pl) or not _ROUTES[method].fullmatch(path):
            raise ProviderError('disallowed panel operation')
        for attempt in range(2):
            try:
                raw = await self._http(method, panel.base_url + '/panel/api/clients/' + path, panel.token, body)
                break
            except _Temporary:
                if method != 'GET' or attempt:
                    raise
                await asyncio.sleep(.1)
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ProviderError('unexpected panel response') from None
        if not isinstance(result, dict) or type(result.get('success')) is not bool:
            raise ProviderError('unsupported panel response')
        if not result['success']:
            if method == 'GET' and path.startswith('get/') and str(result.get('msg', '')).endswith('(record not found)'):
                raise _Missing('managed client not found')
            raise ProviderError('panel rejected client operation')
        if 'obj' not in result:
            raise ProviderError('unsupported panel envelope')
        obj = result['obj']
        if isinstance(obj, dict) and obj.get('nodePending'):
            raise ProviderError('server application pending; reconcile both panels')
        return obj

    async def _get(self, panel, ident):
        try:
            obj = await self._api(panel, 'GET', 'get/' + ident['email'])
        except _Missing:
            return None
        if not isinstance(obj, dict) or not isinstance(obj.get('client'), dict):
            raise ProviderError('invalid client response')
        client, ids = obj['client'], obj.get('inboundIds')
        if (client.get('email') != ident['email'] or client.get('uuid') != ident['id']
                or client.get('subId') != ident['subId'] or client.get('comment') != ident['comment']
                or type(client.get('enable')) is not bool or type(client.get('expiryTime')) is not int
                or not isinstance(ids, list) or any(type(x) is not int for x in ids)
                or not set(ids).issubset(panel.inbound_ids) or len(set(ids)) != len(ids)
                or not isinstance(obj.get('externalLinks'), list)):
            raise ProviderError('client ownership or API contract mismatch; not modifying it')
        return obj

    async def _ensure(self, panel, ident, end):
        obj = await self._get(panel, ident)
        if obj is None:
            for attempt in range(2):
                try:
                    await self._api(panel, 'POST', 'add', {'client': {**ident, 'enable': False, 'expiryTime': end}, 'inboundIds': list(panel.inbound_ids)})
                except _Temporary:
                    # Ambiguous write. Never replay until the exact managed identity is checked.
                    pass
                obj = await self._get(panel, ident)
                if obj is not None:
                    break
                if not attempt:
                    await asyncio.sleep(.1)
        if obj is None or set(obj['inboundIds']) != set(panel.inbound_ids):
            raise ProviderError('client attachment incomplete; reconcile configured inbounds')
        return obj

    async def _set(self, panel, ident, enabled, end):
        # Only bot-owned identities with no manual policies. Preserve legitimate
        # per-inbound flow and user limits; never echo database PK as VLESS id.
        obj = await self._get(panel, ident)
        if obj is None:
            raise ProviderError('managed client disappeared')
        current = obj['client']
        payload = {k: current[k] for k in ('flow', 'security', 'limitIp', 'limitHwid', 'totalGB', 'group',
                                              'clientHostRuleIds', 'trafficReset', 'trafficResetDay') if k in current}
        payload.update(ident, enable=enabled, expiryTime=end)
        for attempt in range(2):
            try:
                await self._api(panel, 'POST', 'update/' + ident['email'], payload)
                break
            except _Temporary:
                if attempt:
                    raise
                await self._get(panel, ident)  # reconcile identity before a repeat of the same update
        obj = await self._get(panel, ident)
        if (obj is None or obj['client']['enable'] is not enabled or obj['client']['expiryTime'] != end
                or (enabled and set(obj['inboundIds']) != set(panel.inbound_ids))):
            raise ProviderError('client state not confirmed')

    async def _external(self, ident, rows):
        path = ident['email'] + '/externalLinks'
        for attempt in range(2):
            try:
                await self._api(self.ru, 'POST', path, {'externalLinks': rows})
                break
            except _Temporary:
                if attempt:
                    raise
                await self._get(self.ru, ident)
        obj = await self._get(self.ru, ident)
        if obj is None:
            raise ProviderError('managed client disappeared')
        keys = ('kind', 'value', 'enable', 'expiryTime', 'remark')
        actual = obj['externalLinks']
        if len(actual) != len(rows) or any(not isinstance(a, dict) or any(a.get(k) != b[k] for k in keys) for a,b in zip(actual, rows)):
            raise ProviderError('external link state not confirmed')

    def _link(self, value, ident, is_pl):
        try:
            if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 32 for c in value):
                raise ValueError
            p = urlsplit(value)
            if (p.scheme != 'vless' or p.username != ident['id'] or p.password is not None or not p.hostname
                    or p.port is None or (is_pl and p.hostname not in self._pl_hosts)):
                raise ValueError
            return value.split('#', 1)[0]
        except (TypeError, ValueError):
            raise ProviderError('unexpected node endpoint or credential') from None

    async def _links(self, panel, ident):
        values = await self._api(panel, 'GET', 'links/' + ident['email'])
        if not isinstance(values, list) or len(values) != len(panel.inbound_ids):
            raise ProviderError('unexpected number of generated node links')
        links = [self._link(v, ident, panel is self.pl) for v in values]
        if len(set(links)) != len(links):
            raise ProviderError('duplicate generated node links')
        return values

    async def _public(self, url, expected):
        if _url(url).hostname not in self._hosts:
            raise ProviderError('untrusted subscription host')
        data = (await self._http('GET', url)).strip()
        if not data.startswith(b'vless://'):
            try:
                data = base64.b64decode(b''.join(data.split()), validate=True)
            except (ValueError, binascii.Error):
                raise ProviderError('unsupported public subscription format') from None
        try:
            links = data.decode('utf-8').splitlines()
        except UnicodeError:
            raise ProviderError('invalid public subscription encoding') from None
        # Names may be decorated by a panel template. Compare the full connection
        # URIs (except fragments); no unknown fourth node/credential may escape.
        if Counter(v.split('#', 1)[0] for v in links) != Counter(v.split('#', 1)[0] for v in expected):
            raise ProviderError('public subscription does not match the three personal nodes')

    async def issue(self, user_ref: str, expires_at: datetime) -> str:
        if (not isinstance(expires_at, datetime) or expires_at.utcoffset() is None
                or expires_at <= datetime.now(timezone.utc)):
            raise ValueError('future timezone-aware expiry required')
        end = int(expires_at.timestamp() * 1000)
        r, p = self._identity('ru', user_ref), self._identity('pl', user_ref)
        async with self._locks[int(r['email'][-2:], 16) % len(self._locks)]:
            try:
                await self._ensure(self.ru, r, end)
                obj = await self._ensure(self.pl, p, end)
                if obj['externalLinks']:
                    raise ProviderError('unexpected extra links on direct client')
                await self._set(self.pl, p, True, end)
                pl_link, = await self._links(self.pl, p)
                await self._external(r, [{'kind': 'link', 'value': pl_link, 'enable': True, 'remark': '🇵🇱 Польша', 'expiryTime': end}])
                await self._set(self.ru, r, True, end)
                ru_links = await self._links(self.ru, r)
                url = self._template.format(sub_id=r['subId'])
                await self._public(url, [*ru_links, pl_link])
                return url
            except (Exception, asyncio.CancelledError) as original:
                try:
                    await self._revoke(r, p)
                except Exception:
                    raise ProviderError('issuance stopped; revocation unconfirmed; retry both panels') from None
                if isinstance(original, asyncio.CancelledError):
                    raise
                raise ProviderError('issuance stopped; no access returned; managed clients disabled or absent') from None

    async def _revoke(self, r, p):
        async def disable(panel, ident):
            obj = await self._get(panel, ident)
            if obj is not None:
                await self._set(panel, ident, False, obj['client']['expiryTime'])
                if panel is self.ru:
                    await self._external(ident, [])
        results = await asyncio.gather(disable(self.ru, r), disable(self.pl, p), return_exceptions=True)
        if any(isinstance(i, BaseException) for i in results):
            raise ProviderError('revocation incomplete; retry both panels')

    async def revoke(self, user_ref: str) -> None:
        r, p = self._identity('ru', user_ref), self._identity('pl', user_ref)
        async with self._locks[int(r['email'][-2:], 16) % len(self._locks)]:
            await self._revoke(r, p)
