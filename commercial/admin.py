"""Private Telegram administration. Subscription credentials never enter these views."""
from __future__ import annotations

import re
import secrets
import time
import unicodedata
from datetime import datetime, timedelta, timezone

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
            if 'message is not modified' not in exc.message.lower():
                raise
    else:
        await event.answer(text, reply_markup=markup, protect_content=True, **SAFE_MESSAGE)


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
                and message.chat.type == ChatType.PRIVATE and message.chat.id == admin)

    def home():
        return ('Управление STEALTHX\n\nПользователей: ' + str(core.count_users()),
                keyboard([('Пользователи', 'a:p:0'), ('Найти', 'a:search')],
                         [('Обращения', 's:admin'), ('Переносы', 'm:admin')],
                         [('Реферальные начисления', 'r:admin')], [('В клиентское меню', 'c:home')]))

    def directory(page):
        total = core.count_users()
        pages = max(1, (total + PAGE - 1) // PAGE)
        page = min(page, pages - 1)
        rows = [[(label(u), f'a:u:{u["uid"]}:{page}')]
                for u in core.list_users(offset=page * PAGE, limit=PAGE)]
        nav = []
        if page:
            nav.append(('Назад', f'a:p:{page - 1}'))
        if page + 1 < pages:
            nav.append(('Далее', f'a:p:{page + 1}'))
        return (f'Пользователи · {total}\nСтраница {page + 1} из {pages}',
                keyboard(*rows, nav, [('Найти', 'a:search'), ('Управление', 'a:home')]))

    def snapshot(uid):
        return f'{int(bool(core.user(uid)["blocked"]))}:{core.status(uid)}:{int(core.expires(uid) or 0)}'

    def available_days(uid):
        if not (core.cfg.commercial_issuance or uid in core.cfg.allowed):
            return 0
        remaining = max(0, (core.expires(uid) or 0) - int(core.clock()))
        return max(0, (core.cfg.max_days * 86400 - remaining) // 86400)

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
            return not blocked and available_days(uid) > 0 and status in {'none', 'expired', 'revoked', 'active'}
        return op == 'revoke' and not blocked and status in {'active', 'expired', 'issuing'}

    def details(uid, page=0, prefix=''):
        user = core.user(uid)
        if user is None:
            return ('Пользователь не найден.', keyboard([('Пользователи', 'a:p:0')]))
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
        if not user['blocked'] and not (core.cfg.commercial_issuance or uid in core.cfg.allowed):
            text += '\nВыдача этому пользователю сейчас выключена в настройках бота.'
        rows = []
        if allowed('grant', uid):
            rows.append([('Продлить' if status == 'active' else 'Выдать подписку', f'a:g:{uid}')])
        if user['referrer'] and not user['blocked']:
            rows.append([('Подтвердить первую оплату', f'r:pay:{uid}')])
        if allowed('revoke', uid):
            rows.append([('Отключить подписку', f'a:req:revoke:{uid}')])
        if allowed('unblock', uid):
            rows.append([('Разблокировать', f'a:req:unblock:{uid}')])
        if allowed('block', uid):
            rows.append([('Заблокировать', f'a:req:block:{uid}')])
        return (text, keyboard(*rows, [('Обновить', f'a:u:{uid}:{page}'), ('К списку', f'a:p:{page}')],
                               [('Управление', 'a:home')]))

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
            'grant': f'Добавить дней: {days}. Дни считаются от конца активной подписки или от текущего момента.',
            'revoke': 'Отключить действующую подписку. Аккаунт останется доступен.',
            'block': 'Заблокировать аккаунт и отключить его подписку.',
            'unblock': 'Снять блокировку аккаунта. Подписка автоматически не восстановится.',
        }[op]
        return (f'Подтвердите действие\n\n{label(core.user(uid))}\n{what}',
                keyboard([('Подтвердить', f'a:yes:{token}'), ('Отмена', f'a:no:{token}')]))

    async def confirm(actor, token, yes):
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
                 and row['snapshot'] == snapshot(uid))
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
                ok = result == 'blocked' and bool(core.user(uid)['blocked'])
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
        elif data == 'a:search':
            await state.set_state(AdminInput.search)
            view = ('Введите Telegram ID или точный @username пользователя.',
                    keyboard([('Отмена', 'a:home')]))
        elif m := re.fullmatch(r'a:p:([0-9]{1,14})', data):
            view = directory(int(m[1]))
        elif m := re.fullmatch(r'a:u:([1-9][0-9]{0,15})(?::([0-9]{1,14}))?', data):
            view = details(int(m[1]), int(m[2] or 0))
        elif m := re.fullmatch(r'a:g:([1-9][0-9]{0,15})', data):
            uid = int(m[1])
            if not allowed('grant', uid):
                view = details(uid, prefix='Выдача сейчас недоступна.')
            else:
                presets = [(f'{d} дн.', f'a:days:{uid}:{d}') for d in (7, 30) if d <= available_days(uid)]
                view = (f'Выберите срок для {label(core.user(uid))}.',
                        keyboard(presets, [('Свой срок', f'a:custom:{uid}')], [('Назад', f'a:u:{uid}')]))
        elif m := re.fullmatch(r'a:custom:([1-9][0-9]{0,15})', data):
            uid = int(m[1])
            if not allowed('grant', uid):
                view = details(uid, prefix='Выдача сейчас недоступна.')
            else:
                await state.set_state(AdminInput.days)
                await state.update_data(target=uid)
                view = (f'Введите целое число дней от 1 до {available_days(uid)}.',
                        keyboard([('Отмена', f'a:u:{uid}')]))
        elif m := re.fullmatch(r'a:days:([1-9][0-9]{0,15}):([1-9][0-9]{0,3})', data):
            view = preview(int(m[1]), actor, 'grant', int(m[2]))
        elif m := re.fullmatch(r'a:req:(revoke|block|unblock):([1-9][0-9]{0,15})', data):
            view = preview(int(m[2]), actor, m[1])
        elif m := re.fullmatch(r'a:(yes|no):([A-Za-z0-9_-]{20})', data):
            view = await confirm(actor, m[2], m[1] == 'yes')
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
        await state.clear()
        if len(rows) == 1:
            await show(m, *details(rows[0]['uid']))
        else:
            await show(m, 'Совпадения по имени. Проверьте числовой ID перед изменениями.',
                       keyboard(*[[(label(u), f'a:u:{u["uid"]}')] for u in rows[:PAGE]],
                                [('К полному списку', 'a:p:0')]))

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
        elif not re.fullmatch('[1-9][0-9]{0,3}', raw) or int(raw) > available_days(uid):
            await show(m, f'Нужно целое число от 1 до {available_days(uid)}.',
                       keyboard([('Отмена', f'a:u:{uid}')]))
        else:
            await state.clear()
            await show(m, *preview(uid, m.from_user.id, 'grant', int(raw)))

    return router
