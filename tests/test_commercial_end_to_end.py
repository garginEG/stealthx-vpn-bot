"""Release gates for V3 -> V4 with disposable databases. No token, socket, or live user needed."""
from __future__ import annotations

import asyncio
import json
import socket
import time
from itertools import count
from urllib.parse import urlsplit

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import Message, Update, User

from commercial.bot import dispatcher
from commercial.core import CommercialCore, CommercialSettings
from family.bot import Access, Settings
from family.gateway import Gateway, Panel
from family.provider import FamilyProvider, PanelConfig
from test_family_gateway import Native  # Fake, in-memory 3x-ui actions.

DAY = 86400
ADMIN, MEMBER, FRIEND, STRANGER = 1101, 1202, 1303, 1404
SYNTHETIC_PROOF = 'fake-proof-for-unit-tests'


@pytest.fixture(autouse=True)
def refuse_network(monkeypatch):
    def offline(*_args, **_kwargs):
        pytest.fail('A release test attempted network I/O')
    # Windows asyncio implements socketpair with a local TCP connection.
    original = socket.socket.connect
    def connect(sock, address):
        if isinstance(address,tuple) and address[0] in ('127.0.0.1','::1'):
            return original(sock,address)
        offline()
    monkeypatch.setattr(socket.socket, 'connect', connect)
    monkeypatch.setattr(socket.socket, 'connect_ex', offline)
    monkeypatch.setattr(socket, 'getaddrinfo', offline)


class Stack:
    """Full real bot-provider/gateway agreement with a synthetic panel transport."""
    def __init__(self, path, *, cap=90):
        self.native = Native()
        panels = {k: Panel('https://' + k + '.example', k + 'a' * 32, k + 'b' * 32, ids)
                  for k, ids in [('ru', (5, 6)), ('pl', (7,))]}
        signature = 'synthetic-e2e-identity-key-only-' * 2
        self.gateway = Gateway(panels, {'pl.example'}, str(path / 'gateway.db'),
                               identity_secret=signature, max_days=cap, max_clients=4,
                               upstream=self.native)
        self.provider = FamilyProvider(
            *[PanelConfig('https://gw.example/' + k, p.scoped, p.ids) for k, p in panels.items()],
            subscription_url_template='https://sub.example/s/{sub_id}',
            subscription_hosts=('sub.example',), pl_node_hosts=('pl.example',),
            identity_secret=signature)
        self.provider._http = self.http

    async def http(self, method, url, token=None, body=None):
        target = urlsplit(url)
        if token is None:
            assert method == 'GET' and target.hostname == 'sub.example'
            sub = target.path.split('/')[-1]
            role, email = next(key for key, obj in self.native.rows.items() if
                               key[0] == 'ru' and obj['client']['enable'] and obj['client']['subId'] == sub)
            local = (await self.native(role, 'GET', 'links/' + email))['obj']
            extra = self.native.rows[role, email]['externalLinks']
            assert len(local) == 2 and len(extra) == 1
            return '\n'.join([*local, extra[0]['value']]).encode()
        assert target.hostname == 'gw.example'
        role, sep, path = target.path.strip('/').partition('/panel/api/clients/')
        assert sep and role in ('ru', 'pl')
        raw = json.dumps(body).encode() if body is not None else b''
        return json.dumps(await self.gateway.handle(role, method, path, 'Bearer ' + token, raw)).encode()

    async def close(self):
        await self.provider.close()
        await self.gateway.close()


def settings(tmp_path, *, enroll=False, issue=False, cap=90):
    return CommercialSettings(frozenset({ADMIN}), tmp_path / 'family.db', enroll, issue, cap)


def test_v3_to_v4_real_contract_extend_isolate_revoke_restart(tmp_path):
    async def scenario():
        cap = 40
        stack = Stack(tmp_path, cap=cap)
        cfg = settings(tmp_path, enroll=True, issue=True, cap=cap)
        v3 = Access(Settings(cfg.admins, frozenset({MEMBER}), cfg.db_path), stack.provider)
        core = None
        try:
            assert await v3.grant(ADMIN, MEMBER, 7) == 'issued'
            before = v3.own_link(MEMBER)
            with pytest.raises(OSError):
                CommercialCore(cfg, stack.provider)  # V3's real process lock must exclude V4.
            v3.close()
            core = CommercialCore(cfg, stack.provider)
            with pytest.raises(OSError):
                Access(Settings(cfg.admins, frozenset({MEMBER}), cfg.db_path), stack.provider)
            assert core.own_link(MEMBER) == before
            assert core.register(FRIEND, 'SyntheticFriend', 'Friend', MEMBER)
            assert not core.own_link(FRIEND)
            old_end = core.expires(MEMBER)
            # Extension must update actual RU, PL and embedded PL link, not just local state.
            assert await core.grant(ADMIN, MEMBER, 3, operation_id='qa-extend') == 'extended'
            assert core.expires(MEMBER) == old_end + 3 * DAY
            assert core.own_link(MEMBER) == before
            assert len(stack.native.rows) == 2
            assert all(x['client']['expiryTime'] == 1000 * core.expires(MEMBER) for x in stack.native.rows.values())
            ru = next(v for (r, _), v in stack.native.rows.items() if r == 'ru')
            assert ru['externalLinks'][0]['expiryTime'] == 1000 * core.expires(MEMBER)
            # Cap failures must not call/revoke an already paid, active identity.
            calls = len(stack.native.calls)
            with pytest.raises(ValueError):
                await core.grant(ADMIN, MEMBER, cap, operation_id='qa-cap')
            assert len(stack.native.calls) == calls and core.own_link(MEMBER) == before
            assert await core.grant(ADMIN, FRIEND, 5, operation_id='qa-friend') == 'issued'
            assert core.expires(MEMBER) == old_end + 3 * DAY  # No referral bonus for a manual grant.
            friend_link = core.own_link(FRIEND)
            assert friend_link and before != friend_link
            core.close()
            core = CommercialCore(cfg, stack.provider)
            assert await core.reconcile() == 0
            assert core.own_link(FRIEND) == friend_link
            assert core.own_link(MEMBER) == before and core.referral_count(MEMBER) == 1
            assert await core.grant(ADMIN, MEMBER, 3, operation_id='qa-extend') == 'extended'
            assert core.expires(MEMBER) == old_end + 3 * DAY
            await core.block(ADMIN, FRIEND)
            assert core.status(FRIEND) == 'blocked' and core.own_link(FRIEND) is None
            assert core.own_link(MEMBER) == before
            assert sum(v['client']['enable'] for v in stack.native.rows.values()) == 2
            await core.unblock(ADMIN, FRIEND)
            assert not core.own_link(FRIEND)
            assert await core.grant(ADMIN, FRIEND, 4, operation_id='qa-reissue') == 'issued'
            assert core.own_link(FRIEND) != friend_link
            await core.revoke(ADMIN, MEMBER)
            assert core.status(MEMBER) == 'revoked' and core.own_link(MEMBER) is None
            assert core.own_link(FRIEND) and len(stack.native.rows) == 6
        finally:
            v3.close()
            if core is not None:
                core.close()
            await stack.close()
    asyncio.run(scenario())


class Telegram(BaseSession):
    """Return realistic messages/IDs to allow support routing and proof-screen flows."""
    def __init__(self):
        super().__init__()
        self.sent = []
        self.seq = count(100)
        self.identity = User(id=70001, first_name='Synthetic', is_bot=True, username='SyntheticTestBot')

    async def make_request(self, bot, method, timeout=None):
        self.sent.append(method)
        if method.__api_method__ == 'getMe':
            return self.identity
        if method.__api_method__ in {'answerCallbackQuery', 'deleteMessage', 'sendInvoice'}:
            return True
        assert method.__api_method__ in {'sendPhoto', 'sendMessage', 'editMessageText', 'editMessageReplyMarkup'}
        return Message.model_validate(dict(message_id=next(self.seq), date=int(time.time()),
                    chat={'id': int(method.chat_id), 'type':'private'}, **{'from':self.identity.model_dump()}),
                    context={'bot':bot})

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError('The bot should not download evidence or contact any network service')
        yield b''


class Feed:
    def __init__(self, core):
        self.bot = Bot('70001:synthetic-unit-test-only', session=Telegram())
        self.dp = dispatcher(core)
        self.seq = count(1)

    async def send(self, uid, *, text=None, cb=None, photo=False, group=False):
        seq = next(self.seq)
        actor = dict(id=uid, first_name=f'U{uid}', username=f'u{uid}test', is_bot=False)
        msg = dict(message_id=seq, date=int(time.time()), chat=dict(type='group' if group else 'private',
            id=-765 if group else uid), **{'from':self.bot.session.identity.model_dump() if cb else actor})
        if photo:
            msg['photo'] = [{'file_id': SYNTHETIC_PROOF, 'file_unique_id':'irreversible-demo-test-id', 'width':200,'height':100}]
        else:
            msg['text'] = text or 'Menu'
        update = dict(update_id=seq)
        if cb:
            update['callback_query'] = {'id':str(seq), 'from':actor, 'chat_instance':'qa','data':cb,'message':msg}
        else:
            update['message'] = msg
        self.bot.session.sent.clear()
        await self.dp.feed_update(self.bot, Update.model_validate(update, context={'bot':self.bot}))
        return self.bot.session.sent.copy()

    async def close(self):
        await self.dp.storage.close()
        await self.bot.session.close()


def callbacks(sent, *, target=None):
    out = []
    for method in sent:
        if target is not None and getattr(method, 'chat_id', None) != target:
            continue
        markup = getattr(method, 'reply_markup', None)
        if markup:
            out.extend(b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data)
    return out


def test_private_enrollment_admin_privacy_and_stale_buttons(tmp_path):
    async def scenario():
        stack = Stack(tmp_path)
        core = CommercialCore(settings(tmp_path, enroll=True), stack.provider)
        feed = Feed(core)
        try:
            assert not await feed.send(FRIEND, text='/start', group=True)
            assert core.user(FRIEND) is None
            await feed.send(FRIEND, cb='a:home')
            assert core.user(FRIEND) is None
            core.register(MEMBER)
            out = await feed.send(FRIEND, text=f'/start ref_{MEMBER}')
            assert {'s:list:0','ce:profile','c:connect','t:customer'} <= set(callbacks(out)) and 'a:home' not in callbacks(out)
            assert core.user(FRIEND)['referrer'] == MEMBER
            await feed.send(FRIEND, text=f'/start ref_{ADMIN}')
            await feed.send(STRANGER, text=f'/start ref_{STRANGER}')
            assert core.referral_count(MEMBER) == 1 and core.referral_count(ADMIN) == 0
            assert core.user(STRANGER)['referrer'] is None
            assert core.own_link(FRIEND) is None and not stack.native.calls
            with pytest.raises(PermissionError):
                await core.grant(ADMIN, FRIEND, 2, operation_id='qa-optin-needed')
            assert not stack.native.calls
            admin_home = await feed.send(ADMIN, text='/start')
            assert 'a:home' in callbacks(admin_home)
            admin = await feed.send(ADMIN, cb='a:home')
            assert 'm:admin' in callbacks(admin) and 's:admin' in callbacks(admin)
            # Browse the whole directory through the UI, not direct SQL or a root-only test fixture.
            expected = {ADMIN, MEMBER, FRIEND, STRANGER, *range(1500, 1520)}
            for uid in range(1500, 1520):
                await feed.send(uid, text='/start')
            seen, page = set(), 0
            while page < 24:
                keys = callbacks(await feed.send(ADMIN, cb=f'a:p:{page}'))
                uids = {int(b.split(':')[2]) for b in keys if b.startswith('a:u:')}
                assert uids and not seen.intersection(uids)
                seen.update(uids)
                if f'a:p:{page+1}' not in keys:
                    break
                page += 1
            assert seen == expected and page > 0
            for cb in ('a:home','m:admin','s:admin'):
                out = await feed.send(FRIEND, cb=cb)
                assert not any(getattr(m,'photo',None) for m in out)
                assert not any(getattr(m, 'chat_id', FRIEND) not in (FRIEND,None) for m in out)
                assert not any(str(STRANGER) in (getattr(m, 'text', '') or '') for m in out)
            await core.block(ADMIN, FRIEND)
            for cb in ('c:link','m:new','s:new','a:home'):
                out = await feed.send(FRIEND, cb=cb)
                assert not callbacks(out) and not any(getattr(m,'photo',None) for m in out)
            assert not stack.native.calls
        finally:
            await feed.close()
            core.close()
            await stack.close()
    asyncio.run(scenario())


def cb_matching(letters, prefix):
    return next(b for b in callbacks(letters) if b.startswith(prefix))


def test_support_ticket_role_owner_confirmed_recipient_and_restart(tmp_path):
    async def scenario():
        stack = Stack(tmp_path)
        cfg = settings(tmp_path, enroll=True)
        core = CommercialCore(cfg, stack.provider)
        feed = Feed(core)
        try:
            for uid in (ADMIN, FRIEND, STRANGER):
                await feed.send(uid, text='/start')
            await feed.send(FRIEND, cb='s:new')
            question = 'synthetic connectivity question 489'
            ack = await feed.send(FRIEND, text=question)
            self_ticket = cb_matching(ack, 's:t:')
            tid = int(self_ticket.split(':')[2])
            for cb in (self_ticket, f's:add:{tid}', f's:rep:{tid}', f's:v:{tid}:0'):
                nope = await feed.send(STRANGER, cb=cb)
                assert not any(question in (getattr(m, 'text', '') or '') for m in nope)
            inbox = await feed.send(ADMIN, cb='s:admin')
            assert f's:v:{tid}:0' in callbacks(inbox)
            view = await feed.send(ADMIN, cb=f's:v:{tid}:0')
            assert any(question in (getattr(m, 'text', '') or '') for m in view)
            await feed.send(ADMIN, cb=f's:rep:{tid}')
            answer = 'synthetic help response 851'
            draft = await feed.send(ADMIN, text=answer)
            confirm = cb_matching(draft, 's:send:')
            assert all(getattr(m, 'chat_id', ADMIN) == ADMIN for m in draft)
            assert not await feed.send(ADMIN, cb=confirm, group=True)
            forged = await feed.send(STRANGER, cb=confirm)
            assert not any(getattr(m, 'chat_id', None) == FRIEND for m in forged)
            posted = await feed.send(ADMIN, cb=confirm)
            to_customer = [m for m in posted if getattr(m,'chat_id',None) == FRIEND]
            assert len(to_customer) == 1 and answer in to_customer[0].text
            replay = await feed.send(ADMIN, cb=confirm)
            assert not any(getattr(m, 'chat_id', None) == FRIEND for m in replay)
            await feed.close()
            core.close()
            core = CommercialCore(cfg, stack.provider)
            feed = Feed(core)
            view = await feed.send(FRIEND, cb=self_ticket)
            assert any(answer in (getattr(m, 'text','') or '') for m in view)
            older = f's:t:{tid}:1'
            assert older in callbacks(view)
            earlier = await feed.send(FRIEND, cb=older)
            assert any(question in (getattr(m, 'text','') or '') for m in earlier)
            assert not stack.native.calls
        finally:
            await feed.close()
            core.close()
            await stack.close()
    asyncio.run(scenario())


def test_manual_transfer_proof_approval_recover_and_no_double_days(tmp_path):
    async def scenario():
        stack = Stack(tmp_path)
        cfg = settings(tmp_path, enroll=True, issue=True)
        core = CommercialCore(cfg, stack.provider)
        feed = Feed(core)
        try:
            for uid in (ADMIN, FRIEND, STRANGER):
                await feed.send(uid, text='/start')
            await feed.send(FRIEND, cb='m:new')
            await feed.send(FRIEND, text='promise of 70 days without a screenshot')
            assert not any(c.startswith('m:view:') for c in callbacks(await feed.send(ADMIN,cb='m:admin')))
            await feed.send(FRIEND, photo=True)
            queue = await feed.send(ADMIN, cb='m:admin')
            review = cb_matching(queue, 'm:view:')
            rid = int(review.split(':')[-1])
            for bad in (review, f'm:confirm:{rid}:60', f'm:retry:{rid}'):
                not_allowed = await feed.send(STRANGER, cb=bad)
                assert all(getattr(m, 'photo', None) is None for m in not_allowed)
            assert not stack.native.calls and core.own_link(FRIEND) is None
            reviewed = await feed.send(ADMIN, cb=review)
            proof = [m for m in reviewed if getattr(m, 'photo', None) == SYNTHETIC_PROOF]
            assert len(proof) == 1 and proof[0].chat_id == ADMIN and proof[0].protect_content
            await feed.send(ADMIN, cb=f'm:confirm:{rid}:80')  # No reviewed amount preview, even by an admin.
            assert not stack.native.calls
            await feed.send(ADMIN, cb=f'm:days:{rid}')
            approved_amount = 14
            preview = await feed.send(ADMIN, text=str(approved_amount))
            confirm = cb_matching(preview, 'm:confirm:')
            assert not stack.native.calls
            # One synthetic failure IN provider validation after panel writes.
            # The real provider retracts partial access and raises safe Pending.
            real_http = stack.provider._http
            async def fail_readback(method, url, token=None, body=None):
                if token is None:
                    raise RuntimeError('synthetic readback fault')
                return await real_http(method, url, token, body)
            stack.provider._http = fail_readback
            prev = int(time.time())
            await feed.send(ADMIN, cb=confirm)
            target_expiry = core.expires(FRIEND)
            assert prev + (approved_amount + 7) * DAY <= target_expiry <= int(time.time()) + (approved_amount + 7) * DAY
            assert core.own_link(FRIEND) is None and not any(r['client']['enable'] for r in stack.native.rows.values())
            await feed.close()
            core.close()
            stack.provider._http = real_http
            core = CommercialCore(cfg, stack.provider)
            feed = Feed(core)
            assert await core.reconcile() == 0  # Simulate sweep before admin opens pending decision.
            assert core.own_link(FRIEND) and core.expires(FRIEND) == target_expiry
            retried = await feed.send(ADMIN, cb=f'm:retry:{rid}')
            assert any(getattr(m, 'chat_id', None) == FRIEND for m in retried)
            calls = len(stack.native.calls)
            await feed.send(ADMIN, cb=confirm)
            await feed.send(ADMIN, cb=f'm:retry:{rid}')
            assert core.expires(FRIEND) == target_expiry and len(stack.native.calls) == calls
            assert not any(c.startswith('m:view:') for c in callbacks(await feed.send(ADMIN, cb='m:admin')))
            closed_review = await feed.send(ADMIN, cb=review)
            assert not any(getattr(m,'photo',None) for m in closed_review)
            await feed.send(STRANGER, cb='m:new')
            await feed.send(STRANGER, photo=True)  # Identical Telegram evidence cannot be reused by another user.
            assert not any(c.startswith('m:view:') for c in callbacks(await feed.send(ADMIN, cb='m:admin')))
            assert core.own_link(STRANGER) is None
        finally:
            await feed.close()
            core.close()
            await stack.close()
    asyncio.run(scenario())
