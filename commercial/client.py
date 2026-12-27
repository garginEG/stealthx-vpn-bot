"""Private customer experience. Access is granted by the core, never by a menu."""
from __future__ import annotations

import re
from datetime import datetime, timezone

from aiogram import BaseMiddleware, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

_QUIET = {"protect_content": True, "link_preview_options": LinkPreviewOptions(is_disabled=True)}
_HOME = ("В меню", "c:home")
_SUPPORT = ("Написать в поддержку", "s:new")
_STATES = {
    "none": "Подписки пока нет.",
    "active": "Подписка активна.",
    "expired": "Срок подписки закончился.",
    "revoked": "Подписка отключена.",
    "issuing": "Подключаем подписку. Ссылка появится после подтверждения.",
    "revoking": "Отключаем подписку.",
    "blocked": "Учётная запись заблокирована.",
}
_INTRO = "STEALTHX\n\nЗдесь можно подключить VPN, управлять подпиской и написать в поддержку."


def _kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=callback) for label, callback in row]
        for row in rows
    ])


def home_keyboard(admin):
    rows = [
        [("Подписка", "c:sub"), ("Подключение", "c:connect")],
        [("Тарифы", "c:plans"), ("Перенос подписки", "m:new")],
        [("Пригласить друга", "r:menu"), ("Поддержка", "s:new")],
    ]
    if admin:
        rows.append([("Управление", "a:home")])
    return _kb(*rows)


def _start_parts(text):
    """Match only Telegram's /start, optionally with a bot mention and a single argument."""
    if not isinstance(text, str):
        return None
    return re.fullmatch(r"/start(?:@[A-Za-z0-9_]{5,32})?(?:\s+([^\s]+))?\s*", text)


def referral_id(arg, uid):
    match = re.fullmatch(r"ref_([1-9][0-9]{0,15})", arg or "")
    if not match:
        return None
    inviter = int(match.group(1))
    return inviter if inviter != uid and inviter <= (1 << 52) - 1 else None


class PrivateCustomerGuard(BaseMiddleware):
    """Every handler, including FSM handlers, only receives a verified private sender."""
    def __init__(self, core):
        self.core = core

    async def __call__(self, handler, event, data):
        is_cb = isinstance(event, CallbackQuery)
        message = event.message if is_cb else event
        person = event.from_user
        if (not person or person.is_bot or not isinstance(message, Message)
                or message.chat.type != ChatType.PRIVATE or message.chat.id != person.id):
            return
        uid = person.id
        # A callback cannot create an account. A start without a valid deep-link still
        # opens a normal account, but won't attach untrusted referral details.
        start = None if is_cb else _start_parts(message.text)
        row = self.core.user(uid)
        if start is not None:
            if row is None:
                if uid in self.core.cfg.admins or uid in self.core.cfg.allowed or self.core.cfg.public_registration:
                    self.core.register(uid, person.username or "", person.full_name,
                                       referral_id(start.group(1), uid))
                    row = self.core.user(uid)
            elif not row["blocked"]:
                # Pre-existing V3 members have only their Telegram ID. Refresh their display
                # details on start, without attaching a referral retroactively.
                if (row["username"], row["full_name"]) != (person.username or "", person.full_name):
                    self.core.register(uid, person.username or "", person.full_name)
        if row is None:
            if is_cb:
                await event.answer("Сначала откройте бота командой /start.", show_alert=True)
            elif start is not None:
                await message.answer("Регистрация пока закрыта. Попробуйте позже.", **_QUIET)
            else:
                await message.answer("Чтобы открыть личный кабинет, нажмите /start.", **_QUIET)
            return
        if self.core.status(uid) == "blocked":
            if is_cb:
                await event.answer(_STATES["blocked"], show_alert=True)
            else:
                await message.answer(_STATES["blocked"], **_QUIET)
            return
        if is_cb and (event.data or "").startswith("a:") and uid not in self.core.cfg.admins:
            await event.answer("Раздел недоступен.", show_alert=True)
            return
        return await handler(event, data)


def _date(value):
    if not value:
        return ""
    if not isinstance(value, datetime):
        value = datetime.fromtimestamp(value, timezone.utc)
    return value.astimezone(timezone.utc).strftime("%d.%m.%Y, %H:%M UTC")


def client_router(core):
    router = Router(name="commercial_client")

    async def home(m, uid):
        await m.answer(_INTRO, reply_markup=home_keyboard(uid in core.cfg.admins), **_QUIET)

    @router.message(CommandStart())
    @router.message(Command("menu", "cancel"))
    async def start(m: Message, state: FSMContext):
        await state.clear()
        await home(m, m.from_user.id)

    @router.callback_query(F.data == "c:home")
    async def go_home(q: CallbackQuery, state: FSMContext):
        await q.answer()
        await state.clear()
        await home(q.message, q.from_user.id)

    @router.callback_query(F.data.in_({"c:sub", "c:connect", "c:link", "c:plans"}))
    async def section(q: CallbackQuery, state: FSMContext):
        await q.answer()
        await state.clear()
        uid = q.from_user.id
        status = core.status(uid)
        if q.data == "c:plans":
            text = ("Тарифы\n\nУточните стоимость и доступные сроки в поддержке. "
                    "Здесь оплата не списывается.")
            rows = [[_SUPPORT], [_HOME]]
        elif q.data == "c:sub":
            text = "Моя подписка\n\n" + _STATES.get(status, "Статус уточняется.")
            if status == "active":
                until = _date(core.expires(uid))
                if until:
                    text += "\nДействует до " + until + "."
                rows = [[("Показать мою ссылку", "c:link")], [("Как подключиться", "c:connect")], [_HOME]]
            else:
                rows = [[("Посмотреть тарифы", "c:plans")], [_SUPPORT], [_HOME]]
        elif q.data == "c:connect":
            text = ("Подключение\n\n1. Откройте «Подписка» и скопируйте личную ссылку.\n"
                    "2. В вашем VPN-клиенте выберите импорт подписки из буфера обмена.\n"
                    "3. Обновите список, выберите нужный профиль и включите VPN.\n\n"
                    "Не передавайте ссылку другим: она открывает доступ к вашей подписке.")
            rows = [[("Открыть подписку", "c:sub")], [_SUPPORT], [_HOME]]
        else:
            url = core.own_link(uid) if status == "active" else None
            if url:
                text = "Ваша личная ссылка для VPN-клиента:\n\n" + url
            else:
                text = "Личная ссылка пока недоступна. Проверьте статус подписки."
            rows = [[("Моя подписка", "c:sub")], [_HOME]]
        await q.message.answer(text, reply_markup=_kb(*rows), **_QUIET)
    return router


def fallback_router(core):
    """Must be included after every feature router."""
    router = Router(name="commercial_fallback")

    @router.callback_query()
    async def old_button(q: CallbackQuery):
        await q.answer("Эта кнопка устарела. Откройте актуальное меню.")
        await q.message.answer("STEALTHX · Главное меню",
                               reply_markup=home_keyboard(q.from_user.id in core.cfg.admins), **_QUIET)

    @router.message()
    async def other(m: Message):
        await m.answer("Выберите раздел в меню или напишите в поддержку.",
                       reply_markup=home_keyboard(m.from_user.id in core.cfg.admins), **_QUIET)
    return router
