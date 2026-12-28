import asyncio

from commercial.core import CommercialCore, CommercialSettings, DAY
from commercial.tariffs import Tariffs
from test_commercial_end_to_end import Stack, ADMIN, FRIEND, Feed, callbacks


def test_legacy_orders_and_long_renewal(tmp_path):
    async def run():
        stack = Stack(tmp_path, cap=None)
        cfg = CommercialSettings.from_env(dict(FAMILY_DB_PATH=str(tmp_path/'db'),
            FAMILY_ADMIN_IDS=str(ADMIN), COMMERCIAL_MAX_DAYS='90'))
        core = CommercialCore(cfg,stack.provider)
        try:
            core.register(FRIEND)
            db = core.db
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tariffs(
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    days INTEGER NOT NULL CHECK(days BETWEEN 1 AND 90),
                    price_minor INTEGER, sort_order INTEGER, status TEXT,
                    version INTEGER, actor INTEGER, created INTEGER, updated INTEGER);
                INSERT INTO tariffs VALUES(7,'Old',30,100,0,'published',1,1,1,1);
                CREATE TABLE prior_orders(plan INTEGER REFERENCES tariffs(id));
                INSERT INTO prior_orders VALUES(7);
            """)
            t = Tariffs(core)
            assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
            assert db.execute('SELECT days FROM prior_orders JOIN tariffs ON plan=id').fetchone()[0]==30
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
            plan = t.create(ADMIN,'20 лет',7305,10000)
            plan = t.set_status(ADMIN,plan['id'],plan['version'],'published')
            t.promos.create(ADMIN,'LONG',100)
            order = t.request(FRIEND,plan['id'],plan['version'],promo_code='LONG')
            await t.approve_free(ADMIN,order['id'])
            original = core.expires(FRIEND)
            assert original >= int(core.clock()) + 7305*DAY - 60
            link = core.own_link(FRIEND)
            assert link
            feed = Feed(core)
            try:
                menu = await feed.send(ADMIN,cb=f'a:g:{FRIEND}')
                assert f'a:days:{FRIEND}:7305' in callbacks(menu)
                await feed.send(ADMIN,cb=f'a:custom:{FRIEND}')
                preview = await feed.send(ADMIN,text='12000')
                yes = next(x for x in callbacks(preview) if x.startswith('a:yes:'))
                await feed.send(ADMIN,cb=yes)
                assert core.expires(FRIEND)==original+12000*DAY
                assert core.own_link(FRIEND)==link
            finally:
                await feed.close()
        finally:
            core.close()
            await stack.close()
    asyncio.run(run())
