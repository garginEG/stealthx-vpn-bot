"""User journeys through commercial.bot.dispatcher, with a fake Telegram session and local DBs."""
import asyncio

import pytest

from commercial.core import CommercialCore
from commercial.tariffs import Tariffs
from test_commercial_end_to_end import ADMIN, FRIEND, Feed, Stack, callbacks, refuse_network, settings


def output(updates):
    return ' '.join((getattr(update, 'text', None) or '') for update in updates)


def button(updates, prefix):
    return next(value for value in callbacks(updates) if value.startswith(prefix))


async def follow(feed, uid, updates, prefix):
    return await feed.send(uid, cb=button(updates, prefix))


def test_admin_tariff_wizard_publish_and_tagged_legacy_admin(tmp_path, refuse_network):
    async def scenario():
        stack = Stack(tmp_path)
        core = CommercialCore(settings(tmp_path, enroll=True), stack.provider)
        feed = Feed(core)
        try:
            for uid in (ADMIN, FRIEND):
                await feed.send(uid, text='/start')
            # Imported private V3 subscriber is no longer in the VPN allowlist,
            # but still designated by Telegram ID as a commercial administrator.
            core.db.execute('UPDATE commercial_users SET family_only=1 WHERE uid=?', (ADMIN,))
            core.db.execute("INSERT INTO legacy.family_access(member,ref,expires,state) VALUES(?,?,1,'revoked')",
                            (ADMIN, 'synthetic-legacy-admin'))
            assert core.status(ADMIN) == 'unavailable'
            store = Tariffs(core)
            view = await feed.send(ADMIN, text='/admin')
            plans = await follow(feed, ADMIN, view, 't:admin')
            start = await follow(feed, ADMIN, plans, 't:new')
            assert 'Шаг 1' in output(start)
            assert 'Шаг 2' in output(await feed.send(ADMIN, text='Для семьи'))
            assert 'от 1 до' in output(await feed.send(ADMIN, text='0'))
            assert 'Шаг 3' in output(await feed.send(ADMIN, text='30 дней'))
            assert 'цену' in output(await feed.send(ADMIN, text='12,345')).lower()
            draft = await feed.send(ADMIN, text='199,90 ₽')
            confirm = button(draft, 't:ok:')
            await feed.send(FRIEND, cb=confirm)
            assert store.staff_catalog(ADMIN)[2] == 0
            card = await feed.send(ADMIN, cb=confirm)
            repeat = await feed.send(ADMIN, cb=confirm)
            assert 'устарело' in output(repeat)
            assert store.staff_catalog(ADMIN)[2] == 1
            row = store.staff_catalog(ADMIN)[0][0]
            assert (row['name'],row['days'],row['price_minor'],row['status']) == ('Для семьи',30,19990,'hidden')
            assert store.catalog(FRIEND)[2] == 0
            status = await follow(feed, ADMIN, card, 't:set:')
            await follow(feed, ADMIN, status, 't:ok:')
            customer = await feed.send(FRIEND, cb='t:customer')
            assert f"t:choose:{row['id']}:2" in callbacks(customer)
            assert core.own_link(ADMIN) is None and not stack.native.calls
        finally:
            await feed.close()
            core.close()
            await stack.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('limited', [True, False])
def test_admin_promo_wizard_limits_replay_and_customer_quote(tmp_path, refuse_network, limited):
    async def scenario():
        stack = Stack(tmp_path)
        core = CommercialCore(settings(tmp_path, enroll=True), stack.provider)
        feed = Feed(core)
        try:
            for uid in (ADMIN, FRIEND):
                await feed.send(uid, text='/start')
            store = Tariffs(core)
            plan = store.create(ADMIN, 'Месяц', 30, 20000)
            plan = store.set_status(ADMIN,plan['id'],plan['version'],'published')
            admin = await feed.send(ADMIN,text='/admin')
            offers = await follow(feed,ADMIN,admin,'t:admin')
            form = await follow(feed,ADMIN,offers,'p:new')
            assert 'Шаг 1' in output(form)
            assert 'латинские' in output(await feed.send(ADMIN,text='Я'))
            assert 'Шаг 2' in output(await feed.send(ADMIN,text='winter30'))
            assert 'от 1 до 100' in output(await feed.send(ADMIN,text='101%'))
            third = await feed.send(ADMIN,text='30 %')
            if limited:
                fourth = await feed.send(ADMIN,text='2')
                preview = await feed.send(ADMIN,text='7 дней')
            else:
                fourth = await follow(feed,ADMIN,third,'p:skip:limit:')
                preview = await follow(feed,ADMIN,fourth,'p:skip:days:')
            save = button(preview,'p:save:')
            await feed.send(FRIEND,cb=save)
            assert store.promos.pages(ADMIN,0)[2] == 0
            assert 'WINTER30' in output(await feed.send(ADMIN,cb=save))
            await feed.send(ADMIN,cb=save)
            rs,_,total = store.promos.pages(ADMIN,0)
            assert total == 1 and rs[0]['max_uses'] == (2 if limited else 0)
            assert bool(rs[0]['expires']) == limited
            if limited: assert rs[0]['expires']-rs[0]['created'] == 7*86400
            customer = await feed.send(FRIEND,cb='t:customer')
            chosen = await follow(feed,FRIEND,customer,'t:choose:')
            await follow(feed,FRIEND,chosen,'t:promo:')
            quote = await feed.send(FRIEND,text='Winter30')
            assert '140,00 ₽' in output(quote) and 'WINTER30' in output(quote)
            await feed.send(ADMIN,cb='p:new')
            assert 'уже существует' in output(await feed.send(ADMIN,text='winter30'))
            assert 'Шаг 2' in output(await feed.send(ADMIN,text='OTHER'))
            await feed.send(ADMIN,cb='p:list:0')
            await feed.send(ADMIN,text='25')
            assert store.promos.pages(ADMIN,0)[2] == 1 and not stack.native.calls
        finally:
            await feed.close()
            core.close()
            await stack.close()
    asyncio.run(scenario())


def test_incomplete_tariff_cancel_and_blocked_privilege(tmp_path, refuse_network):
    async def scenario():
        stack=Stack(tmp_path)
        core=CommercialCore(settings(tmp_path,enroll=True),stack.provider)
        feed=Feed(core)
        try:
            for uid in (ADMIN,FRIEND):
                await feed.send(uid,text='/start')
            store=Tariffs(core)
            for cb in ('t:new','p:new'):
                assert not any('Шаг' in (getattr(m,'text',None) or '') for m in await feed.send(FRIEND,cb=cb))
            await feed.send(ADMIN,cb='t:new')
            await feed.send(ADMIN,text='Черновик')
            await feed.send(ADMIN,text='/cancel')
            await feed.send(ADMIN,text='30')
            assert store.staff_catalog(ADMIN)[2]==0
            await feed.send(ADMIN,cb='p:new')
            await feed.send(ADMIN,text='SECRET')
            core.db.execute('UPDATE commercial_users SET blocked=1 WHERE uid=?',(ADMIN,))
            await feed.send(ADMIN,text='99')
            for cb in ('t:new','p:new'):
                assert 'Шаг' not in output(await feed.send(ADMIN,cb=cb))
            assert not core.db.execute('SELECT 1 FROM promo_codes').fetchone()
            assert not stack.native.calls
        finally:
            await feed.close()
            core.close()
            await stack.close()
    asyncio.run(scenario())
