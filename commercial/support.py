"""Private, paged commercial support inbox. Telegram delivery is a notification, not storage."""
from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

_QUIET = dict(protect_content=True, parse_mode=None, link_preview_options=LinkPreviewOptions(is_disabled=True))
_MAX_TEXT = 1600
_PAGE = 6
_TAG = r"([1-9][0-9]{0,17})"
_OFFSET = r"(0|[1-9][0-9]{0,5})"
_HOME = ("В меню", "c:home")
_ADMIN = ("К обращениям", "s:admin")

class SupportFlow(StatesGroup):
    customer = State()
    admin = State()
    confirm = State()

def _kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=l, callback_data=c) for l,c in row] for row in rows
    ])

def _private(message, who):
    return (who and not who.is_bot and isinstance(message, Message)
            and message.chat.type == ChatType.PRIVATE and message.chat.id == who.id)

def _time(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m %H:%M UTC")

@contextmanager
def _tx(db):
    db.execute("SAVEPOINT support_write")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK TO support_write")
        raise
    finally:
        db.execute("RELEASE support_write")

def support_router(core):
    r = Router(name="commercial_support")
    db = core.db
    db.executescript("""
        CREATE TABLE IF NOT EXISTS support_tickets (
            id INTEGER PRIMARY KEY, owner INTEGER NOT NULL, created INTEGER NOT NULL,
            updated INTEGER NOT NULL, closed INTEGER NOT NULL DEFAULT 0 CHECK(closed IN (0,1))
        );
        CREATE UNIQUE INDEX IF NOT EXISTS support_one_open ON support_tickets(owner) WHERE closed=0;
        CREATE INDEX IF NOT EXISTS support_tickets_order ON support_tickets(closed,updated DESC,id DESC);
        CREATE INDEX IF NOT EXISTS support_owner_tickets ON support_tickets(owner,updated DESC,id DESC);
        CREATE TABLE IF NOT EXISTS support_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ticket INTEGER NOT NULL REFERENCES support_tickets(id),
            sender INTEGER NOT NULL, staff INTEGER NOT NULL, body TEXT NOT NULL, at INTEGER NOT NULL,
            source_message INTEGER NOT NULL, delivery TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, attempt_at INTEGER NOT NULL DEFAULT 0,
            UNIQUE(sender,source_message)
        );
        CREATE INDEX IF NOT EXISTS support_thread ON support_messages(ticket,id);
        CREATE INDEX IF NOT EXISTS support_sender_time ON support_messages(sender,at);
        CREATE TABLE IF NOT EXISTS support_delivery_attempts (
            message INTEGER NOT NULL REFERENCES support_messages(id), attempt INTEGER NOT NULL,
            at INTEGER NOT NULL, result TEXT NOT NULL, PRIMARY KEY(message,attempt)
        );
    """)
    # Exclusive one-process core lock. No automatic replay after a crash or network timeout.
    with _tx(db):
        db.execute("UPDATE support_messages SET delivery='unknown' WHERE delivery='sending'")
        db.execute("UPDATE support_delivery_attempts SET result='unknown' WHERE result='sending'")
        db.execute("DELETE FROM support_messages WHERE delivery='draft'")

    def allowed(uid):
        return core.user(uid) is not None and core.status(uid) != "blocked"

    def ticket(tid):
        return db.execute("SELECT * FROM support_tickets WHERE id=?", (tid,)).fetchone()

    def label(uid):
        row = core.user(uid)
        if row is not None:
            for field in ("username","full_name","display_name","name"):
                if field in row.keys() and row[field]:
                    v = " ".join("".join(c for c in str(row[field]) if c.isprintable()).split())[:32]
                    if v:
                        return ("@" if field == "username" else "") + v + f" · {uid}"
        return str(uid)

    def back(admin=False):
        return _ADMIN if admin else ("Мои обращения", "s:list:0")

    async def show(m, text, *rows):
        await m.answer(text, reply_markup=_kb(*rows) if rows else None, **_QUIET)

    async def inbox(m, uid, page, admin):
        clause, args = ("", ()) if admin else ("WHERE owner=?", (uid,))
        rows = list(db.execute(f"SELECT * FROM support_tickets {clause} ORDER BY closed, updated DESC,id DESC LIMIT ? OFFSET ?", (*args, _PAGE+1, _PAGE*page)))
        prefix = "s:in" if admin else "s:list"
        links = []
        for t in rows[:_PAGE]:
            name = f"#{t['id']} · " + (label(t['owner']) + " · " if admin else "") + ("Закрыто" if t['closed'] else "Открыто")
            links.append([(name, f"s:{'v' if admin else 't'}:{t['id']}:0")])
        nav = []
        if page: nav.append(("Назад", f"{prefix}:{page-1}"))
        if len(rows)>_PAGE: nav.append(("Далее", f"{prefix}:{page+1}"))
        if nav: links.append(nav)
        if not admin: links.append([("Написать", "s:new")])
        links.append([("Управление", "a:home") if admin else _HOME])
        await show(m, ("Входящие поддержки" if admin else "Мои обращения") + ("\n\nПока нет обращений на этой странице." if not rows else "\n\nВыберите обращение."), *links)

    async def history(m, t, page, admin):
        tid, uid = t["id"], t["owner"]
        # Only confirmed staff replies and customer messages are part of the conversation.
        rows = list(db.execute("SELECT * FROM support_messages WHERE ticket=? AND delivery!='draft' ORDER BY id DESC LIMIT 2 OFFSET ?", (tid, page)))
        text = f"Обращение #{tid} · " + ("закрыто" if t["closed"] else "открыто")
        if admin: text += "\nКлиент: " + label(uid)
        links = []
        if rows:
            msg = rows[0]
            text += "\n\n" + ("Поддержка" if msg["staff"] else "Клиент") + " · " + _time(msg["at"]) + "\n" + msg["body"]
            if admin and msg["staff"]:
                states = {"sent":"отправлено","failed":"отклонено Telegram","unknown":"не подтверждено; не дублируем","sending":"отправляется"}
                text += "\n\nУведомление: " + states.get(msg["delivery"],"не подтверждено") + "."
                if msg["delivery"] == "failed" and msg["attempts"] < 3 and not t["closed"]:
                    links.append([("Повторить уведомление", f"s:retry:{msg['id']}:{msg['attempts']}")])
        prefix = "s:v" if admin else "s:t"
        nav = []
        if page: nav.append(("Новее", f"{prefix}:{tid}:{page-1}"))
        if len(rows)>1: nav.append(("Раньше", f"{prefix}:{tid}:{page+1}"))
        if nav: links.append(nav)
        if not t["closed"]: links.append([("Ответить" if admin else "Дополнить", f"s:{'rep' if admin else 'add'}:{tid}")])
        if admin: links.append([("Открыть снова" if t["closed"] else "Закрыть обращение", f"s:{'open' if t['closed'] else 'close'}:{tid}")])
        links.append([back(admin)])
        await show(m,text,*links)

    async def deliver(q, mid, expected):
        uid = q.from_user.id
        rec = db.execute("SELECT m.*,t.owner,t.closed FROM support_messages m JOIN support_tickets t ON m.ticket=t.id WHERE m.id=? AND m.staff=1",(mid,)).fetchone()
        if not rec or rec["closed"] or not allowed(rec["owner"]):
            await show(q.message,"Отправка недоступна.",[_ADMIN]); return
        if expected == 0 and rec["sender"] != uid:
            await show(q.message,"Черновик недоступен.",[_ADMIN]); return
        target, tid, now = rec["owner"], rec["ticket"], int(core.clock())
        if expected >= 3 or (expected and now < rec["attempt_at"] + 30):
            await show(q.message,"Повтор временно недоступен. Подождите 30 секунд.",[_ADMIN]); return
        attempt = expected + 1
        with _tx(db):
            changed = db.execute("UPDATE support_messages SET delivery='sending',attempts=?,attempt_at=? WHERE id=? AND attempts=? AND delivery=?", (attempt,now,mid,expected,'failed' if expected else 'draft')).rowcount
            if changed:
                db.execute("INSERT INTO support_delivery_attempts VALUES(?,?,?,'sending')",(mid,attempt,now))
                db.execute("UPDATE support_tickets SET updated=? WHERE id=?",(now,tid))
        if not changed:
            await show(q.message,"Эта кнопка уже использована.",[_ADMIN]); return
        try:
            await q.bot.send_message(target, f"Ответ поддержки · обращение #{tid}\n\n"+rec["body"], reply_markup=_kb([("Открыть обращение",f"s:t:{tid}:0")]), **_QUIET)
            result = "sent"
        except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
            result = "failed"
        except Exception:
            # Unknown outcome: connection may have dropped after send. Never blindly replay.
            result = "unknown"
        with _tx(db):
            db.execute("UPDATE support_messages SET delivery=? WHERE id=? AND attempts=?",(result,mid,attempt))
            db.execute("UPDATE support_delivery_attempts SET result=? WHERE message=? AND attempt=?",(result,mid,attempt))
        tail = {"sent":"Уведомление отправлено.","failed":"Telegram отклонил уведомление. Можно повторить из истории.","unknown":"Доставка уведомления не подтверждена; повторно не отправляем."}[result]
        await show(q.message,f"Ответ сохранён в обращении #{tid}. "+tail,[("Открыть обращение",f"s:v:{tid}:0")],[_ADMIN])

    @r.callback_query(F.data.startswith("s:"))
    async def callbacks(q: CallbackQuery,state: FSMContext):
        if not _private(q.message,q.from_user): return
        uid, data = q.from_user.id, q.data
        admin = uid in core.cfg.admins
        if not allowed(uid):
            await q.answer("Раздел недоступен.",show_alert=True); return
        staff_action = data.split(":")[1] in {"admin","in","v","rep","send","retry","close","open"}
        if staff_action and not admin:
            await q.answer("Раздел недоступен.",show_alert=True); return
        await q.answer()
        if m := re.fullmatch("s:send:"+_TAG,data):
            mid = int(m[1])
            if await state.get_state()!=SupportFlow.confirm.state or (await state.get_data()).get("support_draft")!=mid:
                await show(q.message,"Черновик устарел. Откройте нужное обращение.",[_ADMIN]); return
            await state.clear()
            return await deliver(q,mid,0)
        await state.clear()
        if data=="s:new":
            await state.set_state(SupportFlow.customer)
            await state.set_data({"support_ticket":0})
            return await show(q.message,"Поддержка\n\nНапишите вопрос одним сообщением до 1600 знаков. Не отправляйте пароли, ключи или ссылку на подписку.",[back()],[_HOME])
        if data=="s:admin": return await inbox(q.message,uid,0,True)
        if m := re.fullmatch(r"s:(in|list):"+_OFFSET,data):
            return await inbox(q.message,uid,int(m[2]),m[1]=="in")
        if m := re.fullmatch(r"s:(t|v):"+_TAG+":"+_OFFSET,data):
            t=ticket(int(m[2])); staff=m[1]=="v"
            if t and (staff or t["owner"]==uid):
                return await history(q.message,t,int(m[3]),staff)
        elif m := re.fullmatch(r"s:(add|rep|close|open):"+_TAG,data):
            t=ticket(int(m[2])); action=m[1]
            if t and (action!="add" or t["owner"]==uid):
                tid=t["id"]
                if action=="close":
                    db.execute("UPDATE support_tickets SET closed=1,updated=? WHERE id=? AND closed=0",(int(core.clock()),tid))
                    return await history(q.message,ticket(tid),0,True)
                if action=="open":
                    other=db.execute("SELECT id FROM support_tickets WHERE owner=? AND closed=0 AND id!=?",(t["owner"],tid)).fetchone()
                    if other: return await show(q.message,"У клиента уже есть открытое обращение.",[("Перейти",f"s:v:{other[0]}:0")],[_ADMIN])
                    db.execute("UPDATE support_tickets SET closed=0,updated=? WHERE id=? AND closed=1",(int(core.clock()),tid))
                    return await history(q.message,ticket(tid),0,True)
                if not t["closed"] and allowed(t["owner"]):
                    staff=action=="rep"
                    await state.set_state(SupportFlow.admin if staff else SupportFlow.customer)
                    await state.set_data({"support_ticket":tid})
                    text=(f"Ответ по обращению #{tid}\nКому: {label(t['owner'])}\n\nВведите текст. Перед отправкой появится предпросмотр." if staff
                          else f"Дополнение к обращению #{tid}\n\nНапишите сообщение.")
                    return await show(q.message,text,[( "Отмена",f"s:{'v' if staff else 't'}:{tid}:0")])
        elif m := re.fullmatch(r"s:retry:"+_TAG+r":([12])",data):
            return await deliver(q,int(m[1]),int(m[2]))
        await show(q.message,"Обращение или действие недоступно.",[back(staff_action)])

    @r.message(SupportFlow.customer)
    @r.message(SupportFlow.admin)
    async def text_input(m: Message,state: FSMContext):
        if not _private(m,m.from_user): return
        uid = m.from_user.id
        staff = (await state.get_state()) == SupportFlow.admin.state
        if not allowed(uid) or staff and uid not in core.cfg.admins:
            await state.clear(); return
        if m.text and m.text.startswith("/"):
            await state.clear()
            return await show(m,"Ввод отменён.",[_HOME])
        body = (m.text or "").strip()
        if not body or len(body.encode("utf-16-le"))//2>_MAX_TEXT:
            return await show(m,"Нужен текст от 1 до 1600 знаков.",[back(staff)])
        tid = (await state.get_data()).get("support_ticket")
        if type(tid) is not int or tid<0 or staff and tid==0:
            await state.clear(); return
        now = int(core.clock())
        with _tx(db):
            dup=db.execute("SELECT id FROM support_messages WHERE sender=? AND source_message=?",(uid,m.message_id)).fetchone()
            if dup: return
            n=db.execute("SELECT COUNT(*) FROM support_messages WHERE sender=? AND at>?",(uid,now-60)).fetchone()[0]
            if n>=(15 if staff else 5):
                outcome="Слишком много сообщений. Попробуйте через минуту."
            else:
                t = ticket(tid) if tid else db.execute("SELECT * FROM support_tickets WHERE owner=? AND closed=0",(uid,)).fetchone()
                if not tid and not t:
                    n=db.execute("SELECT COUNT(*) FROM support_tickets WHERE owner=? AND created>?",(uid,now-86400)).fetchone()[0]
                    if n<12:
                        new=db.execute("INSERT INTO support_tickets(owner,created,updated) VALUES(?,?,?)",(uid,now,now)).lastrowid
                        t=ticket(new)
                if not t or t["closed"] or (not staff and t["owner"]!=uid) or not allowed(t["owner"]):
                    outcome="Обращение недоступно."
                else:
                    outcome=""
                    tid=t["id"]
                    if staff:
                        # Keep at most one sendable draft per admin.
                        db.execute("DELETE FROM support_messages WHERE sender=? AND delivery='draft'",(uid,))
                    mid=db.execute("INSERT INTO support_messages(ticket,sender,staff,body,at,source_message,delivery) VALUES(?,?,?,?,?,?,?)",(tid,uid,int(staff),body,now,m.message_id,"draft" if staff else "received")).lastrowid
                    if not staff: db.execute("UPDATE support_tickets SET updated=? WHERE id=?",(now,tid))
        await state.clear()
        if outcome: return await show(m,outcome,[back(staff)])
        if staff:
            await state.set_state(SupportFlow.confirm)
            await state.set_data({"support_draft":mid})
            return await show(m, f"Проверка ответа · #{tid}\nКому: {label(t['owner'])}\n\n"+body,[("Отправить",f"s:send:{mid}"),("Отмена",f"s:v:{tid}:0")])
        await show(m, f"Сообщение принято · обращение #{tid}. Ответ появится здесь.",[("Моё обращение",f"s:t:{tid}:0")],[_HOME])

    return r
