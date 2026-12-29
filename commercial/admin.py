"""Private Telegram administration. Subscription credentials never enter these views."""
from __future__ import annotations

import re
import secrets
import sqlite3
import time
import unicodedata
from datetime import datetime, timedelta, timezone

from .tariffs import RECONCILIATION

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

PAGE = 8
TTL = 600
SAFE_MESSAGE = dict(parse_mode=None, link_preview_options=LinkPreviewOptions(is_disabled=True))
STATUS = {
    'unavailable': 'Недоступна', 'blocked': 'Аккаунт заблокирован', 'none': 'Нет подписки',
    'issuing': 'Выдача ожидает подтверждения', 'active': 'Активна', 'expired': 'Истекла',
    'revoking': 'Отключение ожидает подтверждения', 'revoked': 'Отключена',
}
# All query fragments are fixed; callback input is matched against this allowlist.
FILTERS = {
    'all': ('Все', '1'),
    'active': ('Активные', "status='active'"),
    'expired': ('Истекшие', "status='expired' OR (status IN ('revoked','revoking') AND past_end)"),
    'without': ('Без подписки', "status='none' OR (status='revoked' AND NOT past_end)"),
    'blocked': ('Заблокированы', "status='blocked'"),
    'pending': ('Ожидание панели', 'pending_issue OR pending_revoke'),
    'unavailable': ('Недоступны', "status='unavailable'"),
}

SHORT = {
    'active':'Активна', 'expired':'Истекла', 'none':'Нет', 'revoked':'Отозвана',
    'blocked':'Блок', 'issuing':'Выдача…', 'revoking':'Отключение…', 'unavailable':'Недоступна',
}
PENDING = 'Изменение не подтверждено. Обновите карточку пользователя, прежде чем создавать новое действие.'
MSK = timezone(timedelta(hours=3))


class AdminInput(StatesGroup):
    search = State()
    days = State()


def keyboard(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows if row
    ])


def clean(value, size=48):
    value = ''.join(ch for ch in str(value or '') if not unicodedata.category(ch).startswith('C'))
    return ' '.join(value.split())[:size]


def label(user):
    name = clean(user['username'])
    return ('@' + name if name else clean(user['full_name']) or 'Без имени') + ' · ' + str(user['uid'])


def date(epoch):
    if not epoch:
        return '—'
    return datetime.fromtimestamp(int(epoch), MSK).strftime('%d.%m.%Y %H:%M МСК')


async def show(event, text, markup):
    if isinstance(event, CallbackQuery):
        try:
            await event.message.edit_text(text, reply_markup=markup, **SAFE_MESSAGE)
        except TelegramBadRequest as exc:
            reason = exc.message.lower()
            if 'message is not modified' in reason:
                return
            if any(fragment in reason for fragment in ('there is no text in the message to edit',
                    "message can't be edited", 'message to edit not found')):
                # A cross-module back button can live on an evidence photo or an old message.
                await event.message.answer(text, reply_markup=markup, protect_content=True, **SAFE_MESSAGE)
            else:
                raise
    else:
        await event.answer(text, reply_markup=markup, protect_content=True, **SAFE_MESSAGE)


async def send_grant_notices(core, bot, operation_id=None):
    """Claim before sending so a repeated admin click cannot notify twice."""
    rows = core.db.execute("""SELECT n.operation_id, g.uid, g.days, g.target, g.ref, g.result
        FROM admin_grant_notices n JOIN commercial_grants g USING(operation_id)
        WHERE n.status='pending' AND g.state='done' AND (? IS NULL OR n.operation_id=?)
        ORDER BY n.rowid LIMIT 20""", (operation_id, operation_id)).fetchall()
    for r in rows:
        key, uid, days = r['operation_id'], r['uid'], r['days']
        if not core.db.execute("""UPDATE admin_grant_notices SET status='sending'
                WHERE operation_id=? AND status='pending'""", (key,)).rowcount:
            continue
        if core.status(uid) != 'active' or core._access(uid)['ref'] != r['ref']:
            core.db.execute("UPDATE admin_grant_notices SET status='skipped' WHERE operation_id=?", (key,))
            continue
        unit = ('дней' if 11 <= days % 100 <= 14 else
                'день' if days % 10 == 1 else 'дня' if days % 10 in (2,3,4) else 'дней')
        verb = 'продлена' if r['result']=='extended' else 'активирована'
        text = (f"STEALTHX\n\nВаша подписка {verb} на {days} {unit}.\n"
                f"Действует до {date(core.expires(uid))}.")
        try:
            await bot.send_message(uid, text, reply_markup=keyboard([('Моя подписка','c:sub')]),
                                   protect_content=True, **SAFE_MESSAGE)
            status = 'sent'
        except Exception:
            status = 'failed'
        core.db.execute("UPDATE admin_grant_notices SET status=? WHERE operation_id=?", (status,key))
        if operation_id:
            return status


def admin_router(core):
    router = Router(name='commercial-admin')
    db = core.db
    db.execute("""CREATE TABLE IF NOT EXISTS commercial_admin_actions (
        token TEXT PRIMARY KEY, actor INTEGER NOT NULL, target INTEGER NOT NULL,
        action TEXT NOT NULL, days INTEGER NOT NULL, snapshot TEXT NOT NULL,
        created INTEGER NOT NULL, state TEXT NOT NULL
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS commercial_admin_actions_date
        ON commercial_admin_actions(created)""")

    def private(admin, message):
        return (admin in core.cfg.admins and isinstance(message, Message)
                and message.chat.type == ChatType.PRIVATE and message.chat.id == admin
                and core.user(admin) is not None and not core.user(admin)['blocked'])

    def status_query():
        """Project the same customer-facing effective status as Core.status.
        Also count pending provider work separately (a blocked account can still be revoking).
        Neither this query nor the views read provider references or subscription URLs.
        """
        sql = f"""WITH account_state AS (
            SELECT u.uid,u.username,u.full_name,u.created,u.blocked,
              CASE
                WHEN u.blocked THEN 'blocked'
                WHEN a.member IS NULL THEN 'none'
                WHEN a.state IN ('active','issuing') AND a.expires <= ? THEN 'expired'
                ELSE a.state
              END AS status,
              coalesce(a.expires <= ?,0) AS past_end,
              CASE WHEN NOT u.blocked AND (a.state='issuing' OR g.uid IS NOT NULL)
                   THEN 1 ELSE 0 END AS pending_issue,
              CASE WHEN a.state='revoking' OR (u.blocked AND
                  (a.state IN ('active','issuing') OR g.uid IS NOT NULL))
                   THEN 1 ELSE 0 END AS pending_revoke
            FROM commercial_users u
            LEFT JOIN legacy.family_access a ON a.member=u.uid
            LEFT JOIN commercial_grants g ON g.uid=u.uid AND g.state='pending'
        )
        """
        now = int(core.clock())
        return sql, (now, now)

    def queue_count(table, where):
        # The routers create these tables before polling. An isolated admin router
        # can still render a dashboard: unknown is not the same as zero.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            return '—'
        try:
            return str(db.execute(f'SELECT COUNT(*) FROM {table} WHERE {where}').fetchone()[0])
        except sqlite3.OperationalError:
            return '—'

    def home():
        sql, params = status_query()
        totals = db.execute(sql + """SELECT count(*) AS total,
            coalesce(sum(status='active'),0) AS active,
            coalesce(sum(status='expired' OR (status IN ('revoked','revoking') AND past_end)),0) AS expired,
            coalesce(sum(status='none' OR (status='revoked' AND NOT past_end)),0) AS without,
            coalesce(sum(status='blocked'),0) AS blocked,
            coalesce(sum(status='unavailable'),0) AS unavailable,
            coalesce(sum(pending_issue),0) AS pending_issue,
            coalesce(sum(pending_revoke),0) AS pending_revoke
            FROM account_state""", params).fetchone()
        support = queue_count('support_tickets', 'closed=0')
        transfers = queue_count('growth_transfers', "state IN ('pending','crediting')")
        rewards = queue_count('growth_payments', "state='pending'")
        orders = queue_count('tariff_orders', RECONCILIATION)
        text = (f'Управление STEALTHX\n\n'
                f'Пользователей: {totals["total"]}\n'
                f'Активные подписки: {totals["active"]}\n'
                f'Срок истёк: {totals["expired"]} · Без подписки: {totals["without"]}\n'
                f'Заблокированы: {totals["blocked"]} · Недоступны: {totals["unavailable"]}\n\n'
                f'Ожидают подтверждения панели\n'
                f'Выдача: {totals["pending_issue"]} · Отключение: {totals["pending_revoke"]}\n\n'
                f'Поддержка, переносы и сверка\n'
                f'Обращения (открытые): {support} · Переносы: {transfers}\n'
                f'Реферальные: {rewards} · Заказы: {orders}\n\n'
                f'По локальному учёту на {date(core.clock())}; не онлайн-статистика серверов.')
        return (text, keyboard(
            [('Пользователи', 'a:p:0'), ('Найти', 'a:search')],
            [('Продлить доступ', 'a:extend'), ('Пробный доступ', 'ce:admin:trial:queue:0')],
            [('Тарифы и заказы', 't:admin'), ('Промокоды', 'p:list:0')],
            [('Обращения', 's:admin'), ('Переносы', 'm:admin')],
            [('Приглашения', 'r:admin'), ('Розыгрыши', 'gw:admin')],
            [('Аналитика и рассылки', 'x:admin')],
            [('Обновить', 'a:home')],
            [('В клиентское меню', 'c:home')]))

    def list_callback(filter_name, page):
        return f'a:p:{page}' if filter_name == 'all' else f'a:p:{filter_name}:{page}'

    def detail_callback(uid, filter_name='all', page=0):
        return f'a:u:{uid}:{page}' if filter_name == 'all' else f'a:u:{uid}:{filter_name}:{page}'

    def row_label(user):
        short = SHORT.get(user['status'], 'Статус')
        if user['status'] in {'revoked','revoking'} and user['past_end']:
            short = 'Срок истёк'
        if user['pending_issue'] or user['pending_revoke']:
            short += '…' if not short.endswith('…') else ''
        return f'{short} · {label(user)}'

    def directory(page, filter_name='all'):
        title, predicate = FILTERS[filter_name]
        sql, params = status_query()
        total = db.execute(sql + 'SELECT count(*) FROM account_state WHERE ' + predicate, params).fetchone()[0]
        pages = max(1, (total + PAGE - 1) // PAGE)
        page = min(page, pages - 1)
        records = db.execute(sql + 'SELECT * FROM account_state WHERE ' + predicate +
                             ' ORDER BY created DESC,uid ASC LIMIT ? OFFSET ?', (*params, PAGE, page * PAGE)).fetchall()
        def filters(*names):
            return [(f'[{FILTERS[name][0]}]' if name == filter_name else FILTERS[name][0],
                     list_callback(name, 0)) for name in names]
        rows = [[(row_label(u), detail_callback(u['uid'], filter_name, page))] for u in records]
        nav = []
        if page:
            nav.append(('Назад', list_callback(filter_name, page - 1)))
        if page + 1 < pages:
            nav.append(('Далее', list_callback(filter_name, page + 1)))
        text = f'Пользователи · {title} ({total})\nСтраница {page + 1} из {pages}'
        if not total:
            text += '\n\nНет пользователей с этим статусом.'
        if filter_name == 'expired':
            text += '\n\nПоследняя сохранённая дата окончания прошла, включая отключённые подписки.'
        return (text, keyboard(filters('all','active','expired'),
                filters('without','blocked'), filters('pending','unavailable'),
                *rows, nav, [('Найти', 'a:search'), ('Управление', 'a:home')]))

    def username_results(username, page):
        # Search is exact and case-insensitive; reused usernames can identify multiple
        # rows, so every button also includes the stable Telegram ID.
        total = db.execute('SELECT count(*) FROM commercial_users WHERE username=? COLLATE NOCASE',
                           (username,)).fetchone()[0]
        if total == 0:
            return ('Совпадений больше нет. Выполните поиск заново.',
                    keyboard([('Найти', 'a:search'), ('К списку', 'a:p:0')]))
        pages = (total + PAGE - 1) // PAGE
        page = min(page, pages - 1)
        records = db.execute('SELECT uid,username,full_name FROM commercial_users '
                             'WHERE username=? COLLATE NOCASE ORDER BY uid LIMIT ? OFFSET ?',
                             (username, PAGE, page * PAGE)).fetchall()
        if total == 1:
            return details(records[0]['uid'])
        nav = []
        if page:
            nav.append(('Назад', f'a:su:{username}:{page - 1}'))
        if page + 1 < pages:
            nav.append(('Далее', f'a:su:{username}:{page + 1}'))
        return (f'Совпадения по имени: {total} · Страница {page + 1} из {pages}\n'
                'Проверьте числовой ID перед изменениями.',
                keyboard(*[[(label(u), f'a:u:{u["uid"]}')] for u in records], nav,
                         [('Найти', 'a:search'), ('К списку', 'a:p:0')]))

    def snapshot(uid):
        return f'{int(bool(core.user(uid)["blocked"]))}:{core.status(uid)}:{int(core.expires(uid) or 0)}'

    def available_days(uid):
        if not (core.cfg.commercial_issuance):
            return 0
        remaining = max(0, (core.expires(uid) or 0) - int(core.clock()))
        return max(0, (core.duration_limit() * 86400 - remaining) // 86400)

    def allowed(op, uid):
        user = core.user(uid)
        if user is None:
            return False
        blocked, status = bool(user['blocked']), core.status(uid)
        if op == 'block':
            return not blocked and uid not in core.cfg.admins
        if op == 'unblock':
            return blocked and uid not in core.cfg.admins and not core.revocation_pending(uid)
        if op == 'grant':
            pending = db.execute("SELECT 1 FROM commercial_grants WHERE uid=? AND state='pending'", (uid,)).fetchone()
            return (not blocked and not pending and available_days(uid) > 0
                    and status in {'none', 'expired', 'revoked', 'active'})
        return op == 'revoke' and not blocked and status in {'active', 'expired', 'issuing'}

    def details(uid, page=0, prefix='', filter_name='all'):
        user = core.user(uid)
        if user is None:
            return ('Пользователь не найден.', keyboard([('Пользователи', list_callback(filter_name,page))]))
        status = core.status(uid)
        sublabel = STATUS.get(status, 'Статус не подтверждён')
        if user['blocked']:
            sublabel = ('Отключение на сервере ожидает подтверждения'
                        if core.revocation_pending(uid) else 'Доступ отключён')
        text = (f'{prefix + chr(10) * 2 if prefix else ""}{label(user)}'
                f'\nИмя: {clean(user["full_name"]) or "—"}'
                f'\nАккаунт: {"заблокирован" if user["blocked"] else "открыт"}'
                f'\nПодписка: {sublabel}'
                f'\nОкончание: {date(core.expires(uid))}\nРегистрация: {date(user["created"])}')
        sql, params = status_query()
        pending = db.execute(sql + 'SELECT pending_issue,pending_revoke FROM account_state WHERE uid=?',
                             (*params, uid)).fetchone()
        if pending['pending_issue'] and status != 'issuing':
            text += '\nВыдача ожидает подтверждения панели.'
        if pending['pending_revoke'] and status not in {'revoking','blocked'}:
            text += '\nОтключение ожидает подтверждения панели.'
        if allowed('grant', uid) and available_days(uid) < 10000:
            text += f'\nМожно добавить: до {available_days(uid)} дн.'
        elif (status == 'active' and not user['blocked'] and not pending['pending_issue']
              and (core.cfg.commercial_issuance) and available_days(uid) == 0):
            text += f'\nДостигнут лимит остатка: {core.cfg.max_days} дн. Добавить целый день пока нельзя.'
        if core.expires(uid) is None:
            ended = db.execute('SELECT expires FROM legacy.family_access WHERE member=?', (uid,)).fetchone()
            if ended is not None:
                text += f'\nПоследняя дата окончания: {date(ended[0])}'
        if not user['blocked'] and not (core.cfg.commercial_issuance):
            text += '\nВыдача этому пользователю сейчас выключена в настройках бота.'
        rows = []
        if allowed('grant', uid):
            rows.append([('Продлить' if status == 'active' else 'Выдать подписку', f'a:g:{uid}')])
        if user['referrer'] and not user['blocked']:
            rows.append([('Реферальная оплата', f'r:pay:{uid}')])
        if allowed('revoke', uid):
            rows.append([('Отключить подписку', f'a:req:revoke:{uid}')])
        if allowed('unblock', uid):
            rows.append([('Разблокировать', f'a:req:unblock:{uid}')])
        if allowed('block', uid):
            rows.append([('Заблокировать', f'a:req:block:{uid}')])
        return (text, keyboard(*rows, [('Обновить', detail_callback(uid, filter_name, page)), ('К списку', list_callback(filter_name, page))],
                               [('Управление', 'a:home')]))

    def choose_days(uid):
        if not allowed('grant', uid):
            return details(uid, prefix='Выдача сейчас недоступна.')
        cap = available_days(uid)
        periods = sorted({d for d in (1, 7, 14, 30, 60, 90, 180, 365, 730, 1826, 3652, min(cap, 7305)) if d <= cap})
        presets = [(f'{d} дн.', f'a:days:{uid}:{d}') for d in periods]
        active = core.status(uid) == 'active'
        basis = (f'Дни добавятся к текущему сроку: {date(core.expires(uid))}.'
                 if active else 'Отсчёт начнётся с момента подтверждения.')
        return (f'Добавить дни · {label(core.user(uid))}\n{basis}\nВыберите срок или введите количество дней.',
                keyboard(*[presets[i:i+3] for i in range(0, len(presets), 3)],
                         [('Свой срок', f'a:custom:{uid}')], [('Назад', f'a:u:{uid}')]))

    def preview(uid, actor, op, days=0):
        if not allowed(op, uid) or (op == 'grant' and not 1 <= days <= available_days(uid)):
            return details(uid, prefix='Действие недоступно для текущего состояния.')
        now = int(time.time())
        token = secrets.token_urlsafe(15)
        # No transaction crosses a provider call. An operation is single-use, even on restart.
        db.execute("DELETE FROM commercial_admin_actions WHERE created < ?", (now - 30 * 86400,))
        db.execute("""INSERT INTO commercial_admin_actions VALUES (?,?,?,?,?,?,?,'open')""",
                   (token, actor, uid, op, days, snapshot(uid), now))
        what = {
            'grant': (f'Добавить дней: {days}. Дни считаются от конца активной подписки или от текущего момента. '
                      'Ручное начисление не подтверждает оплату и не начисляет реферальный бонус.'),
            'revoke': 'Отключить действующую подписку. Аккаунт останется доступен.',
            'block': 'Заблокировать аккаунт и отключить его подписку.',
            'unblock': 'Снять блокировку аккаунта. Подписка автоматически не восстановится.',
        }[op]
        if op == 'grant':
            expires = core.expires(uid)
            base = max(int(core.clock()), expires or 0)
            what += (f'\nСейчас: {date(expires) if core.status(uid) == "active" else "нет активной подписки"}.'
                     f'\nПосле подтверждения: примерно до {date(base + days * 86400)}.')
        return (f'Подтвердите действие\n\n{label(core.user(uid))}\n{what}',
                keyboard([('Подтвердить', f'a:yes:{token}'), ('Отмена', f'a:no:{token}')]))

    async def confirm(actor, token, yes, bot):
        row = db.execute('SELECT * FROM commercial_admin_actions WHERE token=? AND actor=?',
                         (token, actor)).fetchone()
        if row is None:
            return 'Подтверждение недоступно.', keyboard([('Управление', 'a:home')])
        uid, op, days = row['target'], row['action'], row['days']
        if row['state'] != 'open':
            msg = ('Этот запрос повторно не отправлен. Актуальный статус показан ниже.'
                   if row['state'] in {'running', 'uncertain'} else 'Запрос уже закрыт. Повторных изменений нет.')
            return details(uid, prefix=msg)
        valid = (yes and row['created'] + TTL > int(time.time()) and allowed(op, uid)
                 and row['snapshot'] == snapshot(uid)
                 and (op != 'grant' or 1 <= days <= available_days(uid)))
        state = 'running' if valid else 'closed'
        updated = db.execute("UPDATE commercial_admin_actions SET state=? WHERE token=? AND state='open'",
                             (state, token)).rowcount
        if not valid or updated != 1:
            return details(uid, prefix=('Действие отменено.' if not yes else
                                        'Подтверждение устарело. Откройте действие заново.'))
        # Supersede other previews for this account, even if a later change restores the same visible state.
        db.execute("UPDATE commercial_admin_actions SET state='closed' WHERE target=? AND state='open'", (uid,))
        outcome = 'done'
        try:
            if op == 'grant':
                result = await core.grant(actor, uid, days, operation_id='admin:' + token)
                ok = result in {'issued', 'extended', 'existing'} and core.status(uid) == 'active'
                msg = 'Срок подписки обновлён.' if ok else PENDING
            elif op == 'revoke':
                result = await core.revoke(actor, uid)
                ok = result in {'inactive', 'revoked'} and core.status(uid) not in {'revoking', 'issuing', 'active'}
                msg = 'Подписка отключена.' if ok else PENDING
            elif op == 'block':
                result = await core.block(actor, uid)
                ok = result == 'blocked' and bool(core.user(uid)['blocked']) and not core.revocation_pending(uid)
                msg = 'Аккаунт заблокирован.' if ok else PENDING
            else:
                result = await core.unblock(actor, uid)
                ok = result == 'unblocked' and not core.user(uid)['blocked']
                msg = 'Блокировка снята.' if ok else PENDING
            if not ok:
                outcome = 'uncertain'
        except (ValueError, PermissionError):
            outcome, msg = 'closed', 'Изменение не выполнено. Проверьте права, срок и текущий статус.'
        except Exception:
            # Unknown transport failures, provider Pending/Busy: never echo secrets or claim success.
            outcome, msg = 'uncertain', PENDING
        db.execute('UPDATE commercial_admin_actions SET state=? WHERE token=?', (outcome, token))
        if outcome == 'done' and op == 'grant':
            result = await send_grant_notices(core, bot, 'admin:' + token)
            if result == 'failed':
                msg += ' Telegram не подтвердил доставку уведомления.'
        return details(uid, prefix=msg)

    @router.message(Command('admin'))
    async def entry(m: Message, state: FSMContext):
        if m.from_user and not m.from_user.is_bot and private(m.from_user.id, m):
            await state.clear()
            await show(m, *home())

    @router.callback_query(F.data.startswith('a:'))
    async def click(q: CallbackQuery, state: FSMContext):
        actor, data = q.from_user.id, q.data or ''
        if q.from_user.is_bot or not private(actor, q.message):
            await q.answer()
            return
        await q.answer()
        await state.clear()
        if data == 'a:home':
            view = home()
        elif data in ('a:search', 'a:extend'):
            await state.set_state(AdminInput.search)
            adding = data == 'a:extend'
            await state.update_data(adding_days=adding)
            prompt = ('Кому добавить дни? Введите Telegram ID или точный @username пользователя.'
                      if adding else 'Введите Telegram ID или точный @username пользователя.')
            view = (prompt, keyboard([('Выбрать из списка', 'a:p:0')] if adding else [],
                                     [('Отмена', 'a:home')]))
        elif m := re.fullmatch(r'a:p:([0-9]{1,14})', data):
            view = directory(int(m[1]))
        elif m := re.fullmatch(r'a:p:([a-z]+):([0-9]{1,14})', data):
            view = directory(int(m[2]), m[1]) if m[1] in FILTERS else directory(0)
        elif m := re.fullmatch(r'a:su:([a-zA-Z0-9_]{1,32}):([0-9]{1,14})', data):
            view = username_results(m[1], int(m[2]))
        elif m := re.fullmatch(r'a:u:([1-9][0-9]{0,15}):([a-z]+):([0-9]{1,14})', data):
            view = details(int(m[1]), int(m[3]), filter_name=m[2]) if m[2] in FILTERS else details(int(m[1]))
        elif m := re.fullmatch(r'a:u:([1-9][0-9]{0,15})(?::([0-9]{1,14}))?', data):
            view = details(int(m[1]), int(m[2] or 0))
        elif m := re.fullmatch(r'a:g:([1-9][0-9]{0,15})', data):
            view = choose_days(int(m[1]))
        elif m := re.fullmatch(r'a:custom:([1-9][0-9]{0,15})', data):
            uid = int(m[1])
            if not allowed('grant', uid):
                view = details(uid, prefix='Выдача сейчас недоступна.')
            else:
                await state.set_state(AdminInput.days)
                await state.update_data(target=uid)
                prompt = (f'Введите целое число дней от 1 до {available_days(uid)}.'
                          if available_days(uid) < 10000 else 'Введите количество дней, например 7305 для срока около 20 лет.')
                view = (prompt,
                        keyboard([('Отмена', f'a:u:{uid}')]))
        elif m := re.fullmatch(r'a:days:([1-9][0-9]{0,15}):([1-9][0-9]{0,6})', data):
            view = preview(int(m[1]), actor, 'grant', int(m[2]))
        elif m := re.fullmatch(r'a:req:(revoke|block|unblock):([1-9][0-9]{0,15})', data):
            view = preview(int(m[2]), actor, m[1])
        elif m := re.fullmatch(r'a:(yes|no):([A-Za-z0-9_-]{20})', data):
            view = await confirm(actor, m[2], m[1] == 'yes', q.bot)
        else:
            view = home()
        await show(q, *view)

    @router.message(AdminInput.search, Command('cancel'))
    @router.message(AdminInput.days, Command('cancel'))
    async def cancel(m: Message, state: FSMContext):
        if m.from_user and not m.from_user.is_bot and private(m.from_user.id, m):
            await state.clear()
            await show(m, *home())

    @router.message(AdminInput.search, F.text, ~F.text.startswith('/'))
    async def search(m: Message, state: FSMContext):
        if not m.from_user or m.from_user.is_bot or not private(m.from_user.id, m):
            return
        text = (m.text or '').strip()
        if re.fullmatch(r'[1-9][0-9]{0,15}', text):
            row = core.user(int(text))
            rows = [row] if row is not None else []
        elif re.fullmatch(r'@?[a-zA-Z0-9_]{1,32}', text):
            rows = core.find_username(text.lstrip('@'))
        else:
            rows = []
        if not rows:
            await show(m, 'Не нашёл пользователя. Проверьте ID или точное имя и попробуйте ещё раз.',
                       keyboard([('Отмена', 'a:home')]))
            return
        adding = (await state.get_data()).get('adding_days')
        await state.clear()
        if len(rows) == 1:
            uid = rows[0]['uid']
            await show(m, *(choose_days(uid) if adding else details(uid)))
        else:
            await show(m, *username_results(text.lstrip('@'), 0))

    @router.message(AdminInput.days, F.text, ~F.text.startswith('/'))
    async def custom_days(m: Message, state: FSMContext):
        if not m.from_user or m.from_user.is_bot or not private(m.from_user.id, m):
            return
        uid = (await state.get_data()).get('target')
        raw = (m.text or '').strip()
        if not isinstance(uid, int):
            await state.clear()
            await show(m, *home())
        elif not allowed('grant', uid):
            await state.clear()
            await show(m, *details(uid, prefix='Выдача сейчас недоступна.'))
        elif not re.fullmatch('[1-9][0-9]{0,6}', raw) or int(raw) > available_days(uid):
            await show(m, (f'Нужно целое число от 1 до {available_days(uid)}.' if available_days(uid) < 10000 else 'Введите положительное число дней в пределах календаря.'),
                       keyboard([('Отмена', f'a:u:{uid}')]))
        else:
            await state.clear()
            await show(m, *preview(uid, m.from_user.id, 'grant', int(raw)))

    return router
