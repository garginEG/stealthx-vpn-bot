"""Private operations: aggregate reports, explicitly opted-in notices and launch list.

No network effects during initialization or background jobs. Broadcast drafts live in
per-admin memory only; a restart cancels remaining unconfirmed batches. A button can
claim its preview once (dispatcher serializes updates per user). No payment/ACL switch
can be changed here. A launch reward always uses the existing checked grant journal.
"""
from __future__ import annotations

import asyncio
import re
import secrets
from datetime import datetime, timedelta, timezone

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from .admin import SAFE_MESSAGE, keyboard, show
from .core import Busy, Pending
from .tariffs import money

MSK = timezone(timedelta(hours=3))
SEGMENTS = {'all': 'Все подписавшиеся', 'active': 'С активной подпиской',
            'expired': 'С истёкшей подпиской', 'none': 'Ещё не оформляли'}
BATCH, TTL, MAX_RECIPIENTS = 15, 600, 20_000
BACK = [('Управление', 'a:home')]
EXTRAS = [('К инструментам', 'x:admin')]
PREFS = [('В меню', 'c:home')]


class ExtrasError(ValueError):
    pass


class ExtrasInput(StatesGroup):
    content = State()
    confirm = State()
    setting = State()
    reward = State()


class AdminExtras:
    def __init__(self, core):
        self.core, self.db = core, core.db
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS extras_optins(
                uid INTEGER PRIMARY KEY REFERENCES commercial_users(uid));
            CREATE TABLE IF NOT EXISTS extras_launch(
                single INTEGER PRIMARY KEY CHECK(single=1), open INTEGER NOT NULL CHECK(open IN (0,1)),
                days INTEGER NOT NULL CHECK(days BETWEEN 1 AND 366),
                discount INTEGER NOT NULL DEFAULT 0 CHECK(discount BETWEEN 0 AND 95));
            CREATE TABLE IF NOT EXISTS extras_waitlist(
                uid INTEGER PRIMARY KEY REFERENCES commercial_users(uid), created INTEGER NOT NULL, enrollment TEXT NOT NULL,
                days INTEGER NOT NULL, reviewer INTEGER, discount INTEGER NOT NULL DEFAULT 0 CHECK(discount BETWEEN 0 AND 95),
                state TEXT NOT NULL CHECK(state IN ('waiting','crediting','done','cancelled')));
        ''')
        self.db.execute('INSERT OR IGNORE INTO extras_launch(single,open,days) VALUES(1,0,?)', (min(7, core.cfg.max_days),))

    def now(self):
        return int(self.core.clock())

    def check(self, uid, admin=False):
        if admin:
            user = self.core.user(uid) if type(uid) is int and uid in self.core.cfg.admins else None
            if not user or user['blocked']:
                raise ExtrasError('Раздел недоступен.')
        elif type(uid) is not int or self.core.status(uid) in ('blocked', 'unavailable'):
            raise ExtrasError('Раздел недоступен.')

    def opted(self, uid):
        return bool(self.db.execute('SELECT 1 FROM extras_optins WHERE uid=?', (uid,)).fetchone())

    def opt(self, uid, enabled):
        self.check(uid)
        self.db.execute('INSERT OR IGNORE INTO extras_optins VALUES(?)' if enabled
                        else 'DELETE FROM extras_optins WHERE uid=?', (uid,))

    def flags(self):
        return self.db.execute('SELECT open, days, discount FROM extras_launch WHERE single=1').fetchone()

    def early(self, uid):
        return self.db.execute('SELECT uid,days,state,reviewer,discount FROM extras_waitlist WHERE uid=?', (uid,)).fetchone()

    def join(self, uid):
        self.check(uid)
        opened, days, discount = self.flags()
        if not opened:
            raise ExtrasError('Набор закрыт.')
        self.db.execute("INSERT OR IGNORE INTO extras_waitlist(uid,created,enrollment,days,discount,state) VALUES(?,?,?,?,?, 'waiting')", (uid,self.now(),secrets.token_urlsafe(12),days,discount))

    def leave(self, uid):
        self.check(uid)
        self.db.execute("DELETE FROM extras_waitlist WHERE uid=? AND state='waiting'", (uid,))

    def change_launch(self, actor, *, opened=None, days=None, discount=None):
        self.check(actor, True)
        if type(opened) is bool:
            self.db.execute('UPDATE extras_launch SET open=? WHERE single=1', (int(opened),))
        elif type(days) is int and 1 <= days <= min(366, self.core.cfg.max_days):
            self.db.execute('UPDATE extras_launch SET days=? WHERE single=1', (days,))
        elif type(discount) is int and 0 <= discount <= 95:
            self.db.execute('UPDATE extras_launch SET discount=? WHERE single=1', (discount,))
        else:
            raise ExtrasError('Недопустимое значение.')

    def queue(self, actor, page):
        self.check(actor, True)
        where = "state IN ('waiting','crediting')"
        n = self.db.execute('SELECT COUNT(*) FROM extras_waitlist WHERE '+where).fetchone()[0]
        page = min(page, max(0,n-1)//8)
        return self.db.execute('SELECT uid,days,state FROM extras_waitlist WHERE '+where+
                               ' ORDER BY created,uid LIMIT 8 OFFSET ?', (page*8,)).fetchall(), page, n

    async def award(self, actor, uid, expected_days, enrollment=None):
        self.check(actor, True); self.check(uid)
        op = f'early:{uid}'
        with self.core._transaction():
            row = self.early(uid)
            if not row or row['days'] != expected_days or row['state'] not in ('waiting','crediting'):
                raise ExtrasError('Заявка изменилась или уже закрыта.')
            if enrollment is not None and enrollment != self.enrollment(uid):
                raise ExtrasError('Заявка изменилась.')
            # Never grant from a Telegram ID alone, never loosen the V5 issuance policy.
            if not (self.core.cfg.commercial_issuance):
                raise ExtrasError('Выдача этому пользователю сейчас недоступна.')
            owner = row['reviewer'] or actor
            if row['state']=='waiting':
                self.db.execute("UPDATE extras_waitlist SET state='crediting',reviewer=? WHERE uid=?",(actor,uid))
        try:
            if self.core.operation_state(op) != 'done':
                await self.core.grant(owner,uid,expected_days,operation_id=op)
        except (PermissionError, ValueError, Busy, Pending):
            state = self.core.operation_state(op)
            if state is None:
                self.db.execute("UPDATE extras_waitlist SET state='waiting',reviewer=NULL WHERE uid=?",(uid,))
            elif state=='cancelled':
                self.db.execute("UPDATE extras_waitlist SET state='cancelled' WHERE uid=?",(uid,))
            raise ExtrasError('Выдача не подтверждена. Проверьте лимиты и статус заявки.') from None
        if self.core.operation_state(op)!='done':
            raise ExtrasError('Операция ожидает подтверждения.')
        self.db.execute("UPDATE extras_waitlist SET state='done' WHERE uid=?",(uid,))

    def enrollment(self,uid):
        r=self.db.execute('SELECT enrollment FROM extras_waitlist WHERE uid=?',(uid,)).fetchone()
        return r[0] if r else None

    def prefs_view(self,uid):
        self.check(uid)
        opted=self.opted(uid); opened,days,discount=self.flags(); entry=self.early(uid)
        lines=['Сообщения STEALTHX', '', 'Новости проекта: '+('включены.' if opted else 'выключены.'),
               'Это добровольная рассылка. Ответы поддержки и ваша подписка от этого не зависят.']
        rows=[[('Отключить новости' if opted else 'Получать новости','x:off' if opted else 'x:on')]]
        if entry:
            states={'waiting':'в списке','crediting':'на проверке','done':'награда начислена','cancelled':'выдача отменена'}
            lines+=['','Ранний доступ: '+states[entry['state']]+'.']
            if entry['state']=='waiting': rows.append([('Выйти из списка','x:leave')])
        elif opened:
            lines+=['',f'Открыт список раннего доступа. Бонус после одобрения: {days} дн.; скидка на первую покупку: {discount}%. Запись не меняет текущую подписку.']
            rows.append([('Записаться в ранний доступ','x:join')])
        return '\n'.join(lines),keyboard(*rows,PREFS)

    def launch_view(self, actor, page=0):
        rows,page,n=self.queue(actor,page); opened,days,discount=self.flags()
        lines=['Ранний доступ', '', 'Набор: '+('открыт' if opened else 'закрыт')+'.',
               f'Бонус новым участникам: {days} дн.; скидка на первую покупку: {discount}%. В очереди: {n}.',
               'Регистрация в боте остаётся отдельной. Ранее записанным срок не меняется.']
        buttons=[[('Закрыть набор' if opened else 'Открыть набор','x:l:close' if opened else 'x:l:open'),
                  ('Бонус, дни','x:l:days')], [('Скидка первым участникам','x:l:discount')]]
        for r in rows:
            buttons.append([(f"{r['uid']} · {r['days']} дн."+(' · сверка' if r['state']=='crediting' else ''),f"x:l:user:{r['uid']}")])
        nav=([('Назад',f'x:l:p:{page-1}')] if page else [])+([('Далее',f'x:l:p:{page+1}')] if (page+1)*8<n else [])
        return '\n'.join(lines),keyboard(*buttons,nav,EXTRAS)

    def _profiles(self, *, optin=False, uid=None):
        """Side-effect-free aggregate projection. Never read credentials, names or private links."""
        args=[]
        args.append(self.now())
        expired="s.state IN ('active','issuing','revoked','revoking') AND s.expires <= ?"
        state=f"""CASE WHEN u.blocked THEN 'blocked'
            WHEN {expired} THEN 'expired' ELSE coalesce(s.state,'none') END"""
        join='JOIN extras_optins o ON o.uid=u.uid' if optin else ''
        where='' if uid is None else 'WHERE u.uid=?'
        if uid is not None: args.append(uid)
        return (f'SELECT u.uid,{state} AS status FROM commercial_users u {join} '
                f'LEFT JOIN legacy.family_access s ON s.member=u.uid {where}'),args

    def audience(self, actor, segment):
        self.check(actor,True)
        if segment not in SEGMENTS: raise ExtrasError('Неизвестный сегмент.')
        sql,args=self._profiles(optin=True)
        filt="status NOT IN ('blocked','unavailable')" if segment=='all' else 'status=?'
        if segment!='all': args.append(segment)
        rows=self.db.execute('SELECT uid FROM ('+sql+') WHERE '+filt+' ORDER BY uid LIMIT ?', (*args,MAX_RECIPIENTS+1)).fetchall()
        if len(rows)>MAX_RECIPIENTS: raise ExtrasError('Слишком много адресатов. Выберите более узкий сегмент.')
        return [r[0] for r in rows]

    def eligible(self,uid,segment):
        sql,args=self._profiles(optin=True,uid=uid)
        row=self.db.execute(sql,args).fetchone()
        return bool(row and row['status'] not in ('blocked','unavailable') and (segment=='all' or row['status']==segment))

    def _orders(self):
        return bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tariff_orders'").fetchone())

    def paid_view(self,actor,page=0):
        self.check(actor,True)
        if not self._orders(): return 'Подтверждённых оплат пока нет.',keyboard(EXTRAS)
        where="state='approved' AND receipt_digest IS NOT NULL AND price_minor>0"
        n=self.db.execute('SELECT COUNT(*) FROM tariff_orders WHERE '+where).fetchone()[0]
        page=min(page,max(0,n-1)//8)
        rows=self.db.execute('SELECT id,uid,price_minor,updated FROM tariff_orders WHERE '+where+
                             ' ORDER BY updated DESC,id DESC LIMIT 8 OFFSET ?', (page*8,)).fetchall()
        lines=['Подтверждённые оплаты', 'Только завершённые платные заказы с подтверждением.']
        for r in rows:
            when=datetime.fromtimestamp(r['updated'],MSK).strftime('%d.%m.%Y %H:%M')
            lines.append(f"#{r['id']} · {when} МСК · {money(r['price_minor'])} · ID {r['uid']}")
        if not n: lines.append('Оплат пока нет.')
        nav=([('Назад',f'x:paid:{page-1}')] if page else [])+([('Далее',f'x:paid:{page+1}')] if (page+1)*8<n else [])
        return '\n'.join(lines), keyboard(nav,EXTRAS)

    def analytics(self,actor):
        self.check(actor,True)
        now=self.now(); today=datetime.fromtimestamp(now,MSK).date(); begin=today-timedelta(days=6)
        since=int(datetime.combine(begin,datetime.min.time(),MSK).timestamp())
        daily={begin+timedelta(days=i):0 for i in range(7)}
        paid=0
        if self._orders():
            paid=self.db.execute("SELECT COUNT(DISTINCT uid) FROM tariff_orders WHERE state='approved' AND receipt_digest IS NOT NULL AND price_minor>0").fetchone()[0]
            for epoch,price in self.db.execute("SELECT updated,price_minor FROM tariff_orders WHERE state='approved' AND receipt_digest IS NOT NULL AND price_minor>0 AND updated BETWEEN ? AND ?",(since,now)):
                daily[datetime.fromtimestamp(epoch,MSK).date()]+=price
        sql,args=self._profiles()
        counts=dict(self.db.execute('SELECT status,COUNT(*) FROM ('+sql+') GROUP BY status',args).fetchall())
        users,active,expired=sum(counts.values()),counts.get('active',0),counts.get('expired',0)
        trial_sql="SELECT DISTINCT uid FROM commercial_grants WHERE state='done' AND operation_id=('trial:v6:'||uid)"
        trials=self.db.execute('SELECT COUNT(*) FROM ('+trial_sql+')').fetchone()[0]
        both=self.db.execute("SELECT COUNT(DISTINCT uid) FROM tariff_orders WHERE state='approved' AND receipt_digest IS NOT NULL AND price_minor>0 AND uid IN ("+trial_sql+")").fetchone()[0] if self._orders() else 0
        lines=['Аналитика STEALTHX' ,f'Аккаунты: {users} · активные подписки: {active} · истёкшие: {expired}',
               ('Доля истёкших среди активных и истёкших: '+f'{100*expired/(active+expired):.1f}%' if active+expired else 'Доля истёкших: нет данных.'),
               f'Пользователи с подтверждённой оплатой: {paid}.',
               f'Получили пробный доступ: {trials}; из них с платным заказом: {both}.',
               f'Сумма подтверждённых заказов за 7 календарных дней: {money(sum(daily.values()))} (МСК).',
               *[f'{d:%d.%m} · {money(v)}' for d,v in daily.items()]]
        if self._orders() and self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v6_trial_requests'").fetchone():
            # Count a conversion only when the first completed paid order came no
            # earlier than trial approval; a pre-existing buyer is not a new payer.
            converted=self.db.execute('''SELECT count(*) FROM v6_trial_requests t
                JOIN commercial_grants g ON g.uid=t.uid AND g.operation_id=('trial:v6:'||t.uid) AND g.state='done'
                JOIN (SELECT uid,min(updated) first_payment FROM tariff_orders WHERE
                      state='approved' AND receipt_digest IS NOT NULL AND price_minor>0 GROUP BY uid) p ON p.uid=t.uid
                WHERE t.reviewed IS NOT NULL AND p.first_payment>=t.reviewed''').fetchone()[0]
            lines.insert(4,(f'Первая оплата после одобрения пробника: {converted}/{trials} ({100*converted/trials:.1f}%).'
                           if trials else 'Конверсия пробного доступа: нет данных.'))
        return '\n'.join(lines),keyboard([('Журнал оплат','x:paid:0')],EXTRAS)


def _nav():
    return 'Инструменты администратора', keyboard([('Аналитика','x:metrics'),('Оплаты','x:paid:0')],
        [('Рассылка','x:bc'),('Ранний доступ','x:l:p:0')], BACK)


def _payload(m):
    if m.media_group_id:
        raise ExtrasError('Пришлите одно фото или видео с подписью. Альбомы не поддерживаются.')
    # Freeze exactly what is previewed, not a mutable pointer to an editable message.
    if m.photo: return ('photo', m.photo[-1].file_id, m.caption or '')
    if m.video: return ('video', m.video.file_id, m.caption or '')
    if m.text and not m.text.startswith('/'): return ('text', '', m.text)
    raise ExtrasError('Пришлите текст, фото или видео с подписью.')


async def _deliver(bot, uid, content):
    kind,file_id,body=content
    options=dict(reply_markup=keyboard([('Уведомления','x:prefs')]))
    if kind=='text': return await bot.send_message(uid,body,protect_content=True,**SAFE_MESSAGE,**options)
    if kind=='photo': return await bot.send_photo(uid,file_id,caption=body,parse_mode=None,protect_content=True,**options)
    return await bot.send_video(uid,file_id,caption=body,parse_mode=None,protect_content=True,**options)


def admin_extras_router(core):
    ex=AdminExtras(core); router=Router(name='commercial-admin-extras')

    def private(user,msg):
        return bool(user and not user.is_bot and isinstance(msg,Message)
                    and msg.chat.type==ChatType.PRIVATE and msg.chat.id==user.id)

    @router.callback_query(F.data.startswith('x:'))
    async def click(q:CallbackQuery,state:FSMContext):
        actor=q.from_user.id; data=q.data or ''
        public=data in {'x:prefs','x:on','x:off','x:join','x:leave'}
        if not private(q.from_user,q.message):
            await q.answer(); return
        try:
            ex.check(actor,not public)
        except ExtrasError:
            await q.answer('Раздел недоступен.',show_alert=True); return
        await q.answer()
        try:
            if public:
                await state.clear()
                if data in ('x:on','x:off'): ex.opt(actor,data=='x:on')
                elif data=='x:join': ex.join(actor)
                elif data=='x:leave': ex.leave(actor)
                view=ex.prefs_view(actor)
            elif data.startswith('x:send:'):
                d=await state.get_data()
                if (await state.get_state()!=ExtrasInput.confirm.state or data[7:]!=d.get('nonce') or
                        d.get('actor')!=actor or ex.now()>=d['until']):
                    raise ExtrasError('Подтверждение устарело или уже использовано. Откройте свежий предпросмотр.')
                # Consume the button before any network call. Never retry ambiguous delivery.
                await state.update_data(nonce=None)
                ids=d['ids']; end=min(d['offset']+BATCH,len(ids)); seen=d['ok']; fail=d['fail']; skip=d['skip']
                for uid in ids[d['offset']:end]:
                    ex.check(actor,True)
                    if not ex.eligible(uid,d['seg']): skip+=1; continue
                    try: await _deliver(q.bot,uid,d['content'])
                    except Exception: fail+=1
                    else: seen+=1
                    await asyncio.sleep(.075)
                result=f'Доставлено: {seen}, без подтверждения доставки: {fail}, пропущено: {skip}.'
                if end<len(ids):
                    nonce=secrets.token_urlsafe(12)
                    await state.update_data(offset=end,ok=seen,fail=fail,skip=skip,nonce=nonce,until=ex.now()+TTL)
                    view=(result+f' Осталось: {len(ids)-end}.', keyboard([(f'Отправить ещё {min(BATCH,len(ids)-end)}','x:send:'+nonce)], [('Остановить','x:admin')]))
                else:
                    await state.clear(); view=('Рассылка завершена. '+result,keyboard(EXTRAS))
            elif data.startswith('x:reward:'):
                d=await state.get_data()
                if (await state.get_state()!=ExtrasInput.reward.state or d.get('nonce')!=data[9:] or d.get('actor')!=actor or ex.now()>=d['until']):
                    raise ExtrasError('Подтверждение награды устарело.')
                await state.clear()
                await ex.award(actor,d['uid'],d['days'],d['enrollment'])
                view=('Награда раннего доступа подтверждена.', keyboard([('К списку','x:l:p:0')],EXTRAS))
            else:
                await state.clear()
                if data=='x:admin': view=_nav()
                elif data=='x:metrics': view=ex.analytics(actor)
                elif m:=re.fullmatch(r'x:paid:([0-9]{1,9})',data): view=ex.paid_view(actor,int(m[1]))
                elif data=='x:bc':
                    count = len(ex.audience(actor,'all'))
                    view=(f'Рассылка · {count} получателей\n\nНовости получают только подписавшиеся. '
                          'Для проверки без рассылки выберите «Только мне».',
                          keyboard([('Только мне','x:test')], *[[(name,'x:seg:'+seg)] for seg,name in SEGMENTS.items()],EXTRAS))
                elif data=='x:test':
                    await state.set_state(ExtrasInput.content)
                    await state.set_data({'seg':'self','actor':actor})
                    view=('Тест · Только мне\n\nПришлите текст, одно фото или видео. Подпись добавьте к файлу. '
                          'Сообщение увидите только вы.',keyboard([('Назад','x:bc')]))
                elif (m:=re.fullmatch(r'x:seg:([a-z]+)',data)) and m[1] in SEGMENTS:
                    await state.set_state(ExtrasInput.content); await state.set_data({'seg':m[1],'actor':actor})
                    view=(f'{SEGMENTS[m[1]]}. Пришлите текст, фото или видео. Сначала покажу предпросмотр; пока никто не получит сообщение.',keyboard(EXTRAS))
                elif m:=re.fullmatch(r'x:l:p:([0-9]{1,9})',data): view=ex.launch_view(actor,int(m[1]))
                elif data in ('x:l:close','x:l:open'):
                    ex.change_launch(actor,opened=data=='x:l:open'); view=ex.launch_view(actor)
                elif data in ('x:l:days','x:l:discount'):
                    field=data.rsplit(':',1)[1]
                    await state.set_state(ExtrasInput.setting); await state.set_data({'field':field,'actor':actor})
                    msg=(f'Число дней для новых заявок: от 1 до {min(366, core.cfg.max_days)}.' if field=='days' else
                         'Скидка на первую покупку для новых заявок: от 0 до 95%. 0 отключает скидку.')
                    view=(msg,keyboard([('Отмена','x:l:p:0')]))
                elif m:=re.fullmatch(r'x:l:user:([1-9][0-9]{0,15})',data):
                    uid=int(m[1]); row=ex.early(uid)
                    if not row or row['state'] not in ('waiting','crediting'): raise ExtrasError('Заявка не найдена или закрыта.')
                    nonce=secrets.token_urlsafe(12); await state.set_state(ExtrasInput.reward)
                    await state.set_data(dict(uid=uid,days=row['days'],actor=actor,enrollment=ex.enrollment(uid),nonce=nonce,until=ex.now()+TTL))
                    view=(f"Ранний доступ · ID {uid}\nСрок: {row['days']} дн. Скидка на первую покупку: {row['discount']}%.\nПодтвердить начисление?",
                          keyboard([('Подтвердить начисление','x:reward:'+nonce)],[('Отмена','x:l:p:0')]))
                else: raise ExtrasError('Действие не найдено.')
        except ExtrasError as e:
            view=(str(e),keyboard(PREFS if public else EXTRAS))
        await show(q,*view)

    @router.message(ExtrasInput.content)
    @router.message(ExtrasInput.setting)
    async def collect(m:Message,state:FSMContext):
        if not private(m.from_user,m): return
        actor=m.from_user.id; d=await state.get_data(); mode=await state.get_state()
        try:
            ex.check(actor,True)
            if d.get('actor')!=actor: raise ExtrasError('Сессия устарела.')
            if (m.text or '').startswith('/'):
                await state.clear(); await show(m,*_nav()); return
            if mode==ExtrasInput.setting.state:
                raw=(m.text or '').strip()
                if not re.fullmatch(r'[0-9]{1,3}',raw): raise ExtrasError('Введите целое число.')
                ex.change_launch(actor,**{d['field']:int(raw)}); await state.clear()
                await show(m,*ex.launch_view(actor)); return
            content=_payload(m)
            if d['seg']=='self':
                await state.clear()
                await _deliver(m.bot,actor,content)
                await show(m, 'Тест завершён. Сообщение получили только вы.',
                           keyboard([('Повторить тест','x:test')], [('Назад','x:bc')]))
                return
            ids=ex.audience(actor,d['seg'])
            if not ids: raise ExtrasError('В сегменте нет подписавшихся пользователей. Никому ничего не отправлено.')
            await _deliver(m.bot,actor,content) # Preview only to authenticated administrator's own private chat.
            nonce=secrets.token_urlsafe(12); await state.set_state(ExtrasInput.confirm)
            await state.set_data(dict(actor=actor,seg=d['seg'],content=content,ids=ids,nonce=nonce,until=ex.now()+TTL,
                                      offset=0,ok=0,fail=0,skip=0))
            await show(m,f"Предпросмотр выше. Сегмент: {SEGMENTS[d['seg']]}. Зафиксировано адресатов: {len(ids)}.\n"
                       'Отписавшиеся и заблокированные будут пропущены. Подтверждение действует 10 минут.',
                       keyboard([(f'Отправить: {min(BATCH,len(ids))}','x:send:'+nonce)],[('Отмена','x:admin')]))
        except ExtrasError as e:
            await show(m,str(e),keyboard(EXTRAS))
    return router
