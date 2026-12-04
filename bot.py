import os
import json
import random
import asyncio
import datetime
import logging
import html
import hashlib
import urllib.parse
from typing import Dict, List, Optional, Set, Tuple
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

# Background Pre-Loader settings
PRELOAD_MIN_CIVIL = int(os.getenv("PRELOAD_MIN_CIVIL", "5"))
PRELOAD_MIN_COMPUTER = int(os.getenv("PRELOAD_MIN_COMPUTER", "16"))
PRELOAD_MIN_UPGS = int(os.getenv("PRELOAD_MIN_UPGS", "10"))
PRELOAD_BATCH_SIZE = int(os.getenv("PRELOAD_BATCH_SIZE", "6"))
PRELOAD_SLEEP_SEC = float(os.getenv("PRELOAD_SLEEP_SEC", "5.5"))

# VIP & Daily Free Quota Configuration (₹159 for 365 Days / 1 Year)
VIP_ENABLED = os.getenv("VIP_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
FREE_DAILY_LIMIT = int(os.getenv("FREE_DAILY_LIMIT", "30"))
VIP_PRICE = int(os.getenv("VIP_PRICE", "159"))
VIP_DAYS = int(os.getenv("VIP_DAYS", "365"))
UPI_ID = os.getenv("UPI_ID", "theprofessorst@ybl").strip()
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@theprofessorST").strip()
UPI_NAME = os.getenv("UPI_NAME", "The Professor JE").strip()
VIP_QR_URL = os.getenv("VIP_QR_URL", "").strip()
PUBLIC_BASE_URL = (os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")

# Exam Schedule Distributions
# Daily 9:00 PM MCQ: 25Q (12 Civil + 5 Computer + 8 UP GS & UP Current Affairs), +1 / 0
DAILY_MCQ_SPEC = {"civil": 12, "computer": 5, "upgs": 8, "neg_mark": 0.0, "title": "DAILY MCQ TEST (25Q)"}
# Sunday 7:00 PM Grand Mock: 100Q (65 Civil + 15 Computer + 20 UP GS & UP Current Affairs), +1 / -0.25
SUNDAY_MOCK_SPEC = {"civil": 65, "computer": 15, "upgs": 20, "neg_mark": 0.25, "title": "SUNDAY GRAND MOCK TEST (100Q)"}

COMPUTER_SUBJECT = "Computer Knowledge"
UP_GS_SUBJECTS = {"UP General Knowledge", "UP Current Affairs", "Current Affairs", "General Studies"}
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


def load_questions_bank(path: str = QUESTIONS_FILE) -> List[dict]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


QUESTIONS: List[dict] = load_questions_bank()

USER_CACHE: Dict[int, dict] = {}         # {user_id: {"name": str, "correct": int, "total": int}}
VIP_CACHE: Dict[int, dict] = {}          # {user_id: {"name": str, "plan": str, "expiry": "YYYY-MM-DD", "status": str}}
BLOCKED_SIGS: Set[str] = set()           # Signatures blocked via Report -> Delete & Block
DAILY_USAGE: Dict[int, dict] = {}        # {user_id: {"date": "YYYY-MM-DD", "count": int}}
USER_SEEN: Dict[int, Set[str]] = {}      # {user_id: set(question_signatures)}
USER_LANG: Dict[int, str] = {}           # {user_id: "bi" | "hi" | "en"}
SUBJECT_SESSIONS: Dict[int, dict] = {}   # {user_id: {"cat": str, "subject": str, "correct": int, "wrong": int, "total": int, "active": bool}}
ACTIVE_POLLS: Dict[str, dict] = {}       # {poll_id: {"correct_id": int, "chat_id": int, "is_live": bool, "user_id": int, "subject": str}}
LIVE_TESTS: Dict[int, dict] = {}         # {chat_id: {"scores": {}, "active": bool, "neg_mark": float, "stop_requested": bool, "title": str}}
REFILL_LOCKS: Dict[Tuple[str, str], asyncio.Lock] = {}

# Report cache: maps short ID -> question dict + reporter tracking
SENT_QUESTION_MAP: Dict[str, dict] = {}
REPORTED_BY_USER: Set[Tuple[int, str]] = set()
_Q_TOKEN_COUNTER = 0

LANG_LABELS = {
    "bi": "🌐 Bilingual (Eng + हिंदी)",
    "hi": "🇮🇳 केवल हिंदी",
    "en": "🇬🇧 Only English",
}

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📚 Subject Wise MCQ", "📝 Live / Mock Test"],
        ["🏆 Leaderboard", "📊 My Progress"],
        ["🎯 JE-4612 Rank Predictor", "👑 VIP Pass"],
        ["ℹ️ About"],
    ],
    resize_keyboard=True,
)


def _today_ist() -> datetime.date:
    return datetime.datetime.now(IST).date()


def _today_ist_str() -> str:
    return _today_ist().strftime("%Y-%m-%d")


def _vip_duration_label(days: int = VIP_DAYS) -> str:
    if days == 365:
        return "365 दिन (1 साल)"
    if days == 90:
        return "90 दिन (3 महीने)"
    return f"{days} दिन"


def get_user_lang(user_id: int) -> str:
    return USER_LANG.get(user_id, "bi")


def _q_sig(q: dict) -> str:
    return str(q.get("question_en") or q.get("question", "")).strip().lower()[:140]


def _register_sent_question(q: dict) -> str:
    global _Q_TOKEN_COUNTER
    _Q_TOKEN_COUNTER += 1
    qid = str(_Q_TOKEN_COUNTER)
    SENT_QUESTION_MAP[qid] = q
    # Keep memory bounded (~2500 latest polls)
    if len(SENT_QUESTION_MAP) > 2500:
        oldest_key = next(iter(SENT_QUESTION_MAP))
        SENT_QUESTION_MAP.pop(oldest_key, None)
    return qid


def _purge_blocked_from_memory():
    global QUESTIONS
    if not BLOCKED_SIGS:
        return
    before = len(QUESTIONS)
    QUESTIONS = [q for q in QUESTIONS if _q_sig(q) not in BLOCKED_SIGS]
    if len(QUESTIONS) != before:
        save_bank(QUESTIONS, QUESTIONS_FILE, overwrite=True)


# -------------------- VIP & DAILY QUOTA HELPERS --------------------
def is_vip_user(user_id: int) -> bool:
    if is_admin(user_id):
        return True
    info = VIP_CACHE.get(user_id)
    if not info:
        return False
    status = str(info.get("status", "ACTIVE")).strip().upper()
    if status != "ACTIVE":
        return False
    exp_str = str(info.get("expiry", "")).strip()
    if not exp_str:
        return False
    try:
        exp_date = datetime.date.fromisoformat(exp_str[:10])
        return exp_date >= _today_ist()
    except ValueError:
        return False


def get_vip_expiry_str(user_id: int) -> Optional[str]:
    if is_admin(user_id):
        return "Lifetime (Admin)"
    info = VIP_CACHE.get(user_id)
    if not info or not is_vip_user(user_id):
        return None
    return str(info.get("expiry", ""))[:10]


def get_daily_used(user_id: int) -> int:
    today = _today_ist_str()
    rec = DAILY_USAGE.get(user_id)
    if not rec or rec.get("date") != today:
        DAILY_USAGE[user_id] = {"date": today, "count": 0}
        return 0
    return int(rec.get("count", 0))


def increment_daily_usage(user_id: int, amount: int = 1) -> int:
    today = _today_ist_str()
    rec = DAILY_USAGE.get(user_id)
    if not rec or rec.get("date") != today:
        rec = {"date": today, "count": 0}
        DAILY_USAGE[user_id] = rec
    rec["count"] = int(rec.get("count", 0)) + amount
    return rec["count"]


def check_free_quota(user_id: int) -> Tuple[bool, int]:
    if not VIP_ENABLED or is_vip_user(user_id):
        return True, 999999
    used = get_daily_used(user_id)
    remaining = max(0, FREE_DAILY_LIMIT - used)
    return remaining > 0, remaining


def build_upi_query(user_id: Optional[int] = None) -> str:
    note = f"The Professor VIP {VIP_DAYS}D" + (f" UID {user_id}" if user_id else "")
    params = {
        "pa": UPI_ID,
        "pn": UPI_NAME,
        "am": str(VIP_PRICE),
        "cu": "INR",
        "tn": note,
    }
    return urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def build_upi_uri(user_id: Optional[int] = None) -> str:
    return f"upi://pay?{build_upi_query(user_id)}"


def build_pay_link(user_id: Optional[int] = None) -> str:
    if not PUBLIC_BASE_URL.startswith("http"):
        return ""
    suffix = f"?uid={user_id}" if user_id else ""
    return f"{PUBLIC_BASE_URL}/pay{suffix}"


def _qr_image_url_for_upi() -> str:
    if VIP_QR_URL.startswith("http"):
        return VIP_QR_URL
    encoded_upi = urllib.parse.quote(build_upi_uri(), safe="")
    return f"https://quickchart.io/qr?size=520&margin=2&ecLevel=M&text={encoded_upi}"


async def get_vip_qr_file_path() -> Optional[str]:
    """
    Returns local path to a crisp UPI QR PNG image.
    Priority: 1) custom vip_qr.png in repo, 2) cached dynamic QR in /tmp, 3) fetched PNG via QuickChart/QRServer.
    """
    if os.path.exists("vip_qr.png") and os.path.getsize("vip_qr.png") > 100:
        return "vip_qr.png"

    sig_src = f"{VIP_QR_URL}|{UPI_ID}|{UPI_NAME}|{VIP_PRICE}|{VIP_DAYS}"
    cache_key = hashlib.md5(sig_src.encode("utf-8")).hexdigest()[:12]
    cached_path = os.path.join(TMP_PDF_DIR, f"vip_qr_{cache_key}.png")
    if os.path.exists(cached_path) and os.path.getsize(cached_path) > 200:
        return cached_path

    encoded_upi = urllib.parse.quote(build_upi_uri(), safe="")
    candidates = []
    if VIP_QR_URL.startswith("http"):
        candidates.append(VIP_QR_URL)
    candidates.extend(
        [
            f"https://quickchart.io/qr?size=520&margin=2&ecLevel=M&text={encoded_upi}",
            f"https://api.qrserver.com/v1/create-qr-code/?size=520x520&margin=20&data={encoded_upi}",
        ]
    )

    try:
        async with aiohttp.ClientSession() as session:
            for url in candidates:
                try:
                    async with session.get(url, timeout=10) as resp:
                        if resp.status == 200:
                            content = await resp.read()
                            if content and len(content) > 200:
                                with open(cached_path, "wb") as f:
                                    f.write(content)
                                return cached_path
                except Exception as inner_err:
                    logger.warning(f"QR fetch failed from {url[:50]}: {inner_err}")
    except Exception as e:
        logger.warning(f"QR session error: {e}")

    return None


def _vip_offer_html(
    user_id: Optional[int] = None,
    limit_reached: bool = False,
    extra_note: str = "",
) -> str:
    esc_upi = html.escape(UPI_ID)
    esc_support = html.escape(SUPPORT_USERNAME)
    dur_label = html.escape(_vip_duration_label(VIP_DAYS))
    pay_link = build_pay_link(user_id)

    prefix = f"{extra_note}\n\n" if extra_note else ""
    header = (
        f"🔒 <b>आज की फ्री लिमिट ({FREE_DAILY_LIMIT}/{FREE_DAILY_LIMIT} प्रश्न) पूरी हो गई है!</b>\n\n"
        if limit_reached
        else "👑 <b>The Professor — UPSSSC JE VIP Pass</b>\n\n"
    )

    if pay_link:
        esc_link = html.escape(pay_link, quote=True)
        upi_line = (
            f"💳 <b>UPI Payment ID:</b> <a href=\"{esc_link}\">{esc_upi}</a> <i>(पेमेंट के लिए क्लिक करें)</i>\n"
            f"📋 कॉपी करें: <code>{esc_upi}</code>\n"
        )
    else:
        upi_line = f"💳 <b>UPI Payment ID:</b> <code>{esc_upi}</code>\n"

    return (
        f"{prefix}{header}"
        f"अनलिमिटेड तैयारी के लिए <b>VIP Pass</b> एक्टिवेट करें:\n"
        f"• 💰 शुल्क: <b>₹{VIP_PRICE} केवल</b> | ⏳ वैधता: <b>{dur_label}</b>\n"
        f"• ✅ सभी Civil + Computer + UP GS में Unlimited Bilingual MCQs\n"
        f"• ✅ Unlimited Daily (25Q) &amp; Grand Mock Tests (100Q)\n\n"
        f"📷 <b>ऊपर दिए QR कोड को स्कैन करें या नीचे लिंक/बटन से सीधे पेमेंट करें:</b>\n"
        f"{upi_line}\n"
        f"📌 <b>एक्टिवेशन (1 मिनट):</b>\n"
        f"1. PhonePe / GPay / Paytm से <b>₹{VIP_PRICE}</b> पेमेंट करें।\n"
        f"2. पेमेंट का <b>स्क्रीनशॉट सीधे इसी बॉट चैट में भेज दें</b>।\n"
        f"3. वेरिफिकेशन होते ही VIP पास तुरंत चालू हो जाएगा!\n\n"
        f"💬 सहायता: {esc_support}"
    )


def _vip_offer_markup(user_id: Optional[int] = None) -> InlineKeyboardMarkup:
    rows = []
    pay_link = build_pay_link(user_id)
    if pay_link:
        rows.append(
            [
                InlineKeyboardButton(
                    f"💳 Pay ₹{VIP_PRICE} (PhonePe / GPay / Paytm)",
                    url=pay_link,
                )
            ]
        )
    rows.append([InlineKeyboardButton("📸 पेमेंट स्क्रीनशॉट कैसे भेजें?", callback_data="vip_howto")])
    return InlineKeyboardMarkup(rows)


async def send_vip_offer(
    message,
    user_id: Optional[int] = None,
    limit_reached: bool = False,
    extra_note: str = "",
):
    caption_html = _vip_offer_html(user_id=user_id, limit_reached=limit_reached, extra_note=extra_note)
    markup = _vip_offer_markup(user_id=user_id)
    qr_path = await get_vip_qr_file_path()

    if qr_path and len(caption_html) <= 1020:
        try:
            with open(qr_path, "rb") as photo_file:
                await message.reply_photo(
                    photo=photo_file,
                    caption=caption_html,
                    reply_markup=markup,
                    parse_mode="HTML",
                )
            return
        except Exception as e:
            logger.warning(f"Failed sending VIP QR photo, falling back to text: {e}")

    await message.reply_text(
        caption_html,
        reply_markup=markup,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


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
                            try:
                                USER_CACHE[int(uid_str)] = info
                            except ValueError:
                                continue
                        logger.info(f"Google Sheet से {len(USER_CACHE)} यूज़र्स का डेटा लोड हुआ।")
    except Exception as e:
        logger.warning(f"Sheet Load Error: {e}")


async def sync_load_vips() -> int:
    if not SHEET_URL.startswith("http"):
        return 0
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{SHEET_URL}?action=get_vips", timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict):
                        VIP_CACHE.clear()
                        for uid_str, info in data.items():
                            try:
                                VIP_CACHE[int(uid_str)] = info
                            except ValueError:
                                continue
                        active_cnt = sum(1 for uid in VIP_CACHE if is_vip_user(uid))
                        logger.info(f"Google Sheet (VIP_Users) से {len(VIP_CACHE)} रिकॉर्ड लोड हुए ({active_cnt} सक्रिय)।")
                        return active_cnt
    except Exception as e:
        logger.warning(f"VIP Sheet Load Error: {e}")
    return 0


async def sync_load_blocked() -> int:
    if not SHEET_URL.startswith("http"):
        return 0
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{SHEET_URL}?action=get_blocked", timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    items = data.get("blocked", []) if isinstance(data, dict) else []
                    for s in items:
                        cleaned = str(s or "").strip().lower()
                        if cleaned:
                            BLOCKED_SIGS.add(cleaned)
                    _purge_blocked_from_memory()
                    logger.info(f"Google Sheet (Blocked_Questions) से {len(BLOCKED_SIGS)} ब्लॉक सवाल लोड हुए।")
                    return len(BLOCKED_SIGS)
    except Exception as e:
        logger.warning(f"Blocked Sheet Load Error: {e}")
    return 0


async def sync_block_question_to_sheet(sig: str, subject: str, question_text: str, reported_by: str):
    BLOCKED_SIGS.add(sig)
    _purge_blocked_from_memory()
    if not SHEET_URL.startswith("http"):
        return
    try:
        params = {
            "action": "block_question",
            "sig": sig,
            "subject": subject,
            "question": question_text[:240],
            "reported_by": reported_by[:80],
        }
        async with aiohttp.ClientSession() as session:
            async with session.get(SHEET_URL, params=params, timeout=10) as _:
                pass
    except Exception as e:
        logger.warning(f"Block Sheet Sync Error: {e}")


async def sync_add_vip_to_sheet(
    user_id: int,
    name: str,
    days: int = VIP_DAYS,
    notes: str = "UPI Verified",
) -> str:
    base_date = _today_ist()
    if is_vip_user(user_id) and not is_admin(user_id):
        cur_exp = VIP_CACHE.get(user_id, {}).get("expiry", "")
        try:
            parsed = datetime.date.fromisoformat(str(cur_exp)[:10])
            if parsed > base_date:
                base_date = parsed
        except ValueError:
            pass

    new_expiry = (base_date + datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    plan_label = f"VIP {days}D"
    VIP_CACHE[user_id] = {
        "name": name,
        "plan": plan_label,
        "expiry": new_expiry,
        "status": "ACTIVE",
        "activated_on": _today_ist_str(),
        "notes": notes,
    }

    if SHEET_URL.startswith("http"):
        try:
            params = {
                "action": "add_vip",
                "user_id": str(user_id),
                "name": name,
                "plan": plan_label,
                "expiry": new_expiry,
                "status": "ACTIVE",
                "notes": notes,
            }
            async with aiohttp.ClientSession() as session:
                async with session.get(SHEET_URL, params=params, timeout=10) as _:
                    pass
        except Exception as e:
            logger.warning(f"VIP Sheet Add Error: {e}")

    return new_expiry


async def sync_remove_vip_from_sheet(user_id: int):
    if user_id in VIP_CACHE:
        VIP_CACHE[user_id]["status"] = "REVOKED"

    if SHEET_URL.startswith("http"):
        try:
            params = {"action": "remove_vip", "user_id": str(user_id)}
            async with aiohttp.ClientSession() as session:
                async with session.get(SHEET_URL, params=params, timeout=10) as _:
                    pass
        except Exception as e:
            logger.warning(f"VIP Sheet Remove Error: {e}")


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


def get_subjects_by_category(cat: str) -> List[str]:
    if cat == "Non-Tech":
        ordered = ["Computer Knowledge", "UP General Knowledge", "UP Current Affairs", "General Studies"]
    else:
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
        avoid_list = QUESTIONS + [{"question_en": sig} for sig in BLOCKED_SIGS]
        new_items = await fetch_verified_subject_batch(
            category=cat,
            subject=subject,
            count=count,
            existing_questions=avoid_list,
        )
        filtered = [q for q in new_items if _q_sig(q) not in BLOCKED_SIGS]
        if filtered:
            save_bank(filtered, QUESTIONS_FILE, overwrite=False)
            QUESTIONS = [q for q in load_questions_bank(QUESTIONS_FILE) if _q_sig(q) not in BLOCKED_SIGS]
            logger.info(f"Bank refilled: +{len(filtered)} items for [{cat} | {subject}] (Total: {len(QUESTIONS)})")


async def background_preloader():
    """Preloads Civil, Computer, and UP GS & UP Current Affairs silently for fast start & full exam coverage."""
    await asyncio.sleep(3)
    logger.info("Background preloader started...")

    # Priority 1: Non-Tech exam buckets (Computer >= 16, UP GK >= 10, UP Current Affairs >= 10)
    priority_targets = [
        ("Non-Tech", COMPUTER_SUBJECT, PRELOAD_MIN_COMPUTER, 8),
        ("Non-Tech", "UP General Knowledge", PRELOAD_MIN_UPGS, 8),
        ("Non-Tech", "UP Current Affairs", PRELOAD_MIN_UPGS, 8),
        ("Non-Tech", "General Studies", 6, 6),
    ]
    for cat, sub, target_min, batch_n in priority_targets:
        attempts = 0
        while attempts < 3:
            cur = sum(1 for q in QUESTIONS if q.get("subject") == sub)
            if cur >= target_min:
                break
            try:
                await _silent_refill_subject(cat, sub, count=batch_n)
            except Exception as e:
                logger.warning(f"Preloader skipped [{cat} | {sub}]: {e}")
            attempts += 1
            await asyncio.sleep(PRELOAD_SLEEP_SEC)

    # Priority 2: All 17 Civil subjects (17 * 5+ = 85+ Civil questions)
    for sub in SUBJECTS_BY_CATEGORY.get("Civil", []):
        try:
            cur = sum(1 for q in QUESTIONS if q.get("category", "Civil") == "Civil" and q.get("subject") == sub)
            if cur < PRELOAD_MIN_CIVIL:
                await _silent_refill_subject("Civil", sub, count=PRELOAD_BATCH_SIZE)
                await asyncio.sleep(PRELOAD_SLEEP_SEC)
        except Exception as e:
            logger.warning(f"Preloader skipped [Civil | {sub}]: {e}")
            await asyncio.sleep(PRELOAD_SLEEP_SEC)

    logger.info(f"Background preloader completed. Active bank size: {len(QUESTIONS)}")


def _cleanup_file(path: Optional[str]):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass


# -------------------- EXAM PAPER ASSEMBLER (EXACT SUBJECT QUOTAS) --------------------
def _get_bucket_pools() -> Tuple[List[dict], List[dict], List[dict]]:
    civil_pool = [
        q for q in QUESTIONS
        if q.get("category", "Civil") == "Civil" and _q_sig(q) not in BLOCKED_SIGS
    ]
    comp_pool = [
        q for q in QUESTIONS
        if q.get("subject") == COMPUTER_SUBJECT and _q_sig(q) not in BLOCKED_SIGS
    ]
    upgs_pool = [
        q for q in QUESTIONS
        if q.get("subject") in UP_GS_SUBJECTS and _q_sig(q) not in BLOCKED_SIGS
    ]
    return civil_pool, comp_pool, upgs_pool


async def assemble_exam_paper(
    civil_n: int,
    comp_n: int,
    upgs_n: int,
) -> Tuple[List[dict], Dict[str, int]]:
    """
    Assembles a structured UPSSSC JE exam paper with exact counts:
    - Civil Engineering
    - Computer Knowledge
    - UP GS & UP Current Affairs
    Automatically tops up any short bucket before starting the test.
    """
    civil_pool, comp_pool, upgs_pool = _get_bucket_pools()

    # Top up Computer if short
    tries = 0
    while len(comp_pool) < comp_n and tries < 3:
        need = min(10, max(6, comp_n - len(comp_pool) + 2))
        await _silent_refill_subject("Non-Tech", COMPUTER_SUBJECT, count=need)
        civil_pool, comp_pool, upgs_pool = _get_bucket_pools()
        tries += 1

    # Top up UP GS & UP Current Affairs if short
    up_cycle = ["UP General Knowledge", "UP Current Affairs", "General Studies"]
    tries = 0
    while len(upgs_pool) < upgs_n and tries < 4:
        sub_pick = up_cycle[tries % len(up_cycle)]
        need = min(10, max(6, upgs_n - len(upgs_pool) + 2))
        await _silent_refill_subject("Non-Tech", sub_pick, count=need)
        civil_pool, comp_pool, upgs_pool = _get_bucket_pools()
        tries += 1

    # Top up Civil if short
    civil_subs = list(SUBJECTS_BY_CATEGORY.get("Civil", []))
    random.shuffle(civil_subs)
    tries = 0
    while len(civil_pool) < civil_n and tries < 8:
        sub_pick = civil_subs[tries % len(civil_subs)]
        need = min(12, max(8, civil_n - len(civil_pool)))
        await _silent_refill_subject("Civil", sub_pick, count=need)
        civil_pool, comp_pool, upgs_pool = _get_bucket_pools()
        tries += 1

    picked_civil = random.sample(civil_pool, min(civil_n, len(civil_pool)))
    picked_comp = random.sample(comp_pool, min(comp_n, len(comp_pool)))
    picked_upgs = random.sample(upgs_pool, min(upgs_n, len(upgs_pool)))

    paper = picked_civil + picked_comp + picked_upgs
    counts = {
        "civil": len(picked_civil),
        "computer": len(picked_comp),
        "upgs": len(picked_upgs),
        "total": len(paper),
    }
    return paper, counts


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
            "• रोज़ रात *9:00 PM* — *Daily MCQ (25Q)*: 12 Civil + 5 Computer + 8 UP GS/CA (+1)\n"
            "• हर रविवार शाम *7:00 PM* — *Sunday Grand Mock (100Q)*: 65 Civil + 15 Computer + 20 UP GS/CA (+1 / -0.25)\n"
            "• Subject-wise MCQ (Bilingual) और Rank Predictor के लिए प्राइवेट मैसेज (DM) करें।",
            parse_mode="Markdown",
        )
        return

    cur_lang = LANG_LABELS[get_user_lang(user.id)]
    vip_badge = "👑 *VIP Active*" if is_vip_user(user.id) else f"🆓 फ्री कोटा: *{FREE_DAILY_LIMIT} प्रश्न/दिन*"
    text = (
        f"🙏 नमस्ते *{user.first_name}*!\n\n"
        "*The Professor — UPSSSC JE Civil Preparation Bot* में आपका स्वागत है।\n"
        "📚 नया व वेरिफाइड *UPSSSC JE* प्रश्न बैंक (Civil + Computer + UP GS) सक्रिय है।\n"
        f"🌐 वर्तमान भाषा मोड: *{cur_lang}*\n"
        f"🎟️ प्लान स्टेटस: {vip_badge}\n\n"
        "👇 नीचे दिए गए विकल्प चुनकर अपनी तैयारी शुरू करें:"
    )
    await update.message.reply_text(text, reply_markup=MAIN_KEYBOARD, parse_mode="Markdown")


async def vip_info_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    user = update.effective_user
    if is_vip_user(user.id):
        exp = get_vip_expiry_str(user.id)
        await update.message.reply_text(
            f"👑 *आपका VIP Pass सक्रिय है!*\n\n"
            f"• छात्र: *{user.first_name}*\n"
            f"• वैधता (Expiry): *{exp}*\n"
            f"• स्टेटस: *Unlimited Access Active* ✅",
            parse_mode="Markdown",
        )
        return

    await send_vip_offer(update.message, user_id=user.id, limit_reached=False)


async def admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID != 0 and update.effective_user.id != ADMIN_ID:
        return
    civil_pool, comp_pool, upgs_pool = _get_bucket_pools()
    loaded_subs = len(set(q.get("subject", "") for q in QUESTIONS if q.get("subject")))
    active_vips = sum(1 for uid in VIP_CACHE if is_vip_user(uid))
    await update.message.reply_text(
        f"📊 *Admin Dashboard*\n\n"
        f"👥 कुल रजिस्टर्ड छात्र: *{len(USER_CACHE)}*\n"
        f"👑 सक्रिय VIP छात्र: *{active_vips}* (₹{VIP_PRICE}/{VIP_DAYS}D)\n"
        f"🔒 VIP लॉक मोड: *{'ON' if VIP_ENABLED else 'OFF'}* (फ्री: {FREE_DAILY_LIMIT}/दिन)\n"
        f"📢 सक्रिय ग्रुप: *{len(ACTIVE_GROUPS)}*\n"
        f"📚 प्री-लोडेड विषय: *{loaded_subs}*\n"
        f"🏗️ Civil स्टॉक: *{len(civil_pool):,}*\n"
        f"💻 Computer स्टॉक: *{len(comp_pool):,}*\n"
        f"🗺️ UP GS & CA स्टॉक: *{len(upgs_pool):,}*\n"
        f"🚫 ब्लॉक किए गए सवाल: *{len(BLOCKED_SIGS)}*",
        parse_mode="Markdown",
    )


async def admin_sync_bank(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global QUESTIONS
    if not is_admin(update.effective_user.id):
        return

    save_bank([], QUESTIONS_FILE, overwrite=True)
    QUESTIONS = []
    USER_SEEN.clear()
    asyncio.create_task(background_preloader())
    await update.message.reply_text("✅ पुराना स्टॉक साफ़ हो गया। बैकग्राउंड में सभी विषयों के नए बाइलिंगुअल प्रश्न लोड शुरू हो गए हैं।")


# -------------------- ADMIN VIP MANAGEMENT COMMANDS --------------------
async def admin_add_vip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text(
            f"उपयोग: `/addvip <user_id> [days]`\nउदाहरण: `/addvip 123456789 {VIP_DAYS}`",
            parse_mode="Markdown",
        )
        return
    try:
        target_uid = int(context.args[0].strip())
        days = int(context.args[1].strip()) if len(context.args) > 1 else VIP_DAYS
        days = max(1, min(days, 3650))
    except ValueError:
        await update.message.reply_text(f"❌ सही User ID और दिन लिखें। उदाहरण: `/addvip 123456789 {VIP_DAYS}`", parse_mode="Markdown")
        return

    target_name = USER_CACHE.get(target_uid, {}).get("name", f"User_{target_uid}")
    expiry = await sync_add_vip_to_sheet(target_uid, target_name, days=days, notes="Admin Manual")

    try:
        await context.bot.send_message(
            chat_id=target_uid,
            text=(
                "🎉 *बधाई हो! आपका VIP Pass एक्टिवेट हो गया है!*\n\n"
                f"• 💰 प्लान: *₹{VIP_PRICE} ({_vip_duration_label(days)})*\n"
                f"• ⏳ वैधता (Valid Till): *{expiry}*\n"
                "• ✅ अब आप बिना किसी दैनिक सीमा के अनलिमिटेड प्रश्न और मॉक टेस्ट हल कर सकते हैं।\n\n"
                "🔥 अपनी तैयारी पूरे जोश से जारी रखें!"
            ),
            parse_mode="Markdown",
        )
    except Exception:
        pass

    await update.message.reply_text(
        f"✅ VIP एक्टिवेट और `VIP_Users` शीट में सिंक हो गया!\n"
        f"• User ID: `{target_uid}` ({target_name})\n"
        f"• वैधता: *{expiry}* ({_vip_duration_label(days)})",
        parse_mode="Markdown",
    )


async def admin_remove_vip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text("उपयोग: `/removevip <user_id>`", parse_mode="Markdown")
        return
    try:
        target_uid = int(context.args[0].strip())
    except ValueError:
        await update.message.reply_text("❌ सही User ID लिखें।", parse_mode="Markdown")
        return

    await sync_remove_vip_from_sheet(target_uid)
    await update.message.reply_text(
        f"⛔ User `{target_uid}` का VIP स्टेटस *REVOKED* कर दिया गया और `VIP_Users` शीट में अपडेट हो गया।",
        parse_mode="Markdown",
    )


async def admin_vip_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    active_items = [(uid, info) for uid, info in VIP_CACHE.items() if is_vip_user(uid)]
    if not active_items:
        await update.message.reply_text("👑 अभी कोई सक्रिय VIP छात्र नहीं है।")
        return
    active_items.sort(key=lambda pair: str(pair[1].get("expiry", "")))
    lines = [f"👑 *सक्रिय VIP छात्र ({len(active_items)}):*\n"]
    for idx, (uid, info) in enumerate(active_items[:40], 1):
        lines.append(f"{idx}. *{info.get('name', 'Student')}* (`{uid}`) — Exp: `{info.get('expiry', '')}`")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def admin_sync_vip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    active_cnt = await sync_load_vips()
    blk_cnt = await sync_load_blocked()
    await update.message.reply_text(
        f"🔄 Google Sheet सिंक पूरा हुआ।\n👑 सक्रिय VIP: *{active_cnt}* | 🚫 ब्लॉक सवाल: *{blk_cnt}*",
        parse_mode="Markdown",
    )


async def admin_vip_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global VIP_ENABLED
    if not is_admin(update.effective_user.id):
        return
    arg = context.args[0].strip().lower() if context.args else ""
    if arg in ("on", "true", "1"):
        VIP_ENABLED = True
        await update.message.reply_text(f"🔒 VIP डेली लिमिट अब *ON* है ({FREE_DAILY_LIMIT} फ्री प्रश्न/दिन)।", parse_mode="Markdown")
    elif arg in ("off", "false", "0"):
        VIP_ENABLED = False
        await update.message.reply_text("🔓 VIP डेली लिमिट अब *OFF* है (सभी छात्रों के लिए फ्री अनलिमिटेड)।", parse_mode="Markdown")
    else:
        await update.message.reply_text(
            f"वर्तमान स्थिति: *{'ON' if VIP_ENABLED else 'OFF'}*\nबदलने के लिए लिखें: `/vipmode on` या `/vipmode off`",
            parse_mode="Markdown",
        )


# -------------------- MULTI-GROUP & TEST ADMIN CONTROLS --------------------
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


async def _launch_admin_exam(update: Update, context: ContextTypes.DEFAULT_TYPE, spec: dict):
    if ADMIN_ID != 0 and update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ यह कमांड केवल Admin के लिए है।")
        return

    if context.args:
        try:
            target_id = int(context.args[0].strip())
            if LIVE_TESTS.get(target_id, {}).get("active"):
                await update.message.reply_text(f"⚠️ ग्रुप `{target_id}` में पहले से टेस्ट चल रहा है!", parse_mode="Markdown")
                return
            asyncio.create_task(run_structured_exam(target_id, context, spec=spec, lang="bi"))
            await update.message.reply_text(f"🚀 ग्रुप `{target_id}` में *{spec['title']}* शुरू कर दिया गया।", parse_mode="Markdown")
            return
        except ValueError:
            pass

    if update.effective_chat.type != "private":
        cid = update.effective_chat.id
        if cid not in ACTIVE_GROUPS:
            await update.message.reply_text("⚠️ यह ग्रुप अभी बंद है। पहले `/addgroup` चलाकर इसे चालू करें।", parse_mode="Markdown")
            return
        if LIVE_TESTS.get(cid, {}).get("active"):
            await update.message.reply_text("⚠️ इस ग्रुप में पहले से एक टेस्ट चल रहा है!")
            return
        asyncio.create_task(run_structured_exam(cid, context, spec=spec, lang="bi"))
        return

    if not ACTIVE_GROUPS:
        cid = update.effective_chat.id
        if LIVE_TESTS.get(cid, {}).get("active"):
            await update.message.reply_text("⚠️ पहले से एक टेस्ट चल रहा है!")
            return
        asyncio.create_task(run_structured_exam(cid, context, spec=spec, lang="bi"))
        return

    started = 0
    for gid in list(ACTIVE_GROUPS):
        if not LIVE_TESTS.get(gid, {}).get("active"):
            asyncio.create_task(run_structured_exam(gid, context, spec=spec, lang="bi"))
            started += 1
    await update.message.reply_text(f"🚀 *{started}* सक्रिय ग्रुप में *{spec['title']}* शुरू कर दिया गया है।", parse_mode="Markdown")


async def admin_livetest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manually triggers Daily 25Q MCQ Test (12 Civil + 5 Computer + 8 UP GS/CA, +1 / 0)."""
    await _launch_admin_exam(update, context, DAILY_MCQ_SPEC)


async def admin_sundaytest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manually triggers Sunday 100Q Grand Mock Test (65 Civil + 15 Computer + 20 UP GS/CA, +1 / -0.25)."""
    await _launch_admin_exam(update, context, SUNDAY_MOCK_SPEC)


async def stop_test_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Stops an active Live/Mock test in DM (for user) or in a group (for Admin)."""
    chat_id = update.effective_chat.id
    if update.effective_chat.type != "private" and not is_admin(update.effective_user.id):
        return
    if LIVE_TESTS.get(chat_id, {}).get("active"):
        LIVE_TESTS[chat_id]["stop_requested"] = True
        await update.message.reply_text("🛑 टेस्ट रोकने का निर्देश मिल गया है—मौजूदा सवाल के बाद फाइनल स्कोरकार्ड आ जाएगा।")
    else:
        await update.message.reply_text("ℹ️ अभी कोई लाइव/मॉक टेस्ट नहीं चल रहा है।")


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


async def handle_payment_screenshot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.photo:
        return
    if update.effective_chat.type != "private":
        return

    user = update.effective_user
    if is_admin(user.id):
        return

    if ADMIN_ID == 0:
        await update.message.reply_text(
            f"📩 कृपया अपना पेमेंट स्क्रीनशॉट और User ID (`{user.id}`) सीधे {SUPPORT_USERNAME} को भेजें।",
            parse_mode="Markdown",
        )
        return

    photo_file_id = update.message.photo[-1].file_id
    user_cap = (update.message.caption or "").strip()
    uname = f"@{user.username}" if user.username else "No Username"

    USER_CACHE.setdefault(user.id, {"name": user.first_name, "correct": 0, "total": 0})
    USER_CACHE[user.id]["name"] = user.first_name

    admin_caption = (
        "💳 *नया VIP पेमेंट स्क्रीनशॉट प्राप्त हुआ!*\n\n"
        f"👤 नाम: *{user.first_name}* ({uname})\n"
        f"🆔 User ID: `{user.id}`\n"
        f"💰 प्लान: *₹{VIP_PRICE} / {_vip_duration_label(VIP_DAYS)}*\n"
        + (f"📝 नोट/UTR: `{user_cap}`\n" if user_cap else "")
        + "\nनीचे एक क्लिक में अप्रूव या रिजेक्ट करें:"
    )
    approval_kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"✅ Approve VIP ({VIP_DAYS}D)",
                    callback_data=f"vip_approve_{user.id}",
                ),
                InlineKeyboardButton(
                    "❌ Reject",
                    callback_data=f"vip_reject_{user.id}",
                ),
            ]
        ]
    )

    try:
        await context.bot.send_photo(
            chat_id=ADMIN_ID,
            photo=photo_file_id,
            caption=admin_caption,
            reply_markup=approval_kb,
            parse_mode="Markdown",
        )
        await update.message.reply_text(
            "✅ *आपका पेमेंट स्क्रीनशॉट प्राप्त हो गया है!*\n\n"
            "एडमिन वेरिफिकेशन के बाद आपका *VIP Pass* कुछ ही मिनटों में अपने-आप एक्टिवेट हो जाएगा।\n"
            f"अधिक सहायता के लिए: {SUPPORT_USERNAME}",
            parse_mode="Markdown",
        )
    except Exception as e:
        logger.warning(f"Failed forwarding screenshot to admin: {e}")
        await update.message.reply_text(
            f"⚠️ स्क्रीनशॉट फॉरवर्ड करने में समस्या आई। कृपया सीधे {SUPPORT_USERNAME} को स्क्रीनशॉट व अपनी ID (`{user.id}`) भेजें।",
            parse_mode="Markdown",
        )


async def handle_admin_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
        avoid_list = QUESTIONS + [{"question_en": sig} for sig in BLOCKED_SIGS]
        items, msg = await fetch_verified_pdf_batch(
            pdf_path=local_path,
            count=count,
            subject_hint=subject_hint,
            category=category,
            existing_questions=avoid_list,
        )
        filtered = [q for q in items if _q_sig(q) not in BLOCKED_SIGS]
        added = save_bank(filtered, QUESTIONS_FILE, overwrite=False)
        if added > 0:
            QUESTIONS = [q for q in load_questions_bank(QUESTIONS_FILE) if _q_sig(q) not in BLOCKED_SIGS]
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
            InlineKeyboardButton(f"{'✅ ' if cur == 'bi' else ''}🌐 Bilingual", callback_data="lang_bi"),
            InlineKeyboardButton(f"{'✅ ' if cur == 'hi' else ''}🇮🇳 हिंदी", callback_data="lang_hi"),
            InlineKeyboardButton(f"{'✅ ' if cur == 'en' else ''}🇬🇧 English", callback_data="lang_en"),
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
            await update.message.reply_text("⚠️ आपका एक Mock Test पहले से चल रहा है! रोकने के लिए `/stoptest` भेजें।", parse_mode="Markdown")
            return
        mock_kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("⚡ Daily Pattern MCQ (25Q | +1 / 0)", callback_data="dm_mock_daily")],
                [InlineKeyboardButton("🔥 Sunday Grand Mock (100Q | +1 / -0.25)", callback_data="dm_mock_sunday")],
            ]
        )
        await update.message.reply_text(
            "📝 *Mock Test पैटर्न चुनें:*\n\n"
            "• *Daily Pattern (25Q):* 12 Civil + 5 Computer + 8 UP GS/CA (+1 प्रति सही)\n"
            "• *Grand Mock (100Q):* 65 Civil + 15 Computer + 20 UP GS/CA (+1 सही | -0.25 गलत)\n\n"
            "⏰ _ग्रुप शेड्यूल: रोज़ रात 9:00 PM (25Q) एवं हर रविवार शाम 7:00 PM (100Q)_",
            reply_markup=mock_kb,
            parse_mode="Markdown",
        )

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
        if is_vip_user(user.id):
            plan_line = f"👑 प्लान: *VIP Active* (वैधता: `{get_vip_expiry_str(user.id)}`)"
            kb = None
        else:
            used = get_daily_used(user.id)
            rem = max(0, FREE_DAILY_LIMIT - used)
            plan_line = f"🆓 आज का फ्री कोटा: *{rem}/{FREE_DAILY_LIMIT} प्रश्न शेष*"
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton(f"👑 VIP Pass लें (₹{VIP_PRICE} / {_vip_duration_label(VIP_DAYS)})", callback_data="vip_open")]]
            )

        msg = (
            f"📊 *आपकी प्रोग्रेस रिपोर्ट ({user.first_name})*\n\n"
            f"📝 कुल हल किए गए प्रश्न: *{stats['total']}*\n"
            f"✅ सही उत्तर: *{stats['correct']}*\n"
            f"🎯 एक्यूरेसी: *{acc:.1f}%*\n"
            f"{plan_line}\n\n"
            f"_{motivation}_"
        )
        await update.message.reply_text(msg, reply_markup=kb, parse_mode="Markdown")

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

    elif text == "👑 VIP Pass":
        await vip_info_command(update, context)

    elif text == "ℹ️ About":
        msg = (
            "ℹ️ *The Professor — UPSSSC JE Civil Bot*\n\n"
            "🎯 *मिशन:* आगामी UPSSSC JE Civil भर्ती के लिए स्तरीय और नियमित अभ्यास।\n"
            "📚 *शेड्यूल व फीचर्स:*\n"
            "• संपूर्ण UPSSSC JE Civil + Computer + UP GS (Bilingual) Quiz Polls\n"
            "• रोज़ रात *9:00 PM* — Daily MCQ (25Q: 12 Civil + 5 Computer + 8 UP GS/CA)\n"
            "• हर रविवार शाम *7:00 PM* — Grand Mock (100Q: 65 Civil + 15 Computer + 20 UP GS/CA, +1/-0.25)\n"
            "• UPSSSC JE 4612 Rank & Department Predictor\n"
            f"• 👑 VIP Pass: *₹{VIP_PRICE}* में *{_vip_duration_label(VIP_DAYS)}* Unlimited एक्सेस\n\n"
            f"👨‍💻 *Powered by JE LOBBY* ({SUPPORT_USERNAME})"
        )
        await update.message.reply_text(msg, parse_mode="Markdown")


# -------------------- CALLBACKS (VIP, REPORT, TERMINATE, MOCKS, SUBJECTS) --------------------
async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global QUESTIONS
    query = update.callback_query
    data = query.data
    user = query.from_user
    user_id = user.id

    # ---- Report Question Button (Student -> Admin Alert) ----
    if data.startswith("rep_"):
        qid = data.replace("rep_", "")
        q = SENT_QUESTION_MAP.get(qid)
        if not q:
            await query.answer("यह सवाल अब रिकॉर्ड में उपलब्ध नहीं है।", show_alert=True)
            return
        if (user_id, qid) in REPORTED_BY_USER:
            await query.answer("आप इस सवाल को पहले ही रिपोर्ट कर चुके हैं।", show_alert=True)
            return

        REPORTED_BY_USER.add((user_id, qid))
        await query.answer("✅ रिपोर्ट एडमिन को भेज दी गई है। धन्यवाद!", show_alert=True)

        if ADMIN_ID != 0:
            opts_en = q.get("options_en") or q.get("options") or ["", "", "", ""]
            ans_idx = int(q.get("correct_id", 0))
            ans_letter = ["A", "B", "C", "D"][ans_idx] if 0 <= ans_idx < 4 else "?"
            uname = f"@{user.username}" if user.username else str(user_id)
            report_text = (
                "🚩 *गलत/अधूरे सवाल की रिपोर्ट मिली!*\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 रिपोर्टर: *{user.first_name}* (`{uname}`)\n"
                f"📘 विषय: *{q.get('category', 'Civil')} • {q.get('subject', '')}*\n\n"
                f"❓ *EN:* {q.get('question_en') or q.get('question', '')}\n"
                f"❓ *HI:* {q.get('question_hi', '')}\n\n"
                f"A) {opts_en[0]}\nB) {opts_en[1]}\nC) {opts_en[2]}\nD) {opts_en[3]}\n\n"
                f"✅ मार्क्ड उत्तर: *{ans_letter}*\n"
                f"💡 व्याख्या: _{q.get('explanation_hi') or q.get('explanation', '')}_"
            )
            admin_kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🗑️ Delete & Block", callback_data=f"blk_yes_{qid}"),
                        InlineKeyboardButton("✅ Ignore", callback_data=f"blk_no_{qid}"),
                    ]
                ]
            )
            try:
                await context.bot.send_message(
                    chat_id=ADMIN_ID,
                    text=report_text[:3900],
                    reply_markup=admin_kb,
                    parse_mode="Markdown",
                )
            except Exception as e:
                logger.warning(f"Failed sending report to admin: {e}")
        return

    # ---- Admin Report Action: Delete & Block vs Ignore ----
    if data.startswith("blk_yes_"):
        await query.answer()
        if not is_admin(user_id):
            return
        qid = data.replace("blk_yes_", "")
        q = SENT_QUESTION_MAP.get(qid)
        if not q:
            await query.message.edit_text("⚠️ यह सवाल पहले ही हटाया जा चुका है।")
            return
        sig = _q_sig(q)
        await sync_block_question_to_sheet(
            sig=sig,
            subject=str(q.get("subject", "")),
            question_text=str(q.get("question_en") or q.get("question", "")),
            reported_by="Student Report -> Admin Deleted",
        )
        try:
            await query.message.edit_text(
                f"🗑️ *सवाल डिलीट और ब्लॉक कर दिया गया!*\n\n"
                f"• विषय: *{q.get('subject', '')}*\n"
                f"• `Blocked_Questions` शीट में सिंक हो गया (अब यह दोबारा नहीं आएगा)।",
                parse_mode="Markdown",
            )
        except Exception:
            pass
        return

    if data.startswith("blk_no_"):
        await query.answer()
        if not is_admin(user_id):
            return
        try:
            await query.message.edit_text("✅ रिपोर्ट इग्नोर की गई — सवाल प्रश्न बैंक में सुरक्षित है।")
        except Exception:
            pass
        return

    await query.answer()

    # ---- Terminate Subject Test Button ----
    if data.startswith("end_sub_"):
        payload = data.replace("end_sub_", "")
        _, subject = payload.split("|", 1) if "|" in payload else ("Civil", payload)
        sess = SUBJECT_SESSIONS.pop(user_id, None)
        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

        if sess:
            sub_name = sess.get("subject", subject)
            total = int(sess.get("total", 0))
            correct = int(sess.get("correct", 0))
            wrong = int(sess.get("wrong", 0))
        else:
            sub_name, total, correct, wrong = subject, 0, 0, 0

        acc = (correct / total * 100) if total > 0 else 0.0
        net_score = correct * 1.0 - wrong * 0.25

        report_msg = (
            "🛑 *Subject Test Terminated — रिपोर्ट*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"📘 विषय: *{sub_name}*\n"
            f"📝 कुल हल किए गए प्रश्न: *{total}*\n"
            f"✅ सही उत्तर: *{correct}*\n"
            f"❌ गलत उत्तर: *{wrong}*\n"
            f"🎯 एक्यूरेसी: *{acc:.1f}%*\n"
            f"📊 नेट स्कोर (+1 / -0.25): *{net_score:.2f}*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💡 _नया विषय शुरू करने के लिए नीचे '📚 Subject Wise MCQ' दबाएं।_"
        )
        await query.message.reply_text(report_msg, parse_mode="Markdown")
        return

    # ---- DM Mock Test Selection ----
    if data in ("dm_mock_daily", "dm_mock_sunday"):
        chat_id = query.message.chat_id
        if LIVE_TESTS.get(chat_id, {}).get("active"):
            await query.message.reply_text("⚠️ आपका एक Mock Test पहले से चल रहा है! रोकने के लिए `/stoptest` भेजें।", parse_mode="Markdown")
            return

        is_grand = data == "dm_mock_sunday"
        if is_grand and VIP_ENABLED and not is_vip_user(user_id):
            await send_vip_offer(
                query.message,
                user_id=user_id,
                limit_reached=False,
                extra_note=(
                    "🔒 <b>100 प्रश्नों का Full Grand Mock Test (DM में)</b> केवल <b>VIP Pass</b> छात्रों के लिए है।\n"
                    "<i>(रविवार शाम 7:00 PM को ग्रुप में होने वाला लाइव Grand Mock सभी के लिए फ्री है!)</i>"
                ),
            )
            return

        allowed, _ = check_free_quota(user_id)
        if not allowed:
            await send_vip_offer(query.message, user_id=user_id, limit_reached=True)
            return

        spec = SUNDAY_MOCK_SPEC if is_grand else DAILY_MCQ_SPEC
        if VIP_ENABLED and not is_vip_user(user_id):
            increment_daily_usage(user_id, amount=25)
        asyncio.create_task(run_structured_exam(chat_id, context, spec=spec, lang=get_user_lang(user_id)))
        return

    # ---- VIP Callbacks ----
    if data == "vip_open":
        await send_vip_offer(query.message, user_id=user_id, limit_reached=False)
        return

    if data == "vip_howto":
        await query.message.reply_text(
            f"📸 *स्क्रीनशॉट भेजने का तरीका:*\n"
            f"1. `{UPI_ID}` पर *₹{VIP_PRICE}* पेमेंट करें।\n"
            "2. नीचे अटैचमेंट (📎) आइकन दबाकर पेमेंट का स्क्रीनशॉट (Photo) चुनें और सीधे यहाँ भेज दें।\n"
            "3. वेरिफिकेशन होते ही आपका 1 साल (365 दिन) का VIP पास चालू हो जाएगा!",
            parse_mode="Markdown",
        )
        return

    if data.startswith("vip_approve_"):
        if not is_admin(user_id):
            return
        target_uid = int(data.replace("vip_approve_", ""))
        target_name = USER_CACHE.get(target_uid, {}).get("name", f"User_{target_uid}")
        expiry = await sync_add_vip_to_sheet(target_uid, target_name, days=VIP_DAYS, notes="UPI Screenshot Approved")

        try:
            await context.bot.send_message(
                chat_id=target_uid,
                text=(
                    "🎉 *बधाई हो! आपका VIP Pass एक्टिवेट हो गया है!*\n\n"
                    f"• 💰 प्लान: *₹{VIP_PRICE} ({_vip_duration_label(VIP_DAYS)})*\n"
                    f"• ⏳ वैधता (Valid Till): *{expiry}*\n"
                    "• ✅ अब आप बिना किसी लिमिट के अनलिमिटेड MCQs और 100Q Grand Mock Tests हल कर सकते हैं।\n\n"
                    "🔥 अपनी तैयारी पूरे जोश से जारी रखें!"
                ),
                parse_mode="Markdown",
            )
        except Exception:
            pass

        try:
            await query.message.edit_caption(
                caption=(
                    f"✅ *VIP APPROVED & SYNCED TO GOOGLE SHEET*\n"
                    f"👤 {target_name} (`{target_uid}`)\n"
                    f"⏳ Valid Till: *{expiry}* ({_vip_duration_label(VIP_DAYS)})"
                ),
                parse_mode="Markdown",
            )
        except Exception:
            await query.message.reply_text(f"✅ VIP Approved for `{target_uid}` till `{expiry}`.", parse_mode="Markdown")
        return

    if data.startswith("vip_reject_"):
        if not is_admin(user_id):
            return
        target_uid = int(data.replace("vip_reject_", ""))
        try:
            await context.bot.send_message(
                chat_id=target_uid,
                text=(
                    "⚠️ *आपका पेमेंट वेरिफाई नहीं हो सका।*\n\n"
                    f"कृपया सही पेमेंट स्क्रीनशॉट व UTR नंबर के साथ {SUPPORT_USERNAME} से संपर्क करें।"
                ),
                parse_mode="Markdown",
            )
        except Exception:
            pass

        try:
            await query.message.edit_caption(
                caption=f"❌ *PAYMENT REJECTED* — User ID: `{target_uid}`",
                parse_mode="Markdown",
            )
        except Exception:
            await query.message.reply_text(f"❌ Payment rejected for `{target_uid}`.", parse_mode="Markdown")
        return

    # ---- Language Switch ----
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

    # ---- Stream / Subject Selection ----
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
        allowed, _ = check_free_quota(user_id)
        if not allowed:
            await send_vip_offer(query.message, user_id=user_id, limit_reached=True)
            return

        payload = data.replace("sub_", "")
        cat, subject = payload.split("|", 1)

        # Initialize or keep active subject session
        cur_sess = SUBJECT_SESSIONS.get(user_id)
        if not cur_sess or cur_sess.get("subject") != subject:
            SUBJECT_SESSIONS[user_id] = {
                "cat": cat,
                "subject": subject,
                "correct": 0,
                "wrong": 0,
                "total": 0,
                "active": True,
            }

        seen_set = USER_SEEN.setdefault(user_id, set())
        pool = [
            q for q in QUESTIONS
            if q.get("category", "Civil") == cat
            and q.get("subject") == subject
            and _q_sig(q) not in BLOCKED_SIGS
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
                if q.get("category", "Civil") == cat
                and q.get("subject") == subject
                and _q_sig(q) not in BLOCKED_SIGS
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
        if VIP_ENABLED and not is_vip_user(user_id):
            increment_daily_usage(user_id, amount=1)

        qid = _register_sent_question(q)
        lang = get_user_lang(user_id)
        q_text, opts, exp = format_poll_content(q, lang=lang, prefix=f"[{subject}] ")

        # Next MCQ + Report Question + End/Terminate Subject Test
        controls_kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("➡️ अगला सवाल (Next MCQ)", callback_data=f"sub_{cat}|{subject}")],
                [
                    InlineKeyboardButton("🚩 Report", callback_data=f"rep_{qid}"),
                    InlineKeyboardButton("🛑 End Test", callback_data=f"end_sub_{cat}|{subject}"),
                ],
            ]
        )
        sent_poll = await query.message.reply_poll(
            question=q_text,
            options=opts,
            type=Poll.QUIZ,
            correct_option_id=int(q["correct_id"]),
            explanation=exp,
            is_anonymous=False,
            reply_markup=controls_kb,
        )
        ACTIVE_POLLS[sent_poll.poll.id] = {
            "correct_id": int(q["correct_id"]),
            "chat_id": query.message.chat_id,
            "is_live": False,
            "user_id": user_id,
            "subject": subject,
        }


# -------------------- STRUCTURED DAILY (25Q) & SUNDAY GRAND MOCK (100Q) ENGINE --------------------
async def run_structured_exam(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    spec: dict,
    lang: str = "bi",
):
    neg_mark = float(spec.get("neg_mark", 0.0))
    title = str(spec.get("title", "UPSSSC JE LIVE TEST"))
    LIVE_TESTS[chat_id] = {
        "scores": {},
        "active": True,
        "neg_mark": neg_mark,
        "stop_requested": False,
        "title": title,
    }

    try:
        wait_msg = await context.bot.send_message(
            chat_id=chat_id,
            text=f"⏳ *{title}* का प्रश्न पत्र तैयार हो रहा है...",
            parse_mode="Markdown",
        )
        test_qs, counts = await assemble_exam_paper(
            civil_n=int(spec["civil"]),
            comp_n=int(spec["computer"]),
            upgs_n=int(spec["upgs"]),
        )
        try:
            await wait_msg.delete()
        except Exception:
            pass

        if not test_qs:
            await context.bot.send_message(
                chat_id=chat_id,
                text="⚠️ अभी टेस्ट पेपर लोड नहीं हो सका, कृपया थोड़ी देर बाद प्रयास करें।",
            )
            return

        marking_line = (
            "📊 मार्किंग: *+1 सही | -0.25 गलत*"
            if neg_mark > 0
            else "📊 मार्किंग: *+1 प्रति सही उत्तर (कोई नेगेटिव मार्किंग नहीं)*"
        )

        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"🚨 *UPSSSC JE — {title} शुरू हो रहा है!*\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"📌 कुल प्रश्न: *{counts['total']}* (Bilingual)\n"
                f"• 🏗️ Civil Engineering: *{counts['civil']}*\n"
                f"• 💻 Computer Knowledge: *{counts['computer']}*\n"
                f"• 🗺️ UP GS & UP Current Affairs: *{counts['upgs']}*\n"
                "⏱️ समय प्रति प्रश्न: *25 सेकंड*\n"
                f"{marking_line}\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "तैयार हो जाइए... पहला प्रश्न 5 सेकंड में!"
            ),
            parse_mode="Markdown",
        )
        await asyncio.sleep(5)

        asked_count = 0
        for idx, q in enumerate(test_qs, 1):
            if LIVE_TESTS.get(chat_id, {}).get("stop_requested"):
                break
            qid = _register_sent_question(q)
            q_text, opts, exp = format_poll_content(
                q,
                lang=lang,
                prefix=f"Q{idx}/{len(test_qs)} [{q['subject']}]: ",
            )
            rep_kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("🚩 गलत सवाल रिपोर्ट करें", callback_data=f"rep_{qid}")]]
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
                reply_markup=rep_kb,
            )
            ACTIVE_POLLS[sent_poll.poll.id] = {
                "correct_id": int(q["correct_id"]),
                "chat_id": chat_id,
                "is_live": True,
                "user_id": 0,
                "subject": q.get("subject", ""),
            }
            asked_count += 1
            await asyncio.sleep(27)

        scores = LIVE_TESTS[chat_id]["scores"]
        stopped_note = " (बीच में समाप्त किया गया)" if LIVE_TESTS[chat_id].get("stop_requested") else ""

        if not scores:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"⏱️ *{title} समाप्त{stopped_note}!* इस राउंड में कोई उत्तर दर्ज नहीं हुआ।",
                parse_mode="Markdown",
            )
            return

        ranked = sorted(scores.values(), key=lambda x: x["score"], reverse=True)
        medals = ["🥇", "🥈", "🥉"]
        res_lines = [f"🏁 *{title} — FINAL SCORECARD{stopped_note}*\n_(कुल प्रश्न: {asked_count})_\n"]
        for i, u in enumerate(ranked[:20], 1):
            badge = medals[i - 1] if i <= 3 else f"{i}."
            res_lines.append(
                f"{badge} *{u['name']}* — `{u['score']:.2f}` अंक (✅{u['correct']} | ❌{u['wrong']})"
            )

        res_lines.append("\n🔥 _शानदार प्रयास! रोज़ प्रैक्टिस जारी रखें।_")
        await context.bot.send_message(chat_id=chat_id, text="\n".join(res_lines), parse_mode="Markdown")
    except Exception as e:
        logger.warning(f"Structured exam error in chat {chat_id}: {e}")
    finally:
        LIVE_TESTS[chat_id]["active"] = False
        LIVE_TESTS[chat_id]["stop_requested"] = False


async def handle_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    answer = update.poll_answer
    poll_id = answer.poll_id
    user = answer.user
    if poll_id not in ACTIVE_POLLS or not answer.option_ids:
        return

    poll_info = ACTIVE_POLLS[poll_id]
    is_correct = answer.option_ids[0] == poll_info["correct_id"]

    # Sync overall progress to Google Sheet
    asyncio.create_task(sync_update_user(user.id, user.first_name, 1 if is_correct else 0, 1))

    chat_id = poll_info["chat_id"]
    if poll_info["is_live"]:
        live_state = LIVE_TESTS.get(chat_id)
        if live_state and live_state.get("active"):
            neg = float(live_state.get("neg_mark", 0.0))
            rec = live_state["scores"].setdefault(
                user.id,
                {"name": user.first_name, "score": 0.0, "correct": 0, "wrong": 0},
            )
            rec["name"] = user.first_name
            if is_correct:
                rec["score"] += 1.0
                rec["correct"] += 1
            else:
                rec["score"] -= neg
                rec["wrong"] += 1
    else:
        # Update Subject Test session report for this student
        sess = SUBJECT_SESSIONS.get(user.id)
        if sess and sess.get("active"):
            sess["total"] += 1
            if is_correct:
                sess["correct"] += 1
            else:
                sess["wrong"] += 1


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


# -------------------- SCHEDULERS (DAILY 9 PM + SUNDAY 7 PM + VIP/BLOCK SYNC) --------------------
async def scheduled_daily_mcq(context: ContextTypes.DEFAULT_TYPE):
    """रोज़ रात 9:00 PM IST — 25 सवाल (12 Civil + 5 Computer + 8 UP GS/CA, +1 / 0)"""
    for gid in list(ACTIVE_GROUPS):
        if not LIVE_TESTS.get(gid, {}).get("active"):
            asyncio.create_task(run_structured_exam(gid, context, spec=DAILY_MCQ_SPEC, lang="bi"))


async def scheduled_sunday_mock(context: ContextTypes.DEFAULT_TYPE):
    """हर रविवार शाम 7:00 PM IST — 100 सवाल (65 Civil + 15 Computer + 20 UP GS/CA, +1 / -0.25)"""
    if datetime.datetime.now(IST).weekday() != 6:  # 6 == Sunday in Python
        return
    for gid in list(ACTIVE_GROUPS):
        if not LIVE_TESTS.get(gid, {}).get("active"):
            asyncio.create_task(run_structured_exam(gid, context, spec=SUNDAY_MOCK_SPEC, lang="bi"))


async def periodic_sheet_sync(context: ContextTypes.DEFAULT_TYPE):
    await sync_load_vips()
    await sync_load_blocked()


# -------------------- RENDER FREE HEALTH SERVER --------------------
async def health_check(request):
    return web.Response(text="The Professor UPSSSC JE Bot is Running 24/7!")


async def upi_pay_redirect_page(request):
    """
    Mobile-friendly UPI intent bridge page (/pay).
    Telegram blocks raw upi:// URLs inside inline buttons, so this HTTPS route
    immediately launches PhonePe / Google Pay / Paytm / BHIM via deep link
    and provides 1-tap buttons + QR fallback.
    """
    uid_raw = (request.query.get("uid") or "").strip()
    uid_int = int(uid_raw) if uid_raw.isdigit() else None

    upi_query = build_upi_query(uid_int)
    upi_generic = f"upi://pay?{upi_query}"
    upi_phonepe = f"phonepe://pay?{upi_query}"
    upi_gpay = f"tez://upi/pay?{upi_query}"
    upi_paytm = f"paytmmp://pay?{upi_query}"
    qr_url = _qr_image_url_for_upi()

    esc_upi = html.escape(UPI_ID)
    esc_name = html.escape(UPI_NAME)
    esc_dur = html.escape(_vip_duration_label(VIP_DAYS))
    esc_generic = html.escape(upi_generic, quote=True)
    esc_phonepe = html.escape(upi_phonepe, quote=True)
    esc_gpay = html.escape(upi_gpay, quote=True)
    esc_paytm = html.escape(upi_paytm, quote=True)
    esc_qr = html.escape(qr_url, quote=True)
    js_generic = json.dumps(upi_generic)
    js_upi_id = json.dumps(UPI_ID)

    page_html = f"""<!DOCTYPE html>
<html lang="hi">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Pay ₹{VIP_PRICE} — {esc_name}</title>
  <style>
    * {{ box-sizing: border-box; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; }}
    body {{ margin: 0; background: #0f172a; color: #f8fafc; min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 16px; }}
    .card {{ width: 100%; max-width: 420px; background: #1e293b; border-radius: 18px; padding: 22px; box-shadow: 0 20px 40px rgba(0,0,0,0.45); text-align: center; border: 1px solid #334155; }}
    h1 {{ font-size: 20px; margin: 0 0 6px; color: #facc15; }}
    .sub {{ font-size: 14px; color: #cbd5e1; margin-bottom: 16px; }}
    .amt {{ font-size: 32px; font-weight: 800; color: #4ade80; margin: 6px 0 14px; }}
    .btn {{ display: block; width: 100%; padding: 13px 16px; margin: 10px 0; border-radius: 12px; text-decoration: none; font-weight: 700; font-size: 15px; color: #fff; border: none; cursor: pointer; }}
    .btn-main {{ background: #16a34a; }}
    .btn-pp {{ background: #5f259f; }}
    .btn-gp {{ background: #1a73e8; }}
    .btn-ptm {{ background: #00baf2; color: #0b1324; }}
    .btn-copy {{ background: #334155; color: #f8fafc; }}
    .upi-box {{ background: #0f172a; padding: 10px 12px; border-radius: 10px; font-family: monospace; font-size: 15px; margin: 12px 0 8px; border: 1px dashed #475569; word-break: break-all; }}
    .qr-wrap {{ margin: 16px auto 10px; background: #fff; padding: 10px; border-radius: 12px; width: 210px; }}
    .qr-wrap img {{ width: 190px; height: 190px; display: block; }}
    .note {{ font-size: 12.5px; color: #94a3b8; margin-top: 12px; line-height: 1.5; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>👑 {esc_name} — VIP Pass</h1>
    <div class="sub">वैधता: {esc_dur}</div>
    <div class="amt">₹{VIP_PRICE}</div>

    <a class="btn btn-main" href="{esc_generic}">⚡ किसी भी UPI ऐप से पेमेंट करें</a>
    <a class="btn btn-pp" href="{esc_phonepe}">🟣 PhonePe से पेमेंट करें</a>
    <a class="btn btn-gp" href="{esc_gpay}">🔵 Google Pay (GPay) से पेमेंट करें</a>
    <a class="btn btn-ptm" href="{esc_paytm}">🩵 Paytm से पेमेंट करें</a>

    <div class="upi-box">{esc_upi}</div>
    <button class="btn btn-copy" onclick="copyUpi()">📋 UPI ID कॉपी करें</button>

    <div class="qr-wrap">
      <img src="{esc_qr}" alt="UPI QR Code" />
    </div>
    <div class="note">
      पेमेंट पूरा होने के बाद स्क्रीनशॉट लेकर वापस Telegram बॉट में भेज दें — आपका VIP पास 1 मिनट में एक्टिवेट हो जाएगा।
    </div>
  </div>
  <script>
    function copyUpi() {{
      const txt = {js_upi_id};
      if (navigator.clipboard) {{
        navigator.clipboard.writeText(txt).then(() => alert("UPI ID कॉपी हो गई: " + txt));
      }} else {{
        prompt("UPI ID कॉपी करें:", txt);
      }}
    }}
    window.addEventListener("load", function() {{
      setTimeout(function() {{
        window.location.href = {js_generic};
      }}, 350);
    }});
  </script>
</body>
</html>"""
    return web.Response(text=page_html, content_type="text/html")


async def main():
    await sync_load_leaderboard()
    await sync_load_vips()
    await sync_load_blocked()

    app = ApplicationBuilder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("vip", vip_info_command))
    app.add_handler(CommandHandler("stats", admin_stats))
    app.add_handler(CommandHandler("sync", admin_sync_bank))
    app.add_handler(CommandHandler("addvip", admin_add_vip))
    app.add_handler(CommandHandler("removevip", admin_remove_vip))
    app.add_handler(CommandHandler("viplist", admin_vip_list))
    app.add_handler(CommandHandler("syncvip", admin_sync_vip))
    app.add_handler(CommandHandler("vipmode", admin_vip_mode))
    app.add_handler(CommandHandler("addgroup", admin_add_group))
    app.add_handler(CommandHandler("removegroup", admin_remove_group))
    app.add_handler(CommandHandler("groups", admin_list_groups))
    app.add_handler(CommandHandler("livetest", admin_livetest))
    app.add_handler(CommandHandler("dailytest", admin_livetest))
    app.add_handler(CommandHandler("sundaytest", admin_sundaytest))
    app.add_handler(CommandHandler("grandtest", admin_sundaytest))
    app.add_handler(CommandHandler("stoptest", stop_test_command))
    app.add_handler(CommandHandler("broadcast", admin_broadcast))
    app.add_handler(MessageHandler(filters.PHOTO, handle_payment_screenshot))
    app.add_handler(MessageHandler(filters.Document.PDF, handle_admin_pdf))
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(PollAnswerHandler(handle_poll_answer))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_menu))

    if app.job_queue:
        # 1. रोज़ रात 9:00 PM IST — Daily 25Q MCQ
        app.job_queue.run_daily(
            scheduled_daily_mcq,
            time=datetime.time(hour=21, minute=0, tzinfo=IST),
        )
        # 2. हर रविवार शाम 7:00 PM IST — Sunday 100Q Grand Mock (weekday() == 6 guard inside)
        app.job_queue.run_daily(
            scheduled_sunday_mock,
            time=datetime.time(hour=19, minute=0, tzinfo=IST),
        )
        # 3. हर 30 मिनट में VIP_Users और Blocked_Questions शीट से ऑटो-सिंक
        app.job_queue.run_repeating(periodic_sheet_sync, interval=1800, first=1800)

    web_app = web.Application()
    web_app.router.add_get("/", health_check)
    web_app.router.add_get("/pay", upi_pay_redirect_page)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    await app.initialize()
    await app.start()
    await app.updater.start_polling()

    asyncio.create_task(background_preloader())

    logger.info(
        f"Bot & Health Server live on port {PORT} | Groups: {sorted(ACTIVE_GROUPS)} | VIP: ₹{VIP_PRICE}/{VIP_DAYS}D"
    )
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
