
import os
import sqlite3
import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import Update, ForceReply
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ---------- تنظیمات ----------
TOKEN = os.getenv("BOT_TOKEN")
DB_PATH = os.getenv("DB_PATH", "bot.db")
TZ = ZoneInfo("Asia/Tehran")

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# مراحل موقت ساخت برنامه زمان‌بندی‌شده
# کلید: (chat_id, user_id)
sessions = {}


# ---------- دیتابیس ----------
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS groups (
                chat_id INTEGER PRIMARY KEY,
                title TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                content_type TEXT NOT NULL,
                content TEXT NOT NULL,
                caption TEXT,
                scheduled_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            )
        """)
        # اگر برنامه هنگام ارسال متوقف شده باشد، دوباره بررسی شود
        conn.execute("""
            UPDATE posts SET status='pending'
            WHERE status='sending'
        """)


# ---------- بررسی ادمین ----------
async def is_admin(context, chat_id, user_id):
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False


async def require_group_admin(update, context):
    chat = update.effective_chat
    user = update.effective_user

    if not chat or chat.type not in ("group", "supergroup"):
        await update.effective_message.reply_text(
            "این دستور را داخل گروه اجرا کن."
        )
        return False

    if not await is_admin(context, chat.id, user.id):
        await update.effective_message.reply_text(
            "فقط ادمین‌های گروه اجازه استفاده از این دستور را دارند."
        )
        return False

    return True


def registered(chat_id):
    with db() as conn:
        row = conn.execute(
            "SELECT chat_id FROM groups WHERE chat_id=?",
            (chat_id,),
        ).fetchone()
    return row is not None


# ---------- دستورات ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "سلام! من ربات زمان‌بندی پیام و پین خودکار هستم.\n\n"
        "برای شروع، من را به گروه اضافه کن و ادمین کن.\n"
        "سپس داخل گروه دستور /register را بفرست.\n\n"
        "دستورات:\n"
        "/register - ثبت گروه\n"
        "/new - ساخت برنامه جدید\n"
        "/list - مشاهده برنامه‌ها\n"
        "/cancel ID - لغو برنامه"
    )


async def register(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_group_admin(update, context):
        return

    chat = update.effective_chat

    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO groups(chat_id, title) VALUES(?, ?)",
            (chat.id, chat.title or ""),
        )

    await update.effective_message.reply_text(
        "این گروه با موفقیت ثبت شد.\n"
        "حالا ادمین‌های گروه می‌توانند با دستور /new پیام زمان‌بندی کنند."
    )


async def new_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_group_admin(update, context):
        return

    chat = update.effective_chat

    if not registered(chat.id):
        await update.effective_message.reply_text(
            "ابتدا دستور /register را در گروه اجرا کن."
        )
        return

    key = (chat.id, update.effective_user.id)
    prompt = await update.effective_message.reply_text(
        "پیام موردنظر را در پاسخ به همین پیام بفرست.\n"
        "می‌توانی متن، عکس یا ویدئو ارسال کنی.",
        reply_markup=ForceReply(selective=True),
    )

    sessions[key] = {
        "step": "content",
        "prompt_id": prompt.message_id,
        "chat_id": chat.id,
    }


async def list_posts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_group_admin(update, context):
        return

    chat_id = update.effective_chat.id

    with db() as conn:
        rows = conn.execute(
            """
            SELECT id, scheduled_at, status, content_type
            FROM posts
            WHERE chat_id=? AND status IN ('pending', 'sending')
            ORDER BY scheduled_at
            LIMIT 30
            """,
            (chat_id,),
        ).fetchall()

    if not rows:
        await update.effective_message.reply_text(
            "هیچ برنامه زمان‌بندی‌شده‌ای وجود ندارد."
        )
        return

    lines = ["برنامه‌های در انتظار ارسال:\n"]
    for row in rows:
        lines.append(
            f"شناسه: {row['id']} | "
            f"{row['content_type']} | "
            f"{row['scheduled_at']}"
        )

    await update.effective_message.reply_text("\n".join(lines))


async def cancel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_group_admin(update, context):
        return

    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text(
            "روش استفاده:\n/cancel 12"
        )
        return

    post_id = int(context.args[0])

    with db() as conn:
        result = conn.execute(
            """
            UPDATE posts SET status='cancelled'
            WHERE id=? AND chat_id=? AND status='pending'
            """,
            (post_id, update.effective_chat.id),
        )

    if result.rowcount:
        await update.effective_message.reply_text(
            f"برنامه شماره {post_id} لغو شد."
        )
    else:
        await update.effective_message.reply_text(
            "برنامه پیدا نشد یا قبلاً ارسال شده است."
        )


# ---------- دریافت محتوا ----------
def is_reply_to_prompt(message, session):
    return (
        message.reply_to_message is not None
        and message.reply_to_message.message_id == session["prompt_id"]
    )


async def save_content(update, context, content_type, content, caption=None):
    key = (update.effective_chat.id, update.effective_user.id)
    session = sessions.get(key)

    if not session or session["step"] != "content":
        return

    message = update.effective_message

    if not is_reply_to_prompt(message, session):
        return

    session["content_type"] = content_type
    session["content"] = content
    session["caption"] = caption
    session["step"] = "date"

    prompt = await message.reply_text(
        "حالا تاریخ و ساعت ارسال را به وقت تهران وارد کن.\n\n"
        "فرمت دقیق:\n"
        "YYYY-MM-DD HH:MM\n\n"
        "مثال:\n"
        "2026-11-29 20:30",
        reply_markup=ForceReply(selective=True),
    )
    session["prompt_id"] = prompt.message_id


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    key = (update.effective_chat.id, update.effective_user.id)
    session = sessions.get(key)

    if not session:
        return

    if not is_reply_to_prompt(message, session):
        return

    if session["step"] == "content":
        if not message.text:
            return

        await save_content(
            update,
            context,
            "text",
            message.text,
        )
        return

    if session["step"] == "date":
        try:
            scheduled = datetime.strptime(
                message.text.strip(), "%Y-%m-%d %H:%M"
            ).replace(tzinfo=TZ)

            if scheduled <= datetime.now(TZ):
                await message.reply_text(
                    "این زمان گذشته است. یک زمان در آینده وارد کن."
                )
                return

        except ValueError:
            await message.reply_text(
                "فرمت تاریخ اشتباه است.\n"
                "مثال صحیح: 2026-11-29 20:30"
            )
            return

        with db() as conn:
            cursor = conn.execute(
                """
                INSERT INTO posts
                (chat_id, user_id, content_type, content, caption,
                 scheduled_at, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    session["chat_id"],
                    update.effective_user.id,
                    session["content_type"],
                    session["content"],
                    session.get("caption"),
                    scheduled.isoformat(),
                    datetime.now(TZ).isoformat(),
                ),
            )
            post_id = cursor.lastrowid

        sessions.pop(key, None)

        await message.reply_text(
            f"برنامه با موفقیت ثبت شد.\n"
            f"شناسه: {post_id}\n"
            f"زمان ارسال: {scheduled.strftime('%Y-%m-%d %H:%M')}\n"
            "پس از ارسال، ربات پیام را پین می‌کند."
        )


async def receive_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message

    if message.photo:
        file_id = message.photo[-1].file_id
        await save_content(
            update, context, "photo", file_id, message.caption
        )

    elif message.video:
        file_id = message.video.file_id
        await save_content(
            update, context, "video", file_id, message.caption
        )


# ---------- ارسال و پین ----------
async def publish_post(context, row):
    chat_id = row["chat_id"]
    content_type = row["content_type"]
    content = row["content"]
    caption = row["caption"]

    if content_type == "text":
        sent = await context.bot.send_message(
            chat_id=chat_id,
            text=content,
        )

    elif content_type == "photo":
        sent = await context.bot.send_photo(
            chat_id=chat_id,
            photo=content,
            caption=caption or None,
        )

    elif content_type == "video":
        sent = await context.bot.send_video(
            chat_id=chat_id,
            video=content,
            caption=caption or None,
        )

    else:
        raise ValueError("نوع محتوا پشتیبانی نمی‌شود")

    await context.bot.pin_chat_message(
        chat_id=chat_id,
        message_id=sent.message_id,
        disable_notification=True,
    )


async def scheduler(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(TZ).isoformat()

    with db() as conn:
        rows = conn.execute(
            """
            SELECT * FROM posts
            WHERE status='pending' AND scheduled_at<=?
            ORDER BY scheduled_at
            LIMIT 10
            """,
            (now,),
        ).fetchall()

        for row in rows:
            changed = conn.execute(
                """
                UPDATE posts SET status='sending'
                WHERE id=? AND status='pending'
                """,
                (row["id"],),
            )
            if changed.rowcount == 0:
                continue

            try:
                await publish_post(context, row)

                conn.execute(
                    "UPDATE posts SET status='sent' WHERE id=?",
                    (row["id"],),
                )

                log.info("Post %s sent and pinned", row["id"])

            except Exception as error:
                log.exception("Failed to publish post %s", row["id"])

                conn.execute(
                    "UPDATE posts SET status='failed' WHERE id=?",
                    (row["id"],),
                )

                try:
                    await context.bot.send_message(
                        chat_id=row["chat_id"],
                        text=(
                            f"ارسال یا پین برنامه شماره {row['id']} "
                            f"با خطا مواجه شد.\n"
                            f"خطا: {str(error)[:700]}"
                        ),
                    )
                except Exception:
                    pass


# ---------- راه‌اندازی ----------
async def post_init(application: Application):
    init_db()
    application.job_queue.run_repeating(
        scheduler,
        interval=10,
        first=5,
        name="post_scheduler",
    )
    log.info("Bot started. Timezone: Asia/Tehran")


def main():
    if not TOKEN:
        raise RuntimeError("متغیر محیطی BOT_TOKEN تنظیم نشده است.")

    application = (
        Application.builder()
        .token(TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("register", register))
    application.add_handler(CommandHandler("new", new_post))
    application.add_handler(CommandHandler("list", list_posts))
    application.add_handler(CommandHandler("cancel", cancel_post))

    application.add_handler(
        MessageHandler(filters.PHOTO | filters.VIDEO, receive_media)
    )
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, receive_text)
    )

    application.run_polling()


if __name__ == "__main__":
    main()
