"""Operational advisory: private admin entrypoint, persistent once-only network boundary."""
import asyncio
import sys

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
import pytest

from commercial import service_notice as n
from commercial.admin_extras import AdminExtras
from commercial.core import CommercialCore
from test_commercial_end_to_end import ADMIN, MEMBER, FRIEND, STRANGER, Feed, callbacks, settings


def core_at(path, clock):
    # No provider needed for drafts/delivery.
    core=CommercialCore(settings(path),None,lambda:clock[0])
    for uid in (MEMBER,FRIEND,STRANGER):
        core.register(uid)
    return core


def test_admin_private_preview_to_worker_real_dispatcher_and_no_resend(tmp_path):
    async def scenario():
        clock=[n.CLOSES-10_000]; core=core_at(tmp_path,clock); feed=Feed(core)
        try:
            ex=AdminExtras(core); ex.opt(MEMBER,True)
            core.db.execute('UPDATE commercial_users SET blocked=1 WHERE uid=?',(STRANGER,))
            assert 'x:incident' in callbacks(await feed.send(ADMIN,cb='x:admin'))
            assert not callbacks(await feed.send(MEMBER,cb='x:incident'))
            assert not callbacks(await feed.send(ADMIN,cb='x:incident',group=True))
            assert not await n.deliver_one(core.db,feed.bot,core.clock)
            result=await feed.send(ADMIN,cb='x:incident')
            assert n.BODY in result[-1].text and 'Получателей: 3' in result[-1].text
            key=next(x for x in callbacks(result) if x.startswith('x:incident-ok:'))
            assert not await n.deliver_one(core.db,feed.bot,core.clock)
            await feed.send(MEMBER,cb=key)
            assert not sum(n.report(core.db).values())
            await feed.send(ADMIN,cb='x:admin'); await feed.send(ADMIN,cb=key)
            assert not sum(n.report(core.db).values())
            result=await feed.send(ADMIN,cb='x:incident')
            key=next(x for x in callbacks(result) if x.startswith('x:incident-ok:'))
            assert 'В очереди: 3' in (await feed.send(ADMIN,cb=key))[-1].text
            await feed.send(ADMIN,cb=key)
            assert n.report(core.db)['pending']==3
            # Switching news opt-in after confirmation does not alter this snapshot,
            # nor does the campaign change that preference.
            ex.opt(MEMBER,False)
            late=STRANGER+111; core.register(late)
            assert ex.audience(ADMIN,'all')==[]
            feed.bot.session.sent.clear()
            while await n.deliver_one(core.db,feed.bot,core.clock): pass
            methods=feed.bot.session.sent
            assert {m.chat_id for m in methods}=={ADMIN,MEMBER,FRIEND}
            assert len(methods)==3 and all(m.text==n.BODY for m in methods)
            assert all(m.reply_markup is None for m in methods)
            assert 'Принято Telegram: 3' in (await feed.send(ADMIN,cb='x:incident'))[-1].text
            await feed.close();core.close()
            # Reopen the real same paired DBs: no repeat of the campaign or any sends.
            core=CommercialCore(settings(tmp_path),None,lambda:clock[0]);feed=Feed(core)
            assert not await n.deliver_one(core.db,feed.bot,core.clock)
            assert n.report(core.db)['accepted']==3
            with pytest.raises(n.NoticeError,match='уже'):
                n.preview(core.db,clock[0])
        finally:
            await feed.close();core.close()
    asyncio.run(scenario())


class OutcomeBot:
    def __init__(self):self.actions={};self.seen=[]
    async def send_message(self,who,text,**kw):
        assert text==n.BODY;self.seen.append(who)
        exc=self.actions.pop(who,None)
        if exc:raise exc


def test_durable_claim_block_recheck_rate_limit_and_expiry(tmp_path):
    async def scenario():
        clock=[n.CLOSES-10_000];c=core_at(tmp_path,clock);n.install(c.db);bot=OutcomeBot()
        try:
            dummy=SendMessage(chat_id=MEMBER,text='synthetic')
            bot.actions={ADMIN:TelegramRetryAfter(method=dummy,message='slow down',retry_after=3),
                         MEMBER:TimeoutError(),FRIEND:TelegramForbiddenError(method=dummy,message='blocked')}
            count,proof=n.preview(c.db,clock[0]);assert count==4
            c.register(STRANGER+1)
            with pytest.raises(n.NoticeError,match='изменился'):
                n.enqueue(c.db,clock[0],proof)
            _,proof=n.preview(c.db,clock[0]);n.enqueue(c.db,clock[0],proof)
            c.db.execute('UPDATE commercial_users SET blocked=1 WHERE uid=?',(STRANGER,))
            assert not await n.deliver_one(c.db,bot,c.clock)
            assert n.report(c.db)['pending']==5
            assert not await n.deliver_one(c.db,bot,c.clock);assert bot.seen==[ADMIN]
            clock[0]+=4
            for _ in range(4):assert await n.deliver_one(c.db,bot,c.clock)
            counts=n.report(c.db)
            assert (counts['accepted'],counts['uncertain'],counts['unreachable'],counts['skipped'],counts['pending'])==(1,1,1,1,1)
            clock[0]+=n.LIFETIME
            assert not await n.deliver_one(c.db,bot,c.clock)
            assert n.report(c.db)['skipped']==2 and bot.seen==[ADMIN,ADMIN,MEMBER,FRIEND]
        finally:c.close()
    asyncio.run(scenario())


def test_operator_cli_zero_network_proof_and_shared_snapshot(tmp_path,capsys,monkeypatch):
    clock=[n.CLOSES-10_000];c=core_at(tmp_path,clock);n.install(c.db)
    def cli(*args):
        monkeypatch.setattr(sys,'argv',['service_notice',*args,'--db',str(c.commercial_path)])
        n.cli();return capsys.readouterr().out
    try:
        monkeypatch.setattr(n.time,'time',lambda:clock[0])
        assert 'В очереди: 0' in cli('status')
        out=cli('preview'); assert n.BODY in out and 'Получателей: 4' in out
        proof=out.split('Подтверждение: ')[1].strip()
        with pytest.raises(SystemExit):cli('enqueue','--confirm','bad')
        assert not sum(n.report(c.db).values())
        assert 'Поставлено в очередь: 4' in cli('enqueue','--confirm',proof)
        assert 'В очереди: 4' in cli('status')
        with pytest.raises(SystemExit):cli('enqueue','--confirm',proof)
    finally:c.close()


def test_expired_incident_cannot_queue(tmp_path):
    clock=[n.CLOSES-1];c=core_at(tmp_path,clock);n.install(c.db)
    try:
        _,proof=n.preview(c.db,clock[0])
        with pytest.raises(n.NoticeError,match='закончился'):n.enqueue(c.db,n.CLOSES,proof)
        assert not sum(n.report(c.db).values())
    finally:c.close()
