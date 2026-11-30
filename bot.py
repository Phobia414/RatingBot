import asyncio
import json
import logging
import os
from collections import defaultdict

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv

load_dotenv()

# ===================== КОНФИГ =====================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0"))
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
DB_PATH = os.getenv("DB_PATH", "ratings.db")
# ==================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("rating_bot")

# ===================== БУФЕР АЛЬБОМОВ =====================
album_buffer: dict[str, list[Message]] = defaultdict(list)
album_tasks: dict[str, asyncio.Task] = {}

# ===================== РОУТЕРЫ =====================
main_router = Router(name="main")
admin_router = Router(name="admin")
rating_router = Router(name="rating")
form_router = Router(name="form")
suggest_router = Router(name="suggest")
fallback_router = Router(name="fallback")


# ===================== FSM =====================
class AdminForm(StatesGroup):
    name = State()
    age = State()
    experience = State()
    why = State()
    contact = State()
    confirm = State()


class SuggestionForm(StatesGroup):
    content = State()


# ===================== БАЗА =====================
async def init_db() -> None:
    db_dir = os.path.dirname(os.path.abspath(DB_PATH))
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS ratings (
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                rating     INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (channel_id, message_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS known_users (
                user_id    INTEGER PRIMARY KEY,
                username   TEXT,
                first_name TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS trusted_admins (
                user_id  INTEGER PRIMARY KEY,
                added_by INTEGER NOT NULL,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS applications (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER NOT NULL,
                data       TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS suggestions (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER NOT NULL,
                chat_id    INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        await db.commit()


async def get_recipients() -> list[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT user_id FROM trusted_admins") as cur:
            rows = await cur.fetchall()
    return [r[0] for r in rows] if rows else list(ADMIN_IDS)


# ===================== БАЗОВАЯ КЛАВИАТУРА (БЕЗ КОММЕНТАРИЕВ) =====================
def get_rating_keyboard(channel_id: int, message_id: int, comment_url: str | None = None) -> InlineKeyboardMarkup:
    """Создает клавиатуру. Если передана ссылка на комменты - добавляет кнопку."""
    stars = [
        InlineKeyboardButton(
            text=f"{i}⭐", callback_data=f"r:{channel_id}:{message_id}:{i}"
        )
        for i in range(1, 6)
    ]

    avg_btn = InlineKeyboardButton(
        text="📊 Средняя оценка",
        callback_data=f"avg:{channel_id}:{message_id}",
    )

    keyboard_rows = [stars, [avg_btn]]

    if comment_url:
        comment_btn = InlineKeyboardButton(text="💬 Комментарии", url=comment_url)
        keyboard_rows.append([comment_btn])

    return InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


# ===================== ФОНОВОЕ ДОБАВЛЕНИЕ КОММЕНТАРИЕВ =====================
async def add_comments_button_later(bot: Bot, channel_id: int, message_id: int) -> None:
    """Ждет 2 секунды, получает ссылку на тред и обновляет клавиатуру."""
    await asyncio.sleep(2)  # Даем Telegram время создать тред

    try:
        # Пытаемся получить "корневое" сообщение в группе обсуждений
        discussion_msg = await bot.get_discussion_message(
            chat_id=channel_id,
            message_id=message_id
        )

        if discussion_msg.chat.username:
            comment_url = f"https://t.me/{discussion_msg.chat.username}/{discussion_msg.message_id}?thread={discussion_msg.message_id}"
        else:
            chat_id_str = str(discussion_msg.chat.id)
            if chat_id_str.startswith("-100"):
                chat_id_str = chat_id_str[4:]
            comment_url = f"https://t.me/c/{chat_id_str}/{discussion_msg.message_id}?thread={discussion_msg.message_id}"

        # Обновляем клавиатуру: теперь с кнопкой комментариев
        kb = get_rating_keyboard(channel_id, message_id, comment_url)
        await bot.edit_message_reply_markup(
            chat_id=channel_id,
            message_id=message_id,
            reply_markup=kb,
        )
        log.info(f"Кнопка комментариев успешно добавлена к посту {message_id}")

    except Exception as e:
        log.warning(f"Не удалось добавить кнопку комментариев к {message_id}: {e}")


def main_menu_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💡 Предложить флуд для обзора",
                    url=f"https://t.me/{bot_username}?start=suggest",
                )
            ],
            [
                InlineKeyboardButton(
                    text="👑 Анкета в администрацию",
                    url=f"https://t.me/{bot_username}?start=admin_app",
                )
            ],
        ]
    )


# ===================== MIDDLEWARE =====================
async def track_user_middleware(handler, event, data):
    user = getattr(event, "from_user", None)
    if user and not user.is_bot:
        try:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    """
                    INSERT INTO known_users (user_id, username, first_name, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username   = excluded.username,
                        first_name = excluded.first_name,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (user.id, user.username, user.first_name),
                )
                await db.commit()
        except Exception as e:
            log.warning(f"track_user failed: {e}")
    return await handler(event, data)


# ===================== /start /cancel /help =====================
async def _start_admin_form(message: Message, state: FSMContext) -> None:
    await state.set_state(AdminForm.name)
    await message.answer(
        "📋 <b>Анкета в администрацию</b>\n\n"
        "Отвечайте на вопросы по одному. /cancel — отмена.\n\n"
        "1️⃣ Как вас зовут (имя или ник)?"
    )


async def _start_suggestion(message: Message, state: FSMContext) -> None:
    await state.set_state(SuggestionForm.content)
    await message.answer(
        "💡 <b>Предложка флуда для обзора</b>\n\n"
        "Пришлите сюда <b>одно сообщение</b> — текст, фото, видео или гиф — "
        "с описанием флуда, который хотите предложить для обзора.\n"
        "📎 Можно отправить <b>альбом</b> (несколько фото/видео сразу) — "
        "он уйдёт админам как один альбом.\n\n"
        "/cancel — отмена."
    )


@main_router.message(Command("start"))
async def cmd_start(
        message: Message,
        command: CommandObject,
        state: FSMContext,
        bot: Bot,
) -> None:
    await state.clear()
    args = (command.args or "").strip().lower()

    if args == "admin_app":
        await _start_admin_form(message, state)
        return
    if args == "suggest":
        await _start_suggestion(message, state)
        return

    me = await bot.get_me()
    await message.answer(
        "👋 <b>Добро пожаловать!</b>\n\n"
        "Этот бот:\n"
        "⭐ принимает оценки постов в канале,\n"
        "💡 собирает предложки флудов для обзоров,\n"
        "👑 принимает анкеты в администрацию.\n\n"
        "Выберите действие:",
        reply_markup=main_menu_keyboard(me.username),
    )


@main_router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    if await state.get_state() is None:
        await message.answer("Нечего отменять. /start — главное меню.")
        return
    await state.clear()
    await message.answer("❌ Отменено. /start — главное меню.")


@main_router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "<b>Команды:</b>\n"
        "/start — главное меню\n"
        "/cancel — отменить заполнение формы\n"
        "/help — справка\n\n"
        "<b>Для админов:</b>\n"
        "/trust @username — добавить доверенного админа\n"
        "/untrust @username — снять\n"
        "/trusted — список доверенных"
    )


# ===================== /trust /untrust /trusted =====================
@admin_router.message(Command("trust"))
async def cmd_trust(message: Message, command: CommandObject) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    arg = (command.args or "").strip().lstrip("@")
    if not arg:
        await message.answer("Использование: <code>/trust @username</code>")
        return

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
                "SELECT user_id FROM known_users WHERE LOWER(username) = LOWER(?)",
                (arg,),
        ) as cur:
            row = await cur.fetchone()

    if not row:
        await message.answer(
            f"❌ Пользователь @{arg} ещё не писал боту.\n"
            "Попросите его нажать /start, затем повторите."
        )
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO trusted_admins (user_id, added_by) VALUES (?, ?)",
            (row[0], message.from_user.id),
        )
        await db.commit()

    await message.answer(f"✅ @{arg} теперь получает анкеты и предложки.")


@admin_router.message(Command("untrust"))
async def cmd_untrust(message: Message, command: CommandObject) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    arg = (command.args or "").strip().lstrip("@")
    if not arg:
        await message.answer("Использование: <code>/untrust @username</code>")
        return

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
                "SELECT user_id FROM known_users WHERE LOWER(username) = LOWER(?)",
                (arg,),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            await message.answer(f"❌ @{arg} не найден.")
            return
        await db.execute(
            "DELETE FROM trusted_admins WHERE user_id = ?", (row[0],)
        )
        await db.commit()

    await message.answer(f"🗑 @{arg} больше не получает анкеты.")


@admin_router.message(Command("trusted"))
async def cmd_trusted(message: Message) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
                "SELECT ta.user_id, ku.username, ku.first_name "
                "FROM trusted_admins ta "
                "LEFT JOIN known_users ku ON ku.user_id = ta.user_id "
                "ORDER BY ta.added_at"
        ) as cur:
            rows = await cur.fetchall()

    if not rows:
        await message.answer(
            "Доверенных админов нет — анкеты идут главным ADMIN_IDS."
        )
        return

    lines = ["<b>Доверенные админы:</b>"]
    for uid, username, first_name in rows:
        handle = f"@{username}" if username else f"<code>{uid}</code>"
        lines.append(f"• {first_name or '—'} ({handle})")
    await message.answer("\n".join(lines))


# ===================== ПУБЛИКАЦИЯ =====================
def _is_not_command(message: Message) -> bool:
    return not (message.text and message.text.startswith("/"))


@admin_router.message(
    F.chat.type == "private",
    F.from_user.id.in_(ADMIN_IDS),
    StateFilter(None),
    _is_not_command,
)
async def admin_publish(message: Message, bot: Bot) -> None:
    if message.media_group_id:
        mgid = message.media_group_id
        album_buffer[f"pub:{mgid}"].append(message)
        if f"pub:{mgid}" not in album_tasks:
            album_tasks[f"pub:{mgid}"] = asyncio.create_task(_flush_admin_album(mgid, bot))
        return

    try:
        sent = await bot.copy_message(
            chat_id=CHANNEL_ID,
            from_chat_id=message.chat.id,
            message_id=message.message_id,
        )
    except Exception as e:
        await message.answer(f"❌ Не удалось опубликовать: {e}")
        return

    try:
        # 1. Мгновенно ставим базовые кнопки (без комментариев)
        kb = get_rating_keyboard(CHANNEL_ID, sent.message_id)
        await bot.edit_message_reply_markup(
            chat_id=CHANNEL_ID,
            message_id=sent.message_id,
            reply_markup=kb,
        )
        # 2. Запускаем фоновую задачу на добавление комментариев
        asyncio.create_task(add_comments_button_later(bot, CHANNEL_ID, sent.message_id))

    except Exception as e:
        await message.answer(f"⚠️ Опубликовано, но кнопки не добавились: {e}")
        return

    await message.answer(f"✅ Опубликовано. Message ID: <code>{sent.message_id}</code>")


async def _flush_admin_album(mgid: str, bot: Bot) -> None:
    key = f"pub:{mgid}"
    await asyncio.sleep(1.5)

    messages = album_buffer.pop(key, [])
    album_tasks.pop(key, None)
    if not messages:
        return

    messages.sort(key=lambda m: m.message_id)
    chat_id = messages[0].chat.id
    message_ids = [m.message_id for m in messages]

    try:
        sent_ids = await bot.copy_messages(
            chat_id=CHANNEL_ID,
            from_chat_id=chat_id,
            message_ids=message_ids,
        )
    except Exception as e:
        await bot.send_message(chat_id, f"❌ Не удалось опубликовать альбом: {e}")
        return

    first = sent_ids[0]
    try:
        # 1. Мгновенно ставим базовые кнопки
        kb = get_rating_keyboard(CHANNEL_ID, first.message_id)
        await bot.edit_message_reply_markup(
            chat_id=CHANNEL_ID,
            message_id=first.message_id,
            reply_markup=kb,
        )
        # 2. Фоновая задача для комментариев
        asyncio.create_task(add_comments_button_later(bot, CHANNEL_ID, first.message_id))

    except Exception as e:
        await bot.send_message(chat_id, f"⚠️ Альбом опубликован, но кнопки не добавились: {e}")
        return

    await bot.send_message(
        chat_id,
        f"✅ Альбом опубликован ({len(message_ids)} файлов). "
        f"Message ID первого: <code>{first.message_id}</code>",
    )


# ===================== ОЦЕНКИ =====================
@rating_router.callback_query(F.data.startswith("r:"))
async def cb_rate(call: CallbackQuery) -> None:
    try:
        _, ch, mid, r = call.data.split(":")
        channel_id, message_id, rating = int(ch), int(mid), int(r)
    except (ValueError, AttributeError):
        await call.answer("Ошибка данных", show_alert=True)
        return

    if not 1 <= rating <= 5:
        await call.answer("Оценка должна быть 1–5", show_alert=True)
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO ratings (channel_id, message_id, user_id, rating)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(channel_id, message_id, user_id)
            DO UPDATE SET rating = excluded.rating,
                          updated_at = CURRENT_TIMESTAMP
            """,
            (channel_id, message_id, call.from_user.id, rating),
        )
        await db.commit()

    await call.answer(f"Ваша оценка: {rating}⭐ сохранена")


@rating_router.callback_query(F.data.startswith("avg:"))
async def cb_avg(call: CallbackQuery) -> None:
    try:
        _, ch, mid = call.data.split(":")
        channel_id, message_id = int(ch), int(mid)
    except (ValueError, AttributeError):
        await call.answer("Ошибка данных", show_alert=True)
        return

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
                "SELECT AVG(rating), COUNT(*) FROM ratings "
                "WHERE channel_id = ? AND message_id = ?",
                (channel_id, message_id),
        ) as cur:
            avg, cnt = await cur.fetchone()

    if not cnt:
        await call.answer("Пока нет оценок. Станьте первым! ⭐", show_alert=True)
        return

    await call.answer(
        f"Средняя оценка: {avg:.2f}\nВсего голосов: {cnt}",
        show_alert=True,
    )


# ===================== АНКЕТА =====================
@form_router.message(AdminForm.name)
async def form_name(message: Message, state: FSMContext) -> None:
    if not message.text or message.text.startswith("/"):
        await message.answer("Пожалуйста, ответьте текстом или /cancel.")
        return
    text = message.text.strip()
    if len(text) > 100:
        await message.answer("Слишком длинно (макс. 100 символов).")
        return
    await state.update_data(name=text)
    await state.set_state(AdminForm.age)
    await message.answer("2️⃣ Ваш возраст?")


@form_router.message(AdminForm.age)
async def form_age(message: Message, state: FSMContext) -> None:
    if not message.text or message.text.startswith("/"):
        await message.answer("Пожалуйста, ответьте текстом или /cancel.")
        return
    text = message.text.strip()
    if not text.isdigit() or not (5 <= int(text) <= 100):
        await message.answer("Введите возраст числом (5–100).")
        return
    await state.update_data(age=text)
    await state.set_state(AdminForm.experience)
    await message.answer("3️⃣ Был ли опыт в администрации флудов/каналов? Кратко.")


@form_router.message(AdminForm.experience)
async def form_experience(message: Message, state: FSMContext) -> None:
    if not message.text or message.text.startswith("/"):
        await message.answer("Пожалуйста, ответьте текстом или /cancel.")
        return
    await state.update_data(experience=message.text.strip())
    await state.set_state(AdminForm.why)
    await message.answer("4️⃣ Почему вы хотите стать администратором?")


@form_router.message(AdminForm.why)
async def form_why(message: Message, state: FSMContext) -> None:
    if not message.text or message.text.startswith("/"):
        await message.answer("Пожалуйста, ответьте текстом или /cancel.")
        return
    await state.update_data(why=message.text.strip())
    await state.set_state(AdminForm.contact)
    await message.answer(
        "5️⃣ Контакт для связи (телеграм/почта/другое).\n"
        "Можно /skip — пропустить."
    )


@form_router.message(AdminForm.contact)
async def form_contact(message: Message, state: FSMContext) -> None:
    if message.text and message.text.strip() == "/skip":
        contact = "—"
    elif not message.text or message.text.startswith("/"):
        await message.answer("Введите контакт текстом, /skip или /cancel.")
        return
    else:
        contact = message.text.strip()

    await state.update_data(contact=contact)
    data = await state.get_data()

    summary = (
        "📋 <b>Ваша анкета:</b>\n\n"
        f"1️⃣ Имя: {data['name']}\n"
        f"2️⃣ Возраст: {data['age']}\n"
        f"3️⃣ Опыт: {data['experience']}\n"
        f"4️⃣ Почему: {data['why']}\n"
        f"5️⃣ Контакт: {contact}\n\n"
        "Всё верно? Отправляем?"
    )
    await state.set_state(AdminForm.confirm)
    await message.answer(
        summary,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Отправить", callback_data="form:send"),
                    InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel"),
                ]
            ]
        ),
    )


@form_router.callback_query(AdminForm.confirm, F.data == "form:cancel")
async def form_cancel_cb(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    try:
        await call.message.edit_text("❌ Анкета отменена.")
    except Exception:
        pass
    await call.answer()


@form_router.callback_query(AdminForm.confirm, F.data == "form:send")
async def form_send_cb(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    if not data.get("name"):
        await call.answer("Анкета устарела. /start", show_alert=True)
        await state.clear()
        return

    recipients = await get_recipients()
    text = (
        "📋 <b>Новая анкета в администрацию</b>\n\n"
        f"👤 {call.from_user.full_name} "
        f"(@{call.from_user.username or 'без username'})\n"
        f"🆔 <code>{call.from_user.id}</code>\n\n"
        f"1️⃣ Имя: {data['name']}\n"
        f"2️⃣ Возраст: {data['age']}\n"
        f"3️⃣ Опыт: {data['experience']}\n"
        f"4️⃣ Почему: {data['why']}\n"
        f"5️⃣ Контакт: {data.get('contact', '—')}\n"
    )

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO applications (user_id, data) VALUES (?, ?)",
            (call.from_user.id, json.dumps(data, ensure_ascii=False)),
        )
        await db.commit()

    ok = 0
    for uid in recipients:
        try:
            await bot.send_message(uid, text)
            ok += 1
        except Exception as e:
            log.warning(f"application → {uid} failed: {e}")

    await state.clear()
    try:
        await call.message.edit_text(
            f"✅ Анкета отправлена ({ok}/{len(recipients)}). Спасибо!"
        )
    except Exception:
        await call.message.answer(
            f"✅ Анкета отправлена ({ok}/{len(recipients)}). Спасибо!"
        )
    await call.answer()


# ===================== ПРЕДЛОЖКА =====================
SUPPORTED_FIELDS = (
    "text", "photo", "video", "animation", "document",
    "voice", "audio", "video_note", "sticker",
)


@suggest_router.message(SuggestionForm.content)
async def process_suggestion(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.text and message.text.startswith("/"):
        await message.answer("Пришлите текст/медиа или /cancel для отмены.")
        return

    if message.media_group_id:
        mgid = message.media_group_id
        album_buffer[f"sug:{mgid}"].append(message)
        if f"sug:{mgid}" not in album_tasks:
            album_tasks[f"sug:{mgid}"] = asyncio.create_task(_flush_suggestion_album(mgid, bot, state))
        return

    if not any(getattr(message, f, None) for f in SUPPORTED_FIELDS):
        await message.answer(
            "⚠️ Не могу распознать содержимое. "
            "Пришлите текст, фото, видео или гиф."
        )
        return

    await _send_single_suggestion(message, bot, state)


async def _flush_suggestion_album(mgid: str, bot: Bot, state: FSMContext) -> None:
    key = f"sug:{mgid}"
    await asyncio.sleep(1.5)

    messages = album_buffer.pop(key, [])
    album_tasks.pop(key, None)
    if not messages:
        return

    messages.sort(key=lambda m: m.message_id)
    chat_id = messages[0].chat.id
    message_ids = [m.message_id for m in messages]
    user = messages[0].from_user

    recipients = await get_recipients()
    if not recipients:
        await bot.send_message(chat_id, "⚠️ Нет получателей предложек.")
        await state.clear()
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO suggestions (user_id, chat_id, message_id) VALUES (?, ?, ?)",
            (user.id, chat_id, message_ids[0]),
        )
        await db.commit()

    header = (
        f"💡 <b>Новая предложка (альбом, {len(message_ids)} файлов)</b>\n"
        f"От: {user.full_name} (@{user.username or 'без username'})\n"
        f"ID: <code>{user.id}</code>\n\n"
        "Содержимое ниже ↓"
    )

    ok = 0
    for uid in recipients:
        try:
            await bot.send_message(uid, header)
            await bot.copy_messages(
                chat_id=uid,
                from_chat_id=chat_id,
                message_ids=message_ids,
            )
            ok += 1
        except Exception as e:
            log.warning(f"album suggestion → {uid} failed: {e}")

    await state.clear()
    await bot.send_message(
        chat_id,
        f"✅ Альбом из {len(message_ids)} файлов отправлен "
        f"({ok}/{len(recipients)}).",
    )


async def _send_single_suggestion(message: Message, bot: Bot, state: FSMContext) -> None:
    recipients = await get_recipients()
    if not recipients:
        await message.answer("⚠️ Нет получателей предложек. Попробуйте позже.")
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO suggestions (user_id, chat_id, message_id) VALUES (?, ?, ?)",
            (message.from_user.id, message.chat.id, message.message_id),
        )
        await db.commit()

    header = (
        "💡 <b>Новая предложка флуда</b>\n"
        f"От: {message.from_user.full_name} "
        f"(@{message.from_user.username or 'без username'})\n"
        f"ID: <code>{message.from_user.id}</code>\n\n"
        "Содержимое ниже ↓"
    )

    ok = 0
    for uid in recipients:
        try:
            await bot.send_message(uid, header)
            await bot.copy_message(
                chat_id=uid,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )
            ok += 1
        except Exception as e:
            log.warning(f"suggestion → {uid} failed: {e}")

    await state.clear()
    await message.answer(
        f"✅ Спасибо! Предложка отправлена ({ok}/{len(recipients)})."
    )


# ===================== FALLBACK =====================
@fallback_router.callback_query()
async def cb_fallback(call: CallbackQuery) -> None:
    await call.answer("Кнопка устарела. /start", show_alert=False)


# ===================== STARTUP =====================
async def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN не задан")
    if not CHANNEL_ID:
        raise SystemExit("CHANNEL_ID не задан")
    if not ADMIN_IDS:
        raise SystemExit("ADMIN_IDS не задан")

    await init_db()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    log.info(f"Bot started: @{(await bot.get_me()).username}")

    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(track_user_middleware)
    dp.callback_query.outer_middleware(track_user_middleware)

    dp.include_router(main_router)
    dp.include_router(admin_router)
    dp.include_router(rating_router)
    dp.include_router(form_router)
    dp.include_router(suggest_router)
    dp.include_router(fallback_router)

    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())