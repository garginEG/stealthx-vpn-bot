"""Private dispatcher, in-memory Telegram transport and a synthetic VPN provider."""
import asyncio

from commercial.admin import send_grant_notices
from commercial.core import CommercialCore, CommercialSettings
from commercial.payments import Checkout
from commercial.tariffs import Tariffs
from test_commercial_core import FakeProvider
from test_commercial_end_to_end import ADMIN, FRIEND, Feed, callbacks


def button(messages, prefix):
    return next(x for x in callbacks(messages) if x.startswith(prefix))


def test_broadcast_with_twelve_customers(tmp_path):
    async def run():
        core = CommercialCore(CommercialSettings(frozenset({ADMIN}),tmp_path/'db'),FakeProvider())
        feed = Feed(core)
        try:
            assert 'x:test' in callbacks(await feed.send(ADMIN,cb='x:bc'))
            await feed.send(ADMIN,cb='x:test')
            preview = await feed.send(ADMIN,text='Частный тест')
            assert preview[0].chat_id==ADMIN and preview[0].text=='Частный тест'
            customers = list(range(400,412))
            for uid in customers:
                core.register(uid)
                await feed.send(uid,cb='x:on')
            await feed.send(ADMIN,cb='x:test')
            preview = await feed.send(ADMIN,photo=True)
            assert all(x.chat_id==ADMIN for x in preview)
            assert preview[0].__api_method__=='sendPhoto'
            assert not any(b.startswith('x:send:') for b in callbacks(preview))
            await feed.send(ADMIN,cb='x:seg:all')
            draft = await feed.send(ADMIN,photo=True)
            assert all(x.chat_id==ADMIN for x in draft)
            confirm = button(draft,'x:send:')
            result = await feed.send(ADMIN,cb=confirm)
            assert [x.chat_id for x in result if x.__api_method__=='sendPhoto']==customers
            replay = await feed.send(ADMIN,cb=confirm)
            assert not any(x.__api_method__=='sendPhoto' for x in replay)
        finally:
            await feed.close()
            core.close()
    asyncio.run(run())


def test_extension_notice_and_delayed_confirmation(tmp_path):
    async def run():
        provider = FakeProvider()
        core = CommercialCore(CommercialSettings(frozenset({ADMIN}),tmp_path/'db'),provider)
        core.register(FRIEND)
        feed = Feed(core)
        try:
            await core.grant(ADMIN,FRIEND,1,'seed')
            yes = button(await feed.send(ADMIN,cb=f'a:days:{FRIEND}:21'),'a:yes:')
            result = await feed.send(ADMIN,cb=yes)
            notices = [x for x in result if getattr(x,'chat_id',None)==FRIEND]
            assert len(notices)==1 and 'продлена на 21 день' in notices[0].text
            assert 'МСК' in notices[0].text
            assert not any(getattr(x,'chat_id',None)==FRIEND for x in await feed.send(ADMIN,cb=yes))
            provider.fail_issue=True
            yes = button(await feed.send(ADMIN,cb=f'a:days:{FRIEND}:12'),'a:yes:')
            assert not any(getattr(x,'chat_id',None)==FRIEND for x in await feed.send(ADMIN,cb=yes))
            provider.fail_issue=False
            await core.reconcile()
            feed.bot.session.sent.clear()
            for _ in range(2):
                await send_grant_notices(core,feed.bot)
            assert len(feed.bot.session.sent)==1
            assert 'продлена на 12 дней' in feed.bot.session.sent[0].text
        finally:
            await feed.close()
            core.close()
    asyncio.run(run())


def test_quote_both_methods_and_rate_change(tmp_path,monkeypatch):
    monkeypatch.setenv('STAR_KOPECKS','0')
    monkeypatch.setenv('CRYPTO_PAY_ENABLED','1')
    monkeypatch.setenv('CRYPTO_PAY_TOKEN','fake')
    invoices = []
    async def api(self,method,**params):
        if method=='getMe':
            return dict(app_id=1)
        assert method=='createInvoice'
        invoices.append(params)
        return dict(invoice_id=54,bot_invoice_url='https://t.me/test')
    monkeypatch.setattr(Checkout,'api',api)
    async def run():
        core = CommercialCore(CommercialSettings(frozenset({ADMIN}),tmp_path/'db'),FakeProvider())
        feed = Feed(core)
        try:
            await feed.send(FRIEND,text='/start')
            t = Tariffs(core)
            item = t.create(ADMIN,'Месяц',30,19000)
            item = t.set_status(ADMIN,item['id'],item['version'],'published')
            choose = f"t:choose:{item['id']}:{item['version']}"
            offer = await feed.send(FRIEND,cb=choose)
            assert '103 XTR' in str(offer[-1].reply_markup)
            assert 't:crypto-test' in callbacks(await feed.send(ADMIN,cb='t:settings'))
            assert 'подтвердил подключение' in (await feed.send(ADMIN,cb='t:crypto-test'))[-1].text
            await feed.send(FRIEND,cb='t:rate')
            assert t.checkout.rate==185
            offer = await feed.send(FRIEND,cb=choose)
            old = button(offer,'t:buy:xtr:')
            await feed.send(ADMIN,cb='t:rate')
            confirm = button(await feed.send(ADMIN,text='2,00'),'t:ok:')
            await feed.send(ADMIN,cb=confirm)
            assert Tariffs(core).checkout.rate==200
            assert 'изменился' in (await feed.send(FRIEND,cb=old))[-1].text
            assert t.history(FRIEND)[2]==0
            t.promos.create(ADMIN,'HALF',50)
            await feed.send(FRIEND,cb=choose.replace('choose','promo'))
            offer = await feed.send(FRIEND,text='HALF')
            assert '48 XTR' in str(offer[-1].reply_markup)
            checkout = button(offer,'t:buy:crypto:')
            result = await feed.send(FRIEND,cb=checkout)
            assert invoices[0]['fiat']=='RUB' and invoices[0]['amount']=='95.00'
            assert '95,00 ₽' in result[-1].text and 'pay:check:1' in callbacks(result)
            await feed.send(FRIEND,cb=checkout)
            assert len(invoices)==1 and not core.own_link(FRIEND)
        finally:
            await feed.close()
            core.close()
    asyncio.run(run())
