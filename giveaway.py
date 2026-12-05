"""Розыгрыши с проверкой подписки и реферальными билетами."""
import os, re, logging, random
from datetime import datetime
from zoneinfo import ZoneInfo
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.ext import (CommandHandler, MessageHandler, CallbackQueryHandler,
    ConversationHandler, ContextTypes, filters)
import db

log = logging.getLogger(__name__)
MOSCOW = ZoneInfo("Europe/Moscow")
CHANNEL_ID = int(os.getenv("GIVEAWAY_CHANNEL_ID", "0") or 0)
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
GROUP_ID = int(os.getenv("CHAT_ID", "0") or 0)
POST, BUTTON, WINNERS, MODE, TARGET = range(5)

async def init_db():
    await db._exec_required("""CREATE TABLE IF NOT EXISTS giveaways (
        id INTEGER PRIMARY KEY AUTOINCREMENT, channel_message_id INTEGER,
        channel_id INTEGER NOT NULL, post_text TEXT NOT NULL, media_type TEXT,
        media_file_id TEXT, button_text TEXT NOT NULL, winners_count INTEGER NOT NULL,
        end_type TEXT NOT NULL, end_value INTEGER NOT NULL, end_ts INTEGER,
        status TEXT NOT NULL DEFAULT 'active', created_by INTEGER NOT NULL,
        created_at INTEGER NOT NULL)""")
    await db._exec_required("""CREATE TABLE IF NOT EXISTS giveaway_entries (
        giveaway_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        username TEXT, full_name TEXT, joined_at INTEGER NOT NULL,
        PRIMARY KEY (giveaway_id, user_id))""")
    await db._exec_required("""CREATE TABLE IF NOT EXISTS giveaway_referrals (
        giveaway_id INTEGER NOT NULL, referrer_id INTEGER NOT NULL,
        invited_id INTEGER NOT NULL, created_at INTEGER NOT NULL,
        PRIMARY KEY (giveaway_id, invited_id))""")
    await db._exec_required("""CREATE TABLE IF NOT EXISTS giveaway_pending_refs (
        giveaway_id INTEGER NOT NULL, invited_id INTEGER NOT NULL,
        referrer_id INTEGER NOT NULL, created_at INTEGER NOT NULL,
        PRIMARY KEY (giveaway_id, invited_id))""")

async def _rows(sql, params=None):
    r=await db._exec(sql, params or [])
    if getattr(r,'error',False): raise RuntimeError('DB error')
    return r.rows

async def _one(sql, params=None):
    rows=await _rows(sql,params)
    return rows[0] if rows else None

async def _member(bot, chat_id, user_id):
    if not chat_id: return False
    try:
        m=await bot.get_chat_member(chat_id, user_id)
        return m.status in ('creator','administrator','member') or (m.status=='restricted' and m.is_member)
    except Exception:
        return False

async def _subscribed(bot, user_id):
    return await _member(bot,GROUP_ID,user_id) and await _member(bot,CHANNEL_ID,user_id)

async def _count(gid):
    row=await _one('SELECT COUNT(*) FROM giveaway_entries WHERE giveaway_id=?',[gid])
    return int(row[0]) if row else 0

async def _tickets(gid, uid):
    row=await _one('SELECT COUNT(*) FROM giveaway_referrals WHERE giveaway_id=? AND referrer_id=?',[gid,uid])
    return 1+(int(row[0]) if row else 0)

async def _keyboard(gid, button_text, count, uid=None):
    rows=[[InlineKeyboardButton(f'{button_text} ({count})',callback_data=f'gw:join:{gid}')],
          [InlineKeyboardButton('🎟 Повысить шансы',callback_data=f'gw:ref:{gid}')]]
    return InlineKeyboardMarkup(rows)

async def cmd_giveaway(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID or update.effective_chat.type != ChatType.PRIVATE:
        return
    if not CHANNEL_ID or not GROUP_ID:
        await update.effective_message.reply_text('Сначала задай в Render переменную GIVEAWAY_CHANNEL_ID. CHAT_ID уже должен содержать ID группы.')
        return ConversationHandler.END
    context.user_data['gw_draft']={}
    await update.effective_message.reply_text('Отправь текст розыгрыша. Можно сразу прикрепить фото или видео с подписью.')
    return POST

async def get_post(update, context):
    m=update.effective_message
    if not m: return POST
    d=context.user_data.setdefault('gw_draft',{})
    d['text']=m.caption or m.text or ''
    if m.photo: d.update(media_type='photo',media_file_id=m.photo[-1].file_id)
    elif m.video: d.update(media_type='video',media_file_id=m.video.file_id)
    if not d['text'].strip() and not d.get('media_file_id'):
        await m.reply_text('Нужен текст или фото/видео с подписью. Попробуй ещё раз.')
        return POST
    await m.reply_text('Теперь отправь текст кнопки участия (например: Участвовать).')
    return BUTTON

async def get_button(update, context):
    text=(update.effective_message.text or '').strip()
    if not text or len(text)>50:
        await update.effective_message.reply_text('Название кнопки должно быть от 1 до 50 символов.')
        return BUTTON
    context.user_data['gw_draft']['button']=text
    await update.effective_message.reply_text('Сколько победителей выбрать? Отправь целое число от 1 до 50.')
    return WINNERS

async def get_winners(update, context):
    try: n=int((update.effective_message.text or '').strip())
    except ValueError: n=0
    if not 1<=n<=50:
        await update.effective_message.reply_text('Введи число от 1 до 50.')
        return WINNERS
    context.user_data['gw_draft']['winners']=n
    await update.effective_message.reply_text('Как завершить розыгрыш? Напиши «количество» или «время».')
    return MODE

async def get_mode(update, context):
    mode=(update.effective_message.text or '').strip().lower()
    if mode not in ('количество','время'):
        await update.effective_message.reply_text('Напиши «количество» или «время».')
        return MODE
    context.user_data['gw_draft']['mode']=mode
    if mode=='количество':
        await update.effective_message.reply_text('Сколько участников нужно для завершения? Введи число от 2 до 100000.')
    else:
        await update.effective_message.reply_text('Введи дату окончания по Москве в формате ЧЧ:ММ:СС ДД.ММ.ГГГГ, например 00:00:00 01.01.2027')
    return TARGET

async def get_target(update, context):
    raw=(update.effective_message.text or '').strip()
    d=context.user_data['gw_draft']
    now=int(datetime.now(MOSCOW).timestamp())
    if d['mode']=='количество':
        try: target=int(raw)
        except ValueError: target=0
        if not 2<=target<=100000:
            await update.effective_message.reply_text('Укажи число от 2 до 100000.')
            return TARGET
        end_type='count'; end_value=target; end_ts=None
    else:
        try:
            dt=datetime.strptime(raw,'%H:%M:%S %d.%m.%Y').replace(tzinfo=MOSCOW)
            end_ts=int(dt.timestamp())
        except ValueError: end_ts=0
        if end_ts<=now:
            await update.effective_message.reply_text('Дата должна быть в будущем. Формат: ЧЧ:ММ:СС ДД.ММ.ГГГГ')
            return TARGET
        end_type='time'; end_value=end_ts; end_ts=end_ts
    try:
        res=await db._exec('INSERT INTO giveaways (channel_id,post_text,media_type,media_file_id,button_text,winners_count,end_type,end_value,end_ts,status,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            [CHANNEL_ID,d['text'],d.get('media_type'),d.get('media_file_id'),d['button'],d['winners'],end_type,end_value,end_ts,'active',update.effective_user.id,now])
        if getattr(res,'error',False): raise RuntimeError('insert failed')
        row=await _one('SELECT id FROM giveaways WHERE created_by=? ORDER BY id DESC LIMIT 1',[update.effective_user.id])
        gid=int(row[0])
        markup=await _keyboard(gid,d['button'],0)
        if d.get('media_type')=='photo':
            sent=await context.bot.send_photo(CHANNEL_ID,d['media_file_id'],caption=d['text'],reply_markup=markup)
        elif d.get('media_type')=='video':
            sent=await context.bot.send_video(CHANNEL_ID,d['media_file_id'],caption=d['text'],reply_markup=markup)
        else:
            sent=await context.bot.send_message(CHANNEL_ID,d['text'],reply_markup=markup)
        await db._exec('UPDATE giveaways SET channel_message_id=? WHERE id=?',[sent.message_id,gid])
        await update.effective_message.reply_text(f'✅ Розыгрыш опубликован. ID: {gid}')
    except Exception:
        log.exception('giveaway publish failed')
        await update.effective_message.reply_text('Не удалось опубликовать розыгрыш. Проверь ID канала и права бота администратора в канале.')
    context.user_data.pop('gw_draft',None)
    return ConversationHandler.END

async def cancel(update, context):
    context.user_data.pop('gw_draft',None)
    await update.effective_message.reply_text('Создание розыгрыша отменено.')
    return ConversationHandler.END

def conversation_handler():
    return ConversationHandler(
        entry_points=[CommandHandler('giveaway',cmd_giveaway)],
        states={POST:[MessageHandler(filters.ChatType.PRIVATE & (filters.TEXT|filters.PHOTO|filters.VIDEO) & ~filters.COMMAND,get_post)],
            BUTTON:[MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,get_button)],
            WINNERS:[MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,get_winners)],
            MODE:[MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,get_mode)],
            TARGET:[MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,get_target)]},
        fallbacks=[CommandHandler('cancel',cancel)], allow_reentry=True, name='giveaway_creation', persistent=False)

async def start_payload(update, context):
    args = context.args or []
    if not args or not args[0].startswith('gw_'):
        return False

    try:
        _, gid_s, ref_s = args[0].split('_', 2)
        gid, ref = int(gid_s), int(ref_s)
    except (TypeError, ValueError):
        await update.effective_message.reply_text('Ссылка приглашения некорректна.')
        return True

    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return True

    row = await _one(
        "SELECT id FROM giveaways WHERE id=? AND status='active'",
        [gid],
    )
    if not row:
        await message.reply_text('Этот розыгрыш уже завершён или не существует.')
        return True

    # Владелец ссылки нажал Start: теперь бот может ответить в личном чате.
    if user.id == ref:
        me = await context.bot.get_me()
        link = f'https://t.me/{me.username}?start=gw_{gid}_{user.id}'
        await message.reply_text(
            'Вот твоя персональная ссылка для приглашений:\n'
            'Отправь её друзьям. Дополнительный билет начислится, когда '
            'приглашённый вступит в группу и канал и нажмёт «Проверить приглашение».\n\n'
            f'{link}'
        )
        return True

    # Сохраняем приглашение до проверки членства в обоих чатах.
    await db._exec(
        'INSERT OR IGNORE INTO giveaway_pending_refs '
        '(giveaway_id,invited_id,referrer_id,created_at) VALUES (?,?,?,?)',
        [gid, user.id, ref, int(datetime.now(MOSCOW).timestamp())],
    )
    await message.reply_text(
        'Ты перешёл по приглашению. Вступи в группу и канал розыгрыша, '
        'затем нажми «Проверить приглашение».',
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton('Проверить приглашение', callback_data=f'gw:verify:{gid}')
        ]]),
    )
    return True


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query
    parts=q.data.split(':'); action=parts[1]; gid=int(parts[2]); uid=q.from_user.id
    row=await _one("SELECT id,channel_id,channel_message_id,button_text,status,winners_count FROM giveaways WHERE id=?",[gid])
    if not row: await q.answer('Розыгрыш не найден.', show_alert=True); return
    _,channel_id,msg_id,button,status,winners=row
    if action=='ref':
        if status != 'active':
            await q.answer('Розыгрыш завершён.', show_alert=True)
            return
        # Не начинаем личный диалог сами. Открываем чат с ботом по deep link.
        me = await context.bot.get_me()
        url = f'https://t.me/{me.username}?start=gw_{gid}_{uid}'
        await q.answer(
            'Нажми Start в открывшемся чате — бот покажет твою ссылку.',
            url=url,
        )
        return
    if action=='verify':
        pending=await _one('SELECT referrer_id FROM giveaway_pending_refs WHERE giveaway_id=? AND invited_id=?',[gid,uid])
        if not pending: await q.answer('Приглашение не найдено. Открой персональную ссылку ещё раз.',show_alert=True); return
        if not await _subscribed(context.bot,uid):
            await q.answer('Сначала вступи и в группу, и в канал.',show_alert=True); return
        referrer=int(pending[0])
        already_joined=await _one('SELECT user_id FROM giveaway_entries WHERE giveaway_id=? AND user_id=?',[gid,referrer])
        if not already_joined:
            await q.answer('Пригласивший должен сначала сам участвовать в розыгрыше.',show_alert=True)
            return
        if referrer!=uid:
            await db._exec('INSERT OR IGNORE INTO giveaway_referrals (giveaway_id,referrer_id,invited_id,created_at) VALUES (?,?,?,?)',[gid,referrer,uid,int(datetime.now(MOSCOW).timestamp())])
            await db._exec('DELETE FROM giveaway_pending_refs WHERE giveaway_id=? AND invited_id=?',[gid,uid])
            await q.answer('Подписка подтверждена! Приглашение засчитано.',show_alert=True)
        return
    if action=='join':
        if status!='active': await q.answer('Розыгрыш уже завершён.',show_alert=True); return
        if not await _subscribed(context.bot,uid):
            await q.answer('Для участия подпишись на группу и канал.',show_alert=True); return
        user=q.from_user
        await db._exec('INSERT OR IGNORE INTO giveaway_entries (giveaway_id,user_id,username,full_name,joined_at) VALUES (?,?,?,?,?)',[gid,uid,user.username,user.full_name,int(datetime.now(MOSCOW).timestamp())])
        count=await _count(gid)
        try:
            await context.bot.edit_message_reply_markup(channel_id,msg_id,reply_markup=await _keyboard(gid,button,count))
        except Exception: log.exception('giveaway button update failed')
        # Участник мог ещё не запускать бота: подтверждаем участие через callback.
        tickets = await _tickets(gid, uid)
        await q.answer(
            f'Участие подтверждено! Твои билеты: {tickets}.',
            show_alert=True,
        )

async def start_command(update, context):
    return await start_payload(update,context)

async def completion_job(context: ContextTypes.DEFAULT_TYPE):
    now=int(datetime.now(MOSCOW).timestamp())
    try:
        rows=await _rows("SELECT id,channel_id,channel_message_id,winners_count,button_text FROM giveaways WHERE status='active' AND end_type='time' AND end_ts<=?",[now])
        for r in rows: await finish(context,r)
        rows=await _rows("SELECT g.id,g.channel_id,g.channel_message_id,g.winners_count,g.button_text FROM giveaways g WHERE g.status='active' AND g.end_type='count' AND (SELECT COUNT(*) FROM giveaway_entries e WHERE e.giveaway_id=g.id)>=g.end_value")
        for r in rows: await finish(context,r)
    except Exception: log.exception('giveaway completion job failed')

async def finish(context, row):
    gid,channel_id,msg_id,winners_count,button=row
    # Expand entrants by verified referral tickets, then sample without replacement.
    entries=await _rows('SELECT user_id,full_name FROM giveaway_entries WHERE giveaway_id=?',[gid])
    weighted=[]
    for e in entries:
        uid=int(e[0]); n=await _tickets(gid,uid)
        weighted.extend([(uid,e[1])]*min(n,100))
    unique=[]; chosen=set()
    while weighted and len(unique)<int(winners_count):
        pick=random.choice(weighted); weighted=[x for x in weighted if x[0]!=pick[0]]
        if pick[0] not in chosen: chosen.add(pick[0]); unique.append(pick)
    names=[]
    for uid,name in unique:
        label=(name or f'ID {uid}').replace('<','').replace('>','')
        names.append(f'• {label} (ID {uid})')
    text='🏆 <b>Розыгрыш завершён!</b>\n\n'+('\n'.join(names) if names else 'Нет участников.')
    try:
        await context.bot.send_message(
            channel_id,
            text,
            parse_mode='HTML',
            reply_to_message_id=msg_id,
        )
        await context.bot.edit_message_reply_markup(channel_id, msg_id, reply_markup=None)
        await db._exec(
            "UPDATE giveaways SET status='finished' WHERE id=? AND status='active'",
            [gid],
        )
    except Exception:
        # При ошибке публикации статус остаётся active, задача повторит попытку.
        log.exception('giveaway result publish failed')
