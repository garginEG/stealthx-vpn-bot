"""Public Telegram-shaped updates, SQLite + synthetic provider. Never use live credentials."""
import asyncio
from itertools import count
from contextlib import contextmanager

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import Update

from commercial.admin import admin_router
from commercial.core import CommercialCore, CommercialSettings


class Telegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.sent.append(method)
        return True

    async def stream_content(self, *args, **kwargs):
        if False:
            yield b''


class Provider:
    def __init__(self):
        self.issued = []
        self.revoked = []
        self.fail_issue = False
        self.fail_revoke = False

    async def issue(self, ref, until):
        self.issued.append((ref, until))
        await asyncio.sleep(0)
        if self.fail_issue:
            raise TimeoutError('secret-test-do-not-disclose')
        return 'https://test.invalid/secret-test-do-not-disclose/' + ref

    async def revoke(self, ref):
        self.revoked.append(ref)
        if self.fail_revoke:
            raise TimeoutError('secret-test-do-not-disclose')


@contextmanager
def rig(tmp, provider=None):
    provider = provider or Provider()
    cfg = CommercialSettings(frozenset({101,102}), frozenset({201}), tmp / 'family.sqlite3', True, True, 90)
    core = CommercialCore(cfg, provider, clock=lambda: 1750000000)
    core.register(201, 'EgClient', 'Егор')
    dp = Dispatcher()
    dp.include_router(admin_router(core))
    seq = count(1)
    bot = Bot('123456:mock_admin_test', session=Telegram())

    async def event(uid=101, *, cb=None, text=None, group=False, other=None):
        n = next(seq)
        actor = {'id':uid, 'is_bot':False, 'first_name':'T'}
        chat = {'id': -1 if group else (other or uid), 'type':'group' if group else 'private'}
        original = {'date':1700000000, 'message_id':n, 'chat':chat, 'from':actor, 'text':text or 'M'}
        payload = {'update_id':n}
        if cb:
            payload['callback_query'] = {'id':str(n), 'from':actor, 'message':original, 'data':cb, 'chat_instance':'X'}
        else:
            payload['message'] = original
        bot.session.sent.clear()
        await dp.feed_update(bot, Update.model_validate(payload, context={'bot':bot}))
        seen = list(bot.session.sent)
        assert 'secret-test-do-not-disclose' not in str(seen)
        return seen

    try:
        yield core, provider, event
    finally:
        core.close()


def buttons(res):
    return {b.text:b.callback_data for row in res[-1].reply_markup.inline_keyboard for b in row}


def test_directory_search_and_private_boundaries(tmp_path):
    async def run():
        with rig(tmp_path) as (core, _, event):
            for uid in range(211, 229):
                core.register(uid, 'user' + str(uid), 'Читатель')
            assert not await event(201, text='/admin')
            assert not await event(101, text='/admin', group=True)
            assert not await event(101, text='/admin', other=201)
            assert len(await event(201, cb='a:p:0')) == 1
            assert len(await event(101, cb='a:p:0', group=True)) == 1
            admin = await event(text='/admin')
            assert buttons(admin)['Обращения'] == 's:admin'
            assert buttons(admin)['Переносы'] == 'm:admin'
            assert buttons(admin)['Реферальные начисления'] == 'r:admin'
            core.register(500, 'Invited', 'Приглашённый', 201)
            assert buttons(await event(cb='a:u:500'))['Подтвердить первую оплату'] == 'r:pay:500'
            page, listed = 0, []
            while True:
                result = await event(cb=f'a:p:{page}')
                actions = buttons(result)
                listed.extend(int(v.split(':')[2]) for v in actions.values() if v.startswith('a:u:'))
                if 'Далее' not in actions:
                    break
                page += 1
            assert len(set(listed)) == core.count_users() == len(listed)
            await event(cb='a:search')
            assert not await event(201, text='201')
            assert 'Не нашёл' in (await event(text='404'))[-1].text
            found = await event(text='@egclient')
            assert '@EgClient · 201' in found[-1].text and 'Выдать подписку' in buttons(found)
            assert not await event(text='201')
            await event(cb='a:search')
            assert 'Управление STEALTHX' in (await event(text='/cancel'))[-1].text
            assert not await event(text='201')
    asyncio.run(run())


def test_grant_extend_limit_and_replay_after_restart(tmp_path):
    async def run():
        with rig(tmp_path) as (core, p, event):
            await event(cb='a:custom:201')
            assert 'от 1 до 90' in (await event(text='999'))[-1].text
            confirm = buttons(await event(text='15'))['Подтвердить']
            assert core.status(201) == 'none'
            assert 'недоступно' in (await event(102, cb=confirm))[-1].text
            assert len(await event(201, cb=confirm)) == 1 and not p.issued
            first = await event(cb=confirm)
            assert 'Срок подписки обновлён' in first[-1].text and len(p.issued)==1
            initial = core.expires(201)
            assert 'Продлить' in buttons(first)
        with rig(tmp_path,p) as (core, _, event):
            assert 'уже закрыт' in (await event(cb=confirm))[-1].text
            assert core.expires(201) == initial and len(p.issued)==1
            another = buttons(await event(cb='a:days:201:7'))['Подтвердить']
            stale = buttons(await event(cb='a:days:201:7'))['Подтвердить']
            await event(cb=another)
            assert core.expires(201)==initial+7*86400
            await event(cb=stale)
            assert core.expires(201)==initial+7*86400 and len(p.issued)==2
            assert 'до 68' in (await event(cb='a:custom:201'))[-1].text
            res=await event(text='70')
            assert 'до 68' in res[-1].text
    asyncio.run(run())


def test_revoke_block_unblock_and_cancel(tmp_path):
    async def run():
        with rig(tmp_path) as (core, p, event):
            assert 'Подтвердить' not in buttons(await event(cb='a:req:block:101'))
            await core.grant(101,201,3,operation_id='fixture')
            revoke = buttons(await event(cb='a:req:revoke:201'))
            assert core.status(201)=='active'
            await event(cb=revoke['Отмена'])
            await event(cb=revoke['Подтвердить'])
            assert core.status(201)=='active'
            revoke = buttons(await event(cb='a:req:revoke:201'))
            result=await event(cb=revoke['Подтвердить'])
            assert 'Подписка отключена' in result[-1].text and len(p.revoked)==1
            await core.grant(101,201,3,operation_id='fixture:2')
            await event(cb=revoke['Подтвердить'])
            assert core.status(201)=='active' and len(p.revoked)==1
            block = buttons(await event(cb='a:req:block:201'))['Подтвердить']
            result = await event(cb=block)
            assert 'Аккаунт заблокирован.' in result[-1].text and core.own_link(201) is None
            assert 'Выдать подписку' not in buttons(result) and 'Разблокировать' in buttons(result)
            unblock = buttons(await event(cb='a:req:unblock:201'))['Подтвердить']
            result = await event(cb=unblock)
            assert 'Блокировка снята' in result[-1].text and core.status(201)=='revoked'
            await event(cb=block)
            assert not core.user(201)['blocked'] and len(p.revoked)==2
    asyncio.run(run())


def test_provider_pending_no_false_success_and_expired_confirmation(tmp_path):
    async def run():
        with rig(tmp_path) as (core, p, event):
            yes = buttons(await event(cb='a:days:201:7'))['Подтвердить']
            core.db.execute('UPDATE commercial_admin_actions SET created=0')
            assert 'устарело' in (await event(cb=yes))[-1].text and not p.issued
            yes = buttons(await event(cb='a:days:201:7'))['Подтвердить']
            p.fail_issue = True
            response = await event(cb=yes)
            assert 'не подтверждено' in response[-1].text and 'Срок подписки обновлён' not in response[-1].text
            assert core.own_link(201) is None and len(p.issued)==1
            await event(cb=yes)
            assert len(p.issued)==1
            p.fail_issue = False
            await core.reconcile()
            assert core.status(201)=='active'
            yes = buttons(await event(cb='a:req:block:201'))['Подтвердить']
            p.fail_revoke = True
            res = await event(cb=yes)
            assert 'не подтверждено' in res[-1].text and core.own_link(201) is None
            assert 'Отключение на сервере ожидает подтверждения' in res[-1].text
            assert 'Разблокировать' not in buttons(res)
            rejected = await event(cb='a:req:unblock:201')
            assert 'Подтвердить' not in buttons(rejected) and core.user(201)['blocked']
            p.fail_revoke = False
            await core.reconcile()
            assert 'Разблокировать' in buttons(await event(cb='a:u:201'))
    asyncio.run(run())
