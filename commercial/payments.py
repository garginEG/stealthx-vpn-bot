"""Private Telegram checkout. Never accept a client-supplied payment status."""
import asyncio
import hashlib
import sys
import os
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import aiohttp
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice

from .tariffs import TariffError, _kb, money
from .core import DAY


class Checkout:
    def __init__(self, store):
        self.store, self.db = store, store.db
        self.actor = min(store.core.cfg.admins)
        self.db.execute('''CREATE TABLE IF NOT EXISTS star_pricing(
            id INTEGER PRIMARY KEY CHECK(id=1), rate INTEGER NOT NULL CHECK(rate>=0))''')
        # Persist shop pricing once. Existing invoices keep the exact integer XTR amount.
        self.db.execute('INSERT OR IGNORE INTO star_pricing VALUES(1,185)')
        self.token = os.getenv('CRYPTO_PAY_TOKEN', '').strip()
        self.crypto = bool(self.token and os.getenv('CRYPTO_PAY_ENABLED') == '1')
        self.db.execute("""CREATE TABLE IF NOT EXISTS checkout(
            rid INTEGER PRIMARY KEY REFERENCES tariff_orders(id), payload TEXT UNIQUE,
            method TEXT, amount INTEGER, invoice TEXT UNIQUE, url TEXT,
            charge TEXT UNIQUE, digest TEXT UNIQUE, created INTEGER)""")
        # A paid receipt and its completion notification survive restarts. Do not
        # enqueue historic fulfilled orders on installation of this migration.
        self.db.execute("""CREATE TABLE IF NOT EXISTS checkout_notices(
            rid INTEGER PRIMARY KEY REFERENCES checkout(rid),
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','sent','skipped')))""")
        self._notice_lock = asyncio.Lock()
        self._enqueue_pending_notices()

    def _enqueue_pending_notices(self):
        # Also recover receipts that were still awaiting fulfillment before
        # this schema existed. No notification replay for historic approvals.
        self.db.execute("""INSERT OR IGNORE INTO checkout_notices(rid)
            SELECT rid FROM checkout JOIN tariff_orders ON rid=id
            WHERE charge IS NOT NULL AND state IN ('crediting','review')""")

    @property
    def rate(self):
        return self.db.execute('SELECT rate FROM star_pricing WHERE id=1').fetchone()[0]

    def set_rate(self, actor, rate, previous):
        self.store.admin(actor)
        if type(rate) is not int or not 0 <= rate <= 100000:
            raise TariffError('Введите стоимость от 0 до 1 000 ₽ за звезду.')
        if not self.db.execute('UPDATE star_pricing SET rate=? WHERE id=1 AND rate=?',
                               (rate, previous)).rowcount:
            raise TariffError('Курс уже изменился. Откройте настройки заново.')

    @staticmethod
    def stars(price, rate):
        return (price + rate - 1) // rate

    def methods(self, price):
        rate = self.rate
        options = {}
        if price > 0 and rate:
            options['xtr'] = f'Telegram Stars · {self.stars(price,rate)} XTR'
        if price > 0 and self.crypto:
            options['crypto'] = 'Crypto Bot · ' + money(price)
        return options

    def get(self, rid):
        return self.db.execute('SELECT * FROM checkout WHERE rid=?', (rid,)).fetchone()

    def unlocked(self, rid):
        p = self.get(rid)
        if p and not p['charge']:
            raise TariffError('Счёт в обработке. Дождитесь подтверждения или обратитесь в поддержку.')

    def verified(self, row):
        p = self.get(row['id'])
        return bool(p and p['digest'] and p['digest'] == row['receipt_digest'])

    def buttons(self, row):
        rid, price = row['id'], row['price_minor']
        p = self.get(rid)
        if p:
            rows = [[('Проверить оплату', f'pay:check:{rid}')]]
            if p['method']=='xtr' and not p['invoice']:
                rows.append([('Сменить способ оплаты', f'pay:reset:{rid}')])
            return rows
        return [[(label, f'pay:{method}:{rid}')] for method,label in self.methods(price).items()]

    def begin(self, uid, rid, method):
        r = self.store.order(uid, rid)
        self.store.customer(uid)
        if (r['state'] != 'pending' or not self.store.core._may_issue(uid)
                or not any(b[0][1] == f'pay:{method}:{rid}' for b in self.buttons(r))
                or method not in ('crypto', 'xtr')):
            raise TariffError('Откройте заказ ещё раз.')
        amount = r['price_minor']
        if method == 'xtr':
            amount = self.stars(amount,self.rate)
        self.db.execute("""INSERT INTO checkout(rid,payload,method,amount,created)
            VALUES(?,?,?,?,?)""", (rid, secrets.token_hex(20), method, amount, self.store._now()))
        return self.get(rid)

    async def api(self, method, **params):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as client:
            async with client.post('https://pay.crypt.bot/api/'+method, json=params,
                                   headers={'Crypto-Pay-API-Token': self.token},
                                   allow_redirects=False) as response:
                data = await response.json()
                if not data.get('ok'):
                    raise TariffError('Crypto Bot временно недоступен.')
                return data['result']

    async def create_crypto(self, p):
        result = await self.api('createInvoice', currency_type='fiat', fiat='RUB',
                                amount=f"{Decimal(p['amount'])/100:.2f}", expires_in=900,
                                payload=p['payload'], description='STEALTHX')
        self.db.execute('UPDATE checkout SET invoice=?,url=? WHERE payload=?',
                        (str(result['invoice_id']), result['bot_invoice_url'], p['payload']))

    def precheck(self, uid, payment):
        p = self.db.execute("SELECT * FROM checkout WHERE payload=? AND method='xtr'",
                            (payment.invoice_payload,)).fetchone()
        if not p or payment.currency != 'XTR' or payment.total_amount != p['amount']:
            raise TariffError('Счёт недействителен.')
        if self.store._order(p['rid'])['uid'] != uid:
            raise TariffError('Счёт другого пользователя.')
        return p

    async def credit(self, p, charge):
        rid = p['rid']
        digest = hashlib.sha256(charge.encode()).hexdigest()
        with self.store._transaction():
            current = self.get(rid)
            if not current or current['payload'] != p['payload']:
                raise TariffError('Счёт устарел.')
            row = self.store._order(rid)
            if current['charge'] != charge:
                if current['charge'] or row['state'] != 'pending':
                    raise TariffError('Платёж требует сверки.')
                self.db.execute('UPDATE checkout SET charge=?,digest=? WHERE rid=?', (charge,digest,rid))
                self.db.execute("""UPDATE tariff_orders SET receipt_digest=?,reviewer=?,
                    state='crediting',updated=? WHERE id=?""", (digest,self.actor,self.store._now(),rid))
            if row['state'] in ('pending','crediting','review'):
                self.db.execute('INSERT OR IGNORE INTO checkout_notices(rid) VALUES(?)', (rid,))
        return await self.store.retry(self.actor, rid)

    def completed(self, rid, row=None):
        row = self.store._order(rid) if row is None else row
        return (row['state'] == 'approved'
                and self.store.core.operation_state(f'purchase:{rid}') == 'done')

    async def notify(self, bot, rid, *, interactive=False):
        # One notification path for both payment events and the background
        # worker. A deliberate status check can always retrieve the result.
        async with self._notice_lock:
            row = self.store._order(rid)
            notice = self.db.execute('SELECT status FROM checkout_notices WHERE rid=?', (rid,)).fetchone()
            pending = notice is not None and notice['status'] == 'pending'
            if (not pending and not interactive) or not self.completed(rid,row):
                return
            uid = row['uid']
            core = self.store.core
            grant = self.db.execute('SELECT ref,target,result FROM commercial_grants WHERE operation_id=?',
                                    (f'purchase:{rid}',)).fetchone()
            access = core._access(uid)
            if (core.status(uid) == 'active' and access and access['ref'] == grant['ref']
                    and access['expires'] >= grant['target']):
                end = datetime.fromtimestamp(access['expires'], timezone(timedelta(hours=3))).strftime('%d.%m.%Y %H:%M МСК')
                title = 'Подписка продлена' if grant['result'] == 'extended' else 'Подписка активна'
                text = f'Оплата подтверждена. {title} до {end}.'
            else:
                # The purchase may have been fulfilled before a subsequent
                # expiry/revocation. Never describe old grants as live access.
                text = 'Оплата подтверждена, заказ выполнен. Текущий статус подписки — в кабинете.'
            try:
                await bot.send_message(uid, text, reply_markup=_kb([('Подписка','c:sub')]))
            except (TelegramForbiddenError, TelegramBadRequest):
                if interactive:
                    raise
                if pending:
                    self.db.execute("UPDATE checkout_notices SET status='skipped' WHERE rid=?", (rid,))
            else:
                if pending:
                    self.db.execute("UPDATE checkout_notices SET status='sent' WHERE rid=?", (rid,))

    async def check(self, rid):
        p = self.get(rid)
        if not p:
            return False
        if p['charge']:
            row = await self.store.retry(self.actor, rid)
            return self.completed(rid,row)
        if p['method'] != 'crypto' or not p['invoice'] or not self.token:
            return False
        result = await self.api('getInvoices', invoice_ids=p['invoice'])
        for item in result['items']:
            if (str(item['invoice_id']) != p['invoice'] or item.get('payload') != p['payload']
                    or item.get('currency_type') != 'fiat' or item.get('fiat') != 'RUB'
                    or Decimal(str(item['amount']))*100 != p['amount']):
                continue
            if item['status'] == 'expired':
                self.db.execute('DELETE FROM checkout WHERE payload=? AND charge IS NULL', (p['payload'],))
            if item['status'] == 'paid':
                row = await self.credit(p, 'crypto:'+p['invoice'])
                return self.completed(rid,row)
        return False

    async def sweep(self, bot):
        now = self.store._now()
        self.db.execute("""DELETE FROM checkout WHERE charge IS NULL AND invoice IS NULL
            AND created<?""", (now-1200,))
        # Recover old persisted payments which were awaiting issuance when
        # this version was deployed; no notices for old completed orders.
        self._enqueue_pending_notices()
        rows = self.db.execute("""SELECT rid,uid FROM checkout JOIN tariff_orders ON rid=id
            WHERE (state IN ('pending','crediting') AND (invoice IS NOT NULL OR charge IS NOT NULL))
                OR (state='review' AND charge IS NOT NULL)""").fetchall()
        for row in rows:
            try:
                if self.store.core.operation_state(f"purchase:{row['rid']}") == 'cancelled':
                    continue
                await self.check(row['rid'])
            except Exception:
                print('STEALTHX: нужна сверка заказа', row['rid'], file=sys.stderr)
        notices = self.db.execute("""SELECT rid FROM checkout_notices JOIN tariff_orders ON rid=id
            WHERE status='pending' AND state='approved'""").fetchall()
        for notice in notices:
            try:
                await self.notify(bot,notice['rid'])
            except Exception:
                # Delivery failures must never repeat the payment or grant.
                print('STEALTHX: повторим уведомление о заказе', notice['rid'], file=sys.stderr)

    async def open_invoice(self, m, uid, rid, method):
        p = self.begin(uid, rid, method)
        back = _kb([('Вернуться к заказу', f't:own:{rid}')])
        try:
            if method == 'xtr':
                r = self.store.order(uid, rid)
                return await m.answer_invoice(title='STEALTHX',
                    description=f"{r['name']} · {r['days']} дн. · {money(r['price_minor'])}",
                    payload=p['payload'], provider_token='', currency='XTR', start_parameter='subscription',
                    prices=[LabeledPrice(label='Подписка',amount=p['amount'])],
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text=f"Оплатить · {p['amount']} XTR",pay=True)],
                        [InlineKeyboardButton(text='Сменить способ оплаты',callback_data=f'pay:reset:{rid}')]]))
            await self.create_crypto(p)
        except Exception:
            # No payable crypto link was delivered. Stale Stars payloads fail pre-checkout.
            self.db.execute('DELETE FROM checkout WHERE payload=? AND invoice IS NULL AND charge IS NULL',
                            (p['payload'],))
            return await m.answer('Не удалось создать счёт. Попробуйте ещё раз или выберите другой способ.',
                                  reply_markup=back)
        await self.show_crypto(m, self.get(rid))

    async def show_crypto(self, m, p):
        left = max(0, p['created'] + 900 - self.store._now())
        await m.answer(f"Crypto Bot · {money(p['amount'])}\n\n"
                       "Выберите криптовалюту в Crypto Bot. Сумма рассчитается по курсу сервиса.\n"
                       f"Осталось для оплаты · {left//60}:{left%60:02d}",
                       reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text='Открыть Crypto Bot',url=p['url'])],
                        [InlineKeyboardButton(text='Проверить оплату',callback_data=f"pay:check:{p['rid']}")]]))

    def router(self):
        router = Router(name='checkout')

        @router.message(Command('paysupport'))
        async def support(m):
            await m.answer('Укажите номер заказа и дату оплаты.', reply_markup=_kb([('Поддержка','s:new')]))

        @router.callback_query(F.data.regexp(r'^pay:(crypto|xtr|check|reset):[1-9][0-9]{0,17}$'))
        async def select(q):
            await q.answer()
            _, method, raw = q.data.split(':')
            uid, rid, m = q.from_user.id, int(raw), q.message
            try:
                r = self.store.order(uid,rid)
                if method == 'reset':
                    self.db.execute("""DELETE FROM checkout WHERE rid=? AND method='xtr'
                        AND invoice IS NULL AND charge IS NULL""", (rid,))
                    buttons = self.buttons(r)
                    if not self.get(rid):
                        buttons.append([('Отменить заказ',f't:cancel:{rid}')])
                    return await m.answer('Ваш заказ · '+money(r['price_minor']),reply_markup=_kb(*buttons))
                if method != 'check':
                    return await self.open_invoice(m,uid,rid,method)
                if await self.check(rid):
                    return await self.notify(q.bot,rid,interactive=True)
                p = self.get(rid)
                if p and p['charge']:
                    return await m.answer('Оплата подтверждена. Продолжаем начисление, повторно платить не нужно.',
                                          reply_markup=_kb([('К заказу',f't:own:{rid}')]))
                if p and p['url'] and self.crypto:
                    return await self.show_crypto(m,p)
                await m.answer('Оплата не подтверждена.',reply_markup=_kb([('К заказу',f't:own:{rid}')]))
            except TariffError as e:
                await m.answer(str(e),reply_markup=_kb([('Мои заказы','t:history:0')]))
            except Exception:
                await m.answer('Не удалось проверить счёт. Откройте заказ позже или отправьте /paysupport.')

        @router.pre_checkout_query()
        async def pre(q):
            try:
                p = self.precheck(q.from_user.id,q)
                self.store.customer(q.from_user.id)
                row = self.store._order(p['rid'])
                remaining = max(0, (self.store.core.expires(row['uid']) or 0) - self.store._now())
                if (p['invoice'] or row['state'] != 'pending'
                        or self.store._now()-p['created'] > 1200 or not self.store.core._may_issue(q.from_user.id)):
                    raise TariffError('Повторная оплата.')
                if remaining + row['days'] * DAY > self.store.max_days * DAY:
                    raise TariffError('Срок подписки уже изменился.')
                self.db.execute('UPDATE checkout SET invoice=? WHERE rid=?', ('xtr:'+q.id,p['rid']))
            except Exception:
                return await q.answer(ok=False,error_message='Откройте заказ ещё раз.')
            await q.answer(ok=True)

        @router.message(F.successful_payment)
        async def paid(m):
            pay = m.successful_payment
            try:
                p = self.precheck(m.from_user.id,pay)
                row = await self.credit(p,'xtr:'+pay.telegram_payment_charge_id)
                if not self.completed(p['rid'],row):
                    raise TariffError('Начисление не подтверждено.')
            except Exception:
                print('STEALTHX: нужна сверка Stars', m.from_user.id, file=sys.stderr)
                return await m.answer('Платёж получен. Проверяем начисление, повторно платить не нужно. Поддержка — /paysupport.')
            # Notification may fail independently of payment/fulfillment. The
            # durable queue will retry it, without charging or extending again.
            await self.notify(m.bot,p['rid'])
        return router
