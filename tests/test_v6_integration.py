"""Network-free integration of V6 menus in the actual polling dispatcher."""
import asyncio

from commercial.core import CommercialCore
from test_commercial_end_to_end import ADMIN, FRIEND, Feed, Stack, callbacks, settings
from test_commercial_tariffs import rig


def test_v6_menus_authorization_and_no_provider_call(tmp_path):
    async def scenario():
        stack = Stack(tmp_path)
        core = CommercialCore(settings(tmp_path, enroll=True), stack.provider)
        feed = Feed(core)
        try:
            out = await feed.send(FRIEND, text='/start')
            assert {'ce:profile', 'gw:home', 'x:prefs', 't:customer'} <= set(callbacks(out))
            admin_only = ('x:admin', 'gw:admin', 'ce:admin:trial:queue:0', 'p:list:0')
            for cb in admin_only:
                out = await feed.send(FRIEND, cb=cb)
                assert not set(admin_only) & set(callbacks(out))
            assert not stack.native.calls
            for cb in ('ce:profile', 'gw:home', 'x:prefs'):
                out = await feed.send(FRIEND, cb=cb)
                assert callbacks(out), cb
                # The fallback menu has all three root extras buttons, a feature view should not.
                assert not {'ce:profile','gw:home','x:prefs'} <= set(callbacks(out)), cb
            await feed.send(ADMIN, text='/start')
            out = await feed.send(ADMIN, cb='a:home')
            assert {'x:admin', 'gw:admin', 'ce:admin:trial:queue:0', 't:admin'} <= set(callbacks(out))
            for cb in admin_only:
                out = await feed.send(ADMIN, cb=cb)
                assert callbacks(out), cb
                assert not {'ce:profile','gw:home','x:prefs'} <= set(callbacks(out)), cb
            # New account screens/settings do not enable issuance or access providers.
            assert core.own_link(FRIEND) is None and not stack.native.calls
            assert not await feed.send(FRIEND, cb='ce:profile', group=True)
        finally:
            await feed.close()
            core.close()
            await stack.close()
    asyncio.run(scenario())


def test_referral_validates_positively_priced_order_independently(rig):
    """A corrupted zero-price receipt row is not a referral-qualifying purchase."""
    from commercial.tariffs import Tariffs
    from commercial.growth import ReviewError
    from test_commercial_tariffs import publish
    import pytest
    core, _, clock = rig
    t = Tariffs(core, manual_review_enabled=True)
    plan = publish(t, days=4)
    t.promos.create(1, 'BONUS100', 100, 1, 0)
    order = t.request(4, plan['id'], plan['version'], promo_code='BONUS100')
    rid = order['id']
    asyncio.run(t.approve_free(1, rid))
    digest = t.growth.receipt_digest('synthetic-corrupted-reference')
    t.db.execute('UPDATE tariff_orders SET receipt_digest=? WHERE id=?', (digest, rid))
    with pytest.raises(ReviewError):
        t.growth.verify_payment(1, 4, digest, order_id=rid)
    assert t.growth.payment(1, 4) is None
