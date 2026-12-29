"""Network-free V5 release scenarios across client, commerce, growth, V3 gateway, support."""
from __future__ import annotations

import asyncio
import time

import pytest

from commercial.core import CommercialCore, CommercialSettings
from commercial.growth import Growth, ReviewError
from test_commercial_end_to_end import (
    ADMIN, DAY, FRIEND, MEMBER, STRANGER, Stack, Feed, callbacks, cb_matching, refuse_network
)


def config(tmp_path, *, enroll=True, issue=True):
    # The same public/issuance gates are independent from explicit manual purchase review.
    return CommercialSettings.from_env({
        'FAMILY_ADMIN_IDS': str(ADMIN), 'FAMILY_ALLOWED_IDS': str(MEMBER),
        'FAMILY_DB_PATH': str(tmp_path / 'family.db'),
        'COMMERCIAL_PUBLIC_REGISTRATION': str(int(enroll)),
        'COMMERCIAL_PUBLIC_ISSUANCE': str(int(issue)),
        'COMMERCIAL_MAX_DAYS': '90',
    })


def register(core):
    assert core.register(MEMBER, 'inviter', 'Synthetic Inviter')
    assert core.register(FRIEND, 'payer', 'Synthetic Customer', MEMBER)
    assert core.register(STRANGER, 'other', 'Synthetic Other', MEMBER)


def test_purchase_freezes_quote_verifies_service_and_awards_first_purchase_once(tmp_path):
    from commercial.tariffs import Tariffs, TariffError

    async def scenario():
        stack = Stack(tmp_path)
        cfg = config(tmp_path)
        core = CommercialCore(cfg, stack.provider)
        try:
            register(core)
            tariffs = Tariffs(core, manual_review_enabled=True)
            growth = Growth(core)
            start = core.clock()
            # Unpaid grants and transferred days must not count as first purchase.
            await core.grant(ADMIN, FRIEND, 3, 'qa:free')
            rid = growth.submit(FRIEND, 'qa-proof-1', 'qa-proof-unique-1')
            await growth.approve(ADMIN, rid, 4)
            assert growth.rewarded_count(MEMBER) == 0
            assert core.own_link(MEMBER) is None
            before = core.expires(FRIEND)
            assert before >= int(start) + 14 * DAY
            with pytest.raises(TariffError):
                tariffs.create(FRIEND, 'Fake', 3, 500)
            p0 = tariffs.create(ADMIN, 'Month', 10, 32100)
            pid, v0 = p0['id'], p0['version']
            with pytest.raises(TariffError):
                tariffs.request(FRIEND, pid, v0)  # hidden
            with pytest.raises(TariffError):
                tariffs.set_status(FRIEND, pid, v0, 'published')
            p1 = tariffs.set_status(ADMIN, pid, v0, 'published')
            first = tariffs.request(FRIEND, pid, p1['version'], 'qa-first')
            oid = first['id']
            assert first['days'] == 10 and first['price_minor'] == 32100
            assert not any(t['id'] == oid for t in tariffs.history(STRANGER)[0])
            with pytest.raises(TariffError):
                tariffs.order(STRANGER, oid)
            with pytest.raises(TariffError):
                tariffs.cancel(STRANGER, oid)
            duplicate = tariffs.request(FRIEND, pid, p1['version'], 'qa-first')
            assert duplicate['id'] == oid
            with pytest.raises(TariffError):
                await tariffs.approve(FRIEND, oid, 'qa:fraudulent-approval')
            with pytest.raises(TariffError):
                tariffs.edit(FRIEND, pid, p1['version'], name='Unauthorized',days=1,price_minor=100,sort_order=0)
            p2 = tariffs.edit(ADMIN, pid, p1['version'], name='Month renewed', days=20, price_minor=52000, sort_order=0)
            with pytest.raises(TariffError):
                tariffs.request(STRANGER, pid, p1['version'], 'qa-stale')
            second = tariffs.request(STRANGER, pid, p2['version'], 'qa-second')
            p3 = tariffs.set_status(ADMIN, pid, p2['version'], 'archived')
            assert not tariffs.catalog(STRANGER)[0]
            with pytest.raises(TariffError):
                tariffs.request(STRANGER, pid, p3['version'], 'qa-archived')
            # Select an order created against the old quote, then simulate failed final
            # readback after provider writes; this cannot create a referral reward yet.
            real_http = stack.provider._http
            async def fail_readback(method, url, token=None, body=None):
                if token is None:
                    raise RuntimeError('synthetic readback fault')
                return await real_http(method, url, token, body)
            stack.provider._http = fail_readback
            with pytest.raises(TariffError):
                await tariffs.approve(ADMIN, oid, 'qa:payment-123')
            assert core.expires(FRIEND) == before + 10 * DAY
            assert core.own_link(FRIEND) is None and not core.own_link(MEMBER)
            assert growth.rewarded_count(MEMBER) == 0
            core.close()
            core = CommercialCore(cfg, stack.provider)
            stack.provider._http = real_http
            assert await core.reconcile() == 0
            tariffs, growth = Tariffs(core, manual_review_enabled=True), Growth(core)
            await tariffs.retry(ADMIN, oid)
            assert core.expires(FRIEND) == before + 10 * DAY and core.own_link(FRIEND)
            # A successful verified purchase awards the inviter automatically.
            # The successful beneficiary is never rewarded again on a replay.
            pay = growth.payment(ADMIN, FRIEND)
            assert pay['order_id'] == oid and pay['state'] == 'rewarded'
            assert growth.rewarded_count(MEMBER) == 1
            with pytest.raises(ReviewError):
                await growth.reward(ADMIN, FRIEND)
            inviter_expiry = core.expires(MEMBER)
            assert int(start) + 7 * DAY <= inviter_expiry <= int(time.time()) + 7 * DAY
            calls = len(stack.native.calls)
            with pytest.raises(TariffError):
                await tariffs.approve(ADMIN, second['id'], 'qa:payment-123')  # transaction ID reuse
            assert not core.own_link(STRANGER)
            assert len(stack.native.calls) == calls
            # Replaying confirmation cannot extend either subscription.
            try:
                await tariffs.retry(ADMIN, oid)
            except TariffError:
                pass
            assert core.expires(FRIEND) == before + 10 * DAY
            assert core.expires(MEMBER) == inviter_expiry
            assert len(stack.native.calls) == calls
        finally:
            core.close()
            await stack.close()

    asyncio.run(scenario())


def test_public_access_and_disabled_review_is_not_payment(tmp_path):
    from commercial.tariffs import Tariffs, TariffError

    async def scenario():
        stack = Stack(tmp_path)
        core = CommercialCore(config(tmp_path, enroll=False, issue=False), stack.provider)
        try:
            assert core.cfg.public_registration and core.cfg.commercial_issuance
            assert core.register(MEMBER, 'customer')
            tariffs = Tariffs(core, manual_review_enabled=False)
            item = tariffs.create(ADMIN, 'Private pilot', 5, 5500)
            item = tariffs.set_status(ADMIN, item['id'], item['version'], 'published')
            with pytest.raises(TariffError):
                tariffs.request(FRIEND, item['id'], item['version'], 'qa-anonymous-request')
            assert not stack.native.calls and core.own_link(MEMBER) is None
            try:
                request = tariffs.request(MEMBER, item['id'], item['version'], 'qa-allowlisted-member')
            except TariffError:
                request = None  # Closing orders altogether is also a safe default.
            if request:
                with pytest.raises(TariffError):
                    await tariffs.approve(ADMIN, request['id'], 'qa:manual-off')
                assert not stack.native.calls
            assert await core.grant(ADMIN, MEMBER, 7, operation_id='qa:legacy-only') == 'issued'
            assert core.own_link(MEMBER)
        finally:
            core.close()
            await stack.close()
    asyncio.run(scenario())


def test_admin_filtered_users_support_and_tariff_menu_access(tmp_path):
    async def scenario():
        stack = Stack(tmp_path)
        core = CommercialCore(config(tmp_path), stack.provider)
        feed = Feed(core)
        try:
            for uid in (ADMIN, MEMBER, FRIEND, STRANGER):
                await feed.send(uid, text='/start')
            await core.grant(ADMIN, MEMBER, 7, operation_id='qa:legacy-active')
            await core.block(ADMIN, FRIEND)
            # Directly add a second active-but-expired test record without triggering
            # any provider calls. No fake live tokens or new credentials used.
            expired = 1507
            core.register(expired, 'synthetic_expired')
            core.db.execute("INSERT INTO legacy.family_access(member,ref,expires,state,url) VALUES(?,?,?,'active',?)",
                            (expired, 'qa:fixture-expired', int(core.clock()) - DAY, 'https://expired.invalid/fixture'))
            home = await feed.send(ADMIN, cb='a:home')
            assert 't:admin' in callbacks(home)
            for status, expected in {
                'active': {MEMBER}, 'blocked': {FRIEND}, 'expired': {expired},
                'without': {ADMIN, STRANGER},
            }.items():
                menu = await feed.send(ADMIN, cb=f'a:p:{status}:0')
                listed = {int(b.split(':')[2]) for b in callbacks(menu) if b.startswith('a:u:')}
                assert listed == expected
                for uid in expected:
                    card = await feed.send(ADMIN, cb=f'a:u:{uid}:{status}:0')
                    assert f'a:p:{status}:0' in callbacks(card)
            customer = await feed.send(STRANGER, cb='c:home')
            assert 'a:home' not in callbacks(customer) and 't:admin' not in callbacks(customer)
            for action in ('t:admin','r:admin','s:admin','a:p:active:0'):
                output = await feed.send(STRANGER, cb=action)
                assert not any(b.startswith(('a:u:', 's:v:', 'r:retry:')) for b in callbacks(output))
            # The user's normal support flow still works from the redesigned UI.
            await feed.send(STRANGER, cb='s:new')
            msg = 'synthetic V5 support'
            out = await feed.send(STRANGER, text=msg)
            tid = int(cb_matching(out, 's:t:').split(':')[2])
            assert f's:v:{tid}:0' in callbacks(await feed.send(ADMIN, cb='s:admin'))
            history = await feed.send(ADMIN, cb=f's:v:{tid}:0')
            assert any(msg in (getattr(m, 'text', '') or '') for m in history)
            await feed.send(ADMIN, cb=f's:rep:{tid}')
            draft = await feed.send(ADMIN, text='synthetic V5 response')
            confirming = cb_matching(draft, 's:send:')
            sent = await feed.send(ADMIN, cb=confirming)
            assert any(getattr(m, 'chat_id', None) == STRANGER for m in sent)
        finally:
            await feed.close()
            core.close()
            await stack.close()
    asyncio.run(scenario())


def test_telegram_tariff_checkout_and_legacy_private_admin_confirmation(tmp_path, monkeypatch):
    from commercial.tariffs import Tariffs

    async def scenario():
        monkeypatch.setenv('COMMERCIAL_MANUAL_PAYMENT_REVIEW', '1')
        stack = Stack(tmp_path)
        core = CommercialCore(config(tmp_path), stack.provider)
        feed = Feed(core)
        try:
            for uid in (ADMIN, MEMBER, FRIEND, STRANGER):
                await feed.send(uid, text='/start')
            # Real admin create/confirm/publish.
            home = await feed.send(ADMIN, cb='a:home')
            assert 't:admin' in callbacks(home)
            store = Tariffs(core, manual_review_enabled=True)
            await feed.send(FRIEND, cb='t:new')
            await feed.send(FRIEND, text='Forbidden\n30\n100.00\n0')
            assert not store.staff_catalog(ADMIN)[0]
            await feed.send(ADMIN, cb='t:new')
            draft = await feed.send(ADMIN, text='QA plan\n13\n129.99\n0')
            confirm = cb_matching(draft, 't:ok:')
            await feed.send(FRIEND, cb=confirm)
            assert not store.staff_catalog(ADMIN)[0]
            detail = await feed.send(ADMIN, cb=confirm)
            row = store.staff_catalog(ADMIN)[0][0]
            assert row['price_minor'] == 12999 and row['days'] == 13 and row['status'] == 'hidden'
            assert not [b for b in callbacks(await feed.send(FRIEND, cb='t:customer')) if b.startswith('t:choose:')]
            publish = cb_matching(detail, 't:set:')
            preview = await feed.send(ADMIN, cb=publish)
            publish_confirm = cb_matching(preview, 't:ok:')
            await feed.send(ADMIN, cb=publish_confirm)
            catalog = await feed.send(FRIEND, cb='t:customer')
            choice = cb_matching(catalog, 't:choose:')
            # A payable invoice needs no admin application. A stale manual button or
            # another user cannot submit the quote as a manual payment request.
            order_preview = await feed.send(FRIEND, cb=choice)
            pay_btn = cb_matching(order_preview, 't:buy:xtr:')
            assert not any(b.startswith('t:ok:') for b in callbacks(order_preview))
            await feed.send(STRANGER, cb=pay_btn)
            assert not store.history(FRIEND)[0]
            await feed.send(FRIEND, cb='t:ok:'+pay_btn.rsplit(':',1)[1])
            assert not store.history(FRIEND)[0]
            order_preview = await feed.send(FRIEND, cb=choice)
            invoice = await feed.send(FRIEND, cb=cb_matching(order_preview,'t:buy:xtr:'))
            assert invoice[-1].currency == 'XTR'
            oid = store.history(FRIEND)[0][0]['id']
            assert not store.queue(ADMIN)[0]
            # Change method before paying, then cancel the unlocked order.
            own = await feed.send(FRIEND, cb=f'pay:reset:{oid}')
            assert core.own_link(FRIEND) is None and not stack.native.calls
            assert not any(b == f't:pay:{oid}' for b in callbacks(await feed.send(FRIEND,cb=f't:view:{oid}')))
            no = await feed.send(STRANGER, cb=f't:own:{oid}')
            assert not any('QA plan' in (getattr(m, 'text', '') or '') for m in no)
            cancel = cb_matching(own, 't:cancel:')
            cancelled = await feed.send(FRIEND, cb=cancel)
            cancel_ok = cb_matching(cancelled, 't:ok:')
            await feed.send(FRIEND, cb=cancel_ok)
            assert store.order(FRIEND,oid)['state'] == 'cancelled'
            assert not stack.native.calls
            # Import an unpaid order created before checkout-only sales; only this
            # historical order can still go through audited manual reconciliation.
            store.request(FRIEND, row['id'], store.staff_catalog(ADMIN)[0][0]['version'], 'historic-unpaid')
            queue = await feed.send(ADMIN, cb='t:queue:0')
            next_id = store.queue(ADMIN)[0][0]['id']
            assert next_id != oid
            view = cb_matching(queue, 't:view:')
            panel = await feed.send(ADMIN, cb=view)
            pay = cb_matching(panel, 't:pay:')
            await feed.send(ADMIN, cb=pay)
            receipt = 'qa:synthetic-receipt-ui'
            payment = await feed.send(ADMIN, text=receipt)
            payment_ok = cb_matching(payment, 't:ok:')
            assert not stack.native.calls
            await feed.send(STRANGER, cb=payment_ok)
            assert not stack.native.calls
            await feed.send(ADMIN, cb=payment_ok)
            assert store.order(FRIEND,next_id)['state'] == 'approved'
            assert core.own_link(FRIEND)
            expiry = core.expires(FRIEND)
            calls = len(stack.native.calls)
            await feed.send(ADMIN, cb=payment_ok)
            assert core.expires(FRIEND) == expiry and len(stack.native.calls) == calls
        finally:
            await feed.close()
            core.close()
            await stack.close()
    asyncio.run(scenario())


def test_bonus_failure_does_not_undo_paid_order_and_can_retry_exactly_once(tmp_path):
    from commercial.tariffs import Tariffs

    async def scenario():
        stack = Stack(tmp_path)
        cfg = config(tmp_path)
        core = CommercialCore(cfg, stack.provider)
        try:
            register(core)
            tariffs = Tariffs(core, manual_review_enabled=True)
            plan = tariffs.create(ADMIN, 'Synthetic seven-day', 7, 1000)
            plan = tariffs.set_status(ADMIN,plan['id'],plan['version'],'published')
            order = tariffs.request(FRIEND, plan['id'], plan['version'])
            real_issue = stack.provider.issue
            attempts = 0

            async def fail_beneficiary(ref, end):
                nonlocal attempts
                attempts += 1
                if attempts == 2:
                    raise RuntimeError('synthetic beneficiary fault')
                return await real_issue(ref,end)

            stack.provider.issue = fail_beneficiary
            approved = await tariffs.approve(ADMIN,order['id'],'qa:verified-bonus-failure')
            assert approved['state'] == 'approved'
            payer_url = core.own_link(FRIEND)
            payer_expiry = core.expires(FRIEND)
            assert payer_url and core.own_link(MEMBER) is None
            growth = Growth(core)
            assert growth.payment(ADMIN,FRIEND)['state'] == 'pending'
            bonus_expiry = core.expires(MEMBER)
            assert bonus_expiry and bonus_expiry <= int(time.time()) + 7 * DAY
            core.close()
            stack.provider.issue = real_issue
            core = CommercialCore(cfg, stack.provider)
            assert await core.reconcile() == 0
            growth = Growth(core)
            assert await growth.reward(ADMIN,FRIEND) == MEMBER
            with pytest.raises(ReviewError):
                await growth.reward(ADMIN,FRIEND)
            assert core.expires(MEMBER) == bonus_expiry and core.own_link(MEMBER) != payer_url
            assert core.own_link(FRIEND) == payer_url and core.expires(FRIEND)==payer_expiry
        finally:
            core.close()
            await stack.close()
    asyncio.run(scenario())
