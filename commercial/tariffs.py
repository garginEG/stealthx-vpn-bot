"""Versioned tariff prices, orders and subscription fulfillment."""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import secrets
import sqlite3
import time
import unicodedata

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

from commercial.core import Busy, Pending, DAY
from commercial.growth import Growth, ReviewError


PAGE = 6
MAX_PRICE = 10**9
TTL = 600
PRIVATE = dict(parse_mode=None, protect_content=True, link_preview_options=LinkPreviewOptions(is_disabled=True))
RULE = 'Выберите тариф. Промокод можно ввести до оплаты.'
TARIFF_STATE = {'hidden': 'Скрыт', 'published': 'Опубликован', 'archived': 'В архиве'}
ORDER_STATE = {'pending': 'Ожидает оплаты', 'crediting': 'Начисляем дни подписки',
               'approved': 'Подписка активирована', 'rejected': 'Закрыт администратором',
               'cancelled': 'Отменён', 'review': 'Нужна ручная сверка'}


# Unpaid online invoices do not require an admin. Preserve access to historic
# offline orders, free approvals, and interrupted/exceptional fulfillment.
RECONCILIATION = """(state IN ('crediting','review') OR (state='pending'
    AND NOT EXISTS (SELECT 1 FROM online_orders WHERE rid=tariff_orders.id)
    AND NOT EXISTS (SELECT 1 FROM checkout WHERE rid=tariff_orders.id)))"""

class TariffError(ValueError):
    """Fixed safe messages; never expose SQLite, provider or payment details."""


def _text(value, limit, field):
    if (not isinstance(value, str) or not 1 <= len(value.strip()) <= limit or
            any(unicodedata.category(c).startswith('C') for c in value)):
        raise TariffError(f'Некорректное поле: {field}.')
    return ' '.join(value.split())


def _int(value, minimum, maximum, field):
    if type(value) is not int or not minimum <= value <= maximum:
        raise TariffError(f'Поле «{field}»: целое число от {minimum} до {maximum}.')
    return value


def _input_count(raw, minimum, maximum, field, suffix=''):
    """Parse human-entered whole numbers without accepting fractions, signs or overflow."""
    matched = re.fullmatch(r'([0-9]{1,8})' + (r'(?:\s*(?:' + suffix + '))?' if suffix else ''),
                           raw.strip(), flags=re.IGNORECASE)
    if not matched:
        raise TariffError(f'Поле «{field}»: введите число от {minimum} до {maximum}.')
    return _int(int(matched[1]), minimum, maximum, field)


def _pk(value):
    return _int(value, 1, 2**63 - 1, 'номер')


def money(kopecks):
    return f'{kopecks // 100:,}'.replace(',', ' ') + f',{kopecks % 100:02d} ₽'


def rubles(raw):
    if not isinstance(raw, str) or not re.fullmatch(r'[0-9]{1,8}(?:[.,][0-9]{1,2})?', raw.strip()):
        raise TariffError('Введите цену в рублях: целое число или не более двух знаков после запятой.')
    whole, _, part = raw.strip().replace(',', '.').partition('.')
    return _int(int(whole) * 100 + int(part.ljust(2, '0')), 1, MAX_PRICE, 'цена в копейках')


def _upgrade_tariff_days(db):
    """Rebuild the V7 parent table without cascading to existing orders."""
    old = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='tariffs'").fetchone()
    if not old or 'days BETWEEN 1 AND 90' not in old[0]:
        return
    if db.in_transaction:
        raise RuntimeError('Tariff migration requires a separate transaction')
    db.execute('PRAGMA foreign_keys=OFF')
    try:
        db.execute('BEGIN IMMEDIATE')
        ddl = old[0].replace('days BETWEEN 1 AND 90', 'days > 0')
        db.execute(ddl.replace('CREATE TABLE tariffs(', 'CREATE TABLE tariffs_new(', 1))
        db.execute('INSERT INTO tariffs_new SELECT * FROM tariffs')
        db.execute('DROP TABLE tariffs')
        db.execute('ALTER TABLE tariffs_new RENAME TO tariffs')
        if db.execute('PRAGMA foreign_key_check').fetchone():
            raise sqlite3.IntegrityError('Invalid references after tariff migration')
        db.commit()
    finally:
        if db.in_transaction:
            db.rollback()
        db.execute('PRAGMA foreign_keys=ON')


class Tariffs:
    def __init__(self, core, *, manual_review_enabled=None):
        self.core, self.db = core, core.db
        if manual_review_enabled is None:
            value = os.environ.get('COMMERCIAL_MANUAL_PAYMENT_REVIEW', '0')
            if value not in ('0', '1'):
                raise TariffError('COMMERCIAL_MANUAL_PAYMENT_REVIEW must be 0 or 1')
            manual_review_enabled = value == '1'
        if type(manual_review_enabled) is not bool:
            raise TariffError('Недопустимый режим ручной проверки.')
        self.manual_review_enabled = manual_review_enabled
        self._locks = tuple(asyncio.Lock() for _ in range(64))
        _upgrade_tariff_days(self.db)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS tariffs(
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL, days INTEGER NOT NULL CHECK(days > 0),
                price_minor INTEGER NOT NULL CHECK(price_minor BETWEEN 1 AND 1000000000),
                sort_order INTEGER NOT NULL CHECK(sort_order BETWEEN 0 AND 10000),
                status TEXT NOT NULL CHECK(status IN ('hidden','published','archived')),
                version INTEGER NOT NULL CHECK(version>0), actor INTEGER NOT NULL,
                created INTEGER NOT NULL, updated INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS tariff_display ON tariffs(status,sort_order,id);
            CREATE TABLE IF NOT EXISTS tariff_orders(
                id INTEGER PRIMARY KEY, uid INTEGER NOT NULL REFERENCES commercial_users(uid),
                tariff_id INTEGER NOT NULL REFERENCES tariffs(id), tariff_version INTEGER NOT NULL,
                name TEXT NOT NULL, days INTEGER NOT NULL, price_minor INTEGER NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending','crediting','approved','rejected','cancelled','review')),
                request_key TEXT UNIQUE,
                receipt_digest TEXT UNIQUE, reviewer INTEGER, closed_by INTEGER, reason TEXT NOT NULL DEFAULT '',
                created INTEGER NOT NULL, updated INTEGER NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS tariff_order_live ON tariff_orders(uid)
                WHERE state IN ('pending','crediting','review');
            CREATE INDEX IF NOT EXISTS tariff_order_admin ON tariff_orders(state,created,id);
            CREATE INDEX IF NOT EXISTS tariff_order_history ON tariff_orders(uid,id DESC);
            -- Preserve the origin even if a customer resets an invoice to change method.
            -- Existing unpaid legacy orders stay payable, cancellable and reconcilable.
            CREATE TABLE IF NOT EXISTS online_orders(
                rid INTEGER PRIMARY KEY REFERENCES tariff_orders(id)
            );
        """)
        self.growth = Growth(core)
        from .promos import Promotions
        self.promos = Promotions(self)
        from .payments import Checkout
        self.checkout = Checkout(self)

    @property
    def max_days(self):
        return self.core.duration_limit()

    def customer(self, uid):
        if self.core.user(uid) is None or self.core.status(uid) in ('blocked', 'unavailable'):
            raise TariffError('Раздел недоступен.')

    def admin(self, actor):
        # A migrated family profile can have unavailable VPN access. Administration
        # depends on the registered, unblocked Telegram admin, not on buying a plan.
        user = self.core.user(actor) if type(actor) is int and actor in self.core.cfg.admins else None
        if not user or user['blocked']:
            raise TariffError('Раздел недоступен.')

    @contextlib.contextmanager
    def _transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def _now(self):
        return int(self.core.clock())

    def fields(self, name, days, price_minor, sort_order):
        return (_text(name, 70, 'название'), _int(days, 1, self.max_days, 'дни'),
                _int(price_minor, 1, MAX_PRICE, 'цена в копейках'),
                _int(sort_order, 0, 10000, 'порядок'))

    def _tariff(self, tariff_id):
        row = self.db.execute('SELECT * FROM tariffs WHERE id=?', (_pk(tariff_id),)).fetchone()
        if row is None:
            raise TariffError('Тариф не найден.')
        return row

    def tariff(self, actor, tariff_id):
        self.admin(actor)
        return self._tariff(tariff_id)

    def create(self, actor, name, days, price_minor, sort_order=0):
        self.admin(actor)
        vals = self.fields(name, days, price_minor, sort_order)
        cur = self.db.execute("""INSERT INTO tariffs(name,days,price_minor,sort_order,status,version,actor,created,updated)
                                 VALUES(?,?,?,?,'hidden',1,?,?,?)""",
                              (*vals, actor, self._now(), self._now()))
        return self._tariff(cur.lastrowid)

    def edit(self, actor, tariff_id, version, *, name, days, price_minor, sort_order):
        self.admin(actor)
        vals = self.fields(name, days, price_minor, sort_order)
        with self._transaction():
            row = self._tariff(tariff_id)
            if row['version'] != _pk(version) or row['status'] == 'archived':
                raise TariffError('Карточка устарела. Откройте актуальный тариф.')
            self.db.execute("""UPDATE tariffs SET name=?,days=?,price_minor=?,sort_order=?,version=version+1,actor=?,updated=?
                                WHERE id=?""", (*vals, actor, self._now(), tariff_id))
        return self._tariff(tariff_id)

    def set_status(self, actor, tariff_id, version, status):
        self.admin(actor)
        if status not in ('published', 'hidden', 'archived'):
            raise TariffError('Недопустимое состояние тарифа.')
        with self._transaction():
            row = self._tariff(tariff_id)
            if row['version'] != _pk(version) or row['status'] == 'archived':
                raise TariffError('Карточка устарела. Откройте актуальный тариф.')
            if status == 'published' and row['days'] > self.max_days:
                raise TariffError('Срок превышает допустимую длительность.')
            if row['status'] != status:
                self.db.execute('UPDATE tariffs SET status=?,version=version+1,actor=?,updated=? WHERE id=?',
                                (status, actor, self._now(), tariff_id))
        return self._tariff(tariff_id)

    def _paged(self, table, where, args, page, order):
        page = _int(page, 0, 2**31 - 1, 'страница')
        total = self.db.execute(f'SELECT count(*) FROM {table} WHERE {where}', args).fetchone()[0]
        page = min(page, max(total - 1, 0) // PAGE)
        rows = self.db.execute(f'SELECT * FROM {table} WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?',
                               (*args, PAGE, page * PAGE)).fetchall()
        return rows, page, total

    def catalog(self, uid, page=0):
        self.customer(uid)
        return self._paged('tariffs', "status='published' AND days<=?", (self.max_days,), page, 'sort_order,id')

    def staff_catalog(self, actor, page=0):
        self.admin(actor)
        return self._paged('tariffs', '1', (), page, "status='archived',sort_order,id")

    def quote(self, uid, tariff_id, version, promo_code=None):
        self.customer(uid)
        row = self._tariff(tariff_id)
        if row['version'] != _pk(version) or row['status'] != 'published' or row['days'] > self.max_days:
            raise TariffError('Тариф изменился или больше недоступен. Обновите список.')
        if promo_code is not None:
            return dict(row, **self.promos.price(uid, promo_code, row['price_minor']))
        early = self.promos.early_price(uid,row['price_minor'])
        return dict(row, **early) if early else row

    def request(self, uid, tariff_id, version, request_key=None, *, promo_code=None, expected_price=None, provider_only=False):
        self.customer(uid)
        if request_key is None:
            request_key = secrets.token_hex(16)
        if not isinstance(request_key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', request_key):
            raise TariffError('Некорректный номер запроса.')
        with self._transaction():
            previous = self.db.execute('SELECT * FROM tariff_orders WHERE request_key=?', (request_key,)).fetchone()
            if previous:
                from .promos import normalize
                previous = self._order(previous['id'])
                expected_code = normalize(promo_code) if promo_code is not None else None
                if (previous['uid'], previous['tariff_id'], previous['tariff_version'], previous['promo_code']) != (uid, tariff_id, version, expected_code):
                    raise TariffError('Заказ уже существует.')
                return previous
            row = self.quote(uid, tariff_id, version, promo_code)
            if expected_price is not None and row['price_minor'] != expected_price:
                raise TariffError('Цена изменилась. Выберите тариф ещё раз перед подтверждением.')
            remaining = max(0, (self.core.expires(uid) or 0) - self._now())
            if remaining + row['days'] * DAY > self.max_days * DAY:
                raise TariffError('Суммарный срок превысит лимит подписки. Выберите меньший срок.')
            if self.db.execute("SELECT id FROM tariff_orders WHERE uid=? AND state IN ('pending','crediting','review')", (uid,)).fetchone():
                raise TariffError('Есть незавершённый заказ. Откройте «Мои заказы» для оплаты или отмены.')
            cur = self.db.execute("""INSERT INTO tariff_orders(uid,tariff_id,tariff_version,name,days,price_minor,state,
                                    request_key,created,updated) VALUES(?,?,?,?,?,?,'pending',?,?,?)""",
                                  (uid, tariff_id, version, row['name'], row['days'], row['price_minor'], request_key,
                                   self._now(), self._now()))
            rid = cur.lastrowid
            if provider_only:
                self.db.execute('INSERT INTO online_orders(rid) VALUES(?)', (rid,))
            if promo_code is not None or 'early_percent' in row.keys():
                self.promos.record(uid, rid, row)
        return self._order(rid)

    def _order(self, rid):
        row = self.db.execute("""SELECT o.*, p.code AS promo_code, t.percent AS promo_percent, e.percent AS early_percent,
            COALESCE(t.base_price_minor,e.base_price_minor) AS base_price_minor
            FROM tariff_orders o LEFT JOIN promo_order_terms t ON t.order_id=o.id
            LEFT JOIN promo_codes p ON p.id=t.promo_id LEFT JOIN promo_early_terms e ON e.order_id=o.id WHERE o.id=?""", (_pk(rid),)).fetchone()
        if row is None:
            raise TariffError('Заказ не найден.')
        return row

    def order(self, actor, rid, *, staff=False):
        if staff:
            self.admin(actor)
        else:
            self.customer(actor)
        row = self._order(rid)
        if not staff and row['uid'] != actor:
            raise TariffError('Заказ не найден.')
        return row

    def history(self, uid, page=0):
        self.customer(uid)
        return self._paged('tariff_orders', 'uid=?', (uid,), page, 'id DESC')

    def queue(self, actor, page=0):
        self.admin(actor)
        return self._paged('tariff_orders', RECONCILIATION, (), page,
                           "state='pending',created,id")

    def cancel(self, uid, rid):
        self.order(uid, rid)
        self.checkout.unlocked(rid)
        if not self.db.execute("""UPDATE tariff_orders SET state='cancelled',closed_by=?,updated=?
                                  WHERE id=? AND uid=? AND state='pending' AND receipt_digest IS NULL""",
                               (uid, self._now(), rid, uid)).rowcount:
            raise TariffError('Заказ уже нельзя отменить. Обратитесь в поддержку.')
        return self._order(rid)

    def reject(self, actor, rid, reason, *, resolved=False):
        self.admin(actor)
        self.checkout.unlocked(rid)
        reason = _text(reason, 240, 'причина')
        with self._transaction():
            row = self._order(rid)
            op = self.core.operation_state(f'purchase:{rid}')
            allowed = row['state'] == 'pending' and row['receipt_digest'] is None and op is None
            if (resolved is True and row['state'] == 'review'
                    and (row['receipt_digest'] is not None or (row['promo_percent']==100 and row['reviewer'] is not None))
                    and op in (None, 'cancelled')):
                # This confirms an external resolution, never performs a refund.
                allowed = True
            if not allowed:
                raise TariffError('Заказ нельзя закрыть. Сначала завершите сверку начисления.')
            self.db.execute("UPDATE tariff_orders SET state='rejected',reason=?,closed_by=?,updated=? WHERE id=?",
                            (reason, actor, self._now(), rid))
        return self._order(rid)

    def _digest(self, receipt):
        try:
            return self.growth.receipt_digest(receipt)
        except ReviewError as exc:
            raise TariffError(str(exc)) from None

    def _assert_manual(self):
        if not self.manual_review_enabled:
            raise TariffError('Ручная проверка оплаты выключена. Принимать оплату сейчас нельзя.')

    def provider_only(self, rid):
        return bool(self.db.execute('SELECT 1 FROM online_orders WHERE rid=?', (rid,)).fetchone()
                    or self.checkout.get(rid))

    def _confirm(self, actor, rid, digest):
        self.admin(actor)
        self._assert_manual()
        if self.provider_only(rid):
            raise TariffError('Этот заказ подтверждает только платёжная система.')
        self.checkout.unlocked(rid)
        if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
            raise TariffError('Подтверждение устарело.')
        with self._transaction():
            row = self._order(rid)
            if row['price_minor'] <= 0:
                raise TariffError('Бесплатный заказ нельзя подтверждать как оплату.')
            if row['receipt_digest'] is not None:
                if row['receipt_digest'] != digest:
                    raise TariffError('Для заказа уже сохранено другое подтверждение.')
                return row
            if row['state'] != 'pending':
                raise TariffError('Заказ больше не ожидает проверки.')
            self.customer(row['uid'])
            if not self.core.cfg.commercial_issuance:
                raise TariffError('Коммерческая выдача выключена. Принимать оплату сейчас нельзя.')
            # Even a receipt recorded by the legacy V4 payment screen is considered
            # used, independently of whether that historic referral was rewarded.
            if (self.db.execute('SELECT id FROM tariff_orders WHERE receipt_digest=?', (digest,)).fetchone()
                    or self.db.execute('SELECT invitee FROM growth_payments WHERE receipt_digest=?', (digest,)).fetchone()):
                raise TariffError('Этот идентификатор оплаты уже зарегистрирован.')
            self.db.execute("UPDATE tariff_orders SET state='crediting',receipt_digest=?,reviewer=?,updated=? WHERE id=?",
                            (digest, actor, self._now(), rid))
        return self._order(rid)

    async def approve_free(self, actor, rid):
        """Explicit admin review; $0 promo fulfillment is never a payment."""
        self.admin(actor)
        with self._transaction():
            row = self._order(rid)
            if row['price_minor'] != 0 or row['promo_percent'] != 100 or row['receipt_digest'] is not None:
                raise TariffError('Это не бесплатный заказ.')
            if row['state'] == 'pending':
                self.customer(row['uid'])
                if not self.core.cfg.commercial_issuance:
                    raise TariffError('Выдача этому пользователю сейчас недоступна.')
                self.db.execute("UPDATE tariff_orders SET state='crediting',reviewer=?,updated=? WHERE id=?",
                                (actor,self._now(),rid))
            elif row['state'] not in ('crediting','review','approved'):
                raise TariffError('Заказ закрыт.')
        return await self.retry(actor, rid)

    async def approve(self, actor, rid, receipt):
        """Manually verify an independently checked external reference. No charges."""
        return await self.approve_digest(actor, rid, self._digest(receipt))

    async def approve_digest(self, actor, rid, digest):
        self._confirm(actor, rid, digest)
        return await self.retry(actor, rid)

    async def retry(self, actor, rid):
        self.admin(actor)
        _pk(rid)
        async with self._locks[rid % len(self._locks)]:
            row = self._order(rid)
            operation_id = f'purchase:{rid}'
            free = (row['price_minor'] == 0 and row['promo_percent'] == 100
                    and row['reviewer'] is not None and row['receipt_digest'] is None)
            if not free and not self.checkout.verified(row):
                self._assert_manual()
            if row['state'] == 'approved':
                return row
            if row['state'] not in ('crediting', 'review') or (not free and not row['receipt_digest']):
                raise TariffError('Для этого заказа нет подтверждения оплаты.')
            operation = self.core.operation_state(operation_id)
            if operation == 'cancelled':
                self.db.execute("UPDATE tariff_orders SET state='review',updated=? WHERE id=?",
                                (self._now(), rid))
                raise TariffError('Начисление отменено. Нужна ручная сверка; повтор невозможен.')
            if operation != 'done':
                # Credit only while this durable request is in flight. A review
                # (no core intent) can be externally resolved, but not during
                # a provider call or while the core holds a pending intent.
                if operation is None:
                    try:
                        self.customer(row['uid'])
                        remaining = max(0, (self.core.expires(row['uid']) or 0) - self._now())
                        if remaining + row['days'] * DAY > self.max_days * DAY:
                            raise TariffError('Суммарный срок превышает лимит. Нужна ручная сверка.')
                    except TariffError:
                        self.db.execute("UPDATE tariff_orders SET state='review',updated=? WHERE id=?",
                                        (self._now(), rid))
                        raise
                    self.db.execute("UPDATE tariff_orders SET state='crediting',updated=? WHERE id=?",
                                    (self._now(), rid))
                try:
                    # Reuse the initial reviewer and duration. The core will reject any replay
                    # with different parameters; concurrent callbacks cannot extend twice.
                    await self.core.grant(row['reviewer'], row['uid'], row['days'], operation_id=operation_id)
                except (Busy, Pending, PermissionError, ValueError):
                    operation = self.core.operation_state(operation_id)
                    if operation == 'cancelled':
                        self.db.execute("UPDATE tariff_orders SET state='review',updated=? WHERE id=?",
                                        (self._now(), rid))
                        raise TariffError('Начисление отменено. Нужна ручная сверка.') from None
                    if operation != 'done':
                        if operation is None:
                            self.db.execute("UPDATE tariff_orders SET state='review',updated=? WHERE id=?",
                                            (self._now(), rid))
                        raise TariffError('Проверка оплаты сохранена, начисление не подтверждено. '
                                          'Проверьте лимит срока, права и состояние сервера; повторите позже.') from None
            # If the process died after core committed but before purchase finalization,
            # journal state, not current live status, proves the past grant.
            reward_candidate = False
            with self._transaction():
                row = self._order(rid)
                if row['state'] == 'approved':
                    return row
                if row['state'] not in ('crediting','review') or self.core.operation_state(operation_id) != 'done':
                    raise TariffError('Начисление пока не подтверждено.')
                self.db.execute("UPDATE tariff_orders SET state='approved',closed_by=?,updated=? WHERE id=?", (actor, self._now(), rid))
                if not free and self.growth.payment(actor, row['uid']) is None:
                    # Only a successfully credited order can register a first payment.
                    # Existing Growth queue handles the bonus, not tariff fulfillment.
                    paid = self.growth.verify_payment(actor, row['uid'], row['receipt_digest'], order_id=rid)
                    reward_candidate = paid['state'] == 'pending'
            if reward_candidate:
                try:
                    # Independent of the buyer's committed grant. The existing
                    # stable referral intent/queue makes uncertain rewards retryable.
                    await self.growth.reward(actor, row['uid'])
                except Exception:
                    # No exception from this independent, best-effort bonus
                    # may turn a committed purchase into an apparent failure.
                    pass
            return self._order(rid)


class TariffInput(StatesGroup):
    rate = State()
    promo = State()
    fields = State()
    why = State()
    receipt = State()
    confirm = State()


def _kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows if row
    ])


def _private(message, actor):
    return (actor and not actor.is_bot and isinstance(message, Message)
            and message.chat.type == ChatType.PRIVATE and message.chat.id == actor.id)


def _summary(row):
    result = f"{row['name']}\nСрок: {row['days']} дн.\nЦена: {money(row['price_minor'])}"
    if 'promo_code' in row.keys() and row['promo_code']:
        result += f" (было {money(row['base_price_minor'])})\nПромокод: {row['promo_code']} · −{row['promo_percent']}%"
    elif 'early_percent' in row.keys() and row['early_percent']:
        result += f" (было {money(row['base_price_minor'])})\nПерсональная скидка: −{row['early_percent']}% на первую покупку."
    return result


def _status(row):
    if row['state'] == 'pending' and not row['price_minor']:
        return 'Ожидает бесплатной активации'
    return ORDER_STATE[row['state']]


def _order_summary(row):
    result = f"Заказ №{row['id']}\n\n{_summary(row)}\n\n{_status(row)}."
    if row['reason']:
        result += '\nПричина: ' + row['reason']
    return result


def _pages(page, total, prefix):
    return ([('Назад', prefix + str(page-1))] if page else []) + (
            [('Далее', prefix + str(page+1))] if (page+1)*PAGE < total else [])


def tariff_router(core):
    router = Router(name='commercial-tariffs')
    store = Tariffs(core)
    from .promos import promo_admin_router
    router.include_router(promo_admin_router(store))

    async def answer(m, text, *rows):
        await m.answer(text, reply_markup=_kb(*rows), **PRIVATE)

    async def catalogue(m, uid, page):
        rows, page, n = store.catalog(uid, page)
        buttons = [[(f"{r['name']} · {money(r['price_minor'])}", f"t:choose:{r['id']}:{r['version']}")] for r in rows]
        await answer(m, 'Тарифы\n\n' + (RULE if n else 'Опубликованных тарифов пока нет.'),
                     *buttons, _pages(page, n, 't:catalog:'), [('Мои заказы','t:history:0')], [('В меню','c:home')])

    async def admin_home(m):
        await answer(m, 'Тарифы и заказы\n\nСрок подписки начисляется после подтверждения платежа платёжной системой.',
                     [('Настройки оплаты','t:settings')],
                     [('Новый тариф','t:new'), ('Создать промокод','p:new')],
                     [('Каталог','t:staff:0'), ('Промокоды','p:list:0')], [('Заказы на сверку','t:queue:0')], [('Управление','a:home')])

    async def settings(m):
        pay = store.checkout
        rate = pay.rate
        stars = f"1 Star = {money(rate)} · 190 ₽ → {store.checkout.stars(19000, rate)} XTR" if rate else 'отключены'
        crypto = ('включён' if pay.crypto else
                  'выключен · CRYPTO_PAY_ENABLED=0' if pay.token else 'не задан CRYPTO_PAY_TOKEN на сервере')
        await answer(m, f'Оплата\n\nTelegram Stars · {stars}\nCrypto Bot · {crypto}\n\n'
                     'Криптовалюту пересчитывает Crypto Bot при оплате. Токены в чат не отправляйте.',
                     [('Изменить курс Stars','t:rate')],
                     [('Проверить Crypto Bot','t:crypto-test')] if pay.token else [],
                     [('К тарифам','t:admin')])

    async def staff_list(m, uid, page):
        rows, page, n = store.staff_catalog(uid, page)
        buttons = [[(f"{r['name']} · {TARIFF_STATE[r['status']]}", f"t:tariff:{r['id']}")] for r in rows]
        await answer(m, f'Каталог · {n}\nСтраница {page+1}', *buttons, _pages(page,n,'t:staff:'),
                     [('Новый тариф','t:new')], [('К управлению тарифами','t:admin')])

    async def tariff_detail(m, uid, tid):
        r = store.tariff(uid, tid)
        base = f'{tid}:{r["version"]}'
        actions = []
        if r['status'] != 'archived':
            actions.append([('Редактировать', 't:edit:' + base)])
            actions.append([(('Скрыть' if r['status']=='published' else 'Опубликовать'),
                             't:set:'+base+(':'+'h' if r['status']=='published' else ':p')),
                            ('В архив','t:set:'+base+':a')])
        await answer(m, _summary(r) + f"\n\n{TARIFF_STATE[r['status']]} · Порядок {r['sort_order']}", *actions,
                     [('К каталогу','t:staff:0')])

    async def order_list(m, uid, page, staff):
        rs, page, n = store.queue(uid,page) if staff else store.history(uid,page)
        buttons = [[(f"№{r['id']} · {_status(r)}", ('t:view:' if staff else 't:own:') + str(r['id']))] for r in rs]
        await answer(m, ('Заказы на сверку' if staff else 'Мои заказы') + f' · {n}', *buttons,
                     _pages(page,n,'t:queue:' if staff else 't:history:'),
                     [('К тарифам', 't:admin' if staff else 't:customer')])

    async def order_detail(m, uid, rid, staff):
        r = store.order(uid,rid,staff=staff)
        actions = []
        if staff:
            text = _order_summary(r) + f"\nКлиент: ID {r['uid']}\n" + (
                'Бесплатный заказ по промокоду.' if r['promo_percent']==100 else
                ('Проверка оплаты сохранена.' if r['receipt_digest'] else 'Оплата не проверена.'))
            if r['state']=='pending':
                if r['promo_percent']==100:
                    actions.append([('Подтвердить бесплатную выдачу',f't:free:{rid}')])
                elif store.manual_review_enabled and not store.provider_only(rid):
                    actions.append([('Проверить оплату',f't:pay:{rid}')])
                if not store.provider_only(rid):
                    actions.append([('Закрыть с причиной',f't:reject:{rid}')])
            elif r['state'] in ('crediting','review'):
                if store.manual_review_enabled or r['promo_percent']==100 or store.checkout.verified(r):
                    actions.append([('Продолжить сверку',f't:retry:{rid}')])
                if r['state']=='review' and core.operation_state(f'purchase:{rid}') in (None,'cancelled'):
                    actions.append([('Закрыть после ручной сверки',f't:resolve:{rid}')])
            actions.append([('К сверке','t:queue:0')])
        else:
            text = _order_summary(r)
            if r['state']=='pending':
                if r['price_minor'] and not store.checkout.get(rid):
                    text += ('\n\nВыберите способ оплаты или отмените заказ, чтобы сменить тариф.'
                             if store.checkout.methods(r['price_minor']) else
                             '\n\nОплата временно недоступна. Этот заказ можно отменить без списания.')
                actions.extend(store.checkout.buttons(r))
                if not store.checkout.get(rid):
                    actions.append([('Отменить заказ',f't:cancel:{rid}')])
            actions += [[('Подписка','c:sub'), ('Поддержка','s:new')],[('Мои заказы','t:history:0')]]
        await answer(m,text,*actions)

    async def confirmation(m, state, memo, prompt, back, extra=()):
        token = secrets.token_hex(8)
        await state.set_state(TariffInput.confirm)
        await state.set_data({**memo,'token':token,'created':time.time()})
        await answer(m,prompt,[('Подтверждаю',f't:ok:{token}')],list(extra),[('Назад',back)])

    async def tariff_preview(m, state, memo, fields):
        vals=store.fields(**fields)
        memo['fields']=dict(zip(('name','days','price_minor','sort_order'),vals))
        prompt=_summary(memo['fields'])+'\nПорядок: '+str(vals[3])+'\n\n'+(
            'Создать черновик? Чтобы клиенты увидели тариф, затем нажмите «Опубликовать».'
            if memo['action']=='create' else 'Сохранить новую версию? Условия уже созданных заказов не изменятся.')
        return await confirmation(m,state,memo,prompt,'t:staff:0')

    async def quote_screen(m, state, uid, tid, ver, promo_code=None):
        row=store.quote(uid,tid,ver,promo_code)
        memo={'actor':uid,'action':'order','tid':tid,'version':ver,'promo':promo_code,'expected_price':row['price_minor']}
        extra=[('Другой промокод' if promo_code else 'Ввести промокод',f't:promo:{tid}:{ver}')]
        if promo_code:
            extra.append(('Убрать код',f't:choose:{tid}:{ver}'))
        pending = store.db.execute("""SELECT id FROM tariff_orders WHERE uid=?
            AND state IN ('pending','crediting','review')""",(uid,)).fetchone()
        if pending:
            await state.clear()
            return await order_detail(m, uid, pending[0], False)
        if row['price_minor'] == 0:
            return await confirmation(m,state,memo,_summary(row)+'\n\nАктивировать подписку?','t:customer',extra)
        token = secrets.token_hex(8)
        methods = store.checkout.methods(row['price_minor'])
        memo.update(token=token,created=time.time(),methods=methods,rate=store.checkout.rate)
        await state.set_state(TariffInput.confirm)
        await state.set_data(memo)
        options = [[(label, f't:buy:{method}:{token}')] for method,label in methods.items()]
        prompt = ('Выберите способ оплаты. После оплаты бот автоматически добавит дни к подписке; оставшиеся дни сохранятся.') if options else 'Оплата временно недоступна.'
        if 'crypto' in methods:
            prompt += ' Курс криптовалюты покажет Crypto Bot.'
        return await answer(m, _summary(row)+'\n\n'+prompt, *options, extra, [('Назад','t:customer')])

    async def execute(q, state, token, method=None):
        if await state.get_state()!=TariffInput.confirm.state:
            raise TariffError('Подтверждение устарело.')
        memo = await state.get_data()
        if (memo.get('token')!=token or memo.get('actor')!=q.from_user.id
                or not 0 <= time.time()-memo.get('created',0) <= TTL):
            raise TariffError('Подтверждение устарело.')
        await state.clear()  # stale/cross-chat button never repeats a financial decision
        actor, action, m = q.from_user.id,memo['action'],q.message
        if method and (action!='order' or method not in memo.get('methods',{})):
            raise TariffError('Способ оплаты недоступен.')
        if action=='rate':
            store.checkout.set_rate(actor,memo['rate'],memo['previous'])
            return await settings(m)
        if action=='create':
            r=store.create(actor,**memo['fields'])
            return await tariff_detail(m,actor,r['id'])
        if action=='edit':
            r=store.edit(actor,memo['tid'],memo['version'],**memo['fields'])
            return await tariff_detail(m,actor,r['id'])
        if action=='status':
            r=store.set_status(actor,memo['tid'],memo['version'],memo['status'])
            return await tariff_detail(m,actor,r['id'])
        if action=='order':
            if method == 'xtr' and memo['rate'] != store.checkout.rate:
                raise TariffError('Курс Stars изменился. Откройте тариф заново.')
            if method and method not in store.checkout.methods(memo['expected_price']):
                raise TariffError('Способ оплаты недоступен. Откройте тариф заново.')
            if not method and memo.get('expected_price') != 0:
                raise TariffError('Выберите способ оплаты.')
            r=store.request(actor,memo['tid'],memo['version'],request_key=token,promo_code=memo.get('promo'),
                            expected_price=memo.get('expected_price'), provider_only=bool(method))
            if method:
                return await store.checkout.open_invoice(m,actor,r['id'],method)
            if r['promo_percent']==100 and os.getenv('COMMERCIAL_AUTO_PROMO','1')=='1':
                await store.approve_free(min(core.cfg.admins),r['id'])
            return await order_detail(m,actor,r['id'],False)
        if action=='cancel':
            store.cancel(actor,memo['rid'])
            return await order_detail(m,actor,memo['rid'],False)
        if action in ('reject','resolve'):
            store.reject(actor,memo['rid'],memo['reason'],resolved=action=='resolve')
        elif action=='free':
            await store.approve_free(actor,memo['rid'])
        elif action=='approve':
            await store.approve_digest(actor,memo['rid'],memo['digest'])
        elif action=='retry':
            await store.retry(actor,memo['rid'])
        else:
            raise TariffError('Неизвестное действие.')
        await order_detail(m,actor,memo['rid'],True)

    @router.callback_query(F.data.startswith('t:'))
    async def callbacks(q: CallbackQuery,state: FSMContext):
        if not _private(q.message,q.from_user):
            await q.answer('Только в личном чате.',show_alert=True)
            return
        uid,m,d = q.from_user.id,q.message,q.data or ''
        # A non-admin cannot spoof any tariff staff callback.
        try:
            (store.admin if uid in core.cfg.admins else store.customer)(uid)
            await q.answer()
            if match := re.fullmatch(r't:buy:(crypto|xtr):([0-9a-f]{16})', d):
                return await execute(q,state,match[2],match[1])
            if d.startswith('t:ok:'):
                if not re.fullmatch(r't:ok:[0-9a-f]{16}',d): raise TariffError('Подтверждение устарело.')
                return await execute(q,state,d.split(':')[-1])
            await state.clear()
            if d=='t:customer':
                return await catalogue(m,uid,0)
            if re.fullmatch(r't:(catalog|history|own|cancel):[0-9]{1,19}',d):
                action,n=d.split(':')[1:]
                n=int(n)
                if action=='catalog': return await catalogue(m,uid,n)
                if action=='history': return await order_list(m,uid,n,False)
                r=store.order(uid,n)
                if action=='own': return await order_detail(m,uid,n,False)
                if r['state']!='pending': raise TariffError('Заказ уже нельзя отменить.')
                return await confirmation(m,state,{'actor':uid,'action':'cancel','rid':n},
                                          f'Отменить заказ №{n}?',f't:own:{n}')
            if re.fullmatch(r't:(choose|promo):[0-9]{1,19}:[0-9]{1,19}',d):
                tid,ver=map(int,d.split(':')[2:])
                if d.startswith('t:choose:'):
                    return await quote_screen(m,state,uid,tid,ver)
                store.quote(uid,tid,ver)
                await state.set_state(TariffInput.promo)
                await state.set_data({'actor':uid,'tid':tid,'version':ver})
                return await answer(m,'Введите промокод одним сообщением.',[('Без промокода',f't:choose:{tid}:{ver}')])
            store.admin(uid)
            if d=='t:settings':
                return await settings(m)
            if d=='t:crypto-test':
                if not store.checkout.token:
                    raise TariffError('На сервере не задан CRYPTO_PAY_TOKEN.')
                try:
                    app = await store.checkout.api('getMe')
                    ok = bool(app.get('app_id'))
                except Exception:
                    ok = False
                return await answer(m, 'Crypto Bot подтвердил подключение. Счёт не создавался.' if ok else
                                    'Подключение не подтверждено. Проверьте токен и доступность Crypto Pay API.',
                                    [('Назад','t:settings')])
            if d=='t:rate':
                await state.set_state(TariffInput.rate)
                await state.set_data({'actor':uid,'previous':store.checkout.rate})
                return await answer(m,'Введите цену одной звезды в рублях, например 1,85. Чтобы отключить Stars, введите 0.',
                                    [('Отмена','t:settings')])
            if d=='t:admin':
                return await admin_home(m)
            if d=='t:new' or re.fullmatch(r't:edit:[0-9]{1,19}:[0-9]{1,19}',d):
                memo={'actor':uid,'action':'create','step':'name','sort_order':0}
                if d!='t:new':
                    tid,ver=map(int,d.split(':')[2:])
                    r=store.tariff(uid,tid)
                    if r['version']!=ver or r['status']=='archived': raise TariffError('Карточка устарела.')
                    memo.update(action='edit',tid=tid,version=ver,sort_order=r['sort_order'])
                await state.set_state(TariffInput.fields)
                await state.set_data(memo)
                return await answer(m, 'Шаг 1 из 3 · Название тарифа\nНапишите название, например «Месяц».',
                                    [('Отмена','t:staff:0')])
            if re.fullmatch(r't:set:[0-9]{1,19}:[0-9]{1,19}:[hpa]',d):
                parts=d.split(':'); tid,ver=int(parts[2]),int(parts[3]); mode={'h':'hidden','p':'published','a':'archived'}[parts[4]]
                r=store.tariff(uid,tid)
                if r['version']!=ver or r['status']=='archived': raise TariffError('Карточка устарела.')
                return await confirmation(m,state,{'actor':uid,'action':'status','tid':tid,'version':ver,'status':mode},
                                          _summary(r)+'\n\nНовое состояние: '+TARIFF_STATE[mode]+'.\nСуществующие заказы не изменятся.',
                                          f't:tariff:{tid}')
            if re.fullmatch(r't:(staff|queue|tariff|view|pay|free|retry|reject|resolve):[0-9]{1,19}',d):
                action,n=d.split(':')[1:]; n=int(n)
                if action=='staff': return await staff_list(m,uid,n)
                if action=='queue': return await order_list(m,uid,n,True)
                if action=='tariff': return await tariff_detail(m,uid,n)
                if action=='view': return await order_detail(m,uid,n,True)
                r=store.order(uid,n,staff=True)
                if action=='free':
                    if r['promo_percent'] != 100 or r['state']!='pending':
                        raise TariffError('Нет открытого бесплатного заказа.')
                    return await confirmation(m,state,{'actor':uid,'rid':n,'action':'free'},
                                              _order_summary(r)+'\nПодтвердить бесплатную выдачу? Реферальный бонус не начисляется.',
                                              f't:view:{n}')
                if action=='retry':
                    if r['promo_percent'] != 100 and not store.checkout.verified(r):
                        store._assert_manual()
                    return await confirmation(m,state,{'actor':uid,'rid':n,'action':'retry'},
                                              'Повторить сверку прежнего начисления по заказу №'+str(n)+'? Срок повторно не добавится.',f't:view:{n}')
                if action=='pay':
                    store._assert_manual()
                    if store.provider_only(n):
                        raise TariffError('Этот заказ подтверждает только платёжная система.')
                    if r['state']!='pending': raise TariffError('Заказ уже обрабатывается.')
                    await state.set_state(TariffInput.receipt)
                    await state.set_data({'actor':uid,'rid':n,'action':'approve'})
                    return await answer(m,_order_summary(r)+'\n\nСверьте сумму, получателя и факт расчёта в разрешённой системе вне бота. Введите только ID операции, без реквизитов, чеков, паролей и кодов.',
                                        [('Назад',f't:view:{n}')])
                await state.set_state(TariffInput.why)
                await state.set_data({'actor':uid,'rid':n,'action':action})
                return await answer(m, 'Введите краткую причину закрытия (до 240 символов). '+
                                    ('Закрывайте только после внешней сверки спорной оплаты; бот не делает возврат.' if action=='resolve' else 'Не указывайте платёжные данные.'),
                                    [('Назад',f't:view:{n}')])
            raise TariffError('Эта кнопка устарела.')
        except (TariffError, ReviewError) as exc:
            await answer(m,str(exc),[('Назад','t:admin' if uid in core.cfg.admins else 't:customer')])

    @router.message(TariffInput.rate, F.text)
    async def input_rate(m: Message, state: FSMContext):
        if not _private(m,m.from_user): return
        memo=await state.get_data()
        try:
            store.admin(m.from_user.id)
            if memo.get('actor')!=m.from_user.id:
                raise TariffError('Форма устарела.')
            rate = 0 if m.text.strip()=='0' else rubles(m.text)
            if rate>100000:
                raise TariffError('Максимальный курс 1 000 ₽ за звезду.')
            prompt = (f"1 Star = {money(rate)}. За 190 ₽ клиент заплатит {store.checkout.stars(19000, rate)} Stars. Сохранить?"
                      if rate else 'Отключить новые платежи Stars?')
            return await confirmation(m,state,dict(memo,action='rate',rate=rate),prompt,'t:settings')
        except TariffError as e:
            await answer(m,str(e),[('Назад','t:settings')])

    @router.message(TariffInput.promo, F.text)
    async def input_promo(m: Message, state: FSMContext):
        if not _private(m,m.from_user): return
        memo=await state.get_data()
        try:
            if memo.get('actor')!=m.from_user.id:
                raise TariffError('Форма устарела.')
            await quote_screen(m,state,m.from_user.id,memo['tid'],memo['version'],m.text.strip())
        except TariffError as e:
            await answer(m,str(e),[('К тарифам','t:customer')])

    @router.message(TariffInput.fields, F.text)
    @router.message(TariffInput.receipt, F.text)
    @router.message(TariffInput.why, F.text)
    async def input_text(m: Message,state: FSMContext):
        if not _private(m,m.from_user): return
        uid=m.from_user.id
        memo=await state.get_data()
        try:
            store.admin(uid)
            if memo.get('actor')!=uid: raise TariffError('Подтверждение устарело.')
            stage=await state.get_state()
            if stage==TariffInput.fields.state:
                raw=(m.text or '').strip()
                step=memo.get('step','name')
                if step=='name' and '\n' in raw:
                    # Previously advertised four-line format remains usable.
                    parts=raw.splitlines()
                    if len(parts)!=4:
                        raise TariffError('Напишите только название. Для быстрого ввода нужны четыре строки: название, дни, цена, порядок.')
                    return await tariff_preview(m,state,memo,dict(name=parts[0],
                        days=_input_count(parts[1],1,store.max_days,'дни'),price_minor=rubles(parts[2]),
                        sort_order=_input_count(parts[3],0,10000,'порядок')))
                if step=='name':
                    name=_text(raw,70,'название')
                    await state.update_data(name=name,step='days')
                    return await answer(m,f'Шаг 2 из 3 · Срок\nСколько дней действует «{name}»? Введите число дней, например 365 или 7305.',
                                        [('Отмена','t:staff:0')])
                if step=='days':
                    days=_input_count(raw,1,store.max_days,'дни',r'дн\.?|день|дня|дней')
                    await state.update_data(days=days,step='price')
                    return await answer(m,'Шаг 3 из 3 · Цена\nВведите цену в рублях, например 199 или 199,90. '
                                        'Чтобы задать порядок в списке, добавьте его второй строкой.',
                                        [('Отмена','t:staff:0')])
                if step!='price':
                    raise TariffError('Форма устарела. Начните заново.')
                lines=raw.splitlines()
                if len(lines) not in (1,2):
                    raise TariffError('Введите цену в рублях. Необязательная вторая строка: порядок в списке.')
                price=rubles(re.sub(r'\s*(?:₽|руб\.?)$','',lines[0],flags=re.I))
                order=_input_count(lines[1],0,10000,'порядок') if len(lines)==2 else memo['sort_order']
                return await tariff_preview(m,state,memo,dict(name=memo['name'],days=memo['days'],
                                                             price_minor=price,sort_order=order))
            r=store.order(uid,memo['rid'],staff=True)
            if stage==TariffInput.receipt.state:
                store._assert_manual()
                memo['digest']=store._digest((m.text or '').strip())
                prompt=_order_summary(r)+'\n\nПодтвердите, что расчёт, точная сумма и получатель проверены в разрешённой системе. После подтверждения срок будет начислен один раз.'
            else:
                memo['reason']=_text(m.text or '',240,'причина')
                prompt=f"Закрыть заказ №{r['id']}?\nПричина: {memo['reason']}"+(
                    '\nРасчёт урегулирован вне бота; возврат бот не выполняет.' if memo['action']=='resolve' else '')
            await confirmation(m,state,memo,prompt,f't:view:{r["id"]}')
        except (TariffError,ReviewError) as exc:
            await answer(m,str(exc)+' Повторите ввод или отмените форму.',[('Отмена','t:admin')])

    @router.message(TariffInput.fields)
    async def need_text(m: Message):
        if _private(m,m.from_user):
            await answer(m,'На этом шаге отправьте текст, не вложение.',[('Отмена','t:staff:0')])
    return router
