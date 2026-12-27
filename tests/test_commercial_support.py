"""Exercise the Telegram entry point using a fake transport; no bot tokens or live API."""
import asyncio
import sqlite3
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramForbiddenError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import Update

from commercial.support import support_router


class Transport(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.failure = None
    async def close(self):
        pass
    async def stream_content(self, *args, **kwargs):
        if False: yield b""
    async def make_request(self,bot,method,timeout=None):
        self.calls.append(method)
        if self.failure and getattr(method,"chat_id",None)==21:
            failure, self.failure = self.failure,None
            if failure=="forbidden": raise TelegramForbiddenError(method=method,message="denied")
            raise TimeoutError("ambiguous-post")
        return True


class Core:
    def __init__(self,path):
        self.cfg = SimpleNamespace(admins={11,12})
        self.db = sqlite3.connect(path,isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.users = {i: {"username":f"user{i}"} for i in [11,12,21,22]}
        self.blocked = set()
        self.now = 1800000000
    def user(self,uid): return self.users.get(uid)
    def clock(self): return self.now
    def status(self,uid): return "blocked" if uid in self.blocked else "none"


class App:
    def __init__(self, path):
        self.core=Core(path)
        self.transport=Transport()
        self.bot=Bot("123456:synthetic_test_token",session=self.transport,default=DefaultBotProperties(parse_mode="HTML"))
        self.dp=Dispatcher(events_isolation=SimpleEventIsolation())
        self.dp.include_router(support_router(self.core))
        self.n=0
    async def emit(self,uid,*,text=None,data=None,chat=None,group=False):
        self.n+=1; chat=uid if chat is None else chat
        sender={"id":uid,"is_bot":False,"first_name":"Demo"}
        m={"message_id":self.n,"date":self.core.now,"chat":{"type":"group" if group else "private","id":chat},"from":sender,"text":text or "Menu"}
        ev={"update_id":self.n}
        if data: ev["callback_query"]={"from":sender,"id":str(self.n),"message":m,"chat_instance":"test","data":data}
        else: ev["message"]=m
        self.transport.calls.clear()
        await self.dp.feed_update(self.bot,Update.model_validate(ev,context={"bot":self.bot}))
        return list(self.transport.calls)
    async def ask(self,uid,body="Почему нет подключения?"):
        await self.emit(uid,data="s:new"); await self.emit(uid,text=body)
        return self.core.db.execute("SELECT id FROM support_tickets WHERE owner=? AND closed=0",(uid,)).fetchone()[0]
    async def draft(self,tid,body):
        await self.emit(11,data=f"s:rep:{tid}")
        preview=(await self.emit(11,text=body))[-1]
        assert "Кому:" in preview.text and body in preview.text
        return preview.reply_markup.inline_keyboard[0][0].callback_data
    def close(self):
        self.core.db.close()


def test_private_inbox_selected_reply_history_and_close(tmp_path):
    async def run():
        a=App(tmp_path/"data"); q="<b>Мой & вопрос</b>"
        try:
            t=await a.ask(21,q); other=await a.ask(22,"Только у другого")
            assert t!=other
            o=(await a.emit(21,data=f"s:t:{t}:0"))[-1]
            assert q in o.text and o.parse_mode is None and o.protect_content and o.link_preview_options.is_disabled
            for forged in (f"s:t:{other}:0",f"s:add:{other}","s:admin",f"s:v:{other}:0",f"s:rep:{other}",f"s:close:{other}"):
                assert "Только у другого" not in repr(await a.emit(21,data=forged))
            assert not await a.emit(11,data="s:admin",chat=21)
            assert not await a.emit(11,data="s:admin",chat=-20,group=True)
            assert "Входящие поддержки" not in repr(await a.emit(99,data="s:admin"))
            assert "user21" in str((await a.emit(11,data="s:admin"))[-1].reply_markup)
            await a.emit(21,data=f"s:add:{t}")
            await a.emit(21,text="Ещё вопрос")
            assert "Ещё вопрос" in (await a.emit(21,data=f"s:t:{t}:0"))[-1].text
            assert q in (await a.emit(21,data=f"s:t:{t}:1"))[-1].text
            old=await a.draft(other,"Не тот адресат")
            confirm=await a.draft(t,"Ответ <b>текстом</b>")
            assert not any(getattr(m,"chat_id",None)==22 for m in await a.emit(11,data=old))
            assert "Ответ <b>" not in (await a.emit(21,data=f"s:t:{t}:0"))[-1].text
            assert not any(getattr(m,"chat_id",None)==21 for m in await a.emit(12,data=confirm))
            sent=await a.emit(11,data=confirm)
            details=[m for m in sent if getattr(m,"chat_id",None)==21]
            assert len(details)==1 and details[0].protect_content and details[0].parse_mode is None
            assert "Ответ <b>текстом" in details[0].text
            assert not any(getattr(m,"chat_id",None)==21 for m in await a.emit(11,data=confirm))
            assert "Ответ <b>текстом" in (await a.emit(21,data=f"s:t:{t}:0"))[-1].text
            await a.emit(11,data=f"s:close:{t}")
            assert "недоступно" in (await a.emit(21,data=f"s:add:{t}"))[-1].text
            assert not await a.emit(21,text="Случайное сообщение")
            await a.emit(11,data=f"s:open:{t}")
            assert "открыто" in (await a.emit(21,data=f"s:t:{t}:0"))[-1].text
            await a.emit(11,data=f"s:close:{t}")
            newt=await a.ask(21,"Новое обращение")
            assert newt!=t and "уже есть" in (await a.emit(11,data=f"s:open:{t}"))[-1].text
            assert a.core.db.execute("SELECT COUNT(*) FROM support_delivery_attempts WHERE result='sent'").fetchone()[0]==1
        finally: a.close()
    asyncio.run(run())


@pytest.mark.parametrize("failure",["forbidden","timeout"])
def test_failed_or_uncertain_notification_can_never_duplicate_credit_or_message(tmp_path,failure):
    async def run():
        path=tmp_path/"d"
        a=App(path)
        try:
            t=await a.ask(21); confirm=await a.draft(t,"Ответ доступен в кабинете")
            a.transport.failure=failure
            await a.emit(11,data=confirm)
            mid=int(confirm.split(":")[-1])
            expected="failed" if failure=="forbidden" else "unknown"
            row=a.core.db.execute("SELECT delivery,attempts FROM support_messages WHERE id=?",(mid,)).fetchone()
            assert tuple(row)==(expected,1)
            assert "Ответ доступен в кабинете" in (await a.emit(21,data=f"s:t:{t}:0"))[-1].text
        finally: a.close()
        a=App(path)
        try:
            a.core.now+=100
            sent=await a.emit(11,data=f"s:retry:{mid}:1")
            assert len([m for m in sent if getattr(m,"chat_id",None)==21])==(failure=="forbidden")
            assert not any(getattr(m,"chat_id",None)==21 for m in await a.emit(11,data=f"s:retry:{mid}:1"))
            assert a.core.db.execute("SELECT count(*) FROM support_messages WHERE staff=1").fetchone()[0]==1
            attempts=a.core.db.execute("SELECT result FROM support_delivery_attempts ORDER BY attempt").fetchall()
            assert [r[0] for r in attempts]==(["failed","sent"] if failure=="forbidden" else ["unknown"])
        finally: a.close()
    asyncio.run(run())


def test_blocked_midflow_bounds_and_pagination(tmp_path):
    async def run():
        a=App(tmp_path/"d")
        try:
            await a.emit(21,data="s:new")
            assert "Нужен текст" in (await a.emit(21,text="🤖"*801))[-1].text
            a.core.blocked.add(21); await a.emit(21,text="Блокированный")
            assert a.core.db.execute("SELECT count(*) FROM support_tickets").fetchone()[0]==0
            a.core.blocked.clear()
            for i in range(5): await a.ask(21,f"Сообщение {i}")
            await a.emit(21,data="s:new")
            assert "много" in (await a.emit(21,text="Шестое"))[-1].text
            assert a.core.db.execute("SELECT COUNT(*) FROM support_messages").fetchone()[0]==5
            t=a.core.db.execute("SELECT id FROM support_tickets").fetchone()[0]
            confirm=await a.draft(t,"Запрещено после блокировки"); a.core.blocked.add(21)
            assert not any(getattr(m,"chat_id",None)==21 for m in await a.emit(11,data=confirm))
            for uid in range(31,40):
                a.core.users[uid]={"username":f"user{uid}"}; await a.ask(uid)
            first=(await a.emit(11,data="s:admin"))[-1].reply_markup
            second=(await a.emit(11,data="s:in:1"))[-1].reply_markup
            assert "Далее" in str(first) and "Назад" in str(second)
            assert "user31" not in str(first) and "user31" in str(second)
        finally: a.close()
    asyncio.run(run())
