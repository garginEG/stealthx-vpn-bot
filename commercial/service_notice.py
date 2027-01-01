"""One fixed operational advisory. No free-text, links, promotions or automatic enrollment.

A confirmation creates an immutable audience of registered nonblocked accounts. The
ordinary bot worker sends only queued advisories. A committed claim is never
retried after ambiguous transport failure/crash; explicit Telegram 429s may retry.
The local operator CLI only queues/reports; it never loads bot tokens or sends.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

INCIDENT = 'ru-service-2027-01-01'
BODY = ('STEALTHX | Технические работы\n\n'
        'Некоторые подключения через российский сервер, включая каскад, могут временно не работать. '
        'Мы проверяем соединения совместно с провайдером. Если польский профиль работает, '
        'временно используйте его. Спасибо за терпение.')
# Do not leave an old incident available as a permanent "notify all" button.
CLOSES = int(datetime(2027, 1, 2, 18, 0, tzinfo=timezone.utc).timestamp())
LIFETIME, MAX_429, PACE = 3600, 4, .10
STATES = ('pending', 'uncertain', 'accepted', 'unreachable', 'skipped', 'failed')


class NoticeError(ValueError):
    pass


@contextmanager
def tx(db):
    db.execute('BEGIN IMMEDIATE')
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def install(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS sx_service_campaigns(
            name TEXT PRIMARY KEY, created INTEGER NOT NULL, expires INTEGER NOT NULL,
            not_before INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS sx_service_deliveries(
            name TEXT NOT NULL REFERENCES sx_service_campaigns(name),
            uid INTEGER NOT NULL REFERENCES commercial_users(uid),
            state TEXT NOT NULL DEFAULT 'pending'
                CHECK(state IN ('pending','uncertain','accepted','unreachable','skipped','failed')),
            attempts INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(name,uid));
        CREATE INDEX IF NOT EXISTS sx_service_next ON sx_service_deliveries(name,state,uid);
    ''')


def _preview(db):
    digest=hashlib.sha256((INCIDENT+'\0'+BODY+'\0').encode())
    count=0
    for (uid,) in db.execute('SELECT uid FROM commercial_users WHERE blocked=0 ORDER BY uid'):
        digest.update((str(uid)+'\n').encode())
        count+=1
    return count, digest.hexdigest()


def preview(db, now):
    if now >= CLOSES:
        raise NoticeError('Срок этого сообщения закончился.')
    if db.execute('SELECT 1 FROM sx_service_campaigns WHERE name=?',(INCIDENT,)).fetchone():
        raise NoticeError('Оповещение уже поставлено в очередь. Повторно не отправляется.')
    count, proof=_preview(db)
    if not count:
        raise NoticeError('Нет получателей. Никому ничего не отправлено.')
    return count, proof


def enqueue(db, now, proof):
    with tx(db):
        count, expected=preview(db,now)
        if proof!=expected:
            raise NoticeError('Список получателей изменился. Откройте предпросмотр заново.')
        db.execute('INSERT INTO sx_service_campaigns(name,created,expires) VALUES(?,?,?)',
                   (INCIDENT,now,min(now+LIFETIME,CLOSES)))
        db.execute('''INSERT INTO sx_service_deliveries(name,uid)
                   SELECT ?,uid FROM commercial_users WHERE blocked=0''',(INCIDENT,))
    return count


def report(db):
    counts=dict.fromkeys(STATES,0)
    counts.update(db.execute('SELECT state,count(*) FROM sx_service_deliveries WHERE name=? GROUP BY state',(INCIDENT,)))
    return counts


def report_text(db):
    counts=report(db)
    return ('Сервисное оповещение · Технические работы\n'
            f'Адресатов: {sum(counts.values())}. В очереди: {counts["pending"]}.\n'
            f'Принято Telegram: {counts["accepted"]}. Недоступны: {counts["unreachable"]}. '
            f'Пропущено: {counts["skipped"]}. Не подтверждено: {counts["uncertain"]}. '
            f'Ошибок: {counts["failed"]}.')


async def deliver_one(db, bot, clock=time.time):
    """Bounded, atomic claim ahead of any network I/O; no Telegram errors/IDs in logs."""
    now=int(clock())
    row=db.execute('SELECT expires,not_before FROM sx_service_campaigns WHERE name=?',(INCIDENT,)).fetchone()
    if not row:
        return False
    if row[0]<=now:
        db.execute("UPDATE sx_service_deliveries SET state='skipped' WHERE name=? AND state='pending'",(INCIDENT,))
        return False
    if row[1]>now:
        return False
    with tx(db):
        user=db.execute("""SELECT d.uid,u.blocked FROM sx_service_deliveries d
                LEFT JOIN commercial_users u ON u.uid=d.uid
                WHERE d.name=? AND d.state='pending' ORDER BY d.uid LIMIT 1""",(INCIDENT,)).fetchone()
        if not user:
            return False
        uid, blocked=user
        if blocked!=0:
            db.execute("UPDATE sx_service_deliveries SET state='skipped' WHERE name=? AND uid=?",(INCIDENT,uid))
            return True
        db.execute("""UPDATE sx_service_deliveries SET state='uncertain',attempts=attempts+1
                      WHERE name=? AND uid=? AND state='pending'""",(INCIDENT,uid))
    try:
        await bot.send_message(uid,BODY,parse_mode=None,protect_content=True,request_timeout=15)
    except TelegramRetryAfter as e:
        # A 429 is an explicit refusal, not an ambiguous delivery. Respect the
        # server delay for the whole queue without stalling payment or update processing.
        with tx(db):
            db.execute("""UPDATE sx_service_campaigns SET not_before=max(not_before,?)
                          WHERE name=?""",(int(clock())+max(1,int(e.retry_after))+1,INCIDENT))
            db.execute("""UPDATE sx_service_deliveries SET state=CASE WHEN attempts<? THEN 'pending' ELSE 'failed' END
                          WHERE name=? AND uid=?""",(MAX_429,INCIDENT,uid))
        return False
    except TelegramForbiddenError:
        state='unreachable'
    except TelegramBadRequest:
        state='failed'
    except Exception:
        # It is unsafe to retry timeouts/network errors (message may be accepted).
        return True
    else:
        state='accepted'
    db.execute('UPDATE sx_service_deliveries SET state=? WHERE name=? AND uid=?',(state,INCIDENT,uid))
    return True


async def worker(db,bot):
    while True:
        try:
            did_work=await deliver_one(db,bot)
        except Exception:
            # No exception repr: avoid request payloads, tokens or user identifiers.
            print('STEALTHX: не удалось проверить очередь сервисных сообщений.',flush=True)
            did_work=False
        await asyncio.sleep(PACE if did_work else 5)


def cli():
    p=argparse.ArgumentParser(description='Fixed operational advisory; no Telegram requests.')
    p.add_argument('action',choices=['preview','enqueue','status'])
    p.add_argument('--db',type=Path,required=True,help='Existing commercial SQLite sidecar (not the subscriptions DB)')
    p.add_argument('--confirm',help='Exact proof printed by preview; bound to fixed text and audience')
    a=p.parse_args()
    # Only open an existing file; the running release must already have installed its schema.
    mode='rw' if a.action=='enqueue' else 'ro'
    db=sqlite3.connect(a.db.resolve().as_uri()+'?mode='+mode,uri=True,isolation_level=None)
    try:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA foreign_keys=ON')
        if a.action=='status':
            print(report_text(db))
        elif a.action=='preview':
            count,proof=preview(db,int(time.time()))
            print(BODY+'\n\nПолучателей: '+str(count)+'\nПодтверждение: '+proof)
        else:
            print('Поставлено в очередь:',enqueue(db,int(time.time()),a.confirm))
    except NoticeError as e:
        p.exit(2,str(e)+'\n')
    except sqlite3.Error:
        p.exit(2,'Очередь недоступна. Проверьте релиз, файл и права.\n')
    finally:
        db.close()


if __name__=='__main__':
    cli()
