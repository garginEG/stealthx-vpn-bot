"""Private, no-fee prize draws. Results are durable; fulfillment is always manual."""
from __future__ import annotations

import os
import re
import secrets
import unicodedata
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from .admin import keyboard, show

PAGE = 6
BACK = ("Розыгрыши", "gw:home")
ADMIN = ("Розыгрыши · управление", "gw:admin")
MENU = ("В меню", "c:home")
MANUAL = "Приз выдаёт администратор вручную. Участие бесплатно."
FMT = "%d.%m.%Y %H:%M UTC"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS giveaway_draws(
    id INTEGER PRIMARY KEY, creator INTEGER NOT NULL REFERENCES commercial_users(uid),
    title TEXT NOT NULL, prize TEXT NOT NULL, photo TEXT,
    mode TEXT NOT NULL CHECK(mode IN ('random','referrals')),
    eligibility TEXT NOT NULL CHECK(eligibility IN ('all','active')),
    channel TEXT, places INTEGER NOT NULL CHECK(places BETWEEN 1 AND 100),
    hours INTEGER NOT NULL CHECK(hours BETWEEN 1 AND 8760),
    status TEXT NOT NULL CHECK(status IN ('draft','open','done','cancelled')),
    started INTEGER, ends INTEGER, finished INTEGER, closer INTEGER, eligible_count INTEGER);
CREATE INDEX IF NOT EXISTS giveaway_due ON giveaway_draws(status,ends,id);
CREATE TABLE IF NOT EXISTS giveaway_entries(
    gid INTEGER NOT NULL REFERENCES giveaway_draws(id), uid INTEGER NOT NULL REFERENCES commercial_users(uid),
    joined INTEGER NOT NULL, PRIMARY KEY(gid,uid));
CREATE TABLE IF NOT EXISTS giveaway_winners(
    gid INTEGER NOT NULL REFERENCES giveaway_draws(id), position INTEGER NOT NULL,
    uid INTEGER NOT NULL REFERENCES commercial_users(uid), score INTEGER NOT NULL,
    awarded INTEGER, awarded_by INTEGER, PRIMARY KEY(gid,position), UNIQUE(gid,uid));
"""


class DrawError(ValueError):
    pass


def _text(v, length):
    if (not isinstance(v, str) or not v.strip() or len(v.strip()) > length
            or any(unicodedata.category(c).startswith("C") for c in v.strip())
            or re.search(r"://|(?:^|\s)(?:www\.|t\.me/)|[a-zA-Z0-9._+\-]+@[a-zA-Z0-9.-]+\.", v, re.I)):
        raise DrawError("Введите обычный текст без ссылок, контактов и переносов.")
    return v.strip()


def _page(n):
    if type(n) is not int or not 0 <= n < 10**8:
        raise DrawError("Неверная страница.")
    return n


def _channel():
    """Only a public channel handle supplied by the operator. Invalid settings fail closed."""
    v = os.environ.get("COMMERCIAL_GIVEAWAY_CHANNEL", "").strip()
    if v and not re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{4,31}", v):
        raise DrawError("Администратору нужно проверить канал розыгрыша.")
    return v or None


class Giveaways:
    def __init__(self, core):
        self.core, self.db = core, core.db
        for ddl in _SCHEMA.split(";"):
            if ddl.strip():
                self.db.execute(ddl)

    def customer(self, uid):
        if self.core.user(uid) is None or self.core.status(uid) in ("blocked", "unavailable"):
            raise DrawError("Этот раздел недоступен.")

    def admin(self, actor):
        user = self.core.user(actor) if type(actor) is int and actor in self.core.cfg.admins else None
        if not user or user['blocked']:
            raise DrawError("Этот раздел доступен только администратору.")

    def draft(self, actor, title, prize, mode, eligibility, places, hours, photo=None):
        self.admin(actor)
        title, prize = _text(title, 80), _text(prize, 160)
        if (mode not in ("random", "referrals") or eligibility not in ("all", "active")
                or type(places) is not int or not 1 <= places <= 100
                or type(hours) is not int or not 1 <= hours <= 8760):
            raise DrawError("Проверьте правила, число мест и срок.")
        if photo is not None and (not isinstance(photo, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,512}", photo)):
            raise DrawError("Фото не принято.")
        return self.db.execute("""INSERT INTO giveaway_draws
            (creator,title,prize,mode,eligibility,places,hours,channel,photo,status)
            VALUES(?,?,?,?,?,?,?,?,?,'draft')""",
            (actor,title,prize,mode,eligibility,places,hours,_channel(),photo)).lastrowid

    def _row(self, gid):
        if type(gid) is not int or not 1 <= gid < 2**63:
            raise DrawError("Розыгрыш не найден.")
        row = self.db.execute("SELECT * FROM giveaway_draws WHERE id=?", (gid,)).fetchone()
        if not row:
            raise DrawError("Розыгрыш не найден.")
        return row

    def view(self, uid, gid, admin=False):
        self.admin(uid) if admin else self.customer(uid)
        row = self._row(gid)
        if not admin and row["status"] in ("draft","cancelled"):
            raise DrawError("Розыгрыш недоступен.")
        return row

    def listing(self, uid, page=0, admin=False):
        self.admin(uid) if admin else self.customer(uid)
        where = "" if admin else "WHERE status IN ('open','done')"
        return self.db.execute(f"""SELECT id,title,status FROM giveaway_draws {where}
            ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'draft' THEN 1 ELSE 2 END,id DESC
            LIMIT ? OFFSET ?""", (PAGE+1,_page(page)*PAGE)).fetchall()

    def publish(self, actor, gid):
        self.admin(actor)
        now = int(self.core.clock())
        if not self.db.execute("""UPDATE giveaway_draws SET status='open',started=?,ends=?+hours*3600
                WHERE id=? AND status='draft' AND creator=?""", (now, now, gid, actor)).rowcount:
            raise DrawError("Черновик уже опубликован или недоступен.")

    def cancel(self, actor, gid):
        self.admin(actor)
        now = int(self.core.clock())
        if not self.db.execute("""UPDATE giveaway_draws SET status='cancelled',finished=?,closer=?
            WHERE id=? AND (status='draft' OR (status='open' AND ends>?))""", (now,actor,gid,now)).rowcount:
            raise DrawError("После дедлайна розыгрыш нельзя отменить.")

    def join(self, uid, gid, *, channel_verified=False):
        self.customer(uid)
        with self.core._transaction():
            row = self.view(uid,gid)
            if row["status"] != "open" or int(self.core.clock()) >= row["ends"]:
                raise DrawError("Приём заявок окончен.")
            if row["eligibility"] == "active" and self.core.status(uid) != "active":
                raise DrawError("Нужна активная подписка.")
            if row["channel"] and channel_verified is not True:
                raise DrawError("Подпишитесь на указанный канал и повторите.")
            return bool(self.db.execute("INSERT OR IGNORE INTO giveaway_entries VALUES(?,?,?)",
                                        (gid,uid,int(self.core.clock()))).rowcount)

    def _scores(self, row):
        if row["mode"] == "random":
            return {}
        # Only actual first confirmed, positive-price orders; never count other grants or transfers.
        return dict(self.db.execute("""SELECT p.inviter,COUNT(*) FROM growth_payments p
            JOIN tariff_orders o ON o.id=p.order_id AND o.uid=p.invitee AND o.receipt_digest=p.receipt_digest
            JOIN commercial_grants g ON g.operation_id='purchase:'||o.id AND g.uid=o.uid AND g.days=o.days
            JOIN giveaway_entries e ON e.uid=p.inviter AND e.gid=?
            WHERE o.state='approved' AND o.price_minor>0 AND g.state='done'
                AND p.created>=? AND p.created<? GROUP BY p.inviter""",
            (row["id"],row["started"],row["ends"])).fetchall())

    def _finish(self, gid, actor):
        now = int(self.core.clock())
        with self.core._transaction():
            row = self._row(gid)
            if row["status"] == "done":
                return False
            if row["status"] != "open" or now < row["ends"]:
                raise DrawError("Итоги можно подвести только после дедлайна.")
            eligible = [r[0] for r in self.db.execute(
                "SELECT uid FROM giveaway_entries WHERE gid=? ORDER BY uid", (gid,))
                if (status := self.core.status(r[0])) not in ("blocked","unavailable")
                and (row["eligibility"] != "active" or status == "active")]
            scores = self._scores(row)
            # Shuffle first: uniform ordering among all entrants or among equal positive scores.
            secrets.SystemRandom().shuffle(eligible)
            if row["mode"] == "referrals":
                eligible = [uid for uid in eligible if scores.get(uid,0)>0]
                eligible.sort(key=lambda uid: scores[uid], reverse=True)
            self.db.executemany("INSERT INTO giveaway_winners(gid,position,uid,score) VALUES(?,?,?,?)",
                ((gid,pos,uid,scores.get(uid,0)) for pos,uid in enumerate(eligible[:row["places"]],1)))
            self.db.execute("""UPDATE giveaway_draws SET status='done',finished=?,closer=?,eligible_count=?
                WHERE id=?""", (now,actor,len(eligible),gid))
            return True

    def finish(self, actor, gid):
        self.admin(actor)
        return self._finish(gid,actor)

    def finish_due(self):
        """Restart-safe server-side sweep; never sends messages, issues access or contacts providers."""
        due = self.db.execute("""SELECT id FROM giveaway_draws WHERE status='open' AND ends<=?
            ORDER BY ends,id LIMIT 8""", (int(self.core.clock()),)).fetchall()
        return sum(self._finish(r[0],None) for r in due)

    def mark_awarded(self, actor, gid, position):
        self.admin(actor)
        if not self.db.execute("""UPDATE giveaway_winners SET awarded=?,awarded_by=?
               WHERE gid=? AND position=? AND awarded IS NULL""", (int(self.core.clock()),actor,gid,position)).rowcount:
            raise DrawError("Приз уже отмечен или победитель не найден.")

    def results(self, actor, gid, page=0):
        self.view(actor,gid,True)
        return self.db.execute("""SELECT position,uid,score,awarded FROM giveaway_winners
            WHERE gid=? ORDER BY position LIMIT ? OFFSET ?""",(gid,PAGE+1,_page(page)*PAGE)).fetchall()


class DrawInput(StatesGroup):
    form = State()
    photo = State()


def _private(m, uid):
    return isinstance(m, Message) and m.chat.type==ChatType.PRIVATE and m.chat.id==uid


def _pages(prefix, page, more):
    return ([("Назад", f"{prefix}:{page-1}")] if page else []) + ([("Дальше", f"{prefix}:{page+1}")] if more else [])


def _description(row):
    end = datetime.fromtimestamp(row['ends'],timezone.utc).strftime(FMT) if row['ends'] else f"через {row['hours']} ч. с публикации"
    rule = ("случайный выбор" if row['mode']=='random' else
            "по числу впервые оплативших друзей за время конкурса (минимум один); при равенстве случайный выбор")
    who = "любой зарегистрированный пользователь" if row['eligibility']=='all' else "активная подписка при участии и при подведении итогов"
    return (f"{row['title']}\nПриз: {row['prize']}\nПобедителей: до {row['places']}\nПравило: {rule}."
        f"\nКто участвует: {who}.\nКанал: {row['channel'] or 'не требуется'}.\nДедлайн: {end}.\n{MANUAL}")


def giveaways_router(core):
    model = Giveaways(core)
    router = Router(name="commercial-giveaways")

    async def detail(c, state, uid, gid, is_admin):
        row = model.view(uid,gid,is_admin)
        await state.clear()
        text = _description(row)
        keys = []
        num = model.db.execute("SELECT COUNT(*) FROM giveaway_entries WHERE gid=?", (gid,)).fetchone()[0]
        text += f"\nЗаявок: {num}."
        if row['photo']:
            keys.append([("Фото приза", f"gw:photo:{gid}:{int(is_admin)}")])
        if is_admin:
            if row["status"]=="draft" and row["creator"]==uid:
                keys.append([("Опубликовать", f"gw:ask:publish:{gid}")])
            if row["status"]=="draft" or row["status"]=="open" and core.clock()<row["ends"]:
                keys.append([("Отменить розыгрыш", f"gw:ask:cancel:{gid}")])
            if row["status"]=="open" and core.clock()>=row["ends"]:
                keys.append([("Подвести итоги",f"gw:ask:finish:{gid}")])
            if row["status"]=="done":
                keys.append([("Победители и выдача",f"gw:w:{gid}:0")])
            keys.append([ADMIN,("Управление","a:home")])
        else:
            entered = model.db.execute("SELECT 1 FROM giveaway_entries WHERE gid=? AND uid=?", (gid,uid)).fetchone()
            if entered:
                text += "\nВы участвуете." if row["status"]=="open" else "\nВаша заявка учтена."
            if row["status"]=="open" and core.clock()<row['ends'] and not entered:
                keys.append([("Участвовать", f"gw:join:{gid}")])
            if row["status"]=="done":
                me = model.db.execute("SELECT position,awarded FROM giveaway_winners WHERE gid=? AND uid=?", (gid,uid)).fetchone()
                if me:
                    text += f"\nВы выиграли! Место: {me['position']}. " + ("Выдача отмечена." if me["awarded"] is not None else "Свяжитесь с поддержкой для получения.")
                    keys.append([("Поддержка","s:new")])
                else:
                    text += "\nИтоги подведены. Вы не в списке победителей."
            keys.append([BACK,MENU])
        await show(c,text,keyboard(*keys))

    async def save_draft(m,state,uid,photo):
        data = await state.get_data()
        gid = model.draft(uid,*data["gw_fields"],photo=photo)
        await state.clear()
        row = model.view(uid,gid,True)
        await show(m, "Предпросмотр. Ничего ещё не опубликовано.\n\n"+_description(row),
                   keyboard([("К черновику",f"gw:a:{gid}")],[ADMIN]))

    @router.message(DrawInput.form)
    async def form(m: Message, state:FSMContext):
        if not m.from_user or not _private(m,m.from_user.id): return
        try:
            model.admin(m.from_user.id)
            lines=[s.strip() for s in (m.text or "").splitlines()]
            if len(lines)!=6: raise DrawError("Нужно ровно шесть строк. Сверьтесь с образцом.")
            title, prize = _text(lines[0],80), _text(lines[1],160)
            mode={"случайно":"random","рефералы":"referrals"}.get(lines[2].lower())
            eligibility={"все":"all","подписчики":"active"}.get(lines[3].lower())
            if not mode or not eligibility or not all(re.fullmatch(r"[1-9][0-9]{0,3}",v) for v in lines[4:]):
                raise DrawError("Проверьте правило, участников и числа.")
            places,hours=map(int,lines[4:])
            if not 1<=places<=100 or not 1<=hours<=8760: raise DrawError("Мест: 1–100. Срок: 1–8760 часов.")
            await state.update_data(gw_fields=[title,prize,mode,eligibility,places,hours])
            await state.set_state(DrawInput.photo)
            await show(m,"Добавьте фото приза или продолжите без фото.",keyboard([("Без фото","gw:skip")],[ADMIN]))
        except DrawError as e:
            await show(m,str(e),keyboard([ADMIN]))

    @router.message(DrawInput.photo)
    async def photo_input(m:Message,state:FSMContext):
        if not m.from_user or not _private(m,m.from_user.id): return
        try:
            model.admin(m.from_user.id)
            if not m.photo: raise DrawError("Нужно фото; чтобы пропустить, нажмите «Без фото».")
            await save_draft(m,state,m.from_user.id,m.photo[-1].file_id)
        except DrawError as e:
            await show(m,str(e),keyboard([("Без фото","gw:skip")],[ADMIN]))

    @router.callback_query(F.data.startswith("gw:"))
    async def cb(c:CallbackQuery,state:FSMContext):
        uid=c.from_user.id; raw=c.data or ""
        if not _private(c.message,uid):
            await c.answer("Только в личном чате.",show_alert=True); return
        try:
            # Each recognized action authorizes its own role (customer or administrator).
            # A legacy, unavailable customer subscription must not disable admin tools.
            if (m:=re.fullmatch(r"gw:(home|admin)(?::([0-9]{1,7}))?",raw)):
                admin=m[1]=="admin"; page=int(m[2] or 0)
                rows=model.listing(uid,page,admin)
                await state.clear()
                keys=[[(r['title']+(" · "+{'draft':'черновик','open':'идёт','done':'завершён','cancelled':'отменён'}[r['status']] if admin else ''),
                        f"gw:{'a' if admin else 'v'}:{r['id']}")] for r in rows[:PAGE]]
                keys.append(_pages(f"gw:{m[1]}",page,len(rows)>PAGE))
                keys.extend([[("Создать","gw:new")],[("Управление","a:home")]] if admin else [[MENU]])
                await show(c,"Розыгрыши" if rows else "Розыгрышей пока нет.",keyboard(*keys))
            elif raw=="gw:new":
                model.admin(uid); await state.clear(); await state.set_state(DrawInput.form)
                await show(c,"Новый розыгрыш. Отправьте шесть строк: название, приз, правило (случайно / рефералы), кто участвует "
                    "(все / подписчики), число победителей (1–100), длительность в часах (1–8760). Например:\n\n"
                    "Зимний розыгрыш\n7 дней подписки\nслучайно\nвсе\n1\n24",keyboard([ADMIN]))
            elif raw=="gw:skip":
                model.admin(uid)
                if await state.get_state()!=DrawInput.photo.state: raise DrawError("Черновик устарел.")
                await save_draft(c.message,state,uid,None)
            elif (m:=re.fullmatch(r"gw:(a|v|join):([1-9][0-9]{0,17})",raw)):
                gid=int(m[2])
                if m[1]=="join":
                    r=model.view(uid,gid)
                    verified=False
                    if r["channel"]:
                        try:
                            member=await c.bot.get_chat_member(r["channel"],uid)
                            verified=(member.status in ("creator","administrator","member")
                                      or member.status=="restricted" and getattr(member,"is_member",False))
                        except TelegramAPIError:
                            raise DrawError("Не удалось проверить подписку на канал. Попробуйте позже.") from None
                    model.join(uid,gid,channel_verified=verified)
                await detail(c,state,uid,gid,m[1]=="a")
            elif (m:=re.fullmatch(r"gw:photo:([1-9][0-9]{0,17}):([01])",raw)):
                r=model.view(uid,int(m[1]),m[2]=="1")
                if not r['photo']: raise DrawError("Фото отсутствует.")
                await state.clear()
                await c.message.answer_photo(r["photo"],caption=r["title"],protect_content=True,parse_mode=None)
            elif (m:=re.fullmatch(r"gw:w:([1-9][0-9]{0,17}):([0-9]{1,7})",raw)):
                gid,page=int(m[1]),int(m[2]); rows=model.results(uid,gid,page)
                await state.clear()
                keys=[]; lines=["Победители · ручная выдача", "Отметка не начисляет подписку и не переводит деньги."]
                for r in rows[:PAGE]:
                    pos=r["position"]; received=r["awarded"] is not None
                    lines.append(f"{pos}. ID {r['uid']} · очки {r['score']} · " + ("выдано" if received else "ожидает"))
                    if not received: keys.append([(f"Отметить выдачу · место {pos}",f"gw:ask:award:{gid}:{pos}")])
                if not rows: lines.append("Победителей нет.")
                keys += [_pages(f"gw:w:{gid}",page,len(rows)>PAGE), [("К розыгрышу",f"gw:a:{gid}")]]
                await show(c,"\n".join(lines),keyboard(*keys))
            elif (m:=re.fullmatch(r"gw:ask:(publish|cancel|finish|award):([1-9][0-9]{0,17})(?::([1-9][0-9]{0,2}))?",raw)):
                action,gid,pos=m[1],int(m[2]),int(m[3] or 0); row=model.view(uid,gid,True)
                if bool(pos)!=(action=="award"): raise DrawError("Кнопка устарела.")
                info={"publish":"Опубликовать","cancel":"Отменить розыгрыш","finish":"Зафиксировать итоги","award":"Отметить уже выданный приз"}[action]
                if pos:
                    winner=model.db.execute("SELECT uid FROM giveaway_winners WHERE gid=? AND position=? AND awarded IS NULL",(gid,pos)).fetchone()
                    if not winner: raise DrawError("Победитель не найден или выдача уже отмечена.")
                    info+=f" · место {pos}, ID {winner['uid']}"
                token=secrets.token_hex(8)
                await state.clear(); await state.update_data(gw_confirm=[token,uid,int(core.clock())+600,action,gid,pos])
                await show(c,f"{info}?\n{_description(row)}",keyboard([("Подтвердить",f"gw:yes:{token}")],[ADMIN]))
            elif (m:=re.fullmatch(r"gw:yes:([a-f0-9]{16})",raw)):
                model.admin(uid); pending=(await state.get_data()).get("gw_confirm")
                if not pending or pending[0]!=m[1] or pending[1]!=uid or pending[2]<=core.clock():
                    raise DrawError("Подтверждение устарело.")
                await state.clear()
                _,_,_,action,gid,pos=pending
                if action=="publish": model.publish(uid,gid)
                elif action=="cancel": model.cancel(uid,gid)
                elif action=="finish": model.finish(uid,gid)
                elif action=="award": model.mark_awarded(uid,gid,pos)
                await detail(c,state,uid,gid,True)
            else:
                raise DrawError("Эта кнопка устарела.")
        except DrawError as e:
            await c.answer(str(e),show_alert=True); return
        await c.answer()

    return router
