import os
import json
import random
import asyncio
import datetime
import logging
from typing import Optional, Set
import pytz
import aiohttp
from aiohttp import web
from telegram import (
    Update,
    ReplyKeyboardMarkup,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Poll,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    PollAnswerHandler,
    ContextTypes,
    filters,
)

from question_engine import (
    SUBJECTS_BY_CATEGORY,
    DEFAULT_BATCH_SIZE,
    fetch_verified_subject_batch,
    fetch_verified_pdf_batch,
    format_poll_content,
    save_bank,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("professor_je_bot")

# ================= CONFIGURATION (Render Environment Variables) =================
TOKEN = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
SHEET_URL = os.getenv("SHEET_WEBAPP_URL", "YOUR_GOOGLE_APPS_SCRIPT_URL")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip() or "0")
RAW_GROUP_IDS = os.getenv("GROUP_CHAT_ID", "") or os.getenv("GROUP_CHAT_IDS", "")
NETLIFY_PREDICTOR_URL = os.getenv("PREDICTOR_URL", "https://your-upsssc-predictor.netlify.app")
PORT = int(os.getenv("PORT", 8080))
IST = pytz.timezone("Asia/Kolkata")
QUESTIONS_FILE = "questions.json"
GROUPS_FILE = "active_groups.json"
TMP_PDF_DIR = "/tmp/professor_docs"

# Background Pre-Loader settings (prevents 10-second wait on first click)
PRELOAD_MIN_PER_SUBJECT = int(os.getenv("PRELOAD_MIN_PER_SUBJECT", "4"))
PRELOAD_BATCH_SIZE = int(os.getenv("PRELOAD_BATCH_SIZE", "6"))
PRELOAD_SLEEP_SEC = float(os.getenv("PRELOAD_SLEEP_SEC", "6.0"))
# ================================================================================

os.makedirs(TMP_PDF_DIR, exist_ok=True)


def _parse_group_ids(raw: str) -> Set[int]:
    ids: Set[int] = set()
    for part in str(raw or "").replace(";", ",").replace(" ", ",").split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            gid = int(cleaned)
            if gid != 0:
                ids.add(gid)
        except ValueError:
            logger.warning(f"Invalid GROUP_CHAT_ID entry skipped: {cleaned}")
    return ids


def load_active_groups() -> Set[int]:
    groups = _parse_group_ids(RAW_GROUP_IDS)
    if os.path.exists(GROUPS_FILE):
        try:
            with open(GROUPS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                if isinstance(saved, dict):
                    for g in saved.get("added", []):
                        groups.add(int(g))
                    for g in saved.get("removed", []):
                        groups.discard(int(g))
        except Exception as e:
            logger.warning(f"Groups file load error: {e}")
    return groups


def _save_group_overrides(added: Set[int], removed: Set[int]):
    try:
        tmp = f"{GROUPS_FILE}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"added": sorted(added), "removed": sorted(removed)}, f, indent=2)
        os.replace(tmp, GROUPS_FILE)
    except Exception as e:
        logger.warning(f"Groups file save error: {e}")


ENV_GROUP_IDS = _parse_group_ids(RAW_GROUP_IDS)
ACTIVE_GROUPS: Set[int] = load_active_groups()
GROUP_ADDED_RUNTIME: Set[int] = ACTIVE_GROUPS - ENV_GROUP_IDS
GROUP_REMOVED_RUNTIME: Set[int] = ENV_GROUP_IDS - ACTIVE_GROUPS


def is_admin(user_id: int) -> bool:
    return ADMIN_ID != 0 and user_id == ADMIN_ID


def load_questions_bank(path: str = QUESTIONS_FILE):
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


QUESTIONS = load_questions_bank()

USER_CACHE = {}        # {user_id: {"name": str, "correct": int, "total": int}}
USER_SEEN = {}         # {user_id: set(question_signatures)}
USER_LANG = {}         # {user_id: "bi" | "hi" | "en"}  (default "bi" = Bilingual)
ACTIVE_POLLS = {}      # {poll_id: {"correct_id": int, "chat_id": int, "is_live": bool}}
LIVE_TESTS = {}        # {chat_id: {"scores": {user_id: {"name": str, "score": float}}, "active": bool}}
REFILL_LOCKS = {}      # {(cat, subject): asyncio.Lock()}

LANG_LABELS = {
    "bi": "🌐 Bilingual (Eng + हिंदी)",
    "hi": "🇮🇳 केवल हिंदी",
    "en": "🇬🇧 Only English",
}

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📚 Subject Wise MCQ", "📝 Live / Mock Test"],
        ["🏆 Leaderboard", "📊 My Progress"],
        ["🎯 JE-4612 Rank Predictor", "ℹ️ About"],
    ],
    resize_keyboard=True,
)


def get_user_lang(user_id: int) -> str:
    return USER_LANG.get(user_id, "bi")


def _q_sig(q: dict) -> str:
    return str(q.get("question_en") or q.get("question", "")).strip().lower()[:140]


# -------------------- GOOGLE SHEET SYNC HELPERS --------------------
async def sync_load_leaderboard():
    if not SHEET_URL.startswith("http"):
        return
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{SHEET_URL}?action=get_all", timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict):
                        for uid_str, info in data.items():
                            USER_CACHE[int(uid_str)] = info
                        logger.info(f"Google Sheet से {len(USER_CACHE)} यूज़र्स का डेटा लोड हुआ।")
    except Exception as e:
        logger.warning(f"Sheet Load Error: {e}")


async def sync_update_user(user_id: int, name: str, add_correct: int, add_total: int):
    USER_CACHE.setdefault(user_id, {"name": name, "correct": 0, "total": 0})
    USER_CACHE[user_id]["name"] = name
    USER_CACHE[user_id]["correct"] += add_correct
    USER_CACHE[user_id]["total"] += add_total

    if not SHEET_URL.startswith("http"):
        return
    try:
        params = {
            "action": "update",
            "user_id": str(user_id),
            "name": name,
            "correct": str(add_correct),
            "total": str(add_total),
        }
        async with aiohttp.ClientSession() as session:
            async with session.get(SHEET_URL, params=params, timeout=8) as _:
                pass
    except Exception as e:
        logger.warning(f"Sheet Update Error: {e}")


def get_subjects_by_category(cat: str):
    ordered = list(SUBJECTS_BY_CATEGORY.get(cat, []))
    existing_extra = sorted(
        list(
            set(
                q["subject"]
                for q in QUESTIONS
                if q.get("category", "Civil") == cat
                and q.get("subject")
                and q["subject"] not in ordered
            )
        )
    )
    return ordered + existing_extra


async def _silent_refill_subject(cat: str, subject: str, count: int = DEFAULT_BATCH_SIZE):
    global QUESTIONS
    key = (cat, subject)
    lock = REFILL_LOCKS.setdefault(key, asyncio.Lock())
    if lock.locked():
        return
    async with lock:
        new_items = await fetch_verified_subject_batch(
            category=cat,
            subject=subject,
            count=count,
            existing_questions=QUESTIONS,
        )
        if new_items:
            save_bank(new_items, QUESTIONS_FILE, overwrite=False)
            QUESTIONS = load_questions_bank(QUESTIONS_FILE)
            logger.info(f"Bank refilled: +{len(new_items)} items for [{cat} | {subject}] (Total: {len(QUESTIONS)})")


async def background_preloader():
    """
    Runs silently after startup so every Civil & Non-Tech subject already has
    ready-to-serve verified bilingual questions before students click.
    """
    await asyncio.sleep(3)
    logger.info("Background preloader started...")
    all_pairs = []
    for cat in ("Civil", "Non-Tech"):
        for sub in SUBJECTS_BY_CATEGORY.get(cat, []):
            all_pairs.append((cat, sub))

    for cat, sub in all_pairs:
        try:
            current_cnt = sum(
                1 for q in QUESTIONS if q.get("category", "Civil") == cat and q.get("subject") == sub
            )
            if current_cnt < PRELOAD_MIN_PER_SUBJECT:
                await _silent_refill_subject(cat, sub, count=PRELOAD_BATCH_SIZE)
                await asyncio.sleep(PRELOAD_SLEEP_SEC)
        except Exception as e:
            logger.warning(f"Preloader skipped [{cat} | {sub}]: {e}")
            await asyncio.sleep(PRELOAD_SLEEP_SEC)

    logger.info(f"Background preloader completed. Active bank size: {len(QUESTIONS)}")


def _cleanup_file(path: Optional[str]):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass


# -------------------- COMMANDS --------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user.id not in USER_CACHE:
        asyncio.create_task(sync_update_user(user.id, user.first_name, 0, 0))

    if update.effective_chat.type != "private":
        if update.effective_chat.id not in ACTIVE_GROUPS:
            return
        await update.message.reply_text(
            "👋 *The Professor Bot* सक्रिय है!\n"
            "• ग्रुप में रोज़ रात *9:00 PM* पर Auto Live Test होगा।\n"
            "• Subject-wise MCQ (Bilingual) और Rank Predictor के लिए मुझे प्राइवेट मैसेज (DM) करें।",
            parse_mode="Markdown",
        )
        return

    cur_lang = LANG_LABELS[get_user_lang(user.id)]
    text = (
        f"🙏 नमस्ते *{user.first_name}*!\n\n"
        "*The Professor — UPSSSC JE Civil Preparation Bot* में आपका स्वागत है।\n"
        "📚 नया व वेरिफाइड *UPSSSC JE* प्रश्न बैंक (Civil + Computer + UP GS) सक्रिय है।\n"
        f"🌐 वर्तमान भाषा मोड: *{cur_lang}*\n\n"
        "👇 नीचे दिए गए विकल्प चुनकर अपनी तैयारी शुरू करें:"
    )
    await update.message.reply_text(text, reply_markup=MAIN_KEYBOARD, parse_mode="Markdown")


async def admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID != 0 and update.effective_user.id != ADMIN_ID:
        return
    civil_cnt = sum(1 for q in QUESTIONS if q.get("category", "Civil") == "Civil")
    nontech_cnt = len(QUESTIONS) - civil_cnt
    loaded_subs = len(set(q.get("subject", "") for q in QUESTIONS if q.get("subject")))
    total_subs = sum(len(v) for v in SUBJECTS_BY_CATEGORY.values())
    await update.message.reply_text(
        f"📊 *Admin Dashboard*\n\n"
        f"👥 कुल रजिस्टर्ड छात्र: *{len(USER_CACHE)}*\n"
        f"📢 सक्रिय ग्रुप: *{len(ACTIVE_GROUPS)}*\n"
        f"📚 प्री-लोडेड विषय: *{loaded_subs}/{total_subs}*\n"
        f"🏗️ Civil प्रश्न (स्टॉक): *{civil_cnt:,}*\n"
        f"💻 Non-Tech प्रश्न (स्टॉक): *{nontech_cnt:,}*",
        parse_mode="Markdown",
    )


async def admin_sync_bank(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Hidden admin-only command (/sync) to clear old questions and restart background preload."""
    global QUESTIONS
    if not is_admin(update.effective_user.id):
        return

    save_bank([], QUESTIONS_FILE, overwrite=True)
    QUESTIONS = []
    USER_SEEN.clear()
    asyncio.create_task(background_preloader())
    await update.message.reply_text("✅ पुराना स्टॉक साफ़ हो गया। बैकग्राउंड में सभी विषयों के नए बाइलिंगुअल प्रश्न लोड शुरू हो गए हैं।")


# -------------------- MULTI-GROUP ADMIN CONTROLS --------------------
async def admin_add_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return

    target_id = None
    if context.args:
        try:
            target_id = int(context.args[0].strip())
        except ValueError:
            await update.message.reply_text("❌ सही Group Chat ID लिखें। उदाहरण: `/addgroup -1001234567890`", parse_mode="Markdown")
            return
    elif update.effective_chat.type != "private":
        target_id = update.effective_chat.id

    if not target_id:
        await update.message.reply_text("उपयोग: ग्रुप में `/addgroup` लिखें या DM में `/addgroup -100xxxxxxxxxx` भेजें।", parse_mode="Markdown")
        return

    ACTIVE_GROUPS.add(target_id)
    GROUP_REMOVED_RUNTIME.discard(target_id)
    if target_id not in ENV_GROUP_IDS:
        GROUP_ADDED_RUNTIME.add(target_id)
    _save_group_overrides(GROUP_ADDED_RUNTIME, GROUP_REMOVED_RUNTIME)

    await update.message.reply_text(
        f"✅ ग्रुप `{target_id}` अब *सक्रिय (ON)* है।\n"
        f"📢 कुल सक्रिय ग्रुप: *{len(ACTIVE_GROUPS)}*\n"
        "_(स्थायी सेव के लिए Render के `GROUP_CHAT_ID` में भी कॉमा लगाकर जोड़ दें)_",
        parse_mode="Markdown",
    )


async def admin_remove_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return

    target_id = None
    if context.args:
        try:
            target_id = int(context.args[0].strip())
        except ValueError:
            await update.message.reply_text("❌ सही Group Chat ID लिखें। उदाहरण: `/removegroup -1001234567890`", parse_mode="Markdown")
            return
    elif update.effective_chat.type != "private":
        target_id = update.effective_chat.id

    if not target_id:
        await update.message.reply_text("उपयोग: ग्रुप में `/removegroup` लिखें या DM में `/removegroup -100xxxxxxxxxx` भेजें।", parse_mode="Markdown")
        return

    ACTIVE_GROUPS.discard(target_id)
    GROUP_ADDED_RUNTIME.discard(target_id)
    if target_id in ENV_GROUP_IDS:
        GROUP_REMOVED_RUNTIME.add(target_id)
    _save_group_overrides(GROUP_ADDED_RUNTIME, GROUP_REMOVED_RUNTIME)

    await update.message.reply_text(
        f"⛔ ग्रुप `{target_id}` अब *बंद (OFF)* कर दिया गया है।\n"
        f"📢 शेष सक्रिय ग्रुप: *{len(ACTIVE_GROUPS)}*\n"
        "_(स्थायी रूप से हटाने के लिए Render के `GROUP_CHAT_ID` से भी यह ID हटा दें)_",
        parse_mode="Markdown",
    )


async def admin_list_groups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return

    if not ACTIVE_GROUPS:
        await update.message.reply_text("📢 अभी कोई भी ग्रुप सक्रिय नहीं है। `/addgroup -100xxxx` से जोड़ें।", parse_mode="Markdown")
        return

    lines = ["📢 *सक्रिय ग्रुप लिस्ट (Active Groups):*\n"]
    for idx, gid in enumerate(sorted(ACTIVE_GROUPS), 1):
        title = ""
        try:
            chat = await context.bot.get_chat(gid)
            if chat and chat.title:
                title = f" — {chat.title}"
        except Exception:
            pass
        lines.append(f"{idx}. `{gid}`{title}")

    lines.append("\n💡 *Render के लिए कॉमा-सेपरेटेड वैल्यू:*")
    lines.append(f"`{','.join(str(g) for g in sorted(ACTIVE_GROUPS))}`")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def admin_livetest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID != 0 and update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ यह कमांड केवल Admin के लिए है।")
        return

    if context.args:
        try:
            target_id = int(context.args[0].strip())
            if LIVE_TESTS.get(target_id, {}).get("active"):
                await update.message.reply_text(f"⚠️ ग्रुप `{target_id}` में पहले से Live Test चल रहा है!", parse_mode="Markdown")
                return
            asyncio.create_task(run_live_test(target_id, context, num_q=15))
            await update.message.reply_text(f"🚀 ग्रुप `{target_id}` में Live Test शुरू कर दिया गया।", parse_mode="Markdown")
            return
        except ValueError:
            pass

    if update.effective_chat.type != "private":
        cid = update.effective_chat.id
        if cid not in ACTIVE_GROUPS:
            await update.message.reply_text("⚠️ यह ग्रुप अभी बंद है। पहले `/addgroup` चलाकर इसे चालू करें।", parse_mode="Markdown")
            return
        if LIVE_TESTS.get(cid, {}).get("active"):
            await update.message.reply_text("⚠️ इस ग्रुप में पहले से एक Live Test चल रहा है!")
            return
        asyncio.create_task(run_live_test(cid, context, num_q=15))
        return

    if not ACTIVE_GROUPS:
        cid = update.effective_chat.id
        if LIVE_TESTS.get(cid, {}).get("active"):
            await update.message.reply_text("⚠️ पहले से एक Live Test चल रहा है!")
            return
        asyncio.create_task(run_live_test(cid, context, num_q=15))
        return

    started = 0
    for gid in list(ACTIVE_GROUPS):
        if not LIVE_TESTS.get(gid, {}).get("active"):
            asyncio.create_task(run_live_test(gid, context, num_q=15))
            started += 1
    await update.message.reply_text(f"🚀 *{started}* सक्रिय ग्रुप में Live Test शुरू कर दिया गया है।", parse_mode="Markdown")


async def admin_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID != 0 and update.effective_user.id != ADMIN_ID:
        return
    msg_text = " ".join(context.args)
    if not msg_text:
        await update.message.reply_text("उपयोग: `/broadcast आपका संदेश यहाँ लिखें`", parse_mode="Markdown")
        return

    sent = 0
    for uid in list(USER_CACHE.keys()):
        try:
            await context.bot.send_message(
                chat_id=uid,
                text=f"📢 *JE LOBBY महत्वपूर्ण सूचना*\n\n{msg_text}",
                parse_mode="Markdown",
            )
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass
    await update.message.reply_text(f"✅ संदेश *{sent}* छात्रों को भेज दिया गया।", parse_mode="Markdown")


async def handle_admin_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Silent admin-only PDF upload in private DM (ignored for regular users)."""
    global QUESTIONS
    if not update.message or not update.message.document:
        return
    if update.effective_chat.type != "private":
        return
    if not is_admin(update.effective_user.id):
        return

    doc = update.message.document
    cap = (update.message.caption or "").strip()
    count = 15
    subject_hint = "Building Materials"
    if cap:
        parts = cap.split()
        try:
            count = max(1, min(int(parts[0]), 20))
            if len(parts) > 1:
                subject_hint = " ".join(parts[1:]).strip()
        except ValueError:
            subject_hint = cap

    low_hint = subject_hint.lower()
    category = (
        "Non-Tech"
        if any(k in low_hint for k in ("computer", "up gk", "up general", "general studies", "current", "gs", "non-tech"))
        else "Civil"
    )

    status = await update.message.reply_text("⏳ फ़ाइल प्रोसेस हो रही है...")
    local_path = os.path.join(TMP_PDF_DIR, f"{int(datetime.datetime.now().timestamp())}.pdf")
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        await tg_file.download_to_drive(custom_path=local_path)
        items, msg = await fetch_verified_pdf_batch(
            pdf_path=local_path,
            count=count,
            subject_hint=subject_hint,
            category=category,
            existing_questions=QUESTIONS,
        )
        added = save_bank(items, QUESTIONS_FILE, overwrite=False)
        if added > 0:
            QUESTIONS = load_questions_bank(QUESTIONS_FILE)
        await status.edit_text(
            f"✅ बैंक अपडेट: *{added}* नए बाइलिंगुअल प्रश्न जोड़े गए ({category} • {subject_hint})। नोट: {msg}",
            parse_mode="Markdown",
        )
    except Exception as e:
        await status.edit_text(f"❌ त्रुटि: `{e}`", parse_mode="Markdown")
    finally:
        _cleanup_file(local_path)


# -------------------- MENU HANDLERS --------------------
def _build_stream_keyboard(user_id: int) -> InlineKeyboardMarkup:
    cur = get_user_lang(user_id)
    buttons = [
        [InlineKeyboardButton("🏗️ Civil Engineering (17 Subjects)", callback_data="cat_Civil")],
        [InlineKeyboardButton("💻 Computer & UP GS (Non-Tech)", callback_data="cat_Non-Tech")],
        [
            InlineKeyboardButton(
                f"{'✅ ' if cur == 'bi' else ''}🌐 Bilingual",
                callback_data="lang_bi",
            ),
            InlineKeyboardButton(
                f"{'✅ ' if cur == 'hi' else ''}🇮🇳 हिंदी",
                callback_data="lang_hi",
            ),
            InlineKeyboardButton(
                f"{'✅ ' if cur == 'en' else ''}🇬🇧 English",
                callback_data="lang_en",
            ),
        ],
    ]
    return InlineKeyboardMarkup(buttons)


async def handle_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    if update.effective_chat.type != "private":
        return

    text = update.message.text.strip()
    user = update.effective_user
    chat_id = update.effective_chat.id

    if context.user_data.get("awaiting_rank_input"):
        context.user_data["awaiting_rank_input"] = False
        await calculate_upsssc_rank(update, text)
        return

    if text == "📚 Subject Wise MCQ":
        await update.message.reply_text(
            f"📂 *पहले अपनी स्ट्रीम / सेक्शन चुनें:*\n_(भाषा मोड: {LANG_LABELS[get_user_lang(user.id)]})_",
            reply_markup=_build_stream_keyboard(user.id),
            parse_mode="Markdown",
        )

    elif text == "📝 Live / Mock Test":
        if LIVE_TESTS.get(chat_id, {}).get("active"):
            await update.message.reply_text("⚠️ आपका एक Mock Test पहले से चल रहा है!")
            return
        asyncio.create_task(run_live_test(chat_id, context, num_q=10, lang=get_user_lang(user.id)))

    elif text == "🏆 Leaderboard":
        if not USER_CACHE:
            await update.message.reply_text("🏆 अभी लीडरबोर्ड खाली है। पहले क्विज़ हल करें!")
            return
        ranked = sorted(USER_CACHE.values(), key=lambda x: x["correct"], reverse=True)[:10]
        lines = ["🏆 *UPSSSC JE Toppers Leaderboard*\n"]
        medals = ["🥇", "🥈", "🥉"]
        for i, u in enumerate(ranked, 1):
            badge = medals[i - 1] if i <= 3 else f"{i}."
            acc = (u["correct"] / u["total"] * 100) if u["total"] > 0 else 0
            lines.append(f"{badge} *{u['name']}* — {u['correct']}/{u['total']} ({acc:.0f}%)")
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")

    elif text == "📊 My Progress":
        stats = USER_CACHE.get(user.id, {"correct": 0, "total": 0})
        acc = (stats["correct"] / stats["total"] * 100) if stats["total"] > 0 else 0
        motivation = (
            "🔥 शानदार तैयारी! निरंतरता बनाए रखें।"
            if acc >= 70
            else "💪 रोज़ाना प्रैक्टिस करें, स्कोर ज़रूर बढ़ेगा!"
        )
        msg = (
            f"📊 *आपकी प्रोग्रेस रिपोर्ट ({user.first_name})*\n\n"
            f"📝 कुल हल किए गए प्रश्न: *{stats['total']}*\n"
            f"✅ सही उत्तर: *{stats['correct']}*\n"
            f"🎯 एक्यूरेसी: *{acc:.1f}%*\n\n"
            f"_{motivation}_"
        )
        await update.message.reply_text(msg, parse_mode="Markdown")

    elif text == "🎯 JE-4612 Rank Predictor":
        context.user_data["awaiting_rank_input"] = True
        msg = (
            "🎯 *UPSSSC JE Civil (4612 Posts) Rank Predictor*\n\n"
            "अपने अंक (100 में से) और कैटेगरी लिखकर भेजें:\n"
            "• उदाहरण: `62.5 OBC`\n"
            "• उदाहरण: `65.25 UR`\n"
            "• उदाहरण: `56.5 SC FEMALE`\n"
            "• उदाहरण: `61.0 EWS`\n\n"
            "_(यहाँ अपना स्कोर टाइप करें 👇)_"
        )
        await update.message.reply_text(msg, parse_mode="Markdown")

    elif text == "ℹ️ About":
        msg = (
            "ℹ️ *The Professor — UPSSSC JE Civil Bot*\n\n"
            "🎯 *मिशन:* आगामी UPSSSC JE Civil भर्ती के लिए स्तरीय और नियमित अभ्यास।\n"
            "📚 *फीचर्स:*\n"
            "• संपूर्ण UPSSSC JE Civil + Computer + UP GS (Bilingual) Quiz Polls\n"
            "• Auto-Timer Live Test (+1 / -0.25 Marking)\n"
            "• UPSSSC JE 4612 Rank & Department Predictor\n\n"
            "👨‍💻 *Powered by JE LOBBY*"
        )
        await update.message.reply_text(msg, parse_mode="Markdown")


# -------------------- CALLBACKS (CATEGORY, LANGUAGE & SUBJECT QUIZ) --------------------
async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global QUESTIONS
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = query.from_user.id

    if data.startswith("lang_"):
        chosen = data.replace("lang_", "")
        if chosen in LANG_LABELS:
            USER_LANG[user_id] = chosen
            try:
                await query.message.edit_text(
                    f"📂 *पहले अपनी स्ट्रीम / सेक्शन चुनें:*\n_(भाषा मोड: {LANG_LABELS[chosen]})_",
                    reply_markup=_build_stream_keyboard(user_id),
                    parse_mode="Markdown",
                )
            except Exception:
                await query.message.reply_text(f"✅ भाषा सेट की गई: *{LANG_LABELS[chosen]}*", parse_mode="Markdown")
        return

    if data.startswith("cat_"):
        cat = data.replace("cat_", "")
        subjects = get_subjects_by_category(cat)

        buttons = []
        row = []
        for sub in subjects:
            row.append(InlineKeyboardButton(f"📘 {sub}", callback_data=f"sub_{cat}|{sub}"))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        await query.message.reply_text(
            f"📚 *{cat} — विषय चुनें ({LANG_LABELS[get_user_lang(user_id)]}):*",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown",
        )

    elif data.startswith("sub_"):
        payload = data.replace("sub_", "")
        cat, subject = payload.split("|", 1)

        seen_set = USER_SEEN.setdefault(user_id, set())
        pool = [
            q for q in QUESTIONS
            if q.get("category", "Civil") == cat and q.get("subject") == subject
        ]
        unseen_pool = [q for q in pool if _q_sig(q) not in seen_set]

        if not unseen_pool:
            wait_msg = await query.message.reply_text("⏳ प्रश्न लोड हो रहा है...")
            await _silent_refill_subject(cat, subject, count=DEFAULT_BATCH_SIZE)
            try:
                await wait_msg.delete()
            except Exception:
                pass
            pool = [
                q for q in QUESTIONS
                if q.get("category", "Civil") == cat and q.get("subject") == subject
            ]
            unseen_pool = [q for q in pool if _q_sig(q) not in seen_set]

        if not unseen_pool and pool:
            unseen_pool = pool
            asyncio.create_task(_silent_refill_subject(cat, subject, count=DEFAULT_BATCH_SIZE))

        if not unseen_pool:
            await query.message.reply_text("⚠️ अभी नेटवर्क व्यस्त है, कृपया 5 सेकंड बाद पुनः प्रयास करें।")
            return

        if len(unseen_pool) <= 3:
            asyncio.create_task(_silent_refill_subject(cat, subject, count=DEFAULT_BATCH_SIZE))

        q = random.choice(unseen_pool)
        seen_set.add(_q_sig(q))

        lang = get_user_lang(user_id)
        q_text, opts, exp = format_poll_content(q, lang=lang, prefix=f"[{subject}] ")

        next_btn = InlineKeyboardMarkup(
            [[InlineKeyboardButton("➡️ अगला सवाल (Next MCQ)", callback_data=f"sub_{cat}|{subject}")]]
        )
        sent_poll = await query.message.reply_poll(
            question=q_text,
            options=opts,
            type=Poll.QUIZ,
            correct_option_id=int(q["correct_id"]),
            explanation=exp,
            is_anonymous=False,
            reply_markup=next_btn,
        )
        ACTIVE_POLLS[sent_poll.poll.id] = {
            "correct_id": int(q["correct_id"]),
            "chat_id": query.message.chat_id,
            "is_live": False,
        }


# -------------------- LIVE TEST ENGINE --------------------
async def run_live_test(chat_id: int, context: ContextTypes.DEFAULT_TYPE, num_q: int = 15, lang: str = "bi"):
    global QUESTIONS
    LIVE_TESTS[chat_id] = {"scores": {}, "active": True}

    try:
        if len(QUESTIONS) < num_q:
            wait_msg = await context.bot.send_message(chat_id=chat_id, text="⏳ टेस्ट पेपर तैयार हो रहा है...")
            picks = random.sample(SUBJECTS_BY_CATEGORY["Civil"], k=min(3, len(SUBJECTS_BY_CATEGORY["Civil"])))
            for sub in picks:
                await _silent_refill_subject("Civil", sub, count=max(6, num_q // 2))
            try:
                await wait_msg.delete()
            except Exception:
                pass

        if not QUESTIONS:
            await context.bot.send_message(chat_id=chat_id, text="⚠️ अभी टेस्ट पेपर लोड नहीं हो सका, कृपया थोड़ी देर बाद प्रयास करें।")
            return

        test_qs = random.sample(QUESTIONS, min(num_q, len(QUESTIONS)))

        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "🚨 *UPSSSC JE LIVE TEST शुरू हो रहा है!*\n\n"
                f"📌 कुल प्रश्न: *{len(test_qs)}* (सभी विषयों से मिक्स • Bilingual)\n"
                "⏱️ समय प्रति प्रश्न: *25 सेकंड*\n"
                "📊 मार्किंग: *+1 सही | -0.25 गलत*\n\n"
                "तैयार हो जाइए... पहला प्रश्न 5 सेकंड में!"
            ),
            parse_mode="Markdown",
        )
        await asyncio.sleep(5)

        for idx, q in enumerate(test_qs, 1):
            q_text, opts, exp = format_poll_content(
                q,
                lang=lang,
                prefix=f"Q{idx}/{len(test_qs)} [{q['subject']}]: ",
            )
            sent_poll = await context.bot.send_poll(
                chat_id=chat_id,
                question=q_text,
                options=opts,
                type=Poll.QUIZ,
                correct_option_id=int(q["correct_id"]),
                explanation=exp,
                open_period=25,
                is_anonymous=False,
            )
            ACTIVE_POLLS[sent_poll.poll.id] = {
                "correct_id": int(q["correct_id"]),
                "chat_id": chat_id,
                "is_live": True,
            }
            await asyncio.sleep(27)

        scores = LIVE_TESTS[chat_id]["scores"]
        if not scores:
            await context.bot.send_message(
                chat_id=chat_id, text="⏱️ *Live Test समाप्त!* इस राउंड में कोई उत्तर दर्ज नहीं हुआ।", parse_mode="Markdown"
            )
            return

        ranked = sorted(scores.values(), key=lambda x: x["score"], reverse=True)
        medals = ["🥇", "🥈", "🥉"]
        res_lines = ["🏁 *LIVE TEST FINAL SCORECARD*\n"]
        for i, u in enumerate(ranked[:15], 1):
            badge = medals[i - 1] if i <= 3 else f"{i}."
            res_lines.append(f"{badge} *{u['name']}* — `{u['score']:.2f}` अंक")

        res_lines.append("\n🔥 _शानदार प्रयास! रोज़ प्रैक्टिस जारी रखें।_")
        await context.bot.send_message(chat_id=chat_id, text="\n".join(res_lines), parse_mode="Markdown")
    except Exception as e:
        logger.warning(f"Live test error in chat {chat_id}: {e}")
    finally:
        LIVE_TESTS[chat_id]["active"] = False


async def handle_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    answer = update.poll_answer
    poll_id = answer.poll_id
    user = answer.user
    if poll_id not in ACTIVE_POLLS or not answer.option_ids:
        return

    poll_info = ACTIVE_POLLS[poll_id]
    is_correct = answer.option_ids[0] == poll_info["correct_id"]

    asyncio.create_task(sync_update_user(user.id, user.first_name, 1 if is_correct else 0, 1))

    chat_id = poll_info["chat_id"]
    if poll_info["is_live"] and LIVE_TESTS.get(chat_id, {}).get("active"):
        LIVE_TESTS[chat_id]["scores"].setdefault(user.id, {"name": user.first_name, "score": 0.0})
        LIVE_TESTS[chat_id]["scores"][user.id]["score"] += 1.0 if is_correct else -0.25


# -------------------- UPSSSC JE 4612 RANK PREDICTOR --------------------
async def calculate_upsssc_rank(update: Update, raw_text: str):
    parts = raw_text.strip().upper().split()
    try:
        marks = float(parts[0])
        if marks < 0 or marks > 100:
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            "❌ कृपया सही अंक लिखें (0 से 100 के बीच)। उदाहरण: `62.5 OBC`", parse_mode="Markdown"
        )
        return

    cat = parts[1] if len(parts) > 1 else "UR"
    horiz = parts[2] if len(parts) > 2 else ""

    if marks >= 74:
        est_rank = max(1, int((86 - marks) * 28))
    elif marks >= 67:
        est_rank = int(340 + (74 - marks) * 165)
    elif marks >= 62:
        est_rank = int(1495 + (67 - marks) * 320)
    elif marks >= 57:
        est_rank = int(3095 + (62 - marks) * 480)
    else:
        est_rank = int(5495 + (57 - marks) * 650)

    if horiz in ["FEMALE", "DFF", "PH", "EX"]:
        status = "✅ Strong Selection & Good Dept Chance (Horizontal Quota)"
        dept = "UP PWD / Irrigation / RED (प्राथमिकता अनुसार प्रबल संभावना)"
    elif cat == "UR":
        if marks >= 66.5:
            status = "✅ Safe for Final Selection & UP PWD"
            dept = "UP PWD (1092) / Irrigation (720)"
        elif marks >= 63.0:
            status = "✅ Strong Final Selection Chance"
            dept = "RED (765) / Irrigation / Jal Nigam (693)"
        elif marks >= 59.5:
            status = "🟡 DV Call Expected (Borderline Final)"
            dept = "Jal Nigam / Minor Dept (अंतिम कटऑफ पर निर्भर)"
        else:
            status = "🟠 DV Call Possible — आगामी भर्ती की तैयारी जारी रखें"
            dept = "आगामी UPSSSC JE भर्ती पर फोकस करें"
    elif cat in ["OBC", "EWS"]:
        if marks >= 64.5:
            status = "✅ Safe for Final Selection & UP PWD"
            dept = "UP PWD (1092) / RED (765)"
        elif marks >= 61.0:
            status = "✅ Strong Final Selection Chance"
            dept = "RED / Irrigation / Jal Nigam"
        elif marks >= 57.5:
            status = "🟡 DV Call Expected (Borderline Final)"
            dept = "Jal Nigam / Parishad / Nigam Posts"
        else:
            status = "🟠 DV Call Possible — आगामी भर्ती की तैयारी जारी रखें"
            dept = "आगामी UPSSSC JE भर्ती पर फोकस करें"
    elif cat == "SC":
        if marks >= 57.5:
            status = "✅ Safe for Final Selection & Top Dept"
            dept = "UP PWD / RED / Irrigation"
        elif marks >= 53.5:
            status = "✅ Strong Final Selection Chance"
            dept = "Irrigation / Jal Nigam / RED"
        else:
            status = "🟡 DV Call / Borderline"
            dept = "आगामी भर्ती की तैयारी जारी रखें"
    else:
        if marks >= 49.0:
            status = "✅ Safe for Final Selection"
            dept = "UP PWD / Irrigation / Jal Nigam"
        else:
            status = "🟡 DV Call Possible"
            dept = "आगामी भर्ती की तैयारी जारी रखें"

    reply = (
        f"🎯 *UPSSSC JE Civil (4612 Posts) विश्लेषण*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📝 स्कोर: *{marks} / 100*\n"
        f"🏷️ कैटेगरी: *{cat} {horiz}*\n"
        f"🏅 अनुमानित ओवरऑल रैंक: *~{est_rank:,}*\n"
        f"📌 स्थिति: *{status}*\n"
        f"🏛️ संभावित विभाग: *{dept}*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💡 _विस्तृत सीट मैट्रिक्स के लिए नीचे दिए गए वेब टूल को देखें:_"
    )
    btn = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🌐 Open Detailed Rank Predictor Web", url=NETLIFY_PREDICTOR_URL)]]
    )
    await update.message.reply_text(reply, reply_markup=btn, parse_mode="Markdown")


# -------------------- SCHEDULED DAILY LIVE TEST (9:00 PM IST) --------------------
async def scheduled_daily_test(context: ContextTypes.DEFAULT_TYPE):
    for gid in list(ACTIVE_GROUPS):
        if not LIVE_TESTS.get(gid, {}).get("active"):
            asyncio.create_task(run_live_test(gid, context, num_q=15, lang="bi"))


# -------------------- RENDER FREE HEALTH SERVER --------------------
async def health_check(request):
    return web.Response(text="The Professor UPSSSC JE Bot is Running 24/7!")


async def main():
    await sync_load_leaderboard()

    app = ApplicationBuilder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stats", admin_stats))
    app.add_handler(CommandHandler("sync", admin_sync_bank))
    app.add_handler(CommandHandler("addgroup", admin_add_group))
    app.add_handler(CommandHandler("removegroup", admin_remove_group))
    app.add_handler(CommandHandler("groups", admin_list_groups))
    app.add_handler(CommandHandler("livetest", admin_livetest))
    app.add_handler(CommandHandler("broadcast", admin_broadcast))
    app.add_handler(MessageHandler(filters.Document.PDF, handle_admin_pdf))
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(PollAnswerHandler(handle_poll_answer))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_menu))

    if app.job_queue:
        app.job_queue.run_daily(
            scheduled_daily_test,
            time=datetime.time(hour=21, minute=0, tzinfo=IST),
        )

    web_app = web.Application()
    web_app.router.add_get("/", health_check)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    await app.initialize()
    await app.start()
    await app.updater.start_polling()

    # स्टार्ट होते ही बैकग्राउंड में सभी विषयों के सवाल पहले से लोड करें
    asyncio.create_task(background_preloader())

    logger.info(f"Bot & Health Server live on port {PORT} | Active Groups: {sorted(ACTIVE_GROUPS)}")
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
