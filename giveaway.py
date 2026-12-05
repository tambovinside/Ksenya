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

# Username бота без @
BOT_USERNAME = os.getenv("BOT_USERNAME", "Tambov_aiBot").strip().lstrip("@")

POST, BUTTON, WINNERS, MODE, TARGET = range(5)


async def init_db():
    await db._exec_required("""CREATE TABLE IF NOT EXISTS giveaways (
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
    )""")

    await db._exec_required("""CREATE TABLE IF NOT EXISTS giveaway_entries (
        giveaway_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        username TEXT,
        full_name TEXT,
        joined_at INTEGER NOT NULL,
        PRIMARY KEY (giveaway_id, user_id)
    )""")

    await db._exec_required("""CREATE TABLE IF NOT EXISTS giveaway_referrals (
        giveaway_id INTEGER NOT NULL,
        referrer_id INTEGER NOT NULL,
        invited_id INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (giveaway_id, invited_id)
    )""")

    await db._exec_required("""CREATE TABLE IF NOT EXISTS giveaway_pending_refs (
        giveaway_id INTEGER NOT NULL,
        invited_id INTEGER NOT NULL,
        referrer_id INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (giveaway_id, invited_id)
    )""")


async def _rows(sql, params=None):
    result = await db._exec(sql, params or [])

    if getattr(result, "error", False):
        raise RuntimeError("Database query failed")

    return result.rows


async def _one(sql, params=None):
    rows = await _rows(sql, params)
    return rows[0] if rows else None


async def _member(bot, chat_id, user_id):
    if not chat_id:
        log.error("Giveaway chat ID is not configured")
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
    if not await _member(bot, GROUP_ID, user_id):
        return False

    return await _member(bot, CHANNEL_ID, user_id)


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
    return InlineKeyboardMarkup([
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
    ])


async def cmd_giveaway(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat

    if (
        not user
        or not chat
        or user.id != ADMIN_ID
        or chat.type != ChatType.PRIVATE
    ):
        return ConversationHandler.END

    if not CHANNEL_ID or not GROUP_ID:
        await update.effective_message.reply_text(
            "Сначала задай в Render переменные "
            "GIVEAWAY_CHANNEL_ID и CHAT_ID."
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
        "Теперь отправь текст кнопки участия (например: Участвовать)."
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
        result = await db._exec(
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
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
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
            raise RuntimeError("Could not insert giveaway")

        row = await _one(
            """
            SELECT id FROM giveaways
            WHERE created_by=?
            ORDER BY id DESC LIMIT 1
            """,
            [update.effective_user.id],
        )

        if not row:
            raise RuntimeError("Giveaway ID was not found")

        gid = int(row[0])

        markup = await _keyboard(
            gid,
            draft["button"],
            0,
        )

        if draft.get("media_type") == "photo":
            sent = await context.bot.send_photo(
                chat_id=CHANNEL_ID,
                photo=draft["media_file_id"],
                caption=draft["text"],
                reply_markup=markup,
            )

        elif draft.get("media_type") == "video":
            sent = await context.bot.send_video(
                chat_id=CHANNEL_ID,
                video=draft["media_file_id"],
                caption=draft["text"],
                reply_markup=markup,
            )

        else:
            sent = await context.bot.send_message(
                chat_id=CHANNEL_ID,
                text=draft["text"],
                reply_markup=markup,
            )

        await db._exec(
            """
            UPDATE giveaways
            SET channel_message_id=?
            WHERE id=?
            """,
            [sent.message_id, gid],
        )

        await update.effective_message.reply_text(
            f"✅ Розыгрыш опубликован. ID: {gid}"
        )

    except Exception:
        log.exception("Giveaway publish failed")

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
            CommandHandler("giveaway", cmd_giveaway)
        ],

        states={
            POST: [
                MessageHandler(
                    filters.ChatType.PRIVATE
                    & (
                        filters.TEXT
                        | filters.PHOTO
                        | filters.VIDEO
                    )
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
            CommandHandler("cancel", cancel)
        ],

        allow_reentry=True,
        name="giveaway_creation",
        persistent=False,
    )


async def _referral_link(gid, user_id):
    username = BOT_USERNAME

    if not username:
        raise ValueError("BOT_USERNAME is empty")

    return (
        f"https://t.me/{username}"
        f"?start=gw_{gid}_{user_id}"
    )


async def start_payload(update, context):
    args = context.args or []

    if not args or not args[0].startswith("gw_"):
        return False

    try:
        _, gid_text, ref_text = args[0].split("_", 2)

        gid = int(gid_text)
        referrer_id = int(ref_text)

    except (TypeError, ValueError):
        await update.effective_message.reply_text(
            "Ссылка приглашения некорректна."
        )
        return True

    user = update.effective_user
    message = update.effective_message

    if not user or not message:
        return True

    row = await _one(
        """
        SELECT id FROM giveaways
        WHERE id=? AND status='active'
        """,
        [gid],
    )

    if not row:
        await message.reply_text(
            "Этот розыгрыш уже завершён или не существует."
        )
        return True

    if user.id == referrer_id:
        link = await _referral_link(gid, user.id)

        await message.reply_text(
            "Вот твоя персональная ссылка для приглашений:\n"
            "Отправь её друзьям. Дополнительный билет начислится, "
            "когда приглашённый вступит в группу и канал "
            "и нажмёт «Проверить приглашение».\n\n"
            f"{link}"
        )

        return True

    await db._exec(
        """
        INSERT OR IGNORE INTO giveaway_pending_refs
        (giveaway_id, invited_id, referrer_id, created_at)
        VALUES (?,?,?,?)
        """,
        [
            gid,
            user.id,
            referrer_id,
            int(datetime.now(MOSCOW).timestamp()),
        ],
    )

    await message.reply_text(
        "Ты перешёл по приглашению. Вступи в группу и канал розыгрыша, "
        "затем нажми «Проверить приглашение».",

        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "Проверить приглашение",
                    callback_data=f"gw:verify:{gid}",
                )
            ]
        ]),
    )

    return True


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not query or not query.data:
        return

    try:
        prefix, action, gid_text = query.data.split(":", 2)

        if prefix != "gw":
            await query.answer()
            return

        gid = int(gid_text)

    except (TypeError, ValueError):
        await query.answer(
            "Некорректная кнопка.",
            show_alert=True,
        )
        return

    uid = query.from_user.id

    try:
        row = await _one(
            """
            SELECT
                id,
                channel_id,
                channel_message_id,
                button_text,
                status,
                winners_count
            FROM giveaways
            WHERE id=?
            """,
            [gid],
        )

    except Exception:
        log.exception("Could not load giveaway %s", gid)

        await query.answer(
            "Ошибка базы данных. Попробуй позже.",
            show_alert=True,
        )
        return

    if not row:
        await query.answer(
            "Розыгрыш не найден.",
            show_alert=True,
        )
        return

    (
        _,
        channel_id,
        message_id,
        button_text,
        status,
        winners_count,
    ) = row

    # ПОВЫШЕНИЕ ШАНСОВ
    if action == "ref":

        if status != "active":
            await query.answer(
                "Розыгрыш завершён.",
                show_alert=True,
            )
            return

        try:
            bot_info = await context.bot.get_me()

            username = (
                bot_info.username or BOT_USERNAME
            ).strip().lstrip("@")

            if not username:
                log.error("Giveaway bot username is missing")

                await query.answer(
                    "Не задан username бота. Проверь BOT_USERNAME.",
                    show_alert=True,
                )
                return

            url = (
                f"https://t.me/{username}"
                f"?start=gw_{gid}_{uid}"
            )

            log.info(
                "Giveaway referral link: %s",
                url,
            )

            await query.answer(
                "Открой бота по ссылке и нажми Start, "
                "чтобы получить свою персональную ссылку.",
                url=url,
            )

        except Exception:
            log.exception(
                "Could not open referral deep link"
            )

            try:
                await query.answer(
                    "Не удалось открыть ссылку. Попробуй ещё раз.",
                    show_alert=True,
                )
            except Exception:
                log.exception(
                    "Could not answer referral callback"
                )

        return

    # ПРОВЕРКА ПРИГЛАШЕНИЯ
    if action == "verify":

        pending = await _one(
            """
            SELECT referrer_id
            FROM giveaway_pending_refs
            WHERE giveaway_id=? AND invited_id=?
            """,
            [gid, uid],
        )

        if not pending:
            await query.answer(
                "Приглашение не найдено. Открой ссылку ещё раз.",
                show_alert=True,
            )
            return

        if not await _subscribed(context.bot, uid):
            await query.answer(
                "Сначала вступи и в группу, и в канал.",
                show_alert=True,
            )
            return

        referrer_id = int(pending[0])

        if referrer_id == uid:
            await query.answer(
                "Нельзя засчитать приглашение самому себе.",
                show_alert=True,
            )
            return

        referrer_entry = await _one(
            """
            SELECT user_id
            FROM giveaway_entries
            WHERE giveaway_id=? AND user_id=?
            """,
            [gid, referrer_id],
        )

        if not referrer_entry:
            await query.answer(
                "Пригласивший должен сначала сам участвовать в розыгрыше.",
                show_alert=True,
            )
            return

        await db._exec(
            """
            INSERT OR IGNORE INTO giveaway_referrals
            (giveaway_id, referrer_id, invited_id, created_at)
            VALUES (?,?,?,?)
            """,
            [
                gid,
                referrer_id,
                uid,
                int(datetime.now(MOSCOW).timestamp()),
            ],
        )

        await db._exec(
            """
            DELETE FROM giveaway_pending_refs
            WHERE giveaway_id=? AND invited_id=?
            """,
            [gid, uid],
        )

        tickets = await _tickets(gid, referrer_id)

        await query.answer(
            f"Приглашение подтверждено! "
            f"У пригласившего теперь билетов: {tickets}.",
            show_alert=True,
        )

        return

    # УЧАСТИЕ В РОЗЫГРЫШЕ
    if action == "join":

        if status != "active":
            await query.answer(
                "Розыгрыш уже завершён.",
                show_alert=True,
            )
            return

        if not await _subscribed(context.bot, uid):
            await query.answer(
                "Для участия подпишись на группу и канал.",
                show_alert=True,
            )
            return

        user = query.from_user

        await db._exec(
            """
            INSERT OR IGNORE INTO giveaway_entries
            (giveaway_id, user_id, username, full_name, joined_at)
            VALUES (?,?,?,?,?)
            """,
            [
                gid,
                uid,
                user.username,
                user.full_name,
                int(datetime.now(MOSCOW).timestamp()),
            ],
        )

        count = await _count(gid)

        if channel_id and message_id:
            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=channel_id,
                    message_id=message_id,
                    reply_markup=await _keyboard(
                        gid,
                        button_text,
                        count,
                    ),
                )

            except Exception:
                log.exception(
                    "Giveaway button update failed"
                )

        tickets = await _tickets(gid, uid)

        await query.answer(
            f"Участие подтверждено! Твои билеты: {tickets}.",
            show_alert=True,
        )

        return

    await query.answer(
        "Неизвестное действие.",
        show_alert=True,
    )


async def start_command(update, context):
    return await start_payload(update, context)


async def completion_job(context: ContextTypes.DEFAULT_TYPE):
    now = int(datetime.now(MOSCOW).timestamp())

    try:
        time_rows = await _rows(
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

        for row in time_rows:
            await finish(context, row)

        count_rows = await _rows(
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

        for row in count_rows:
            await finish(context, row)

    except Exception:
        log.exception(
            "Giveaway completion job failed"
        )


async def finish(context: ContextTypes.DEFAULT_TYPE, row):
    gid, channel_id, message_id, winners_count, button_text = row

    entries = await _rows(
        """
        SELECT user_id, full_name
        FROM giveaway_entries
        WHERE giveaway_id=?
        """,
        [gid],
    )

    weighted = []

    for entry in entries:
        user_id = int(entry[0])
        ticket_count = await _tickets(gid, user_id)

        weighted.extend(
            [(user_id, entry[1])] * min(ticket_count, 100)
        )

    winners = []

    while weighted and len(winners) < int(winners_count):
        picked = random.choice(weighted)

        # Удаляем билеты выбранного пользователя,
        # чтобы один человек не выиграл дважды.
        weighted = [
            item for item in weighted
            if item[0] != picked[0]
        ]

        winners.append(picked)

    names = []

    for user_id, full_name in winners:
        safe_name = (
            full_name or f"ID {user_id}"
        ).replace("<", "").replace(">", "")

        names.append(
            f"• {safe_name} (ID {user_id})"
        )

    result_text = (
        "🏆 <b>Розыгрыш завершён!</b>\n\n"
        + (
            "\n".join(names)
            if names
            else "Нет участников."
        )
    )

    try:
        await context.bot.send_message(
            chat_id=channel_id,
            text=result_text,
            parse_mode="HTML",
            reply_to_message_id=message_id,
        )

        await context.bot.edit_message_reply_markup(
            chat_id=channel_id,
            message_id=message_id,
            reply_markup=None,
        )

        await db._exec(
            """
            UPDATE giveaways
            SET status='finished'
            WHERE id=? AND status='active'
            """,
            [gid],
        )

    except Exception:
        log.exception(
            "Giveaway result publish failed"
        )
