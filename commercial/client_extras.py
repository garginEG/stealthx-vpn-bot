"""Private account preferences, consent-based reminders and one-time trials.

No payments, device quotas, provisioning secrets or imports from the old database.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from commercial.admin import keyboard, show
from commercial.client import _subscription_text
from commercial.core import Busy, DAY, Pending


class AccountError(ValueError):
    """Fixed safe UI message, never raw provider data."""


class TrialSettings(StatesGroup):
    days = State()
    confirmation = State()


_PROFILE = ('В кабинет', 'ce:profile')
_MENU = ('В меню', 'c:home')
_ADMIN = ('В управление', 'a:home')
_QUEUE = ('К заявкам', 'ce:admin:trial:queue:0')
_MODES = {0: 'Выключены', 1: 'За сутки и после истечения', 3: 'За 3 дня, за сутки и после истечения'}
_TRIAL = {'pending': 'На рассмотрении', 'issuing': 'Выдача ожидает подтверждения',
          'granted': 'Пробный доступ выдан', 'rejected': 'Администратор отклонил заявку',
          'closed': 'Закрыта без выдачи'}
_PAGE = 6


def _utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime('%d.%m.%Y %H:%M UTC')


def _op(uid):
    return f'trial:v6:{uid}'


class ClientExtras:
    def __init__(self, core):
        self.core, self.db = core, core.db
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS v6_client_reminders(
                uid INTEGER PRIMARY KEY REFERENCES commercial_users(uid),
                mode INTEGER NOT NULL CHECK(mode IN (0,1,3)));
            CREATE TABLE IF NOT EXISTS v6_reminder_attempts(
                uid INTEGER NOT NULL REFERENCES commercial_users(uid), expires INTEGER NOT NULL,
                stage INTEGER NOT NULL CHECK(stage IN (1,3)), attempted INTEGER NOT NULL,
                PRIMARY KEY(uid,expires,stage));
            CREATE TABLE IF NOT EXISTS v6_expiry_notices(
                uid INTEGER NOT NULL REFERENCES commercial_users(uid), expires INTEGER NOT NULL,
                attempted INTEGER NOT NULL DEFAULT 0 CHECK(attempted IN (0,1)), PRIMARY KEY(uid,expires));
            CREATE TABLE IF NOT EXISTS v6_trial_settings(
                id INTEGER PRIMARY KEY CHECK(id=1), days INTEGER NOT NULL CHECK(days BETWEEN 1 AND 366),
                version INTEGER NOT NULL CHECK(version>0));
            INSERT OR IGNORE INTO v6_trial_settings(id,days,version) VALUES(1,3,1);
            CREATE TABLE IF NOT EXISTS v6_trial_requests(
                uid INTEGER PRIMARY KEY REFERENCES commercial_users(uid), days INTEGER NOT NULL CHECK(days>0),
                created INTEGER NOT NULL, reviewer INTEGER REFERENCES commercial_users(uid), reviewed INTEGER,
                status TEXT NOT NULL CHECK(status IN ('pending','issuing','granted','rejected','closed')));
            CREATE INDEX IF NOT EXISTS v6_trial_queue ON v6_trial_requests(status,created,uid);
            CREATE TABLE IF NOT EXISTS v6_trial_previews(
                token TEXT PRIMARY KEY, actor INTEGER NOT NULL UNIQUE REFERENCES commercial_users(uid),
                uid INTEGER NOT NULL REFERENCES v6_trial_requests(uid),
                action TEXT NOT NULL CHECK(action IN ('yes','no')), expires INTEGER NOT NULL);
        ''')

    def _customer(self, uid):
        if self.core.user(uid) is None or self.core.status(uid) in ('blocked', 'unavailable'):
            raise AccountError('Раздел недоступен.')

    def admin(self, actor):
        user = self.core.user(actor) if type(actor) is int and actor in self.core.cfg.admins else None
        if not user or user['blocked']:
            raise AccountError('Раздел недоступен.')

    def reminder(self, uid):
        self._customer(uid)
        row = self.db.execute('SELECT mode FROM v6_client_reminders WHERE uid=?', (uid,)).fetchone()
        return row[0] if row else 0

    def set_reminder(self, uid, mode):
        self._customer(uid)
        if type(mode) is not int or mode not in _MODES:
            raise AccountError('Выберите вариант из списка.')
        if not mode:
            self.db.execute('DELETE FROM v6_expiry_notices WHERE uid=? AND attempted=0',(uid,))
        self.db.execute('''INSERT INTO v6_client_reminders(uid,mode) VALUES(?,?)
                           ON CONFLICT(uid) DO UPDATE SET mode=excluded.mode''', (uid, mode))

    def _eligible(self, uid):
        return (self.core.status(uid) == 'none' and not self.db.execute(
            "SELECT 1 FROM commercial_grants WHERE uid=? AND state IN ('pending','done') LIMIT 1", (uid,)).fetchone())

    def _sync_trials(self):
        # The core may have reconciled a pending operation across a process restart.
        self.db.execute('''UPDATE v6_trial_requests AS t SET status=CASE
            WHEN EXISTS(SELECT 1 FROM commercial_grants AS g WHERE g.operation_id='trial:v6:'||t.uid AND g.state='done')
                THEN 'granted' ELSE 'closed' END
            WHERE status='issuing' AND EXISTS(SELECT 1 FROM commercial_grants AS g
                WHERE g.operation_id='trial:v6:'||t.uid AND g.state IN ('done','cancelled'))''')

    def trial(self, uid):
        self._customer(uid)
        self._sync_trials()
        return self.db.execute('SELECT * FROM v6_trial_requests WHERE uid=?', (uid,)).fetchone()

    def trial_days(self):
        # A previous request retains its quoted term if the limit changes later.
        days = self.db.execute('SELECT days FROM v6_trial_settings WHERE id=1').fetchone()[0]
        return min(days, self.core.cfg.max_days)

    def setting_version(self, actor):
        self.admin(actor)
        return self.db.execute('SELECT version FROM v6_trial_settings WHERE id=1').fetchone()[0]

    def set_days(self, actor, version, days):
        self.admin(actor)
        if type(days) is not int or not 1<=days<=self.core.cfg.max_days or type(version) is not int:
            raise AccountError('Срок должен быть целым числом в пределах лимита выдачи.')
        cur = self.db.execute('UPDATE v6_trial_settings SET days=?,version=version+1 WHERE id=1 AND version=?',
                              (days,version))
        if not cur.rowcount:
            raise AccountError('Настройка изменилась. Откройте редактирование снова.')

    def request(self, uid):
        self._customer(uid)
        with self.core._transaction():
            existing = self.trial(uid)
            if existing:
                return existing
            if not self._eligible(uid):
                raise AccountError('Пробный доступ доступен только до первой подписки.')
            self.db.execute("INSERT INTO v6_trial_requests(uid,days,created,status) VALUES(?,?,?,'pending')",
                            (uid, self.trial_days(), int(self.core.clock())))
        return self.trial(uid)

    def _auto_allowed(self, uid):
        # Registration (even public) NEVER opts an account into self-issuance.
        # A family-scoped gateway may be narrower than public administrative grants.
        return uid in self.core.cfg.allowed and self.core._may_issue(uid)

    async def activate_trial(self, uid):
        """One account, one fixed target/ref; never borrow an admin identity."""
        self._customer(uid)
        async with self.core._lock(uid):
            with self.core._transaction():
                self._customer(uid)
                row = self.trial(uid)
                if row and row['status'] in ('granted', 'rejected', 'closed'):
                    return row
                if not self._auto_allowed(uid):
                    raise AccountError('Автоматический пробный доступ пока недоступен для этого аккаунта.')
                op = _op(uid)
                state = self.core.operation_state(op)
                if state is None:
                    if not self._eligible(uid) or (row and row['status'] != 'pending'):
                        raise AccountError('Пробный доступ доступен только до первой подписки.')
                    now = int(self.core.clock())
                    days = row['days'] if row else self.trial_days()
                    if not 1 <= days <= self.core.cfg.max_days:
                        raise AccountError('Срок пробного доступа превышает лимит. Обратитесь в поддержку.')
                    if not row:
                        self.db.execute("""INSERT INTO v6_trial_requests(uid,days,created,status)
                            VALUES(?,?,?,'pending')""", (uid,days,now))
                    ref, target = 'u' + secrets.token_hex(12), now + days * DAY
                    # This is family-scoped access even for a previously public registration.
                    # Revocation of the explicit allowlist must also revoke an issued trial.
                    self.db.execute('UPDATE commercial_users SET family_only=1 WHERE uid=?', (uid,))
                    # Persist the entitlement, unique operation and provider intent together.
                    # Production reconcile can finish it after a crash BEFORE the provider call.
                    self.db.execute("""UPDATE v6_trial_requests SET status='issuing',reviewer=NULL,reviewed=?
                                        WHERE uid=?""", (now,uid))
                    self.db.execute("""INSERT INTO commercial_grants
                        (operation_id,actor,uid,days,target,ref,old_ref,result,state)
                        VALUES(?,?,?,?,?,?,NULL,'issued','pending')""", (op,uid,uid,days,target,ref))
                    self.core._set_issuing(uid, ref, target)
                elif not row or row['status'] != 'issuing' or state != 'pending':
                    raise AccountError('Не удалось подтвердить состояние пробного доступа. Обратитесь в поддержку.')
            try:
                await self.core._advance(uid)
            except (Busy, Pending):
                # Never credit a second trial or disclose a URL on ambiguous provider results.
                pass
            return self.trial(uid)

    def queue(self, actor, page):
        self.admin(actor)
        if type(page) is not int or not 0 <= page <= 10**8:
            raise AccountError('Некорректная страница.')
        self._sync_trials()
        live = "status IN ('pending','issuing')"
        n = self.db.execute(f'SELECT COUNT(*) FROM v6_trial_requests WHERE {live}').fetchone()[0]
        page = min(page, max(0, n-1)//_PAGE)
        return self.db.execute(f'''SELECT uid,status FROM v6_trial_requests WHERE {live}
            ORDER BY created,uid LIMIT ? OFFSET ?''', (_PAGE, page*_PAGE)).fetchall(), page, n

    def card(self, actor, uid):
        self.admin(actor)
        self._sync_trials()
        row = self.db.execute('SELECT * FROM v6_trial_requests WHERE uid=?', (uid,)).fetchone()
        if not row:
            raise AccountError('Заявка не найдена.')
        return row

    def preview(self, actor, uid, action):
        with self.core._transaction():
            row = self.card(actor, uid)
            if action not in ('yes','no') or row['status'] not in ('pending','issuing') or (
                    row['status']=='issuing' and action=='no'):
                raise AccountError('Эта заявка уже обработана.')
            if action == 'yes':
                self._customer(uid)
                if not self.core._may_issue(uid):
                    raise AccountError('Выдача для этого пользователя отключена в настройках сервера.')
                if row['days'] > self.core.cfg.max_days:
                    raise AccountError('Срок заявки превышает текущий лимит выдачи.')
                if self.core.operation_state(_op(uid)) is None and not self._eligible(uid):
                    raise AccountError('У пользователя уже есть или была подписка.')
            token = secrets.token_hex(8)
            self.db.execute('''INSERT INTO v6_trial_previews(token,actor,uid,action,expires) VALUES(?,?,?,?,?)
                ON CONFLICT(actor) DO UPDATE SET token=excluded.token,uid=excluded.uid,
                action=excluded.action,expires=excluded.expires''',
                (token,actor,uid,action,int(self.core.clock())+600))
        return token

    def has_preview(self, actor, token):
        self.admin(actor)
        return self.db.execute('SELECT 1 FROM v6_trial_previews WHERE actor=? AND token=? AND expires>?',
                               (actor, token, int(self.core.clock()))).fetchone() is not None

    async def confirm(self, actor, token):
        self.admin(actor)
        with self.core._transaction():
            p = self.db.execute('SELECT * FROM v6_trial_previews WHERE actor=? AND token=? AND expires>?',
                                (actor,token,int(self.core.clock()))).fetchone()
            if not p:
                raise AccountError('Подтверждение устарело. Откройте заявку снова.')
            uid = p['uid']; row = self.card(actor, uid)
            if row['status'] not in ('pending','issuing'):
                raise AccountError('Эта заявка уже обработана.')
            self.db.execute('DELETE FROM v6_trial_previews WHERE token=?', (token,))
            if p['action'] == 'no':
                if row['status'] != 'pending':
                    raise AccountError('Выдача уже началась.')
                self.db.execute("UPDATE v6_trial_requests SET status='rejected',reviewer=?,reviewed=? WHERE uid=?",
                                (actor,int(self.core.clock()),uid))
                return 'Заявка отклонена.'
            self._customer(uid)
            if not self.core._may_issue(uid) or row['days'] > self.core.cfg.max_days:
                raise AccountError('Выдача для этой заявки недоступна.')
            op = self.core.operation_state(_op(uid))
            if op is None and not self._eligible(uid):
                raise AccountError('У пользователя уже есть или была подписка.')
            if self.core._lock(uid).locked():
                raise AccountError('Операция уже выполняется. Обновите заявку позже.')
            principal = row['reviewer'] if op is not None else actor
            # Never impersonate an administrator who lost privileges during a retry.
            self.admin(principal)
            self.db.execute("UPDATE v6_trial_requests SET status='issuing',reviewer=?,reviewed=? WHERE uid=?",
                            (principal,int(self.core.clock()),uid))
        try:
            await self.core.grant(principal, uid, row['days'], operation_id=_op(uid))
        except (Pending,Busy,PermissionError,ValueError):
            self._sync_trials()
            # If no external intent was ever created, the request can safely be reviewed afresh.
            if self.core.operation_state(_op(uid)) is None:
                self.db.execute("UPDATE v6_trial_requests SET status='pending' WHERE uid=? AND status='issuing'",(uid,))
            return 'Выдача не подтверждена. Обновите заявку перед повторной проверкой.'
        self._sync_trials()
        return 'Пробный доступ подтверждён.'

    def due(self, limit=25):
        now = int(self.core.clock())
        # Avoid starvation if a previously eligible legacy family member lost access.
        allowed = sorted(self.core.cfg.allowed)
        marks = ','.join('?' for _ in allowed) or 'NULL'
        return self.db.execute(f'''WITH due AS (
            SELECT p.uid, f.expires, CASE WHEN f.expires<=? THEN 1 ELSE 3 END AS stage
            FROM v6_client_reminders AS p JOIN commercial_users u ON u.uid=p.uid
            JOIN legacy.family_access f ON f.member=p.uid
            WHERE u.blocked=0 AND (u.family_only=0 OR u.uid IN ({marks}))
            AND p.mode IN (1,3) AND f.state='active' AND f.expires>? AND f.expires<=?+p.mode*{DAY}
        ) SELECT d.* FROM due d WHERE NOT EXISTS(SELECT 1 FROM v6_reminder_attempts a
            WHERE a.uid=d.uid AND a.expires=d.expires AND a.stage<=d.stage)
            ORDER BY d.expires,d.uid LIMIT ?''',(now+DAY,*allowed,now,now,limit)).fetchall()

    def claim(self, uid, expiry, stage):
        # Recheck just before each actual send, because the previous send yielded control.
        now = int(self.core.clock()); left = expiry-now
        if self.core.status(uid)!='active' or self.core.expires(uid)!=expiry or left<=0:
            return False
        mode = self.reminder(uid)
        if not mode or left>mode*DAY or stage!=(1 if left<=DAY else 3):
            return False
        cur = self.db.execute('''INSERT INTO v6_reminder_attempts(uid,expires,stage,attempted)
            SELECT ?,?,?,? WHERE NOT EXISTS(SELECT 1 FROM v6_reminder_attempts
            WHERE uid=? AND expires=? AND stage<=?)''',(uid,expiry,stage,now,uid,expiry,stage))
        return bool(cur.rowcount)


def _store(core):
    if not hasattr(core,'_client_extras_store'):
        core._client_extras_store = ClientExtras(core)
    return core._client_extras_store


def capture_expirations(core):
    """Call just before core.reconcile, so voluntary early revokes never trigger expiry notices."""
    store = _store(core)
    now = int(core.clock())
    with core._transaction():
        store.db.execute('DELETE FROM v6_expiry_notices WHERE expires<=?', (now-DAY,))
        store.db.execute('DELETE FROM v6_reminder_attempts WHERE expires<=?', (now-DAY,))
        # An expiry observed while still marked active is distinct from a previous manual revoke.
        # Repeated sweeps cannot reactivate a previously claimed notice.
        store.db.execute("""INSERT OR IGNORE INTO v6_expiry_notices(uid,expires)
            SELECT f.member,f.expires FROM legacy.family_access f
            JOIN commercial_users u ON u.uid=f.member JOIN v6_client_reminders p ON p.uid=u.uid
            WHERE f.state='active' AND f.expires<=? AND f.expires>? AND u.blocked=0 AND p.mode IN (1,3)""", (now, now-DAY))


def _expired_batch(store, limit=25):
    now = int(store.core.clock())
    allowed = sorted(store.core.cfg.allowed)
    marks = ','.join('?' for _ in allowed) or 'NULL'
    return store.db.execute(f"""SELECT n.uid,n.expires FROM v6_expiry_notices n
        JOIN commercial_users u ON u.uid=n.uid JOIN v6_client_reminders p ON p.uid=u.uid
        JOIN legacy.family_access f ON f.member=n.uid AND f.expires=n.expires
        WHERE n.attempted=0 AND n.expires>? AND n.expires<=? AND f.state='revoked'
          AND u.blocked=0 AND (u.family_only=0 OR u.uid IN ({marks})) AND p.mode IN (1,3)
          ORDER BY n.expires,n.uid LIMIT ?""", (now-DAY,now,*allowed,limit)).fetchall()


async def send_due_reminders(core, bot):
    """One bounded sweep; at most one attempt per opted-in UID, expiry and stage.

    Fail closed on ambiguous delivery rather than sending repeat messages. No
    automatic purchase, renewal, bonus or provider call is ever made here.
    """
    store = _store(core); sent = 0
    for row in store.due():
        uid, expiry, stage = row['uid'], row['expires'], row['stage']
        if not store.claim(uid,expiry,stage):
            continue
        try:
            await bot.send_message(uid, 'Срок подписки истекает '+_utc(expiry)+'. Автоматического списания не будет.',
                reply_markup=keyboard([('Посмотреть тарифы','t:customer')],[('Изменить напоминания','ce:reminders')]),
                parse_mode=None, protect_content=True)
        except Exception:
            continue
        sent += 1
    for uid,expiry in _expired_batch(store):
        if core.status(uid)!='revoked' or not store.reminder(uid):
            continue
        # Fresh check immediately before delivery, after any previous await.
        claimed = store.db.execute("""UPDATE v6_expiry_notices SET attempted=1
            WHERE uid=? AND expires=? AND attempted=0
            AND EXISTS(SELECT 1 FROM legacy.family_access WHERE member=? AND expires=? AND state='revoked')""", (uid,expiry,uid,expiry))
        if not claimed.rowcount:
            continue
        try:
            await bot.send_message(uid,'Срок подписки закончился '+_utc(expiry)+'. Автоматического продления не было.',
                reply_markup=keyboard([('Посмотреть тарифы','t:customer')],[('Изменить напоминания','ce:reminders')]),
                parse_mode=None, protect_content=True)
        except Exception:
            continue
        sent += 1
    return sent


def client_extras_router(core):
    store = _store(core)
    router = Router(name='v6_client_extras')

    @router.message(TrialSettings.days, ~F.text.startswith('/'))
    async def read_days(m: Message, state: FSMContext):
        if (not m.from_user or m.from_user.is_bot or m.chat.type!=ChatType.PRIVATE
                or m.chat.id!=m.from_user.id):
            return
        uid=m.from_user.id
        try:
            store.admin(uid)
        except AccountError:
            await state.clear(); return
        info=await state.get_data()
        if info.get('actor')!=uid or info.get('expires',0)<=core.clock():
            await state.clear(); await show(m,'Форма устарела. Начните заново.',keyboard([_QUEUE])); return
        if not re.fullmatch(r'[1-9][0-9]{0,2}',(m.text or '').strip()) or int(m.text)>core.cfg.max_days:
            await show(m,f'Введите число от 1 до {core.cfg.max_days}.',keyboard([_QUEUE])); return
        days=int(m.text); token=secrets.token_hex(8)
        await state.set_state(TrialSettings.confirmation)
        await state.update_data(days=days,token=token)
        await show(m,f'Новый пробный срок: {days} дн. Уже отправленные заявки сохранят прежний срок.',
                   keyboard([('Сохранить',f'ce:admin:trial:set:{token}')],[_QUEUE]))

    @router.callback_query(F.data.startswith('ce:'))
    async def handle(q: CallbackQuery, state: FSMContext):
        uid=q.from_user.id; d=q.data; answered=False
        if q.from_user.is_bot or not isinstance(q.message,Message) or q.message.chat.type!=ChatType.PRIVATE or q.message.chat.id!=uid:
            await q.answer('Доступно только в личном чате.', show_alert=True); return
        try:
            if d.startswith('ce:admin:'):
                store.admin(uid)
            else:
                store._customer(uid)
            info = await state.get_data() if d.startswith('ce:admin:trial:set:') else {}
            previous_state = await state.get_state() if info else None
            await state.clear()
            if d=='ce:profile':
                text=(f'Мой профиль · {uid}\n\n'+_subscription_text(core, uid)
                      +'\nНапоминания: '+_MODES[store.reminder(uid)].lower()+'.')
                rows=[[('Моя подписка','c:sub'),('История заявок','t:history:0')],
                      [('Устройства','ce:devices'),('Пробный доступ','ce:trial')],
                      [('Напоминания о сроке','ce:reminders')],[('Анонсы и ранний доступ','x:prefs')],[_MENU]]
            elif d=='ce:devices':
                text=('Устройства\n\nВыберите инструкцию для своего устройства. Три профиля в подписке '
                      'обозначают маршруты подключения, а не количество устройств. Покупка дополнительных '
                      'мест сейчас не поддерживается. Не передавайте личную ссылку другим людям.')
                rows=[[('iOS','c:ios'),('Android','c:android')],[('Windows','c:windows'),('macOS','c:macos')],[_PROFILE]]
            elif d=='ce:reminders' or re.fullmatch(r'ce:rem:[013]',d):
                if d.startswith('ce:rem:'):
                    store.set_reminder(uid,int(d[-1]))
                text=('Напоминания о подписке\n\nСейчас: '+_MODES[store.reminder(uid)]+'. '
                      'Если включить, бот напишет в этот чат перед окончанием срока и после истечения подписки. Это не автопродление: '
                      'бот не спишет деньги и не изменит подписку.')
                rows=[[(v,f'ce:rem:{k}')] for k,v in ((3,'За 3 дня и за сутки'),(1,'За сутки'),(0,'Не напоминать'))]+[[_PROFILE]]
            elif d in ('ce:trial','ce:trial:send','ce:trial:activate'):
                # The older explicit request button promised manual review. Preserve
                # that contract; only the newly labelled activation button self-issues.
                if d == 'ce:trial:activate':
                    await q.answer('Проверяю пробный доступ.'); answered=True
                    row=await store.activate_trial(uid)
                else:
                    row=store.request(uid) if d=='ce:trial:send' else store.trial(uid)
                rows=[]
                if row and row['status']=='granted':
                    text=(f"Пробный доступ уже выдан на {row['days']} дн. "
                          "Текущий срок и личная ссылка находятся в разделе «Моя подписка».")
                    rows.append([('Моя подписка','c:sub')])
                elif row and row['status']=='issuing':
                    text='Выдача ещё не подтверждена. Повторная проверка не начнёт новый пробный период.'
                    rows.append([('Проверить выдачу','ce:trial:activate')])
                elif row and (row['status']!='pending' or not store._auto_allowed(uid) or d=='ce:trial:send'):
                    text=f"Пробный доступ\n\nСтатус: {_TRIAL[row['status']]}. Срок: {row['days']} дн."
                elif not store._eligible(uid):
                    text='Пробный доступ доступен только до первой подписки.'
                elif not store._auto_allowed(uid):
                    text=('Автоматический пробный доступ пока недоступен для этого аккаунта. '
                          'Можно оставить заявку администратору.')
                    rows.append([('Оставить заявку','ce:trial:send')])
                    rows.append([('Поддержка','s:list:0')])
                else:
                    days=row['days'] if row else store.trial_days()
                    text=(f'Пробный доступ · {days} дн.\n\nНачнётся сразу после активации. Только один раз, '
                          'без оплаты и автоматического продления.')
                    rows.append([(f'Активировать на {days} дн.','ce:trial:activate')])
                rows.append([_PROFILE])
            elif (m:=re.fullmatch(r'ce:admin:trial:queue:([0-9]{1,8})',d)):
                items,page,n=store.queue(uid,int(m[1])); text=f'Пробный доступ · На рассмотрении: {n}.'
                rows=[[(f"{r['uid']} · {_TRIAL[r['status']]}",f"ce:admin:trial:card:{r['uid']}")] for r in items]
                nav=[]
                if page: nav.append(('Назад',f'ce:admin:trial:queue:{page-1}'))
                if (page+1)*_PAGE<n: nav.append(('Дальше',f'ce:admin:trial:queue:{page+1}'))
                if nav: rows.append(nav)
                rows.extend([[(f'Срок новых заявок · {store.trial_days()} дн.','ce:admin:trial:edit')],[_ADMIN]])
            elif d=='ce:admin:trial:edit':
                await state.set_state(TrialSettings.days)
                await state.set_data({'actor':uid, 'version':store.setting_version(uid), 'expires':int(core.clock())+600})
                text=f'Какой срок предложить в новых заявках? Введите от 1 до {core.cfg.max_days} дней.'
                rows=[[_QUEUE]]
            elif (m:=re.fullmatch(r'ce:admin:trial:set:([0-9a-f]{16})',d)):
                if (previous_state!=TrialSettings.confirmation.state or info.get('actor')!=uid
                        or info.get('expires',0)<=core.clock() or info.get('token')!=m[1]):
                    raise AccountError('Подтверждение устарело. Откройте редактирование снова.')
                store.set_days(uid,info.get('version'),info.get('days'))
                text=f'Для новых заявок пробный срок: {store.trial_days()} дн.'; rows=[[_QUEUE],[_ADMIN]]
            elif (m:=re.fullmatch(r'ce:admin:trial:(card|yes|no):([1-9][0-9]{0,15})',d)):
                action,target=m[1],int(m[2]); row=store.card(uid,target)
                text=(f"Пробная заявка · {target}\n\n{_TRIAL[row['status']]}. Создана: {_utc(row['created'])}. Срок: {row['days']} дн.")
                rows=[]
                if action=='card':
                    if row['status'] in ('pending','issuing'):
                        if row['status']=='issuing' and row['reviewer'] is None:
                            text+='\nБот автоматически проверяет результат активации.'
                        elif core._may_issue(target):
                            rows.append([('Проверить выдачу',f'ce:admin:trial:yes:{target}')])
                        else: text+='\nВыдача для этого пользователя отключена на сервере.'
                    if row['status']=='pending': rows.append([('Отклонить заявку',f'ce:admin:trial:no:{target}')])
                else:
                    token=store.preview(uid,target,action)
                    text+=('\n\nПодтвердите бесплатную выдачу указанному пользователю.' if action=='yes' else '\n\nПодтвердите отказ. Повторную заявку подать нельзя.')
                    rows.append([('Подтвердить',f'ce:admin:trial:act:{token}')])
                rows.append([_QUEUE])
            elif (m:=re.fullmatch(r'ce:admin:trial:act:([0-9a-f]{16})',d)):
                if not store.has_preview(uid,m[1]):
                    raise AccountError('Подтверждение устарело. Откройте заявку снова.')
                # A panel can take longer than Telegram's callback acknowledgement deadline.
                await q.answer('Проверяю заявку.'); answered=True
                text=await store.confirm(uid,m[1]); rows=[[_QUEUE],[_ADMIN]]
            else:
                raise AccountError('Эта кнопка устарела. Откройте меню.')
        except AccountError as error:
            if answered:
                await show(q,str(error),keyboard([_QUEUE if d.startswith('ce:admin:') else _PROFILE]))
            else:
                await q.answer(str(error),show_alert=True)
            return
        if not answered:
            await q.answer()
        await show(q,text,keyboard(*rows))
    return router
