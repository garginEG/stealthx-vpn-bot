"""Versioned tariff prices and manual orders; no charge or automatic payment flow."""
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
RULE = ('Заявка не является оплатой. Бот не принимает деньги и не запрашивает реквизиты. '
        'Оплата через бота пока недоступна.')
TARIFF_STATE = {'hidden': 'Скрыт', 'published': 'Опубликован', 'archived': 'В архиве'}
ORDER_STATE = {'pending': 'На рассмотрении', 'crediting': 'Ручная проверка и начисление',
               'approved': 'Начисление обработано', 'rejected': 'Закрыта администратором',
               'cancelled': 'Отменена', 'review': 'Нужна ручная сверка'}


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


def _pk(value):
    return _int(value, 1, 2**63 - 1, 'номер')


def money(kopecks):
    return f'{kopecks // 100:,}'.replace(',', ' ') + f',{kopecks % 100:02d} ₽'


def rubles(raw):
    if not isinstance(raw, str) or not re.fullmatch(r'[0-9]{1,8}(?:[.,][0-9]{1,2})?', raw.strip()):
        raise TariffError('Введите цену в рублях: целое число или не более двух знаков после запятой.')
    whole, _, part = raw.strip().replace(',', '.').partition('.')
    return _int(int(whole) * 100 + int(part.ljust(2, '0')), 1, MAX_PRICE, 'цена в копейках')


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
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS tariffs(
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL, days INTEGER NOT NULL CHECK(days BETWEEN 1 AND 90),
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
        """)
        self.growth = Growth(core)

    @property
    def max_days(self):
        return min(90, self.core.cfg.max_days)

    def customer(self, uid):
        if self.core.user(uid) is None or self.core.status(uid) in ('blocked', 'unavailable'):
            raise TariffError('Раздел недоступен.')

    def admin(self, actor):
        if type(actor) is not int or actor not in self.core.cfg.admins:
            raise TariffError('Раздел недоступен.')
        self.customer(actor)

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

    def quote(self, uid, tariff_id, version):
        self.customer(uid)
        row = self._tariff(tariff_id)
        if row['version'] != _pk(version) or row['status'] != 'published' or row['days'] > self.max_days:
            raise TariffError('Тариф изменился или больше недоступен. Обновите список.')
        return row

    def request(self, uid, tariff_id, version, request_key=None):
        self.customer(uid)
        if request_key is None:
            request_key = secrets.token_hex(16)
        if not isinstance(request_key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', request_key):
            raise TariffError('Некорректный номер запроса.')
        with self._transaction():
            previous = self.db.execute('SELECT * FROM tariff_orders WHERE request_key=?', (request_key,)).fetchone()
            if previous:
                if (previous['uid'], previous['tariff_id'], previous['tariff_version']) != (uid, tariff_id, version):
                    raise TariffError('Заявка уже существует.')
                return previous
            row = self.quote(uid, tariff_id, version)
            remaining = max(0, (self.core.expires(uid) or 0) - self._now())
            if remaining + row['days'] * DAY > self.max_days * DAY:
                raise TariffError('Суммарный срок превысит лимит подписки. Выберите меньший срок.')
            if self.db.execute("SELECT id FROM tariff_orders WHERE uid=? AND state IN ('pending','crediting','review')", (uid,)).fetchone():
                raise TariffError('У вас уже есть открытая заявка. Откройте «Мои заявки».')
            cur = self.db.execute("""INSERT INTO tariff_orders(uid,tariff_id,tariff_version,name,days,price_minor,state,
                                    request_key,created,updated) VALUES(?,?,?,?,?,?,'pending',?,?,?)""",
                                  (uid, tariff_id, version, row['name'], row['days'], row['price_minor'], request_key,
                                   self._now(), self._now()))
            rid = cur.lastrowid
        return self._order(rid)

    def _order(self, rid):
        row = self.db.execute('SELECT * FROM tariff_orders WHERE id=?', (_pk(rid),)).fetchone()
        if row is None:
            raise TariffError('Заявка не найдена.')
        return row

    def order(self, actor, rid, *, staff=False):
        if staff:
            self.admin(actor)
        else:
            self.customer(actor)
        row = self._order(rid)
        if not staff and row['uid'] != actor:
            raise TariffError('Заявка не найдена.')
        return row

    def history(self, uid, page=0):
        self.customer(uid)
        return self._paged('tariff_orders', 'uid=?', (uid,), page, 'id DESC')

    def queue(self, actor, page=0):
        self.admin(actor)
        return self._paged('tariff_orders', "state IN ('pending','crediting','review')", (), page,
                           "state='pending',created,id")

    def cancel(self, uid, rid):
        self.order(uid, rid)
        if not self.db.execute("""UPDATE tariff_orders SET state='cancelled',closed_by=?,updated=?
                                  WHERE id=? AND uid=? AND state='pending' AND receipt_digest IS NULL""",
                               (uid, self._now(), rid, uid)).rowcount:
            raise TariffError('Заявку уже нельзя отменить. Обратитесь в поддержку.')
        return self._order(rid)

    def reject(self, actor, rid, reason, *, resolved=False):
        self.admin(actor)
        reason = _text(reason, 240, 'причина')
        with self._transaction():
            row = self._order(rid)
            op = self.core.operation_state(f'purchase:{rid}')
            allowed = row['state'] == 'pending' and row['receipt_digest'] is None and op is None
            if (resolved is True and row['state'] == 'review'
                    and row['receipt_digest'] is not None and op in (None, 'cancelled')):
                # This confirms an external resolution, never performs a refund.
                allowed = True
            if not allowed:
                raise TariffError('Заявку нельзя закрыть. Сначала завершите сверку начисления.')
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

    def _confirm(self, actor, rid, digest):
        self.admin(actor)
        self._assert_manual()
        if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
            raise TariffError('Подтверждение устарело.')
        with self._transaction():
            row = self._order(rid)
            if row['receipt_digest'] is not None:
                if row['receipt_digest'] != digest:
                    raise TariffError('Для заявки уже сохранено другое подтверждение.')
                return row
            if row['state'] != 'pending':
                raise TariffError('Заявка больше не ожидает проверки.')
            self.customer(row['uid'])
            if row['uid'] not in self.core.cfg.allowed and not self.core.cfg.commercial_issuance:
                raise TariffError('Коммерческая выдача выключена. Принимать оплату сейчас нельзя.')
            # Even a receipt recorded by the legacy V4 payment screen is considered
            # used, independently of whether that historic referral was rewarded.
            if (self.db.execute('SELECT id FROM tariff_orders WHERE receipt_digest=?', (digest,)).fetchone()
                    or self.db.execute('SELECT invitee FROM growth_payments WHERE receipt_digest=?', (digest,)).fetchone()):
                raise TariffError('Этот идентификатор оплаты уже зарегистрирован.')
            self.db.execute("UPDATE tariff_orders SET state='crediting',receipt_digest=?,reviewer=?,updated=? WHERE id=?",
                            (digest, actor, self._now(), rid))
        return self._order(rid)

    async def approve(self, actor, rid, receipt):
        """Manually verify an independently checked external reference. No charges."""
        return await self.approve_digest(actor, rid, self._digest(receipt))

    async def approve_digest(self, actor, rid, digest):
        self._confirm(actor, rid, digest)
        return await self.retry(actor, rid)

    async def retry(self, actor, rid):
        self.admin(actor)
        self._assert_manual()
        _pk(rid)
        async with self._locks[rid % len(self._locks)]:
            row = self._order(rid)
            operation_id = f'purchase:{rid}'
            if row['state'] == 'approved':
                return row
            if row['state'] not in ('crediting', 'review') or not row['receipt_digest']:
                raise TariffError('Нет подтверждения оплаты для этой заявки.')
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
                if self.growth.payment(actor, row['uid']) is None:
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
    return f"{row['name']}\nСрок: {row['days']} дн.\nЦена: {money(row['price_minor'])}"


def _order_summary(row):
    result = f"Заявка №{row['id']}\n\n{_summary(row)}\n\n{ORDER_STATE[row['state']]}."
    if row['reason']:
        result += '\nПричина: ' + row['reason']
    return result


def _pages(page, total, prefix):
    return ([('Назад', prefix + str(page-1))] if page else []) + (
            [('Далее', prefix + str(page+1))] if (page+1)*PAGE < total else [])


def tariff_router(core):
    router = Router(name='commercial-tariffs')
    store = Tariffs(core)

    async def answer(m, text, *rows):
        await m.answer(text, reply_markup=_kb(*rows), **PRIVATE)

    async def catalogue(m, uid, page):
        rows, page, n = store.catalog(uid, page)
        buttons = [[(f"{r['name']} · {money(r['price_minor'])}", f"t:choose:{r['id']}:{r['version']}")] for r in rows]
        await answer(m, 'Тарифы\n\n' + ('Выберите вариант.\n' if n else 'Опубликованных тарифов пока нет.\n') + RULE,
                     *buttons, _pages(page, n, 't:catalog:'), [('Мои заявки','t:history:0')], [('В меню','c:home')])

    async def admin_home(m):
        await answer(m, 'Тарифы и заявки\n\nРучная проверка оплаты: ' +
                     ('разрешена администратору.' if store.manual_review_enabled else 'выключена. Принимать оплату нельзя.'),
                     [('Каталог','t:staff:0'), ('Новый тариф','t:new')],
                     [('Заявки','t:queue:0')], [('Управление','a:home')])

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
        buttons = [[(f"№{r['id']} · {ORDER_STATE[r['state']]}", ('t:view:' if staff else 't:own:') + str(r['id']))] for r in rs]
        await answer(m, ('Заявки в работе' if staff else 'Мои заявки') + f' · {n}', *buttons,
                     _pages(page,n,'t:queue:' if staff else 't:history:'),
                     [('К тарифам', 't:admin' if staff else 't:customer')])

    async def order_detail(m, uid, rid, staff):
        r = store.order(uid,rid,staff=staff)
        actions = []
        if staff:
            text = _order_summary(r) + f"\nКлиент: ID {r['uid']}\n" + (
                'Проверка оплаты сохранена.' if r['receipt_digest'] else 'Оплата не проверена.')
            if r['state']=='pending':
                if store.manual_review_enabled:
                    actions.append([('Проверить оплату',f't:pay:{rid}')])
                actions.append([('Закрыть с причиной',f't:reject:{rid}')])
            elif r['state'] in ('crediting','review'):
                if store.manual_review_enabled:
                    actions.append([('Продолжить сверку',f't:retry:{rid}')])
                if r['state']=='review' and core.operation_state(f'purchase:{rid}') in (None,'cancelled'):
                    actions.append([('Закрыть после ручной сверки',f't:resolve:{rid}')])
            actions.append([('К заявкам','t:queue:0')])
        else:
            text = _order_summary(r) + '\n\n' + RULE
            if r['state']=='pending':
                actions.append([('Отменить заявку',f't:cancel:{rid}')])
            actions += [[('Подписка','c:sub'), ('Поддержка','s:new')],[('Мои заявки','t:history:0')]]
        await answer(m,text,*actions)

    async def confirmation(m, state, memo, prompt, back):
        token = secrets.token_hex(8)
        await state.set_state(TariffInput.confirm)
        await state.set_data({**memo,'token':token,'created':time.time()})
        await answer(m,prompt,[('Подтверждаю',f't:ok:{token}')],[('Назад',back)])

    async def execute(q, state, token):
        if await state.get_state()!=TariffInput.confirm.state:
            raise TariffError('Подтверждение устарело.')
        memo = await state.get_data()
        if (memo.get('token')!=token or memo.get('actor')!=q.from_user.id
                or not 0 <= time.time()-memo.get('created',0) <= TTL):
            raise TariffError('Подтверждение устарело.')
        await state.clear()  # stale/cross-chat button never repeats a financial decision
        actor, action, m = q.from_user.id,memo['action'],q.message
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
            r=store.request(actor,memo['tid'],memo['version'],request_key=token)
            return await order_detail(m,actor,r['id'],False)
        if action=='cancel':
            store.cancel(actor,memo['rid'])
            return await order_detail(m,actor,memo['rid'],False)
        if action in ('reject','resolve'):
            store.reject(actor,memo['rid'],memo['reason'],resolved=action=='resolve')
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
            store.customer(uid)
            await q.answer()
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
                if r['state']!='pending': raise TariffError('Заявку уже нельзя отменить.')
                return await confirmation(m,state,{'actor':uid,'action':'cancel','rid':n},
                                          f'Отменить заявку №{n}?',f't:own:{n}')
            if re.fullmatch(r't:choose:[0-9]{1,19}:[0-9]{1,19}',d):
                tid,ver=map(int,d.split(':')[2:])
                r=store.quote(uid,tid,ver)
                return await confirmation(m,state,{'actor':uid,'action':'order','tid':tid,'version':ver},
                                          _summary(r)+'\n\nСоздать заявку?\n'+RULE,'t:customer')
            store.admin(uid)
            if d=='t:admin':
                return await admin_home(m)
            if d=='t:new' or re.fullmatch(r't:edit:[0-9]{1,19}:[0-9]{1,19}',d):
                memo={'actor':uid,'action':'create'}
                if d!='t:new':
                    tid,ver=map(int,d.split(':')[2:])
                    r=store.tariff(uid,tid)
                    if r['version']!=ver or r['status']=='archived': raise TariffError('Карточка устарела.')
                    memo.update(action='edit',tid=tid,version=ver)
                await state.set_state(TariffInput.fields)
                await state.set_data(memo)
                return await answer(m, 'Введите четыре строки:\nназвание тарифа\nсрок в днях\nцену в рублях (до двух знаков после запятой)\nпорядок в списке (0–10000).\n'
                                    f'Допустимый срок: 1–{store.max_days} дн.', [('Назад','t:staff:0')])
            if re.fullmatch(r't:set:[0-9]{1,19}:[0-9]{1,19}:[hpa]',d):
                parts=d.split(':'); tid,ver=int(parts[2]),int(parts[3]); mode={'h':'hidden','p':'published','a':'archived'}[parts[4]]
                r=store.tariff(uid,tid)
                if r['version']!=ver or r['status']=='archived': raise TariffError('Карточка устарела.')
                return await confirmation(m,state,{'actor':uid,'action':'status','tid':tid,'version':ver,'status':mode},
                                          _summary(r)+'\n\nНовое состояние: '+TARIFF_STATE[mode]+'.\nСуществующие заявки не изменятся.',
                                          f't:tariff:{tid}')
            if re.fullmatch(r't:(staff|queue|tariff|view|pay|retry|reject|resolve):[0-9]{1,19}',d):
                action,n=d.split(':')[1:]; n=int(n)
                if action=='staff': return await staff_list(m,uid,n)
                if action=='queue': return await order_list(m,uid,n,True)
                if action=='tariff': return await tariff_detail(m,uid,n)
                if action=='view': return await order_detail(m,uid,n,True)
                r=store.order(uid,n,staff=True)
                if action=='retry':
                    store._assert_manual()
                    return await confirmation(m,state,{'actor':uid,'rid':n,'action':'retry'},
                                              'Повторить сверку прежнего начисления по заявке №'+str(n)+'? Срок повторно не добавится.',f't:view:{n}')
                if action=='pay':
                    store._assert_manual()
                    if r['state']!='pending': raise TariffError('Заявка уже проверяется.')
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
                parts=(m.text or '').splitlines()
                if len(parts)!=4 or not re.fullmatch('[0-9]{1,4}',parts[1].strip()) or not re.fullmatch('[0-9]{1,5}',parts[3].strip()):
                    raise TariffError('Нужно ровно четыре строки. Срок и порядок — целые числа.')
                vals=store.fields(parts[0],int(parts[1]),rubles(parts[2]),int(parts[3]))
                memo['fields']=dict(zip(('name','days','price_minor','sort_order'),vals))
                prompt=_summary(memo['fields'])+'\nПорядок: '+str(vals[3])+'\n\n'+(
                    'Создать пока скрытый тариф?' if memo['action']=='create' else 'Сохранить новую версию? Уже созданные заявки останутся прежними.')
                return await confirmation(m,state,memo,prompt,'t:staff:0')
            r=store.order(uid,memo['rid'],staff=True)
            if stage==TariffInput.receipt.state:
                store._assert_manual()
                memo['digest']=store._digest((m.text or '').strip())
                prompt=_order_summary(r)+'\n\nПодтвердите, что расчёт, точная сумма и получатель проверены в разрешённой системе. После подтверждения срок будет начислен один раз.'
            else:
                memo['reason']=_text(m.text or '',240,'причина')
                prompt=f"Закрыть заявку №{r['id']}?\nПричина: {memo['reason']}"+(
                    '\nРасчёт урегулирован вне бота; возврат бот не выполняет.' if memo['action']=='resolve' else '')
            await confirmation(m,state,memo,prompt,f't:view:{r["id"]}')
        except (TariffError,ReviewError) as exc:
            await answer(m,str(exc),[('Назад','t:admin')])
    return router
