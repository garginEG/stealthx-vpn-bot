"""Pure SQLite/Telegram simulation; no real messages, panels or payments."""
import asyncio
from dataclasses import replace
from itertools import count

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Update

from commercial.client import PrivateCustomerGuard
from commercial.client_extras import AccountError, ClientExtras, client_extras_router, send_due_reminders
from commercial.core import CommercialCore, CommercialSettings, DAY
from test_commercial_core import FakeProvider
from test_commercial_client import Session


@pytest.fixture
def rig(tmp_path):
    now = [1_800_000_000]
    cfg = CommercialSettings(frozenset({101,102}), tmp_path/'family.db', True, True, 90)
    provider = FakeProvider()
    core = CommercialCore(cfg, provider, lambda: now[0]); core.register(202); core.register(303, referrer=202)
    try:
        yield core, provider, now, ClientExtras(core)
    finally:
        core.close()


def test_first_request_manual_approval_only_and_distinct_from_payment(rig):
    c,p,now,s = rig
    a = s.request(202); assert a['status']=='pending' and a['days']==3
    assert s.request(202)['created']==a['created'] and not p.issued
    assert s.queue(101,0)[2]==1
    with pytest.raises(AccountError): s.preview(303,202,'yes')
    # Old preview revoked by a new one; actor binding survives copying.
    old=s.preview(101,202,'no'); t=s.preview(101,202,'yes')
    with pytest.raises(AccountError): asyncio.run(s.confirm(101,old))
    with pytest.raises(AccountError): asyncio.run(s.confirm(102,t))
    assert 'подтверждён' in asyncio.run(s.confirm(101,t))
    assert len(p.issued)==1 and c.expires(202)==now[0]+3*DAY
    assert s.request(202)['status']=='granted' and s.queue(101,0)[2]==0
    assert c.db.execute("SELECT count(*) FROM commercial_grants WHERE operation_id LIKE 'referral:%'").fetchone()[0]==0
    with pytest.raises(AccountError): asyncio.run(s.confirm(101,t))
    assert len(p.issued)==1


def test_public_issuance_gate_preview_expiration_and_rejection(rig):
    c,p,now,s=rig; s.request(303)
    assert s.preview(101,303,'yes')
    proof=s.preview(101,303,'no'); now[0]+=601
    with pytest.raises(AccountError): asyncio.run(s.confirm(101,proof))
    assert s.trial(303)['status']=='pending'
    proof=s.preview(101,303,'no'); asyncio.run(s.confirm(101,proof))
    assert s.request(303)['status']=='rejected' and not p.issued


def test_trial_rechecks_account_and_existing_paid_access_before_grant(rig):
    c,p,_,s = rig
    s.request(202); t=s.preview(101,202,'yes')
    asyncio.run(c.grant(101,202,15,'other:grant')); exp=c.expires(202)
    with pytest.raises(AccountError): asyncio.run(s.confirm(101,t))
    assert c.expires(202)==exp and len(p.issued)==1
    asyncio.run(c.block(101,202));
    with pytest.raises(AccountError): s.request(202)
    with pytest.raises(AccountError): s.set_reminder(202,3)
    assert not c.own_link(202)


def test_retry_after_provider_failure_survives_restart(rig):
    c,p,now,s=rig; s.request(202); t=s.preview(101,202,'yes')
    p.fail_issue=True
    assert 'не подтверждена' in asyncio.run(s.confirm(101,t))
    assert s.trial(202)['status']=='issuing'; op=c.operation_state('trial:v6:202'); assert op=='pending'
    exp=c.expires(202); cfg=c.cfg; c.close(); p.fail_issue=False
    nxt=CommercialCore(cfg,p,lambda:now[0]); restored=ClientExtras(nxt)
    try:
        asyncio.run(nxt.reconcile()); assert restored.trial(202)['status']=='granted'
        assert len(set(p.issued))==1 and nxt.expires(202)==exp
        assert restored.queue(101,0)[2]==0
    finally: nxt.close()


class Sink:
    def __init__(self): self.events=[]; self.fail=False

    async def send_message(self, uid, text, **kw):
        self.events.append((uid,text));
        if self.fail: raise RuntimeError('simulated delivery failure')


def test_reminders_are_opt_in_staged_and_deduplicated_across_restart(rig):
    c,p,now,s=rig; bot=Sink()
    asyncio.run(c.grant(101,202,3,'manual:1')); expiry=c.expires(202)
    assert asyncio.run(send_due_reminders(c,bot))==0
    s.set_reminder(202,3)
    assert asyncio.run(send_due_reminders(c,bot))==1
    assert asyncio.run(send_due_reminders(c,bot))==0
    now[0]+=2*DAY; s.set_reminder(202,0)
    assert asyncio.run(send_due_reminders(c,bot))==0
    s.set_reminder(202,1)
    assert asyncio.run(send_due_reminders(c,bot))==1
    assert all(uid==202 and 'https:' not in text for uid,text in bot.events)
    assert c.expires(202)==expiry and len(p.issued)==1
    cfg=c.cfg; c.close(); nxt=CommercialCore(cfg,p,lambda:now[0]); s2=ClientExtras(nxt)
    try:
        assert s2.reminder(202)==1 and asyncio.run(send_due_reminders(nxt,bot))==0
        asyncio.run(nxt.grant(101,202,2,'manual:2')); s2.set_reminder(202,3)
        bot.fail=True
        assert asyncio.run(send_due_reminders(nxt,bot))==0 and len(bot.events)==3
        assert asyncio.run(send_due_reminders(nxt,bot))==0 and len(bot.events)==3
    finally: nxt.close()


def test_blocked_unregistered_expired_or_revoked_ignored(rig):
    c,p,now,s=rig; sink=Sink();
    with pytest.raises(AccountError): s.set_reminder(999,3)
    asyncio.run(c.grant(101,202,1,'manual:setup')); s.set_reminder(202,3)
    row=s.due()[0]; asyncio.run(c.revoke(101,202)); assert not s.claim(*tuple(row))
    assert asyncio.run(send_due_reminders(c,sink))==0
    asyncio.run(c.grant(101,202,1,'manual:resub')); now[0]+=DAY+1
    assert asyncio.run(send_due_reminders(c,sink))==0
    asyncio.run(c.block(101,202)); assert asyncio.run(send_due_reminders(c,sink))==0


def test_client_router_and_admin_confirmation_through_dispatcher(rig):
    c,p,now,s=rig
    async def scenario():
        bot=Bot('12345:synthetic-unit-test-only',session=Session()); dp=Dispatcher()
        guard=PrivateCustomerGuard(c); dp.callback_query.outer_middleware(guard); dp.include_router(client_extras_router(c)); seq=count(1)
        async def feed(uid, cb, chat=None, typ='private'):
            j=next(seq); me={'id':uid,'first_name':'Test','is_bot':False}
            msg={'message_id':j,'date':now[0],'from':{'id':12345,'first_name':'TestBot','is_bot':True},
                 'chat':{'id':uid if chat is None else chat,'type':typ},'text':'menu'}
            upd={'update_id':j,'callback_query':{'id':str(j),'from':me,'chat_instance':'test','data':cb,'message':msg}}
            bot.session.sent.clear(); await dp.feed_update(bot,Update.model_validate(upd,context={'bot':bot})); return list(bot.session.sent)
        def actions(out):
            return [b.callback_data for m in out if getattr(m,'reply_markup',None) for row in m.reply_markup.inline_keyboard for b in row]
        try:
            assert {'t:history:0','ce:trial','ce:devices','ce:reminders'} <= set(actions(await feed(202,'ce:profile')))
            devices = await feed(202,'ce:devices')
            assert 'c:android' in actions(devices)
            assert 'Четыре профиля в подписке' in devices[-1].text
            assert 'а не количество устройств' in devices[-1].text
            assert 'Три профиля' not in devices[-1].text
            await feed(202,'ce:rem:3'); assert s.reminder(202)==3
            assert not await feed(303,'ce:rem:3',chat=202)
            assert not await feed(303,'ce:trial:send',chat=-404,typ='group')
            assert s.trial(303) is None and s.reminder(303)==0
            denied=await feed(303,'ce:admin:trial:queue:0'); assert denied[-1].show_alert
            await feed(202,'ce:trial:send'); assert 'ce:admin:trial:card:202' in actions(await feed(101,'ce:admin:trial:queue:0'))
            assert 'ce:admin:trial:yes:202' in actions(await feed(101,'ce:admin:trial:card:202'))
            confirm=next(x for x in actions(await feed(101,'ce:admin:trial:yes:202')) if x.startswith('ce:admin:trial:act:'))
            assert not p.issued and (await feed(303,confirm))[-1].show_alert
            await feed(101,confirm); assert c.status(202)=='active' and s.trial(202)['status']=='granted'
            assert len(p.issued)==1 and (await feed(101,confirm))[-1].show_alert
            assert c.own_link(202) not in str(await feed(202,'ce:profile'))
        finally: await dp.storage.close(); await bot.session.close()
    asyncio.run(scenario())


def test_trial_duration_is_frozen_capped_and_versioned(rig):
    c,p,_,s=rig
    assert s.request(202)['days']==3
    v=s.setting_version(101); s.set_days(101,v,7)
    assert s.request(303)['days']==7 and s.request(202)['days']==3
    with pytest.raises(AccountError): s.set_days(102,v,4)
    with pytest.raises(AccountError): s.set_days(101,v+1,c.cfg.max_days+1)
    with pytest.raises(AccountError): s.set_days(303,v+1,3)
    assert not p.issued


def test_expiration_notice_only_for_observed_expiry_not_early_revoke(rig):
    from commercial.client_extras import capture_expirations
    c,p,now,s=rig; sink=Sink(); s.set_reminder(202,1)
    asyncio.run(c.grant(101,202,1,'first:sub')); asyncio.run(c.revoke(101,202))
    now[0]+=DAY+1; capture_expirations(c); asyncio.run(c.reconcile()); assert asyncio.run(send_due_reminders(c,sink))==0
    asyncio.run(c.grant(101,202,1,'second:sub')); now[0]+=DAY+1
    capture_expirations(c); assert not sink.events; asyncio.run(c.reconcile()); assert c.status(202)=='revoked'
    assert asyncio.run(send_due_reminders(c,sink))==1 and 'закончился' in sink.events[0][1]
    capture_expirations(c); assert asyncio.run(send_due_reminders(c,sink))==0
