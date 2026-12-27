"""Private STEALTHX family pilot. Start explicitly with python -m family.bot.

This entry point never imports the commercial bot, its configuration, or .env.
Provider calls are idempotent on a stable, opaque grant reference.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Protocol
from urllib.parse import urlsplit

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message


class Provider(Protocol):
    async def issue(self, user_ref: str, expires_at: datetime) -> str: ...
    async def revoke(self, user_ref: str) -> None: ...
    async def close(self) -> None: ...


def _ids(raw: str) -> frozenset[int]:
    parts = raw.split(',')
    if not parts or any(not re.fullmatch(r'[1-9][0-9]{0,15}', p.strip()) for p in parts):
        raise ValueError('Specify a nonempty comma-separated list of positive Telegram IDs')
    return frozenset(int(p.strip()) for p in parts)


@dataclass(frozen=True)
class Settings:
    admins: frozenset[int]
    allowed: frozenset[int]
    db_path: Path

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> 'Settings':
        path = env.get('FAMILY_DB_PATH', '').strip()
        if not path or path == ':memory:':
            raise ValueError('FAMILY_DB_PATH must be a persistent private SQLite file')
        return cls(_ids(env.get('FAMILY_ADMIN_IDS', '')), _ids(env.get('FAMILY_ALLOWED_IDS', '')), Path(path))


class Pending(RuntimeError):
    """The provider has not confirmed the exact requested state. Do not claim success."""


class Busy(RuntimeError):
    """A different operation already holds the durable intent for this account."""


class Access:
    """Single event loop, one owner process per DB. SQLITE commits precede external effects."""

    def __init__(self, cfg: Settings, provider: Provider, clock=time.time):
        self.cfg, self.provider, self.clock = cfg, provider, clock
        self._locks: dict[int, asyncio.Lock] = {}
        path = cfg.db_path.expanduser().absolute()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock_file = None
        self.db = None
        try:
            # Keep two polling processes from racing an in-flight provider call.
            lock_path = Path(str(path) + '.lock')
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            self._lock_file = os.fdopen(fd, 'r+b')
            if os.name == 'nt':
                import msvcrt
                if not lock_path.stat().st_size:
                    self._lock_file.write(b'0'); self._lock_file.flush()
                self._lock_file.seek(0)
                msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            try:
                if os.name != 'nt':
                    os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            self.db = sqlite3.connect(path, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            self.db.execute('PRAGMA synchronous=FULL')
            tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables - {'family_access', 'family_url_owners'}:
                raise ValueError('FAMILY_DB_PATH must be dedicated to the family pilot')
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS family_access (
                    member INTEGER PRIMARY KEY, ref TEXT NOT NULL UNIQUE,
                    expires INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('issuing','active','revoking','revoked')),
                    url TEXT, CHECK((state='active')=(url IS NOT NULL))
                );
                CREATE TABLE IF NOT EXISTS family_url_owners (
                    digest TEXT PRIMARY KEY, ref TEXT NOT NULL
                );
            ''')
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.db is not None:
            self.db.close(); self.db = None
        if self._lock_file is not None:
            self._lock_file.close(); self._lock_file = None

    def _row(self, uid):
        return self.db.execute('SELECT * FROM family_access WHERE member=?', (uid,)).fetchone()

    def status(self, uid):
        if uid not in self.cfg.allowed:
            return 'unavailable'
        row = self._row(uid)
        if row is None:
            return 'none'
        if row['state'] in ('active', 'issuing') and row['expires'] <= self.clock():
            return 'expired'
        return row['state']

    def own_link(self, uid):
        if self.status(uid) != 'active':
            return None
        return self._row(uid)['url']

    def _lock(self, uid):
        return self._locks.setdefault(uid, asyncio.Lock())

    async def _finish_grant(self, uid, row):
        try:
            ref = row['ref']
            url = await self.provider.issue(ref, datetime.fromtimestamp(row['expires'], timezone.utc))
            if not isinstance(url, str) or not 1 <= len(url) <= 2048 or any(ord(c) < 33 or ord(c) == 127 for c in url):
                raise ValueError
            parsed = urlsplit(url)
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.fragment:
                raise ValueError
            digest = hashlib.sha256(url.encode()).hexdigest()
            self.db.execute('BEGIN IMMEDIATE')
            try:
                self.db.execute('INSERT OR IGNORE INTO family_url_owners VALUES (?,?)', (digest, ref))
                if self.db.execute('SELECT ref FROM family_url_owners WHERE digest=?', (digest,)).fetchone()[0] != ref:
                    raise ValueError
                self.db.execute("UPDATE family_access SET state='active', url=? WHERE member=? AND ref=? AND state='issuing'", (url, uid, ref))
                self.db.execute('COMMIT')
            except BaseException:
                self.db.execute('ROLLBACK')
                raise
        except Exception:
            raise Pending('Issuance not confirmed') from None
        if row['expires'] <= self.clock():
            await self._finish_revoke(uid, ref)
            raise Busy('Grant expired during issuance')

    async def _finish_revoke(self, uid, ref):
        self.db.execute("UPDATE family_access SET state='revoking',url=NULL WHERE member=? AND ref=?", (uid, ref))
        try:
            # Contract: returns only after all profile credentials are disabled/absent.
            await self.provider.revoke(ref)
        except Exception:
            raise Pending('Revocation not confirmed') from None
        self.db.execute("UPDATE family_access SET state='revoked' WHERE member=? AND ref=? AND state='revoking'", (uid, ref))

    async def grant(self, actor, uid, days=30):
        if actor not in self.cfg.admins or uid not in self.cfg.allowed:
            raise PermissionError
        if type(days) is not int or not 1 <= days <= 365:
            raise ValueError('Invalid duration')
        async with self._lock(uid):
            row = self._row(uid)
            if row is not None and row['state'] == 'revoking':
                raise Busy('Revocation pending')
            if row is not None and row['state'] in ('active', 'issuing') and row['expires'] <= self.clock():
                await self._finish_revoke(uid, row['ref'])
                row = self._row(uid)
            if row is not None and row['state'] == 'active':
                return 'existing'
            if row is None or row['state'] == 'revoked':
                self.db.execute('''INSERT INTO family_access (member, ref, expires, state) VALUES (?, ?, ?, 'issuing')
                    ON CONFLICT(member) DO UPDATE SET ref=excluded.ref,expires=excluded.expires,state='issuing',url=NULL''',
                    (uid, 'u' + secrets.token_hex(12), int(self.clock()) + days * 86400))
                row = self._row(uid)
            await self._finish_grant(uid, row)
            return 'issued'

    async def revoke(self, actor, uid):
        if actor not in self.cfg.admins:
            raise PermissionError
        async with self._lock(uid):
            row = self._row(uid)
            if row is None or row['state'] == 'revoked':
                return 'inactive'
            await self._finish_revoke(uid, row['ref'])
            return 'revoked'

    async def reconcile(self):
        failures = 0
        rows = list(self.db.execute("SELECT member FROM family_access WHERE state!='revoked'"))
        for (uid,) in rows:
            async with self._lock(uid):
                row = self._row(uid)
                if row is None or row['state'] == 'revoked':
                    continue
                try:
                    if row['state'] == 'revoking' or uid not in self.cfg.allowed or row['expires'] <= self.clock():
                        await self._finish_revoke(uid, row['ref'])
                    elif row['state'] == 'issuing':
                        await self._finish_grant(uid, row)
                except (Busy, Pending):
                    failures += 1
        return failures


STATUS = {'unavailable': 'Закрытый семейный доступ.', 'none': 'Доступ ещё не выдан.',
          'issuing': 'Готовим подписку.', 'active': 'Подписка активна.', 'expired': 'Срок подписки закончился.',
          'revoking': 'Отключение в процессе.', 'revoked': 'Доступ отключён.'}
QUIET = {'protect_content': True, 'link_preview_options': LinkPreviewOptions(is_disabled=True)}


def _kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=s, callback_data=c) for s,c in row] for row in rows])


def dispatcher(access: Access) -> Dispatcher:
    router = Router()

    def private(m, uid):
        return isinstance(m, Message) and m.chat.type == ChatType.PRIVATE and m.chat.id == uid

    def menu(uid):
        rows = []
        if uid in access.cfg.allowed:
            rows += [[('Моя подписка', 'family:own')], [('Как подключиться', 'family:help')]]
        if uid in access.cfg.admins:
            rows += [[('Участники', 'family:members')]]
        return _kb(rows) if rows else None

    async def home(m, uid):
        await m.answer('STEALTHX\n' + STATUS[access.status(uid)], reply_markup=menu(uid), **QUIET)

    async def members(m, uid, page=0):
        if uid not in access.cfg.admins:
            return
        ids = sorted(access.cfg.allowed)
        page = min(max(page, 0), max(0, (len(ids)-1)//8))
        rows = []
        for member in ids[8*page:8*(page+1)]:
            state = access.status(member)
            rows.append([(f'{member} · {STATUS[state].rstrip(".")}', f'family:member:{member}')])
        moves = []
        if page:
            moves.append(('Назад', f'family:list:{page-1}'))
        if (page+1)*8 < len(ids):
            moves.append(('Дальше', f'family:list:{page+1}'))
        if moves: rows.append(moves)
        await m.answer('Семья · Участники', reply_markup=_kb(rows) if rows else None, **QUIET)

    async def operate(m, uid, cmd, member, days=30):
        try:
            if cmd == 'grant':
                state = await access.grant(uid, member, days)
                text = 'Доступ уже активен.' if state == 'existing' else 'Доступ выдан. Ссылка доступна участнику в «Моя подписка».'
            else:
                state = await access.revoke(uid, member)
                text = 'Активного доступа нет.' if state == 'inactive' else 'Доступ отключён.'
        except PermissionError:
            text = 'Действие недоступно.'
        except (ValueError, Busy):
            text = 'Действие недоступно сейчас. Проверь статус участника.'
        except Pending:
            text = 'Панель не подтвердила операцию. Бот повторит проверку.'
        await m.answer(text, **QUIET)

    @router.message(Command('id'))
    async def own_id(m: Message):
        if m.from_user and private(m, m.from_user.id):
            await m.answer(str(m.from_user.id), **QUIET)

    @router.message(CommandStart())
    @router.message(Command('status'))
    async def start(m: Message):
        if m.from_user and private(m, m.from_user.id):
            await home(m, m.from_user.id)

    @router.message(Command('grant', 'revoke', 'members'))
    async def command(m: Message):
        if not m.from_user or not private(m, m.from_user.id) or m.from_user.id not in access.cfg.admins:
            return
        uid = m.from_user.id
        fields = (m.text or '').split()
        op = fields[0].split('@')[0][1:]
        if op == 'members':
            await members(m, uid); return
        if len(fields) not in ((2, 3) if op == 'grant' else (2,)) or not re.fullmatch(r'[1-9][0-9]{0,15}', fields[1]) or (len(fields) == 3 and not re.fullmatch(r'[1-9][0-9]{0,2}', fields[2])):
            await m.answer('/grant ID [дни] · /revoke ID', **QUIET); return
        await operate(m, uid, op, int(fields[1]), int(fields[2]) if len(fields)==3 else 30)

    @router.callback_query(F.data.startswith('family:'))
    async def callback(q: CallbackQuery):
        m, uid, data = q.message, q.from_user.id, q.data or ''
        if not private(m, uid):
            await q.answer(); return
        if uid not in access.cfg.allowed and uid not in access.cfg.admins:
            await q.answer('Доступ закрыт.'); return
        await q.answer()
        if data == 'family:own' and uid in access.cfg.allowed:
            url = access.own_link(uid)
            if url is None:
                await m.answer(STATUS[access.status(uid)], **QUIET)
            else:
                await m.answer('Ваша подписка\n\n' + url + '\n\nНе пересылайте эту ссылку.', **QUIET)
        elif data == 'family:help' and uid in access.cfg.allowed:
            await m.answer('Откройте «Моя подписка», скопируйте ссылку и добавьте её как подписку в VPN-клиент. Затем обновите профили и выберите нужное подключение.', **QUIET)
        elif uid in access.cfg.admins:
            if data == 'family:members':
                await members(m, uid); return
            match = re.fullmatch(r'family:(member|list|grant|revoke):([0-9]{1,16})', data)
            if not match: return
            op, n = match.group(1), int(match.group(2))
            if op == 'list':
                await members(m, uid, n)
            elif op == 'member' and n in access.cfg.allowed:
                st = access.status(n)
                # Only expose actions appropriate for the current state.
                items = [[('Выдать на 30 дней', f'family:grant:{n}')]] if st in ('none','revoked','expired') else [[('Отключить', f'family:revoke:{n}')]]
                await m.answer(f'Участник {n}\n{STATUS[st]}', reply_markup=_kb(items), **QUIET)
            elif op in ('revoke','grant') and n in access.cfg.allowed:
                await operate(m, uid, op, n)

    # Do not let aiogram's default error logger print provider exceptions, request URLs,
    # update contents or a Telegram method carrying a private subscription URL.
    @router.error()
    async def sanitized_failure(_event):
        logging.getLogger('family.bot').warning('Private bot update failed; details withheld')
        return True

    dp = Dispatcher(disable_fsm=True)
    dp.include_router(router)
    return dp


async def main():
    if os.environ.get('FAMILY_LIVE') != '1':
        raise RuntimeError('Live polling disabled: set FAMILY_LIVE=1 explicitly')
    cfg = Settings.from_env(os.environ)
    token = os.environ.get('FAMILY_BOT_TOKEN', '').strip()
    if not token:
        raise ValueError('FAMILY_BOT_TOKEN is required')
    from family.runtime import build_provider
    bot = Bot(token)
    provider = None
    access = None
    sweep_task = None
    try:
        provider = build_provider()
        access = Access(cfg, provider)
        async def sweep():
            while True:
                await asyncio.sleep(60)
                await access.reconcile()
        await access.reconcile()
        sweep_task = asyncio.create_task(sweep())
        await dispatcher(access).start_polling(bot, allowed_updates=['message', 'callback_query'], close_bot_session=False, handle_as_tasks=False)
    finally:
        if sweep_task:
            sweep_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweep_task
        if access: access.close()
        try:
            if provider: await provider.close()
        finally:
            await bot.session.close()


def cli():
    # This is an isolated bot process. Third-party transport and polling loggers can
    # include full URLs, bearer credentials or whole Telegram updates in exceptions.
    # The CLI therefore emits only fixed diagnostics, not library logs/tracebacks.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        raise SystemExit('STEALTHX: запуск или работа остановлены. Проверьте конфигурацию, права на БД и доступность панелей/Telegram. Подробности скрыты.') from None
    finally:
        logging.disable(previous)


if __name__ == '__main__':
    cli()
