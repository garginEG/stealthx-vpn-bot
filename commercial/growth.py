"""Referrals and manually verified remaining-time transfers. Never downloads proof files."""
from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from urllib.parse import urlencode

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

from commercial.core import Busy, Pending


class GrowthInput(StatesGroup):
    photo = State()
    days = State()
    reason = State()
    payer = State()
    receipt = State()
    payment_confirm = State()


class ReviewError(ValueError):
    """A safe, customer-readable result (never provider text)."""


class Growth:
    def __init__(self, core):
        self.core = core
        self.db = core.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS growth_transfers (
                id INTEGER PRIMARY KEY,
                uid INTEGER NOT NULL,
                proof_id TEXT,
                proof_unique TEXT NOT NULL UNIQUE,
                note TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'pending'
                  CHECK(state IN ('pending','crediting','approved','rejected')),
                remaining INTEGER CHECK(remaining IS NULL OR remaining>=0),
                reviewer INTEGER,
                reason TEXT NOT NULL DEFAULT '',
                created INTEGER NOT NULL,
                updated INTEGER NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS growth_one_transfer
            ON growth_transfers(uid) WHERE state <> 'rejected';
            CREATE INDEX IF NOT EXISTS growth_queue ON growth_transfers(state,id);
            CREATE INDEX IF NOT EXISTS growth_history ON growth_transfers(uid,id DESC);
            CREATE TABLE IF NOT EXISTS growth_payments (
                invitee INTEGER PRIMARY KEY,
                inviter INTEGER CHECK(inviter IS NULL OR inviter<>invitee),
                receipt_digest TEXT NOT NULL UNIQUE,
                actor INTEGER NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending','rewarded','no_referral')),
                created INTEGER NOT NULL,
                updated INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS growth_rewards ON growth_payments(inviter,state);
        """)

    def customer(self, uid):
        row = self.core.user(uid)
        if row is None or row["blocked"]:
            raise ReviewError("Раздел недоступен.")

    def admin(self, actor):
        if actor not in self.core.cfg.admins:
            raise ReviewError("Раздел недоступен.")
        self.customer(actor)

    def latest(self, uid):
        self.customer(uid)
        return self.db.execute(
            "SELECT id,state,remaining,reason FROM growth_transfers WHERE uid=? ORDER BY id DESC LIMIT 1", (uid,)
        ).fetchone()

    def submit(self, uid, photo_id, unique_id, note=""):
        self.customer(uid)
        if not photo_id or not unique_id:
            raise ReviewError("Не удалось прочитать фото. Отправьте другой скриншот.")
        if len(note) > 400:
            raise ReviewError("Сократите подпись до 400 символов и отправьте фото ещё раз.")
        try:
            now = int(time.time())
            return self.db.execute(
                "INSERT INTO growth_transfers(uid,proof_id,proof_unique,note,created,updated) VALUES(?,?,?,?,?,?)",
                (uid, photo_id, unique_id, note, now, now),
            ).lastrowid
        except sqlite3.IntegrityError:
            raise ReviewError("Такая заявка или фотография уже зарегистрирована.") from None

    def queue(self, actor, page):
        self.admin(actor)
        count = self.db.execute("SELECT COUNT(*) FROM growth_transfers WHERE state IN ('pending','crediting')").fetchone()[0]
        page = min(max(0, page), max(count - 1, 0) // 6)
        rows = self.db.execute(
            "SELECT id,state FROM growth_transfers WHERE state IN ('pending','crediting') ORDER BY id LIMIT 6 OFFSET ?",
            (6 * page,),
        ).fetchall()
        return rows, page, count

    def review(self, actor, rid):
        self.admin(actor)
        row = self.db.execute("SELECT * FROM growth_transfers WHERE id=?", (rid,)).fetchone()
        if row is None or row["state"] not in ("pending", "crediting"):
            raise ReviewError("Заявка уже закрыта или не найдена.")
        return row

    def check_days(self, actor, rid, days):
        row = self.review(actor, rid)
        self.customer(row["uid"])
        if type(days) is not int or days < 0:
            raise ReviewError("Введите остаток целым числом дней, не меньше нуля.")
        if row["state"] == "crediting":
            if days != row["remaining"]:
                raise ReviewError("Начисление уже начато. Изменить проверенный срок нельзя.")
        elif days + 7 > self.core.cfg.max_days:
            raise ReviewError("Остаток вместе с 7 днями превышает лимит выдачи. Заявка остаётся открытой.")
        return row

    def reject(self, actor, rid, reason):
        row = self.review(actor, rid)
        if not 1 <= len(reason.strip()) <= 300:
            raise ReviewError("Укажите причину от 1 до 300 символов.")
        # A cancelled intent can never be replayed. A merely uncertain/pending
        # intent still owns its claim and must not be rejected or replaced.
        allowed_state = "crediting" if self.core.operation_state(f"migration:{rid}") == "cancelled" else "pending"
        if not self.db.execute(
            """UPDATE growth_transfers SET state='rejected',reviewer=?,reason=?,proof_id=NULL,note='',updated=?
               WHERE id=? AND state=?""", (actor, reason.strip(), int(time.time()), rid, allowed_state)
        ).rowcount:
            raise ReviewError("Начисление уже начато, отклонить его нельзя.")
        return row["uid"]

    async def approve(self, actor, rid, days):
        """Freeze the amount before remote effects. Core journals the same operation across process restarts."""
        row = self.check_days(actor, rid, days)
        first = self.db.execute(
            """UPDATE growth_transfers SET state='crediting',remaining=?,reviewer=?,updated=?
               WHERE id=? AND state='pending'""", (days, actor, int(time.time()), rid)
        ).rowcount
        uid = row["uid"]
        try:
            initiator = actor if first else row["reviewer"]
            outcome = await self.core.grant(initiator, uid, days + 7, operation_id=f"migration:{rid}")
        except (Busy, Pending):
            if self.core.operation_state(f"migration:{rid}") == "cancelled":
                raise ReviewError("Операция отменена. Сверьте состояние подписки и закройте заявку с причиной отказа; повтор по этому номеру невозможен.") from None
            raise ReviewError("Начисление не подтверждено. После проверки повторите его из очереди; повтор не добавит срок дважды.") from None
        except (PermissionError, ValueError):
            # No durable core intent means no provider call was made for this operation.
            # An ambiguous journal entry must never be reassigned to a different amount.
            if self.core.operation_state(f"migration:{rid}") is None:
                self.db.execute(
                    "UPDATE growth_transfers SET state='pending',remaining=NULL WHERE id=? AND state='crediting'", (rid,)
                )
            raise ReviewError("Начисления нет: проверьте блокировку, лимит срока и разрешение на выдачу.") from None
        if outcome not in ("issued", "extended"):
            raise ReviewError("Начисление не подтверждено. Проверьте его из очереди.")
        changed = self.db.execute(
            """UPDATE growth_transfers SET state='approved',proof_id=NULL,note='',updated=?
               WHERE id=? AND state='crediting' AND remaining=?""", (int(time.time()), rid, days),
        ).rowcount
        if not changed:
            raise ReviewError("Эта заявка уже обработана.")
        return uid


    def payment(self, actor, uid):
        self.admin(actor)
        return self.db.execute("SELECT * FROM growth_payments WHERE invitee=?", (uid,)).fetchone()

    @staticmethod
    def receipt_digest(text):
        # Verify the original reference outside the bot. Persist only its fingerprint.
        if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_:.\-]{3,119}", text):
            raise ReviewError("Введите ID операции платёжной системы, от 4 до 120 символов, без пробелов. Не отправляйте реквизиты.")
        return hashlib.sha256(text.encode("ascii")).hexdigest()

    def verify_payment(self, actor, uid, digest):
        self.admin(actor)
        self.customer(uid)
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ReviewError("Подтверждение устарело.")
        paid = self.payment(actor, uid)
        if paid:
            if paid["receipt_digest"] != digest:
                raise ReviewError("Первая оплата клиента уже зарегистрирована. Повторно начислять бонус нельзя.")
            return paid
        inviter = self.core.user(uid)["referrer"]
        if inviter == uid: inviter = None
        now = int(time.time())
        try:
            self.db.execute(
                """INSERT INTO growth_payments(invitee,inviter,actor,receipt_digest,state,created,updated)
                   VALUES(?,?,?,?,?,?,?)""",
                (uid, inviter, actor, digest, "pending" if inviter else "no_referral", now, now),
            )
        except sqlite3.IntegrityError:
            raise ReviewError("Эта оплата уже зарегистрирована.") from None
        return self.payment(actor, uid)

    async def reward(self, actor, uid):
        row = self.payment(actor, uid)
        if not row:
            raise ReviewError("Первая оплата ещё не подтверждена.")
        if row["state"] != "pending":
            raise ReviewError("Оплата уже учтена. Повторное начисление не требуется.")
        if not row["inviter"] or row["inviter"] == uid:
            raise ReviewError("Пригласивший не определён.")
        self.customer(uid)
        self.customer(row["inviter"])
        try:
            outcome = await self.core.grant(row["actor"], row["inviter"], 7, operation_id=f"referral:{uid}")
        except (Busy, Pending, PermissionError, ValueError):
            if self.core.operation_state(f"referral:{uid}") == "cancelled":
                raise ReviewError("Оплата учтена. Провайдер не подтвердил бонус; операция отменена. Нужна ручная сверка, автоматического повтора не будет.") from None
            raise ReviewError("Оплата сохранена, но бонус пока не подтверждён. Проверьте лимит срока, блокировку и разрешение на выдачу; повторите из очереди.") from None
        if outcome not in ("issued", "extended"):
            raise ReviewError("Бонус пока не подтверждён. Начисление осталось в очереди.")
        if not self.db.execute(
            "UPDATE growth_payments SET state='rewarded', updated=? WHERE invitee=? AND state='pending'",
            (int(time.time()), uid),
        ).rowcount:
            raise ReviewError("Бонус уже учтён.")
        return row["inviter"]

    def pending_rewards(self, actor, page):
        self.admin(actor)
        count = self.db.execute("SELECT COUNT(*) FROM growth_payments WHERE state='pending'").fetchone()[0]
        page = min(max(0, page), max(count - 1, 0) // 6)
        rows = self.db.execute(
            "SELECT invitee FROM growth_payments WHERE state='pending' ORDER BY created,invitee LIMIT 6 OFFSET ?",
            (6 * page,),
        ).fetchall()
        return rows, page, count

    def rewarded_count(self, uid):
        self.customer(uid)
        return self.db.execute(
            "SELECT COUNT(*) FROM growth_payments WHERE inviter=? AND state='rewarded'", (uid,)
        ).fetchone()[0]


_HOME = ("В меню", "c:home")
_QUEUE = ("К заявкам", "m:admin")
_PRIVATE = {"protect_content": True, "parse_mode": None, "link_preview_options": LinkPreviewOptions(is_disabled=True)}


def _kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows
    ])


def _private(m, uid):
    return isinstance(m, Message) and m.chat.type == ChatType.PRIVATE and m.chat.id == uid


async def _notify(bot, uid, text):
    try:
        await bot.send_message(uid, text, **_PRIVATE)
        return True
    except TelegramAPIError:
        # The decision is durable. A customer who disabled bot messages can view it later.
        return False


def growth_router(core):
    growth = Growth(core)
    router = Router(name="commercial_growth")

    async def message_actor(m, state, admin=False):
        if not m.from_user or m.from_user.is_bot or not _private(m, m.from_user.id):
            return False
        try:
            (growth.admin if admin else growth.customer)(m.from_user.id)
            return True
        except ReviewError as exc:
            await state.clear()
            await m.answer(str(exc), **_PRIVATE)
            return False

    async def send_queue(m, actor, page):
        records, page, count = growth.queue(actor, page)
        rows = [[(f"№{r['id']} · " + ("проверка" if r["state"] == "pending" else "начисление"), f"m:view:{r['id']}")] for r in records]
        moves = []
        if page: moves.append(("Назад", f"m:queue:{page-1}"))
        if (page + 1) * 6 < count: moves.append(("Дальше", f"m:queue:{page+1}"))
        if moves: rows.append(moves)
        rows.append([("Управление", "a:home")])
        await m.answer(f"Перенос подписок\n\nЗаявок в работе: {count}.", reply_markup=_kb(*rows), **_PRIVATE)

    @router.callback_query(F.data == "r:menu")
    async def referrals(q: CallbackQuery, state: FSMContext):
        uid = q.from_user.id
        if q.from_user.is_bot or not _private(q.message, uid):
            await q.answer("Только в личном чате.", show_alert=True)
            return
        try:
            growth.customer(uid)
        except ReviewError as exc:
            await q.answer(str(exc), show_alert=True)
            return
        await state.clear()
        await q.answer()
        me = await q.bot.me()
        url = f"https://t.me/{me.username}?start=ref_{uid}"
        count = core.referral_count(uid)
        share = "https://t.me/share/url?" + urlencode({"url": url})
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Поделиться приглашением", url=share)],
            [InlineKeyboardButton(text=_HOME[0], callback_data=_HOME[1])],
        ])
        await q.message.answer(
            f"Приглашения\n\nЗарегистрировались по вашей ссылке: {count}.\nНачислено дней: {growth.rewarded_count(uid) * 7}.\n\n"
            f"За первую подтверждённую оплату каждого приглашённого вы получите 7 дней.\n\n{url}", reply_markup=kb, **_PRIVATE
        )

    payment_back = ("К оплатам", "r:admin")

    async def payment_prompt(m, actor, uid, state):
        growth.admin(actor)
        growth.customer(uid)
        row = growth.payment(actor, uid)
        if row:
            button = [[("Повторить начисление", f"r:retry:{uid}")]] if row["state"] == "pending" else []
            await m.answer("Первая оплата уже зарегистрирована.", reply_markup=_kb(*button, [payment_back]), **_PRIVATE)
            return
        await state.clear()
        await state.set_state(GrowthInput.receipt)
        await state.update_data(uid=uid)
        await m.answer(f"Первая оплата · клиент {uid}\n\nСверьте в платёжной системе завершённую оплату подписки именно этого клиента. "
                       "Бесплатная выдача, перенос и скриншот не подтверждают платёж. Введите ID проверенной операции "
                       "без номеров карт, чеков и личных данных. Бот сохранит только отпечаток ID.",
                       reply_markup=_kb([payment_back]), **_PRIVATE)

    async def finish_reward(m, actor, uid):
        inviter = await growth.reward(actor, uid)
        delivered = await _notify(m.bot, inviter, "Приглашения · К подписке добавлено 7 дней за первую оплату приглашённого.")
        await m.answer(f"Начислено 7 дней пригласившему {inviter}." +
                       ("" if delivered else " Уведомление не доставлено."), reply_markup=_kb([payment_back]), **_PRIVATE)

    @router.callback_query(F.data.startswith("r:"))
    async def referral_admin(q: CallbackQuery, state: FSMContext):
        actor, m, data = q.from_user.id, q.message, q.data or ""
        if q.from_user.is_bot or not _private(m, actor):
            await q.answer("Только в личном чате.", show_alert=True)
            return
        try:
            growth.admin(actor)
        except ReviewError as exc:
            await q.answer(str(exc), show_alert=True)
            return
        await q.answer()
        try:
            if data == "r:admin" or re.fullmatch(r"r:page:[0-9]{1,9}", data):
                await state.clear()
                records, page, total = growth.pending_rewards(actor, 0 if data == "r:admin" else int(data.rsplit(":", 1)[1]))
                rows = [[("Подтвердить первую оплату", "r:find")]]
                rows += [[(f"Повторить бонус · {r['invitee']}", f"r:retry:{r['invitee']}")] for r in records]
                moves = []
                if page: moves.append(("Назад", f"r:page:{page-1}"))
                if (page+1)*6 < total: moves.append(("Дальше", f"r:page:{page+1}"))
                if moves: rows.append(moves)
                rows.append([("Управление", "a:home")])
                await m.answer(f"Реферальные выплаты\n\nБонусов ожидают начисления: {total}.", reply_markup=_kb(*rows), **_PRIVATE)
                return
            if data == "r:find":
                await state.clear()
                await state.set_state(GrowthInput.payer)
                await m.answer("Введите Telegram ID клиента, оплатившего подписку.", reply_markup=_kb([payment_back]), **_PRIVATE)
                return
            match = re.fullmatch(r"r:(pay|confirm|retry):([1-9][0-9]{0,15})", data)
            if not match:
                raise ReviewError("Кнопка устарела.")
            uid = int(match[2])
            if match[1] == "pay":
                await state.clear()
                return await payment_prompt(m, actor, uid, state)
            if match[1] == "confirm":
                memo = await state.get_data()
                if (await state.get_state() != GrowthInput.payment_confirm.state or memo.get("uid") != uid):
                    raise ReviewError("Подтверждение устарело. Откройте платёж заново.")
                row = growth.verify_payment(actor, uid, memo.get("digest"))
                await state.clear()
                if row["state"] == "no_referral":
                    await m.answer("Первая оплата учтена. У клиента нет пригласившего, бонус не начисляется.",
                                   reply_markup=_kb([payment_back]), **_PRIVATE)
                    return
            await finish_reward(m, actor, uid)
        except ReviewError as exc:
            await m.answer(str(exc), reply_markup=_kb([payment_back]), **_PRIVATE)

    @router.message(GrowthInput.payer)
    @router.message(GrowthInput.receipt)
    async def payment_input(m: Message, state: FSMContext):
        if not await message_actor(m, state, admin=True): return
        actor, val = m.from_user.id, (m.text or "").strip()
        try:
            if await state.get_state() == GrowthInput.payer.state:
                if not re.fullmatch(r"[1-9][0-9]{0,15}", val):
                    raise ReviewError("Введите числовой Telegram ID клиента.")
                return await payment_prompt(m, actor, int(val), state)
            uid = (await state.get_data())["uid"]
            growth.customer(uid)
            digest = growth.receipt_digest(val)
            await state.update_data(digest=digest)
            await state.set_state(GrowthInput.payment_confirm)
            inviter = growth.core.user(uid)["referrer"]
            beneficiary = (f"Пригласившему {inviter} будет начислено 7 дней."
                           if inviter and inviter != uid else "Пригласившего нет: бонус не начисляется.")
            await m.answer(f"Подтвердить первую оплаченную подписку клиента {uid}?\n\n{beneficiary} "
                           "Эта отметка не списывает деньги и не выдаёт подписку плательщику.",
                           reply_markup=_kb([("Оплата сверена · подтвердить", f"r:confirm:{uid}")], [payment_back]), **_PRIVATE)
        except ReviewError as exc:
            await m.answer(str(exc), reply_markup=_kb([payment_back]), **_PRIVATE)

    @router.callback_query(F.data.startswith("m:"))
    async def migration(q: CallbackQuery, state: FSMContext):
        actor, m, data = q.from_user.id, q.message, q.data or ""
        if q.from_user.is_bot or not _private(m, actor):
            await q.answer("Только в личном чате.", show_alert=True)
            return
        try:
            (growth.customer if data == "m:new" else growth.admin)(actor)
        except ReviewError as exc:
            await q.answer(str(exc), show_alert=True)
            return
        await q.answer()
        try:
            if data == "m:new":
                await state.clear()
                row = growth.latest(actor)
                if row and row["state"] in ("pending", "crediting", "approved"):
                    status = {"pending": "На проверке у администратора.", "crediting": "Начисление обрабатывается.",
                              "approved": f"Одобрена. Начислено {(row['remaining'] or 0) + 7} дн."}[row["state"]]
                    await m.answer(f"Перенос · №{row['id']}\n\n{status}", reply_markup=_kb([_HOME]), **_PRIVATE)
                    return
                prior = f"Последняя заявка отклонена: {row['reason']}\n\n" if row else ""
                await state.set_state(GrowthInput.photo)
                await m.answer(prior + "Перенос подписки\n\nПришлите одно фото активной подписки другого VPN: название сервиса и срок действия. "
                               "Закройте ссылку, QR-код, ключи, платёжные и личные данные. При желании добавьте пояснение в подпись к фото.\n\n"
                               "Администратор проверит фото вручную. При одобрении перенесём подтверждённый остаток и добавим 7 дней. Перенос доступен один раз.",
                               reply_markup=_kb([_HOME]), **_PRIVATE)
                return
            if data == "m:admin" or re.fullmatch(r"m:queue:[0-9]{1,9}", data):
                await state.clear()
                return await send_queue(m, actor, 0 if data == "m:admin" else int(data.rsplit(":", 1)[1]))
            match = re.fullmatch(r"m:(view|days|reject|confirm|retry):([1-9][0-9]{0,17})(?::([0-9]{1,6}))?", data)
            if not match or (match[1] == "confirm") != (match[3] is not None):
                raise ReviewError("Кнопка устарела. Откройте очередь.")
            kind, rid = match[1], int(match[2])
            row = growth.review(actor, rid)
            if kind == "view":
                await state.clear()
                if row["state"] == "pending":
                    actions = [[("Проверить срок", f"m:days:{rid}"), ("Отклонить", f"m:reject:{rid}")]]
                elif core.operation_state(f"migration:{rid}") == "cancelled":
                    actions = [[("Отмена · закрыть с причиной", f"m:reject:{rid}")]]
                else:
                    actions = [[(f"Повторить начисление · {row['remaining'] + 7} дн.", f"m:retry:{rid}")]]
                caption = f"Заявка №{rid} · клиент {row['uid']}"
                if row["note"]: caption += "\n\n" + row["note"]
                # Send only to the authenticated admin's private chat. No downloading,
                # public file URLs or forwarding of the original customer's message.
                await m.answer_photo(row["proof_id"], caption=caption, protect_content=True, parse_mode=None,
                                     reply_markup=_kb(*actions, [_QUEUE]))
            elif kind in ("days", "reject"):
                can_close_cancelled = kind == "reject" and core.operation_state(f"migration:{rid}") == "cancelled"
                if row["state"] != "pending" and not can_close_cancelled:
                    raise ReviewError("Начисление уже начато.")
                await state.clear()
                await state.set_state(GrowthInput.days if kind == "days" else GrowthInput.reason)
                await state.update_data(rid=rid)
                text = ("Введите проверенный остаток в полных днях. Семь бонусных дней прибавятся автоматически."
                        if kind == "days" else "Укажите причину отказа, которую увидит клиент. Не включайте данные со скриншота.")
                await m.answer(f"Заявка №{rid}\n\n{text}", reply_markup=_kb([_QUEUE]), **_PRIVATE)
            else:
                if kind == "retry" and row["state"] != "crediting":
                    raise ReviewError("Начисление ещё не подтверждено администратором.")
                days = row["remaining"] if kind == "retry" else int(match[3])
                if kind == "confirm":
                    # A numeric callback alone is not proof of an admin's preview/input.
                    expected = await state.get_data()
                    if (expected.get("rid"), expected.get("verified")) != (rid, days):
                        raise ReviewError("Подтверждение устарело. Откройте заявку и проверьте срок снова.")
                uid = await growth.approve(actor, rid, days)
                await state.clear()
                ok = await _notify(q.bot, uid, f"Перенос одобрен. К подписке добавлено {days} + 7 = {days + 7} дн.")
                await m.answer(f"Заявка №{rid} одобрена. Начислено {days + 7} дн." +
                               ("" if ok else " Уведомление не доставлено."), reply_markup=_kb([_QUEUE]), **_PRIVATE)
        except ReviewError as exc:
            await m.answer(str(exc), reply_markup=_kb([_HOME if data == "m:new" else _QUEUE]), **_PRIVATE)

    @router.message(GrowthInput.photo)
    async def proof(m: Message, state: FSMContext):
        if not await message_actor(m, state): return
        if not m.photo or m.media_group_id:
            await m.answer("Отправьте один скриншот как фото, не как файл или альбом.", reply_markup=_kb([_HOME]), **_PRIVATE)
            return
        try:
            item = max(m.photo, key=lambda p: p.width * p.height)
            rid = growth.submit(m.from_user.id, item.file_id, item.file_unique_id, m.caption or "")
        except ReviewError as exc:
            await m.answer(str(exc), reply_markup=_kb([_HOME]), **_PRIVATE)
            return
        await state.clear()
        await m.answer(f"Заявка №{rid} принята на проверку. Результат появится здесь.", reply_markup=_kb([_HOME]), **_PRIVATE)

    @router.message(GrowthInput.days)
    @router.message(GrowthInput.reason)
    async def decision(m: Message, state: FSMContext):
        if not await message_actor(m, state, admin=True): return
        actor, text = m.from_user.id, (m.text or "").strip()
        rid = (await state.get_data()).get("rid")
        try:
            if await state.get_state() == GrowthInput.days.state:
                if not re.fullmatch(r"(?:0|[1-9][0-9]{0,5})", text):
                    raise ReviewError("Введите остаток цифрами, в полных днях.")
                days = int(text)
                growth.check_days(actor, rid, days)
                await state.update_data(verified=days)
                await m.answer(f"Заявка №{rid}\n\nОстаток: {days} дн. Бонус: 7 дн. Итого: {days+7} дн.",
                               reply_markup=_kb([("Подтвердить начисление", f"m:confirm:{rid}:{days}")], [_QUEUE]), **_PRIVATE)
            else:
                uid = growth.reject(actor, rid, text)
                await state.clear()
                ok = await _notify(m.bot, uid, f"Перенос не одобрен. Причина: {text}")
                await m.answer(f"Заявка №{rid} отклонена." + ("" if ok else " Уведомление не доставлено."),
                               reply_markup=_kb([_QUEUE]), **_PRIVATE)
        except ReviewError as exc:
            await m.answer(str(exc), reply_markup=_kb([_QUEUE]), **_PRIVATE)

    return router
