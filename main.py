import asyncio
import copy"""Telegram bot with Reply Keyboard menus and admin user management.

Safe build notes:
- OTP-sending / anti-bot / CAPTCHA automation is intentionally not implemented.
- Phone-number lookup only validates Bangladesh mobile-number format; it does not
  retrieve or disclose a subscriber's identity or other personal information.
- Set TELEGRAM_BOT_TOKEN, ADMIN_CHAT_ID and ADMIN_PASSWORD as environment variables.
"""

import json
import logging
import os
import re
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from telegram import (
    KeyboardButton,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

# ==============================================================================
# CONFIGURATION
# ==============================================================================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", os.environ.get("BOT_TOKEN", "9075974957:AAGXKJpu9sPuUWmlUllyepWJr8wi8syVxd8")).strip()
ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "8482030053"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "Hellofuck")
PORT = int(os.environ.get("PORT", "10000"))

USERS_FILE = Path("authorized_users.json")
DB_FILE = "users.db"
TARGET_REQUEST_ID = 1001

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Reply Keyboard labels
BTN_INGAME_OTP = "🎮 In-Game OTP"
BTN_UNSUB_OTP = "📩 Single Unsubscribe OTP"
BTN_LOOKUP = "🔎 Lookup Number"
BTN_TARGET_LOOKUP = "🎯 Target Lookup"
BTN_ADMIN_PANEL = "👑 Admin Panel"

BTN_ADD_USER = "➕ Add New User"
BTN_DEL_ONE = "🗑️ Delete One User"
BTN_DEL_ALL = "💣 Delete All Users"
BTN_STATS = "📋 Authorized Count"
BTN_MAIN_MENU = "🏠 Main Menu"
BTN_CANCEL = "❌ Cancel"
BTN_CONFIRM_NEW = "🆕 New"
BTN_CONFIRM_DELETE_ALL = "💣 Confirm Delete All"
BTN_CONFIRM_CANCEL = "↩️ Cancel"

# Conversation states
(
    OTP_MODE_STATE,
    OTP_EMAIL_STATE,
    ADMIN_PANEL_PASS_STATE,
    ADMIN_USER_ID_STATE,
    ADMIN_ADD_PASS_STATE,
    ADMIN_CONFIRM_NEW_STATE,
    ADMIN_CHAT_ID_STATE,
    ADMIN_DELETE_ONE_STATE,
    ADMIN_DELETE_ALL_CONFIRM_STATE,
) = range(9)

STATE_LOCK = threading.RLock()


# ==============================================================================
# KEEP-ALIVE HTTP SERVER
# ==============================================================================
class KeepAliveHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b'{"status":"ok","service":"reply-keyboard-bot"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()

    def log_message(self, fmt: str, *args) -> None:
        return


def start_keepalive_server(port: int) -> None:
    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), KeepAliveHandler)
    except OSError:
        logger.exception("Could not start keep-alive server on port %s", port)
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()


# ==============================================================================
# SQLITE + JSON USER STORAGE
# ==============================================================================
def db_execute(sql: str, params=(), fetch: bool = False):
    with sqlite3.connect(DB_FILE, timeout=20) as conn:
        conn.execute("PRAGMA busy_timeout = 20000")
        cur = conn.cursor()
        cur.execute(sql, params)
        if fetch:
            return cur.fetchall()
        return cur.rowcount


def init_db() -> None:
    db_execute(
        """
        CREATE TABLE IF NOT EXISTS allowed_users (
            chat_id INTEGER PRIMARY KEY,
            added_by INTEGER,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    if ADMIN_CHAT_ID > 0:
        db_execute(
            "INSERT OR IGNORE INTO allowed_users (chat_id, added_by) VALUES (?, ?)",
            (ADMIN_CHAT_ID, ADMIN_CHAT_ID),
        )


def load_authorized_users() -> set[int]:
    init_db()
    users: set[int] = set()
    if ADMIN_CHAT_ID > 0:
        users.add(ADMIN_CHAT_ID)

    for (uid,) in db_execute("SELECT chat_id FROM allowed_users", fetch=True):
        if isinstance(uid, int) and uid > 0:
            users.add(uid)

    if USERS_FILE.exists():
        try:
            data = json.loads(USERS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, int) and item > 0:
                        users.add(item)
                        db_execute(
                            "INSERT OR IGNORE INTO allowed_users (chat_id, added_by) VALUES (?, ?)",
                            (item, ADMIN_CHAT_ID if ADMIN_CHAT_ID > 0 else None),
                        )
        except (OSError, json.JSONDecodeError):
            logger.exception("Could not read %s", USERS_FILE)

    return users


def save_authorized_users(users: set[int]) -> None:
    if ADMIN_CHAT_ID > 0:
        users.add(ADMIN_CHAT_ID)

    init_db()
    USERS_FILE.write_text(json.dumps(sorted(users), indent=2), encoding="utf-8")

    existing_rows = db_execute("SELECT chat_id FROM allowed_users", fetch=True)
    existing_ids = {row[0] for row in existing_rows}

    for uid in users:
        if uid not in existing_ids:
            db_execute(
                "INSERT OR IGNORE INTO allowed_users (chat_id, added_by) VALUES (?, ?)",
                (uid, ADMIN_CHAT_ID if ADMIN_CHAT_ID > 0 else None),
            )

    for uid in existing_ids:
        if uid != ADMIN_CHAT_ID and uid not in users:
            db_execute("DELETE FROM allowed_users WHERE chat_id = ?", (uid,))


AUTHORIZED_USERS = load_authorized_users()


def is_admin(chat_id: int | None) -> bool:
    return ADMIN_CHAT_ID > 0 and chat_id == ADMIN_CHAT_ID


def is_authorized(chat_id: int | None) -> bool:
    return chat_id is not None and (chat_id in AUTHORIZED_USERS or is_admin(chat_id))


def parse_positive_int(raw: str) -> int | None:
    cleaned = raw.strip()
    if not re.fullmatch(r"\d{4,20}", cleaned):
        return None
    value = int(cleaned)
    return value if value > 0 else None


def is_valid_bd_mobile_number(raw_number: str) -> bool:
    number = re.sub(r"[\s-]", "", raw_number)
    return bool(re.fullmatch(r"01[3-9]\d{8}", number))


# ==============================================================================
# REPLY KEYBOARDS
# ==============================================================================
def otp_menu_keyboard(include_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(BTN_INGAME_OTP), KeyboardButton(BTN_UNSUB_OTP)],
        [
            KeyboardButton(BTN_LOOKUP),
            KeyboardButton(
                text=BTN_TARGET_LOOKUP,
                request_users=KeyboardButtonRequestUsers(
                    request_id=TARGET_REQUEST_ID,
                    user_is_bot=False,
                    max_quantity=1,
                    request_name=True,
                    request_username=True,
                ),
            ),
        ],
    ]
    if include_admin:
        rows.append([KeyboardButton(BTN_ADMIN_PANEL)])
    rows.append([KeyboardButton(BTN_MAIN_MENU)])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


def admin_panel_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(BTN_ADD_USER), KeyboardButton(BTN_DEL_ONE)],
            [KeyboardButton(BTN_DEL_ALL), KeyboardButton(BTN_STATS)],
            [KeyboardButton(BTN_MAIN_MENU)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton(BTN_CANCEL), KeyboardButton(BTN_MAIN_MENU)]],
        resize_keyboard=True,
        is_persistent=True,
    )


def admin_confirm_new_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(BTN_CONFIRM_NEW)],
            [KeyboardButton(BTN_CANCEL), KeyboardButton(BTN_MAIN_MENU)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def admin_delete_all_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(BTN_CONFIRM_DELETE_ALL)],
            [KeyboardButton(BTN_CONFIRM_CANCEL), KeyboardButton(BTN_MAIN_MENU)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


# ==============================================================================
# ACCESS HELPERS
# ==============================================================================
async def deny_access(update: Update) -> None:
    message = "🚫 Access Denied. You are not authorized to use this bot."
    if update.effective_message:
        await update.effective_message.reply_text(message)


async def deny_admin(update: Update) -> None:
    message = "⛔ Admin access restricted to the authorized administrator only."
    if update.effective_message:
        await update.effective_message.reply_text(message)


def ensure_panel_unlocked(context: ContextTypes.DEFAULT_TYPE) -> bool:
    return bool(context.user_data.get("admin_authenticated"))


async def show_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    context.user_data.clear()
    await update.effective_message.reply_text(
        "🤖 OTP & Lookup Console\nSelect an option from the keyboard below:",
        reply_markup=otp_menu_keyboard(include_admin=is_admin(chat_id)),
    )
    return OTP_MODE_STATE


# ==============================================================================
# START + ADMIN AUTHENTICATION
# ==============================================================================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_authorized(chat_id):
        await deny_access(update)
        return ConversationHandler.END
    return await show_main_menu(update, context)


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END

    context.user_data.clear()
    context.user_data["admin_authenticated"] = False
    await update.effective_message.reply_text(
        "🔐 Admin Authentication Required\nEnter the admin password to unlock the Admin Panel:",
        reply_markup=cancel_reply_keyboard(),
    )
    return ADMIN_PANEL_PASS_STATE


async def admin_verify_panel_password(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END

    entered = (update.effective_message.text or "").strip()
    if entered in (BTN_CANCEL, BTN_MAIN_MENU):
        return await show_main_menu(update, context)

    if entered != ADMIN_PASSWORD:
        context.user_data.clear()
        await update.effective_message.reply_text(
            "❌ Wrong admin password. Returning to main menu.",
            reply_markup=otp_menu_keyboard(include_admin=True),
        )
        return OTP_MODE_STATE

    context.user_data["admin_authenticated"] = True
    await update.effective_message.reply_text(
        "🔓 Admin Panel Unlocked\nSelect an operation:",
        reply_markup=admin_panel_keyboard(),
    )
    return ConversationHandler.END


async def handle_admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    with STATE_LOCK:
        added_users = sorted(uid for uid in AUTHORIZED_USERS if uid != ADMIN_CHAT_ID)
        total_all = len(AUTHORIZED_USERS)

    preview = ", ".join(str(uid) for uid in added_users[:15]) if added_users else "None"
    if len(added_users) > 15:
        preview += f" (+{len(added_users) - 15} more)"

    await update.effective_message.reply_text(
        "📊 Authorized Summary\n"
        f"• Total Authorized (incl. Admin): {total_all}\n"
        f"• Added Users ({len(added_users)}): {preview}\n"
        f"• Admin ID: {ADMIN_CHAT_ID}",
        reply_markup=admin_panel_keyboard(),
    )
    return ConversationHandler.END


# ==============================================================================
# ADMIN: ADD USER FLOW
# ==============================================================================
async def admin_receive_user_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END
    if not ensure_panel_unlocked(context):
        await update.effective_message.reply_text(
            "🔐 Enter admin password first:", reply_markup=cancel_reply_keyboard()
        )
        return ADMIN_PANEL_PASS_STATE

    raw_text = (update.effective_message.text or "").strip()
    if raw_text in (BTN_CANCEL, BTN_MAIN_MENU):
        context.user_data.pop("pending_tg_user_id", None)
        await update.effective_message.reply_text(
            "👑 Admin Panel", reply_markup=admin_panel_keyboard()
        )
        return ConversationHandler.END

    target_user_id = parse_positive_int(raw_text)
    if target_user_id is None:
        await update.effective_message.reply_text(
            "⚠️ Invalid Telegram ID. Send a valid positive numeric Telegram ID:",
            reply_markup=cancel_reply_keyboard(),
        )
        return ADMIN_USER_ID_STATE

    context.user_data["pending_tg_user_id"] = target_user_id
    await update.effective_message.reply_text(
        f"✅ Telegram ID {target_user_id} verified.\n"
        "🔐 Step 2/4: Enter the authorization password:",
        reply_markup=cancel_reply_keyboard(),
    )
    return ADMIN_ADD_PASS_STATE


async def admin_receive_add_password(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END
    if not ensure_panel_unlocked(context):
        await update.effective_message.reply_text(
            "🔐 Enter admin password first:", reply_markup=cancel_reply_keyboard()
        )
        return ADMIN_PANEL_PASS_STATE

    entered_password = (update.effective_message.text or "").strip()
    if entered_password in (BTN_CANCEL, BTN_MAIN_MENU):
        context.user_data.pop("pending_tg_user_id", None)
        await update.effective_message.reply_text(
            "👑 Admin Panel", reply_markup=admin_panel_keyboard()
        )
        return ConversationHandler.END

    if entered_password != ADMIN_PASSWORD:
        context.user_data.pop("pending_tg_user_id", None)
        await update.effective_message.reply_text(
            "❌ Invalid authorization password. User creation aborted.",
            reply_markup=admin_panel_keyboard(),
        )
        return ConversationHandler.END

    target_user_id = context.user_data.get("pending_tg_user_id")
    await update.effective_message.reply_text(
        f"🔓 Password verified for Telegram ID {target_user_id}.\n"
        "Click New to proceed:",
        reply_markup=admin_confirm_new_keyboard(),
    )
    return ADMIN_CONFIRM_NEW_STATE


async def admin_confirm_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END
    if not ensure_panel_unlocked(context):
        await update.effective_message.reply_text(
            "🔐 Enter admin password first:", reply_markup=cancel_reply_keyboard()
        )
        return ADMIN_PANEL_PASS_STATE

    choice = (update.effective_message.text or "").strip()
    if choice in (BTN_CANCEL, BTN_MAIN_MENU):
        context.user_data.pop("pending_tg_user_id", None)
        await update.effective_message.reply_text(
            "👑 Admin Panel", reply_markup=admin_panel_keyboard()
        )
        return ConversationHandler.END

    if choice != BTN_CONFIRM_NEW:
        await update.effective_message.reply_text(
            "Please select New or Cancel.",
            reply_markup=admin_confirm_new_keyboard(),
        )
        return ADMIN_CONFIRM_NEW_STATE

    if not context.user_data.get("pending_tg_user_id"):
        await update.effective_message.reply_text(
            "⚠️ Session expired. Start again.", reply_markup=admin_panel_keyboard()
        )
        return ConversationHandler.END

    await update.effective_message.reply_text(
        "💬 Step 4/4: Enter the new user's numeric Telegram Chat ID:",
        reply_markup=cancel_reply_keyboard(),
    )
    return ADMIN_CHAT_ID_STATE


async def admin_receive_chat_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END
    if not ensure_panel_unlocked(context):
        await update.effective_message.reply_text(
            "🔐 Enter admin password first:", reply_markup=cancel_reply_keyboard()
        )
        return ADMIN_PANEL_PASS_STATE

    raw_text = (update.effective_message.text or "").strip()
    if raw_text in (BTN_CANCEL, BTN_MAIN_MENU):
        context.user_data.pop("pending_tg_user_id", None)
        await update.effective_message.reply_text(
            "👑 Admin Panel", reply_markup=admin_panel_keyboard()
        )
        return ConversationHandler.END

    new_chat_id = parse_positive_int(raw_text)
    if new_chat_id is None:
        await update.effective_message.reply_text(
            "⚠️ Invalid Telegram Chat ID. Send a valid positive numeric Chat ID:",
            reply_markup=cancel_reply_keyboard(),
        )
        return ADMIN_CHAT_ID_STATE

    with STATE_LOCK:
        AUTHORIZED_USERS.add(new_chat_id)
        save_authorized_users(AUTHORIZED_USERS)

    tg_user_id = context.user_data.pop("pending_tg_user_id", new_chat_id)
    await update.effective_message.reply_text(
        "✅ User Authorized\n"
        f"• Telegram ID: {tg_user_id}\n"
        f"• Chat ID: {new_chat_id}",
        reply_markup=admin_panel_keyboard(),
    )
    return ConversationHandler.END


# ==============================================================================
# ADMIN: DELETE USER FLOWS
# ==============================================================================
async def admin_delete_one_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END
    if not ensure_panel_unlocked(context):
        await update.effective_message.reply_text(
            "🔐 Enter admin password first:", reply_markup=cancel_reply_keyboard()
        )
        return ADMIN_PANEL_PASS_STATE

    raw_text = (update.effective_message.text or "").strip()
    if raw_text in (BTN_CANCEL, BTN_MAIN_MENU):
        await update.effective_message.reply_text(
            "👑 Admin Panel", reply_markup=admin_panel_keyboard()
        )
        return ConversationHandler.END

    target_id = parse_positive_int(raw_text)
    if target_id is None:
        await update.effective_message.reply_text(
            "⚠️ Invalid ID format. Send a valid positive numeric ID to delete:",
            reply_markup=cancel_reply_keyboard(),
        )
        return ADMIN_DELETE_ONE_STATE

    if target_id == ADMIN_CHAT_ID:
        await update.effective_message.reply_text(
            "⛔ Cannot delete the primary Admin Chat ID.",
            reply_markup=admin_panel_keyboard(),
        )
        return ConversationHandler.END

    with STATE_LOCK:
        existed = target_id in AUTHORIZED_USERS
        if existed:
            AUTHORIZED_USERS.discard(target_id)
            save_authorized_users(AUTHORIZED_USERS)

    result_text = (
        f"🗑️ Removed user {target_id} from authorized list."
        if existed
        else f"ℹ️ ID {target_id} was not in the authorized user list."
    )
    await update.effective_message.reply_text(
        result_text, reply_markup=admin_panel_keyboard()
    )
    return ConversationHandler.END


async def admin_delete_all_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END
    if not ensure_panel_unlocked(context):
        await update.effective_message.reply_text(
            "🔐 Enter admin password first:", reply_markup=cancel_reply_keyboard()
        )
        return ADMIN_PANEL_PASS_STATE

    choice = (update.effective_message.text or "").strip()
    if choice in (BTN_CONFIRM_CANCEL, BTN_CANCEL, BTN_MAIN_MENU):
        await update.effective_message.reply_text(
            "↩️ Delete All Cancelled.", reply_markup=admin_panel_keyboard()
        )
        return ConversationHandler.END

    if choice != BTN_CONFIRM_DELETE_ALL:
        await update.effective_message.reply_text(
            "Please select Confirm Delete All or Cancel.",
            reply_markup=admin_delete_all_keyboard(),
        )
        return ADMIN_DELETE_ALL_CONFIRM_STATE

    with STATE_LOCK:
        removed_count = sum(1 for uid in AUTHORIZED_USERS if uid != ADMIN_CHAT_ID)
        AUTHORIZED_USERS.clear()
        if ADMIN_CHAT_ID > 0:
            AUTHORIZED_USERS.add(ADMIN_CHAT_ID)
        save_authorized_users(AUTHORIZED_USERS)

    await update.effective_message.reply_text(
        "💣 All Added Users Deleted\n"
        f"Removed {removed_count} user(s). Admin {ADMIN_CHAT_ID} retained.",
        reply_markup=admin_panel_keyboard(),
    )
    return ConversationHandler.END


# ==============================================================================
# MAIN MENU ROUTER
# ==============================================================================
async def start_otp_flow_notice(update: Update, context: ContextTypes.DEFAULT_TYPE, label: str) -> int:
    # OTP automation is intentionally not included in this safe build.
    await update.effective_message.reply_text(
        f"ℹ️ {label} is not enabled in this version.",
        reply_markup=otp_menu_keyboard(
            include_admin=is_admin(update.effective_chat.id if update.effective_chat else None)
        ),
    )
    return OTP_MODE_STATE


async def reply_keyboard_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_authorized(chat_id):
        await deny_access(update)
        return ConversationHandler.END

    admin_flag = is_admin(chat_id)
    message_text = (update.effective_message.text or "").strip()

    if message_text in (BTN_MAIN_MENU, BTN_CANCEL):
        return await show_main_menu(update, context)

    if message_text == BTN_INGAME_OTP:
        return await start_otp_flow_notice(update, context, BTN_INGAME_OTP)

    if message_text == BTN_UNSUB_OTP:
        return await start_otp_flow_notice(update, context, BTN_UNSUB_OTP)

    if message_text == BTN_LOOKUP:
        context.user_data["mode"] = "lookup"
        await update.effective_message.reply_text(
            "🔎 Send a Bangladesh mobile number to validate its format.\n\n"
            "Example: 017XXXXXXXX\n"
            "This safe version does not retrieve subscriber identity or personal records.",
            reply_markup=cancel_reply_keyboard(),
        )
        return OTP_MODE_STATE

    if message_text == BTN_ADMIN_PANEL:
        if not admin_flag:
            await deny_admin(update)
            return ConversationHandler.END
        return await admin_cmd(update, context)

    if ensure_panel_unlocked(context) and admin_flag:
        if message_text == BTN_ADD_USER:
            await update.effective_message.reply_text(
                "➕ Add New User — Step 1/4\n"
                "Enter the target user's numeric Telegram ID:",
                reply_markup=cancel_reply_keyboard(),
            )
            return ADMIN_USER_ID_STATE

        if message_text == BTN_DEL_ONE:
            with STATE_LOCK:
                added_users = sorted(uid for uid in AUTHORIZED_USERS if uid != ADMIN_CHAT_ID)

            if not added_users:
                await update.effective_message.reply_text(
                    f"ℹ️ No added users to delete. Admin account ({ADMIN_CHAT_ID}) is protected.",
                    reply_markup=admin_panel_keyboard(),
                )
                return ConversationHandler.END

            user_list = "\n".join(str(uid) for uid in added_users)
            await update.effective_message.reply_text(
                "🗑️ Delete One User\n"
                f"Current added users:\n{user_list}\n\n"
                "Send the numeric Chat ID / Telegram ID to remove:",
                reply_markup=cancel_reply_keyboard(),
            )
            return ADMIN_DELETE_ONE_STATE

        if message_text == BTN_DEL_ALL:
            with STATE_LOCK:
                count_added = sum(1 for uid in AUTHORIZED_USERS if uid != ADMIN_CHAT_ID)

            if count_added == 0:
                await update.effective_message.reply_text(
                    "ℹ️ There are currently 0 added users to delete.",
                    reply_markup=admin_panel_keyboard(),
                )
                return ConversationHandler.END

            await update.effective_message.reply_text(
                "⚠️ Delete All Added Users?\n"
                f"This will revoke access for {count_added} added user(s), "
                f"while keeping Admin {ADMIN_CHAT_ID}.\n\n"
                "Choose Confirm Delete All or Cancel:",
                reply_markup=admin_delete_all_keyboard(),
            )
            return ADMIN_DELETE_ALL_CONFIRM_STATE

        if message_text == BTN_STATS:
            return await handle_admin_stats(update, context)

    if context.user_data.get("mode") == "lookup":
        number = re.sub(r"[\s-]", "", message_text)
        context.user_data.pop("mode", None)
        if is_valid_bd_mobile_number(number):
            await update.effective_message.reply_text(
                f"✅ Valid Bangladesh mobile-number format: {number}\n"
                "No subscriber identity or personal information was queried.",
                reply_markup=otp_menu_keyboard(include_admin=admin_flag),
            )
        else:
            await update.effective_message.reply_text(
                "❌ Invalid Number. Send a valid 11-digit BD mobile number, e.g. 017XXXXXXXX.",
                reply_markup=otp_menu_keyboard(include_admin=admin_flag),
            )
        return OTP_MODE_STATE

    await update.effective_message.reply_text(
        "Please select an option from the keyboard below:",
        reply_markup=admin_panel_keyboard() if ensure_panel_unlocked(context) and admin_flag
        else otp_menu_keyboard(include_admin=admin_flag),
    )
    return OTP_MODE_STATE


# ==============================================================================
# TELEGRAM USER SHARING (TARGET LOOKUP BUTTON)
# ==============================================================================
async def users_shared(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_authorized(chat_id):
        await deny_access(update)
        return

    shared = update.effective_message.users_shared if update.effective_message else None
    if not shared or not shared.users:
        await update.effective_message.reply_text(
            "❌ No user selected.",
            reply_markup=otp_menu_keyboard(include_admin=is_admin(chat_id)),
        )
        return

    for user in shared.users:
        user_id = user.user_id
        first_name = user.first_name or "Unknown"
        last_name = f" {user.last_name}" if user.last_name else ""
        full_name = f"{first_name}{last_name}".strip()
        username_line = f"🔗 Username: @{user.username}" if user.username else "🔗 Username: Not Available"

        await update.effective_message.reply_text(
            "✅ USER SELECTION SUCCESS\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🆔 User ID: {user_id}\n"
            f"👤 Name: {full_name}\n"
            f"{username_line}",
        )

    await update.effective_message.reply_text(
        "🔎 Select another option:",
        reply_markup=otp_menu_keyboard(include_admin=is_admin(chat_id)),
    )


async def unauthorized_message_guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_authorized(chat_id):
        await deny_access(update)


# ==============================================================================
# APPLICATION ENTRY POINT
# ==============================================================================
def main() -> None:
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        raise RuntimeError(
            "Set TELEGRAM_BOT_TOKEN (or BOT_TOKEN) as an environment variable."
        )
    if ADMIN_CHAT_ID <= 0:
        raise RuntimeError("Set ADMIN_CHAT_ID to your numeric Telegram chat ID.")
    if not ADMIN_PASSWORD or ADMIN_PASSWORD == "CHANGE_THIS_ADMIN_PASSWORD":
        raise RuntimeError("Set a strong ADMIN_PASSWORD environment variable.")

    start_keepalive_server(PORT)
    save_authorized_users(AUTHORIZED_USERS)

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    menu_filter = filters.TEXT & ~filters.COMMAND

    conversation = ConversationHandler(
        entry_points=[
            CommandHandler("start", start_cmd),
            CommandHandler("admin", admin_cmd),
            MessageHandler(menu_filter, reply_keyboard_router),
        ],
        states={
            OTP_MODE_STATE: [MessageHandler(menu_filter, reply_keyboard_router)],
            OTP_EMAIL_STATE: [MessageHandler(menu_filter, reply_keyboard_router)],
            ADMIN_PANEL_PASS_STATE: [MessageHandler(menu_filter, admin_verify_panel_password)],
            ADMIN_USER_ID_STATE: [MessageHandler(menu_filter, admin_receive_user_id)],
            ADMIN_ADD_PASS_STATE: [MessageHandler(menu_filter, admin_receive_add_password)],
            ADMIN_CONFIRM_NEW_STATE: [MessageHandler(menu_filter, admin_confirm_new)],
            ADMIN_CHAT_ID_STATE: [MessageHandler(menu_filter, admin_receive_chat_id)],
            ADMIN_DELETE_ONE_STATE: [MessageHandler(menu_filter, admin_delete_one_user)],
            ADMIN_DELETE_ALL_CONFIRM_STATE: [MessageHandler(menu_filter, admin_delete_all_confirm)],
        },
        fallbacks=[
            CommandHandler("start", start_cmd),
            CommandHandler("admin", admin_cmd),
        ],
        per_message=False,
        allow_reentry=True,
    )

    app.add_handler(conversation)
    app.add_handler(MessageHandler(filters.StatusUpdate.USERS_SHARED, users_shared))
    app.add_handler(MessageHandler(filters.ALL, unauthorized_message_guard))

    logger.info("Bot is starting...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import re
import sqlite3
from pathlib import Path
import threading

import httpx
import requests
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

# ==============================================================================
# CONFIGURATION (Edit these settings directly or via environment variables)
# ==============================================================================
TELEGRAM_BOT_TOKEN: str = os.environ.get(
    "TELEGRAM_BOT_TOKEN",
    os.environ.get("BOT_TOKEN", "9075974957:AAGXKJpu9sPuUWmlUllyepWJr8wi8syVxd8"),
).strip()
ADMIN_CHAT_ID: int = int(os.environ.get("ADMIN_CHAT_ID", "8482030053"))
ADMIN_PASSWORD: str = os.environ.get("ADMIN_PASSWORD", "Hellofuck")
# ==============================================================================

PORT: int = int(os.environ.get("PORT", "10000"))
USERS_FILE = Path("authorized_users.json")
DB_FILE = "users.db"

API_URL = "https://number-info.mehedisanix.workers.dev/"
API_OWNER = os.getenv("API_OWNER", "sakib_crm")
TELEGRAM = os.getenv("TELEGRAM", "sakibcrm")
DEVELOPER = os.getenv("DEVELOPER", "sakibcrm")

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Reply Keyboard Button Labels
BTN_INGAME_OTP = "🎮 In-Game OTP"
BTN_UNSUB_OTP = "📩 Single Unsubscribe OTP"
BTN_LOOKUP = "🔎 Lookup Number"
BTN_TARGET_LOOKUP = "🎯 Target Lookup"
BTN_ADMIN_PANEL = "👑 Admin Panel"

BTN_ADD_USER = "➕ Add New User"
BTN_DEL_ONE = "🗑️ Delete One User"
BTN_DEL_ALL = "💣 Delete All Users"
BTN_STATS = "📋 Authorized Count"
BTN_MAIN_MENU = "🏠 Main Menu"
BTN_CANCEL = "❌ Cancel"

TARGET_REQUEST_ID = 1001

# Conversation states
(
    OTP_MODE_STATE,
    OTP_EMAIL_STATE,
    ADMIN_PANEL_PASS_STATE,
    ADMIN_USER_ID_STATE,
    ADMIN_ADD_PASS_STATE,
    ADMIN_CONFIRM_NEW_STATE,
    ADMIN_CHAT_ID_STATE,
    ADMIN_DELETE_ONE_STATE,
    ADMIN_DELETE_ALL_CONFIRM_STATE,
) = range(9)

UA = "Mozilla/5.0 (X11; Linux x86_64; rv:153.0) Gecko/20100101 Firefox/153.0"
ORIGIN = "https://killersharmabot.github.io"
DD_URL = "https://datadome.garena.com/js/"
DD_DATA = (
    "jsType=le&eventCounters=%7B%22mousemove%22%3A1%2C%22click%22%3A1%2C%22keydown%22%3A11%7D"
    "&ddk=AE3F04AD3F0D3A462481A337485081"
    "&Referer=https%3A%2F%2Fsso.garena.com%2Funiversal%2Fregister%3Flocale%3Den-IND"
    "&request=%2Funiversal%2Fregister%3Flocale%3Den-IND&responsePage=origin&ddv=5.7.0"
)

# Strictly isolated endpoint mapping:
# In-Game OTP -> /x2m5
# Single Unsubscribe OTP -> /x2m4
ENDPOINTS = {
    "ingame": (BTN_INGAME_OTP, "https://sso.killersharmabot.online/x2m5"),
    "unsub": (BTN_UNSUB_OTP, "https://sso.killersharmabot.online/x2m4"),
}

CAPTCHA_EVENTS: dict[int, asyncio.Event] = {}
STATE_LOCK = asyncio.Lock()


class KeepAliveHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b'{"status":"ok","service":"0x5a-otp-bot"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        return


def start_keepalive_server(port: int) -> None:
    server = ThreadingHTTPServer(("0.0.0.0", port), KeepAliveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()


# =====================================
# SQLITE & JSON USER STORAGE
# =====================================

def db_execute(sql, params=(), fetch=False):
    with sqlite3.connect(DB_FILE, timeout=20) as conn:
        conn.execute("PRAGMA busy_timeout = 20000")
        cur = conn.cursor()
        cur.execute(sql, params)
        if fetch:
            return cur.fetchall()
        return cur.rowcount


def init_db():
    db_execute("""
        CREATE TABLE IF NOT EXISTS allowed_users (
            chat_id INTEGER PRIMARY KEY,
            added_by INTEGER,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db_execute(
        """
        INSERT OR IGNORE INTO allowed_users (chat_id, added_by)
        VALUES (?, ?)
        """,
        (ADMIN_CHAT_ID, ADMIN_CHAT_ID),
    )


def load_authorized_users() -> set[int]:
    users = {ADMIN_CHAT_ID}
    init_db()
    for (uid,) in db_execute("SELECT chat_id FROM allowed_users", fetch=True):
        if isinstance(uid, int) and uid > 0:
            users.add(uid)
    if USERS_FILE.exists():
        try:
            data = json.loads(USERS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, int) and item > 0:
                        users.add(item)
                        db_execute(
                            "INSERT OR IGNORE INTO allowed_users (chat_id, added_by) VALUES (?, ?)",
                            (item, ADMIN_CHAT_ID),
                        )
        except Exception:
            pass
    return users


def save_authorized_users(users: set[int]) -> None:
    users.add(ADMIN_CHAT_ID)
    init_db()
    USERS_FILE.write_text(json.dumps(sorted(users), indent=2), encoding="utf-8")
    existing_rows = db_execute("SELECT chat_id FROM allowed_users", fetch=True)
    existing_ids = {row[0] for row in existing_rows}
    for uid in users:
        if uid not in existing_ids:
            db_execute(
                "INSERT OR IGNORE INTO allowed_users (chat_id, added_by) VALUES (?, ?)",
                (uid, ADMIN_CHAT_ID),
            )
    for uid in existing_ids:
        if uid != ADMIN_CHAT_ID and uid not in users:
            db_execute("DELETE FROM allowed_users WHERE chat_id = ?", (uid,))


AUTHORIZED_USERS: set[int] = load_authorized_users()


def is_admin(chat_id: int | None) -> bool:
    return chat_id is not None and chat_id == ADMIN_CHAT_ID


def is_authorized(chat_id: int | None) -> bool:
    return chat_id is not None and (chat_id in AUTHORIZED_USERS or chat_id == ADMIN_CHAT_ID)


def parse_positive_int(raw: str) -> int | None:
    cleaned = raw.strip()
    if not re.fullmatch(r"\d{4,20}", cleaned):
        return None
    val = int(cleaned)
    return val if val > 0 else None


def is_valid_email(email: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", email.strip()))


def fetch_dd_cookie() -> str:
    headers = {
        "User-Agent": UA,
        "Accept": "*/*",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    resp = requests.post(DD_URL, headers=headers, data=DD_DATA, timeout=20)
    resp.raise_for_status()
    text = resp.text

    match = re.search(r"datadome=([^;&\"\s]+)", text)
    if not match:
        match = re.search(r'"cookie"\s*:\s*"[^"]*datadome=([^;&\"\s]+)', text)
    if not match:
        raise RuntimeError("Failed to extract datadome cookie")
    return match.group(1)


def send_otp_request(endpoint: str, email: str, dd_cookie: str) -> dict:
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Origin": ORIGIN,
        "Referer": f"{ORIGIN}/",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "cross-site",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    payload = {"email": email, "datadome": dd_cookie}
    resp = requests.post(endpoint, headers=headers, data=payload, timeout=20)
    resp.raise_for_status()
    return resp.json()


# =====================================
# REPLY KEYBOARDS
# =====================================

def otp_menu_keyboard(include_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(BTN_INGAME_OTP), KeyboardButton(BTN_UNSUB_OTP)],
        [
            KeyboardButton(BTN_LOOKUP),
            KeyboardButton(
                text=BTN_TARGET_LOOKUP,
                request_users=KeyboardButtonRequestUsers(
                    request_id=TARGET_REQUEST_ID,
                    user_is_bot=False,
                    max_quantity=1,
                    request_name=True,
                    request_username=True,
                ),
            ),
        ],
    ]
    if include_admin:
        rows.append([KeyboardButton(BTN_ADMIN_PANEL)])
    rows.append([KeyboardButton(BTN_MAIN_MENU)])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


def admin_panel_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(BTN_ADD_USER), KeyboardButton(BTN_DEL_ONE)],
            [KeyboardButton(BTN_DEL_ALL), KeyboardButton(BTN_STATS)],
            [KeyboardButton(BTN_MAIN_MENU)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton(BTN_CANCEL), KeyboardButton(BTN_MAIN_MENU)]],
        resize_keyboard=True,
        is_persistent=True,
    )


# =====================================
# NUMBER LOOKUP HELPERS
# =====================================

NAME_KEYS = {
    "name",
    "full_name",
    "fullname",
    "subscriber_name",
    "subscribername",
    "customer_name",
    "ownername",
    "user_name",
}

HIDDEN_JSON_KEYS = {
    "apiowner",
    "telegram",
    "developer",
}


def _normalize_key(key):
    return str(key).strip().lower().replace(" ", "").replace("_", "")


def _iter_names(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if _normalize_key(key) in NAME_KEYS and isinstance(value, str):
                if value.strip():
                    yield value.strip()
            yield from _iter_names(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_names(item)


def extract_name(data):
    if not isinstance(data, dict):
        return None
    for value in _iter_names(data):
        return value
    return None


def _strip_hidden_keys(node):
    if isinstance(node, dict):
        return {
            key: _strip_hidden_keys(value)
            for key, value in node.items()
            if _normalize_key(key) not in HIDDEN_JSON_KEYS
        }
    if isinstance(node, list):
        return [_strip_hidden_keys(item) for item in node]
    return node


def safe_api_result(data):
    if not isinstance(data, dict):
        return {"error": "The API returned an invalid JSON response."}
    return _strip_hidden_keys(copy.deepcopy(data))


async def lookup_number(number):
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(
            API_URL,
            params={"numb": number},
        )
        response.raise_for_status()
        return response.json()


async def send_long_output(message, text, reply_markup=None):
    limit = 3800
    chunks = [text[index:index + limit] for index in range(0, len(text), limit)]
    for index, chunk in enumerate(chunks, start=1):
        if len(chunks) > 1:
            chunk = f"📄 PART {index}/{len(chunks)}\n" + chunk
        await message.reply_text(
            chunk,
            disable_web_page_preview=True,
            reply_markup=reply_markup if index == len(chunks) else None,
        )


# =====================================
# ACCESS & COMMAND HANDLERS
# =====================================

async def deny_access(update: Update) -> None:
    msg = "🚫 Access Denied. You are not authorized to use this bot."
    if update.callback_query:
        await update.callback_query.answer("Access denied", show_alert=True)
        if update.callback_query.message:
            await update.callback_query.message.reply_text(msg)
    elif update.message:
        await update.message.reply_text(msg)


async def deny_admin(update: Update) -> None:
    msg = "⛔ Admin access restricted to the authorized administrator only."
    if update.callback_query:
        await update.callback_query.answer("Admin only", show_alert=True)
        if update.callback_query.message:
            await update.callback_query.message.reply_text(msg)
    elif update.message:
        await update.message.reply_text(msg)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_authorized(chat_id):
        await deny_access(update)
        return ConversationHandler.END

    context.user_data.clear()
    await update.message.reply_text(
        "🤖 *OTP & Lookup Console*\nSelect an option from the keyboard below:",
        parse_mode="Markdown",
        reply_markup=otp_menu_keyboard(include_admin=is_admin(chat_id)),
    )
    return OTP_MODE_STATE


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END

    context.user_data.clear()
    context.user_data["admin_authenticated"] = False
    await update.message.reply_text(
        "🔐 *Admin Authentication Required*\nEnter the admin password to unlock the Admin Panel:",
        parse_mode="Markdown",
        reply_markup=cancel_reply_keyboard(),
    )
    return ADMIN_PANEL_PASS_STATE


async def admin_verify_panel_password(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END

    entered = (update.message.text or "").strip()
    if entered in (BTN_CANCEL, BTN_MAIN_MENU):
        context.user_data.clear()
        await update.message.reply_text(
            "🤖 *OTP & Lookup Console*\nSelect an option below:",
            parse_mode="Markdown",
            reply_markup=otp_menu_keyboard(include_admin=True),
        )
        return OTP_MODE_STATE

    if entered != ADMIN_PASSWORD:
        context.user_data.clear()
        await update.message.reply_text(
            "❌ Wrong admin password. Returning to main menu.",
            reply_markup=otp_menu_keyboard(include_admin=True),
        )
        return OTP_MODE_STATE

    context.user_data["admin_authenticated"] = True
    await update.message.reply_text(
        "🔓 *Admin Panel Unlocked*\nSelect an operation:",
        parse_mode="Markdown",
        reply_markup=admin_panel_keyboard(),
    )
    return ConversationHandler.END


def ensure_panel_unlocked(context: ContextTypes.DEFAULT_TYPE) -> bool:
    return bool(context.user_data.get("admin_authenticated"))


async def handle_admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    async with STATE_LOCK:
        total_all = len(AUTHORIZED_USERS)
        added_users = sorted(u for u in AUTHORIZED_USERS if u != ADMIN_CHAT_ID)
    preview = ", ".join(f"`{u}`" for u in added_users[:15]) if added_users else "_None_"
    if len(added_users) > 15:
        preview += f" (+{len(added_users) - 15} more)"
    await update.message.reply_text(
        f"📊 *Authorized Summary*\n"
        f"• Total Authorized (incl. Admin): `{total_all}`\n"
        f"• Added Users (`{len(added_users)}`): {preview}\n"
        f"• Admin ID: `{ADMIN_CHAT_ID}`",
        parse_mode="Markdown",
        reply_markup=admin_panel_keyboard(),
    )
    return ConversationHandler.END


async def admin_receive_user_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END
    if not ensure_panel_unlocked(context):
        await update.message.reply_text("🔐 Enter admin password first:", reply_markup=cancel_reply_keyboard())
        return ADMIN_PANEL_PASS_STATE

    raw_text = (update.message.text or "").strip()
    if raw_text in (BTN_CANCEL, BTN_MAIN_MENU):
        await update.message.reply_text("👑 *Admin Panel*", parse_mode="Markdown", reply_markup=admin_panel_keyboard())
        return ConversationHandler.END

    target_user_id = parse_positive_int(raw_text)
    if target_user_id is None:
        await update.message.reply_text(
            "⚠️ Invalid Telegram ID. Send a valid positive numeric Telegram ID:",
            reply_markup=cancel_reply_keyboard(),
        )
        return ADMIN_USER_ID_STATE

    context.user_data["pending_tg_user_id"] = target_user_id
    await update.message.reply_text(
        f"✅ Telegram ID `{target_user_id}` verified.\n🔐 *Step 2/4:* Enter the authorization password:",
        parse_mode="Markdown",
        reply_markup=cancel_reply_keyboard(),
    )
    return ADMIN_ADD_PASS_STATE


async def admin_receive_add_password(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END
    if not ensure_panel_unlocked(context):
        await update.message.reply_text("🔐 Enter admin password first:", reply_markup=cancel_reply_keyboard())
        return ADMIN_PANEL_PASS_STATE

    entered_password = (update.message.text or "").strip()
    if entered_password in (BTN_CANCEL, BTN_MAIN_MENU):
        context.user_data.pop("pending_tg_user_id", None)
        await update.message.reply_text("👑 *Admin Panel*", parse_mode="Markdown", reply_markup=admin_panel_keyboard())
        return ConversationHandler.END

    if entered_password != ADMIN_PASSWORD:
        context.user_data.pop("pending_tg_user_id", None)
        await update.message.reply_text(
            "❌ Invalid authorization password. User creation aborted.",
            reply_markup=admin_panel_keyboard(),
        )
        return ConversationHandler.END

    target_user_id = context.user_data.get("pending_tg_user_id")
    confirm_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🆕 New", callback_data="admin:confirm_new")],
        [InlineKeyboardButton("❌ Cancel", callback_data="admin:open")],
    ])
    await update.message.reply_text(
        f"🔓 Password verified for Telegram ID `{target_user_id}`.\nClick *New* to proceed:",
        parse_mode="Markdown",
        reply_markup=confirm_kb,
    )
    return ADMIN_CONFIRM_NEW_STATE


async def admin_confirm_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END
    if not ensure_panel_unlocked(context):
        await query.answer("Password required", show_alert=True)
        return ADMIN_PANEL_PASS_STATE

    await query.answer()
    if query.data == "admin:open":
        context.user_data.pop("pending_tg_user_id", None)
        await query.edit_message_text("👑 *Admin Panel*", parse_mode="Markdown")
        await query.message.reply_text("Select an operation:", reply_markup=admin_panel_keyboard())
        return ConversationHandler.END

    await query.edit_message_text(
        "💬 *Step 4/4:* Enter the new user's numeric *Telegram Chat ID*:",
        parse_mode="Markdown",
    )
    return ADMIN_CHAT_ID_STATE


async def admin_receive_chat_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END
    if not ensure_panel_unlocked(context):
        await update.message.reply_text("🔐 Enter admin password first:", reply_markup=cancel_reply_keyboard())
        return ADMIN_PANEL_PASS_STATE

    raw_text = (update.message.text or "").strip()
    if raw_text in (BTN_CANCEL, BTN_MAIN_MENU):
        context.user_data.pop("pending_tg_user_id", None)
        await update.message.reply_text("👑 *Admin Panel*", parse_mode="Markdown", reply_markup=admin_panel_keyboard())
        return ConversationHandler.END

    new_chat_id = parse_positive_int(raw_text)
    if new_chat_id is None:
        await update.message.reply_text(
            "⚠️ Invalid Telegram Chat ID. Send a valid positive numeric Chat ID:",
            reply_markup=cancel_reply_keyboard(),
        )
        return ADMIN_CHAT_ID_STATE

    async with STATE_LOCK:
        AUTHORIZED_USERS.add(new_chat_id)
        save_authorized_users(AUTHORIZED_USERS)

    tg_user_id = context.user_data.pop("pending_tg_user_id", new_chat_id)
    await update.message.reply_text(
        f"✅ *User Authorized*\n• Telegram ID: `{tg_user_id}`\n• Chat ID: `{new_chat_id}`",
        parse_mode="Markdown",
        reply_markup=admin_panel_keyboard(),
    )
    return ConversationHandler.END


async def admin_delete_one_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END
    if not ensure_panel_unlocked(context):
        await update.message.reply_text("🔐 Enter admin password first:", reply_markup=cancel_reply_keyboard())
        return ADMIN_PANEL_PASS_STATE

    raw_text = (update.message.text or "").strip()
    if raw_text in (BTN_CANCEL, BTN_MAIN_MENU):
        await update.message.reply_text("👑 *Admin Panel*", parse_mode="Markdown", reply_markup=admin_panel_keyboard())
        return ConversationHandler.END

    target_id = parse_positive_int(raw_text)
    if target_id is None:
        await update.message.reply_text(
            "⚠️ Invalid ID format. Send a valid positive numeric ID to delete:",
            reply_markup=cancel_reply_keyboard(),
        )
        return ADMIN_DELETE_ONE_STATE

    if target_id == ADMIN_CHAT_ID:
        await update.message.reply_text(
            "⛔ Cannot delete the primary Admin Chat ID.",
            reply_markup=admin_panel_keyboard(),
        )
        return ConversationHandler.END

    async with STATE_LOCK:
        existed = target_id in AUTHORIZED_USERS
        if existed:
            AUTHORIZED_USERS.discard(target_id)
            save_authorized_users(AUTHORIZED_USERS)

    msg = (
        f"🗑️ Removed user `{target_id}` from authorized list."
        if existed
        else f"ℹ️ ID `{target_id}` was not in the authorized user list."
    )
    await update.message.reply_text(
        msg,
        parse_mode="Markdown",
        reply_markup=admin_panel_keyboard(),
    )
    return ConversationHandler.END


async def admin_delete_all_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_admin(chat_id):
        await deny_admin(update)
        return ConversationHandler.END
    if not ensure_panel_unlocked(context):
        await query.answer("Password required", show_alert=True)
        return ADMIN_PANEL_PASS_STATE

    await query.answer()
    if query.data == "admin:open":
        await query.edit_message_text("👑 *Admin Panel*\nDelete-all cancelled.", parse_mode="Markdown")
        await query.message.reply_text("Select an operation:", reply_markup=admin_panel_keyboard())
        return ConversationHandler.END

    async with STATE_LOCK:
        removed_count = len([u for u in AUTHORIZED_USERS if u != ADMIN_CHAT_ID])
        AUTHORIZED_USERS.clear()
        AUTHORIZED_USERS.add(ADMIN_CHAT_ID)
        save_authorized_users(AUTHORIZED_USERS)

    await query.edit_message_text(
        f"💣 *All Added Users Deleted*\nRemoved `{removed_count}` user(s). Admin `{ADMIN_CHAT_ID}` retained.",
        parse_mode="Markdown",
    )
    await query.message.reply_text("Select an operation:", reply_markup=admin_panel_keyboard())
    return ConversationHandler.END


# =====================================
# OTP & NUMBER LOOKUP EXECUTION
# =====================================

async def start_otp_flow(update: Update, context: ContextTypes.DEFAULT_TYPE, mode_key: str) -> int:
    label, endpoint = ENDPOINTS[mode_key]
    context.user_data["otp_mode"] = mode_key
    context.user_data["otp_label"] = label
    context.user_data["otp_endpoint"] = endpoint
    await update.message.reply_text(
        f"{label} selected.\n✉️ Enter target Gmail address (e.g., example@gmail.com):",
        reply_markup=cancel_reply_keyboard(),
    )
    return OTP_EMAIL_STATE


async def otp_receive_email_and_run(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_authorized(chat_id):
        await deny_access(update)
        return ConversationHandler.END

    raw_text = (update.message.text or "").strip()
    if raw_text in (BTN_CANCEL, BTN_MAIN_MENU):
        context.user_data.pop("otp_mode", None)
        context.user_data.pop("otp_label", None)
        context.user_data.pop("otp_endpoint", None)
        await update.message.reply_text(
            "🤖 *OTP & Lookup Console*\nSelect an option below:",
            parse_mode="Markdown",
            reply_markup=otp_menu_keyboard(include_admin=is_admin(chat_id)),
        )
        return OTP_MODE_STATE

    email = raw_text.lower()
    if not is_valid_email(email):
        await update.message.reply_text(
            "⚠️ Invalid email address. Enter a valid Gmail address (e.g., example@gmail.com):",
            reply_markup=cancel_reply_keyboard(),
        )
        return OTP_EMAIL_STATE

    endpoint = context.user_data.get("otp_endpoint")
    label = context.user_data.get("otp_label")
    if not endpoint or not label:
        await update.message.reply_text(
            "⚠️ Session expired. Pick an OTP option from the keyboard:",
            reply_markup=otp_menu_keyboard(include_admin=is_admin(chat_id)),
        )
        return OTP_MODE_STATE

    user_id = update.effective_user.id
    await update.message.reply_text(f"🚀 Executing {label} for `{email}`...", parse_mode="Markdown")

    try:
        dd_cookie = await asyncio.to_thread(fetch_dd_cookie)
        await update.message.reply_text(f"🍪 Cookie: `{dd_cookie[:25]}...`", parse_mode="Markdown")
        result = await asyncio.to_thread(send_otp_request, endpoint, email, dd_cookie)
    except Exception as exc:
        await update.message.reply_text(
            f"❌ Request failed: {exc}",
            reply_markup=otp_menu_keyboard(include_admin=is_admin(chat_id)),
        )
        return ConversationHandler.END

    if result.get("clear_datadome") is True and result.get("url"):
        captcha_url = result["url"]
        ev = asyncio.Event()
        CAPTCHA_EVENTS[user_id] = ev

        captcha_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🧩 Open CAPTCHA", url=captcha_url)],
            [InlineKeyboardButton("✅ Solved -> Resume", callback_data="captcha:solved")],
        ])
        await update.message.reply_text(
            "🧩 *CAPTCHA Required*\nSolve the challenge in the browser link, then tap *Solved -> Resume*.",
            parse_mode="Markdown",
            reply_markup=captcha_kb,
        )

        await ev.wait()
        CAPTCHA_EVENTS.pop(user_id, None)

        await update.message.reply_text("🔄 Resuming execution with fresh cookie...")
        try:
            dd_cookie = await asyncio.to_thread(fetch_dd_cookie)
            await update.message.reply_text(f"🍪 New Cookie: `{dd_cookie[:25]}...`", parse_mode="Markdown")
            result = await asyncio.to_thread(send_otp_request, endpoint, email, dd_cookie)
        except Exception as exc:
            await update.message.reply_text(
                f"❌ Retry failed: {exc}",
                reply_markup=otp_menu_keyboard(include_admin=is_admin(chat_id)),
            )
            return ConversationHandler.END

    await update.message.reply_text(
        f"📦 *Result ({label}):*\n`{result}`",
        parse_mode="Markdown",
        reply_markup=otp_menu_keyboard(include_admin=is_admin(chat_id)),
    )
    return ConversationHandler.END


async def run_number_lookup(update: Update, context: ContextTypes.DEFAULT_TYPE, raw_number: str) -> None:
    chat_id = update.effective_chat.id
    admin_flag = is_admin(chat_id)
    number = re.sub(r"[\s-]", "", raw_number)

    if not re.fullmatch(r"01[3-9]\d{8}", number):
        await update.message.reply_text(
            "❌ Invalid Number!\nSend a valid 11-digit BD mobile number.",
            reply_markup=cancel_reply_keyboard(),
        )
        return

    processing_message = await update.message.reply_text(
        "🔎 API Request Processing...\n⏳ Please wait..."
    )

    try:
        api_data = await lookup_number(number)
        safe_data = safe_api_result(api_data)
        name = extract_name(safe_data)

        output = (
            "🇧🇩 BD NUMBER LOOKUP BOT\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"👤 Name: {name or 'N/A'}\n"
            f"📞 Number: {number}\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            + json.dumps(safe_data, ensure_ascii=False, indent=2)
            + "\n\n━━━━━━━━━━━━━━━━━━\n"
            + f"👑 API Owner: {API_OWNER}\n"
            + f"✈️ Telegram: {TELEGRAM}\n"
            + f"💻 Developer: {DEVELOPER}\n"
            + "━━━━━━━━━━━━━━━━━━"
        )

        await processing_message.delete()
        await send_long_output(
            update.message,
            output,
            reply_markup=otp_menu_keyboard(include_admin=admin_flag),
        )
    except httpx.TimeoutException:
        await processing_message.edit_text("⏳ API Timeout!\nTry again later.")
        await update.message.reply_text(
            "Select an option:",
            reply_markup=otp_menu_keyboard(include_admin=admin_flag),
        )
    except httpx.HTTPStatusError as error:
        logger.warning("API HTTP error: %s", error)
        await processing_message.edit_text("❌ API Error!\nTry again later.")
        await update.message.reply_text(
            "Select an option:",
            reply_markup=otp_menu_keyboard(include_admin=admin_flag),
        )
    except Exception:
        logger.exception("Lookup failed")
        await processing_message.edit_text("❌ API Error!\nTry again later.")
        await update.message.reply_text(
            "Select an option:",
            reply_markup=otp_menu_keyboard(include_admin=admin_flag),
        )


async def users_shared(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_authorized(chat_id):
        await deny_access(update)
        return

    admin_flag = is_admin(chat_id)
    shared = update.effective_message.users_shared

    if not shared or not shared.users:
        await update.effective_message.reply_text(
            "❌ No user selected.",
            reply_markup=otp_menu_keyboard(include_admin=admin_flag),
        )
        return

    for user in shared.users:
        user_id = user.user_id
        first_name = user.first_name or "Unknown"
        last_name = f" {user.last_name}" if user.last_name else ""
        full_name = f"{first_name}{last_name}".strip()
        username_line = (
            f"🔗 Username: @{user.username}"
            if user.username
            else "🔗 Username: Not Available"
        )

        await update.effective_message.reply_text(
            "✅ LOOKUP SUCCESS\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            f"🆔 User ID: {user_id}\n"
            f"👤 Name: {full_name}\n"
            f"{username_line}"
        )

    await update.effective_message.reply_text(
        "🔎 Select another option:",
        reply_markup=otp_menu_keyboard(include_admin=admin_flag),
    )


async def reply_keyboard_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_authorized(chat_id):
        await deny_access(update)
        return ConversationHandler.END

    admin_flag = is_admin(chat_id)
    text = (update.message.text or "").strip()

    if text in (BTN_MAIN_MENU, BTN_CANCEL):
        context.user_data.clear()
        await update.message.reply_text(
            "🤖 *OTP & Lookup Console*\nSelect an option from the keyboard below:",
            parse_mode="Markdown",
            reply_markup=otp_menu_keyboard(include_admin=admin_flag),
        )
        return OTP_MODE_STATE

    if text == BTN_INGAME_OTP:
        return await start_otp_flow(update, context, "ingame")

    if text == BTN_UNSUB_OTP:
        return await start_otp_flow(update, context, "unsub")

    if text == BTN_LOOKUP:
        context.user_data["mode"] = "lookup"
        await update.message.reply_text(
            "🔎 Send the phone number you want to look up.\n\nExample: 017XXXXXXXX",
            reply_markup=cancel_reply_keyboard(),
        )
        return OTP_MODE_STATE

    if text == BTN_ADMIN_PANEL:
        if not admin_flag:
            await deny_admin(update)
            return ConversationHandler.END
        return await admin_cmd(update, context)

    if ensure_panel_unlocked(context) and admin_flag:
        if text == BTN_ADD_USER:
            await update.message.reply_text(
                "➕ *Add New User — Step 1/4*\nEnter the target user's numeric *Telegram ID*:",
                parse_mode="Markdown",
                reply_markup=cancel_reply_keyboard(),
            )
            return ADMIN_USER_ID_STATE

        if text == BTN_DEL_ONE:
            async with STATE_LOCK:
                added_users = sorted(u for u in AUTHORIZED_USERS if u != ADMIN_CHAT_ID)
            if not added_users:
                await update.message.reply_text(
                    f"ℹ️ No added users to delete. Admin account (`{ADMIN_CHAT_ID}`) is protected.",
                    parse_mode="Markdown",
                    reply_markup=admin_panel_keyboard(),
                )
                return ConversationHandler.END

            user_list_str = "\n".join(f"• `{u}`" for u in added_users)
            await update.message.reply_text(
                f"🗑️ *Delete One User*\nCurrent added users:\n{user_list_str}\n\n"
                f"Send the numeric *Chat ID / Telegram ID* to remove:",
                parse_mode="Markdown",
                reply_markup=cancel_reply_keyboard(),
            )
            return ADMIN_DELETE_ONE_STATE

        if text == BTN_DEL_ALL:
            async with STATE_LOCK:
                count_added = len([u for u in AUTHORIZED_USERS if u != ADMIN_CHAT_ID])
            if count_added == 0:
                await update.message.reply_text(
                    "ℹ️ There are currently `0` added users to delete.",
                    parse_mode="Markdown",
                    reply_markup=admin_panel_keyboard(),
                )
                return ConversationHandler.END

            confirm_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"💣 Confirm Delete All ({count_added})", callback_data="admin:del_all_yes")],
                [InlineKeyboardButton("↩️ Cancel", callback_data="admin:open")],
            ])
            await update.message.reply_text(
                f"⚠️ *Delete All Added Users?*\n"
                f"This will revoke access for `{count_added}` added user(s) while keeping Admin `{ADMIN_CHAT_ID}`.",
                parse_mode="Markdown",
                reply_markup=confirm_kb,
            )
            return ADMIN_DELETE_ALL_CONFIRM_STATE

        if text == BTN_STATS:
            return await handle_admin_stats(update, context)

    if context.user_data.get("mode") == "lookup":
        await run_number_lookup(update, context, text)
        return OTP_MODE_STATE

    await update.message.reply_text(
        "Please select an option from the keyboard below:",
        reply_markup=otp_menu_keyboard(include_admin=admin_flag),
    )
    return OTP_MODE_STATE


async def captcha_solved_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_authorized(chat_id):
        await deny_access(update)
        return

    await query.answer("Resuming...")
    user_id = update.effective_user.id
    ev = CAPTCHA_EVENTS.get(user_id)
    if ev:
        ev.set()
    await query.edit_message_reply_markup(reply_markup=None)


async def unauthorized_message_guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not is_authorized(chat_id):
        await deny_access(update)


def main() -> None:
    token = TELEGRAM_BOT_TOKEN.strip()
    if not token or token == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN at the top of the file or in the environment.")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    start_keepalive_server(PORT)
    save_authorized_users(AUTHORIZED_USERS)

    app = Application.builder().token(token).build()

    menu_filter = filters.TEXT & ~filters.COMMAND

    conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", start_cmd),
            CommandHandler("admin", admin_cmd),
            MessageHandler(menu_filter, reply_keyboard_router),
        ],
        states={
            OTP_MODE_STATE: [
                MessageHandler(menu_filter, reply_keyboard_router),
            ],
            OTP_EMAIL_STATE: [
                MessageHandler(menu_filter, otp_receive_email_and_run),
            ],
            ADMIN_PANEL_PASS_STATE: [
                MessageHandler(menu_filter, admin_verify_panel_password),
            ],
            ADMIN_USER_ID_STATE: [
                MessageHandler(menu_filter, admin_receive_user_id),
            ],
            ADMIN_ADD_PASS_STATE: [
                MessageHandler(menu_filter, admin_receive_add_password),
            ],
            ADMIN_CONFIRM_NEW_STATE: [
                CallbackQueryHandler(admin_confirm_new, pattern=r"^admin:(confirm_new|open)$"),
            ],
            ADMIN_CHAT_ID_STATE: [
                MessageHandler(menu_filter, admin_receive_chat_id),
            ],
            ADMIN_DELETE_ONE_STATE: [
                MessageHandler(menu_filter, admin_delete_one_user),
            ],
            ADMIN_DELETE_ALL_CONFIRM_STATE: [
                CallbackQueryHandler(admin_delete_all_confirm, pattern=r"^admin:(del_all_yes|open)$"),
            ],
        },
        fallbacks=[
            CommandHandler("start", start_cmd),
            CommandHandler("admin", admin_cmd),
        ],
        per_message=False,
        allow_reentry=True,
    )

    app.add_handler(conv)
    app.add_handler(
        MessageHandler(
            filters.StatusUpdate.USERS_SHARED,
            users_shared,
        )
    )
    app.add_handler(CallbackQueryHandler(captcha_solved_callback, pattern=r"^captcha:solved$"))
    app.add_handler(MessageHandler(filters.ALL, unauthorized_message_guard))

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
