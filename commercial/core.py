"""Private on-disk account registry and durable subscription intents for one bot.

Commerce tables live in a sibling database. The legacy database keeps its V3
schema. A single legacy-compatible filesystem lock excludes both polling
processes. Rollback journals (not WAL) support atomic commits across ATTACH.
All network operations use the existing scoped provider, after intent commit.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

DAY = 86400
# Last complete UTC day with room for local time conversion in year 9999.
LAST_EXPIRY = 253402214399
MAX_UID = 10**16 - 1


class Pending(RuntimeError):
    """External state is not confirmed; no URL may be returned."""


class Busy(RuntimeError):
    """Another operation owns this account, or the operation was cancelled."""


def _uid(value):
    return type(value) is int and 0 < value <= MAX_UID


def _ids(raw):
    parts = raw.split(',')
    if not all(re.fullmatch(r'[1-9][0-9]{0,15}', p.strip()) for p in parts):
        raise ValueError('A list of numeric Telegram IDs is required')
    return frozenset(int(p.strip()) for p in parts)


@dataclass(frozen=True)
class CommercialSettings:
    admins: frozenset[int]
    db_path: Path
    public_registration: bool = True
    commercial_issuance: bool = True
    max_days: int = LAST_EXPIRY // DAY

    def __post_init__(self):
        if not self.admins or not all(_uid(i) for i in self.admins):
            raise ValueError('Invalid access list')
        if type(self.max_days) is not int or not 1 <= self.max_days <= LAST_EXPIRY // DAY:
            raise ValueError('Invalid date range')
        if type(self.public_registration) is not bool or type(self.commercial_issuance) is not bool:
            raise ValueError('Invalid commercial switches')
        if not str(self.db_path).strip() or str(self.db_path) == ':memory:':
            raise ValueError('Persistent family database required')
        object.__setattr__(self, 'db_path', Path(self.db_path))
        object.__setattr__(self, 'admins', frozenset(self.admins))

    @property
    def public_issuance(self):
        return self.commercial_issuance

    @classmethod
    def from_env(cls, env: Mapping[str, str]):
        path = env.get('FAMILY_DB_PATH', '').strip()
        if not path or path == ':memory:':
            raise ValueError('FAMILY_DB_PATH must be a persistent private SQLite file')
        return cls(_ids(env.get('FAMILY_ADMIN_IDS', '')),
                   Path(path))


def _file(path):
    return os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)


def _url_ok(url):
    try:
        if not isinstance(url, str) or not 1 <= len(url) <= 2048 or any(ord(c) < 33 or ord(c) > 126 for c in url):
            return False
        p = urlsplit(url)
        return bool(p.scheme == 'https' and p.hostname and p.username is None and p.password is None
                    and not p.fragment and not p.query and p.port != 0 and '\\' not in url)
    except (ValueError, UnicodeError):
        return False


class CommercialCore:
    def __init__(self, cfg, provider, clock=time.time):
        self.cfg, self.provider, self.clock = cfg, provider, clock
        self._locks = tuple(asyncio.Lock() for _ in range(64))
        self._lock_file = self.db = None
        self.family_path = cfg.db_path.expanduser().absolute()
        self.commercial_path = Path(str(self.family_path) + '.commercial.sqlite3')
        try:
            self.family_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._lock_file = os.fdopen(_file(str(self.family_path) + '.lock'), 'r+b')
            if os.name == 'nt':
                import msvcrt
                if not os.fstat(self._lock_file.fileno()).st_size:
                    self._lock_file.write(b'0'); self._lock_file.flush()
                self._lock_file.seek(0)
                msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.commercial_path.exists() and (not self.family_path.is_file() or not self.family_path.stat().st_size):
                raise ValueError('Missing paired family database; restore both files from one backup')
            for path in (self.family_path, self.commercial_path):
                fd = _file(path)
                try:
                    if os.name != 'nt':
                        os.fchmod(fd, 0o600)
                finally:
                    os.close(fd)
            self.db = sqlite3.connect(self.commercial_path, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            self.db.execute('ATTACH DATABASE ? AS legacy', (str(self.family_path),))
            self.db.execute('PRAGMA foreign_keys=ON')
            self.db.execute('PRAGMA trusted_schema=OFF')
            for schema in ('main', 'legacy'):
                if self.db.execute(f'PRAGMA {schema}.journal_mode=DELETE').fetchone()[0] != 'delete':
                    raise RuntimeError('Rollback journals required')
                self.db.execute(f'PRAGMA {schema}.synchronous=FULL')
            objects = {(row[0], row[1]) for row in self.db.execute(
                "SELECT type,name FROM legacy.sqlite_master WHERE type IN ('table','trigger','view')")}
            expected = {('table', 'family_access'), ('table', 'family_url_owners')}
            if objects and objects != expected:
                raise ValueError('Not a dedicated V3 subscription database')
            with self._transaction():
                self.db.execute("""CREATE TABLE IF NOT EXISTS legacy.family_access (
                    member INTEGER PRIMARY KEY, ref TEXT NOT NULL UNIQUE,
                    expires INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('issuing','active','revoking','revoked')),
                    url TEXT, CHECK((state='active')=(url IS NOT NULL)))""")
                self.db.execute("""CREATE TABLE IF NOT EXISTS legacy.family_url_owners (
                    digest TEXT PRIMARY KEY, ref TEXT NOT NULL)""")
                self.db.execute("""CREATE TABLE IF NOT EXISTS commercial_users (
                    uid INTEGER PRIMARY KEY, username TEXT NOT NULL, full_name TEXT NOT NULL,
                    blocked INTEGER NOT NULL DEFAULT 0 CHECK(blocked IN (0,1)), created INTEGER NOT NULL,
                    referrer INTEGER REFERENCES commercial_users(uid), family_only INTEGER NOT NULL DEFAULT 0 CHECK(family_only IN (0,1)),
                    CHECK(referrer IS NULL OR referrer<>uid))""")
                self.db.execute('CREATE INDEX IF NOT EXISTS cx_referrer ON commercial_users(referrer)')
                self.db.execute('CREATE INDEX IF NOT EXISTS cx_username ON commercial_users(username COLLATE NOCASE)')
                self.db.execute("""CREATE TABLE IF NOT EXISTS commercial_grants (
                    operation_id TEXT PRIMARY KEY, actor INTEGER NOT NULL, uid INTEGER NOT NULL REFERENCES commercial_users(uid),
                    days INTEGER NOT NULL, target INTEGER NOT NULL, ref TEXT NOT NULL, old_ref TEXT,
                    result TEXT NOT NULL CHECK(result IN ('issued','extended')),
                    state TEXT NOT NULL CHECK(state IN ('pending','done','cancelled')))""")
                self.db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS cx_pending ON commercial_grants(uid)
                                WHERE state='pending'""")
                self.db.execute("""CREATE TABLE IF NOT EXISTS admin_grant_notices(
                    operation_id TEXT PRIMARY KEY REFERENCES commercial_grants(operation_id),
                    status TEXT NOT NULL DEFAULT 'pending')""")
                self.db.execute('''CREATE TABLE IF NOT EXISTS commercial_profile_sync (
                    ref TEXT PRIMARY KEY, extra_id INTEGER NOT NULL)''')
                now = int(self.clock())
                self.db.executemany("""INSERT OR IGNORE INTO commercial_users(uid, username, full_name, created)
                                    VALUES(?,'','',?)""", ((i, now) for i in cfg.admins))
                self.db.execute("""INSERT OR IGNORE INTO commercial_users(uid, username, full_name, created)
                                SELECT member,'','',? FROM legacy.family_access""", (now,))
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.db is not None:
            self.db.close(); self.db = None
        if self._lock_file is not None:
            self._lock_file.close(); self._lock_file = None

    @contextlib.contextmanager
    def _transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def _lock(self, uid):
        return self._locks[uid % len(self._locks)]

    def user(self, uid):
        if _uid(uid):
            return self.db.execute('SELECT * FROM commercial_users WHERE uid=?', (uid,)).fetchone()
        return None

    def register(self, uid, username='', full_name='', referrer=None):
        if not _uid(uid):
            return False
        username = re.sub(r'[^a-zA-Z0-9_]', '', str(username or '').lstrip('@'))[:32]
        full_name = ' '.join(str(full_name or '').split())[:160]
        with self._transaction():
            row = self.user(uid)
            if row:
                if row['blocked']:
                    return False
                self.db.execute('UPDATE commercial_users SET username=?,full_name=? WHERE uid=?',
                                (username, full_name, uid))
                return True
            parent = self.user(referrer) if _uid(referrer) and uid != referrer else None
            self.db.execute("""INSERT INTO commercial_users(uid,username,full_name,created,referrer)
                            VALUES(?,?,?,?,?)""",
                            (uid, username, full_name, int(self.clock()), parent['uid'] if parent and not parent['blocked'] else None))
        return True

    def count_users(self):
        return self.db.execute('SELECT count(*) FROM commercial_users').fetchone()[0]

    def list_users(self, offset=0, limit=10):
        if type(offset) is not int or not 0 <= offset < 2**63 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Invalid page')
        return self.db.execute('SELECT * FROM commercial_users ORDER BY created DESC,uid ASC LIMIT ? OFFSET ?',
                               (limit, offset)).fetchall()

    def find_username(self, username):
        username = str(username or '').strip().lstrip('@')
        if not re.fullmatch(r'[a-zA-Z0-9_]{1,32}', username):
            return []
        return self.db.execute('SELECT * FROM commercial_users WHERE username=? COLLATE NOCASE ORDER BY uid LIMIT 100',
                               (username,)).fetchall()

    def referral_count(self, uid):
        if not _uid(uid):
            return 0
        return self.db.execute('SELECT count(*) FROM commercial_users WHERE referrer=?', (uid,)).fetchone()[0]

    def operation_state(self, operation_id):
        """Return only the durable admin operation outcome for internal workflow recovery."""
        if not isinstance(operation_id, str) or not re.fullmatch(r'[A-Za-z0-9._:/-]{1,160}', operation_id):
            return None
        row = self.db.execute('SELECT state FROM commercial_grants WHERE operation_id=?', (operation_id,)).fetchone()
        return row[0] if row else None

    def _access(self, uid):
        return self.db.execute('SELECT * FROM legacy.family_access WHERE member=?', (uid,)).fetchone()

    def _pending(self, uid):
        return self.db.execute("SELECT * FROM commercial_grants WHERE uid=? AND state='pending'", (uid,)).fetchone()

    def _admin(self, actor):
        if not _uid(actor) or actor not in self.cfg.admins:
            raise PermissionError('Administrator required')

    def duration_limit(self):
        return min(self.cfg.max_days, (LAST_EXPIRY - int(self.clock())) // DAY)

    def trial_enabled(self, uid):
        return self._may_issue(uid)

    def _may_issue(self, uid):
        return self.cfg.commercial_issuance

    def _known(self, uid):
        user = self.user(uid)
        if user is None:
            raise ValueError('Unknown user')
        return user

    def status(self, uid):
        user = self.user(uid)
        if user is None:
            return 'unavailable'
        if user['blocked']:
            return 'blocked'
        row = self._access(uid)
        if row is None:
            return 'none'
        if row['state'] in ('issuing', 'active') and row['expires'] <= self.clock():
            return 'expired'
        return row['state']

    def own_link(self, uid):
        if self.status(uid) == 'active':
            return self._access(uid)['url']
        return None

    def expires(self, uid):
        if not _uid(uid):
            return None
        row = self._access(uid)
        return row['expires'] if row and row['state'] in ('active', 'issuing') else None

    def _cancel(self, uid):
        self.db.execute("UPDATE commercial_grants SET state='cancelled' WHERE uid=? AND state='pending'", (uid,))

    def _set_issuing(self, uid, ref, target):
        self.db.execute("""INSERT INTO legacy.family_access VALUES(?,?,?,'issuing',NULL)
                        ON CONFLICT(member) DO UPDATE SET ref=excluded.ref,expires=excluded.expires,state='issuing',url=NULL""",
                        (uid, ref, target))

    async def _disable(self, uid, row):
        ref = row['ref']
        self.db.execute("UPDATE legacy.family_access SET state='revoking',url=NULL WHERE member=?", (uid,))
        try:
            await self.provider.revoke(ref)
        except Exception:
            raise Pending('Revocation not confirmed') from None
        self.db.execute("UPDATE legacy.family_access SET state='revoked' WHERE member=? AND ref=?", (uid, ref))

    async def _advance(self, uid):
        """Under UID lock, reconcile to the single persisted intent; never await in an SQL transaction."""
        row, op = self._access(uid), self._pending(uid)
        user = self._known(uid)
        now = int(self.clock())
        if op and (op['target'] <= now or user['blocked'] or not self._may_issue(uid) or
                   (op['operation_id'] == f'trial:v6:{uid}' and op['actor'] == uid and not self.trial_enabled(uid))):
            with self._transaction():
                self._cancel(uid)
                if row and row['state'] != 'revoked':
                    self.db.execute("UPDATE legacy.family_access SET state='revoking',url=NULL WHERE member=?", (uid,))
            op = None
            row = self._access(uid)
        if op and op['old_ref'] is not None:
            if row['ref'] != op['old_ref']:
                raise Busy('Inconsistent previous generation')
            if row['state'] != 'revoked':
                await self._disable(uid, row)
            with self._transaction():
                self._set_issuing(uid, op['ref'], op['target'])
                self.db.execute('UPDATE commercial_grants SET old_ref=NULL WHERE operation_id=?', (op['operation_id'],))
            row = self._access(uid)
        if row is None or row['state'] == 'revoked':
            return
        if (row['state'] == 'revoking' or user['blocked'] or row['expires'] <= self.clock() or
                (row['state'] == 'issuing' and not self._may_issue(uid))):
            with self._transaction():
                self._cancel(uid)
                self.db.execute("UPDATE legacy.family_access SET state='revoking',url=NULL WHERE member=?", (uid,))
            await self._disable(uid, row)
            return
        if row['state'] != 'issuing':
            return
        try:
            ref = row['ref']
            url = await self.provider.issue(ref, datetime.fromtimestamp(row['expires'], timezone.utc))
        except Exception:
            raise Pending('Issuance not confirmed') from None
        okay = _url_ok(url)
        with self._transaction():
            if okay:
                digest = hashlib.sha256(url.encode()).hexdigest()
                self.db.execute('INSERT OR IGNORE INTO legacy.family_url_owners VALUES (?,?)', (digest, ref))
                owner = self.db.execute('SELECT ref FROM legacy.family_url_owners WHERE digest=?', (digest,)).fetchone()
                okay = owner[0] == ref and row['expires'] > self.clock()
            if okay:
                self.db.execute("UPDATE legacy.family_access SET state='active',url=? WHERE member=?", (url, uid))
                # Enqueue only new, confirmed administrator grants in the same commit.
                self.db.execute("""INSERT OR IGNORE INTO admin_grant_notices(operation_id)
                    SELECT operation_id FROM commercial_grants WHERE uid=? AND state='pending'
                    AND ref=? AND target=? AND operation_id LIKE 'admin:%'""", (uid, ref, row['expires']))
                self.db.execute("UPDATE commercial_grants SET state='done' WHERE uid=? AND state='pending' AND ref=? AND target=?",
                                (uid, ref, row['expires']))
            else:
                self._cancel(uid)
                self.db.execute("UPDATE legacy.family_access SET state='revoking',url=NULL WHERE member=?", (uid,))
        if not okay:
            await self._disable(uid, row)
            raise Busy('Provider result rejected; grant cancelled')

    async def grant(self, actor, uid, days=30, operation_id=None):
        self._admin(actor)
        user = self._known(uid)
        if user['blocked'] or not self._may_issue(uid):
            raise PermissionError('Issuance unavailable for this account')
        if type(days) is not int or not 1 <= days <= self.cfg.max_days:
            raise ValueError('Duration exceeds the gateway cap')
        if operation_id is None:
            operation_id = 'grant:' + secrets.token_hex(16)
        if not isinstance(operation_id, str) or not re.fullmatch(r'[A-Za-z0-9._:/-]{1,160}', operation_id):
            raise ValueError('Invalid operation identifier')
        async with self._lock(uid):
            if self._known(uid)['blocked']:
                raise PermissionError('Blocked account')
            with self._transaction():
                op = self.db.execute('SELECT * FROM commercial_grants WHERE operation_id=?', (operation_id,)).fetchone()
                if op:
                    if (op['actor'], op['uid'], op['days']) != (actor, uid, days):
                        raise Busy('Operation identifier already used for a different request')
                    if op['state'] == 'done':
                        confirmed = self._access(uid)
                        if (not confirmed or confirmed['state'] != 'active' or confirmed['ref'] != op['ref']
                                or confirmed['expires'] < op['target'] or confirmed['expires'] <= self.clock()):
                            raise Busy('Previously applied grant is no longer active')
                        return op['result']
                    if op['state'] != 'pending':
                        raise Busy('This operation was cancelled')
                else:
                    row = self._access(uid)
                    if self._pending(uid) or (row and row['state'] in ('issuing','revoking')):
                        raise Busy('Previous operation still pending')
                    now = int(self.clock())
                    extend = bool(row and row['state'] == 'active' and row['expires'] > now)
                    old = row['ref'] if row and row['state'] == 'active' and not extend else None
                    target = (row['expires'] if extend else now) + days * DAY
                    if target > min(LAST_EXPIRY, now + self.cfg.max_days * DAY):
                        raise ValueError('Total remaining duration exceeds the gateway cap')
                    ref = row['ref'] if extend else 'u' + secrets.token_hex(12)
                    result = 'extended' if extend else 'issued'
                    self.db.execute("INSERT INTO commercial_grants VALUES(?,?,?,?,?,?,?,?,'pending')",
                                    (operation_id, actor, uid, days, target, ref, old, result))
                    if old:
                        self.db.execute("UPDATE legacy.family_access SET state='revoking',url=NULL WHERE member=?", (uid,))
                    else:
                        self._set_issuing(uid, ref, target)
            await self._advance(uid)
            finished = self.db.execute('SELECT state,result FROM commercial_grants WHERE operation_id=?', (operation_id,)).fetchone()
            if finished['state'] != 'done':
                raise Busy('Grant did not become active')
            return finished['result']

    async def _stop(self, actor, uid, block):
        self._admin(actor); self._known(uid)
        if block and uid in self.cfg.admins:
            raise PermissionError('Cannot block an administrator')
        async with self._lock(uid):
            row = self._access(uid)
            with self._transaction():
                if block:
                    self.db.execute('UPDATE commercial_users SET blocked=1 WHERE uid=?', (uid,))
                self._cancel(uid)
                if row and row['state'] != 'revoked':
                    self.db.execute("UPDATE legacy.family_access SET state='revoking',url=NULL WHERE member=?", (uid,))
            if row and row['state'] != 'revoked':
                await self._disable(uid, row)
                return 'blocked' if block else 'revoked'
            return 'blocked' if block else 'inactive'

    async def block(self, actor, uid):
        return await self._stop(actor, uid, True)

    async def revoke(self, actor, uid):
        return await self._stop(actor, uid, False)

    async def unblock(self, actor, uid):
        self._admin(actor); self._known(uid)
        async with self._lock(uid):
            if self._known(uid)['blocked']:
                if self._pending(uid) or self._requires_revoke(uid):
                    raise Busy('Revocation must finish before unblocking')
                self.db.execute('UPDATE commercial_users SET blocked=0 WHERE uid=?', (uid,))
            return 'unblocked'

    def revocation_pending(self, uid):
        """A blocked user's panel credentials might not yet be disabled."""
        user = self.user(uid)
        return bool(user and user['blocked'] and (self._pending(uid) or self._requires_revoke(uid)))

    def _requires_revoke(self, uid):
        row = self._access(uid)
        return bool(row and row['state'] in ('revoking','issuing','active'))

    async def _sync_active_profiles(self, uid):
        # Only live, individual subscriptions known to the commercial bot.
        # Gateway independently checks its private ownership ledger. No
        # operation on arbitrary/manual clients or inactive subscriptions.
        extra_id = getattr(self.provider,'ru_extra_id',None)
        if type(extra_id) is not int:
            return
        row = self._access(uid)
        if self.status(uid) != 'active' or self._pending(uid) or row is None:
            return
        if self.db.execute('SELECT 1 FROM commercial_profile_sync WHERE ref=? AND extra_id=?',
                           (row['ref'],extra_id)).fetchone():
            return
        try:
            confirmed = await self.provider.sync_profiles(row['ref'],
                datetime.fromtimestamp(row['expires'],timezone.utc),row['url'])
        except Exception:
            raise Pending('Profile synchronization not confirmed') from None
        if confirmed is not True:
            raise Pending('Profile synchronization not confirmed')
        with self._transaction():
            self.db.execute('INSERT OR REPLACE INTO commercial_profile_sync VALUES (?,?)',
                            (row['ref'],extra_id))

    async def reconcile(self):
        failures = 0
        rows = self.db.execute("""SELECT member FROM legacy.family_access WHERE state<>'revoked'
                               UNION SELECT uid FROM commercial_grants WHERE state='pending'""").fetchall()
        for (uid,) in rows:
            async with self._lock(uid):
                try:
                    await self._advance(uid)
                    await self._sync_active_profiles(uid)
                except (Pending, Busy):
                    failures += 1
        return failures
