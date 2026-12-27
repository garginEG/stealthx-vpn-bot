import asyncio
import os
import time
from dataclasses import replace

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import Update

from family.bot import Access, Busy, Pending, Settings, dispatcher


class Fake:
    def __init__(self):
        self.issued = []
        self.revoked = []
        self.fail_issue = self.fail_revoke = self.collision = False

    async def issue(self, ref, expiry):
        self.issued.append((ref, expiry))
        await asyncio.sleep(0)
        if self.fail_issue: raise RuntimeError('vendor-secret-never-forwarded')
        return 'https://example.invalid/s/' + ('collision' if self.collision else ref)

    async def revoke(self, ref):
        self.revoked.append(ref)
        if self.fail_revoke: raise RuntimeError('private-provider-error')

    async def close(self): pass


@pytest.fixture
def setup(tmp_path):
    cfg = Settings(frozenset({101}), frozenset({202,303}), tmp_path/'family.sqlite3')
    p = Fake()
    return cfg,p


def test_concurrent_idempotent_and_per_member(setup):
    async def scenario():
        cfg,p=setup
        a=Access(cfg,p)
        try:
            assert set(await asyncio.gather(a.grant(101,202), a.grant(101,202))) == {'issued','existing'}
            await a.grant(101,303)
            assert len(p.issued)==2
            x,y=a.own_link(202),a.own_link(303)
            assert x and y and x!=y and a.own_link(101) is None
            assert a.own_link(404) is None
            with pytest.raises(PermissionError): await a.grant(202,202)
            with pytest.raises(PermissionError): await a.grant(101,404)
            with pytest.raises(PermissionError): await a.revoke(303,202)
            assert cfg.db_path.stat().st_mode & 0o077 == 0 if os.name!='nt' else True
            with pytest.raises(OSError): Access(cfg,p)
        finally: a.close()
        a=Access(cfg,p)
        try:
            assert a.own_link(202)==x and a.own_link(303)==y
            assert await a.grant(101,202)=='existing' and len(p.issued)==2
            assert await a.revoke(101,202)=='revoked'
            assert await a.revoke(101,202)=='inactive'
            assert a.own_link(202) is None and a.own_link(303)==y
            await a.grant(101,202)
            assert a.own_link(202)!=x
        finally: a.close()
    asyncio.run(scenario())


def test_fail_closed_recovery_and_revocation(setup):
    async def scenario():
        cfg,p=setup
        p.fail_issue=True
        a=Access(cfg,p)
        try:
            with pytest.raises(Pending,match='Issuance not confirmed'): await a.grant(101,202)
            assert a.own_link(202) is None and a.status(202)=='issuing'
        finally: a.close()
        a=Access(cfg,p)
        try:
            p.fail_issue=False
            assert await a.reconcile()==0
            assert p.issued[0] == p.issued[1] and a.own_link(202)
            p.fail_revoke=True
            with pytest.raises(Pending,match='Revocation not confirmed'): await a.revoke(101,202)
            assert a.own_link(202) is None and a.status(202)=='revoking'
            with pytest.raises(Busy): await a.grant(101,202)
            assert await a.reconcile()==1 and a.status(202)=='revoking'
        finally: a.close()
        a=Access(cfg,p)
        try:
            p.fail_revoke=False
            assert await a.reconcile()==0 and a.status(202)=='revoked'
            assert len(set(p.revoked))==1
        finally: a.close()
    asyncio.run(scenario())


def test_expiry_allowlist_changes_and_duplicate_url(setup):
    async def scenario():
        cfg,p=setup
        now=[1700000000]
        a=Access(cfg,p,lambda:now[0])
        try:
            p.collision=True
            await a.grant(101,202,days=1)
            with pytest.raises(Pending): await a.grant(101,303,days=2)
            assert a.own_link(303) is None
            now[0]+=86400
            assert a.status(202)=='expired' and a.own_link(202) is None
            p.collision=False
            await a.reconcile()
            assert a.status(202)=='revoked' and a.own_link(303)
        finally: a.close()
        a=Access(replace(cfg,allowed=frozenset({202})),p,lambda:now[0])
        try:
            assert a.own_link(303) is None
            await a.reconcile()
            assert a._row(303)['state']=='revoked'
        finally: a.close()
    asyncio.run(scenario())


class TelegramFake(BaseSession):
    def __init__(self):
        super().__init__(); self.methods=[]
    async def make_request(self, bot, method, timeout=None):
        self.methods.append(method); return True
    async def close(self): pass
    async def stream_content(self, *args, **kwargs):
        if False: yield b''


def test_actual_telegram_dispatch_private_and_admin(setup):
    async def scenario():
        cfg,p=setup
        a=Access(cfg,p)
        session=TelegramFake()
        bot=Bot('123456:synthetic_telegram_token_abc',session=session)
        dp=dispatcher(a)
        counter=0
        async def event(uid, *, command=None, callback=None, chatid=None, chat_type='private'):
            nonlocal counter
            counter+=1
            person={'id':uid,'first_name':'Test','is_bot':False}
            chat={'type':chat_type,'id':uid if chatid is None else chatid}
            m={'message_id':counter,'date':int(time.time()),'chat':chat,'from':person, 'text': command or 'menu'}
            data={'update_id':counter}
            if callback:
                data['callback_query']={'id':f'callback-{counter}','from':person,'chat_instance':'x','message':m,'data':callback}
            else: data['message']=m
            session.methods.clear()
            await dp.feed_update(bot,Update.model_validate(data,context={'bot':bot}))
            return list(session.methods)
        try:
            assert not await event(202,command='/grant 303')
            assert not await event(101,command='/grant 202',chatid=-101,chat_type='group')
            assert not await event(202,command='/start',chatid=-5,chat_type='supergroup')
            resp=await event(202,command='/start')
            assert len(resp)==1 and 'STEALTHX' in resp[0].text
            assert 'Моя подписка' in str(resp[0].reply_markup)
            assert (await event(404,command='/id'))[0].text=='404'
            assert not await event(404,command='/id',chatid=303)
            assert not await event(404,command='/id',chatid=-55,chat_type='group')
            outsider=await event(404,command='/start')
            assert not outsider[0].reply_markup and 'закрытый' in outsider[0].text.lower()
            assert 'Участники' in str((await event(101,command='/start'))[0].reply_markup)
            listed=await event(101,callback='family:members')
            assert '303' in str(listed[-1].reply_markup)
            grants=await event(101,callback='family:grant:202')
            assert 'Доступ выдан' in grants[-1].text and 'https' not in grants[-1].text
            await event(101,command='/grant 303 2')
            alice,bob=a.own_link(202),a.own_link(303)
            assert alice and bob
            for uid, own, other in [(202,alice,bob),(303,bob,alice)]:
                sent=await event(uid,callback='family:own')
                assert own in sent[-1].text and other not in sent[-1].text
                assert sent[-1].protect_content and sent[-1].link_preview_options.is_disabled
            # Cross-account forgeries, inline/group callbacks and nonmember grants fail closed.
            for opts in [dict(uid=202,callback='family:own:303'),dict(uid=202,callback='family:own',chatid=303),dict(uid=404,callback='family:own'),dict(uid=202,callback='family:grant:303')]:
                result=await event(**opts)
                assert all(alice not in str(x) and bob not in str(x) for x in result)
            await event(101,callback='family:revoke:202')
            final=await event(202,callback='family:own')
            assert alice not in final[-1].text and 'отключён' in final[-1].text
        finally: a.close(); await bot.session.close()
    asyncio.run(scenario())


def test_config_and_live_guard(monkeypatch, tmp_path):
    from family.bot import main
    env={'FAMILY_ADMIN_IDS':'101', 'FAMILY_ALLOWED_IDS':'202,303', 'FAMILY_DB_PATH':str(tmp_path/'family.db')}
    assert Settings.from_env(env).allowed=={202,303}
    for key,value in [('FAMILY_ALLOWED_IDS',''),('FAMILY_ADMIN_IDS','0'),('FAMILY_DB_PATH',':memory:')]:
        with pytest.raises(ValueError): Settings.from_env({**env,key:value})
    monkeypatch.delenv('FAMILY_LIVE',raising=False)
    with pytest.raises(RuntimeError,match='Live polling disabled'): asyncio.run(main())


def test_main_lifecycle_mock_transport(monkeypatch, tmp_path):
    import family.bot as module
    import family.runtime as runtime
    cfg={'FAMILY_ADMIN_IDS':'101','FAMILY_ALLOWED_IDS':'202','FAMILY_DB_PATH':str(tmp_path/'main.sqlite3'),
         'FAMILY_LIVE':'1','FAMILY_BOT_TOKEN':'123456:synthetic_token_only'}
    for key,value in cfg.items(): monkeypatch.setenv(key,value)
    calls=[]
    class Inert(Fake):
        async def close(self): calls.append('provider closed')
    class InertBot:
        def __init__(self, _token): self.session=self
        async def close(self): calls.append('bot closed')
    class InertDP:
        async def start_polling(self,bot,**kw):
            calls.append('poll'); assert kw['allowed_updates']==['message','callback_query']
    monkeypatch.setattr(module,'Bot',InertBot)
    monkeypatch.setattr(runtime,'build_provider',Inert)
    monkeypatch.setattr(module,'dispatcher',lambda _access:InertDP())
    asyncio.run(module.main())
    assert calls==['poll','provider closed','bot closed']
    assert (tmp_path/'main.sqlite3').exists()


def test_cli_hides_transport_and_startup_errors(monkeypatch,caplog):
    import family.bot as module
    import logging
    async def broken():
        logging.getLogger('aiogram.dispatcher').error('SYNTHETIC_SECRET_XYZ')
        raise RuntimeError('SYNTHETIC_SECRET_XYZ')
    monkeypatch.setattr(module,'main',broken)
    with pytest.raises(SystemExit) as fault: module.cli()
    assert 'SYNTHETIC_SECRET_XYZ' not in str(fault.value) and 'SYNTHETIC_SECRET_XYZ' not in caplog.text
