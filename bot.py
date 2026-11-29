import os
import json
import time
import random
import asyncio
import datetime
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

# ================= CONFIGURATION (Render Environment Variables में सेट करें) =================
TOKEN = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
SHEET_URL = os.getenv("SHEET_WEBAPP_URL", "YOUR_GOOGLE_APPS_SCRIPT_URL")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
GROUP_CHAT_ID = int(os.getenv("GROUP_CHAT_ID", "0"))
NETLIFY_PREDICTOR_URL = os.getenv("PREDICTOR_URL", "https://your-upsssc-predictor.netlify.app")
PORT = int(os.getenv("PORT", 8080))
IST = pytz.timezone("Asia/Kolkata")
HISTORY_FILE = "user_history.json"
# ==============================================================================================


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
        q["category"] = default_cat
        q["subject"] = q.get("subject") or default_sub
        q["options"] = safe_opts
        q["answer"] = ans
        q["explanation"] = utf16_trim(q.get("explanation", ""), 190)
        cleaned.append(q)
    return cleaned


CIVIL_QUESTIONS = load_json_bank("questions.json", "Civil", "Civil Engineering")
COMPUTER_QUESTIONS = load_json_bank("computer.json", "Computer", "Computer & IT")
UPGS_QUESTIONS = load_json_bank("up_gs.json", "UP GS", "UP GS")
ALL_QUESTIONS = CIVIL_QUESTIONS + COMPUTER_QUESTIONS + UPGS_QUESTIONS

print(
    f"📚 Loaded Banks -> Civil: {len(CIVIL_QUESTIONS)} | "
    f"Computer: {len(COMPUTER_QUESTIONS)} | UP GS: {len(UPGS_QUESTIONS)}"
)

# लोकल और शीट कैश
USER_CACHE = {}        # {user_id: {"name": str, "correct": int, "wrong": int, "total": int, "time_sec": float}}
USER_HISTORY = {}      # {str(user_id): [ {date, type, score, correct, wrong, total, time_sec, acc}, ... ]}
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
        ["🎯 Rank Predictor", "ℹ️ Help & Menu"],
    ],
    resize_keyboard=True,
)


# -------------------- GROUP ADMIN CHECK --------------------
async def is_chat_admin(chat_id: int, chat_type: str, user_id: int, context: ContextTypes.DEFAULT_TYPE, sender_chat=None) -> bool:
    """DM में सबको अनुमति; ग्रुप में केवल Group Admins और Bot Admin को अनुमति"""
    if chat_type == "private":
        return True
    if ADMIN_ID != 0 and user_id == ADMIN_ID:
        return True
    if sender_chat and sender_chat.id == chat_id:
        return True
    if user_id == 1087968824:  # Anonymous Group Admin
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
        f"अपनी अनलिमिटेड प्रैक्टिस के लिए मुझे DM करें 👉 @{bot_user}"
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
    raw = q["question"].strip()
    subj = q.get("subject", "General")
    if not raw.startswith("["):
        raw = f"[{subj}] {raw}"
    full = f"{prefix}{raw}" if prefix else raw
    return utf16_trim(full, 285)


async def safe_send_poll(bot, chat_id: int, pool: list, q: dict, prefix: str = "", open_period: int = None, reply_markup=None):
    """लंबाई या फॉर्मेट एरर होने पर स्वतः दूसरे सवाल से री-ट्राय करता है ताकि बॉट क्रैश न हो"""
    candidates = [q] + (random.sample(pool, min(4, len(pool))) if pool else [])
    for cand in candidates:
        try:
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
    """65 Civil + 20 UP GS + 15 Computer = 100 प्रश्नों का पेपर तैयार करता है"""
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
            "• रोज़ रात *9:00 PM* पर Daily Live Quiz\n"
            "• हर *रविवार रात 8:00 PM* पर *100 प्रश्नों का Sunday Grand Exam*\n"
            "• ग्रुप में केवल *Admin* `/mock`, `/sunday`, `/subject`, `/quiz` चालू कर सकते हैं और `/stop` से बंद कर सकते हैं।\n"
            "• अपनी पर्सनल प्रैक्टिस और Improvement रिकॉर्ड के लिए मुझे DM करें।",
            parse_mode="Markdown",
        )
        return

    text = (
        f"🙏 नमस्ते *{user.first_name}*!\n\n"
        "*The Professor — UPSSSC JE Complete Preparation Bot* में आपका स्वागत है।\n\n"
        f"🏗️ Civil Engineering: *{len(CIVIL_QUESTIONS):,}* प्रश्न\n"
        f"💻 Computer & IT: *{len(COMPUTER_QUESTIONS):,}* प्रश्न\n"
        f"🗺️ UP GS: *{len(UPGS_QUESTIONS):,}* प्रश्न\n"
        f"🔥 Sunday Grand Exam: *65 Civil + 20 UP GS + 15 Computer (100 Q)*\n\n"
        "👇 नीचे से कोई भी विकल्प चुनें या कमांड इस्तेमाल करें:"
    )
    await update.message.reply_text(text, reply_markup=MAIN_KEYBOARD, parse_mode="Markdown")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "🧭 *सभी सक्रिय कमांड्स और फीचर्स*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• `/start` — मुख्य मेनू खोलें\n"
        "• `/subject` — Subject-wise प्रैक्टिस (Terminate बटन के साथ)\n"
        "• `/quiz` या `/daily` — तुरंत मिक्स क्विज़ प्रश्न\n"
        "• `/mock` — 15 प्रश्नों का तेज़ Live Mock Test\n"
        "• `/sunday` — 100 प्रश्नों का पूरा UPSSSC JE पेपर (65+20+15)\n"
        "• `/stop` — चलता हुआ टेस्ट तुरंत बंद करें (ग्रुप में केवल Admin)\n"
        "• `/leaderboard` — Toppers रैंकिंग (सही, गलत और समय सहित)\n"
        "• `/score` या `/history` — आपका स्कोर व पिछली परीक्षाओं में सुधार\n"
        "• `/help` — सभी कमांड्स की सूची"
    )
    await update.message.reply_text(msg, reply_markup=MAIN_KEYBOARD if update.effective_chat.type == "private" else None, parse_mode="Markdown")


async def cmd_subject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sender_chat = update.effective_message.sender_chat if update.effective_message else None
    if not await is_chat_admin(update.effective_chat.id, update.effective_chat.type, update.effective_user.id, context, sender_chat):
        await reject_non_admin_group(update, context)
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

    if not ALL_QUESTIONS:
        return
    q = random.choice(ALL_QUESTIONS)
    btns = InlineKeyboardMarkup(
        [[InlineKeyboardButton("➡️ अगला मिक्स सवाल (Next MCQ)", callback_data="rand_next")]]
    )
    sent, used_q = await safe_send_poll(
        context.bot,
        update.effective_chat.id,
        ALL_QUESTIONS,
        q,
        reply_markup=btns,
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
        lines.append(
            f"{badge} *{u['name']}* — `{net:.2f}` अंक | ✅{c} ❌{w} | ⏱️{tm}"
        )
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
    await update.message.reply_text(
        f"📊 *Admin Dashboard*\n\n"
        f"👥 कुल रजिस्टर्ड छात्र: *{len(USER_CACHE)}*\n"
        f"🏗️ Civil प्रश्न: *{len(CIVIL_QUESTIONS):,}*\n"
        f"💻 Computer प्रश्न: *{len(COMPUTER_QUESTIONS):,}*\n"
        f"🗺️ UP GS प्रश्न: *{len(UPGS_QUESTIONS):,}*\n"
        f"📚 कुल प्रश्न बैंक: *{len(ALL_QUESTIONS):,}*",
        parse_mode="Markdown",
    )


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


# -------------------- MENU HANDLER --------------------
async def handle_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    if update.effective_chat.type != "private":
        return

    text = update.message.text.strip()

    if context.user_data.get("awaiting_rank_input"):
        context.user_data["awaiting_rank_input"] = False
        await calculate_upsssc_rank(update, text)
        return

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
    elif text == "🎯 Rank Predictor":
        context.user_data["awaiting_rank_input"] = True
        await update.message.reply_text(
            "🎯 *UPSSSC JE Civil Rank Predictor*\n\n"
            "अपने अंक (100 में से) और कैटेगरी लिखकर भेजें:\n"
            "• उदाहरण: `62.5 OBC` या `65.25 UR` या `56.5 SC FEMALE`",
            parse_mode="Markdown",
        )
    elif text == "ℹ️ Help & Menu":
        await cmd_help(update, context)


# -------------------- SUBJECT-WISE & TERMINATE CALLBACKS --------------------
async def send_subject_question(chat_id: int, user_id: int, user_name: str, cat: str, subject: str, context: ContextTypes.DEFAULT_TYPE):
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

    controls = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➡️ अगला सवाल (Next)", callback_data=f"sub_{cat}|{subject}"),
                InlineKeyboardButton("🛑 Terminate Test", callback_data="term_subject"),
            ]
        ]
    )

    sent_poll, used_q = await safe_send_poll(
        context.bot,
        chat_id,
        pool,
        q,
        prefix=f"Q{q_num} ",
        reply_markup=controls,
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

    # ग्रुप में केवल Admin ही इनलाइन क्विज़ बटन दबा सकें
    if chat.type != "private":
        if not await is_chat_admin(chat_id, chat.type, user.id, context):
            await query.answer(
                "⛔ ग्रुप में केवल Admin ही क्विज़ कंट्रोल कर सकते हैं। प्रैक्टिस के लिए बॉट को DM करें!",
                show_alert=True,
            )
            return

    await query.answer()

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
        await send_subject_question(chat_id, user.id, user.first_name, cat, subject, context)

    elif data == "rand_next":
        if not ALL_QUESTIONS:
            return
        q = random.choice(ALL_QUESTIONS)
        btns = InlineKeyboardMarkup(
            [[InlineKeyboardButton("➡️ अगला मिक्स सवाल (Next MCQ)", callback_data="rand_next")]]
        )
        sent, used_q = await safe_send_poll(
            context.bot,
            chat_id,
            ALL_QUESTIONS,
            q,
            reply_markup=btns,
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
    if mode == "sunday":
        test_qs = build_sunday_100_paper()
        title = "🔥 SUNDAY GRAND LIVE EXAM (UPSSSC JE PATTERN)"
        pattern_line = "📊 पैटर्न: *65 Civil + 20 UP GS + 15 Computer = 100 प्रश्न*"
        wait_sec = 22
        exam_label = "Sunday Grand Exam (100Q)"
    else:
        test_qs = random.sample(ALL_QUESTIONS, min(15, len(ALL_QUESTIONS)))
        title = "🚨 UPSSSC JE LIVE MOCK TEST"
        pattern_line = f"📌 कुल प्रश्न: *{len(test_qs)}* (Civil + UP GS + Computer मिक्स)"
        wait_sec = 25
        exam_label = "Live Mock Test (15Q)"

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

    for idx, q in enumerate(test_qs, 1):
        if LIVE_TESTS.get(chat_id, {}).get("stop_flag"):
            break

        sent_poll, used_q = await safe_send_poll(
            context.bot,
            chat_id,
            ALL_QUESTIONS,
            q,
            prefix=f"Q{idx}/{len(test_qs)} ",
            open_period=wait_sec,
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
        return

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


# -------------------- UPSSSC JE RANK PREDICTOR --------------------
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
        dept = "UP PWD / Irrigation / RED"
    elif cat == "UR":
        if marks >= 66.5:
            status, dept = "✅ Safe for Final Selection & UP PWD", "UP PWD / Irrigation"
        elif marks >= 63.0:
            status, dept = "✅ Strong Final Selection Chance", "RED / Irrigation / Jal Nigam"
        elif marks >= 59.5:
            status, dept = "🟡 DV Call Expected (Borderline)", "Jal Nigam / Minor Dept"
        else:
            status, dept = "🟠 DV Call Possible — आगामी भर्ती की तैयारी जारी रखें", "आगामी UPSSSC JE भर्ती"
    elif cat in ["OBC", "EWS"]:
        if marks >= 64.5:
            status, dept = "✅ Safe for Final Selection & UP PWD", "UP PWD / RED"
        elif marks >= 61.0:
            status, dept = "✅ Strong Final Selection Chance", "RED / Irrigation / Jal Nigam"
        elif marks >= 57.5:
            status, dept = "🟡 DV Call Expected (Borderline)", "Jal Nigam / Parishad / Nigam"
        else:
            status, dept = "🟠 DV Call Possible — आगामी भर्ती की तैयारी जारी रखें", "आगामी UPSSSC JE भर्ती"
    elif cat == "SC":
        if marks >= 57.5:
            status, dept = "✅ Safe for Final Selection & Top Dept", "UP PWD / RED / Irrigation"
        elif marks >= 53.5:
            status, dept = "✅ Strong Final Selection Chance", "Irrigation / Jal Nigam / RED"
        else:
            status, dept = "🟡 DV Call / Borderline", "आगामी UPSSSC JE भर्ती"
    else:
        if marks >= 49.0:
            status, dept = "✅ Safe for Final Selection", "UP PWD / Irrigation / Jal Nigam"
        else:
            status, dept = "🟡 DV Call Possible", "आगामी UPSSSC JE भर्ती"

    reply = (
        f"🎯 *UPSSSC JE Civil (4612 Posts) विश्लेषण*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📝 स्कोर: *{marks} / 100*\n"
        f"🏷️ कैटेगरी: *{cat} {horiz}*\n"
        f"🏅 अनुमानित ओवरऑल रैंक: *~{est_rank:,}*\n"
        f"📌 स्थिति: *{status}*\n"
        f"🏛️ संभावित विभाग: *{dept}*"
    )
    btn = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🌐 Open Detailed Rank Predictor Web", url=NETLIFY_PREDICTOR_URL)]]
    )
    await update.message.reply_text(reply, reply_markup=btn, parse_mode="Markdown")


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

    app = ApplicationBuilder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", cmd_help))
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
    app.add_handler(CommandHandler("livetest", admin_livetest))
    app.add_handler(CommandHandler("sundaylive", admin_sundaylive))
    app.add_handler(CommandHandler("broadcast", admin_broadcast))

    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(PollAnswerHandler(handle_poll_answer))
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