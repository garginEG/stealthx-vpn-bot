"""Exercise the new buttons and FSM with synthetic updates and no network."""
import asyncio
from contextlib import contextmanager
from itertools import count

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import Update
import pytest

from commercial.admin_extras import admin_extras_router, AdminExtras
from commercial.core import CommercialCore, CommercialSettings
from commercial.tariffs import Tariffs


class FakeTelegram(BaseSession):
    def __init__(self):
        super().__init__(); self.sent = []; self.fail_for = set()

    async def close(self): pass

    async def make_request(self, bot, method, timeout=None):
        if getattr(method,'chat_id',None) in self.fail_for:
            raise TimeoutError('synthetic delivery error')
        self.sent.append(method); return True

    async def stream_content(self,*args,**kwargs):
        if False: yield b''


class StubProvider:
    def __init__(self): self.issues = 0
    async def issue(self,ref,until):
        self.issues += 1
        return 'https://test.invalid/test-only/'+ref
    async def revoke(self,ref): pass


@contextmanager
def opened(tmp, public_issuance=True):
    clock=[1750000000]; p=StubProvider()
    c=CommercialCore(CommercialSettings(frozenset({101,102}), tmp/'family.sqlite3',True,public_issuance,90),p,lambda:clock[0]); tar=Tariffs(c,manual_review_enabled=True)
    c.register(201)
    for i in [201,202,203,204]: c.register(i,'usr'+str(i),'U')
    dp=Dispatcher(); dp.include_router(admin_extras_router(c)); bot=Bot('123456:mock_ops_test',session=FakeTelegram()); ids=count(1)

    async def feed(uid, *, cb=None, msg=None, group=False, other=None, photo=False, video=False):
        n=next(ids); actor={'id':uid,'is_bot':False,'first_name':'T'}
        chat={'id':-3 if group else (other or uid),'type':'group' if group else 'private'}
        original={'date':1700000000,'message_id':n,'chat':chat,'from':actor}
        if photo: original.update(photo=[{'file_id':'AAAA','file_unique_id':'BBBB','height':50,'width':50}],caption=msg)
        elif video: original.update(video={'file_id':'CCCC','file_unique_id':'DDDD','height':50,'width':50,'duration':1},caption=msg)
        else: original.update(text=msg or 'Menu')
        payload={'update_id':n}
        if cb: payload['callback_query']={'id':str(n),'from':actor,'message':original,'data':cb,'chat_instance':'X'}
        else: payload['message']=original
        bot.session.sent.clear()
        await dp.feed_update(bot,Update.model_validate(payload,context={'bot':bot}))
        return list(bot.session.sent)
    try: yield c,tar,clock,feed,bot.session
    finally: c.close()


def actions(res):
    return {b.text:b.callback_data for row in res[-1].reply_markup.inline_keyboard for b in row}


def test_guard_and_free_registration(tmp_path):
    async def run():
        with opened(tmp_path) as (c,_,_,send,_):
            assert 'Аналитика' in actions(await send(101,cb='x:admin'))
            assert (await send(202,cb='x:l:open'))[-1].text=='Раздел недоступен.'
            assert not AdminExtras(c).flags()['open'] and not AdminExtras(c).opted(202)
            assert len(await send(202,cb='x:on',group=True))==1 and not AdminExtras(c).opted(202)
            assert len(await send(101,cb='x:paid:0',other=202))==1
            assert 'Получать новости' in actions(await send(202,cb='x:prefs'))
            assert 'Отключить новости' in actions(await send(202,cb='x:on'))
            await c.block(101,202)
            assert not AdminExtras(c).eligible(202,'all')
            assert 'Получать новости' not in str(await send(202,cb='x:off'))
    asyncio.run(run())


@pytest.mark.parametrize('kind',['text','photo','video'])
def test_segmented_broadcast_freezes_audience_and_content(tmp_path,kind):
    async def run():
        with opened(tmp_path) as (_,_,_,send,_):
            await send(201,cb='x:on'); await send(202,cb='x:on')
            await send(101,cb='x:seg:all')
            prev=await send(101,msg='Только тест <b>текст</b>',photo=kind=='photo',video=kind=='video')
            assert all(i.chat_id==101 for i in prev)
            key=actions(prev)['Отправить: 2']
            await send(202,cb='x:off'); await send(203,cb='x:on')
            assert len(await send(202,cb=key))==1
            assert 'устарело' in (await send(102,cb=key))[-1].text
            result=await send(101,cb=key); sends=[r for r in result if getattr(r,'chat_id',None)==201]
            assert len(sends)==1 and (getattr(sends[0],'text',None) or sends[0].caption)=='Только тест <b>текст</b>'
            assert not [r for r in result if getattr(r,'chat_id',None) in (202,203)]
            assert 'Доставлено: 1' in result[-1].text and 'пропущено: 1' in result[-1].text
            assert 'устарело' in (await send(101,cb=key))[-1].text
    asyncio.run(run())


def test_broadcast_cancellation_expiry_and_failed_delivery(tmp_path):
    async def run():
        with opened(tmp_path) as (c,_,clock,send,sess):
            await send(201,cb='x:on')
            await send(101,cb='x:seg:all'); k=actions(await send(101,msg='Новости'))['Отправить: 1']
            await send(101,cb='x:admin'); assert 'устарело' in (await send(101,cb=k))[-1].text
            await send(101,cb='x:seg:all'); k=actions(await send(101,msg='Новости'))['Отправить: 1']
            clock[0]+=601; assert 'устарело' in (await send(101,cb=k))[-1].text
            await send(101,cb='x:seg:all'); k=actions(await send(101,msg='Новости'))['Отправить: 1']
            sess.fail_for.add(201)
            r=await send(101,cb=k); assert 'без подтверждения доставки: 1' in r[-1].text
            assert 'Доставлено: 0' in r[-1].text
            assert not c.provider.issues
    asyncio.run(run())


def test_prelaunch_freezes_terms_protects_prior_enrollment_and_grant(tmp_path):
    async def run():
        with opened(tmp_path) as (c,_,clock,send,_):
            await send(101,cb='x:l:open'); await send(101,cb='x:l:days'); await send(101,msg='3')
            await send(101,cb='x:l:discount'); await send(101,msg='25')
            view=await send(202,cb='x:prefs'); assert '3 дн.' in view[-1].text and '25%' in view[-1].text
            await send(202,cb='x:join'); await send(202,cb='x:join')
            await send(101,cb='x:l:days'); await send(101,msg='6'); await send(101,cb='x:l:discount'); await send(101,msg='17')
            old=actions(await send(101,cb='x:l:user:202'))['Подтвердить начисление']
            await send(202,cb='x:leave'); clock[0]+=1; await send(202,cb='x:join')
            assert 'изменилась' in (await send(101,cb=old))[-1].text and c.provider.issues==0
            preview=await send(101,cb='x:l:user:202'); assert '17%' in preview[-1].text
            k=actions(preview)['Подтвердить начисление']; assert 'устарело' in (await send(102,cb=k))[-1].text
            assert 'подтверждена' in (await send(101,cb=k))[-1].text
            assert c.expires(202)==clock[0]+6*86400 and c.provider.issues==1
            assert not AdminExtras(c).opted(202)
            await send(101,cb=k); await send(202,cb='x:leave'); await send(202,cb='x:join'); assert c.provider.issues==1
            assert AdminExtras(c).early(202)['state']=='done'
    asyncio.run(run())


def test_early_access_never_bypasses_issuance_policy(tmp_path):
    async def run():
        with opened(tmp_path,False) as (c,_,_,send,_):
            await send(101,cb='x:l:open'); await send(202,cb='x:join')
            k=actions(await send(101,cb='x:l:user:202'))['Подтвердить начисление']
            assert 'недоступна' in (await send(101,cb=k))[-1].text
            assert c.provider.issues==0 and AdminExtras(c).early(202)['state']=='waiting'
            await send(101,cb='x:l:close'); await send(203,cb='x:join'); assert AdminExtras(c).early(203) is None
            assert c.register(301,'user301','User')
    asyncio.run(run())


def test_analytics_and_payment_ledger_use_confirmed_only(tmp_path):
    async def run():
        with opened(tmp_path) as (c,tar,clock,send,_):
            t=tar.create(101,'Тест',7,5500); t=tar.set_status(101,t['id'],t['version'],'published')
            await c.grant(101,202,1,operation_id='trial:v6:202')
            clock[0]+=2*86400; await c.reconcile(); await send(202,cb='x:on')
            assert AdminExtras(c).audience(101,'expired')==[202]
            t=tar.tariff(101,t['id']); o=tar.request(202,t['id'],t['version'],'for202'); tar.request(203,t['id'],t['version'],'for203')
            assert 'Оплат пока нет' in (await send(101,cb='x:paid:0'))[-1].text
            await tar.approve(101,o['id'],'demo-test-ref-1234567')
            view=(await send(101,cb='x:paid:0'))[-1].text
            assert '55,00 ₽' in view and 'ID 202' in view and '203' not in view and 'demo-test' not in view
            view=(await send(101,cb='x:metrics'))[-1].text
            assert 'доступ: 1; из них с платным заказом: 1' in view and 'за 7 календарных дней: 55,00 ₽' in view
    asyncio.run(run())


def test_each_broadcast_batch_needs_fresh_confirmation(tmp_path,monkeypatch):
    monkeypatch.setattr('commercial.admin_extras.BATCH',1)
    async def run():
        with opened(tmp_path) as (_,_,_,send,_):
            for i in [201,202,203]: await send(i,cb='x:on')
            await send(101,cb='x:seg:all'); first=actions(await send(101,msg='Только тест'))['Отправить: 1']
            sent=await send(101,cb=first); second=actions(sent)['Отправить ещё 1']
            assert first!=second and 'Доставлено: 1' in sent[-1].text
            stale=await send(101,cb=first); assert not any(getattr(m,'chat_id',None)==202 for m in stale)
            sent=await send(101,cb=second); third=actions(sent)['Отправить ещё 1']; assert 'Доставлено: 2' in sent[-1].text
            await send(101,cb='x:admin'); result=await send(101,cb=third)
            assert not any(getattr(m,'chat_id',None)==203 for m in result)
    asyncio.run(run())
