"""Feed actual Telegram-shaped updates through the commercial dispatcher; no live I/O."""
import asyncio
import time
from itertools import count
from dataclasses import replace

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import Update

from commercial.bot import dispatcher
from commercial.client import _remaining, referral_id
from commercial.core import CommercialCore, CommercialSettings


class Session(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent = []

    async def make_request(self, bot, method, timeout=None):
        self.sent.append(method)
        return True

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        if False:
            yield b""


class Provider:
    async def issue(self, user_ref, expires_at):
        return "https://example.invalid/s/" + str(user_ref)
    async def revoke(self, user_ref):
        pass
    async def close(self):
        pass


def rig(tmp, registration=True, issuance=True, clock=time.time):
    cfg = CommercialSettings(frozenset({101}), tmp / "family.db",
                             registration, issuance, 90)
    core = CommercialCore(cfg, Provider(), clock=clock)
    core.register(202)
    bot = Bot("987654:synthetic_token_only", session=Session())
    dp = dispatcher(core)
    updates = count(1)
    async def send(user, text=None, cb=None, chat=None, kind="private"):
        num = next(updates)
        actor = {"id": user, "first_name": "Test", "is_bot": False}
        message = {"message_id": num, "date": int(time.time()), "from": actor,
                   "chat": {"type": kind, "id": user if chat is None else chat},
                   "text": text or "Menu"}
        data = {"update_id": num}
        if cb:
            data["callback_query"] = {"id": str(num), "from": actor, "chat_instance": "chat",
                                      "data": cb, "message": message}
        else:
            data["message"] = message
        bot.session.sent.clear()
        await dp.feed_update(bot, Update.model_validate(data, context={"bot":bot}))
        return list(bot.session.sent)
    return core, bot, send


def labels(method):
    return [b.text for row in method.reply_markup.inline_keyboard for b in row]


def callbacks(method):
    return [b.callback_data for row in method.reply_markup.inline_keyboard for b in row]


def test_customer_public_open_and_management_private(tmp_path):
    async def run():
        core, bot, send = rig(tmp_path)
        try:
            assert not await send(555, "/start", chat=-10, kind="group")
            assert not await send(555, "/start", chat=202)
            assert core.user(555) is None
            assert "Пробный доступ" in labels((await send(555, "/start"))[-1])
            assert core.user(555) is not None
            assert "Управление" in labels((await send(101, "/start"))[-1])
            assert core.user(101)["full_name"] == "Test"
            response = (await send(202, "/start"))[-1]
            assert labels(response) == ["Пробный доступ","Подключить","Тарифы","Кабинет","Поддержка"]
            assert "семей" not in response.text.lower()
            assert "Подписки пока нет" in response.text
            assert "t:customer" in callbacks(response) and "s:list:0" in callbacks(response)
            deny = await send(202, cb="a:home")
            assert len(deny) == 1 and deny[0].show_alert
            assert not await send(202, cb="c:link", chat=101)
            no = (await send(202, cb="c:sub"))[-1]
            assert "Подписки пока нет" in no.text and "Показать мою ссылку" not in labels(no)
            plans = (await send(202, cb="c:plans"))[-1]
            assert "t:customer" in callbacks(plans) and "Написать в поддержку" in labels(plans)
            tariff = (await send(202, cb="t:customer"))[-1]
            assert "Тариф" in tariff.text and "устарела" not in tariff.text
            old = (await send(202, cb="family:own"))[-1]
            assert "Подключить" in labels(old)
        finally:
            core.close()
            await bot.session.close()
    asyncio.run(run())


def test_customer_never_autoissues_or_discloses_another_account(tmp_path):
    async def run():
        core, bot, send = rig(tmp_path, registration=True, issuance=True)
        try:
            await send(101, "/start")
            await send(202, "/start")
            await send(444, "/start ref_202")
            assert core.user(444)["referrer"] == 202 and core.own_link(444) is None
            # A second start is not a referral reassignment or an access grant.
            await send(444, "/start ref_101")
            assert core.user(444)["referrer"] == 202 and core.own_link(444) is None
            assert "недоступна" in (await send(444, cb="c:link"))[-1].text
            await core.grant(101, 202, 7)
            owned = core.own_link(202)
            assert owned, "The synthetic provider must have issued the personal link"
            assert owned not in str(await send(444, cb="c:link:202"))
            assert owned not in str(await send(444, cb="c:link"))
            status = (await send(202, cb="c:sub"))[-1]
            assert "Действует до " in status.text and "Осталось:" in status.text and owned not in status.text
            assert "t:customer" in callbacks(status)
            link = (await send(202, cb="c:link"))[-1]
            assert owned in link.text and link.protect_content and link.link_preview_options.is_disabled
            copy = link.reply_markup.inline_keyboard[0][0]
            assert copy.copy_text.text == owned and copy.text == "Скопировать ссылку"
            await core.block(101, 202)
            for args in ({"cb": "c:link"}, {"text": "/start"}, {"cb": "s:new"}):
                result = await send(202, **args)
                assert owned not in str(result) and "заблокирована" in result[-1].text
        finally:
            core.close()
            await bot.session.close()
    asyncio.run(run())


def test_remaining_expiry_and_compatibility_of_guides(tmp_path):
    async def run():
        now = [1_800_000_000]
        core, bot, send = rig(tmp_path, clock=lambda:now[0])
        try:
            await send(202, "/start")
            menu = (await send(202, cb="c:connect"))[-1]
            assert set(("c:ios", "c:android", "c:windows", "c:macos", "c:profiles")) <= set(callbacks(menu))
            for cb, name in (("c:ios", "iPhone"), ("c:android", "Android"), ("c:windows", "Windows"), ("c:macos", "macOS")):
                guide = (await send(202, cb=cb))[-1]
                downloads = {b.text: b.url for b in guide.reply_markup.inline_keyboard[0]}
                assert downloads["Happ"] == "https://happ.info/"
                assert ("Tumbler" in downloads) == (cb == "c:ios")
                assert "Happ" in guide.text
                assert name in guide.text and "VLESS + REALITY" in guide.text
                assert "https://" not in guide.text and "c:link" not in callbacks(guide)
            profiles = (await send(202, cb="c:profiles"))[-1]
            assert all(name in profiles.text for name in ("Каскадное", "Польша", "РФ", "STEALTHX WHITE LIST"))
            assert "экспериментальный профиль" in profiles.text
            assert "Работа при ограничениях сети не гарантируется" in profiles.text
            assert "s:new" in callbacks(profiles)
            assert "https://" not in profiles.text
            faq = (await send(202, cb="c:faq"))[-1]
            assert set(("c:faq_connect","c:faq_renew","c:faq_link","s:list:0","s:new")) <= set(callbacks(faq))
            for cb in ("c:faq_connect","c:faq_renew","c:faq_link"):
                answer = (await send(202, cb=cb))[-1]
                assert "s:new" in callbacks(answer) and "c:faq" in callbacks(answer)
            await core.grant(101, 202, 7)
            link = core.own_link(202)
            status = (await send(202, cb="c:sub"))[-1]
            assert "Осталось: 7 д. 0 ч." in status.text and link not in status.text
            assert "c:link" in callbacks((await send(202, cb="c:ios"))[-1])
            now[0] += 7 * 86400 - 45
            assert "Осталось: меньше минуты" in (await send(202, cb="c:home"))[-1].text
            now[0] += 45
            ended = (await send(202, cb="c:sub"))[-1]
            assert "Срок подписки закончился." in ended.text and "c:link" not in callbacks(ended)
            assert link not in str(await send(202, cb="c:link"))
        finally:
            core.close()
            await bot.session.close()
    asyncio.run(run())


def test_blocked_customer_cannot_open_any_private_feature(tmp_path):
    async def run():
        core, bot, send = rig(tmp_path)
        try:
            await core.grant(101,202,7)
            link = core.own_link(202)
            await core.block(101,202)
            assert core.status(202) == "blocked"
            for cb in ("c:link", "s:list:0", "m:new", "t:customer", "r:menu"):
                result = await send(202, cb=cb)
                assert len(result)==1 and result[0].show_alert and "заблокирована" in result[0].text
                assert link not in str(result)
            assert "заблокирована" in (await send(202,"/start"))[-1].text
        finally:
            core.close()
            await bot.session.close()
    asyncio.run(run())


@pytest.mark.parametrize("seconds,expected",[
    (86400*3+3600*2+12,"3 д. 2 ч."),
    (3600*2+60*3,"2 ч. 3 мин."),
    (60*4+10,"4 мин."),
    (4,"меньше минуты"),
])
def test_remaining_arithmetic(seconds,expected):
    assert _remaining(10_000+seconds,10_000)==expected


@pytest.mark.parametrize("value,uid,expected", [
    ("ref_42", 41, 42), ("ref_42", 42, None), ("ref_-2", 7, None),
    ("ref_0", 7, None), ("ref_4_2", 7, None), ("ref_9999999999999999", 7, None),
])
def test_referral_payload(value, uid, expected):
    assert referral_id(value, uid) == expected
