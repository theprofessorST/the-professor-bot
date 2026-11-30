import os
import re
import json
import time
import random
import hashlib
import asyncio
import datetime
from urllib.parse import quote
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
from telegram.error import BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    PollAnswerHandler,
    ContextTypes,
    filters,
)
from rank_predictor import show_rank_menu, handle_rp_callback, handle_rp_text

# ================= CONFIGURATION (Render Environment Variables में सेट करें) =================
TOKEN = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
SHEET_URL = os.getenv("SHEET_WEBAPP_URL", "YOUR_GOOGLE_APPS_SCRIPT_URL")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
GROUP_CHAT_ID = int(os.getenv("GROUP_CHAT_ID", "0"))
NETLIFY_PREDICTOR_URL = os.getenv("PREDICTOR_URL", "https://your-upsssc-predictor.netlify.app")
UPI_ID = os.getenv("UPI_ID", "theprofessorst@ybl")
ADMIN_USERNAME = "@theprofessorST"
FREE_DAILY_LIMIT = 30
VIP_PLAN_PRICE = "₹119"
VIP_PLAN_AMOUNT = 119
VIP_PLAN_DAYS = 90
PORT = int(os.getenv("PORT", 8080))
IST = pytz.timezone("Asia/Kolkata")
HISTORY_FILE = "user_history.json"
BLOCKED_FILE = "blocked_questions.json"
# ==============================================================================================

LEADING_SUBJ_TAG_RE = re.compile(r"^(?:\[[^\]]{1,65}\]\s*)+")
QID_MAP = {}        # {qid: question_dict}
BLOCKED_QIDS = set()
REPORTED_QIDS = set()


def utf16_trim(text: str, max_units: int) -> str:
    """Telegram की UTF-16 code units सीमा के अनुसार सुरक्षित रूप से टेक्स्ट ट्रिम करता है"""
    text = str(text or "").strip()
    total = 0
    out = []
    for ch in text:
        units = 2 if ord(ch) > 0xFFFF else 1
        if total + units > max_units:
            return "".join(out).rstrip() + "..."
        out.append(ch)
        total += units
    return "".join(out)


def make_qid(cat: str, q_text: str, first_opt: str) -> str:
    raw = f"{cat}|{q_text.strip()}|{first_opt.strip()}".encode("utf-8", errors="ignore")
    return hashlib.md5(raw).hexdigest()[:10]


def load_blocked_local():
    if os.path.exists(BLOCKED_FILE):
        try:
            with open(BLOCKED_FILE, "r", encoding="utf-8") as bf:
                data = json.load(bf)
                if isinstance(data, list):
                    BLOCKED_QIDS.update(str(x) for x in data)
        except Exception:
            pass


def save_blocked_local():
    try:
        with open(BLOCKED_FILE, "w", encoding="utf-8") as bf:
            json.dump(sorted(list(BLOCKED_QIDS)), bf)
    except Exception as e:
        print(f"⚠️ Blocked Save Error: {e}")


def load_json_bank(filepath: str, default_cat: str, default_sub: str):
    if not os.path.exists(filepath):
        print(f"⚠️ फ़ाइल नहीं मिली: {filepath}")
        return []
    with open(filepath, "r", encoding="utf-8") as f:
        items = json.load(f)
    cleaned = []
    for q in items:
        opts = q.get("options", [])
        if len(opts) not in (4, 5):
            continue
        safe_opts = [utf16_trim(o, 95) for o in opts]
        if any(not o for o in safe_opts):
            continue
        ans = int(q.get("answer", q.get("correct_id", 0)))
        if ans < 0 or ans >= len(safe_opts):
            continue
        qid = make_qid(default_cat, str(q.get("question", "")), safe_opts[0])
        if qid in BLOCKED_QIDS:
            continue
        q["qid"] = qid
        q["category"] = default_cat
        q["subject"] = q.get("subject") or default_sub
        q["options"] = safe_opts
        q["answer"] = ans
        q["explanation"] = utf16_trim(q.get("explanation", ""), 190)
        QID_MAP[qid] = q
        cleaned.append(q)
    return cleaned


load_blocked_local()
CIVIL_QUESTIONS = load_json_bank("questions.json", "Civil", "Civil Engineering")
COMPUTER_QUESTIONS = load_json_bank("computer.json", "Computer", "Computer & IT")
UPGS_QUESTIONS = load_json_bank("up_gs.json", "UP GS", "UP GS")
ALL_QUESTIONS = CIVIL_QUESTIONS + COMPUTER_QUESTIONS + UPGS_QUESTIONS


def apply_blocked_filter():
    """ब्लॉक किए गए QID को मेमोरी के सभी बैंकों से तुरंत हटाता है"""
    global CIVIL_QUESTIONS, COMPUTER_QUESTIONS, UPGS_QUESTIONS, ALL_QUESTIONS
    if not BLOCKED_QIDS:
        return
    CIVIL_QUESTIONS = [q for q in CIVIL_QUESTIONS if q["qid"] not in BLOCKED_QIDS]
    COMPUTER_QUESTIONS = [q for q in COMPUTER_QUESTIONS if q["qid"] not in BLOCKED_QIDS]
    UPGS_QUESTIONS = [q for q in UPGS_QUESTIONS if q["qid"] not in BLOCKED_QIDS]
    ALL_QUESTIONS = CIVIL_QUESTIONS + COMPUTER_QUESTIONS + UPGS_QUESTIONS


print(
    f"📚 Loaded Banks -> Civil: {len(CIVIL_QUESTIONS)} | "
    f"Computer: {len(COMPUTER_QUESTIONS)} | UP GS: {len(UPGS_QUESTIONS)}"
)

# लोकल और शीट कैश
USER_CACHE = {}        # {user_id: {"name": str, "correct": int, "wrong": int, "total": int, "time_sec": float}}
USER_HISTORY = {}      # {str(user_id): [ {date, type, score, correct, wrong, total, time_sec, acc}, ... ]}
VIP_USERS = {}         # {user_id: {"name": str, "expiry": "YYYY-MM-DD"}}
DAILY_USAGE = {"date": "", "counts": {}}
ACTIVE_POLLS = {}      # {poll_id: {...}}
LIVE_TESTS = {}        # {chat_id: {"scores": {...}, "active": bool, "stop_flag": bool, "mode": str}}
SUBJECT_SESSIONS = {}  # {user_id: {"subject": str, "cat": str, "correct": int, "wrong": int, "total": int, "time_sec": float, "start_ts": float}}

if os.path.exists(HISTORY_FILE):
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as hf:
            USER_HISTORY = json.load(hf)
    except Exception:
        USER_HISTORY = {}

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📚 Subject Wise MCQ", "⚡ Random / Daily Quiz"],
        ["📝 Quick Mock (15Q)", "🔥 Sunday Grand Exam (100Q)"],
        ["🏆 Leaderboard", "📈 My Improvement"],
        ["💎 VIP Plan", "🎯 Rank Predictor"],
        ["ℹ️ Help & Menu"],
    ],
    resize_keyboard=True,
)


# -------------------- FREEMIUM & VIP HELPERS --------------------
def today_ist_str() -> str:
    return datetime.datetime.now(IST).strftime("%Y-%m-%d")


def is_vip_user(user_id: int) -> bool:
    if ADMIN_ID != 0 and user_id == ADMIN_ID:
        return True
    info = VIP_USERS.get(user_id)
    if not info:
        return False
    exp = str(info.get("expiry", "")).strip()
    return exp >= today_ist_str()


def get_daily_used(user_id: int) -> int:
    today = today_ist_str()
    if DAILY_USAGE["date"] != today:
        DAILY_USAGE["date"] = today
        DAILY_USAGE["counts"] = {}
    return DAILY_USAGE["counts"].get(user_id, 0)


def get_remaining_quota(user_id: int) -> int:
    if is_vip_user(user_id):
        return 999999
    return max(0, FREE_DAILY_LIMIT - get_daily_used(user_id))


def consume_quota(user_id: int, amount: int = 1):
    if is_vip_user(user_id):
        return
    today = today_ist_str()
    if DAILY_USAGE["date"] != today:
        DAILY_USAGE["date"] = today
        DAILY_USAGE["counts"] = {}
    DAILY_USAGE["counts"][user_id] = DAILY_USAGE["counts"].get(user_id, 0) + amount


def build_vip_pitch(user_id: int, custom_header: str = None):
    header = custom_header or "💎 *The Professor — UPSSSC JE VIP PASS*"
    text = (
        f"{header}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🔥 *प्लान:* मात्र *{VIP_PLAN_PRICE} में पूरे 3 महीने ({VIP_PLAN_DAYS} दिन)*\n\n"
        f"✅ *VIP में क्या मिलेगा:*\n"
        f"• DM में *अनलिमिटेड* Subject-wise और Random MCQ\n"
        f"• *अनलिमिटेड* Quick Mock Tests (15Q)\n"
        f"• कभी भी *100 प्रश्नों का पूरा UPSSSC JE Grand Paper*\n"
        f"• पूरी *Improvement History* और स्पीड एनालिसिस\n\n"
        f"💳 *सीधा UPI पेमेंट करें:*\n"
        f"• UPI ID: `{UPI_ID}` _(टैप करके कॉपी करें)_\n"
        f"• या ऊपर दिया गया *QR कोड स्कैन करें* ({VIP_PLAN_PRICE} अपने आप भर जाएगा)\n\n"
        f"📌 *पेमेंट के बाद:*\n"
        f"नीचे *✅ पेमेंट स्क्रीनशॉट भेजें* दबाकर यहीं स्क्रीनशॉट भेजें (या {ADMIN_USERNAME} पर भेजें)।\n"
        f"🆔 आपकी User ID: `{user_id}`"
    )
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ मैंने पेमेंट कर दिया (Screenshot भेजें)", callback_data="send_pay_ss")],
            [InlineKeyboardButton("💬 Admin से बात करें (@theprofessorST)", url="https://t.me/theprofessorST")],
        ]
    )
    return text, markup


async def send_vip_pitch(bot, chat_id: int, user_id: int, custom_header: str = None):
    text, markup = build_vip_pitch(user_id, custom_header=custom_header)
    upi_uri = f"upi://pay?pa={UPI_ID}&pn=The%20Professor%20JE&am={VIP_PLAN_AMOUNT}&cu=INR&tn=VIP_{user_id}"
    qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=400x400&margin=15&data={quote(upi_uri, safe='')}"
    try:
        await bot.send_photo(
            chat_id=chat_id,
            photo=qr_url,
            caption=text,
            reply_markup=markup,
            parse_mode="Markdown",
        )
    except Exception:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=markup,
            parse_mode="Markdown",
        )


# -------------------- GROUP ADMIN CHECK --------------------
async def is_chat_admin(chat_id: int, chat_type: str, user_id: int, context: ContextTypes.DEFAULT_TYPE, sender_chat=None) -> bool:
    if chat_type == "private":
        return True
    if ADMIN_ID != 0 and user_id == ADMIN_ID:
        return True
    if sender_chat and sender_chat.id == chat_id:
        return True
    if user_id == 1087968824:
        return True
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False


async def reject_non_admin_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_user = context.bot.username or "TheProfessorBot"
    await update.message.reply_text(
        f"⛔ ग्रुप में क्विज़ केवल Group Admins शुरू कर सकते हैं।\n"
        f"अपनी पर्सनल प्रैक्टिस (रोज़ {FREE_DAILY_LIMIT} सवाल फ्री) के लिए मुझे DM करें 👉 @{bot_user}"
    )


def save_local_history():
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as hf:
            json.dump(USER_HISTORY, hf, ensure_ascii=False)
    except Exception as e:
        print(f"⚠️ History Save Error: {e}")


def record_exam_attempt(user_id: int, name: str, exam_type: str, correct: int, wrong: int, total: int, time_sec: float):
    if total <= 0:
        return
    net_score = round(correct - (0.25 * wrong), 2)
    acc = round((correct / total) * 100, 1)
    entry = {
        "date": datetime.datetime.now(IST).strftime("%d %b %Y, %I:%M %p"),
        "type": exam_type,
        "score": net_score,
        "correct": correct,
        "wrong": wrong,
        "total": total,
        "time_sec": round(time_sec, 1),
        "acc": acc,
    }
    uid_key = str(user_id)
    USER_HISTORY.setdefault(uid_key, []).append(entry)
    USER_HISTORY[uid_key] = USER_HISTORY[uid_key][-25:]
    save_local_history()


def fmt_duration(seconds: float) -> str:
    sec = max(1, int(round(seconds)))
    mins, rem = divmod(sec, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}h {mins}m {rem}s"
    if mins > 0:
        return f"{mins}m {rem}s"
    return f"{rem}s"


def format_poll_question(q: dict, prefix: str = "") -> str:
    """सवाल से [Subject] और 📌 एग्जाम टैग हटाकर बिल्कुल साफ़ प्रश्न भेजता है"""
    raw = str(q.get("question", "")).strip()
    raw = LEADING_SUBJ_TAG_RE.sub("", raw).strip()
    if "📌" in raw:
        raw = raw.split("📌", 1)[0].strip()
    full = f"{prefix}{raw}" if prefix else raw
    return utf16_trim(full, 285)


async def safe_send_poll(
    bot,
    chat_id: int,
    pool: list,
    q: dict,
    prefix: str = "",
    open_period: int = None,
    markup_builder=None,
):
    candidates = [q] + (random.sample(pool, min(4, len(pool))) if pool else [])
    for cand in candidates:
        if cand.get("qid") in BLOCKED_QIDS:
            continue
        try:
            reply_markup = markup_builder(cand["qid"]) if markup_builder else None
            kwargs = {
                "chat_id": chat_id,
                "question": format_poll_question(cand, prefix=prefix),
                "options": [utf16_trim(o, 95) for o in cand["options"]],
                "type": Poll.QUIZ,
                "correct_option_id": cand["answer"],
                "explanation": utf16_trim(cand.get("explanation", ""), 190) or None,
                "is_anonymous": False,
                "reply_markup": reply_markup,
            }
            if open_period:
                kwargs["open_period"] = open_period
            sent = await bot.send_poll(**kwargs)
            return sent, cand
        except BadRequest as e:
            print(f"⚠️ Poll Skipped ({e}): {cand.get('question', '')[:60]}")
            continue
    return None, q


def build_sunday_100_paper():
    c_qs = random.sample(CIVIL_QUESTIONS, min(65, len(CIVIL_QUESTIONS)))
    u_qs = random.sample(UPGS_QUESTIONS, min(20, len(UPGS_QUESTIONS)))
    m_qs = random.sample(COMPUTER_QUESTIONS, min(15, len(COMPUTER_QUESTIONS)))
    return c_qs + u_qs + m_qs


# -------------------- GOOGLE SHEET SYNC HELPERS --------------------
async def sync_load_leaderboard():
    if not SHEET_URL.startswith("http"):
        return
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{SHEET_URL}?action=get_all", timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    for uid_str, info in data.items():
                        c = int(info.get("correct", 0))
                        t = int(info.get("total", 0))
                        w = int(info.get("wrong", max(0, t - c)))
                        tm = float(info.get("time_sec", t * 12))
                        USER_CACHE[int(uid_str)] = {
                            "name": info.get("name", "Student"),
                            "correct": c,
                            "wrong": w,
                            "total": t,
                            "time_sec": tm,
                        }
                    print(f"✅ Google Sheet से {len(USER_CACHE)} यूज़र्स का डेटा लोड हुआ।")
    except Exception as e:
        print(f"⚠️ Sheet Load Error: {e}")


async def sync_load_vips():
    if not SHEET_URL.startswith("http"):
        return
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{SHEET_URL}?action=get_vips", timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict):
                        for uid_str, info in data.items():
                            try:
                                VIP_USERS[int(uid_str)] = {
                                    "name": info.get("name", "VIP Student"),
                                    "expiry": str(info.get("expiry", "")).strip(),
                                }
                            except ValueError:
                                continue
                    print(f"💎 Google Sheet से {len(VIP_USERS)} VIP रिकॉर्ड लोड हुए।")
    except Exception as e:
        print(f"⚠️ VIP Load Error: {e}")


async def sync_load_blocked():
    if not SHEET_URL.startswith("http"):
        return
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{SHEET_URL}?action=get_blocked", timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, list):
                        BLOCKED_QIDS.update(str(x) for x in data if x)
                        save_blocked_local()
                        apply_blocked_filter()
                        print(f"🗑️ Google Sheet से {len(BLOCKED_QIDS)} ब्लॉक सवाल लोड हुए।")
    except Exception as e:
        print(f"⚠️ Blocked Load Error: {e}")


async def sync_block_question(qid: str, preview: str):
    BLOCKED_QIDS.add(qid)
    save_blocked_local()
    apply_blocked_filter()
    if not SHEET_URL.startswith("http"):
        return
    try:
        params = {"action": "block_q", "qid": qid, "preview": preview[:120]}
        async with aiohttp.ClientSession() as session:
            async with session.get(SHEET_URL, params=params, timeout=8) as _:
                pass
    except Exception as e:
        print(f"⚠️ Block Sync Error: {e}")


async def sync_set_vip(user_id: int, name: str, expiry_str: str):
    VIP_USERS[user_id] = {"name": name, "expiry": expiry_str}
    if not SHEET_URL.startswith("http"):
        return
    try:
        params = {"action": "set_vip", "user_id": str(user_id), "name": name, "expiry": expiry_str}
        async with aiohttp.ClientSession() as session:
            async with session.get(SHEET_URL, params=params, timeout=8) as _:
                pass
    except Exception as e:
        print(f"⚠️ VIP Save Error: {e}")


async def sync_remove_vip(user_id: int):
    VIP_USERS.pop(user_id, None)
    if not SHEET_URL.startswith("http"):
        return
    try:
        params = {"action": "remove_vip", "user_id": str(user_id)}
        async with aiohttp.ClientSession() as session:
            async with session.get(SHEET_URL, params=params, timeout=8) as _:
                pass
    except Exception as e:
        print(f"⚠️ VIP Remove Error: {e}")


async def sync_update_user(user_id: int, name: str, add_correct: int, add_wrong: int, add_time: float):
    add_total = add_correct + add_wrong
    USER_CACHE.setdefault(user_id, {"name": name, "correct": 0, "wrong": 0, "total": 0, "time_sec": 0.0})
    USER_CACHE[user_id]["name"] = name
    USER_CACHE[user_id]["correct"] += add_correct
    USER_CACHE[user_id]["wrong"] += add_wrong
    USER_CACHE[user_id]["total"] += add_total
    USER_CACHE[user_id]["time_sec"] += round(add_time, 1)

    if not SHEET_URL.startswith("http"):
        return
    try:
        params = {
            "action": "update",
            "user_id": str(user_id),
            "name": name,
            "correct": str(add_correct),
            "wrong": str(add_wrong),
            "total": str(add_total),
            "time_sec": str(round(add_time, 1)),
        }
        async with aiohttp.ClientSession() as session:
            async with session.get(SHEET_URL, params=params, timeout=8) as _:
                pass
    except Exception as e:
        print(f"⚠️ Sheet Update Error: {e}")


def get_civil_subjects():
    return sorted(list(set(q["subject"] for q in CIVIL_QUESTIONS)))


# -------------------- COMMANDS --------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user.id not in USER_CACHE:
        asyncio.create_task(sync_update_user(user.id, user.first_name, 0, 0, 0.0))

    if update.effective_chat.type != "private":
        await update.message.reply_text(
            "👋 *The Professor — UPSSSC JE Platform* सक्रिय है!\n\n"
            "• रोज़ रात *9:00 PM* पर Daily Live Quiz *(सभी के लिए फ्री)*\n"
            "• हर *रविवार रात 8:00 PM* पर *100 प्रश्नों का Sunday Grand Exam (फ्री)*\n"
            "• ग्रुप में केवल *Admin* `/mock`, `/sunday`, `/subject`, `/quiz` चालू और `/stop` से बंद कर सकते हैं।\n"
            f"• पर्सनल प्रैक्टिस (रोज़ *{FREE_DAILY_LIMIT} सवाल फ्री*) के लिए मुझे DM करें।",
            parse_mode="Markdown",
        )
        return

    vip_badge = "💎 *VIP Member (Unlimited Access)*" if is_vip_user(user.id) else f"🆓 *Free Plan* (आज शेष: *{get_remaining_quota(user.id)}/{FREE_DAILY_LIMIT}* सवाल)"
    text = (
        f"🙏 नमस्ते *{user.first_name}*!\n"
        f"स्थिति: {vip_badge}\n\n"
        "*The Professor — UPSSSC JE Complete Preparation Bot* में आपका स्वागत है।\n\n"
        f"🏗️ Civil Engineering: *{len(CIVIL_QUESTIONS):,}* प्रश्न\n"
        f"💻 Computer & IT: *{len(COMPUTER_QUESTIONS):,}* प्रश्न\n"
        f"🗺️ UP GS: *{len(UPGS_QUESTIONS):,}* प्रश्न\n\n"
        "👇 नीचे से कोई भी विकल्प चुनें या कमांड इस्तेमाल करें:"
    )
    await update.message.reply_text(text, reply_markup=MAIN_KEYBOARD, parse_mode="Markdown")


async def cmd_vip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if is_vip_user(user.id):
        info = VIP_USERS.get(user.id)
        exp_str = info["expiry"] if info else "Lifetime (Admin)"
        await update.message.reply_text(
            f"💎 *आप पहले से VIP Member हैं!*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 नाम: *{user.first_name}*\n"
            f"🆔 User ID: `{user.id}`\n"
            f"📅 वैधता (Expiry): *{exp_str}*\n"
            f"🚀 लाभ: सभी क्विज़, मॉक टेस्ट और 100Q Grand Exam *अनलिमिटेड* खुले हैं!",
            parse_mode="Markdown",
        )
        return

    rem = get_remaining_quota(user.id)
    header = f"💎 *UPSSSC JE VIP PASS* _(आज शेष फ्री सवाल: {rem}/{FREE_DAILY_LIMIT})_"
    await send_vip_pitch(context.bot, update.effective_chat.id, user.id, custom_header=header)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "🧭 *सभी सक्रिय कमांड्स और फीचर्स*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• `/start` — मुख्य मेनू खोलें\n"
        "• `/subject` — Subject-wise प्रैक्टिस (Terminate बटन के साथ)\n"
        "• `/quiz` या `/daily` — तुरंत मिक्स क्विज़ प्रश्न\n"
        "• `/mock` — 15 प्रश्नों का तेज़ Live Mock Test\n"
        "• `/sunday` — 100 प्रश्नों का पूरा UPSSSC JE पेपर (DM में VIP)\n"
        "• `/rank` — 2026 Target & Mock Analyzer + 2024 Form\n"
        "• `/vip` — VIP प्लान की जानकारी और UPI QR कोड देखें\n"
        "• `/stop` — चलता हुआ टेस्ट बंद करें (ग्रुप में केवल Admin)\n"
        "• `/leaderboard` — Toppers रैंकिंग\n"
        "• `/score` या `/history` — आपका स्कोर व सुधार रिपोर्ट\n"
        "• `/help` — सभी कमांड्स की सूची"
    )
    await update.message.reply_text(msg, reply_markup=MAIN_KEYBOARD if update.effective_chat.type == "private" else None, parse_mode="Markdown")


async def cmd_subject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sender_chat = update.effective_message.sender_chat if update.effective_message else None
    if not await is_chat_admin(update.effective_chat.id, update.effective_chat.type, update.effective_user.id, context, sender_chat):
        await reject_non_admin_group(update, context)
        return

    if update.effective_chat.type == "private" and get_remaining_quota(update.effective_user.id) <= 0:
        await send_vip_pitch(
            context.bot,
            update.effective_chat.id,
            update.effective_user.id,
            custom_header=f"⏳ *आज के {FREE_DAILY_LIMIT} फ्री सवाल पूरे हो गए!*",
        )
        return

    buttons = [
        [InlineKeyboardButton("🏗️ Civil Engineering (Technical)", callback_data="cat_Civil")],
        [InlineKeyboardButton(f"💻 Computer & IT ({len(COMPUTER_QUESTIONS):,}+ Q)", callback_data="sub_Computer|Computer & IT")],
        [InlineKeyboardButton(f"🗺️ UP GS Special ({len(UPGS_QUESTIONS):,}+ Q)", callback_data="sub_UP GS|UP GS")],
    ]
    await update.message.reply_text(
        "📂 *अपना विषय / सेक्शन चुनें:*\n_(टेस्ट के दौरान आप कभी भी 🛑 Terminate कर सकते हैं)_",
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown",
    )


async def cmd_random_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sender_chat = update.effective_message.sender_chat if update.effective_message else None
    if not await is_chat_admin(update.effective_chat.id, update.effective_chat.type, update.effective_user.id, context, sender_chat):
        await reject_non_admin_group(update, context)
        return

    if update.effective_chat.type == "private":
        if get_remaining_quota(update.effective_user.id) <= 0:
            await send_vip_pitch(
                context.bot,
                update.effective_chat.id,
                update.effective_user.id,
                custom_header=f"⏳ *आज के {FREE_DAILY_LIMIT} फ्री सवाल पूरे हो गए!*",
            )
            return
        consume_quota(update.effective_user.id, 1)

    if not ALL_QUESTIONS:
        return
    q = random.choice(ALL_QUESTIONS)

    def _mk(qid):
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("➡️ अगला मिक्स सवाल", callback_data="rand_next"),
                    InlineKeyboardButton("🚩 Report", callback_data=f"rep_q|{qid}"),
                ]
            ]
        )

    sent, used_q = await safe_send_poll(
        context.bot,
        update.effective_chat.id,
        ALL_QUESTIONS,
        q,
        markup_builder=_mk,
    )
    if sent:
        ACTIVE_POLLS[sent.poll.id] = {
            "correct_id": used_q["answer"],
            "chat_id": update.effective_chat.id,
            "mode": "random",
            "sent_at": time.time(),
        }


async def cmd_mock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sender_chat = update.effective_message.sender_chat if update.effective_message else None
    if not await is_chat_admin(update.effective_chat.id, update.effective_chat.type, update.effective_user.id, context, sender_chat):
        await reject_non_admin_group(update, context)
        return

    if update.effective_chat.type == "private" and get_remaining_quota(update.effective_user.id) <= 0:
        await send_vip_pitch(
            context.bot,
            update.effective_chat.id,
            update.effective_user.id,
            custom_header=f"⏳ *आज के {FREE_DAILY_LIMIT} फ्री सवाल पूरे हो गए!*",
        )
        return

    chat_id = update.effective_chat.id
    if LIVE_TESTS.get(chat_id, {}).get("active"):
        await update.message.reply_text("⚠️ इस चैट में एक टेस्ट पहले से चल रहा है! बंद करने के लिए `/stop` लिखें।", parse_mode="Markdown")
        return
    asyncio.create_task(run_live_test(chat_id, context, mode="mock"))


async def cmd_sunday(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sender_chat = update.effective_message.sender_chat if update.effective_message else None
    if not await is_chat_admin(update.effective_chat.id, update.effective_chat.type, update.effective_user.id, context, sender_chat):
        await reject_non_admin_group(update, context)
        return

    if update.effective_chat.type == "private" and not is_vip_user(update.effective_user.id):
        await send_vip_pitch(
            context.bot,
            update.effective_chat.id,
            update.effective_user.id,
            custom_header="🔒 *DM में 100 प्रश्नों का Grand Exam केवल VIP मेंबर्स के लिए है!*\n_(ग्रुप में हर रविवार रात 8:00 PM पर यह सभी के लिए फ्री चलता है)_",
        )
        return

    chat_id = update.effective_chat.id
    if LIVE_TESTS.get(chat_id, {}).get("active"):
        await update.message.reply_text("⚠️ इस चैट में एक एग्जाम पहले से चल रहा है! बंद करने के लिए `/stop` लिखें।", parse_mode="Markdown")
        return
    asyncio.create_task(run_live_test(chat_id, context, mode="sunday"))


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    sender_chat = update.effective_message.sender_chat if update.effective_message else None

    if not await is_chat_admin(chat.id, chat.type, user.id, context, sender_chat):
        await update.message.reply_text("⛔ ग्रुप में चलता हुआ टेस्ट केवल Group Admins ही बंद कर सकते हैं।")
        return

    if LIVE_TESTS.get(chat.id, {}).get("active"):
        LIVE_TESTS[chat.id]["stop_flag"] = True
        await update.message.reply_text("🛑 टेस्ट रोका जा रहा है... अभी तक का स्कोरकार्ड तैयार हो रहा है।")
        return

    if chat.type == "private" and user.id in SUBJECT_SESSIONS:
        sess = SUBJECT_SESSIONS.pop(user.id)
        if sess["total"] > 0:
            c, w, tot = sess["correct"], sess["wrong"], sess["total"]
            net = round(c - 0.25 * w, 2)
            acc = round((c / tot) * 100, 1)
            elapsed = sess["time_sec"] if sess["time_sec"] > 0 else (time.time() - sess["start_ts"])
            record_exam_attempt(user.id, user.first_name, f"Subject: {sess['subject']}", c, w, tot, elapsed)
            await update.message.reply_text(
                f"🛑 *Subject Test Terminated — रिपोर्ट*\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📘 विषय: *{sess['subject']}*\n"
                f"📝 कुल अटेम्प्ट: *{tot}* | ✅ सही: *{c}* | ❌ गलत: *{w}*\n"
                f"🏅 Net Score: *{net} / {tot}* (`{acc}%`) | ⏱️ *{fmt_duration(elapsed)}*",
                reply_markup=MAIN_KEYBOARD,
                parse_mode="Markdown",
            )
            return
        await update.message.reply_text("🛑 टेस्ट समाप्त कर दिया गया है।", reply_markup=MAIN_KEYBOARD)
        return

    await update.message.reply_text("ℹ️ इस चैट में अभी कोई लाइव टेस्ट नहीं चल रहा है।")


async def show_leaderboard(update: Update):
    if not USER_CACHE:
        await update.message.reply_text("🏆 अभी लीडरबोर्ड खाली है। पहले क्विज़ या मॉक टेस्ट हल करें!")
        return

    def rank_key(u):
        net = u["correct"] - 0.25 * u.get("wrong", 0)
        tm = u.get("time_sec", 999999.0)
        return (net, u["correct"], -tm)

    ranked = sorted(USER_CACHE.values(), key=rank_key, reverse=True)[:15]
    lines = ["🏆 *UPSSSC JE Toppers Leaderboard*\n_(Net Score | ✅ सही | ❌ गलत | ⏱️ समय)_\n"]
    medals = ["🥇", "🥈", "🥉"]
    for i, u in enumerate(ranked, 1):
        badge = medals[i - 1] if i <= 3 else f"{i}."
        c = u["correct"]
        w = u.get("wrong", max(0, u["total"] - c))
        net = c - 0.25 * w
        tm = fmt_duration(u.get("time_sec", u["total"] * 10))
        lines.append(f"{badge} *{u['name']}* — `{net:.2f}` अंक | ✅{c} ❌{w} | ⏱️{tm}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def show_improvement_history(update: Update):
    user = update.effective_user
    stats = USER_CACHE.get(user.id, {"correct": 0, "wrong": 0, "total": 0, "time_sec": 0.0})
    c = stats["correct"]
    w = stats.get("wrong", max(0, stats["total"] - c))
    tot = stats["total"]
    net_all = c - 0.25 * w
    acc = (c / tot * 100) if tot > 0 else 0.0
    total_tm = fmt_duration(stats.get("time_sec", 0))

    lines = [
        f"📈 *प्रदर्शन और इम्प्रूवमेंट रिपोर्ट ({user.first_name})*",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📝 कुल अटेम्प्ट: *{tot}* | ✅ सही: *{c}* | ❌ गलत: *{w}*",
        f"🏅 कुल Net Score: *{net_all:.2f}* | 🎯 एक्यूरेसी: *{acc:.1f}%*",
        f"⏱️ कुल प्रैक्टिस समय: *{total_tm}*\n",
    ]

    hist = USER_HISTORY.get(str(user.id), [])
    if not hist:
        lines.append("📌 _अभी तक कोई पूर्ण Mock / Sunday Exam या Terminated टेस्ट रिकॉर्ड नहीं है। टेस्ट पूरा करने पर यहाँ हर एग्जाम की तुलना दिखेगी!_")
    else:
        lines.append("🗓️ *पिछले एग्जाम्स का रिकॉर्ड:*")
        recent = hist[-6:]
        for idx, h in enumerate(reversed(recent), 1):
            lines.append(
                f"{idx}. *{h['type']}* ({h['date']})\n"
                f"   स्कोर: `{h['score']}/{h['total']}` | ✅{h['correct']} ❌{h['wrong']} | 🎯{h['acc']}% | ⏱️{fmt_duration(h['time_sec'])}"
            )

        if len(hist) >= 2:
            prev, curr = hist[-2], hist[-1]
            diff_score = round(curr["score"] - prev["score"], 2)
            diff_acc = round(curr["acc"] - prev["acc"], 1)
            trend = (
                f"🚀 *इम्प्रूवमेंट:* पिछली बार से `{diff_score:+.2f}` अंक और `{diff_acc:+.1f}%` एक्यूरेसी बढ़ी है!"
                if diff_score >= 0
                else f"⚠️ *विश्लेषण:* पिछली बार से `{diff_score:.2f}` अंक कम हुए हैं — गलत उत्तरों पर नियंत्रण रखें।"
            )
            lines.append(f"\n{trend}")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# -------------------- ADMIN COMMANDS --------------------
async def admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    active_vips = sum(1 for uid in VIP_USERS if is_vip_user(uid))
    await update.message.reply_text(
        f"📊 *Admin Dashboard*\n\n"
        f"👥 कुल रजिस्टर्ड छात्र: *{len(USER_CACHE)}*\n"
        f"💎 सक्रिय VIP मेंबर्स: *{active_vips}*\n"
        f"🏗️ Civil प्रश्न: *{len(CIVIL_QUESTIONS):,}*\n"
        f"💻 Computer प्रश्न: *{len(COMPUTER_QUESTIONS):,}*\n"
        f"🗺️ UP GS प्रश्न: *{len(UPGS_QUESTIONS):,}*\n"
        f"📚 कुल सक्रिय प्रश्न: *{len(ALL_QUESTIONS):,}*\n"
        f"🗑️ ब्लॉक/हटाए गए प्रश्न: *{len(BLOCKED_QIDS)}*",
        parse_mode="Markdown",
    )


async def admin_addvip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text(
            "उपयोग: `/addvip <user_id> [days]`\nउदाहरण: `/addvip 123456789 90` _(डिफ़ॉल्ट 90 दिन = 3 महीने)_",
            parse_mode="Markdown",
        )
        return
    try:
        target_uid = int(context.args[0])
        days = int(context.args[1]) if len(context.args) > 1 else VIP_PLAN_DAYS
    except ValueError:
        await update.message.reply_text("❌ सही User ID और दिन लिखें। उदाहरण: `/addvip 123456789 90`", parse_mode="Markdown")
        return

    now_ist = datetime.datetime.now(IST).date()
    base_date = now_ist
    if target_uid in VIP_USERS:
        try:
            old_exp = datetime.date.fromisoformat(VIP_USERS[target_uid]["expiry"])
            if old_exp > now_ist:
                base_date = old_exp
        except Exception:
            pass

    new_exp = (base_date + datetime.timedelta(days=days)).isoformat()
    user_name = USER_CACHE.get(target_uid, {}).get("name") or VIP_USERS.get(target_uid, {}).get("name") or "VIP Student"
    await sync_set_vip(target_uid, user_name, new_exp)

    await update.message.reply_text(
        f"✅ *VIP एक्टिवेट हो गया!*\n"
        f"👤 छात्र: *{user_name}* (`{target_uid}`)\n"
        f"📅 नई वैधता: *{new_exp}* ({days} दिन जोड़े गए)",
        parse_mode="Markdown",
    )

    try:
        await context.bot.send_message(
            chat_id=target_uid,
            text=(
                f"🎉 *बधाई हो! आपका VIP PASS एक्टिवेट हो गया है!*\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📅 वैधता (Expiry): *{new_exp}*\n"
                f"🚀 अब आप DM में *अनलिमिटेड Subject-wise MCQ, Quick Mock और 100Q Grand Exam* हल कर सकते हैं!"
            ),
            reply_markup=MAIN_KEYBOARD,
            parse_mode="Markdown",
        )
    except Exception:
        pass


async def admin_removevip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("उपयोग: `/removevip <user_id>`", parse_mode="Markdown")
        return
    try:
        target_uid = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ सही User ID लिखें।")
        return
    await sync_remove_vip(target_uid)
    await update.message.reply_text(f"🗑️ यूज़र `{target_uid}` का VIP हटा दिया गया है।", parse_mode="Markdown")


async def admin_viplist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    today = datetime.datetime.now(IST).date()
    active_rows = []
    for uid, info in VIP_USERS.items():
        try:
            exp_date = datetime.date.fromisoformat(info["expiry"])
            left = (exp_date - today).days
            if left >= 0:
                active_rows.append((left, uid, info.get("name", "Student"), info["expiry"]))
        except Exception:
            continue

    if not active_rows:
        await update.message.reply_text("💎 अभी कोई सक्रिय VIP मेंबर नहीं है।")
        return

    active_rows.sort(key=lambda x: x[0])
    lines = [f"💎 *सक्रिय VIP मेंबर्स ({len(active_rows)})*\n"]
    for i, (left, uid, name, exp) in enumerate(active_rows[:40], 1):
        lines.append(f"{i}. *{name}* (`{uid}`) — `{exp}` ({left} दिन शेष)")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def admin_livetest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID != 0 and update.effective_user.id != ADMIN_ID:
        return
    target_chat = GROUP_CHAT_ID if GROUP_CHAT_ID != 0 else update.effective_chat.id
    if LIVE_TESTS.get(target_chat, {}).get("active"):
        await update.message.reply_text("⚠️ पहले से एक Live Test चल रहा है!")
        return
    asyncio.create_task(run_live_test(target_chat, context, mode="mock"))


async def admin_sundaylive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID != 0 and update.effective_user.id != ADMIN_ID:
        return
    target_chat = GROUP_CHAT_ID if GROUP_CHAT_ID != 0 else update.effective_chat.id
    if LIVE_TESTS.get(target_chat, {}).get("active"):
        await update.message.reply_text("⚠️ पहले से एक Live Exam चल रहा है!")
        return
    asyncio.create_task(run_live_test(target_chat, context, mode="sunday"))


async def admin_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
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


# -------------------- PAYMENT SCREENSHOT HANDLER --------------------
async def handle_payment_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    if not context.user_data.get("awaiting_payment_ss"):
        return

    context.user_data["awaiting_payment_ss"] = False
    user = update.effective_user
    uname = f"@{user.username}" if user.username else "No Username"
    photo_id = update.message.photo[-1].file_id

    if ADMIN_ID != 0:
        try:
            await context.bot.send_photo(
                chat_id=ADMIN_ID,
                photo=photo_id,
                caption=(
                    f"💰 *नया VIP पेमेंट स्क्रीनशॉट ({VIP_PLAN_PRICE}/3 माह)*\n\n"
                    f"👤 नाम: *{user.first_name}* ({uname})\n"
                    f"🆔 User ID: `{user.id}`\n\n"
                    f"एक्टिवेट करने के लिए कॉपी करके भेजें:\n"
                    f"`/addvip {user.id} {VIP_PLAN_DAYS}`"
                ),
                parse_mode="Markdown",
            )
        except Exception as e:
            print(f"⚠️ Screenshot Forward Error: {e}")

    await update.message.reply_text(
        f"✅ आपका पेमेंट स्क्रीनशॉट एडमिन ({ADMIN_USERNAME}) को भेज दिया गया है!\n"
        f"वेरिफाई होते ही आपका *3 महीने का VIP PASS* एक्टिवेट हो जाएगा और आपको यहीं कन्फर्मेशन मैसेज मिल जाएगा।",
        reply_markup=MAIN_KEYBOARD,
        parse_mode="Markdown",
    )


# -------------------- MENU HANDLER --------------------
async def handle_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    if update.effective_chat.type != "private":
        return

    text = update.message.text.strip()
    menu_buttons = {
        "📚 Subject Wise MCQ", "⚡ Random / Daily Quiz", "📝 Quick Mock (15Q)",
        "🔥 Sunday Grand Exam (100Q)", "🏆 Leaderboard", "📈 My Improvement",
        "💎 VIP Plan", "🎯 Rank Predictor", "ℹ️ Help & Menu",
    }

    if text not in menu_buttons and await handle_rp_text(update, context, text):
        return
    context.user_data.pop("rp_state", None)

    if text == "📚 Subject Wise MCQ":
        await cmd_subject(update, context)
    elif text == "⚡ Random / Daily Quiz":
        await cmd_random_quiz(update, context)
    elif text == "📝 Quick Mock (15Q)":
        await cmd_mock(update, context)
    elif text == "🔥 Sunday Grand Exam (100Q)":
        await cmd_sunday(update, context)
    elif text == "🏆 Leaderboard":
        await show_leaderboard(update)
    elif text == "📈 My Improvement":
        await show_improvement_history(update)
    elif text == "💎 VIP Plan":
        await cmd_vip(update, context)
    elif text == "🎯 Rank Predictor":
        await show_rank_menu(update, context, NETLIFY_PREDICTOR_URL)
    elif text == "ℹ️ Help & Menu":
        await cmd_help(update, context)


# -------------------- SUBJECT-WISE & REPORT/DELETE CALLBACKS --------------------
async def send_subject_question(chat_id: int, chat_type: str, user_id: int, user_name: str, cat: str, subject: str, context: ContextTypes.DEFAULT_TYPE):
    if chat_type == "private":
        if get_remaining_quota(user_id) <= 0:
            await send_vip_pitch(
                context.bot,
                chat_id,
                user_id,
                custom_header=f"⏳ *आज के {FREE_DAILY_LIMIT} फ्री सवाल पूरे हो गए!*",
            )
            return
        consume_quota(user_id, 1)

    if cat == "Civil":
        pool = [q for q in CIVIL_QUESTIONS if q["subject"] == subject]
    elif cat == "Computer":
        pool = COMPUTER_QUESTIONS
    else:
        pool = UPGS_QUESTIONS

    if not pool:
        await context.bot.send_message(chat_id=chat_id, text="इस विषय में अभी प्रश्न उपलब्ध नहीं हैं।")
        return

    sess = SUBJECT_SESSIONS.get(user_id)
    if not sess or sess["subject"] != subject:
        SUBJECT_SESSIONS[user_id] = {
            "cat": cat,
            "subject": subject,
            "correct": 0,
            "wrong": 0,
            "total": 0,
            "time_sec": 0.0,
            "start_ts": time.time(),
        }
        sess = SUBJECT_SESSIONS[user_id]

    q_num = sess["total"] + 1
    q = random.choice(pool)

    def _mk(qid):
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("➡️ अगला सवाल (Next)", callback_data=f"sub_{cat}|{subject}"),
                    InlineKeyboardButton("🛑 Terminate Test", callback_data="term_subject"),
                ],
                [
                    InlineKeyboardButton("🚩 Report Error", callback_data=f"rep_q|{qid}"),
                ],
            ]
        )

    sent_poll, used_q = await safe_send_poll(
        context.bot,
        chat_id,
        pool,
        q,
        prefix=f"Q{q_num}. ",
        markup_builder=_mk,
    )
    if sent_poll:
        ACTIVE_POLLS[sent_poll.poll.id] = {
            "correct_id": used_q["answer"],
            "chat_id": chat_id,
            "user_id": user_id,
            "mode": "subject",
            "sent_at": time.time(),
        }


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    user = query.from_user
    chat = query.message.chat
    chat_id = chat.id

    # --- 1. REPORT QUESTION (DM और ग्रुप में सभी छात्र रिपोर्ट कर सकते हैं) ---
    if data.startswith("rep_q|"):
        qid = data.split("|", 1)[1]
        if qid in BLOCKED_QIDS:
            await query.answer("✅ यह सवाल पहले ही बॉट से हटाया जा चुका है!", show_alert=True)
            return
        q = QID_MAP.get(qid)
        if not q:
            await query.answer("ℹ️ सवाल डेटा उपलब्ध नहीं है।", show_alert=True)
            return
        if qid in REPORTED_QIDS:
            await query.answer("🚩 यह सवाल पहले ही एडमिन को रिपोर्ट किया जा चुका है। धन्यवाद!", show_alert=True)
            return

        REPORTED_QIDS.add(qid)
        await query.answer("🚩 रिपोर्ट एडमिन को भेज दी गई है! सहयोग के लिए धन्यवाद।", show_alert=True)

        if ADMIN_ID != 0:
            opts_lines = []
            for idx, o in enumerate(q["options"]):
                mark = "✅" if idx == q["answer"] else "•"
                opts_lines.append(f"{mark} ({chr(97 + idx)}) {o}")
            admin_msg = (
                f"🚩 नई सवाल रिपोर्ट (QID: {qid})\n"
                f"👤 रिपोर्टकर्ता: {user.first_name} ({user.id})\n"
                f"📂 सेक्शन: {q.get('category', '')} | {q.get('subject', '')}\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"❓ {q.get('question', '')}\n\n"
                + "\n".join(opts_lines)
                + (f"\n\n💡 Exp: {q.get('explanation', '')}" if q.get("explanation") else "")
            )
            admin_btns = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🗑️ 1-Click Delete", callback_data=f"del_q|{qid}"),
                        InlineKeyboardButton("✅ सही है (Ignore)", callback_data=f"ign_q|{qid}"),
                    ]
                ]
            )
            try:
                await context.bot.send_message(chat_id=ADMIN_ID, text=admin_msg, reply_markup=admin_btns)
            except Exception as e:
                print(f"⚠️ Admin Report Forward Error: {e}")
        return

    # --- 2. ADMIN 1-CLICK DELETE / IGNORE ---
    if data.startswith("del_q|"):
        if user.id != ADMIN_ID:
            await query.answer("⛔ केवल Admin के लिए।", show_alert=True)
            return
        qid = data.split("|", 1)[1]
        q = QID_MAP.get(qid, {})
        await sync_block_question(qid, str(q.get("question", ""))[:100])
        await query.answer("🗑️ सवाल हमेशा के लिए हटा दिया गया!", show_alert=True)
        try:
            await query.edit_message_text(
                f"{query.message.text}\n\n🗑️ [DELETED] QID {qid} को बॉट व Google Sheet से स्थायी रूप से ब्लॉक कर दिया गया।"
            )
        except Exception:
            pass
        return

    if data.startswith("ign_q|"):
        if user.id != ADMIN_ID:
            await query.answer("⛔ केवल Admin के लिए।", show_alert=True)
            return
        qid = data.split("|", 1)[1]
        REPORTED_QIDS.discard(qid)
        await query.answer("✅ रिपोर्ट Ignored।", show_alert=False)
        try:
            await query.edit_message_text(f"{query.message.text}\n\n✅ [IGNORED] सवाल बॉट में बना रहेगा।")
        except Exception:
            pass
        return

    # --- 3. GROUP ADMIN LOCK (बाकी सभी कंट्रोल ग्रुप में केवल Admin के लिए) ---
    if chat.type != "private":
        if not await is_chat_admin(chat_id, chat.type, user.id, context):
            await query.answer(
                "⛔ ग्रुप में केवल Admin ही क्विज़ कंट्रोल कर सकते हैं। प्रैक्टिस के लिए बॉट को DM करें!",
                show_alert=True,
            )
            return

    await query.answer()

    # --- 4. STEP 5: RANK & TARGET ANALYZER ---
    if await handle_rp_callback(update, context, USER_HISTORY, NETLIFY_PREDICTOR_URL):
        return

    if data == "send_pay_ss":
        context.user_data["awaiting_payment_ss"] = True
        await query.message.reply_text(
            f"📸 *कृपया अभी अपने {VIP_PLAN_PRICE} पेमेंट का स्क्रीनशॉट (Photo) यहाँ भेजें।*\n"
            f"_(या सीधे {ADMIN_USERNAME} पर भेजकर अपनी ID `{user.id}` लिख दें)_",
            parse_mode="Markdown",
        )
        return

    if data == "cat_Civil":
        subjects = get_civil_subjects()
        buttons, row = [], []
        for sub in subjects:
            row.append(InlineKeyboardButton(f"📘 {sub}", callback_data=f"sub_Civil|{sub}"))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        await query.message.reply_text(
            "🏗️ *Civil Engineering — विषय चुनें:*",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown",
        )

    elif data.startswith("sub_"):
        cat, subject = data.replace("sub_", "", 1).split("|", 1)
        await send_subject_question(chat_id, chat.type, user.id, user.first_name, cat, subject, context)

    elif data == "rand_next":
        if chat.type == "private":
            if get_remaining_quota(user.id) <= 0:
                await send_vip_pitch(
                    context.bot,
                    chat_id,
                    user.id,
                    custom_header=f"⏳ *आज के {FREE_DAILY_LIMIT} फ्री सवाल पूरे हो गए!*",
                )
                return
            consume_quota(user.id, 1)

        if not ALL_QUESTIONS:
            return
        q = random.choice(ALL_QUESTIONS)

        def _mk(qid):
            return InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("➡️ अगला मिक्स सवाल", callback_data="rand_next"),
                        InlineKeyboardButton("🚩 Report", callback_data=f"rep_q|{qid}"),
                    ]
                ]
            )

        sent, used_q = await safe_send_poll(
            context.bot,
            chat_id,
            ALL_QUESTIONS,
            q,
            markup_builder=_mk,
        )
        if sent:
            ACTIVE_POLLS[sent.poll.id] = {
                "correct_id": used_q["answer"],
                "chat_id": chat_id,
                "mode": "random",
                "sent_at": time.time(),
            }

    elif data == "term_subject":
        sess = SUBJECT_SESSIONS.pop(user.id, None)
        if not sess or sess["total"] == 0:
            await query.message.reply_text("🛑 टेस्ट समाप्त कर दिया गया है।")
            return

        c = sess["correct"]
        w = sess["wrong"]
        tot = sess["total"]
        net = round(c - 0.25 * w, 2)
        acc = round((c / tot) * 100, 1)
        elapsed = sess["time_sec"] if sess["time_sec"] > 0 else (time.time() - sess["start_ts"])

        record_exam_attempt(user.id, user.first_name, f"Subject: {sess['subject']}", c, w, tot, elapsed)

        report = (
            f"🛑 *Subject Test Terminated — रिपोर्ट*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📘 विषय: *{sess['subject']}*\n"
            f"📝 कुल अटेम्प्ट: *{tot}*\n"
            f"✅ सही उत्तर: *{c}*\n"
            f"❌ गलत उत्तर: *{w}*\n"
            f"🏅 Net Score: *{net} / {tot}* (`{acc}%`)\n"
            f"⏱️ कुल समय: *{fmt_duration(elapsed)}*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📌 _यह रिकॉर्ड आपकी Improvement History में सेव कर दिया गया है।_"
        )
        await query.message.reply_text(
            report,
            reply_markup=MAIN_KEYBOARD if chat.type == "private" else None,
            parse_mode="Markdown",
        )

    elif data == "stop_live_dm":
        if chat_id in LIVE_TESTS and LIVE_TESTS[chat_id].get("active"):
            LIVE_TESTS[chat_id]["stop_flag"] = True
            await query.message.reply_text("🛑 एग्जाम रोका जा रहा है... अभी तक का स्कोरकार्ड तैयार हो रहा है।")


# -------------------- LIVE & SUNDAY GRAND EXAM ENGINE --------------------
async def run_live_test(chat_id: int, context: ContextTypes.DEFAULT_TYPE, mode: str = "mock"):
    is_private_dm = chat_id > 0
    if mode == "sunday":
        test_qs = build_sunday_100_paper()
        title = "🔥 SUNDAY GRAND LIVE EXAM (UPSSSC JE PATTERN)"
        pattern_line = "📊 पैटर्न: *65 Civil + 20 UP GS + 15 Computer = 100 प्रश्न*"
        wait_sec = 22
        exam_label = "Sunday Grand Exam (100Q)"
    else:
        max_q = 15
        if is_private_dm and not is_vip_user(chat_id):
            max_q = min(15, get_remaining_quota(chat_id))
        test_qs = random.sample(ALL_QUESTIONS, min(max_q, len(ALL_QUESTIONS)))
        title = "🚨 UPSSSC JE LIVE MOCK TEST"
        pattern_line = f"📌 कुल प्रश्न: *{len(test_qs)}* (Civil + UP GS + Computer मिक्स)"
        wait_sec = 25
        exam_label = f"Live Mock Test ({len(test_qs)}Q)"

    if not test_qs:
        return

    LIVE_TESTS[chat_id] = {"scores": {}, "active": True, "stop_flag": False, "mode": exam_label}

    stop_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🛑 Terminate Exam & Get Score", callback_data="stop_live_dm")]]
    )
    stop_hint = "\n🛑 _रोकने के लिए ऊपर का बटन दबाएं या `/stop` लिखें (ग्रुप में केवल Admin)_"

    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            f"*{title}*\n\n"
            f"{pattern_line}\n"
            f"⏱️ प्रति प्रश्न समय: *{wait_sec} सेकंड*\n"
            f"🎯 मार्किंग: *+1 सही | -0.25 गलत*{stop_hint}\n\n"
            "पहला प्रश्न 5 सेकंड में आ रहा है..."
        ),
        reply_markup=stop_markup,
        parse_mode="Markdown",
    )
    await asyncio.sleep(5)

    def _live_rep_mk(qid):
        return InlineKeyboardMarkup([[InlineKeyboardButton("🚩 Report Error", callback_data=f"rep_q|{qid}")]])

    hit_free_limit = False
    for idx, q in enumerate(test_qs, 1):
        if LIVE_TESTS.get(chat_id, {}).get("stop_flag"):
            break

        if is_private_dm and not is_vip_user(chat_id):
            if get_remaining_quota(chat_id) <= 0:
                hit_free_limit = True
                break
            consume_quota(chat_id, 1)

        sent_poll, used_q = await safe_send_poll(
            context.bot,
            chat_id,
            ALL_QUESTIONS,
            q,
            prefix=f"Q{idx}/{len(test_qs)}. ",
            open_period=wait_sec,
            markup_builder=_live_rep_mk,
        )
        if not sent_poll:
            continue

        ACTIVE_POLLS[sent_poll.poll.id] = {
            "correct_id": used_q["answer"],
            "chat_id": chat_id,
            "mode": "live",
            "sent_at": time.time(),
        }

        for _ in range(wait_sec + 2):
            if LIVE_TESTS.get(chat_id, {}).get("stop_flag"):
                break
            await asyncio.sleep(1)

    scores = LIVE_TESTS[chat_id]["scores"]
    LIVE_TESTS[chat_id]["active"] = False

    if not scores:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"⏱️ *{exam_label} समाप्त!* इस राउंड में कोई उत्तर दर्ज नहीं हुआ।",
            parse_mode="Markdown",
        )
    else:
        for uid, u in scores.items():
            tot = u["correct"] + u["wrong"]
            record_exam_attempt(uid, u["name"], exam_label, u["correct"], u["wrong"], tot, u["time_sec"])

        ranked = sorted(
            scores.values(),
            key=lambda x: (x["score"], x["correct"], -x["time_sec"]),
            reverse=True,
        )
        medals = ["🥇", "🥈", "🥉"]
        res_lines = [f"🏁 *{exam_label} — FINAL SCORECARD*\n_(Net Score | ✅ सही | ❌ गलत | ⏱️ समय)_\n"]
        for i, u in enumerate(ranked[:20], 1):
            badge = medals[i - 1] if i <= 3 else f"{i}."
            res_lines.append(
                f"{badge} *{u['name']}* — `{u['score']:.2f}` अंक | "
                f"✅{u['correct']} ❌{u['wrong']} | ⏱️{fmt_duration(u['time_sec'])}"
            )

        res_lines.append("\n📈 _अपना पिछला रिकॉर्ड देखने के लिए *📈 My Improvement* दबाएं!_")
        await context.bot.send_message(chat_id=chat_id, text="\n".join(res_lines), parse_mode="Markdown")

    if hit_free_limit or (is_private_dm and not is_vip_user(chat_id) and get_remaining_quota(chat_id) <= 0):
        await send_vip_pitch(
            context.bot,
            chat_id,
            chat_id,
            custom_header=f"⏳ *आज के {FREE_DAILY_LIMIT} फ्री सवाल पूरे हो गए!*",
        )


async def handle_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    answer = update.poll_answer
    poll_id = answer.poll_id
    user = answer.user
    if poll_id not in ACTIVE_POLLS or not answer.option_ids:
        return

    poll_info = ACTIVE_POLLS[poll_id]
    is_correct = answer.option_ids[0] == poll_info["correct_id"]
    elapsed = min(max(1.0, time.time() - poll_info.get("sent_at", time.time())), 60.0)

    add_c = 1 if is_correct else 0
    add_w = 0 if is_correct else 1

    asyncio.create_task(sync_update_user(user.id, user.first_name, add_c, add_w, elapsed))

    if poll_info.get("mode") == "subject" and user.id in SUBJECT_SESSIONS:
        sess = SUBJECT_SESSIONS[user.id]
        sess["correct"] += add_c
        sess["wrong"] += add_w
        sess["total"] += 1
        sess["time_sec"] += elapsed

    chat_id = poll_info["chat_id"]
    if poll_info.get("mode") == "live" and LIVE_TESTS.get(chat_id, {}).get("active"):
        LIVE_TESTS[chat_id]["scores"].setdefault(
            user.id,
            {"name": user.first_name, "score": 0.0, "correct": 0, "wrong": 0, "time_sec": 0.0},
        )
        rec = LIVE_TESTS[chat_id]["scores"][user.id]
        rec["score"] += 1.0 if is_correct else -0.25
        rec["correct"] += add_c
        rec["wrong"] += add_w
        rec["time_sec"] += elapsed


# -------------------- SCHEDULED TESTS (DAILY 9 PM & SUNDAY 8 PM IST) --------------------
async def scheduled_daily_9pm(context: ContextTypes.DEFAULT_TYPE):
    if GROUP_CHAT_ID != 0 and not LIVE_TESTS.get(GROUP_CHAT_ID, {}).get("active"):
        asyncio.create_task(run_live_test(GROUP_CHAT_ID, context, mode="mock"))


async def scheduled_sunday_8pm(context: ContextTypes.DEFAULT_TYPE):
    if datetime.datetime.now(IST).weekday() == 6:
        if GROUP_CHAT_ID != 0 and not LIVE_TESTS.get(GROUP_CHAT_ID, {}).get("active"):
            asyncio.create_task(run_live_test(GROUP_CHAT_ID, context, mode="sunday"))


# -------------------- RENDER HEALTH SERVER --------------------
async def health_check(request):
    return web.Response(text="The Professor UPSSSC JE Bot is Running 24/7!")


async def main():
    await sync_load_leaderboard()
    await sync_load_vips()
    await sync_load_blocked()

    app = ApplicationBuilder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("vip", cmd_vip))
    app.add_handler(CommandHandler("rank", lambda u, c: show_rank_menu(u, c, NETLIFY_PREDICTOR_URL)))
    app.add_handler(CommandHandler("subject", cmd_subject))
    app.add_handler(CommandHandler("quiz", cmd_random_quiz))
    app.add_handler(CommandHandler("daily", cmd_random_quiz))
    app.add_handler(CommandHandler("mock", cmd_mock))
    app.add_handler(CommandHandler("sunday", cmd_sunday))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("leaderboard", lambda u, c: show_leaderboard(u)))
    app.add_handler(CommandHandler("score", lambda u, c: show_improvement_history(u)))
    app.add_handler(CommandHandler("history", lambda u, c: show_improvement_history(u)))

    # Admin Commands
    app.add_handler(CommandHandler("stats", admin_stats))
    app.add_handler(CommandHandler("addvip", admin_addvip))
    app.add_handler(CommandHandler("removevip", admin_removevip))
    app.add_handler(CommandHandler("viplist", admin_viplist))
    app.add_handler(CommandHandler("livetest", admin_livetest))
    app.add_handler(CommandHandler("sundaylive", admin_sundaylive))
    app.add_handler(CommandHandler("broadcast", admin_broadcast))

    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(PollAnswerHandler(handle_poll_answer))
    app.add_handler(MessageHandler(filters.PHOTO, handle_payment_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_menu))

    if app.job_queue and GROUP_CHAT_ID != 0:
        app.job_queue.run_daily(
            scheduled_daily_9pm,
            time=datetime.time(hour=21, minute=0, tzinfo=IST),
        )
        app.job_queue.run_daily(
            scheduled_sunday_8pm,
            time=datetime.time(hour=20, minute=0, tzinfo=IST),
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
    print(f"🚀 Bot & Health Server live on port {PORT}...")
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())