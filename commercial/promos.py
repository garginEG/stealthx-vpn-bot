"""Private, versioned discounts for tariff requests. No payment/provider credentials.

Commercial awards are never created by this module. The price and the code are
frozen in the same transaction as the buyer's order. A slot is reserved until
the order is cancelled/rejected; an approved redemption counts permanently.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from .tariffs import PAGE, PRIVATE, TariffError, _int, _kb, _pages, _pk, _private


def normalize(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{1,31}', value.strip(), re.ASCII):
        raise TariffError('Код: 2–32 латинские буквы, цифры, дефис или подчёркивание.')
    return value.strip().upper()


class Promotions:
    """One code per order and per buyer; reservation logic runs under BEGIN IMMEDIATE."""
    def __init__(self, store):
        self.store, self.db = store, store.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS promo_codes (
                id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE,
                percent INTEGER NOT NULL CHECK(percent BETWEEN 1 AND 100),
                max_uses INTEGER NOT NULL CHECK(max_uses BETWEEN 0 AND 1000000),
                expires INTEGER, status TEXT NOT NULL CHECK(status IN ('active','paused','archived')),
                version INTEGER NOT NULL, created INTEGER NOT NULL, actor INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS promo_order_terms (
                order_id INTEGER PRIMARY KEY REFERENCES tariff_orders(id),
                promo_id INTEGER NOT NULL REFERENCES promo_codes(id),
                uid INTEGER NOT NULL REFERENCES commercial_users(uid),
                base_price_minor INTEGER NOT NULL CHECK(base_price_minor>0),
                percent INTEGER NOT NULL CHECK(percent BETWEEN 1 AND 100)
            );
            CREATE TABLE IF NOT EXISTS promo_early_terms (
                order_id INTEGER PRIMARY KEY REFERENCES tariff_orders(id),
                base_price_minor INTEGER NOT NULL CHECK(base_price_minor>0),
                percent INTEGER NOT NULL CHECK(percent BETWEEN 1 AND 95)
            );
            CREATE INDEX IF NOT EXISTS promo_reservations ON promo_order_terms(promo_id,uid);
        """)

    def create(self, actor, code, percent, max_uses=0, days=0):
        self.store.admin(actor)
        code = normalize(code)
        _int(percent, 1, 100, 'скидка')
        _int(max_uses, 0, 1000000, 'лимит')
        _int(days, 0, 3650, 'дни действия')
        now = self.store._now()
        try:
            cur = self.db.execute("""INSERT INTO promo_codes(code,percent,max_uses,expires,status,version,created,actor)
                VALUES(?,?,?,?,'active',1,?,?)""",
                (code, percent, max_uses, now + 86400 * days if days else None, now, actor))
        except sqlite3.IntegrityError:
            raise TariffError('Такой код уже существует, в том числе в архиве.') from None
        return self.card(actor, cur.lastrowid)

    def card(self, actor, pid):
        self.store.admin(actor)
        row = self.db.execute('SELECT * FROM promo_codes WHERE id=?', (_pk(pid),)).fetchone()
        if not row:
            raise TariffError('Промокод не найден.')
        stats = self.db.execute("""SELECT count(*) AS slots, count(CASE WHEN o.state='approved' THEN 1 END) AS used
            FROM promo_order_terms t JOIN tariff_orders o ON o.id=t.order_id
            WHERE t.promo_id=? AND o.state NOT IN ('cancelled','rejected')""", (pid,)).fetchone()
        return dict(row, **dict(stats))

    def pages(self, actor, page):
        self.store.admin(actor)
        return self.store._paged('promo_codes', '1', (), page, "status='archived',id DESC")

    def change(self, actor, pid, version, status):
        self.store.admin(actor)
        if status not in ('active','paused','archived'):
            raise TariffError('Некорректное состояние.')
        cur = self.db.execute("""UPDATE promo_codes SET status=?,version=version+1,actor=?
            WHERE id=? AND version=? AND status<>'archived' AND status<>?""",
            (status, actor, _pk(pid), _pk(version), status))
        if not cur.rowcount:
            raise TariffError('Запись изменилась. Откройте актуальную карточку.')
        return self.card(actor, pid)

    def price(self, uid, code, base_price_minor):
        self.store.customer(uid)
        p = self.db.execute("SELECT * FROM promo_codes WHERE code=?", (normalize(code),)).fetchone()
        if not p or p['status'] != 'active' or (p['expires'] is not None and p['expires'] <= self.store._now()):
            raise TariffError('Промокод недоступен или срок истёк.')
        counts = self.db.execute("""SELECT count(*) slots, count(CASE WHEN t.uid=? THEN 1 END) own
            FROM promo_order_terms t JOIN tariff_orders o ON o.id=t.order_id
            WHERE t.promo_id=? AND o.state NOT IN ('rejected','cancelled')""", (uid, p['id'])).fetchone()
        if counts['own'] or (p['max_uses'] and counts['slots'] >= p['max_uses']):
            raise TariffError('Промокод уже использован или его лимит исчерпан.')
        # Only an explicitly 100% code may create a free request.
        final = 0 if p['percent'] == 100 else max(1, (base_price_minor * (100-p['percent']) + 50) // 100)
        return dict(promo_code=p['code'], promo_id=p['id'], promo_percent=p['percent'],
                    base_price_minor=base_price_minor, price_minor=final)

    def early_price(self, uid, base_price_minor):
        """Only an approved waitlist reward can discount a first real purchase."""
        columns = {r[1] for r in self.db.execute('PRAGMA main.table_info(extras_waitlist)')}
        if not {'uid','state','discount'} <= columns:
            return None
        row = self.db.execute("""SELECT discount FROM extras_waitlist WHERE uid=? AND state='done'
            AND NOT EXISTS (SELECT 1 FROM growth_payments WHERE invitee=?)
            AND NOT EXISTS (SELECT 1 FROM tariff_orders WHERE uid=? AND state='approved' AND price_minor>0)""",
            (uid, uid, uid)).fetchone()
        if row is None or type(row[0]) is not int or not 1 <= row[0] <= 95:
            return None
        return dict(early_percent=row[0], base_price_minor=base_price_minor,
                    price_minor=max(1,(base_price_minor*(100-row[0])+50)//100))

    def record(self, uid, rid, quote):
        if not self.db.in_transaction:
            raise RuntimeError('Promo requires order transaction')
        if 'early_percent' in quote.keys():
            self.db.execute('INSERT INTO promo_early_terms(order_id,base_price_minor,percent) VALUES(?,?,?)',
                            (rid, quote['base_price_minor'], quote['early_percent']))
            return
        self.db.execute("""INSERT INTO promo_order_terms(order_id,promo_id,uid,base_price_minor,percent)
            VALUES(?,?,?,?,?)""", (rid, quote['promo_id'], uid, quote['base_price_minor'], quote['promo_percent']))


class PromoAdminInput(StatesGroup):
    create = State()


STATES = {'active':'Действует', 'paused':'На паузе', 'archived':'В архиве'}


def promo_admin_router(store):
    router = Router(name='commercial-promocodes')
    book = store.promos

    async def say(m, text, *rows):
        await m.answer(text, reply_markup=_kb(*rows), **PRIVATE)

    async def card(m, uid, pid):
        r = book.card(uid, pid)
        expires = (datetime.fromtimestamp(r['expires'], timezone.utc).strftime('%d.%m.%Y %H:%M UTC')
                   if r['expires'] else 'без срока')
        prefix = f"p:set:{pid}:{r['version']}:"
        rows = []
        if r['status'] != 'archived':
            rows.append([('Приостановить',prefix+'p') if r['status']=='active' else ('Включить',prefix+'a'),
                         ('В архив',f"p:archive:{pid}:{r['version']}")])
        await say(m, f"{r['code']} · −{r['percent']}%\n{STATES[r['status']]} · {expires}\n"
                  f"Лимит: {r['max_uses'] or 'без лимита'} · использовано: {r['used']} · в резерве: {r['slots']-r['used']}.",
                  *rows, [('Все промокоды','p:list:0')])

    @router.callback_query(F.data.startswith('p:'))
    async def action(q: CallbackQuery, state: FSMContext):
        if not _private(q.message,q.from_user):
            await q.answer('Только в личном чате.', show_alert=True)
            return
        uid, m, d = q.from_user.id, q.message, q.data or ''
        await q.answer()
        try:
            store.admin(uid)
            await state.clear()
            if re.fullmatch(r'p:list:[0-9]{1,9}',d):
                rows,page,n = book.pages(uid,int(d.split(':')[2]))
                buttons = [[(r['code']+' · '+STATES[r['status']],f"p:view:{r['id']}")] for r in rows]
                return await say(m,f'Промокоды · {n}',*buttons,_pages(page,n,'p:list:'),
                                 [('Создать промокод','p:new')],[('Тарифы и заявки','t:admin')])
            if d=='p:new':
                await state.set_state(PromoAdminInput.create)
                await state.set_data({'actor':uid})
                return await say(m, 'Введите одной строкой: КОД ПРОЦЕНТ ЛИМИТ [ДНИ].\n'
                                 'Например: LUNA20 20 50 30. Нулевой лимит или срок означает без ограничения. '
                                 'Скидка 100% создаёт бесплатную заявку, выдачу подтверждает администратор.',
                                 [('Отмена','p:list:0')])
            if re.fullmatch(r'p:view:[0-9]{1,12}',d):
                return await card(m,uid,int(d.split(':')[2]))
            if re.fullmatch(r'p:archive:[0-9]{1,12}:[0-9]{1,12}',d):
                _,_,pid,ver=d.split(':')
                r=book.card(uid,int(pid))
                if r['version'] != int(ver) or r['status']=='archived':
                    raise TariffError('Карточка устарела.')
                return await say(m, 'Перенести '+r['code']+' в архив? Вернуть код будет нельзя. '
                                 'Условия уже созданных заявок сохранятся.',
                                 [('В архив',f'p:set:{pid}:{ver}:x')],[('Отмена',f'p:view:{pid}')])
            if re.fullmatch(r'p:set:[0-9]{1,12}:[0-9]{1,12}:[apx]',d):
                _,_,pid,ver,s=d.split(':')
                book.change(uid,int(pid),int(ver),{'a':'active','p':'paused','x':'archived'}[s])
                return await card(m,uid,int(pid))
            raise TariffError('Кнопка устарела.')
        except TariffError as e:
            await say(m,str(e),[('В меню','c:home')])

    @router.message(PromoAdminInput.create, F.text)
    async def fields(m: Message, state: FSMContext):
        if not _private(m,m.from_user): return
        uid=m.from_user.id
        try:
            store.admin(uid)
            if (await state.get_data()).get('actor') != uid:
                raise TariffError('Форма устарела.')
            parts=(m.text or '').split()
            if len(parts) not in (3,4) or any(not re.fullmatch('[0-9]{1,7}',x) for x in parts[1:]):
                raise TariffError('Формат: КОД ПРОЦЕНТ ЛИМИТ [ДНИ].')
            r=book.create(uid,parts[0],*(int(x) for x in parts[1:]))
            await state.clear()
            await card(m,uid,r['id'])
        except TariffError as e:
            await say(m,str(e),[('Отмена','p:list:0')])
    return router
