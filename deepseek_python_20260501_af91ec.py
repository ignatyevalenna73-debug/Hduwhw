from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramUnauthorizedError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# ============================== CONFIG ==============================
MAIN_TOKEN = "8440667948:AAFUnq4AjRYNACjV_N2wIqr_JvrCKZpLd38"
OWNER_ID = 8580974325
CREATOR_CHANNEL_LINK = "https://t.me/+wB8o-5yqRZc1OGI0"
DB_PATH = "bot.db"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
log = logging.getLogger("mirrorbot")

# Запущенные зеркала: token -> (Bot, Dispatcher, asyncio.Task)
RUNNING_MIRRORS: dict[str, tuple[Bot, Dispatcher, asyncio.Task]] = {}

# Главный бот
MAIN_BOT: Optional[Bot] = None


# ============================== DB ==============================
def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db() -> None:
    with closing(_conn()) as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS main_users (
                user_id    INTEGER PRIMARY KEY,
                username   TEXT,
                created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS main_channels (
                channel_id       INTEGER PRIMARY KEY,
                channel_title    TEXT,
                channel_username TEXT,
                added_at         TEXT
            );
            CREATE TABLE IF NOT EXISTS mirrors (
                token                 TEXT PRIMARY KEY,
                bot_id                INTEGER,
                bot_username          TEXT,
                owner_id              INTEGER,
                creator_user_id       INTEGER,
                required_channel_link TEXT,
                created_at            TEXT
            );
            CREATE TABLE IF NOT EXISTS mirror_users (
                mirror_token TEXT,
                user_id      INTEGER,
                username     TEXT,
                created_at   TEXT,
                PRIMARY KEY (mirror_token, user_id)
            );
            CREATE TABLE IF NOT EXISTS mirror_channels (
                mirror_token     TEXT,
                channel_id       INTEGER,
                channel_title    TEXT,
                channel_username TEXT,
                added_at         TEXT,
                PRIMARY KEY (mirror_token, channel_id)
            );
            """
        )
        c.commit()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------- main bot storage ---------------
def save_main_user(user_id: int, username: Optional[str]) -> None:
    with closing(_conn()) as c:
        c.execute(
            "INSERT OR IGNORE INTO main_users(user_id, username, created_at) VALUES (?,?,?)",
            (user_id, username or "", now_iso()),
        )
        c.commit()


def upsert_main_channel(chat_id: int, title: str, username: Optional[str]) -> None:
    with closing(_conn()) as c:
        c.execute(
            """INSERT INTO main_channels(channel_id, channel_title, channel_username, added_at)
               VALUES (?,?,?,?)
               ON CONFLICT(channel_id) DO UPDATE SET
                   channel_title=excluded.channel_title,
                   channel_username=excluded.channel_username""",
            (chat_id, title, username or "", now_iso()),
        )
        c.commit()


def delete_main_channel(chat_id: int) -> None:
    with closing(_conn()) as c:
        c.execute("DELETE FROM main_channels WHERE channel_id=?", (chat_id,))
        c.commit()


# --------------- mirrors ---------------
def list_mirrors() -> list[sqlite3.Row]:
    with closing(_conn()) as c:
        return list(c.execute("SELECT * FROM mirrors"))


def get_mirror(token: str) -> Optional[sqlite3.Row]:
    with closing(_conn()) as c:
        row = c.execute("SELECT * FROM mirrors WHERE token=?", (token,)).fetchone()
        return row


def get_mirror_by_bot_username(username: str) -> Optional[sqlite3.Row]:
    with closing(_conn()) as c:
        row = c.execute("SELECT * FROM mirrors WHERE bot_username=?", (username,)).fetchone()
        return row


def create_mirror(
    token: str,
    bot_id: int,
    bot_username: str,
    owner_id: int,
    creator_user_id: int,
) -> None:
    with closing(_conn()) as c:
        c.execute(
            """INSERT OR REPLACE INTO mirrors(token, bot_id, bot_username,
                    owner_id, creator_user_id, required_channel_link, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (token, bot_id, bot_username, owner_id, creator_user_id, "", now_iso()),
        )
        c.commit()


def set_mirror_required_channel(token: str, link: str) -> None:
    with closing(_conn()) as c:
        c.execute(
            "UPDATE mirrors SET required_channel_link=? WHERE token=?",
            (link, token),
        )
        c.commit()


def save_mirror_user(token: str, user_id: int, username: Optional[str]) -> None:
    with closing(_conn()) as c:
        c.execute(
            """INSERT OR IGNORE INTO mirror_users(mirror_token, user_id, username, created_at)
               VALUES (?,?,?,?)""",
            (token, user_id, username or "", now_iso()),
        )
        c.commit()


def list_mirror_users(token: str) -> list[int]:
    with closing(_conn()) as c:
        return [r["user_id"] for r in c.execute(
            "SELECT user_id FROM mirror_users WHERE mirror_token=?", (token,)
        )]


def list_main_users() -> list[int]:
    with closing(_conn()) as c:
        return [r["user_id"] for r in c.execute("SELECT user_id FROM main_users")]


def upsert_mirror_channel(
    token: str, chat_id: int, title: str, username: Optional[str]
) -> None:
    with closing(_conn()) as c:
        c.execute(
            """INSERT INTO mirror_channels(mirror_token, channel_id, channel_title,
                    channel_username, added_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(mirror_token, channel_id) DO UPDATE SET
                   channel_title=excluded.channel_title,
                   channel_username=excluded.channel_username""",
            (token, chat_id, title, username or "", now_iso()),
        )
        c.commit()


def delete_mirror_channel(token: str, chat_id: int) -> None:
    with closing(_conn()) as c:
        c.execute(
            "DELETE FROM mirror_channels WHERE mirror_token=? AND channel_id=?",
            (token, chat_id),
        )
        c.commit()


def list_mirror_channels(token: str) -> list[sqlite3.Row]:
    with closing(_conn()) as c:
        return list(c.execute(
            "SELECT * FROM mirror_channels WHERE mirror_token=?", (token,)
        ))


def list_all_mirror_channels() -> list[sqlite3.Row]:
    with closing(_conn()) as c:
        return list(c.execute("SELECT * FROM mirror_channels"))


def count_mirrors() -> int:
    with closing(_conn()) as c:
        return c.execute("SELECT COUNT(*) FROM mirrors").fetchone()[0]


def count_all_mirror_channels() -> int:
    with closing(_conn()) as c:
        return c.execute("SELECT COUNT(*) FROM mirror_channels").fetchone()[0]


def cleanup_dead_mirrors() -> None:
    dead_tokens = []
    for token, (bot, dp, task) in RUNNING_MIRRORS.items():
        if task.done():
            dead_tokens.append(token)
            try:
                task.result()
            except Exception:
                pass
    for token in dead_tokens:
        del RUNNING_MIRRORS[token]
        log.info("Cleaned up dead mirror %s", token[:10])


# ============================== FSM STATES ==============================
class Flow(StatesGroup):
    mirror_wait_token = State()
    mirror_wait_owner = State()
    setreq_wait_link = State()
    broadcast_channels_wait_msg = State()
    broadcast_all_mirrors_wait_msg = State()
    broadcast_all_channels_wait_msg = State()


# ============================== KEYBOARDS / UI ==============================
def kb_gate(subscribe_links: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    seen = set()
    for title, url in subscribe_links:
        if url in seen:
            continue
        seen.add(url)
        rows.append([InlineKeyboardButton(text=f"📢 {title}", url=url)])
    rows.append([InlineKeyboardButton(text="✅ Проверить подписку", callback_data="check_sub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_main_menu(user_id: int, bot: Bot) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="🤖 Сделать зеркало", callback_data="make_mirror")]]
    
    # Владелец зеркала (НЕ главный бот)
    if bot.token != MAIN_TOKEN:
        mirror_data = get_mirror(bot.token)
        if mirror_data and mirror_data["owner_id"] == user_id:
            rows.append([InlineKeyboardButton(text="⚙️ Панель управления зеркалом", callback_data="mirror_panel")])
    
    # Главный разработчик (только у него полная админка)
    if user_id == OWNER_ID:
        rows.append([InlineKeyboardButton(text="👑 Полная админ-панель", callback_data="full_admin_panel")])
    
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_full_admin_panel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📨 Рассылка во все зеркала", callback_data="bc_all_mirrors")],
        [InlineKeyboardButton(text="📣 Рассылка во все каналы зеркал", callback_data="bc_all_channels")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="stats")],
        [InlineKeyboardButton(text="📋 Список всех зеркал", callback_data="list_all_mirrors")],
        [InlineKeyboardButton(text="« Назад", callback_data="back_menu")],
    ])


def kb_mirror_owner_panel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔗 Установить обязательный канал подписки", callback_data="set_required")],
        [InlineKeyboardButton(text="📂 Мои каналы (где бот админ)", callback_data="list_channels")],
        [InlineKeyboardButton(text="📣 Рассылка в мои каналы", callback_data="bc_channels")],
        [InlineKeyboardButton(text="« Назад", callback_data="back_menu")],
    ])


def kb_cancel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✖ Отмена", callback_data="cancel")],
    ])


# ============================== HELPERS ==============================
def subscribe_links_for(bot: Bot, user_id: int) -> list[tuple[str, str]]:
    links: list[tuple[str, str]] = [("Канал создателя", CREATOR_CHANNEL_LINK)]
    
    if bot.token != MAIN_TOKEN:
        mirror_data = get_mirror(bot.token)
        if mirror_data and mirror_data["required_channel_link"]:
            required = mirror_data["required_channel_link"]
            if required != CREATOR_CHANNEL_LINK:
                links.append(("Обязательный канал зеркала", required))
    
    return links


def remember_user(bot: Bot, user_id: int, username: Optional[str]) -> None:
    if bot.token == MAIN_TOKEN:
        save_main_user(user_id, username)
    else:
        save_mirror_user(bot.token, user_id, username)


def is_mirror_owner(bot: Bot, user_id: int) -> bool:
    if bot.token == MAIN_TOKEN:
        return False
    mirror_data = get_mirror(bot.token)
    return mirror_data is not None and mirror_data["owner_id"] == user_id


# ============================== HANDLERS ==============================
async def cmd_start(message: Message, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    remember_user(bot, message.from_user.id, message.from_user.username)
    links = subscribe_links_for(bot, message.from_user.id)
    text = (
        "👋 Привет!\n\n"
        "Чтобы пользоваться ботом, подпишись на канал(ы) ниже, "
        "затем нажми «✅ Проверить подписку»."
    )
    await message.answer(text, reply_markup=kb_gate(links))


async def cb_check_sub(cb: CallbackQuery, bot: Bot) -> None:
    await cb.message.edit_text(
        "🎉 Доступ открыт!\nВыбери действие:",
        reply_markup=kb_main_menu(cb.from_user.id, bot),
    )
    await cb.answer("Спасибо!")


async def cb_back_menu(cb: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    await cb.message.edit_text("Главное меню:", reply_markup=kb_main_menu(cb.from_user.id, bot))
    await cb.answer()


async def cb_cancel(cb: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    await cb.message.edit_text("Действие отменено.", reply_markup=kb_main_menu(cb.from_user.id, bot))
    await cb.answer()


# ---------------- создание зеркала ----------------
async def cb_make_mirror(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Flow.mirror_wait_token)
    await cb.message.edit_text(
        "🔑 Пришли <b>токен</b> своего бота (получить у @BotFather).\n\n"
        "Формат: <code>123456:AA...</code>",
        reply_markup=kb_cancel(),
    )
    await cb.answer()


async def on_mirror_token(message: Message, bot: Bot, state: FSMContext) -> None:
    token = (message.text or "").strip()
    if ":" not in token or len(token) < 20:
        await message.answer("❗ Это не похоже на токен. Пришли корректный токен.",
                             reply_markup=kb_cancel())
        return
    try:
        tmp_bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        me = await tmp_bot.get_me()
        await tmp_bot.session.close()
    except TelegramUnauthorizedError:
        await message.answer("❌ Токен недействителен. Попробуй ещё раз.",
                             reply_markup=kb_cancel())
        return
    except TelegramAPIError as e:
        await message.answer(f"❌ Ошибка проверки токена: {e}", reply_markup=kb_cancel())
        return

    if get_mirror(token):
        await state.clear()
        await message.answer(
            f"ℹ️ Зеркало @{me.username} уже существует и работает.",
            reply_markup=kb_main_menu(message.from_user.id, bot),
        )
        return

    await state.update_data(mirror_token=token, mirror_bot_id=me.id,
                            mirror_bot_username=me.username or "")
    await state.set_state(Flow.mirror_wait_owner)
    await message.answer(
        f"✅ Токен принят: @{me.username}\n\n"
        "Теперь пришли <b>Telegram ID владельца</b> этого зеркала "
        "(числом, например <code>123456789</code>).\n"
        "У этого ID будет доступ к панели управления зеркалом.",
        reply_markup=kb_cancel(),
    )


async def on_mirror_owner(message: Message, bot: Bot, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.lstrip("-").isdigit():
        await message.answer("❗ Нужно прислать <b>число</b> — Telegram ID.",
                             reply_markup=kb_cancel())
        return
    owner_id = int(raw)
    data = await state.get_data()
    token = data.get("mirror_token")
    bot_id = data.get("mirror_bot_id")
    bot_username = data.get("mirror_bot_username")
    if not token:
        await state.clear()
        return

    create_mirror(
        token=token,
        bot_id=int(bot_id),
        bot_username=bot_username or "",
        owner_id=owner_id,
        creator_user_id=message.from_user.id,
    )

    try:
        await start_mirror(token)
    except Exception as e:
        log.exception("Failed to start mirror")
        await message.answer(f"⚠️ Зеркало сохранено, но запуск не удался: {e}")
        await state.clear()
        return

    await state.clear()
    await message.answer(
        f"🎉 Зеркало запущено!\n"
        f"➡️ https://t.me/{bot_username}\n\n"
        f"Владелец (панель управления): <code>{owner_id}</code>",
        reply_markup=kb_main_menu(message.from_user.id, bot),
    )


# ---------------- панель управления зеркалом (владелец) ----------------
async def cb_mirror_panel(cb: CallbackQuery, bot: Bot) -> None:
    if not is_mirror_owner(bot, cb.from_user.id):
        await cb.answer("Эта панель только для владельца зеркала.", show_alert=True)
        return
    
    await cb.message.edit_text(
        "⚙️ <b>Панель управления зеркалом</b>\n\n"
        f"Бот: @{get_mirror(bot.token)['bot_username']}\n\n"
        "Здесь ты можешь настроить обязательную подписку и управлять рассылками.",
        reply_markup=kb_mirror_owner_panel(),
    )
    await cb.answer()


# ---------------- установка обязательного канала ----------------
async def cb_set_required(cb: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not is_mirror_owner(bot, cb.from_user.id):
        await cb.answer("Недоступно.", show_alert=True)
        return
    await state.set_state(Flow.setreq_wait_link)
    await cb.message.edit_text(
        "🔗 Пришли ссылку на канал, на который пользователи должны подписаться.\n"
        "Например: <code>https://t.me/yourchannel</code> или <code>@yourchannel</code>\n\n"
        "Чтобы удалить обязательную подписку — пришли «<b>удалить</b>».",
        reply_markup=kb_cancel(),
    )
    await cb.answer()


async def on_set_required(message: Message, bot: Bot, state: FSMContext) -> None:
    if not is_mirror_owner(bot, message.from_user.id):
        await message.answer("Недоступно.")
        return
    
    raw = (message.text or "").strip()
    if raw.lower() in {"удалить", "delete", "-"}:
        set_mirror_required_channel(bot.token, "")
        await state.clear()
        await message.answer("Обязательный канал очищен.", reply_markup=kb_main_menu(message.from_user.id, bot))
        return
    
    if not (raw.startswith("http://") or raw.startswith("https://") or raw.startswith("@")):
        await message.answer("❗ Пришли корректную ссылку (https://... или @name).", reply_markup=kb_cancel())
        return
    
    if raw.startswith("@"):
        raw = f"https://t.me/{raw[1:]}"
    
    set_mirror_required_channel(bot.token, raw)
    await state.clear()
    await message.answer(f"✅ Обязательный канал сохранён:\n{raw}\n\nТеперь пользователи должны подписаться на него, чтобы использовать бота.", reply_markup=kb_main_menu(message.from_user.id, bot))


# ---------------- список каналов где бот админ ----------------
async def cb_list_channels(cb: CallbackQuery, bot: Bot) -> None:
    if not is_mirror_owner(bot, cb.from_user.id) and bot.token != MAIN_TOKEN:
        await cb.answer("Недоступно.", show_alert=True)
        return
    
    rows = list_mirror_channels(bot.token)

    if not rows:
        txt = ("📂 <b>Каналы бота:</b>\n\n"
               "Пока нет каналов.\n\n"
               "Чтобы добавить канал — сделай этого бота <b>администратором</b> в канале, "
               "и он появится здесь автоматически.")
    else:
        lines = ["📂 <b>Каналы где бот является администратором:</b>\n"]
        for r in rows:
            title = r["channel_title"] or "—"
            uname = f"@{r['channel_username']}" if r["channel_username"] else f"id {r['channel_id']}"
            lines.append(f"• <b>{title}</b> ({uname})")
        txt = "\n".join(lines)

    await cb.message.edit_text(txt, reply_markup=kb_mirror_owner_panel())
    await cb.answer()


# ---------------- рассылка в каналы зеркала ----------------
async def cb_bc_channels(cb: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not is_mirror_owner(bot, cb.from_user.id):
        await cb.answer("Недоступно.", show_alert=True)
        return
    
    channels = list_mirror_channels(bot.token)
    if not channels:
        await cb.answer("Сначала добавь этого бота админом хотя бы в один канал.", show_alert=True)
        return
    
    await state.set_state(Flow.broadcast_channels_wait_msg)
    await cb.message.edit_text(
        "📣 Пришли сообщение (текст/фото/видео/что угодно) — оно будет отправлено "
        "во все каналы, где этот бот является администратором.",
        reply_markup=kb_cancel(),
    )
    await cb.answer()


async def on_bc_channels_msg(message: Message, bot: Bot, state: FSMContext) -> None:
    if not is_mirror_owner(bot, message.from_user.id):
        await message.answer("Недоступно.")
        return
    
    channels = list_mirror_channels(bot.token)
    ok, fail = 0, 0
    
    for r in channels:
        try:
            await bot.copy_message(
                chat_id=int(r["channel_id"]),
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )
            ok += 1
            await asyncio.sleep(0.05)
        except TelegramAPIError as e:
            fail += 1
            log.warning("bc to channel %s failed: %s", r["channel_id"], e)
    
    await state.clear()
    await message.answer(
        f"✅ Рассылка завершена.\n"
        f"Успешно: {ok}\n"
        f"Ошибок: {fail}",
        reply_markup=kb_main_menu(message.from_user.id, bot),
    )


# ---------------- ПОЛНАЯ АДМИН-ПАНЕЛЬ (только OWNER_ID) ----------------
async def cb_full_admin_panel(cb: CallbackQuery, bot: Bot) -> None:
    if cb.from_user.id != OWNER_ID:
        await cb.answer("Эта панель только для главного разработчика.", show_alert=True)
        return
    
    await cb.message.edit_text(
        "👑 <b>Полная админ-панель</b>\n\n"
        "Доступны глобальные рассылки и статистика.",
        reply_markup=kb_full_admin_panel(),
    )
    await cb.answer()


# ---------------- рассылка во все зеркала (глобально) ----------------
async def cb_bc_all_mirrors(cb: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if cb.from_user.id != OWNER_ID:
        await cb.answer("Недоступно.", show_alert=True)
        return
    
    await state.set_state(Flow.broadcast_all_mirrors_wait_msg)
    await cb.message.edit_text(
        "📨 Пришли сообщение — оно будет доставлено пользователям "
        "ВСЕХ зеркал (каждое зеркало шлёт своим пользователям от своего имени).",
        reply_markup=kb_cancel(),
    )
    await cb.answer()


async def on_bc_all_mirrors_msg(message: Message, bot: Bot, state: FSMContext) -> None:
    if message.from_user.id != OWNER_ID:
        return
    
    cleanup_dead_mirrors()
    total_ok = 0
    total_fail = 0
    mirrors_hit = 0
    
    for token, (mbot, _dp, task) in list(RUNNING_MIRRORS.items()):
        if task.done():
            continue
        
        users = list_mirror_users(token)
        if not users:
            continue
        
        mirrors_hit += 1
        for uid in users:
            try:
                await mbot.copy_message(
                    chat_id=uid,
                    from_chat_id=message.chat.id,
                    message_id=message.message_id,
                )
                total_ok += 1
                await asyncio.sleep(0.03)
            except TelegramAPIError:
                total_fail += 1
    
    await state.clear()
    await message.answer(
        f"✅ Глобальная рассылка завершена.\n"
        f"Зеркал задействовано: {mirrors_hit}\n"
        f"Доставлено: {total_ok}\n"
        f"Ошибок: {total_fail}",
        reply_markup=kb_main_menu(message.from_user.id, bot),
    )


# ---------------- рассылка во все каналы всех зеркал ----------------
async def cb_bc_all_channels(cb: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if cb.from_user.id != OWNER_ID:
        await cb.answer("Недоступно.", show_alert=True)
        return
    
    await state.set_state(Flow.broadcast_all_channels_wait_msg)
    await cb.message.edit_text(
        "📣 Пришли сообщение — оно будет отправлено во ВСЕ каналы, "
        "где боты-зеркала являются администраторами.",
        reply_markup=kb_cancel(),
    )
    await cb.answer()


async def on_bc_all_channels_msg(message: Message, bot: Bot, state: FSMContext) -> None:
    if message.from_user.id != OWNER_ID:
        return
    
    cleanup_dead_mirrors()
    rows = list_all_mirror_channels()
    ok, fail = 0, 0
    
    for r in rows:
        token = r["mirror_token"]
        ch_id = int(r["channel_id"])
        mbot_entry = RUNNING_MIRRORS.get(token)
        
        if not mbot_entry:
            fail += 1
            continue
        
        mbot, _dp, task = mbot_entry
        if task.done():
            fail += 1
            continue
        
        try:
            await mbot.copy_message(
                chat_id=ch_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )
            ok += 1
            await asyncio.sleep(0.03)
        except TelegramAPIError as e:
            fail += 1
            log.warning("global bc to %s via %s failed: %s", ch_id, token[:10], e)
    
    await state.clear()
    await message.answer(
        f"✅ Глобальная рассылка в каналы завершена.\n"
        f"Отправлено в каналов: {ok}\n"
        f"Ошибок: {fail}",
        reply_markup=kb_main_menu(message.from_user.id, bot),
    )


# ---------------- список всех зеркал (только OWNER_ID) ----------------
async def cb_list_all_mirrors(cb: CallbackQuery, bot: Bot) -> None:
    if cb.from_user.id != OWNER_ID:
        await cb.answer("Недоступно.", show_alert=True)
        return
    
    mirrors = list_mirrors()
    if not mirrors:
        txt = "📋 Список зеркал:\n\nНет созданных зеркал."
    else:
        lines = ["📋 <b>Список всех зеркал:</b>\n"]
        for m in mirrors:
            status = "✅ работает" if m["token"] in RUNNING_MIRRORS else "❌ неактивно"
            lines.append(f"• @{m['bot_username']} — {status}\n  Владелец: <code>{m['owner_id']}</code>")
        txt = "\n".join(lines)
    
    await cb.message.edit_text(txt, reply_markup=kb_full_admin_panel())
    await cb.answer()


# ---------------- статистика (только OWNER_ID) ----------------
async def cb_stats(cb: CallbackQuery, bot: Bot) -> None:
    if cb.from_user.id != OWNER_ID:
        await cb.answer("Недоступно.", show_alert=True)
        return
    
    m = count_mirrors()
    ch = count_all_mirror_channels()
    
    with closing(_conn()) as c:
        users_main = c.execute("SELECT COUNT(*) FROM main_users").fetchone()[0]
        users_mirrors = c.execute("SELECT COUNT(*) FROM mirror_users").fetchone()[0]
    
    active_mirrors = sum(1 for t in RUNNING_MIRRORS if not RUNNING_MIRRORS[t][2].done())
    
    txt = (
        "📊 <b>Полная статистика</b>\n\n"
        f"• Зеркал создано: <b>{m}</b>\n"
        f"• Активных зеркал: <b>{active_mirrors}</b>\n"
        f"• Каналов во всех зеркалах: <b>{ch}</b>\n"
        f"• Пользователей главного бота: <b>{users_main}</b>\n"
        f"• Пользователей во всех зеркалах: <b>{users_mirrors}</b>\n"
    )
    await cb.message.edit_text(txt, reply_markup=kb_full_admin_panel())
    await cb.answer()


# ---------------- автозахват каналов ----------------
async def on_my_chat_member(update: ChatMemberUpdated, bot: Bot) -> None:
    chat = update.chat
    if chat.type not in {ChatType.CHANNEL, ChatType.SUPERGROUP}:
        return
    
    new_status = update.new_chat_member.status
    is_admin_now = new_status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}
    is_gone = new_status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}

    if bot.token == MAIN_TOKEN:
        if is_admin_now:
            upsert_main_channel(chat.id, chat.title or "", chat.username)
            log.info("Main bot became admin in channel %s", chat.id)
        elif is_gone:
            delete_main_channel(chat.id)
    else:
        if is_admin_now:
            upsert_mirror_channel(bot.token, chat.id, chat.title or "", chat.username)
            log.info("Mirror %s became admin in channel %s", bot.token[:10], chat.id)
        elif is_gone:
            delete_mirror_channel(bot.token, chat.id)


# ============================== DISPATCHER BUILD ==============================
def register_handlers(dp: Dispatcher) -> None:
    dp.message.register(cmd_start, CommandStart(), F.chat.type == ChatType.PRIVATE)
    dp.callback_query.register(cb_check_sub, F.data == "check_sub")
    dp.callback_query.register(cb_back_menu, F.data == "back_menu")
    dp.callback_query.register(cb_cancel, F.data == "cancel")
    dp.callback_query.register(cb_make_mirror, F.data == "make_mirror")
    dp.message.register(on_mirror_token, Flow.mirror_wait_token, F.chat.type == ChatType.PRIVATE)
    dp.message.register(on_mirror_owner, Flow.mirror_wait_owner, F.chat.type == ChatType.PRIVATE)
    
    # Панель владельца зеркала
    dp.callback_query.register(cb_mirror_panel, F.data == "mirror_panel")
    dp.callback_query.register(cb_set_required, F.data == "set_required")
    dp.message.register(on_set_required, Flow.setreq_wait_link, F.chat.type == ChatType.PRIVATE)
    dp.callback_query.register(cb_list_channels, F.data == "list_channels")
    dp.callback_query.register(cb_bc_channels, F.data == "bc_channels")
    dp.message.register(on_bc_channels_msg, Flow.broadcast_channels_wait_msg, F.chat.type == ChatType.PRIVATE)
    
    # Полная админ-панель (только OWNER_ID)
    dp.callback_query.register(cb_full_admin_panel, F.data == "full_admin_panel")
    dp.callback_query.register(cb_bc_all_mirrors, F.data == "bc_all_mirrors")
    dp.message.register(on_bc_all_mirrors_msg, Flow.broadcast_all_mirrors_wait_msg, F.chat.type == ChatType.PRIVATE)
    dp.callback_query.register(cb_bc_all_channels, F.data == "bc_all_channels")
    dp.message.register(on_bc_all_channels_msg, Flow.broadcast_all_channels_wait_msg, F.chat.type == ChatType.PRIVATE)
    dp.callback_query.register(cb_list_all_mirrors, F.data == "list_all_mirrors")
    dp.callback_query.register(cb_stats, F.data == "stats")
    
    dp.my_chat_member.register(on_my_chat_member)


def build_dispatcher() -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())
    register_handlers(dp)
    return dp


# ============================== MIRROR RUNNER ==============================
async def _run_polling(bot: Bot, dp: Dispatcher) -> None:
    try:
        await dp.start_polling(bot, handle_signals=False)
    except TelegramUnauthorizedError:
        log.error("Mirror %s is unauthorized. Stopping.", bot.token[:10])
    except Exception:
        log.exception("Polling crashed for bot %s", bot.token[:10])
    finally:
        try:
            await bot.session.close()
        except Exception:
            pass


async def start_mirror(token: str) -> None:
    cleanup_dead_mirrors()
    
    if token in RUNNING_MIRRORS:
        existing_bot, _, existing_task = RUNNING_MIRRORS[token]
        if not existing_task.done():
            return
        else:
            del RUNNING_MIRRORS[token]
    
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = build_dispatcher()
    task = asyncio.create_task(_run_polling(bot, dp), name=f"mirror-{token[:10]}")
    RUNNING_MIRRORS[token] = (bot, dp, task)
    log.info("Started mirror bot (token=%s...)", token[:10])


async def start_all_saved_mirrors() -> None:
    for row in list_mirrors():
        try:
            await start_mirror(row["token"])
        except Exception:
            log.exception("Failed to start saved mirror %s", row["token"][:10])


# ============================== MAIN ==============================
async def main() -> None:
    init_db()
    global MAIN_BOT
    MAIN_BOT = Bot(token=MAIN_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = build_dispatcher()

    await start_all_saved_mirrors()

    log.info("Starting main bot polling...")
    try:
        await dp.start_polling(MAIN_BOT)
    finally:
        for token, (mbot, _dp, task) in list(RUNNING_MIRRORS.items()):
            task.cancel()
            try:
                await mbot.session.close()
            except Exception:
                pass
        await MAIN_BOT.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Shutting down.")