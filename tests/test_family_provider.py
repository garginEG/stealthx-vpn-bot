"""Offline contract tests. Fake gateway mimics v3.11.0 tagged client controller."""
import asyncio
import base64
import copy
import json
import hmac
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from family.provider import FamilyProvider, PanelConfig, ProviderError, _Temporary


class Panels:
    def __init__(self):
        self.rows = {'ru': {}, 'pl': {}}
        self.calls = []
        self.drop_add = False
        self.partial = False
        self.inject_link = False
        self.pending_role = None
        self.public_unexpected = False
        self.notfound_envelope = None
        self.version_mismatch = False
        self.drop_public = False

    @staticmethod
    def reply(obj=None, ok=True, msg=''):
        return json.dumps({'success': ok, 'obj': obj, 'msg': msg}).encode()

    def links(self, role, row):
        return [f"vless://{row['client']['uuid']}@{role}.test.invalid:{443+i}?type=tcp#demo" for i in row['inboundIds']]

    async def http(self, method, url, token=None, body=None):
        self.calls.append((method, url, token))
        if 'subscription.test.invalid' in url:
            assert method == 'GET' and token is None and body is None
            sub = url.rsplit('/',1)[1]
            row = next(r for r in self.rows['ru'].values() if r['client']['subId'] == sub)
            if self.drop_public:
                raise _Temporary('fake outage')
            lines = self.links('ru', row) + [l['value'] for l in row['externalLinks']]
            if self.public_unexpected:
                lines.append('vless://unwanted@wrong.invalid:444#wrong')
            return base64.b64encode('\n'.join(reversed(lines)).encode())
        hostname = urlsplit(url).hostname
        role = {'ru-gateway.test.invalid':'ru', 'pl-gateway.test.invalid':'pl'}[hostname]
        assert token == role + '-test-gateway-secret'
        path = url.split('/gateway/panel/api/clients/')[1]
        rows = self.rows[role]
        if self.version_mismatch:
            return b'{"success":true,"data":[]}'
        if path.startswith('get/'):
            row = rows.get(path.split('/')[1]);
            if row is None:
                return self.notfound_envelope or self.reply(None, False, 'Failed (record not found)')
            return self.reply(row)
        if path == 'add':
            user = dict(body['client']); email = user['email']; assert not user['enable']
            assert email not in rows, 'duplicate write'
            user['uuid'] = user.pop('id'); user['id'] = len(rows)+1
            inbound_ids = body['inboundIds']
            if self.partial and role == 'ru':
                inbound_ids = inbound_ids[:1]
            rows[email] = {'client':user,'inboundIds':inbound_ids,'externalLinks':[]}
            if self.drop_add:
                self.drop_add = False
                raise _Temporary('lost ack')
            return self.reply()
        if path.startswith('update/'):
            email = path.split('/')[1]
            if self.pending_role == role:
                return self.reply({'nodePending':True})
            assert body['id'] == rows[email]['client']['uuid']
            rows[email]['client'].update({k:v for k,v in body.items() if k != 'id'})
            return self.reply()
        if path.endswith('/externalLinks'):
            rows[path.split('/')[0]]['externalLinks']=copy.deepcopy(body['externalLinks'])
            return self.reply()
        if path.startswith('links/'):
            links = self.links(role, rows[path.split('/')[1]])
            if self.inject_link and role == 'pl':
                links = ['vless://wrong@pl.test.invalid:443#unknown']
            return self.reply(links)
        raise AssertionError('unexpected API route')


class ProviderTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ru = PanelConfig('https://ru-gateway.test.invalid/gateway', 'ru-test-gateway-secret', (1, 2))
        self.pl = PanelConfig('https://pl-gateway.test.invalid/gateway', 'pl-test-gateway-secret', (3,))
        self.kw = dict(subscription_url_template='https://subscription.test.invalid/family/{sub_id}',
                       subscription_hosts=('subscription.test.invalid',), pl_node_hosts=('pl.test.invalid',),
                       identity_secret='independent-test-secret-not-for-production')
        self.provider = FamilyProvider(self.ru, self.pl, **self.kw)
        self.end = datetime.now(timezone.utc) + timedelta(days=14)
        self.panels = Panels()
        self.provider._http = self.panels.http

    async def asyncTearDown(self):
        await self.provider.close()

    async def test_gateway_derives_credentials_from_opaque_email(self):
        secret = self.kw['identity_secret'].encode()
        for role in ('ru', 'pl'):
            ref = 'grant-test'
            ident = self.provider._identity(role, ref)
            email = 'sx_' + hmac.digest(secret, f'family-v1\0{role}\0lookup\0{ref}'.encode(), 'sha256')[:16].hex()
            self.assertEqual(email, ident['email'])
            value = hmac.digest(secret, f'family-v1\0{role}\0vless\0{email}'.encode(), 'sha256')
            self.assertEqual(str(uuid.UUID(bytes=value[:16], version=4)), ident['id'])
            self.assertEqual(hmac.digest(secret, f'family-v1\0{role}\0sub\0{email}'.encode(), 'sha256').hex(), ident['subId'])

    async def test_isolation_and_only_three_public_nodes(self):
        a, b = await asyncio.gather(self.provider.issue('grant-a',self.end), self.provider.issue('grant-b',self.end))
        self.assertNotEqual(a,b)
        keys = [r['client']['uuid'] for group in self.panels.rows.values() for r in group.values()]
        self.assertEqual(len(set(keys)), 4)
        for ref in ('grant-a','grant-b'):
            r,p = (self.provider._identity(role,ref) for role in ('ru','pl'))
            ext, = self.panels.rows['ru'][r['email']]['externalLinks']
            self.assertEqual(urlsplit(ext['value']).username,p['id'])
            self.assertEqual(ext['expiryTime'],int(self.end.timestamp()*1000))
        self.assertTrue(all(call[2] is None for call in self.panels.calls if 'subscription.test.invalid' in call[1]))
        self.assertTrue(all('grant-' not in url for _,url,_ in self.panels.calls))

    async def test_idempotent_after_lost_create_ack_and_concurrent_retries(self):
        self.panels.drop_add = True
        a,b = await asyncio.gather(*(self.provider.issue('same',self.end) for _ in range(2)))
        self.assertEqual(a,b)
        self.assertEqual(sum(url.endswith('/add') for _, url,_ in self.panels.calls),2)
        later = self.end + timedelta(hours=5)
        self.assertEqual(a,await self.provider.issue('same',later))
        self.assertTrue(all(r['client']['expiryTime']==int(later.timestamp()*1000) for g in self.panels.rows.values() for r in g.values()))

    async def test_revoke_cached_direct_and_cascade_leave_other_family_member(self):
        for ref in ('old','untouched'):
            await self.provider.issue(ref,self.end)
        await self.provider.revoke('old'); await self.provider.revoke('old'); await self.provider.revoke('not-created')
        for role in ('ru','pl'):
            old = self.panels.rows[role][self.provider._identity(role,'old')['email']]
            other = self.panels.rows[role][self.provider._identity(role,'untouched')['email']]
            self.assertFalse(old['client']['enable']); self.assertEqual(old['externalLinks'],[])
            self.assertTrue(other['client']['enable'])
        self.assertNotEqual(self.provider._identity('ru','old'),self.provider._identity('ru','new-generation'))

    async def test_failure_after_enabling_both_rolls_back(self):
        self.panels.public_unexpected = True
        with self.assertRaisesRegex(ProviderError,'disabled or absent'):
            await self.provider.issue('a',self.end)
        self.assertTrue(all(not r['client']['enable'] and not r['externalLinks'] for g in self.panels.rows.values() for r in g.values()))

    async def test_reject_incomplete_inbound_attachments(self):
        self.panels.partial = True
        with self.assertRaises(ProviderError):
            await self.provider.issue('a',self.end)
        self.assertFalse(next(iter(self.panels.rows['ru'].values()))['client']['enable'])
        self.assertEqual(self.panels.rows['pl'],{})

    async def test_reject_missing_scope_and_unsupported_version_before_any_write(self):
        for variant in ('wrong-scope','wrong-shape'):
            self.panels.notfound_envelope = self.panels.reply(None,False,'permission denied') if variant=='wrong-scope' else None
            self.panels.version_mismatch = variant=='wrong-shape'
            with self.assertRaises(ProviderError):
                await self.provider.issue('a',self.end)
            self.assertFalse(any(m=='POST' for m,_,_ in self.panels.calls))

    async def test_collision_never_adopt_or_edit(self):
        identity = self.provider._identity('ru','a')
        self.panels.rows['ru'][identity['email']] = {'client':{'email':identity['email'],'uuid':'foreign','subId':'other','enable':True},'inboundIds':[1],'externalLinks':[]}
        with self.assertRaises(ProviderError):
            await self.provider.issue('a',self.end)
        self.assertFalse(any(m=='POST' for m,_,_ in self.panels.calls))
        self.assertTrue(self.panels.rows['ru'][identity['email']]['client']['enable'])

    async def test_pending_revoke_still_revokes_other_panel(self):
        await self.provider.issue('a',self.end)
        self.panels.pending_role = 'ru'
        with self.assertRaisesRegex(ProviderError,'revocation incomplete'):
            await self.provider.revoke('a')
        self.assertFalse(next(iter(self.panels.rows['pl'].values()))['client']['enable'])
        self.panels.pending_role = None
        await self.provider.revoke('a')

    async def test_bad_polish_link_rejected_without_leak(self):
        self.panels.inject_link = True
        with self.assertRaises(ProviderError) as ctx:
            await self.provider.issue('a',self.end)
        self.assertNotIn('wrong',str(ctx.exception)); self.assertNotIn('vless://',str(ctx.exception))
        self.assertFalse(next(iter(self.panels.rows['pl'].values()))['client']['enable'])

    async def test_config_pinning_and_expiry(self):
        for url in ('http://bad.invalid','https://bad.invalid/%2f','https://evil@bad.invalid','https://a.invalid/base/../other'):
            with self.assertRaises(ValueError):
                PanelConfig(url,'test',(1,))
        for template in ('https://untrusted.invalid/{sub_id}', 'http://subscription.test.invalid/{sub_id}', 'https://subscription.test.invalid/{sub_id}?k=x'):
            with self.assertRaises(ValueError):
                FamilyProvider(self.ru,self.pl,**{**self.kw,'subscription_url_template':template})
        for bad in (datetime.now(), datetime.now(timezone.utc)-timedelta(days=1)):
            with self.assertRaises(ValueError):
                await self.provider.issue('a',bad)
        self.assertNotIn(self.ru.token,repr(self.ru)); self.assertNotIn(self.ru.base_url,repr(self.ru))

    async def test_transport_refuses_redirects_and_never_uses_environment_proxy(self):
        class Response:
            status=302
            async def __aenter__(self): return self
            async def __aexit__(self,*args): pass
        class Session:
            def __init__(s,**kw): self.assertIs(kw['trust_env'],False)
            def request(s,method,url,**kw):
                self.assertIs(kw['allow_redirects'],False)
                self.assertNotIn('Authorization',kw['headers'])
                return Response()
            async def close(s): pass
        with patch('family.provider.aiohttp.ClientSession',Session):
            del self.provider._http
            with self.assertRaises(ProviderError):
                await self.provider._http('GET','https://subscription.test.invalid/demo')
