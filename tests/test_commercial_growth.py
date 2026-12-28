"""Provider and Telegram are local fakes: no tokens, photos, customers or payments."""
import asyncio
import sqlite3

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import GetMe, SendMessage, SendPhoto
from aiogram.types import Update, User

from commercial.core import CommercialCore, CommercialSettings
from commercial.growth import Growth, ReviewError, growth_router


class Provider:
    def __init__(self):
        self.targets = []
        self.fail = False

    async def issue(self, ref, expiry):
        self.targets.append((ref, expiry))
        if self.fail: raise RuntimeError("unavailable")
        return "https://example.invalid/s/" + ref

    async def revoke(self, ref): pass
    async def close(self): pass


def service(path, p=None, issuance=True):
    svc = CommercialCore(CommercialSettings(frozenset({1, 2}), frozenset({1}), path, True, issuance, 90),
                         p or Provider(), clock=lambda: 1_800_000_000)
    for uid, ref in [(3,None), (4,3), (5,3), (6,None), (7,3)]:
        svc.register(uid, "", "Test", ref)
    return svc


def order_fixture(core):
    """Minimum frozen order columns consumed by Growth; full tariff integration has its own tests."""
    core.db.execute("""CREATE TABLE IF NOT EXISTS tariff_orders(
        id INTEGER PRIMARY KEY, uid INTEGER NOT NULL, days INTEGER NOT NULL,
        price_minor INTEGER NOT NULL, receipt_digest TEXT, state TEXT NOT NULL)""")


async def paid_order(core, uid, rid, digest, days=3):
    order_fixture(core)
    core.db.execute("INSERT INTO tariff_orders VALUES(?,?,?,?,?,?)", (rid, uid, days, 10000, digest, "crediting"))
    await core.grant(1,uid,days,operation_id=f"purchase:{rid}")
    core.db.execute("UPDATE tariff_orders SET state='approved' WHERE id=?", (rid,))


def historical_ledger(core):
    # Recreate actual V4 schema before initializing V5 Growth; not a production bypass.
    core.db.execute("""CREATE TABLE growth_payments(
        invitee INTEGER PRIMARY KEY, inviter INTEGER CHECK(inviter IS NULL OR inviter<>invitee),
        receipt_digest TEXT NOT NULL UNIQUE,
        actor INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('pending','rewarded','no_referral')),
        created INTEGER NOT NULL, updated INTEGER NOT NULL)""")
    core.db.execute("INSERT INTO growth_payments VALUES(?,?,?,?,?,?,?)",
                    (4,3,Growth.receipt_digest("receipt-14"),1,"pending",1,1))


def test_transfer_durable_and_immutable(tmp_path):
    async def run():
        path = tmp_path / "pilot.sqlite3"
        provider = Provider()
        core = service(path, provider)
        g = Growth(core)
        try:
            rid = g.submit(3, "file-a", "unique-a", "Proof")
            with pytest.raises(ReviewError): g.submit(3, "file-b", "unique-b")
            with pytest.raises(ReviewError): g.submit(4, "file-c", "unique-a")
            with pytest.raises(ReviewError): g.review(4, rid)
            with pytest.raises(ReviewError): g.reject(3, rid, "not admin")
            with pytest.raises(ReviewError): await g.approve(1, rid, 90)
            assert g.latest(3)["state"] == "pending" and not provider.targets
            provider.fail = True
            with pytest.raises(ReviewError): await g.approve(1, rid, 8)
            assert g.latest(3)["state"] == "crediting"
            with pytest.raises(ReviewError): await g.approve(1, rid, 9)
            with pytest.raises(ReviewError): g.reject(1, rid, "no")
            core.close()
            provider.fail = False
            core = service(path, provider)
            g = Growth(core)
            # A different authorized moderator can retry the original frozen intent.
            assert await g.approve(2, rid, 8) == 3
            assert core.expires(3) == 1_800_000_000 + 15*86400
            assert len(set(provider.targets)) == 1
            assert not g.queue(1, 0)[0] and g.latest(3)["state"] == "approved"
            with pytest.raises(ReviewError): await g.approve(1, rid, 8)
            with pytest.raises(ReviewError): g.submit(3, "file-b", "unique-b")
            with pytest.raises(ReviewError): g.submit(5, "file-c", "unique-a")
            assert tuple(core.db.execute("SELECT proof_id,note FROM growth_transfers WHERE id=?", (rid,)).fetchone()) == (None,"")
            r2 = g.submit(4, "file-b", "unique-b")
            await core.block(1,4)
            with pytest.raises(ReviewError): await g.approve(1, r2, 1)
            assert g.reject(1,r2,"Фото неполное.") == 4
            await core.unblock(1,4)
            r3 = g.submit(4,"file-d","unique-d")
            assert r3 > r2
            # Existing active remainder plus transfer must not be silently clamped.
            await core.grant(1,4,89,"setup:cap")
            with pytest.raises(ReviewError): await g.approve(1,r3,2)
            assert g.latest(4)["state"] == "pending" and core.expires(4) == 1_800_000_000 + 89*86400
            assert not core.db.execute("SELECT 1 FROM growth_payments").fetchone()
        finally: core.close()
    asyncio.run(run())


def test_first_paid_award_unique_recover_and_no_gratis_awards(tmp_path):
    async def run():
        path = tmp_path / "pilot.sqlite3"
        p = Provider()
        core = service(path,p)
        g = Growth(core)
        try:
            await core.grant(1,4,3,"free:grant")
            ident = g.submit(5,"sample","uniq")
            await g.approve(1,ident,1)
            assert g.rewarded_count(3) == 0 and not core.own_link(3)
            key = g.receipt_digest("provider:payment_91827")
            with pytest.raises(ReviewError): g.verify_payment(3,4,key,order_id=11)
            with pytest.raises(ReviewError): g.verify_payment(1,4,key)
            await paid_order(core,4,11,key)
            with pytest.raises(ReviewError): g.verify_payment(1,5,key,order_id=11)
            with pytest.raises(ReviewError): g.verify_payment(1,4,g.receipt_digest("provider:other"),order_id=11)
            assert g.verify_payment(1,4,key,order_id=11)["state"] == "pending"
            assert g.verify_payment(2,4,key,order_id=11)["order_id"] == 11
            assert g.receipt_owner(1,key) == 4
            # A second successful order for the same payer can't create a second bonus.
            key2 = g.receipt_digest("provider:other")
            await paid_order(core,4,12,key2)
            with pytest.raises(ReviewError): g.verify_payment(1,4,key2,order_id=12)
            assert "payment_91827" not in repr(dict(g.payment(1,4)))
            noref = g.receipt_digest("provider:no-ref")
            await paid_order(core,6,13,noref)
            assert g.verify_payment(1,6,noref,order_id=13)["state"] == "no_referral"
            with pytest.raises(ReviewError): await g.reward(1,6)
            p.fail = True
            with pytest.raises(ReviewError): await g.reward(1,4)
            assert not g.rewarded_count(3)
            core.close()
            p.fail = False
            core = service(path,p)
            g = Growth(core)
            assert await g.reward(2,4) == 3
            assert g.rewarded_count(3)==1 and core.expires(3) == 1_800_000_000 + 7*86400
            with pytest.raises(ReviewError): await g.reward(1,4)
            # An unrelated free grant followed by replay can't cause another referral bonus.
            await core.grant(1,4,3,"free:again")
            assert g.rewarded_count(3)==1
            next_key = g.receipt_digest("provider:transaction5")
            await paid_order(core,5,14,next_key)
            g.verify_payment(1,5,next_key,order_id=14)
            await core.block(2,3)
            with pytest.raises(ReviewError): await g.reward(1,5)
            assert g.payment(1,5)["state"] == "pending"
            assert core.referral_count(3)==3
        finally: core.close()
    asyncio.run(run())


class Telegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, GetMe):
            return User(id=123456,is_bot=True,first_name="test",username="test_ref_bot")
        return True
    async def close(self): pass
    async def stream_content(self, *args, **kwargs):
        if False: yield b""


def test_growth_dispatcher_privacy_confirmation_and_pagination(tmp_path):
    async def run():
        core = service(tmp_path/"pilot.sqlite3")
        g = Growth(core)
        net = Telegram()
        bot = Bot("123456:synthetic_telegram_token_abc", session=net)
        dp = Dispatcher()
        dp.include_router(growth_router(core))
        n = 0

        async def event(uid, cb=None, txt=None, photo=None, group=False):
            nonlocal n
            n += 1
            person = {"id":uid,"is_bot":False,"first_name":"Demo"}
            chat = {"id":-111 if group else uid,"type":"supergroup" if group else "private"}
            msg = {"chat":chat,"from":person,"message_id":n,"date":1700000000}
            if photo:
                msg.update(photo=[{"file_id":photo,"file_unique_id":photo+"-unique","width":20,"height":10}],
                           caption="proof note")
            else:
                msg["text"] = txt or "menu"
            obj = ({"callback_query":{"id":str(n),"from":person,"message":msg,"data":cb,"chat_instance":"demo"}}
                   if cb else {"message":msg})
            net.calls.clear()
            await dp.feed_update(bot,Update.model_validate({"update_id":n,**obj},context={"bot":bot}))
            return net.calls.copy()

        try:
            assert "ref_3" in (await event(3,cb="r:menu"))[-1].text
            assert "7 дней" in (await event(3,cb="r:menu"))[-1].text
            assert "QR" in (await event(4,cb="m:new"))[-1].text
            assert "фото" in (await event(4,txt="wrong"))[-1].text
            sent = await event(4,photo="private-test-image")
            assert all(not isinstance(call,SendPhoto) for call in sent)
            assert (await event(4,cb="m:new"))[-1].text.find("На проверке") >= 0
            assert not any(isinstance(c,SendPhoto) for c in await event(4,cb="m:view:1"))
            assert not any(isinstance(c,SendPhoto) for c in await event(1,cb="m:view:1",group=True))
            seen = (await event(1,cb="m:view:1"))[-1]
            assert isinstance(seen,SendPhoto) and seen.chat_id==1 and seen.protect_content and "proof note" in seen.caption
            assert "устарело" in (await event(1,cb="m:confirm:1:10"))[-1].text
            await event(1,cb="m:days:1")
            assert "17 дн" in (await event(1,txt="10"))[-1].text
            outputs = await event(1,cb="m:confirm:1:10")
            assert any(isinstance(c,SendMessage) and c.chat_id==4 and "17" in c.text for c in outputs)
            assert g.latest(4)["state"] == "approved" and g.rewarded_count(3)==0
            assert (await event(3,cb="r:pay:4"))[-1].show_alert
            assert "тарифных заказов" in (await event(1,cb="r:pay:4"))[-1].text
            assert "отключено" in (await event(1,cb="r:find"))[-1].text
            assert not await event(1,txt="pay:test1234")
            assert "отключено" in (await event(1,cb="r:confirm:4"))[-1].text
            assert g.payment(1,4) is None and not g.rewarded_count(3)
            key = g.receipt_digest("order:1234")
            await paid_order(core,4,27,key)
            g.verify_payment(1,4,key,order_id=27)
            assert "В очереди: 1" in (await event(1,cb="r:admin"))[-1].text
            assert "Заказы" in str((await event(1,cb="r:admin"))[-1].reply_markup)
            assert "заказ №27" in (await event(1,cb="r:pay:4"))[-1].text
            assert "Ожидают бонуса: 1" in (await event(3,cb="r:menu"))[-1].text
            await event(2,cb="r:retry:4")
            assert g.rewarded_count(3)==1
            assert "Начислено: 7 дн." in (await event(3,cb="r:menu"))[-1].text
            for uid in range(10,18):
                core.register(uid)
                g.submit(uid,f"file{uid}",f"uniq{uid}")
            assert len(g.queue(2,0)[0])==6 and len(g.queue(2,1)[0])==2
        finally:
            await dp.storage.close()
            await bot.session.close()
            core.close()
    asyncio.run(run())


def test_disabled_and_cancelled_operations_do_not_report_success(tmp_path):
    async def run():
        path = tmp_path / "pair.sqlite"
        p = Provider()
        core = service(path,p,False)
        historical_ledger(core)
        g = Growth(core)
        try:
            rid = g.submit(3,"img","img-id")
            with pytest.raises(ReviewError): await g.approve(1,rid,3)
            assert g.latest(3)["state"]=="pending" and not p.targets
            assert g.payment(1,4)["order_id"] is None
            with pytest.raises(ReviewError): g.verify_payment(1,4,g.receipt_digest("receipt-14"))
            with pytest.raises(ReviewError): await g.reward(1,4)
            assert g.payment(1,4)["state"]=="pending" and not g.rewarded_count(3)
            core.close()
            core = service(path,p,True)
            g = Growth(core)
            p.fail = True
            with pytest.raises(ReviewError): await g.approve(1,rid,3)
            await core.block(1,3)
            assert core.operation_state(f"migration:{rid}")=="cancelled"
            assert g.reject(2,rid,"Операция отменена после блокировки.")==3
            await core.unblock(1,3)
            with pytest.raises(ReviewError): await g.approve(1,rid,3)
            with pytest.raises(ReviewError): await g.reward(1,4)
            await core.block(1,3)
            await core.unblock(1,3)
            with pytest.raises(ReviewError,match="операция отменена"): await g.reward(1,4)
            assert g.payment(1,4)["state"] != "rewarded"
        finally:
            core.close()
    asyncio.run(run())


def test_paid_order_binding_and_atomic_ledger(tmp_path):
    async def run():
        core = service(tmp_path/"pilot.sqlite")
        try:
            g = Growth(core)
            order_fixture(core)
            key = g.receipt_digest("provider:payment_77")
            # Marking a standalone order approved does not grant anything.
            core.db.execute("INSERT INTO tariff_orders VALUES(?,?,?,?,?,?)", (77,4,5,10000,key,"approved"))
            with pytest.raises(ReviewError): g.verify_payment(1,4,key,order_id=77)
            await core.grant(1,4,3,operation_id="admin:gratis")
            with pytest.raises(ReviewError): g.verify_payment(1,4,key,order_id=77)
            # Even a completed operation must have buyer + frozen day match.
            await core.grant(1,5,5,operation_id="purchase:77")
            with pytest.raises(ReviewError): g.verify_payment(1,4,key,order_id=77)
            await core.grant(1,4,5,operation_id="purchase:78")
            core.db.execute("INSERT INTO tariff_orders VALUES(?,?,?,?,?,?)", (78,4,7,10000,key,"approved"))
            with pytest.raises(ReviewError): g.verify_payment(1,4,key,order_id=78)
            core.db.execute("UPDATE tariff_orders SET days=5,state='crediting' WHERE id=78")
            with pytest.raises(ReviewError): g.verify_payment(1,4,key,order_id=78)
            core.db.execute("BEGIN")
            core.db.execute("UPDATE tariff_orders SET state='approved' WHERE id=78")
            g = Growth(core)
            assert core.db.in_transaction
            assert g.verify_payment(1,4,key,order_id=78)["state"]=="pending"
            core.db.rollback()
            assert g.payment(1,4) is None
            assert core.db.execute("SELECT state FROM tariff_orders WHERE id=78").fetchone()[0]=="crediting"
            with pytest.raises(ReviewError): await g.reward(1,4)
        finally:
            core.close()
    asyncio.run(run())


def test_real_tariff_finalization_handoff_and_historical_receipt_preflight(tmp_path):
    """Actual tariff service hands off atomically; legacy receipt fingerprints cannot be reused."""
    from commercial.tariffs import Tariffs, TariffError
    async def run():
        core = service(tmp_path/"pipeline.sqlite")
        try:
            historical_ledger(core)  # invitee 4 already has a legacy first payment, pending bonus
            tariff = Tariffs(core, manual_review_enabled=True)
            g = Growth(core)
            item = tariff.create(1, "Тестовый тариф", 10, 12500)
            item = tariff.set_status(1,item["id"],item["version"],"published")
            first = tariff.request(5,item["id"],item["version"])
            with pytest.raises(TariffError):
                await tariff.approve(1,first["id"],"receipt-14")
            assert core.operation_state(f"purchase:{first['id']}") is None
            first = await tariff.approve(1,first["id"],"confirmed-payment-5")
            assert first["state"] == "approved"
            assert g.payment(1,5)["order_id"] == first["id"]
            assert g.payment(1,4)["order_id"] is None
            assert g.referral_stats(3) == (3,2,1)
            assert core.expires(3) == 1_800_000_000+7*86400
            # Paid order finalization issues this bonus automatically and replay
            # neither resets the first payment nor increases the credited duration.
            with pytest.raises(ReviewError):
                await g.reward(2,5)
            await tariff.approve(1,first["id"],"confirmed-payment-5")
            assert core.expires(3) == 1_800_000_000+7*86400
            await g.reward(2,4)
            assert g.referral_stats(3) == (3,2,2)
            assert core.expires(3) == 1_800_000_000+14*86400
            # A second paid order for invitee 5 still extends their subscription,
            # but its approval can't issue another inviter reward.
            second = tariff.request(5,item["id"],item["version"])
            await tariff.approve(2,second["id"],"confirmed-second-payment-5")
            assert core.expires(5) == 1_800_000_000+20*86400
            assert g.payment(1,5)["order_id"] == first["id"] and g.rewarded_count(3)==2
        finally:
            core.close()
    asyncio.run(run())
