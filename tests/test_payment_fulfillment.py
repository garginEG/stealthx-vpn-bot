"""Provider-confirmed renewal and recovery through real Telegram update handlers."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from aiogram import Bot
from aiogram.types import Update

from commercial.bot import dispatcher
from commercial.core import CommercialCore, CommercialSettings, DAY, Pending
from commercial.tariffs import Tariffs
from test_commercial_client import Session
from test_commercial_tariffs import FakeProvider, publish


ADMIN, INVITER, BUYER = 1, 3, 4
NOW = 1800000000


class FlakySession(Session):
    unavailable = False

    async def make_request(self, bot, method, timeout=None):
        if self.unavailable and method.__api_method__ == 'sendMessage':
            raise RuntimeError('Synthetic notification outage')
        return await super().make_request(bot, method, timeout)


def new_core(tmp_path, provider, clock):
    return CommercialCore(CommercialSettings(frozenset({ADMIN}), tmp_path/'family.db',
                                             max_days=90), provider, lambda: clock[0])


def new_bot(session=None):
    return Bot('123456:synthetic-test-only', session=session or Session())


def new_order(t, price=19000, days=30):
    plan = publish(t, price=price, days=days)
    row = t.request(BUYER, plan['id'], plan['version'])
    p = t.checkout.begin(BUYER,row['id'],'xtr')
    return row['id'], dict(currency='XTR', total_amount=p['amount'], invoice_payload=p['payload'])


async def pre(dp, bot, data, n=1):
    actor = {'id': BUYER, 'is_bot': False, 'first_name': 'Test'}
    query = {'from': actor, 'id': f'pre-{n}', **data}
    await dp.feed_update(bot,Update.model_validate(dict(update_id=n,pre_checkout_query=query)))
    assert bot.session.sent[-1].__api_method__ == 'answerPreCheckoutQuery'
    return bot.session.sent[-1].ok


async def paid(dp, bot, data, n=2, charge='payment-one'):
    actor = {'id': BUYER, 'is_bot': False, 'first_name': 'Test'}
    message = {'from': actor, 'message_id': n, 'date': NOW, 'chat': {'id':BUYER,'type':'private'},
               'successful_payment': dict(**data, telegram_payment_charge_id=charge,
                                          provider_payment_charge_id='')}
    await dp.feed_update(bot,Update.model_validate(dict(update_id=n,message=message)))


def notifications(bot):
    return [m.text for m in bot.session.sent if m.__api_method__ == 'sendMessage'
            and 'Оплата подтверждена' in m.text]


def test_stars_renewal_adds_frozen_days_and_preserves_link(tmp_path, monkeypatch):
    monkeypatch.setenv('CRYPTO_PAY_ENABLED','0')
    monkeypatch.setenv('COMMERCIAL_MANUAL_PAYMENT_REVIEW','0')

    async def run():
        provider, clock = FakeProvider(), [NOW]
        c, bot = new_core(tmp_path,provider,clock),new_bot()
        dp = dispatcher(c)
        try:
            c.register(INVITER)
            c.register(BUYER,referrer=INVITER)
            await c.grant(ADMIN,BUYER,5)
            link = c.own_link(BUYER)
            t = Tariffs(c)
            rid,data = new_order(t)
            assert await pre(dp,bot,data)
            assert c.expires(BUYER) == NOW+5*DAY and not c.expires(INVITER)
            # A different amount is never a payment for this frozen invoice.
            await paid(dp,bot,dict(data,total_amount=data['total_amount']+1),n=2,charge='wrong')
            assert t.order(BUYER,rid)['state'] == 'pending'
            await paid(dp,bot,data,n=3)
            assert t.order(BUYER,rid)['state'] == 'approved'
            assert c.expires(BUYER) == NOW+35*DAY
            assert c.own_link(BUYER) == link
            assert c.expires(INVITER) == NOW+7*DAY
            assert t.growth.payment(ADMIN,BUYER)['state'] == 'rewarded'
            assert len(notifications(bot)) == 1
            assert 'Подписка продлена до' in notifications(bot)[0]
            assert datetime.fromtimestamp(NOW+35*DAY, timezone(timedelta(hours=3))).strftime(
                '%d.%m.%Y %H:%M МСК') in notifications(bot)[0]
            grants = list(provider.issued)
            await paid(dp,bot,data,n=4)
            await c.checkout.sweep(bot)
            assert provider.issued == grants and len(notifications(bot)) == 1
            # A second purchase is another paid order, not a second referral bonus.
            rid2,data2 = new_order(t,days=7)
            assert await pre(dp,bot,data2,n=5)
            await paid(dp,bot,data2,n=6,charge='payment-two')
            assert t.order(BUYER,rid2)['state'] == 'approved'
            assert c.expires(BUYER) == NOW+42*DAY
            assert c.own_link(BUYER) == link
            assert c.expires(INVITER) == NOW+7*DAY
            # Historical receipts confirm an already-completed order, not
            # current active access after a later expiration.
            clock[0] += 50*DAY
            assert await c.checkout.check(rid)
            await c.checkout.notify(bot,rid,interactive=True)
            assert 'заказ выполнен' in notifications(bot)[-1]
            assert 'активна до' not in notifications(bot)[-1]
        finally:
            c.close()
            await dp.storage.close()
            await bot.session.close()
    asyncio.run(run())


def test_paid_review_auto_recovers_across_restart(tmp_path):
    async def run():
        provider, clock = FakeProvider(), [NOW]
        c, bot = new_core(tmp_path,provider,clock),new_bot()
        dp = dispatcher(c)
        try:
            c.register(BUYER)
            t = Tariffs(c)
            rid,data = new_order(t)
            assert await pre(dp,bot,data)
            # Another operation gets stuck before checkout succeeds. The
            # purchase has no grant yet but its payment must be kept.
            provider.fail_issue = True
            with pytest.raises(Pending):
                await c.grant(ADMIN,BUYER,5)
            await paid(dp,bot,data)
            assert t.order(BUYER,rid)['state'] == 'review'
            assert t.checkout.get(rid)['charge']
            assert not notifications(bot)
            assert c.operation_state(f'purchase:{rid}') is None
        finally:
            c.close()
            await dp.storage.close()
            await bot.session.close()

        provider.fail_issue = False
        c, bot = new_core(tmp_path,provider,clock),new_bot()
        dp = dispatcher(c)
        try:
            assert await c.reconcile() == 0
            link = c.own_link(BUYER)
            assert link and c.expires(BUYER) == NOW+5*DAY
            await c.checkout.sweep(bot)
            t = Tariffs(c)
            assert t.order(BUYER,rid)['state'] == 'approved'
            assert c.expires(BUYER) == NOW+35*DAY and c.own_link(BUYER) == link
            assert len(notifications(bot)) == 1 and 'Подписка продлена до' in notifications(bot)[0]
            assert c.db.execute('SELECT status FROM checkout_notices WHERE rid=?',(rid,)).fetchone()[0] == 'sent'
            grants = list(provider.issued)
            await c.checkout.sweep(bot)
            assert provider.issued == grants and len(notifications(bot)) == 1
        finally:
            c.close()
            await dp.storage.close()
            await bot.session.close()
    asyncio.run(run())


def test_confirmed_issuance_and_notice_retry_are_independent(tmp_path):
    async def run():
        provider, clock = FakeProvider(), [NOW]
        c, bot = new_core(tmp_path,provider,clock),new_bot(FlakySession())
        dp = dispatcher(c)
        try:
            c.register(BUYER)
            t = Tariffs(c)
            rid,data = new_order(t)
            assert await pre(dp,bot,data)
            provider.fail_issue = True
            await paid(dp,bot,data)
            assert t.order(BUYER,rid)['state'] == 'crediting'
            assert c.operation_state(f'purchase:{rid}') == 'pending'
            assert not notifications(bot) and not c.own_link(BUYER)
            provider.fail_issue = False
            bot.session.unavailable = True
            await c.checkout.sweep(bot)
            assert t.order(BUYER,rid)['state'] == 'approved'
            assert c.expires(BUYER) == NOW+30*DAY and c.own_link(BUYER)
            assert c.db.execute('SELECT status FROM checkout_notices WHERE rid=?',(rid,)).fetchone()[0] == 'pending'
            grants = list(provider.issued)
            bot.session.unavailable = False
            await c.checkout.sweep(bot)
            await c.checkout.sweep(bot)
            await paid(dp,bot,data,n=3)
            assert provider.issued == grants and c.expires(BUYER) == NOW+30*DAY
            assert len(notifications(bot)) == 1 and 'Подписка активна до' in notifications(bot)[0]
        finally:
            c.close()
            await dp.storage.close()
            await bot.session.close()
    asyncio.run(run())


def test_stars_precheckout_rechecks_already_changed_subscription_limit(tmp_path):
    async def run():
        provider, clock = FakeProvider(), [NOW]
        c, bot = new_core(tmp_path,provider,clock),new_bot()
        dp = dispatcher(c)
        try:
            c.register(BUYER)
            t = Tariffs(c)
            rid,data = new_order(t,days=30)
            await c.grant(ADMIN,BUYER,75)
            assert not await pre(dp,bot,data)
            assert not t.checkout.get(rid)['invoice']
            assert t.order(BUYER,rid)['state'] == 'pending'
            assert c.expires(BUYER) == NOW+75*DAY
        finally:
            c.close()
            await dp.storage.close()
            await bot.session.close()
    asyncio.run(run())


def test_notification_schema_migration_does_not_replay_historic_orders(tmp_path):
    async def run():
        provider, clock = FakeProvider(), [NOW]
        c, bot = new_core(tmp_path,provider,clock),new_bot()
        dp = dispatcher(c)
        try:
            c.register(BUYER)
            t = Tariffs(c)
            rid,data = new_order(t)
            assert await pre(dp,bot,data)
            await paid(dp,bot,data)
            assert t.order(BUYER,rid)['state'] == 'approved'
            expiry = c.expires(BUYER)
            grants = list(provider.issued)
            # Simulate the former schema at upgrade: the actual historic
            # paid order is preserved; only our new auxiliary table is absent.
            c.db.execute('DROP TABLE checkout_notices')
        finally:
            c.close()
            await dp.storage.close()
            await bot.session.close()

        c, bot = new_core(tmp_path,provider,clock),new_bot()
        dp = dispatcher(c)
        try:
            await c.checkout.sweep(bot)
            await paid(dp,bot,data,n=3)
            assert Tariffs(c).order(BUYER,rid)['state'] == 'approved'
            assert c.expires(BUYER) == expiry and provider.issued == grants
            assert not notifications(bot)
            assert c.db.execute('SELECT count(*) FROM checkout_notices').fetchone()[0] == 0
        finally:
            c.close()
            await dp.storage.close()
            await bot.session.close()
    asyncio.run(run())


def test_existing_crypto_invoice_can_reconcile_with_new_crypto_disabled(tmp_path, monkeypatch):
    async def run():
        monkeypatch.setenv('CRYPTO_PAY_TOKEN','synthetic-test-only')
        monkeypatch.setenv('CRYPTO_PAY_ENABLED','1')
        provider, clock = FakeProvider(), [NOW]
        c, bot = new_core(tmp_path,provider,clock),new_bot()
        try:
            c.register(BUYER)
            t = Tariffs(c)
            plan = publish(t)
            r = t.request(BUYER,plan['id'],plan['version'])
            p = t.checkout.begin(BUYER,r['id'],'crypto')
            item = dict(invoice_id=123,bot_invoice_url='https://t.me/test',status='paid')
            async def api(action,**args):
                if action == 'createInvoice':
                    item.update(args)
                    return item
                assert action == 'getInvoices'
                return dict(items=[item])
            t.checkout.api = api
            await t.checkout.create_crypto(p)
            monkeypatch.setenv('CRYPTO_PAY_ENABLED','0')
            newer = Tariffs(c).checkout
            newer.api = api
            assert 'crypto' not in newer.methods(r['price_minor'])
            await newer.sweep(bot)
            await newer.sweep(bot)
            assert t.order(BUYER,r['id'])['state'] == 'approved'
            assert c.expires(BUYER) == NOW+30*DAY
            assert len(provider.issued) == 1 and len(notifications(bot)) == 1
        finally:
            c.close()
            await bot.session.close()
    asyncio.run(run())
