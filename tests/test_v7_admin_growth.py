"""Public dispatcher tests. Telegram and the access provider are in-memory fakes."""
import asyncio

from commercial.admin import date
from commercial.core import CommercialCore
from commercial.growth import Growth
from commercial.tariffs import Tariffs
from test_commercial_admin import Provider
from test_commercial_end_to_end import ADMIN, DAY, FRIEND, MEMBER, Feed, callbacks, settings


def action(sent, prefix):
    found = [cb for cb in callbacks(sent) if cb.startswith(prefix)]
    assert len(found) == 1, (prefix, found)
    return found[0]


def test_admin_add_days_from_home_active_and_expired(tmp_path):
    async def run():
        now = [1_800_000_000]
        provider = Provider()
        core = CommercialCore(settings(tmp_path, enroll=True, issue=True), provider, clock=lambda: now[0])
        feed = Feed(core)
        try:
            core.register(FRIEND, 'clientName', 'Test')
            await core.grant(ADMIN, FRIEND, 10, 'fixture:active')
            start = core.expires(FRIEND)
            now[0] += DAY + 12345

            async def begin(search):
                menu = await feed.send(ADMIN, text='/admin')
                await feed.send(ADMIN, cb=action(menu, 'a:extend'))
                return await feed.send(ADMIN, text=search)

            options = await begin('@clientName')
            assert date(start) in options[-1].text
            preview = await feed.send(ADMIN, cb=f'a:days:{FRIEND}:7')
            assert date(start) in preview[-1].text and date(start + 7 * DAY) in preview[-1].text
            yes = action(preview, 'a:yes:')
            await feed.send(FRIEND, cb=yes)
            assert core.expires(FRIEND) == start
            await feed.send(ADMIN, cb=yes)
            await feed.send(ADMIN, cb=yes)
            assert core.expires(FRIEND) == start + 7 * DAY and len(provider.issued) == 2

            now[0] = start + 8 * DAY + 19
            assert core.status(FRIEND) == 'expired'
            options = await begin(str(FRIEND))
            assert 'момента подтверждения' in options[-1].text
            await feed.send(ADMIN, cb=action(options, 'a:custom:'))
            invalid = await feed.send(ADMIN, text='0')
            assert 'от 1 до' in invalid[-1].text
            preview = await feed.send(ADMIN, text='4')
            assert date(now[0] + 4 * DAY) in preview[-1].text
            await feed.send(ADMIN, cb=action(preview, 'a:yes:'))
            assert core.expires(FRIEND) == now[0] + 4 * DAY
            assert len(provider.revoked) == 1 and len(provider.issued) == 3
        finally:
            await feed.close()
            core.close()
    asyncio.run(run())


def test_first_confirmed_paid_order_rewards_inviter_once_in_telegram(tmp_path, monkeypatch):
    monkeypatch.setenv('COMMERCIAL_MANUAL_PAYMENT_REVIEW', '1')
    async def run():
        now = 1_800_000_000
        core = CommercialCore(settings(tmp_path, enroll=True, issue=True), Provider(), clock=lambda: now)
        feed = Feed(core)
        try:
            await feed.send(MEMBER, text='/start')
            panel = (await feed.send(MEMBER, cb='r:menu'))[-1]
            copied = [b.copy_text.text for r in panel.reply_markup.inline_keyboard for b in r if b.copy_text]
            assert copied == [f'https://t.me/SyntheticTestBot?start=ref_{MEMBER}']
            await feed.send(FRIEND, text=f'/start ref_{MEMBER}')
            assert core.user(FRIEND)['referrer'] == MEMBER
            growth = Growth(core)
            await core.grant(ADMIN, FRIEND, 2, 'free:manual')
            assert growth.payment(ADMIN, FRIEND) is None
            before = max(now, core.expires(MEMBER) or 0)
            tariffs = Tariffs(core, manual_review_enabled=True)
            plan = tariffs.create(ADMIN, 'Private QA', 5, 13000)
            plan = tariffs.set_status(ADMIN, plan['id'], plan['version'], 'published')
            for n in range(2):
                catalogue = await feed.send(FRIEND, cb='t:customer')
                order = await feed.send(FRIEND, cb=action(catalogue, 't:choose:'))
                invoice = (await feed.send(FRIEND, cb=action(order, 't:buy:xtr:')))[-1]
                assert invoice.currency == 'XTR' and not tariffs.queue(ADMIN)[0]
                if n == 0:
                    assert growth.payment(ADMIN, FRIEND) is None
                    assert (core.expires(MEMBER) or now) == before
                from aiogram.types import Update
                actor = {'id':FRIEND,'is_bot':False,'first_name':'Test'}
                payment = dict(currency='XTR', total_amount=invoice.prices[0].amount, invoice_payload=invoice.payload)
                pre = {'id':f'pre-{n}','from':actor,**payment}
                await feed.dp.feed_update(feed.bot, Update.model_validate(dict(update_id=800+n,pre_checkout_query=pre)))
                assert feed.bot.session.sent[-1].ok
                msg = dict(message_id=500+n,date=now,chat=dict(type='private',id=FRIEND),**{'from':actor},
                           successful_payment=dict(**payment, telegram_payment_charge_id=f'test-{n}',
                                                   provider_payment_charge_id=''))
                for seq in (601+n*2,602+n*2):
                    await feed.dp.feed_update(feed.bot, Update.model_validate(dict(update_id=seq,message=msg)))
                assert growth.referral_stats(MEMBER) == (1, 1, 1)
                assert core.expires(MEMBER) == before + 7 * DAY
            assert core.operation_state(f'referral:{FRIEND}') == 'done'
        finally:
            await feed.close()
            core.close()
    asyncio.run(run())
