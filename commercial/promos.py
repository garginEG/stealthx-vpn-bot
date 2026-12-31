"""Private, versioned discounts for tariff requests. No payment/provider credentials.

Commercial awards are never created by this module. The price and the code are
frozen in the same transaction as the buyer's order. A slot is reserved until
the order is cancelled/rejected; an approved redemption counts permanently.
"""
from __future__ import annotations

import os
import re
import secrets
import time
import sqlite3
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from .tariffs import PRIVATE, TTL, TariffError, _input_count, _int, _kb, _pages, _pk, _private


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
        """Honor only historical rewards already granted before enrollment retirement."""
        columns = {r[1] for r in self.db.execute('PRAGMA main.table_info(extras_waitlist)')}
        if not {'uid','state','discount'} <= columns:
            return None
        row = self.db.execute("""SELECT discount FROM extras_waitlist w WHERE w.uid=?
            AND (w.state='done' OR (w.state='crediting' AND EXISTS (
                SELECT 1 FROM commercial_grants g WHERE g.operation_id=('early:'||w.uid)
                AND g.uid=w.uid AND g.state='done')))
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

    cancel = [('Отмена','p:list:0')]

    async def accept(m, state, uid, memo, raw):
        step=memo['step']
        token=memo['token']
        if step=='code':
            code=normalize(raw)
            if book.db.execute('SELECT 1 FROM promo_codes WHERE code=?',(code,)).fetchone():
                raise TariffError('Такой код уже существует. Введите другое название.')
            await state.update_data(code=code,step='percent')
            return await say(m,f'Шаг 2 из 4 · Скидка для {code}\nВведите процент от 1 до 100, например 20%.',cancel)
        if step=='percent':
            percent=_input_count(raw,1,100,'скидка','%')
            await state.update_data(percent=percent,step='limit')
            return await say(m,'Шаг 3 из 4 · Число применений\nСколько покупателей смогут применить код? '
                             'Введите число от 1 до 1 000 000 или выберите «Без лимита».',
                             [('Без лимита',f'p:skip:limit:{token}')],cancel)
        if step=='limit':
            limit=_input_count(raw,0,1000000,'лимит')
            await state.update_data(max_uses=limit,step='days')
            return await say(m,'Шаг 4 из 4 · Срок действия\nСколько дней будет действовать код? '
                             'Введите число от 1 до 3650 или выберите «Без срока».',
                             [('Без срока',f'p:skip:days:{token}')],cancel)
        if step=='days':
            days=_input_count(raw,0,3650,'дни',r'дн\.?|день|дня|дней')
            await state.update_data(days=days,step='confirm',created=time.time())
            note = ''
            if memo['percent']==100:
                note = ('\nПодписка активируется автоматически.' if os.getenv('COMMERCIAL_AUTO_PROMO','1')=='1'
                        else '\nВыдачу подтверждает администратор.')
            term=f'{days} дн.' if days else 'без срока'
            return await say(m,f"{memo['code']} · −{memo['percent']}%\nЛимит: {memo['max_uses'] or 'без лимита'}"
                             f" · Срок: {term}.{note}\n\nАктивировать промокод?",
                             [('Создать промокод',f'p:save:{token}')],cancel)
        raise TariffError('Используйте кнопку подтверждения или отмените форму.')

    @router.callback_query(F.data.startswith('p:'))
    async def action(q: CallbackQuery, state: FSMContext):
        if not _private(q.message,q.from_user):
            await q.answer('Только в личном чате.', show_alert=True)
            return
        uid, m, d = q.from_user.id, q.message, q.data or ''
        await q.answer()
        try:
            store.admin(uid)
            if d.startswith(('p:skip:', 'p:save:')):
                memo=await state.get_data()
                if (await state.get_state()!=PromoAdminInput.create.state or memo.get('actor')!=uid
                        or not memo.get('token') or d.split(':')[-1]!=memo['token']):
                    raise TariffError('Кнопка больше не относится к этой форме.')
                if d==f"p:skip:{memo['step']}:{memo['token']}" and memo['step'] in ('days','limit'):
                    return await accept(m,state,uid,memo,'0')
                if (d==f"p:save:{memo['token']}" and memo['step']=='confirm'
                        and 0 <= time.time()-memo['created'] <= TTL):
                    r=book.create(uid,memo['code'],memo['percent'],memo['max_uses'],memo['days'])
                    await state.clear()
                    return await card(m,uid,r['id'])
                raise TariffError('Подтверждение устарело. Откройте новую форму.')
            await state.clear()
            if re.fullmatch(r'p:list:[0-9]{1,9}',d):
                rows,page,n = book.pages(uid,int(d.split(':')[2]))
                buttons = [[(r['code']+' · '+STATES[r['status']],f"p:view:{r['id']}")] for r in rows]
                return await say(m,f'Промокоды · {n}',*buttons,_pages(page,n,'p:list:'),
                                 [('Создать промокод','p:new')],[('Тарифы и заказы','t:admin')])
            if d=='p:new':
                await state.set_state(PromoAdminInput.create)
                await state.set_data({'actor':uid, 'step':'code', 'token':secrets.token_hex(8)})
                return await say(m, 'Шаг 1 из 4 · Код\nВведите название, например LUNA20. '
                                 'От 2 до 32 символов: латинские буквы и цифры, внутри также дефис и подчёркивание.',cancel)
            if re.fullmatch(r'p:view:[0-9]{1,12}',d):
                return await card(m,uid,int(d.split(':')[2]))
            if re.fullmatch(r'p:archive:[0-9]{1,12}:[0-9]{1,12}',d):
                _,_,pid,ver=d.split(':')
                r=book.card(uid,int(pid))
                if r['version'] != int(ver) or r['status']=='archived':
                    raise TariffError('Карточка устарела.')
                return await say(m, 'Перенести '+r['code']+' в архив? Вернуть код будет нельзя. '
                                 'Условия уже созданных заказов сохранятся.',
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
            memo=await state.get_data()
            if memo.get('actor')!=uid or not memo.get('step'):
                raise TariffError('Форма устарела. Начните заново.')
            raw=(m.text or '').strip()
            parts=raw.split()
            # Preserve the previously documented explicit bulk-entry shortcut.
            if (memo['step']=='code' and len(parts) in (3,4)
                    and all(re.fullmatch('[0-9]{1,7}',x) for x in parts[1:])):
                r=book.create(uid,parts[0],*(int(x) for x in parts[1:]))
                await state.clear()
                return await card(m,uid,r['id'])
            await accept(m,state,uid,memo,raw)
        except TariffError as e:
            await say(m,str(e),cancel)

    @router.message(PromoAdminInput.create)
    async def need_text(m: Message):
        if _private(m,m.from_user):
            await say(m,'На этом шаге отправьте текст или выберите кнопку.',cancel)
    return router
