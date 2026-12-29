"""Private customer experience. Access is granted by the core, never by a menu."""
from __future__ import annotations

import re
from datetime import datetime, timezone

from aiogram import BaseMiddleware, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

_QUIET = {"protect_content": True, "link_preview_options": LinkPreviewOptions(is_disabled=True)}
_HOME = ("В меню", "c:home")
_SUPPORT = ("Написать в поддержку", "s:new")
_TARIFFS = ("Тарифы", "t:customer")
_SUBSCRIPTION = ("Моя подписка", "c:sub")
_CONNECT = ("Подключение", "c:connect")
_STATES = {
    "none": "Подписки пока нет.",
    "active": "Подписка активна.",
    "expired": "Срок подписки закончился.",
    "revoked": "Подписка отключена.",
    "issuing": "Подключаем подписку. Ссылка появится после подтверждения.",
    "revoking": "Отключаем подписку.",
    "blocked": "Учётная запись заблокирована.",
    "unavailable": "Личный кабинет сейчас недоступен.",
}
_HAPP = ("Happ", "https://happ.info/")
_TUMBLER = ("Tumbler", "https://apps.apple.com/ru/app/tumbler/id6763092402")
_DEVICE_GUIDES = {
    "c:ios": ("iPhone / iPad", (_TUMBLER, _HAPP),
              "Если в Tumbler нет импорта по ссылке, выберите Happ для iOS.",
              "Разрешите добавление VPN-конфигурации."),
    "c:android": ("Android", (_HAPP,),
                  "На сайте Happ выберите Download → Android → APK.",
                  "Подтвердите запрос Android на VPN-подключение."),
    "c:windows": ("Windows", (_HAPP,),
                  "На сайте Happ выберите Download → Windows (x64).",
                  "Для всего компьютера включите режим TUN."),
    "c:macos": ("macOS", (_HAPP,),
                "На сайте Happ выберите Download → macOS.",
                "Разрешите добавление VPN-конфигурации в настройках macOS."),
}
_FAQ = {
    "c:faq_connect": (
        "Если не подключается",
        "Проверьте срок действия подписки. Обновите список профилей в VPN-клиенте и повторите подключение. "
        "Если один профиль не работает, попробуйте другой.\n\n"
        "Если это не помогло, сообщите поддержке модель устройства, выбранный профиль и текст ошибки. Не присылайте личную ссылку, QR-код или пароли.",
    ),
    "c:faq_renew": (
        "Продление подписки",
        "Откройте актуальные тарифы. Не считайте срок продлённым, пока он не обновится в разделе «Подписка». "
        "После подтверждения продления обновите подписку в VPN-клиенте; если не получится, скопируйте актуальную ссылку из личного кабинета.",
    ),
    "c:faq_link": (
        "Личная ссылка",
        "Это индивидуальный доступ к вашей подписке. Не публикуйте его, не пересылайте в общие чаты и не отправляйте в поддержку. "
        "Если ссылка попала к другим, сразу напишите в поддержку, чтобы отключить скомпрометированный доступ.",
    ),
}



def _kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [item if isinstance(item, InlineKeyboardButton) else InlineKeyboardButton(text=item[0], callback_data=item[1])
         for item in row]
        for row in rows
    ])


def home_keyboard(admin, trial=False):
    rows = [
        [("Подключить", "c:connect"), ("Тарифы" if trial else "Продлить", "t:customer")],
        [("Кабинет", "ce:profile"), ("Поддержка", "s:list:0")],
    ]
    if trial:
        rows.insert(0, [("Пробный доступ", "ce:trial")])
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
                self.core.register(uid, person.username or "", person.full_name,
                                   referral_id(start.group(1), uid))
                row = self.core.user(uid)
            elif not row["blocked"] and self.core.status(uid) != "unavailable":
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
        status = self.core.status(uid)
        # Keep the receipt even if the account was blocked after pre-checkout.
        if not is_cb and message.successful_payment:
            return await handler(event, data)
        if status == "blocked" or (status == "unavailable" and uid not in self.core.cfg.admins):
            if is_cb:
                await event.answer(_STATES[status], show_alert=True)
            else:
                await message.answer(_STATES[status], **_QUIET)
            return
        if is_cb and (event.data or "").startswith(("a:", "ce:admin:", "gw:admin", "x:admin")) and uid not in self.core.cfg.admins:
            await event.answer("Раздел недоступен.", show_alert=True)
            return
        return await handler(event, data)


def _date(value):
    if not value:
        return ""
    if not isinstance(value, datetime):
        value = datetime.fromtimestamp(value, timezone.utc)
    return value.astimezone(timezone.utc).strftime("%d.%m.%Y, %H:%M UTC")


def _remaining(expires, now):
    if not expires:
        return None
    if isinstance(expires, datetime):
        expires = expires.timestamp()
    seconds = max(0, int(expires - now))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    if days:
        return f"{days} д. {hours} ч."
    if hours:
        return f"{hours} ч. {seconds // 60} мин."
    if seconds >= 60:
        return f"{seconds // 60} мин."
    return "меньше минуты"


def _subscription_text(core, uid):
    status = core.status(uid)
    lines = [_STATES.get(status, "Статус уточняется.")]
    if status == "active":
        expires = core.expires(uid)
        if expires:
            lines.append("Действует до " + _date(expires) + ".")
            lines.append("Осталось: " + _remaining(expires, core.clock()))
    return "\n".join(lines)


def _show_trial(core, uid):
    return core.trial_enabled(uid) and core.status(uid) == "none"


def _home_message(core, uid):
    return "STEALTHX\n\nЛичный кабинет\n" + _subscription_text(core, uid)


def client_router(core):
    router = Router(name="commercial_client")

    async def home(m, uid):
        await m.answer(_home_message(core, uid), reply_markup=home_keyboard(uid in core.cfg.admins, _show_trial(core, uid)), **_QUIET)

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

    @router.callback_query(F.data.in_({"c:sub", "c:connect", "c:link", "c:plans", "c:profiles", "c:faq",
                                       *_DEVICE_GUIDES, *_FAQ}))
    async def section(q: CallbackQuery, state: FSMContext):
        await q.answer()
        await state.clear()
        uid = q.from_user.id
        status = core.status(uid)
        if q.data == "c:plans":
            # Old menus carried this callback. Do not copy or cache pricing here.
            text = "Тарифы\n\nВ новом разделе доступны актуальные тарифы и история заказов."
            rows = [[("Открыть тарифы", "t:customer")], [_SUPPORT], [_HOME]]
        elif q.data == "c:sub":
            text = "Моя подписка\n\n" + _subscription_text(core, uid)
            if status == "active":
                rows = [[("Показать мою ссылку", "c:link")], [_CONNECT, ("Продлить", "t:customer")], [_HOME]]
            elif status in {"issuing", "revoking"}:
                rows = [[("Обновить статус", "c:sub")], [_SUPPORT], [_HOME]]
            else:
                rows = [[_TARIFFS], [("Перенос подписки", "m:new")], [_SUPPORT], [_HOME]]
                if _show_trial(core, uid):
                    rows.insert(0, [("Пробный доступ", "ce:trial")])
        elif q.data == "c:connect":
            text = "Подключение\n\nВыберите устройство, чтобы открыть инструкцию. Для подключения нужна активная подписка STEALTHX."
            rows = [[("iPhone / iPad", "c:ios"), ("Android", "c:android")],
                    [("Windows", "c:windows"), ("macOS", "c:macos")],
                    [("Какой профиль выбрать", "c:profiles")],
                    [_SUBSCRIPTION], [_HOME]]
        elif q.data in _DEVICE_GUIDES:
            title, apps, install, permission = _DEVICE_GUIDES[q.data]
            names = " или ".join(name for name, _ in apps)
            active = status == "active"
            copy = ("Нажмите «Показать мою ссылку» и скопируйте её." if active else
                    "Откройте «Моя подписка», активируйте доступ и скопируйте личную ссылку.")
            text = (f"{title} · Подключение\n\n"
                    f"1. Установите {names}. {install}\n\n"
                    f"2. {copy}\n\n"
                    "3. В приложении добавьте подписку из буфера обмена или вставьте ссылку в поле URL.\n\n"
                    f"4. Выберите профиль и включите VPN. {permission}\n\n"
                    "Для другого клиента нужна поддержка VLESS + REALITY и подписок по URL.")
            action = ("Показать мою ссылку", "c:link") if active else _SUBSCRIPTION
            rows = [[InlineKeyboardButton(text=name, url=url) for name, url in apps],
                    [action], [("Профили", "c:profiles"), ("Устройства", "c:connect")], [_HOME]]
        elif q.data == "c:profiles":
            text = ("Профили подключения\n\n"
                    "Каскадное — через два узла: вход в России, выход в Польше. "
                    "Дополнительный узел может увеличить задержку.\n\n"
                    "Польша — прямое подключение к польскому узлу.\n\n"
                    "РФ — прямое подключение к российскому узлу.\n\n"
                    "STEALTHX WHITE LIST — экспериментальный профиль. "
                    "Работа при ограничениях сети не гарантируется. Если не получается подключиться, сообщите в поддержку.\n\n"
                    "Выберите подходящий по доступности и задержке. "
                    "Точное название в клиенте может отличаться.")
            rows = [[_CONNECT], [_SUPPORT], [_HOME]]
        elif q.data == "c:faq":
            text = "Помощь\n\nВыберите вопрос или откройте свои обращения в поддержку."
            rows = [[("Не получается подключиться", "c:faq_connect")],
                    [("Как продлить", "c:faq_renew"), ("Личная ссылка", "c:faq_link")],
                    [("Мои обращения", "s:list:0")], [_SUPPORT], [_HOME]]
        elif q.data in _FAQ:
            title, question = _FAQ[q.data]
            text = title + "\n\n" + question
            action = _TARIFFS if q.data == "c:faq_renew" else _SUBSCRIPTION
            rows = [[action], [_SUPPORT], [("К вопросам", "c:faq")], [_HOME]]
        else:
            url = core.own_link(uid) if status == "active" else None
            if url:
                text = "Ваша личная ссылка для VPN-клиента:\n\n" + url + "\n\nНе передавайте её другим."
                rows = [[_CONNECT], [_SUBSCRIPTION], [_HOME]]
                if len(url) <= 256:
                    rows.insert(0, [InlineKeyboardButton(text="Скопировать ссылку",
                                                         copy_text=CopyTextButton(text=url))])
            else:
                text = "Личная ссылка пока недоступна. Проверьте статус подписки."
                rows = [[_SUBSCRIPTION], [_HOME]]
        await q.message.answer(text, reply_markup=_kb(*rows), **_QUIET)
    return router


def fallback_router(core):
    """Must be included after every feature router."""
    router = Router(name="commercial_fallback")

    @router.callback_query()
    async def old_button(q: CallbackQuery, state: FSMContext):
        await state.clear()
        await q.answer("Эта кнопка устарела. Откройте актуальное меню.")
        await q.message.answer(_home_message(core, q.from_user.id),
                               reply_markup=home_keyboard(q.from_user.id in core.cfg.admins, _show_trial(core, q.from_user.id)), **_QUIET)

    @router.message()
    async def other(m: Message):
        await m.answer("Выберите раздел в меню или напишите в поддержку.",
                       reply_markup=home_keyboard(m.from_user.id in core.cfg.admins, _show_trial(core, m.from_user.id)), **_QUIET)
    return router
