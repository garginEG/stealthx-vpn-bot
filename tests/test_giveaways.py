"""No network or real users: giveaway store migrations and Telegram-shaped updates."""
import asyncio
from itertools import count

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Update

from commercial.client import PrivateCustomerGuard
from commercial.core import CommercialCore, CommercialSettings
from commercial.giveaways import DrawError, Giveaways, giveaways_router
from commercial.tariffs import Tariffs
from test_commercial_client import Provider, Session


def setup(tmp_path, clock=None):
    if clock is None:
        clock=[1800000000]
    cfg=CommercialSettings(frozenset({101}), tmp_path/"family.db",True,True,90)
    core=CommercialCore(cfg,Provider(),clock=lambda:clock[0])
    core.register(202)
    for uid in (201,202,203,204):
        core.register(uid)
    draws=Giveaways(core)
    return cfg,core,draws,clock


def draft(draws, mode="random", eligibility="all", places=1):
    return draws.draft(101,"Зимняя встреча","7 дней подписки",mode,eligibility,places,1)


def test_draft_private_deadlines_duplicate_blocked_results_and_no_issuance(tmp_path):
    cfg,c,d,t=setup(tmp_path)
    try:
        g=draft(d,places=20); assert not d.listing(202)
        for f in (lambda:d.view(202,g),lambda:d.results(202,g),
                  lambda:d.publish(202,g),lambda:d.finish(202,g),lambda:d.cancel(202,g),
                  lambda:d.mark_awarded(202,g,1),lambda:d.draft(202,"X","Y","random","all",1,1)):
            with pytest.raises(DrawError):f()
        d.publish(101,g)
        assert [r["id"] for r in d.listing(202)]==[g]
        assert d.join(202,g) is True and d.join(202,g) is False
        d.join(201,g);d.join(203,g)
        c.db.execute("UPDATE commercial_users SET blocked=1 WHERE uid=203")
        with pytest.raises(DrawError):d.finish(101,g)
        assert d.finish_due()==0
        t[0]+=3600
        with pytest.raises(DrawError):d.join(204,g)
        with pytest.raises(DrawError):d.cancel(101,g)
        assert d.finish_due()==1 and d.finish_due()==0 and not d.finish(101,g)
        winners=d.results(101,g)
        assert len(winners)==2 and {r["uid"] for r in winners}=={201,202}
        assert d.view(101,g,True)["eligible_count"]==2
        d.mark_awarded(101,g,1)
        with pytest.raises(DrawError):d.mark_awarded(101,g,1)
        assert c.db.execute("SELECT COUNT(*) FROM commercial_grants").fetchone()[0]==0
        c.close(); c=CommercialCore(cfg,Provider(),clock=lambda:t[0])
        d=Giveaways(c)
        assert [r["uid"] for r in d.results(101,g)]==[r["uid"] for r in winners]
        assert d.results(101,g)[0]['awarded']==t[0]
    finally:
        c.close()


def test_subscription_and_channel_policy(tmp_path,monkeypatch):
    cfg,c,d,t=setup(tmp_path)
    try:
        monkeypatch.setenv("COMMERCIAL_GIVEAWAY_CHANNEL","https://bad.invalid/")
        with pytest.raises(DrawError):draft(d)
        monkeypatch.setenv("COMMERCIAL_GIVEAWAY_CHANNEL","@PublicChannel")
        g=draft(d,eligibility="active");d.publish(101,g)
        with pytest.raises(DrawError,match="активная"):d.join(202,g,channel_verified=True)
        asyncio.run(c.grant(101,202,3))
        with pytest.raises(DrawError,match="канал"):d.join(202,g)
        assert d.join(202,g,channel_verified=True)
        asyncio.run(c.revoke(101,202))
        t[0]+=3600
        assert d.finish_due()==1 and not d.results(101,g)
    finally:c.close()


def test_referral_score_only_confirmed_purchases_in_window(tmp_path):
    cfg,c,d,t=setup(tmp_path)
    try:
        Tariffs(c)
        g=draft(d,mode="referrals",places=3); d.publish(101,g); d.join(201,g);d.join(202,g)
        # Each entry here is a distinct first-purchase record, not a coupon, transfer, or grant.
        c.db.execute("INSERT INTO tariffs VALUES(1,'Месяц',30,10000,0,'published',1,101,?,?)",(t[0],t[0]))
        for i, timestamp, state, grant_state, inviter in (
            (1,t[0],"approved","done",201), (2,t[0]+300,"approved","done",201),
            (3,t[0]-1,"approved","done",202),(4,t[0]+3600,"approved","done",202),
            (5,t[0]+1,"pending","done",202),(6,t[0]+20,"approved","pending",202),
        ):
            member=300+i; c.register(member,referrer=inviter); digest=f"{i:064x}"
            c.db.execute("""INSERT INTO tariff_orders(id,uid,tariff_id,tariff_version,name,days,price_minor,state,
                receipt_digest,created,updated) VALUES(?,?,1,1,'Тест',30,10000,?,?,?,?)""",
                (i,member,state,digest,timestamp,timestamp))
            c.db.execute("""INSERT INTO commercial_grants(operation_id,actor,uid,days,target,ref,result,state)
                VALUES(?,101,?,30,?,'x','issued',?)""",(f"purchase:{i}",member,t[0]+86400,grant_state))
            c.db.execute("""INSERT INTO growth_payments(invitee,inviter,actor,receipt_digest,state,created,updated,order_id)
                VALUES(?,?,101,?,'pending',?,?,?)""",(member,inviter,digest,timestamp,timestamp,i))
        t[0]+=3600; assert d.finish_due()==1
        assert [(r["uid"],r["score"]) for r in d.results(101,g)]==[(201,2)]
    finally:c.close()


def test_cancellation_and_draft_input_validation(tmp_path):
    _,c,d,_=setup(tmp_path)
    try:
        with pytest.raises(DrawError): d.draft(101,"x","https://example.invalid/s","random","all",1,2)
        with pytest.raises(DrawError): d.draft(101,"x","test","random","all",101,2)
        with pytest.raises(DrawError): d.draft(101,"x","test","bad","all",1,2)
        g=draft(d); d.cancel(101,g)
        with pytest.raises(DrawError):d.publish(101,g)
        with pytest.raises(DrawError):d.join(202,g)
        assert d.listing(101,admin=True)[0]["status"]=="cancelled"
    finally:c.close()


def test_entrypoints_private_creation_confirmation_replay_and_award(tmp_path):
    async def run():
        _,c,d,t=setup(tmp_path); bot=Bot("1234567:synthetic_test_only",session=Session())
        dp=Dispatcher()
        guard=PrivateCustomerGuard(c)
        dp.callback_query.outer_middleware(guard); dp.message.outer_middleware(guard)
        dp.include_router(giveaways_router(c))
        seq=count(1)
        async def send(uid,cb=None,text=None,chat=None,group=False):
            i=next(seq); actor={"id":uid,"first_name":"Demo","is_bot":False}
            m={"message_id":i,"date":t[0],"from":actor,
               "chat":{"id":uid if chat is None else chat,"type":"group" if group else "private"},"text":text or "Menu"}
            data={"update_id":i,**({"callback_query":{"id":str(i),"from":actor,"chat_instance":"test","message":m,"data":cb}}
                                    if cb else {"message":m})}
            bot.session.sent.clear()
            await dp.feed_update(bot,Update.model_validate(data,context={"bot":bot}))
            return list(bot.session.sent)
        def buttons(items,prefix):
            return [b.callback_data for item in items if getattr(item,"reply_markup",None)
                    for row in item.reply_markup.inline_keyboard for b in row
                    if b.callback_data and b.callback_data.startswith(prefix)]
        async def navigate_clears_state(uid, callback):
            context = dp.fsm.get_context(bot=bot,chat_id=uid,user_id=uid)
            await context.set_state("UnrelatedFlow:collect")
            await context.set_data({"stale":"unrelated private input"})
            items=await send(uid,callback)
            assert await context.get_state() is None
            assert await context.get_data()=={}
            return items
        try:
            assert not await send(202,"gw:new",chat=-20,group=True)
            assert not await send(202,"gw:admin",chat=101)
            assert (await send(202,"gw:admin"))[-1].show_alert
            assert buttons(await send(101,"gw:admin"),"gw:new")
            await send(101,"gw:new")
            preview=await send(101,text="Розыгрыш\nСемь дней подписки\nслучайно\nвсе\n1\n1")
            assert buttons(preview,"gw:skip")
            draft_button=buttons(await send(101,"gw:skip"),"gw:a:")[0]
            assert not d.listing(202)
            approval=buttons(await send(101,buttons(await send(101,draft_button),"gw:ask:publish")[0]),"gw:yes:")[0]
            assert (await send(202,approval))[-1].show_alert
            await send(101,approval)
            assert (await send(101,approval))[-1].show_alert
            gid=d.listing(202)[0]["id"]
            assert buttons(await navigate_clears_state(202,f"gw:v:{gid}"),"gw:join:")
            await navigate_clears_state(202,f"gw:join:{gid}")
            await navigate_clears_state(101,f"gw:a:{gid}")
            t[0]+=3600
            approval=buttons(await send(101,f"gw:ask:finish:{gid}"),"gw:yes:")[0]
            await send(101,approval)
            assert d.results(101,gid)[0]["uid"]==202
            assert any("Вы выиграли" in (getattr(item,"text",None) or "") for item in await send(202,f"gw:v:{gid}"))
            admin_results=await navigate_clears_state(101,f"gw:w:{gid}:0")
            assert any("ID 202" in (getattr(item,"text",None) or "") for item in admin_results)
            customer_results=await navigate_clears_state(201,f"gw:v:{gid}")
            assert "ID 202" not in str([getattr(i,"text",None) for i in customer_results])
            assert (await send(201,f"gw:w:{gid}:0"))[-1].show_alert
            assert "ID 202" not in str(await send(201,f"gw:a:{gid}"))
            photo_gid=d.draft(101,"Второй розыгрыш","Подарок","random","all",1,1,photo="test_photo")
            d.publish(101,photo_gid)
            assert any(getattr(i,"photo",None)=="test_photo"
                       for i in await navigate_clears_state(202,f"gw:photo:{photo_gid}:0"))
            approval=buttons(await send(101,f"gw:ask:award:{gid}:1"),"gw:yes:")[0]
            await send(101,approval); assert d.results(101,gid)[0]['awarded']==t[0]
            assert not any(c.own_link(i) for i in (201,202))
        finally:
            c.close(); await bot.session.close()
    asyncio.run(run())
