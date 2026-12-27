"""Feed actual Telegram-shaped updates through the commercial dispatcher; no live I/O."""
import asyncio
import time
from itertools import count

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import Update

from commercial.bot import dispatcher
from commercial.client import referral_id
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


def rig(tmp, registration=False, issuance=False):
    cfg = CommercialSettings(frozenset({101}), frozenset({202}), tmp / "family.db",
                             registration, issuance, 90)
    core = CommercialCore(cfg, Provider())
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


def test_customer_public_closed_and_management_private(tmp_path):
    async def run():
        core, bot, send = rig(tmp_path)
        try:
            assert not await send(555, "/start", chat=-10, kind="group")
            assert not await send(555, "/start", chat=202)
            assert core.user(555) is None
            assert "закрыта" in (await send(555, "/start"))[-1].text
            assert core.user(555) is None
            assert "Управление" in labels((await send(101, "/start"))[-1])
            assert core.user(101)["full_name"] == "Test"
            response = (await send(202, "/start"))[-1]
            assert labels(response) == ["Подписка","Подключение","Тарифы","Перенос подписки",
                                        "Пригласить друга","Поддержка"]
            assert "семей" not in response.text.lower()
            deny = await send(202, cb="a:home")
            assert len(deny) == 1 and deny[0].show_alert
            assert not await send(202, cb="c:link", chat=101)
            no = (await send(202, cb="c:sub"))[-1]
            assert "Подписки пока нет" in no.text and "Показать мою ссылку" not in labels(no)
            plans = (await send(202, cb="c:plans"))[-1]
            assert "оплата не списывается" in plans.text and "Написать в поддержку" in labels(plans)
            old = (await send(202, cb="family:own"))[-1]
            assert "Подписка" in labels(old)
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
            assert "Действует до " in status.text and owned not in status.text
            link = (await send(202, cb="c:link"))[-1]
            assert owned in link.text and link.protect_content and link.link_preview_options.is_disabled
            await core.block(101, 202)
            for args in ({"cb": "c:link"}, {"text": "/start"}, {"cb": "s:new"}):
                result = await send(202, **args)
                assert owned not in str(result) and "заблокирована" in result[-1].text
        finally:
            core.close()
            await bot.session.close()
    asyncio.run(run())


@pytest.mark.parametrize("value,uid,expected", [
    ("ref_42", 41, 42), ("ref_42", 42, None), ("ref_-2", 7, None),
    ("ref_0", 7, None), ("ref_4_2", 7, None), ("ref_9999999999999999", 7, None),
])
def test_referral_payload(value, uid, expected):
    assert referral_id(value, uid) == expected
