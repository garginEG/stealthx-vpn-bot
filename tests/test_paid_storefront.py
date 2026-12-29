"""A positive-price subscription can only be purchased via an online invoice."""
import asyncio

import pytest

from commercial.tariffs import Tariffs, TariffError
from test_commercial_client import callbacks, rig
from test_commercial_tariffs import FakeProvider


def test_manual_setting_does_not_create_payment_application(tmp_path, monkeypatch):
    monkeypatch.setenv('COMMERCIAL_MANUAL_PAYMENT_REVIEW','1')
    monkeypatch.delenv('CRYPTO_PAY_TOKEN', raising=False)
    async def scenario():
        core, bot, send = rig(tmp_path)
        core.provider = FakeProvider()
        try:
            t = Tariffs(core)
            item = t.create(101,'Подписка',7,9999)
            item = t.set_status(101,item['id'],item['version'],'published')
            choose = f"t:choose:{item['id']}:{item['version']}"
            await send(405,'/start')
            # No enabled processor must never silently become a manual checkout.
            t.checkout.set_rate(101,0,t.checkout.rate)
            msg=(await send(405,cb=choose))[-1]
            assert 'временно недоступна' in msg.text
            assert not any(b.startswith(('t:ok:','t:buy:')) for b in callbacks(msg))
            assert t.history(405)[2]==0 and not core.own_link(405)
            # Restore test pricing; simulating a stale button must not write an order.
            t.checkout.set_rate(101,185,0)
            quote=(await send(405,cb=choose))[-1]
            buy=next(b for b in callbacks(quote) if b.startswith('t:buy:xtr:'))
            assert not any(b.startswith('t:ok:') for b in callbacks(quote))
            await send(405,cb='t:ok:'+buy.rsplit(':',1)[1])
            assert t.history(405)[2]==0 and not t.queue(101)[0]
            # An old pending record opens as a payable/cancellable order, without
            # asking the customer to get in touch with the owner, or creating a copy.
            old=t.request(405,item['id'],item['version'],'old-offline-order')
            card=(await send(405,cb=choose))[-1]
            rid=old['id']
            assert 'Ожидает оплаты' in card.text and 'заявк' not in card.text.lower()
            assert {f'pay:xtr:{rid}',f't:cancel:{rid}'} <= set(callbacks(card))
            assert t.history(405)[2] == 1
        finally:
            core.close()
            await bot.session.close()
    asyncio.run(scenario())


def test_pending_invoice_cannot_be_approved_as_manual_after_reset(tmp_path, monkeypatch):
    monkeypatch.setenv('COMMERCIAL_MANUAL_PAYMENT_REVIEW','1')
    async def scenario():
        core, bot, send=rig(tmp_path)
        core.provider=FakeProvider()
        try:
            t=Tariffs(core)
            item=t.create(101,'Подписка',7,9999)
            item=t.set_status(101,item['id'],item['version'],'published')
            await send(405,'/start')
            quote=(await send(405,cb=f"t:choose:{item['id']}:{item['version']}"))[-1]
            invoice=(await send(405,cb=next(b for b in callbacks(quote) if b.startswith('t:buy:xtr:'))))[-1]
            assert invoice.currency == 'XTR'
            order=t.history(405)[0][0]
            rid=order['id']
            assert not t.queue(101)[0]
            await send(405, cb=f'pay:reset:{rid}')
            assert t.checkout.get(rid) is None
            assert not t.queue(101)[0]
            admin_card=(await send(101,cb=f't:view:{rid}'))[-1]
            assert f't:pay:{rid}' not in callbacks(admin_card)
            stale=(await send(101,cb=f't:pay:{rid}'))[-1]
            assert 'платёжная система' in stale.text
            with pytest.raises(TariffError,match='платёжная система'):
                await t.approve(101,rid,'synthetic-receipt')
            assert t.order(405,rid)['state']=='pending' and not core.provider.issued
        finally:
            core.close()
            await bot.session.close()
    asyncio.run(scenario())
