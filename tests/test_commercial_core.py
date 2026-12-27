import asyncio
import hashlib
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from commercial.core import Busy, CommercialCore, CommercialSettings, DAY, Pending


class FakeProvider:
    def __init__(self):
        self.issued = []
        self.revoked = []
        self.fail_issue = self.fail_revoke = False
        self.special = None

    async def issue(self, ref, end):
        self.issued.append((ref, int(end.timestamp())))
        if self.fail_issue:
            raise OSError('secret exception text')
        return self.special or ('https://example.test/sub/' + ref)

    async def revoke(self, ref):
        self.revoked.append(ref)
        if self.fail_revoke:
            raise OSError('secret exception text')


class CoreTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name, 'legacy.sqlite3')
        self.p, self.now = FakeProvider(), 1700000000
        self.cfg = CommercialSettings(frozenset([1]), frozenset([1, 2]), self.path)
        self.core = None

    def open(self, **kw):
        if self.core:
            self.core.close()
        self.core = CommercialCore(replace(self.cfg, **kw), self.p, lambda: self.now)
        return self.core

    def tearDown(self):
        if self.core:
            self.core.close()
        self.tmp.cleanup()

    def legacy(self, uid=2):
        with sqlite3.connect(self.path) as d:
            d.executescript("""CREATE TABLE family_access (
                member INTEGER PRIMARY KEY, ref TEXT NOT NULL UNIQUE,
                expires INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('issuing','active','revoking','revoked')),
                url TEXT, CHECK((state='active')=(url IS NOT NULL)));
                CREATE TABLE family_url_owners (digest TEXT PRIMARY KEY, ref TEXT NOT NULL);""")
            url = 'https://example.test/sub/old'
            d.execute("INSERT INTO family_access VALUES(?, 'old', ?, 'active', ?)", (uid, self.now+DAY, url))
            d.execute('INSERT INTO family_url_owners VALUES(?,?)', (hashlib.sha256(url.encode()).hexdigest(), 'old'))

    def test_strict_settings_and_defaults(self):
        e = dict(FAMILY_DB_PATH=str(self.path), FAMILY_ADMIN_IDS='1', FAMILY_ALLOWED_IDS='1,2')
        s = CommercialSettings.from_env(e)
        self.assertFalse(s.public_registration or s.commercial_issuance)
        for k, v in [('COMMERCIAL_PUBLIC_REGISTRATION','yes'), ('COMMERCIAL_MAX_DAYS','1000'), ('FAMILY_ALLOWED_IDS','0')]:
            with self.assertRaises(ValueError):
                CommercialSettings.from_env({**e, k:v})

    async def test_preserves_v3_schema_records_and_existing_link(self):
        self.legacy()
        before = sqlite3.connect(self.path)
        records = before.execute('SELECT * FROM family_access').fetchall()
        owners = before.execute('SELECT * FROM family_url_owners').fetchall()
        schema = before.execute('SELECT type,name,sql FROM sqlite_master ORDER BY name').fetchall()
        before.close()
        c = self.open()
        self.assertEqual(c.own_link(2), records[0][4])
        self.assertEqual(await c.reconcile(), 0)
        self.assertFalse(self.p.issued or self.p.revoked)
        with sqlite3.connect(self.path) as after:
            self.assertEqual(after.execute('SELECT * FROM family_access').fetchall(), records)
            self.assertEqual(after.execute('SELECT * FROM family_url_owners').fetchall(), owners)
            self.assertEqual(after.execute('SELECT type,name,sql FROM sqlite_master ORDER BY name').fetchall(), schema)
        self.assertEqual(await c.grant(1,2,1,'legacy:upgrade'), 'extended')
        self.assertEqual(self.p.issued, [('old', self.now+2*DAY)])
        self.assertEqual(c.own_link(2), records[0][4])

    async def test_removed_legacy_member_never_gets_link(self):
        self.legacy(9)
        c = self.open()
        self.assertFalse(c.register(9))
        self.assertIsNone(c.own_link(9))
        self.assertEqual(await c.reconcile(), 0)
        self.assertEqual(self.p.revoked, ['old'])

    def test_lock_excludes_another_worker(self):
        self.open()
        with self.assertRaises(OSError):
            CommercialCore(self.cfg, self.p)

    async def test_defaults_no_public_access_separate_switches(self):
        c = self.open()
        self.assertFalse(c.register(3))
        self.assertEqual(c.status(3), 'unavailable')
        c = self.open(public_registration=True)
        self.assertTrue(c.register(3, 'U3', 'User Three', 2))
        self.assertIsNone(c.own_link(3))
        with self.assertRaises(PermissionError):
            await c.grant(1, 3, 10)
        self.assertFalse(self.p.issued)
        c = self.open(commercial_issuance=True)
        self.assertTrue(c.register(3, 'U3', 'User Three'))
        self.assertFalse(c.register(4))
        self.assertEqual(await c.grant(1,3,7,'manual:1'), 'issued')
        self.assertIsNotNone(c.own_link(3))
        self.assertEqual(c.expires(3), self.now+7*DAY)
        c = self.open()
        self.assertEqual(await c.reconcile(), 0)
        self.assertIsNotNone(c.own_link(3))

    def test_referrer_is_unique_fixed_and_listing_minimal(self):
        c=self.open(public_registration=True)
        self.assertTrue(c.register(3,'@Name3','A\nPerson',2))
        self.assertTrue(c.register(3,'NameNew','Changed',1))
        self.assertTrue(c.register(4,'Other','',4))
        self.assertTrue(c.register(5,referrer=10))
        self.assertEqual(c.user(3)['referrer'],2)
        self.assertIsNone(c.user(4)['referrer'])
        self.assertIsNone(c.user(5)['referrer'])
        self.assertEqual(c.referral_count(2),1)
        self.assertEqual(c.find_username('nAmEnEw')[0]['uid'],3)
        self.assertEqual(c.count_users(),5)
        self.assertEqual(len(c.list_users(2,2)),2)
        self.assertNotIn('url', c.user(3).keys())
        self.assertFalse(c.register(True))
        self.assertFalse(c.register(2**90))
        self.assertEqual(c.referral_count(None),0)

    async def test_stable_target_and_replay_across_restart(self):
        c=self.open()
        self.p.fail_issue=True
        with self.assertRaisesRegex(Pending,'Issuance not confirmed'):
            await c.grant(1,2,14,'migration:9')
        ref,end=self.p.issued[-1]
        self.assertEqual(end,self.now+14*DAY)
        self.assertEqual(c.operation_state('migration:9'), 'pending')
        self.assertIsNone(c.operation_state('migration:7'))
        self.assertIsNone(c.own_link(2))
        with self.assertRaises(Busy):
            await c.grant(1,2,7,'admin:other')
        self.now+=DAY
        self.p.fail_issue=False
        c=self.open()
        self.assertEqual(await c.reconcile(),0)
        self.assertEqual(self.p.issued[-1], (ref,end))
        self.assertEqual(c.operation_state('migration:9'), 'done')
        self.assertEqual(await c.grant(1,2,14,'migration:9'),'issued')
        self.assertEqual(len(self.p.issued),2)
        self.assertEqual(await c.grant(1,2,7,'admin:extend'),'extended')
        self.assertEqual(self.p.issued[-1],(ref,end+7*DAY))
        self.assertEqual(await c.grant(1,2,7,'admin:extend'),'extended')
        with self.assertRaises(Busy):
            await c.grant(1,2,8,'admin:extend')
        self.assertEqual(len(self.p.issued),3)

    async def test_concurrent_clicks_only_one_call(self):
        c=self.open()
        result=await asyncio.gather(c.grant(1,2,7,'action:123'),c.grant(1,2,7,'action:123'))
        self.assertEqual(result,['issued','issued'])
        self.assertEqual(len(self.p.issued),1)

    async def test_caps_and_authorization_fail_before_calls(self):
        c=self.open()
        with self.assertRaises(PermissionError):
            await c.grant(2,2,2,'op:1')
        with self.assertRaises(PermissionError):
            await c.block(1,1)
        for n in (False,0,-1,91):
            with self.assertRaises(ValueError):
                await c.grant(1,2,n)
        await c.grant(1,2,80,'grant:1')
        with self.assertRaises(ValueError):
            await c.grant(1,2,11,'grant:2')
        self.assertEqual(len(self.p.issued),1)
        self.assertEqual(c.expires(2),self.now+80*DAY)

    async def test_block_pending_revoke_then_unblock_never_restores_url(self):
        c=self.open()
        await c.grant(1,2,30,'order:1')
        first=c.own_link(2)
        self.p.fail_revoke=True
        with self.assertRaises(Pending):
            await c.block(1,2)
        self.assertEqual(c.status(2),'blocked')
        self.assertTrue(c.revocation_pending(2))
        self.assertIsNone(c.own_link(2))
        self.assertFalse(c.register(2))
        with self.assertRaises(Busy):
            await c.unblock(1,2)
        with self.assertRaises(PermissionError):
            await c.grant(1,2,1,'order:2')
        c=self.open()
        self.assertEqual(await c.reconcile(),1)
        self.p.fail_revoke=False
        self.assertEqual(await c.reconcile(),0)
        self.assertFalse(c.revocation_pending(2))
        self.assertEqual(await c.unblock(1,2),'unblocked')
        self.assertIsNone(c.own_link(2))
        with self.assertRaises(Busy):
            await c.grant(1,2,30,'order:1')
        await c.grant(1,2,1,'order:2')
        self.assertNotEqual(c.own_link(2),first)

    async def test_expired_operation_never_reissues_and_replacement_rotates(self):
        c=self.open()
        await c.grant(1,2,1,'a')
        first_ref=self.p.issued[0][0]
        self.now+=DAY+1
        self.assertEqual(c.status(2),'expired')
        self.p.fail_revoke=True
        with self.assertRaises(Pending):
            await c.grant(1,2,1,'b')
        target=self.now+DAY
        self.p.fail_revoke=False
        self.now+=60
        c=self.open()
        await c.reconcile()
        self.assertEqual(c.expires(2),target)
        self.assertNotEqual(self.p.issued[-1][0],first_ref)
        self.assertEqual(self.p.revoked[-1],first_ref)
        await c.revoke(1,2)
        self.p.fail_issue=True
        with self.assertRaises(Pending):
            await c.grant(1,2,1,'c')
        calls=len(self.p.issued)
        self.now+=DAY
        self.p.fail_issue=False
        await c.reconcile()
        self.assertEqual(len(self.p.issued),calls)
        self.assertEqual(c.status(2),'revoked')

    async def test_invalid_or_shared_url_never_becomes_second_users_link(self):
        c=self.open()
        self.p.special='https://sub.example.test/constant'
        await c.grant(1,2,1,'valid')
        with self.assertRaises(Busy):
            await c.grant(1,1,1,'duplicate')
        self.assertFalse(c.own_link(1))
        self.assertEqual(c.operation_state('duplicate'), 'cancelled')
        self.assertEqual(c.own_link(2),self.p.special)
        for i,bad in enumerate(['http://example.test/a','https://user:pass@example.test/a','not a URL']):
            self.p.special=bad
            with self.assertRaises(Busy):
                await c.grant(1,1,1,'malformed:'+str(i))
            self.assertIsNone(c.own_link(1))

    async def test_block_cancels_pending_and_disabling_public_issuance_fails_closed(self):
        c=self.open(public_registration=True,commercial_issuance=True)
        for uid in (3,4):
            c.register(uid)
            self.p.fail_issue=True
            with self.assertRaises(Pending):
                await c.grant(1,uid,1,'req:'+str(uid))
        await c.block(1,3)
        self.p.fail_issue=False
        c=self.open()
        self.assertEqual(await c.reconcile(),0)
        self.assertEqual(c.status(3),'blocked')
        self.assertEqual(c.status(4),'revoked')
        self.assertEqual(len(self.p.issued),2)
        self.assertEqual(len(self.p.revoked),2)


if __name__ == '__main__':
    unittest.main()
