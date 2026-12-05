
"""Розыгрыши с проверкой подписки и реферальными билетами."""

import os
import logging
import random
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.ext import (
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)

import db


log = logging.getLogger(__name__)

MOSCOW = ZoneInfo("Europe/Moscow")

CHANNEL_ID = int(os.getenv("GIVEAWAY_CHANNEL_ID", "0") or 0)
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
GROUP_ID = int(os.getenv("CHAT_ID", "0") or 0)

# Username бота без символа @.
BOT_USERNAME = os.getenv("BOT_USERNAME", "Tambov_aiBot").strip().lstrip("@")

POST, BUTTON, WINNERS, MODE, TARGET = range(5)


async def init_db():
    await db._exec_required("""
        CREATE TABLE IF NOT EXISTS giveaways (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_message_id INTEGER,
            channel_id INTEGER NOT NULL,
            post_text TEXT NOT NULL,
            media_type TEXT,
            media_file_id TEXT,
            button_text TEXT NOT NULL,
            winners_count INTEGER NOT NULL,
            end_type TEXT NOT NULL,
            end_value INTEGER NOT NULL,
            end_ts INTEGER,
            status TEXT NOT NULL DEFAULT 'active',
            created_by INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)

    await db._exec_required("""
        CREATE TABLE IF NOT EXISTS giveaway_entries (
            giveaway_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            full_name TEXT,
            joined_at INTEGER NOT NULL,
            PRIMARY KEY (giveaway_id, user_id)
        )
    """)

    await db._exec_required("""
        CREATE TABLE IF NOT EXISTS giveaway_referrals (
            giveaway_id INTEGER NOT NULL,
            referrer_id INTEGER NOT NULL,
            invited_id INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY (giveaway_id, invited_id)
        )
    """)

    await db._exec_required("""
        CREATE TABLE IF NOT EXISTS giveaway_pending_refs (
            giveaway_id INTEGER NOT NULL,
            invited_id INTEGER NOT NULL,
            referrer_id INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY (giveaway_id, invited_id)
        )
    """)


async def _execute(sql, params=None):
    """Выполняет SQL и не позволяет продолжать работу при ошибке БД."""
    result = await db._exec(sql, params or [])
    if getattr(result, "error", False):
        raise RuntimeError(f"Database query failed: {sql[:120]}")
    return result


async def _rows(sql, params=None):
    result = await _execute(sql, params)
    rows = getattr(result, "rows", None)
    if rows is None:
        raise RuntimeError("Database adapter did not return rows")
    return rows


async def _one(sql, params=None):
    rows = await _rows(sql, params)
    return rows[0] if rows else None


async def _member(bot, chat_id, user_id):
    if not chat_id:
        return False

    try:
        member = await bot.get_chat_member(chat_id, user_id)

        return (
            member.status in ("creator", "administrator", "member")
            or (
                member.status == "restricted"
                and member.is_member
            )
        )

    except Exception:
        log.exception(
            "Could not check membership: chat_id=%s user_id=%s",
            chat_id,
            user_id,
        )
        return False


async def _subscribed(bot, user_id):
    group_member = await _member(bot, GROUP_ID, user_id)
    channel_member = await _member(bot, CHANNEL_ID, user_id)

    return group_member and channel_member


async def _count(gid):
    row = await _one(
        "SELECT COUNT(*) FROM giveaway_entries WHERE giveaway_id=?",
        [gid],
    )

    return int(row[0]) if row else 0


async def _tickets(gid, uid):
    row = await _one(
        """
        SELECT COUNT(*)
        FROM giveaway_referrals
        WHERE giveaway_id=? AND referrer_id=?
        """,
        [gid, uid],
    )

    return 1 + (int(row[0]) if row else 0)


async def _keyboard(gid, button_text, count, uid=None):
    rows = [
        [
            InlineKeyboardButton(
                f"{button_text} ({count})",
                callback_data=f"gw:join:{gid}",
            )
        ],
        [
            InlineKeyboardButton(
                "🎟 Повысить шансы",
                callback_data=f"gw:ref:{gid}",
            )
        ],
    ]

    return InlineKeyboardMarkup(rows)


async def _get_bot_username(bot):
    """
    Проверяет, что BOT_USERNAME совпадает с username бота,
    которому принадлежит установленный BOT_TOKEN.
    """

    if not BOT_USERNAME:
        raise RuntimeError(
            "Не задана переменная окружения BOT_USERNAME"
        )

    bot_info = await bot.get_me()
    actual_username = (bot_info.username or "").strip().lstrip("@")

    log.info(
        "Configured bot username: @%s; actual bot username: @%s",
        BOT_USERNAME,
        actual_username,
    )

    if not actual_username:
        raise RuntimeError(
            "Telegram не вернул username бота"
        )

    if actual_username.casefold() != BOT_USERNAME.casefold():
        raise RuntimeError(
            f"BOT_USERNAME указывает на @{BOT_USERNAME}, "
            f"но установленный BOT_TOKEN принадлежит "
            f"@{actual_username}. Проверь BOT_TOKEN в Render."
        )

    return BOT_USERNAME


async def cmd_giveaway(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if (
        not update.effective_user
        or update.effective_user.id != ADMIN_ID
        or not update.effective_chat
        or update.effective_chat.type != ChatType.PRIVATE
    ):
        return ConversationHandler.END

    if not CHANNEL_ID or not GROUP_ID:
        await update.effective_message.reply_text(
            "Сначала задай в Render переменную "
            "GIVEAWAY_CHANNEL_ID. CHAT_ID должен содержать ID группы."
        )
        return ConversationHandler.END

    context.user_data["gw_draft"] = {}

    await update.effective_message.reply_text(
        "Отправь текст розыгрыша. "
        "Можно сразу прикрепить фото или видео с подписью."
    )

    return POST


async def get_post(update, context):
    message = update.effective_message

    if not message:
        return POST

    draft = context.user_data.setdefault("gw_draft", {})

    draft["text"] = message.caption or message.text or ""

    if message.photo:
        draft.update(
            media_type="photo",
            media_file_id=message.photo[-1].file_id,
        )

    elif message.video:
        draft.update(
            media_type="video",
            media_file_id=message.video.file_id,
        )

    if not draft["text"].strip() and not draft.get("media_file_id"):
        await message.reply_text(
            "Нужен текст или фото/видео с подписью. Попробуй ещё раз."
        )
        return POST

    await message.reply_text(
        "Теперь отправь текст кнопки участия "
        "(например: Участвовать)."
    )

    return BUTTON


async def get_button(update, context):
    text = (update.effective_message.text or "").strip()

    if not text or len(text) > 50:
        await update.effective_message.reply_text(
            "Название кнопки должно быть от 1 до 50 символов."
        )
        return BUTTON

    context.user_data["gw_draft"]["button"] = text

    await update.effective_message.reply_text(
        "Сколько победителей выбрать? Отправь целое число от 1 до 50."
    )

    return WINNERS


async def get_winners(update, context):
    try:
        number = int((update.effective_message.text or "").strip())
    except ValueError:
        number = 0

    if not 1 <= number <= 50:
        await update.effective_message.reply_text(
            "Введи число от 1 до 50."
        )
        return WINNERS

    context.user_data["gw_draft"]["winners"] = number

    await update.effective_message.reply_text(
        "Как завершить розыгрыш? Напиши «количество» или «время»."
    )

    return MODE


async def get_mode(update, context):
    mode = (update.effective_message.text or "").strip().lower()

    if mode not in ("количество", "время"):
        await update.effective_message.reply_text(
            "Напиши «количество» или «время»."
        )
        return MODE

    context.user_data["gw_draft"]["mode"] = mode

    if mode == "количество":
        await update.effective_message.reply_text(
            "Сколько участников нужно для завершения? "
            "Введи число от 2 до 100000."
        )
    else:
        await update.effective_message.reply_text(
            "Введи дату окончания по Москве в формате "
            "ЧЧ:ММ:СС ДД.ММ.ГГГГ, например 00:00:00 01.01.2027"
        )

    return TARGET


async def get_target(update, context):
    raw = (update.effective_message.text or "").strip()
    draft = context.user_data["gw_draft"]

    now = int(datetime.now(MOSCOW).timestamp())

    if draft["mode"] == "количество":
        try:
            target = int(raw)
        except ValueError:
            target = 0

        if not 2 <= target <= 100000:
            await update.effective_message.reply_text(
                "Укажи число от 2 до 100000."
            )
            return TARGET

        end_type = "count"
        end_value = target
        end_ts = None

    else:
        try:
            dt = datetime.strptime(
                raw,
                "%H:%M:%S %d.%m.%Y",
            ).replace(tzinfo=MOSCOW)

            end_ts = int(dt.timestamp())

        except ValueError:
            end_ts = 0

        if end_ts <= now:
            await update.effective_message.reply_text(
                "Дата должна быть в будущем. "
                "Формат: ЧЧ:ММ:СС ДД.ММ.ГГГГ"
            )
            return TARGET

        end_type = "time"
        end_value = end_ts

    try:
        result = await _execute(
            """
            INSERT INTO giveaways (
                channel_id,
                post_text,
                media_type,
                media_file_id,
                button_text,
                winners_count,
                end_type,
                end_value,
                end_ts,
                status,
                created_by,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                CHANNEL_ID,
                draft["text"],
                draft.get("media_type"),
                draft.get("media_file_id"),
                draft["button"],
                draft["winners"],
                end_type,
                end_value,
                end_ts,
                "active",
                update.effective_user.id,
                now,
            ],
        )

        if getattr(result, "error", False):
            raise RuntimeError("Giveaway insert failed")

        row = await _one(
            """
            SELECT id
            FROM giveaways
            WHERE created_by=?
            ORDER BY id DESC
            LIMIT 1
            """,
            [update.effective_user.id],
        )

        if not row:
            raise RuntimeError("Could not retrieve giveaway ID")

        gid = int(row[0])

        markup = await _keyboard(
            gid,
            draft["button"],
            0,
        )

        if draft.get("media_type") == "photo":
            sent = await context.bot.send_photo(
                CHANNEL_ID,
                draft["media_file_id"],
                caption=draft["text"],
                reply_markup=markup,
            )

        elif draft.get("media_type") == "video":
            sent = await context.bot.send_video(
                CHANNEL_ID,
                draft["media_file_id"],
                caption=draft["text"],
                reply_markup=markup,
            )

        else:
            sent = await context.bot.send_message(
                CHANNEL_ID,
                draft["text"],
                reply_markup=markup,
            )

        await _execute(
            "UPDATE giveaways SET channel_message_id=? WHERE id=?",
            [sent.message_id, gid],
        )

        await update.effective_message.reply_text(
            f"✅ Розыгрыш опубликован. ID: {gid}"
        )

    except Exception:
        log.exception("Giveaway publishing failed")

        await update.effective_message.reply_text(
            "Не удалось опубликовать розыгрыш. "
            "Проверь ID канала и права бота администратора в канале."
        )

    context.user_data.pop("gw_draft", None)

    return ConversationHandler.END


async def cancel(update, context):
    context.user_data.pop("gw_draft", None)

    await update.effective_message.reply_text(
        "Создание розыгрыша отменено."
    )

    return ConversationHandler.END


def conversation_handler():
    return ConversationHandler(
        entry_points=[
            CommandHandler("giveaway", cmd_giveaway),
        ],
        states={
            POST: [
                MessageHandler(
                    filters.ChatType.PRIVATE
                    & (filters.TEXT | filters.PHOTO | filters.VIDEO)
                    & ~filters.COMMAND,
                    get_post,
                )
            ],
            BUTTON: [
                MessageHandler(
                    filters.ChatType.PRIVATE
                    & filters.TEXT
                    & ~filters.COMMAND,
                    get_button,
                )
            ],
            WINNERS: [
                MessageHandler(
                    filters.ChatType.PRIVATE
                    & filters.TEXT
                    & ~filters.COMMAND,
                    get_winners,
                )
            ],
            MODE: [
                MessageHandler(
                    filters.ChatType.PRIVATE
                    & filters.TEXT
                    & ~filters.COMMAND,
                    get_mode,
                )
            ],
            TARGET: [
                MessageHandler(
                    filters.ChatType.PRIVATE
                    & filters.TEXT
                    & ~filters.COMMAND,
                    get_target,
                )
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
        ],
        allow_reentry=True,
        name="giveaway_creation",
        persistent=False,
    )


async def start_payload(update, context):
    """Обрабатывает deep-link /start gw_<giveaway_id>_<referrer_id>."""
    args = context.args or []
    if not args or not args[0].startswith("gw_"):
        return False

    try:
        _, gid_string, ref_string = args[0].split("_", 2)
        gid = int(gid_string)
        referrer_id = int(ref_string)
        if gid <= 0 or referrer_id <= 0:
            raise ValueError("IDs must be positive")
    except (TypeError, ValueError):
        await update.effective_message.reply_text("Ссылка приглашения некорректна.")
        return True

    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return True

    giveaway = await _one(
        "SELECT id, status FROM giveaways WHERE id=?",
        [gid],
    )
    if not giveaway or giveaway[1] != "active":
        await message.reply_text("Этот розыгрыш уже завершён или не существует.")
        return True

    if user.id == referrer_id:
        try:
            username = await _get_bot_username(context.bot)
        except Exception:
            log.exception("Bot username configuration error")
            await message.reply_text(
                "Не удалось создать ссылку. Администратору нужно проверить "
                "BOT_TOKEN и BOT_USERNAME в Render."
            )
            return True

        link = f"https://t.me/{username}?start=gw_{gid}_{user.id}"
        await message.reply_text(
            "Это твоя персональная ссылка для приглашений. Отправь её друзьям.\n\n"
            "Дополнительный билет начислится, когда приглашённый подпишется на "
            "группу и канал, сам нажмёт «Участвовать» и подтвердит приглашение.\n\n"
            f"{link}"
        )
        return True

    # Не даём приглашённому заменить уже сохранённого пригласившего.
    existing_referral = await _one(
        "SELECT referrer_id FROM giveaway_referrals WHERE giveaway_id=? AND invited_id=?",
        [gid, user.id],
    )
    if existing_referral:
        await message.reply_text("Твоё приглашение уже было учтено. Повторно начислить билет нельзя.")
        return True

    # INSERT OR IGNORE + уникальный ключ (giveaway_id, invited_id):
    # у приглашённого может быть только один пригласивший на этот розыгрыш.
    await _execute(
        """INSERT OR IGNORE INTO giveaway_pending_refs
           (giveaway_id, invited_id, referrer_id, created_at)
           VALUES (?, ?, ?, ?)""",
        [gid, user.id, referrer_id, int(datetime.now(MOSCOW).timestamp())],
    )

    pending = await _one(
        "SELECT referrer_id FROM giveaway_pending_refs WHERE giveaway_id=? AND invited_id=?",
        [gid, user.id],
    )
    if not pending:
        raise RuntimeError("Pending referral was not saved")

    saved_referrer_id = int(pending[0])
    if saved_referrer_id != referrer_id:
        log.info(
            "Referral attribution already exists: giveaway=%s invited=%s referrer=%s",
            gid, user.id, saved_referrer_id,
        )

    await message.reply_text(
        "Ты перешёл по приглашению.\n\n"
        "1. Подпишись на группу и канал розыгрыша.\n"
        "2. Открой пост розыгрыша и нажми «Участвовать».\n"
        "3. Вернись сюда и нажми «Проверить приглашение».\n\n"
        "Билет будет начислен пригласившему только после выполнения всех условий.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("Проверить приглашение", callback_data=f"gw:verify:{gid}")
        ]]),
    )
    return True


async def callback(update, context):
    query = update.callback_query
    if not query or not query.data:
        return

    try:
        parts = query.data.split(":")
        if len(parts) != 3 or parts[0] != "gw":
            await query.answer()
            return
        action = parts[1]
        gid = int(parts[2])
        uid = query.from_user.id
    except (ValueError, IndexError):
        await query.answer("Некорректная команда.", show_alert=True)
        return

    try:
        row = await _one(
            """SELECT id, channel_id, channel_message_id, button_text, status,
                      winners_count
               FROM giveaways WHERE id=?""",
            [gid],
        )
        if not row:
            await query.answer("Розыгрыш не найден.", show_alert=True)
            return

        _, channel_id, message_id, button, status, _winners = row

        if status != "active":
            await query.answer("Розыгрыш уже завершён.", show_alert=True)
            return

        # Персональная ссылка участника.
        if action == "ref":
            joined = await _one(
                "SELECT 1 FROM giveaway_entries WHERE giveaway_id=? AND user_id=?",
                [gid, uid],
            )
            if not joined:
                await query.answer(
                    "Сначала нажми «Участвовать» в посте розыгрыша.",
                    show_alert=True,
                )
                return

            username = await _get_bot_username(context.bot)
            url = f"https://t.me/{username}?start=gw_{gid}_{uid}"
            log.info("Referral link created: giveaway=%s referrer=%s", gid, uid)
            await query.answer(
                "Открой чат с ботом и нажми Start, чтобы получить персональную ссылку.",
                url=url,
            )
            return

        # Приглашённый подтверждает выполнение всех условий.
        if action == "verify":
            pending = await _one(
                """SELECT referrer_id FROM giveaway_pending_refs
                   WHERE giveaway_id=? AND invited_id=?""",
                [gid, uid],
            )
            if not pending:
                already = await _one(
                    "SELECT 1 FROM giveaway_referrals WHERE giveaway_id=? AND invited_id=?",
                    [gid, uid],
                )
                if already:
                    await query.answer("Это приглашение уже засчитано. Повторное начисление невозможно.", show_alert=True)
                else:
                    await query.answer("Приглашение не найдено. Открой персональную ссылку ещё раз.", show_alert=True)
                return

            referrer_id = int(pending[0])
            if referrer_id == uid:
                await query.answer("Нельзя пригласить самого себя.", show_alert=True)
                return

            if not await _subscribed(context.bot, uid):
                await query.answer("Сначала подпишись и на группу, и на канал.", show_alert=True)
                return

            # Теперь приглашённый обязан сам стать участником розыгрыша.
            invited_entry = await _one(
                "SELECT 1 FROM giveaway_entries WHERE giveaway_id=? AND user_id=?",
                [gid, uid],
            )
            if not invited_entry:
                await query.answer(
                    "Сначала нажми «Участвовать» в посте розыгрыша, затем проверь приглашение.",
                    show_alert=True,
                )
                return

            referrer_entry = await _one(
                "SELECT 1 FROM giveaway_entries WHERE giveaway_id=? AND user_id=?",
                [gid, referrer_id],
            )
            if not referrer_entry:
                await query.answer("Пригласивший должен сначала сам участвовать в розыгрыше.", show_alert=True)
                return

            # Повторно проверяем, что розыгрыш ещё активен непосредственно перед записью.
            active = await _one("SELECT 1 FROM giveaways WHERE id=? AND status='active'", [gid])
            if not active:
                await query.answer("Розыгрыш уже завершён.", show_alert=True)
                return

            await _execute(
                """INSERT OR IGNORE INTO giveaway_referrals
                   (giveaway_id, referrer_id, invited_id, created_at)
                   VALUES (?, ?, ?, ?)""",
                [gid, referrer_id, uid, int(datetime.now(MOSCOW).timestamp())],
            )

            # Проверяем фактическое наличие строки, а не считаем INSERT успешным автоматически.
            saved = await _one(
                """SELECT referrer_id FROM giveaway_referrals
                   WHERE giveaway_id=? AND invited_id=?""",
                [gid, uid],
            )
            if not saved:
                raise RuntimeError("Referral row was not persisted")

            await _execute(
                "DELETE FROM giveaway_pending_refs WHERE giveaway_id=? AND invited_id=?",
                [gid, uid],
            )

            actual_referrer = int(saved[0])
            tickets = await _tickets(gid, actual_referrer)
            log.info(
                "Referral credited: giveaway=%s referrer=%s invited=%s tickets=%s",
                gid, actual_referrer, uid, tickets,
            )
            await query.answer("Приглашение подтверждено! Дополнительный билет начислен пригласившему.", show_alert=True)

            # Уведомление необязательное: пользователь мог ещё не запускать личный чат с ботом.
            try:
                await context.bot.send_message(
                    chat_id=actual_referrer,
                    text=f"🎟 Твоё приглашение засчитано! Теперь у тебя {tickets} билет(а/ов) в розыгрыше №{gid}.",
                )
            except Exception as exc:
                log.info("Could not notify referrer %s: %s", actual_referrer, exc)
            return

        # Участие в розыгрыше.
        if action == "join":
            if not await _subscribed(context.bot, uid):
                await query.answer("Для участия подпишись на группу и канал.", show_alert=True)
                return

            user = query.from_user
            await _execute(
                """INSERT OR IGNORE INTO giveaway_entries
                   (giveaway_id, user_id, username, full_name, joined_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [gid, uid, user.username, user.full_name, int(datetime.now(MOSCOW).timestamp())],
            )

            saved_entry = await _one(
                "SELECT 1 FROM giveaway_entries WHERE giveaway_id=? AND user_id=?",
                [gid, uid],
            )
            if not saved_entry:
                raise RuntimeError("Giveaway entry was not persisted")

            count = await _count(gid)
            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=channel_id,
                    message_id=message_id,
                    reply_markup=await _keyboard(gid, button, count),
                )
            except Exception:
                log.exception("Giveaway button update failed")

            tickets = await _tickets(gid, uid)
            log.info("Giveaway entry confirmed: giveaway=%s user=%s tickets=%s", gid, uid, tickets)
            await query.answer(f"Участие подтверждено! Твои билеты: {tickets}.", show_alert=True)
            return

        await query.answer()

    except Exception:
        log.exception("Giveaway callback failed: action=%s giveaway=%s user=%s", action, gid, uid)
        try:
            await query.answer("Произошла ошибка. Попробуй позже; администратор увидит её в логах.", show_alert=True)
        except Exception:
            pass


async def start_command(update, context):
    return await start_payload(update, context)


async def completion_job(context: ContextTypes.DEFAULT_TYPE):
    now = int(datetime.now(MOSCOW).timestamp())

    try:
        rows = await _rows(
            """
            SELECT
                id,
                channel_id,
                channel_message_id,
                winners_count,
                button_text
            FROM giveaways
            WHERE status='active'
            AND end_type='time'
            AND end_ts<=?
            """,
            [now],
        )

        for row in rows:
            await finish(context, row)

        rows = await _rows(
            """
            SELECT
                g.id,
                g.channel_id,
                g.channel_message_id,
                g.winners_count,
                g.button_text
            FROM giveaways g
            WHERE g.status='active'
            AND g.end_type='count'
            AND (
                SELECT COUNT(*)
                FROM giveaway_entries e
                WHERE e.giveaway_id=g.id
            ) >= g.end_value
            """
        )

        for row in rows:
            await finish(context, row)

    except Exception:
        log.exception(
            "Giveaway completion job failed"
        )


async def finish(context, row):
    gid, channel_id, message_id, winners_count, button = row

    entries = await _rows(
        "SELECT user_id, full_name FROM giveaway_entries WHERE giveaway_id=?",
        [gid],
    )

    # Один участник представлен количеством билетов, равным 1 + подтверждённые рефералы.
    weighted = []
    for entry in entries:
        uid = int(entry[0])
        tickets = await _tickets(gid, uid)
        weighted.extend([(uid, entry[1])] * min(tickets, 100))

    # Победители уникальны: после выбора участника все его билеты удаляются.
    winners = []
    while weighted and len(winners) < int(winners_count):
        selected = random.choice(weighted)
        winners.append(selected)
        selected_uid = selected[0]
        weighted = [item for item in weighted if item[0] != selected_uid]

    names = []
    for uid, name in winners:
        safe_name = (name or f"ID {uid}").replace("<", "").replace(">", "")
        names.append(f"• {safe_name} (ID {uid})")

    result_text = "🏆 <b>Розыгрыш завершён!</b>\n\n" + ("\n".join(names) if names else "Нет участников.")

    try:
        await context.bot.send_message(
            chat_id=channel_id,
            text=result_text,
            parse_mode="HTML",
            reply_to_message_id=message_id,
        )
        await _execute(
            "UPDATE giveaways SET status='finished' WHERE id=? AND status='active'",
            [gid],
        )
        try:
            await context.bot.edit_message_reply_markup(
                chat_id=channel_id,
                message_id=message_id,
                reply_markup=None,
            )
        except Exception:
            log.exception("Could not remove finished giveaway keyboard: giveaway=%s", gid)

        log.info("Giveaway finished: id=%s participants=%s winners=%s", gid, len(entries), len(winners))
    except Exception:
        log.exception("Giveaway result publish failed: id=%s", gid)

