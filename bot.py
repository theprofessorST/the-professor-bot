import os
import io
import json
import random
import asyncio
import datetime
import time
import logging
import html
import hashlib
import struct
import zlib
import urllib.parse
from typing import Dict, List, Optional, Set, Tuple
import pytz
import aiohttp
from aiohttp import web
from telegram import (
    Update,
    BotCommand,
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
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logger = logging.getLogger("professor_je_bot")

# ================= CONFIGURATION (Render Environment Variables) =================
TOKEN = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
SHEET_URL = os.getenv("SHEET_WEBAPP_URL", "YOUR_GOOGLE_APPS_SCRIPT_URL").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip() or "0")
RAW_GROUP_IDS = os.getenv("GROUP_CHAT_ID", "") or os.getenv("GROUP_CHAT_IDS", "")
NETLIFY_PREDICTOR_URL = os.getenv("PREDICTOR_URL", "https://your-upsssc-predictor.netlify.app")
PORT = int(os.getenv("PORT", 8080))
IST = pytz.timezone("Asia/Kolkata")
QUESTIONS_FILE = "questions.json"
GROUPS_FILE = "active_groups.json"
SEEN_HISTORY_FILE = "seen_history.json"
TMP_PDF_DIR = "/tmp/professor_docs"

# Anti-Repeat Cooldown (default 3 days = 72 hours; never repeats same day!)
REPEAT_COOLDOWN_DAYS = float(os.getenv("REPEAT_COOLDOWN_DAYS", "3"))
REPEAT_COOLDOWN_SEC = max(24.0, REPEAT_COOLDOWN_DAYS * 24.0) * 3600.0
SAME_DAY_BLOCK_SEC = 24.0 * 3600.0

# Background Pre-Loader settings
PRELOAD_MIN_CIVIL = int(os.getenv("PRELOAD_MIN_CIVIL", "8"))
PRELOAD_MIN_COMPUTER = int(os.getenv("PRELOAD_MIN_COMPUTER", "20"))
PRELOAD_MIN_UPGS = int(os.getenv("PRELOAD_MIN_UPGS", "14"))
PRELOAD_BATCH_SIZE = int(os.getenv("PRELOAD_BATCH_SIZE", "8"))
PRELOAD_SLEEP_SEC = float(os.getenv("PRELOAD_SLEEP_SEC", "6.0"))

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
USE_WEBHOOK = os.getenv("USE_WEBHOOK", "true").strip().lower() in ("1", "true", "yes", "on")
WEBHOOK_PATH = "/webhook"
WEBHOOK_SECRET = (
    os.getenv("WEBHOOK_SECRET", "").strip()
    or hashlib.sha256(f"prof-je-wh:{TOKEN}".encode("utf-8")).hexdigest()[:32]
)
RUNTIME_MODE = "Starting"

# Default Per-Group Timings (Override anytime per group via /setdaily & /setsunday or Group_Schedules Sheet)
DEFAULT_DAILY_TIME = os.getenv("DEFAULT_DAILY_TIME", "21:00").strip()
DEFAULT_SUNDAY_TIME = os.getenv("DEFAULT_SUNDAY_TIME", "19:00").strip()

# Exam Schedule Distributions
DAILY_MCQ_SPEC = {"civil": 12, "computer": 5, "upgs": 8, "neg_mark": 0.0, "title": "DAILY MCQ TEST (25Q)"}
SUNDAY_MOCK_SPEC = {"civil": 65, "computer": 15, "upgs": 20, "neg_mark": 0.25, "title": "SUNDAY GRAND MOCK TEST (100Q)"}

COMPUTER_SUBJECT = "Computer Knowledge"
UP_GS_SUBJECTS = {"UP General Knowledge", "UP Current Affairs", "Current Affairs", "General Studies"}
# ================================================================================

os.makedirs(TMP_PDF_DIR, exist_ok=True)


# ==================== PURE-PYTHON OFFLINE QR CODE PNG GENERATOR ====================
_QR_M_SPECS = {
    1:  (26,  10, 1, 16, 0,  0, []),
    2:  (44,  16, 1, 28, 0,  0, [6, 18]),
    3:  (70,  26, 1, 44, 0,  0, [6, 22]),
    4:  (100, 18, 2, 32, 0,  0, [6, 26]),
    5:  (134, 24, 2, 43, 0,  0, [6, 30]),
    6:  (172, 16, 4, 27, 0,  0, [6, 34]),
    7:  (196, 18, 4, 31, 0,  0, [6, 22, 38]),
    8:  (242, 22, 2, 38, 2, 39, [6, 24, 42]),
    9:  (292, 22, 3, 36, 2, 37, [6, 26, 46]),
    10: (346, 26, 4, 43, 1, 44, [6, 28, 50]),
}
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x_gf = 1
for _idx_gf in range(255):
    _GF_EXP[_idx_gf] = _x_gf
    _GF_LOG[_x_gf] = _idx_gf
    _x_gf <<= 1
    if _x_gf & 0x100:
        _x_gf ^= 0x11D
for _idx_gf in range(255, 512):
    _GF_EXP[_idx_gf] = _GF_EXP[_idx_gf - 255]


def _gf_mul(a: int, b: int) -> int:
    return 0 if (a == 0 or b == 0) else _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_encode(data: List[int], ec_len: int) -> List[int]:
    poly = [1]
    for i in range(ec_len):
        nxt = [0] * (len(poly) + 1)
        factor = _GF_EXP[i]
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, factor)
        poly = nxt
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(poly)):
                rem[i + j] ^= _gf_mul(poly[j], coef)
    return rem[len(data):]


def _bch_format(data5: int) -> int:
    v = data5 << 10
    for i in range(4, -1, -1):
        if v & (1 << (i + 10)):
            v ^= 0x537 << i
    return ((data5 << 10) | v) ^ 0x5412


def _bch_version(ver: int) -> int:
    v = ver << 12
    for i in range(5, -1, -1):
        if v & (1 << (i + 12)):
            v ^= 0x1F25 << i
    return (ver << 12) | v


def _make_qr_matrix(text: str) -> List[List[int]]:
    payload = text.encode("utf-8")
    ver = None
    for v in range(1, 11):
        _, _, b1, d1, b2, d2, _ = _QR_M_SPECS[v]
        total_data = b1 * d1 + b2 * d2
        cc_bits = 8 if v <= 9 else 16
        if 4 + cc_bits + 8 * len(payload) <= total_data * 8:
            ver = v
            break
    if ver is None:
        raise ValueError("QR payload too long")

    _, ec_len, b1, d1, b2, d2, aligns = _QR_M_SPECS[ver]
    total_data = b1 * d1 + b2 * d2
    cc_bits = 8 if ver <= 9 else 16

    bits: List[int] = []

    def push_bits(val: int, count: int):
        for sh in range(count - 1, -1, -1):
            bits.append((val >> sh) & 1)

    push_bits(0b0100, 4)
    push_bits(len(payload), cc_bits)
    for byte in payload:
        push_bits(byte, 8)
    push_bits(0, min(4, total_data * 8 - len(bits)))
    while len(bits) % 8 != 0:
        bits.append(0)

    data_bytes = []
    for i in range(0, len(bits), 8):
        b = 0
        for j in range(8):
            b = (b << 1) | bits[i + j]
        data_bytes.append(b)

    pad_cycle = (0xEC, 0x11)
    p_idx = 0
    while len(data_bytes) < total_data:
        data_bytes.append(pad_cycle[p_idx & 1])
        p_idx += 1

    data_blocks, ec_blocks = [], []
    offset = 0
    for _ in range(b1):
        blk = data_bytes[offset:offset + d1]
        offset += d1
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_len))
    for _ in range(b2):
        blk = data_bytes[offset:offset + d2]
        offset += d2
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_len))

    codewords = []
    max_d = max(len(b) for b in data_blocks)
    for i in range(max_d):
        for blk in data_blocks:
            if i < len(blk):
                codewords.append(blk[i])
    for i in range(ec_len):
        for blk in ec_blocks:
            codewords.append(blk[i])

    bitstream = [(cw >> sh) & 1 for cw in codewords for sh in range(7, -1, -1)]

    size = 17 + 4 * ver
    grid = [[0] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: int):
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = val
            is_func[r][c] = True

    def place_finder(top: int, left: int):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    dark = dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                    set_func(r, c, 1 if dark else 0)
                else:
                    set_func(r, c, 0)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    for ar in aligns:
        for ac in aligns:
            if (ar == 6 and ac == 6) or (ar == 6 and ac == size - 7) or (ar == size - 7 and ac == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_func(ar + dr, ac + dc, 1 if max(abs(dr), abs(dc)) != 1 else 0)

    for i in range(8, size - 8):
        val = 1 if i % 2 == 0 else 0
        if not is_func[6][i]:
            set_func(6, i, val)
        if not is_func[i][6]:
            set_func(i, 6, val)

    set_func(4 * ver + 9, 8, 1)
    for i in range(9):
        if not is_func[8][i]:
            set_func(8, i, 0)
        if not is_func[i][8]:
            set_func(i, 8, 0)
    for i in range(8):
        if not is_func[8][size - 1 - i]:
            set_func(8, size - 1 - i, 0)
        if not is_func[size - 1 - i][8]:
            set_func(size - 1 - i, 8, 0)

    if ver >= 7:
        vbits = _bch_version(ver)
        for i in range(18):
            bit = (vbits >> i) & 1
            r, c = i // 3, size - 11 + (i % 3)
            set_func(r, c, bit)
            set_func(c, r, bit)

    b_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        for r in (range(size - 1, -1, -1) if upward else range(size)):
            for dc in (0, -1):
                c = col + dc
                if not is_func[r][c]:
                    grid[r][c] = bitstream[b_idx] if b_idx < len(bitstream) else 0
                    b_idx += 1
        upward = not upward
        col -= 2

    masks = [
        lambda r, c: (r + c) % 2 == 0,
        lambda r, c: r % 2 == 0,
        lambda r, c: c % 3 == 0,
        lambda r, c: (r + c) % 3 == 0,
        lambda r, c: (r // 2 + c // 3) % 2 == 0,
        lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
        lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
        lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
    ]

    def write_format(mat, mask_id: int):
        fmt = _bch_format((0b00 << 3) | mask_id)
        for i in range(6):
            mat[8][i] = (fmt >> (14 - i)) & 1
        mat[8][7] = (fmt >> 8) & 1
        mat[8][8] = (fmt >> 7) & 1
        mat[7][8] = (fmt >> 6) & 1
        for i in range(6):
            mat[5 - i][8] = (fmt >> (5 - i)) & 1
        for i in range(8):
            mat[8][size - 1 - i] = (fmt >> i) & 1
        for i in range(7):
            mat[size - 7 + i][8] = (fmt >> (14 - i)) & 1

    def penalty(mat) -> int:
        score = 0
        for r in range(size):
            rv, rl = mat[r][0], 1
            for c in range(1, size):
                if mat[r][c] == rv:
                    rl += 1
                else:
                    if rl >= 5:
                        score += 3 + (rl - 5)
                    rv, rl = mat[r][c], 1
            if rl >= 5:
                score += 3 + (rl - 5)
        for c in range(size):
            rv, rl = mat[0][c], 1
            for r in range(1, size):
                if mat[r][c] == rv:
                    rl += 1
                else:
                    if rl >= 5:
                        score += 3 + (rl - 5)
                    rv, rl = mat[r][c], 1
            if rl >= 5:
                score += 3 + (rl - 5)
        for r in range(size - 1):
            for c in range(size - 1):
                v = mat[r][c]
                if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                    score += 3
        dark = sum(sum(row) for row in mat)
        score += (abs((dark * 100 // (size * size)) - 50) // 5) * 10
        return score

    best_mat, best_pen = None, 10**9
    for m_id, m_fn in enumerate(masks):
        cand = [row[:] for row in grid]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and m_fn(r, c):
                    cand[r][c] ^= 1
        write_format(cand, m_id)
        p = penalty(cand)
        if p < best_pen:
            best_pen, best_mat = p, cand
    return best_mat


def generate_qr_png_bytes(text: str, scale: int = 10, border: int = 4) -> bytes:
    mat = _make_qr_matrix(text)
    n = len(mat)
    img_size = (n + 2 * border) * scale
    raw_rows = []
    white_row = bytes([0] + [255] * img_size)
    for _ in range(border * scale):
        raw_rows.append(white_row)
    for r in range(n):
        row_pixels = bytearray([0])
        row_pixels.extend([255] * (border * scale))
        for c in range(n):
            row_pixels.extend([0 if mat[r][c] else 255] * scale)
        row_pixels.extend([255] * (border * scale))
        row_bytes = bytes(row_pixels)
        for _ in range(scale):
            raw_rows.append(row_bytes)
    for _ in range(border * scale):
        raw_rows.append(white_row)

    def png_chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", img_size, img_size, 8, 0, 0, 0, 0)
    idat = zlib.compress(b"".join(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", idat)
        + png_chunk(b"IEND", b"")
    )
# ==================================================================================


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


def normalize_time_str(raw: str) -> Optional[str]:
    """Parses HH:MM (24-hour) or 'off'. Returns normalized 'HH:MM' or 'OFF', else None."""
    val = str(raw or "").strip().upper()
    if val in ("OFF", "NONE", "DISABLE", "0", "NO"):
        return "OFF"
    if ":" not in val:
        return None
    parts = val.split(":", 1)
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    hh, mm = int(parts[0]), int(parts[1])
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return f"{hh:02d}:{mm:02d}"
    return None


ENV_GROUP_IDS = _parse_group_ids(RAW_GROUP_IDS)
GROUP_CONFIGS: Dict[int, dict] = {}


def _ensure_group_config(gid: int, default_active: bool = True, name: str = "") -> dict:
    if gid not in GROUP_CONFIGS:
        GROUP_CONFIGS[gid] = {
            "name": name,
            "active": default_active,
            "daily_time": DEFAULT_DAILY_TIME,
            "sunday_time": DEFAULT_SUNDAY_TIME,
            "allow_subject": False,
        }
    elif name and not GROUP_CONFIGS[gid].get("name"):
        GROUP_CONFIGS[gid]["name"] = name
    return GROUP_CONFIGS[gid]


def _init_local_groups():
    for gid in ENV_GROUP_IDS:
        _ensure_group_config(gid, default_active=True)
    if os.path.exists(GROUPS_FILE):
        try:
            with open(GROUPS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                if isinstance(saved, dict) and "configs" in saved:
                    for gid_str, cfg in saved["configs"].items():
                        try:
                            gid = int(gid_str)
                            GROUP_CONFIGS[gid] = {
                                "name": str(cfg.get("name", "")),
                                "active": bool(cfg.get("active", True)),
                                "daily_time": normalize_time_str(cfg.get("daily_time", DEFAULT_DAILY_TIME)) or DEFAULT_DAILY_TIME,
                                "sunday_time": normalize_time_str(cfg.get("sunday_time", DEFAULT_SUNDAY_TIME)) or DEFAULT_SUNDAY_TIME,
                                "allow_subject": bool(cfg.get("allow_subject", False)),
                            }
                        except ValueError:
                            continue
        except Exception as e:
            logger.warning(f"Local groups load error: {e}")


def _save_local_groups():
    try:
        tmp = f"{GROUPS_FILE}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"configs": {str(k): v for k, v in GROUP_CONFIGS.items()}}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, GROUPS_FILE)
    except Exception as e:
        logger.warning(f"Local groups save error: {e}")


def get_active_group_ids() -> Set[int]:
    return {gid for gid, cfg in GROUP_CONFIGS.items() if cfg.get("active", False)}


def is_group_active(gid: int) -> bool:
    return bool(GROUP_CONFIGS.get(gid, {}).get("active", False))


def is_group_subject_allowed(gid: int) -> bool:
    return bool(GROUP_CONFIGS.get(gid, {}).get("allow_subject", False))


_init_local_groups()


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

USER_CACHE: Dict[int, dict] = {}
VIP_CACHE: Dict[int, dict] = {}
BLOCKED_SIGS: Set[str] = set()
DAILY_USAGE: Dict[int, dict] = {}
SEEN_HISTORY: Dict[str, Dict[str, float]] = {}  # {scope_key: {q_sig: epoch_ts}}
USER_LANG: Dict[int, str] = {}
SUBJECT_SESSIONS: Dict[Tuple[int, int], dict] = {}
ACTIVE_POLLS: Dict[str, dict] = {}
LIVE_TESTS: Dict[int, dict] = {}
REFILL_LOCKS: Dict[Tuple[str, str], asyncio.Lock] = {}
SCHEDULE_FIRED: Dict[Tuple[int, str], str] = {}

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


# -------------------- 3-DAY (72-HOUR) ANTI-REPEAT COOLDOWN ENGINE --------------------
def _load_seen_history():
    global SEEN_HISTORY
    if not os.path.exists(SEEN_HISTORY_FILE):
        return
    try:
        with open(SEEN_HISTORY_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return
        cutoff = time.time() - REPEAT_COOLDOWN_SEC
        cleaned: Dict[str, Dict[str, float]] = {}
        for scope, rec in raw.items():
            if not isinstance(rec, dict):
                continue
            valid = {sig: float(ts) for sig, ts in rec.items() if float(ts) > cutoff}
            if valid:
                cleaned[str(scope)] = valid
        SEEN_HISTORY = cleaned
    except Exception as e:
        logger.warning(f"Seen history load error: {e}")


def _save_seen_history():
    try:
        cutoff = time.time() - REPEAT_COOLDOWN_SEC
        compact: Dict[str, Dict[str, float]] = {}
        for scope, rec in list(SEEN_HISTORY.items()):
            valid = {sig: ts for sig, ts in rec.items() if ts > cutoff}
            if valid:
                compact[scope] = valid
            else:
                SEEN_HISTORY.pop(scope, None)
        tmp = f"{SEEN_HISTORY_FILE}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(compact, f)
        os.replace(tmp, SEEN_HISTORY_FILE)
    except Exception as e:
        logger.warning(f"Seen history save error: {e}")


def _scope_key(chat_id: int, user_id: int, is_group: bool) -> str:
    return f"g_{chat_id}" if is_group else f"u_{user_id}"


def _last_seen_ts(scope: str, sig: str) -> float:
    return float(SEEN_HISTORY.get(scope, {}).get(sig, 0.0))


def is_in_cooldown(scope: str, sig: str, window_sec: float = REPEAT_COOLDOWN_SEC) -> bool:
    ts = _last_seen_ts(scope, sig)
    if ts <= 0.0:
        return False
    return (time.time() - ts) < window_sec


def mark_question_seen(scope: str, q: dict, persist: bool = True):
    sig = _q_sig(q)
    if not sig:
        return
    now_ts = time.time()
    rec = SEEN_HISTORY.setdefault(scope, {})
    rec[sig] = now_ts
    cutoff = now_ts - REPEAT_COOLDOWN_SEC
    for old_sig in [k for k, v in rec.items() if v <= cutoff]:
        rec.pop(old_sig, None)
    if persist:
        _save_seen_history()


def _difficulty_weight(q: dict) -> float:
    diff = str(q.get("difficulty", "")).strip().lower()
    qtype = str(q.get("question_type", "")).strip().lower()
    if "hard" in diff or "tricky" in diff or "tricky" in qtype or "trap" in qtype:
        return 3.0
    if "moderate" in diff:
        return 2.0
    return 1.0


def pick_weighted_question(pool: List[dict]) -> dict:
    weights = [_difficulty_weight(q) for q in pool]
    return random.choices(pool, weights=weights, k=1)[0]


def pick_best_from_pool(pool: List[dict], scope: str) -> Tuple[Optional[dict], int, bool]:
    """
    Returns (chosen_question, fresh_count_before_pick, was_fresh_72h).
    Priority:
      1. Completely fresh (not seen in last REPEAT_COOLDOWN_DAYS, default 3 days) — weighted toward Hard/Tricky.
      2. Older than 24 hours (strictly NOT asked today) — picks oldest seen first.
      3. Last-resort fallback (only if bank refill failed & every question was asked today) — picks absolute oldest.
    """
    if not pool:
        return None, 0, False

    fresh_72h = [q for q in pool if not is_in_cooldown(scope, _q_sig(q), REPEAT_COOLDOWN_SEC)]
    if fresh_72h:
        return pick_weighted_question(fresh_72h), len(fresh_72h), True

    not_today = [q for q in pool if not is_in_cooldown(scope, _q_sig(q), SAME_DAY_BLOCK_SEC)]
    if not_today:
        not_today.sort(key=lambda q: _last_seen_ts(scope, _q_sig(q)))
        return not_today[0], 0, False

    oldest_sorted = sorted(pool, key=lambda q: _last_seen_ts(scope, _q_sig(q)))
    return oldest_sorted[0], 0, False


_load_seen_history()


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


def get_vip_qr_png_bytes(user_id: Optional[int] = None) -> bytes:
    if os.path.exists("vip_qr.png") and os.path.getsize("vip_qr.png") > 100:
        try:
            with open("vip_qr.png", "rb") as f:
                return f.read()
        except Exception:
            pass
    return generate_qr_png_bytes(build_upi_uri(user_id), scale=10, border=4)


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
            f"💳 <b>UPI Payment ID:</b> <a href=\"{esc_link}\">{esc_upi}</a> <i>(क्लिक करें)</i>\n"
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
            [InlineKeyboardButton(f"💳 Pay ₹{VIP_PRICE} (PhonePe / GPay / Paytm)", url=pay_link)]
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

    try:
        png_bytes = get_vip_qr_png_bytes(user_id=user_id)
        bio = io.BytesIO(png_bytes)
        bio.name = "vip_qr.png"
        if len(caption_html) <= 1024:
            await message.reply_photo(
                photo=bio,
                caption=caption_html,
                reply_markup=markup,
                parse_mode="HTML",
            )
        else:
            await message.reply_photo(
                photo=bio,
                caption=f"📷 <b>Scan QR to Pay ₹{VIP_PRICE} ({html.escape(UPI_ID)})</b>",
                parse_mode="HTML",
            )
            await message.reply_text(
                caption_html,
                reply_markup=markup,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        return
    except Exception as e:
        logger.warning(f"Failed sending VIP QR photo: {e}")

    await message.reply_text(
        caption_html,
        reply_markup=markup,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


# -------------------- VERIFIED GOOGLE SHEET SYNC HELPERS --------------------
async def _sheet_request(params: Dict[str, str], timeout: int = 12) -> Tuple[bool, dict, str]:
    if not SHEET_URL.startswith("http"):
        return False, {}, "SHEET_WEBAPP_URL Render Environment में सेट नहीं है।"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(SHEET_URL, params=params, timeout=timeout, allow_redirects=True) as resp:
                raw_text = await resp.text()
                if resp.status != 200:
                    return False, {}, f"HTTP {resp.status}"
                stripped = raw_text.lstrip()
                if stripped.startswith("<"):
                    return (
                        False,
                        {},
                        "Apps Script ने HTML/Login पेज लौटाया — Deploy में 'Who has access: Anyone' और '/exec' URL चेक करें।",
                    )
                data = json.loads(raw_text)
                if not isinstance(data, dict):
                    return False, {}, "Unexpected JSON response"
                if data.get("ok") is False:
                    return False, data, str(data.get("error", "Apps Script returned ok=false"))
                return True, data, "OK"
    except Exception as e:
        return False, {}, str(e)


async def sync_load_leaderboard():
    ok, data, err = await _sheet_request({"action": "get_all"})
    if not ok:
        logger.warning(f"Sheet Load Leaderboard Error: {err}")
        return
    for uid_str, info in data.items():
        if isinstance(info, dict):
            try:
                USER_CACHE[int(uid_str)] = info
            except ValueError:
                continue
    logger.info(f"Google Sheet (Leaderboard) से {len(USER_CACHE)} यूज़र्स लोड हुए।")


async def sync_load_vips() -> Tuple[bool, int, str]:
    ok, data, err = await _sheet_request({"action": "get_vips"})
    if not ok:
        logger.warning(f"Sheet Load VIPs Error: {err}")
        return False, 0, err
    VIP_CACHE.clear()
    for uid_str, info in data.items():
        if isinstance(info, dict):
            try:
                VIP_CACHE[int(uid_str)] = info
            except ValueError:
                continue
    active_cnt = sum(1 for uid in VIP_CACHE if is_vip_user(uid))
    logger.info(f"Google Sheet (VIP_Users) से {len(VIP_CACHE)} रिकॉर्ड लोड हुए ({active_cnt} सक्रिय)।")
    return True, active_cnt, "OK"


async def sync_load_blocked() -> Tuple[bool, int, str]:
    ok, data, err = await _sheet_request({"action": "get_blocked"})
    if not ok:
        logger.warning(f"Sheet Load Blocked Error: {err}")
        return False, len(BLOCKED_SIGS), err
    items = data.get("blocked", [])
    for s in items:
        cleaned = str(s or "").strip().lower()
        if cleaned:
            BLOCKED_SIGS.add(cleaned)
    _purge_blocked_from_memory()
    logger.info(f"Google Sheet (Blocked_Questions) से {len(BLOCKED_SIGS)} ब्लॉक सवाल लोड हुए।")
    return True, len(BLOCKED_SIGS), "OK"


async def sync_load_groups() -> Tuple[bool, int, str]:
    ok, data, err = await _sheet_request({"action": "get_groups"})
    if not ok:
        logger.warning(f"Sheet Load Groups Error: {err}")
        return False, len(get_active_group_ids()), err
    raw_groups = data.get("groups", {})
    if isinstance(raw_groups, dict):
        for gid_str, cfg in raw_groups.items():
            try:
                gid = int(gid_str)
                GROUP_CONFIGS[gid] = {
                    "name": str(cfg.get("name", "")),
                    "active": bool(cfg.get("active", True)),
                    "daily_time": normalize_time_str(cfg.get("daily_time", DEFAULT_DAILY_TIME)) or DEFAULT_DAILY_TIME,
                    "sunday_time": normalize_time_str(cfg.get("sunday_time", DEFAULT_SUNDAY_TIME)) or DEFAULT_SUNDAY_TIME,
                    "allow_subject": bool(cfg.get("allow_subject", False)),
                }
            except ValueError:
                continue
        _save_local_groups()
    active_cnt = len(get_active_group_ids())
    logger.info(f"Google Sheet (Group_Schedules) से {len(GROUP_CONFIGS)} ग्रुप लोड हुए ({active_cnt} सक्रिय)।")
    return True, active_cnt, "OK"


async def sync_save_group_to_sheet(gid: int) -> Tuple[bool, str]:
    cfg = _ensure_group_config(gid)
    _save_local_groups()
    ok, _, err = await _sheet_request(
        {
            "action": "save_group",
            "group_id": str(gid),
            "name": str(cfg.get("name", ""))[:80],
            "active": "YES" if cfg.get("active", False) else "NO",
            "daily_time": str(cfg.get("daily_time", DEFAULT_DAILY_TIME)),
            "sunday_time": str(cfg.get("sunday_time", DEFAULT_SUNDAY_TIME)),
            "allow_subject": "YES" if cfg.get("allow_subject", False) else "NO",
        }
    )
    if not ok:
        logger.warning(f"Group Sheet Save Error ({gid}): {err}")
    return ok, err


async def sync_block_question_to_sheet(sig: str, subject: str, question_text: str, reported_by: str) -> Tuple[bool, str]:
    BLOCKED_SIGS.add(sig)
    _purge_blocked_from_memory()
    ok, _, err = await _sheet_request(
        {
            "action": "block_question",
            "sig": sig,
            "subject": subject,
            "question": question_text[:240],
            "reported_by": reported_by[:80],
        }
    )
    if not ok:
        logger.warning(f"Block Sheet Sync Error: {err}")
    return ok, err


async def sync_add_vip_to_sheet(
    user_id: int,
    name: str,
    days: int = VIP_DAYS,
    notes: str = "UPI Verified",
) -> Tuple[str, bool, str]:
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

    ok, _, err = await _sheet_request(
        {
            "action": "add_vip",
            "user_id": str(user_id),
            "name": name,
            "plan": plan_label,
            "expiry": new_expiry,
            "status": "ACTIVE",
            "notes": notes,
        }
    )
    if not ok:
        logger.warning(f"VIP Sheet Add Error: {err}")
    return new_expiry, ok, err


async def sync_remove_vip_from_sheet(user_id: int) -> Tuple[bool, str]:
    if user_id in VIP_CACHE:
        VIP_CACHE[user_id]["status"] = "REVOKED"
    ok, _, err = await _sheet_request({"action": "remove_vip", "user_id": str(user_id)})
    if not ok:
        logger.warning(f"VIP Sheet Remove Error: {err}")
    return ok, err


async def sync_update_user(user_id: int, name: str, add_correct: int, add_total: int):
    USER_CACHE.setdefault(user_id, {"name": name, "correct": 0, "total": 0})
    USER_CACHE[user_id]["name"] = name
    USER_CACHE[user_id]["correct"] += add_correct
    USER_CACHE[user_id]["total"] += add_total

    ok, _, err = await _sheet_request(
        {
            "action": "update",
            "user_id": str(user_id),
            "name": name,
            "correct": str(add_correct),
            "total": str(add_total),
        },
        timeout=10,
    )
    if not ok:
        logger.warning(f"Leaderboard Sheet Update Error: {err}")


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
    await asyncio.sleep(3)
    logger.info("Background preloader started...")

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


# -------------------- EXAM PAPER ASSEMBLER --------------------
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


def _select_bucket_without_repeat(pool: List[dict], count: int, scope: str, diverse_subjects: bool = False) -> List[dict]:
    if not pool or count <= 0:
        return []

    fresh = [q for q in pool if not is_in_cooldown(scope, _q_sig(q), REPEAT_COOLDOWN_SEC)]
    older_24h = sorted(
        [q for q in pool if is_in_cooldown(scope, _q_sig(q), REPEAT_COOLDOWN_SEC) and not is_in_cooldown(scope, _q_sig(q), SAME_DAY_BLOCK_SEC)],
        key=lambda q: _last_seen_ts(scope, _q_sig(q)),
    )
    today_oldest = sorted(
        [q for q in pool if is_in_cooldown(scope, _q_sig(q), SAME_DAY_BLOCK_SEC)],
        key=lambda q: _last_seen_ts(scope, _q_sig(q)),
    )

    selected: List[dict] = []
    chosen_sigs: Set[str] = set()

    if diverse_subjects and fresh:
        by_sub: Dict[str, List[dict]] = {}
        for q in fresh:
            by_sub.setdefault(str(q.get("subject", "Civil")), []).append(q)
        for sub_list in by_sub.values():
            sub_list.sort(key=lambda q: (_difficulty_weight(q) + random.random()), reverse=True)
        sub_keys = list(by_sub.keys())
        random.shuffle(sub_keys)
        while len(selected) < count and sub_keys:
            next_keys = []
            for sk in sub_keys:
                if len(selected) >= count:
                    break
                if by_sub[sk]:
                    cand = by_sub[sk].pop(0)
                    sig = _q_sig(cand)
                    if sig not in chosen_sigs:
                        selected.append(cand)
                        chosen_sigs.add(sig)
                if by_sub[sk]:
                    next_keys.append(sk)
            sub_keys = next_keys
    else:
        fresh_ranked = sorted(fresh, key=lambda q: (_difficulty_weight(q) + random.random() * 1.5), reverse=True)
        for cand in fresh_ranked:
            if len(selected) >= count:
                break
            sig = _q_sig(cand)
            if sig not in chosen_sigs:
                selected.append(cand)
                chosen_sigs.add(sig)

    for fallback_list in (older_24h, today_oldest):
        if len(selected) >= count:
            break
        for cand in fallback_list:
            if len(selected) >= count:
                break
            sig = _q_sig(cand)
            if sig not in chosen_sigs:
                selected.append(cand)
                chosen_sigs.add(sig)

    return selected


async def assemble_exam_paper(
    civil_n: int,
    comp_n: int,
    upgs_n: int,
    chat_id: int = 0,
) -> Tuple[List[dict], Dict[str, int]]:
    scope = f"g_{chat_id}"
    civil_pool, comp_pool, upgs_pool = _get_bucket_pools()

    def _fresh_cnt(items: List[dict]) -> int:
        return sum(1 for q in items if not is_in_cooldown(scope, _q_sig(q), REPEAT_COOLDOWN_SEC))

    tries = 0
    while _fresh_cnt(comp_pool) < comp_n and tries < 3:
        need = min(12, max(8, comp_n - _fresh_cnt(comp_pool) + 2))
        await _silent_refill_subject("Non-Tech", COMPUTER_SUBJECT, count=need)
        civil_pool, comp_pool, upgs_pool = _get_bucket_pools()
        tries += 1

    up_cycle = ["UP General Knowledge", "UP Current Affairs", "General Studies"]
    tries = 0
    while _fresh_cnt(upgs_pool) < upgs_n and tries < 4:
        sub_pick = up_cycle[tries % len(up_cycle)]
        need = min(12, max(8, upgs_n - _fresh_cnt(upgs_pool) + 2))
        await _silent_refill_subject("Non-Tech", sub_pick, count=need)
        civil_pool, comp_pool, upgs_pool = _get_bucket_pools()
        tries += 1

    civil_subs = list(SUBJECTS_BY_CATEGORY.get("Civil", []))
    random.shuffle(civil_subs)
    tries = 0
    while _fresh_cnt(civil_pool) < civil_n and tries < 8:
        sub_pick = civil_subs[tries % len(civil_subs)]
        need = min(12, max(8, civil_n - _fresh_cnt(civil_pool)))
        await _silent_refill_subject("Civil", sub_pick, count=need)
        civil_pool, comp_pool, upgs_pool = _get_bucket_pools()
        tries += 1

    picked_civil = _select_bucket_without_repeat(civil_pool, civil_n, scope, diverse_subjects=True)
    picked_comp = _select_bucket_without_repeat(comp_pool, comp_n, scope, diverse_subjects=False)
    picked_upgs = _select_bucket_without_repeat(upgs_pool, upgs_n, scope, diverse_subjects=True)

    paper = picked_civil + picked_comp + picked_upgs
    return paper, {
        "civil": len(picked_civil),
        "computer": len(picked_comp),
        "upgs": len(picked_upgs),
        "total": len(paper),
    }


# -------------------- SHARED UI HELPERS --------------------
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


async def send_progress_report(message, user):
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
    await message.reply_text(msg, reply_markup=kb, parse_mode="Markdown")


async def send_random_mcq(message, user_id: int, chat_id: int, is_group: bool = False):
    if not is_group:
        allowed, _ = check_free_quota(user_id)
        if not allowed:
            await send_vip_offer(message, user_id=user_id, limit_reached=True)
            return

    scope = _scope_key(chat_id, user_id, is_group)
    pool = [q for q in QUESTIONS if _q_sig(q) not in BLOCKED_SIGS]
    q, fresh_cnt, was_fresh = pick_best_from_pool(pool, scope)

    if not was_fresh:
        wait_msg = await message.reply_text("⏳ नया कठिन प्रश्न तैयार हो रहा है...")
        pick_cat = random.choice(["Civil", "Civil", "Non-Tech"])
        pick_sub = random.choice(get_subjects_by_category(pick_cat))
        await _silent_refill_subject(pick_cat, pick_sub, count=DEFAULT_BATCH_SIZE)
        try:
            await wait_msg.delete()
        except Exception:
            pass
        pool = [q for q in QUESTIONS if _q_sig(q) not in BLOCKED_SIGS]
        q, fresh_cnt, was_fresh = pick_best_from_pool(pool, scope)

    if q is None:
        await message.reply_text("⚠️ अभी नेटवर्क व्यस्त है, कृपया 5 सेकंड बाद पुनः प्रयास करें।")
        return

    if fresh_cnt <= 5:
        pick_sub = random.choice(SUBJECTS_BY_CATEGORY["Civil"])
        asyncio.create_task(_silent_refill_subject("Civil", pick_sub, count=DEFAULT_BATCH_SIZE))

    mark_question_seen(scope, q)
    if not is_group and VIP_ENABLED and not is_vip_user(user_id):
        increment_daily_usage(user_id, amount=1)

    qid = _register_sent_question(q)
    lang = "bi" if is_group else get_user_lang(user_id)
    sub = q.get("subject", "Civil")
    q_text, opts, exp = format_poll_content(q, lang=lang, prefix=f"[{sub}] ")

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⚡ अगला रैंडम सवाल (Next Random)", callback_data="rand_next")],
            [InlineKeyboardButton("🚩 Report", callback_data=f"rep_{qid}")],
        ]
    )
    sent_poll = await message.reply_poll(
        question=q_text,
        options=opts,
        type=Poll.QUIZ,
        correct_option_id=int(q["correct_id"]),
        explanation=exp,
        is_anonymous=False,
        reply_markup=kb,
    )
    ACTIVE_POLLS[sent_poll.poll.id] = {
        "correct_id": int(q["correct_id"]),
        "chat_id": chat_id,
        "is_live": False,
        "is_group": is_group,
        "user_id": user_id,
        "subject": sub,
    }


# -------------------- USER & SLASH MENU COMMANDS --------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user.id not in USER_CACHE:
        asyncio.create_task(sync_update_user(user.id, user.first_name, 0, 0))

    if update.effective_chat.type != "private":
        cid = update.effective_chat.id
        if not is_group_active(cid) and not is_admin(user.id):
            return
        cfg = GROUP_CONFIGS.get(cid, {})
        d_time = cfg.get("daily_time", DEFAULT_DAILY_TIME)
        s_time = cfg.get("sunday_time", DEFAULT_SUNDAY_TIME)
        await update.message.reply_text(
            "👋 *The Professor Bot* सक्रिय है!\n"
            f"• रोज़ Daily MCQ (25Q): *{d_time} IST* (12 Civil + 5 Computer + 8 UP GS/CA)\n"
            f"• रविवार Grand Mock (100Q): *{s_time} IST* (+1 / -0.25)\n"
            "• Subject-wise MCQ (Bilingual) के लिए `/subject` चलाएं या DM करें।",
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


async def cmd_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat
    is_group = chat.type != "private"

    if is_group and not is_admin(user.id) and not is_group_subject_allowed(chat.id):
        return

    await send_random_mcq(update.message, user_id=user.id, chat_id=chat.id, is_group=is_group)


async def cmd_subject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat
    is_group = chat.type != "private"

    if is_group and not is_admin(user.id) and not is_group_subject_allowed(chat.id):
        await update.message.reply_text(
            "📚 Subject-wise MCQ के लिए मुझे प्राइवेट मैसेज (DM) करें, या ग्रुप एडमिन से `/groupsubject on` चालू करवाएं।",
            parse_mode="Markdown",
        )
        return

    await update.message.reply_text(
        f"📂 *पहले अपनी स्ट्रीम / सेक्शन चुनें:*\n_(भाषा मोड: {LANG_LABELS[get_user_lang(user.id)]})_",
        reply_markup=_build_stream_keyboard(user.id),
        parse_mode="Markdown",
    )


async def cmd_daily(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat

    if chat.type != "private":
        if not is_admin(user.id):
            await update.message.reply_text("⛔ ग्रुप में लाइव टेस्ट केवल Admin शुरू कर सकते हैं।")
            return
        await _launch_admin_exam(update, context, DAILY_MCQ_SPEC)
        return

    if is_admin(user.id) and context.args:
        await _launch_admin_exam(update, context, DAILY_MCQ_SPEC)
        return

    if LIVE_TESTS.get(chat.id, {}).get("active"):
        await update.message.reply_text("⚠️ आपका एक Mock Test पहले से चल रहा है! रोकने के लिए `/stoptest` भेजें।", parse_mode="Markdown")
        return

    allowed, _ = check_free_quota(user.id)
    if not allowed:
        await send_vip_offer(update.message, user_id=user.id, limit_reached=True)
        return

    if VIP_ENABLED and not is_vip_user(user.id):
        increment_daily_usage(user.id, amount=25)
    asyncio.create_task(run_structured_exam(chat.id, context, spec=DAILY_MCQ_SPEC, lang=get_user_lang(user.id)))


async def cmd_mock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat

    if chat.type != "private":
        if not is_admin(user.id):
            await update.message.reply_text("⛔ ग्रुप में Grand Mock केवल Admin शुरू कर सकते हैं।")
            return
        await _launch_admin_exam(update, context, SUNDAY_MOCK_SPEC)
        return

    if is_admin(user.id) and context.args:
        await _launch_admin_exam(update, context, SUNDAY_MOCK_SPEC)
        return

    if LIVE_TESTS.get(chat.id, {}).get("active"):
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
        "• *Grand Mock (100Q):* 65 Civil + 15 Computer + 20 UP GS/CA (+1 सही | -0.25 गलत)",
        reply_markup=mock_kb,
        parse_mode="Markdown",
    )


async def cmd_score(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_progress_report(update.message, update.effective_user)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = (
        "ℹ️ *The Professor — मदद एवं कमांड लिस्ट*\n\n"
        "📌 *छात्रों के लिए कमांड:*\n"
        "• `/start` — मुख्य मेनू खोलें\n"
        "• `/subject` — Subject-wise Bilingual MCQ\n"
        "• `/quiz` — तुरंत Random MCQ\n"
        "• `/daily` — Daily 25Q MCQ टेस्ट\n"
        "• `/mock` — Full Mock Test (25Q / 100Q)\n"
        "• `/score` — आपकी प्रोग्रेस और एक्यूरेसी\n"
        "• `/vip` — VIP Pass (QR और UPI पेमेंट)\n"
        "• `/stoptest` — चलता हुआ टेस्ट रोकें\n\n"
        f"💬 सहायता: {SUPPORT_USERNAME}"
    )
    if is_admin(user.id) and update.effective_chat.type == "private":
        msg += (
            "\n\n🛠️ *ADMIN कंट्रोल कमांड (बिना कोड बदले):*\n"
            "• `/sheettest` — Google Sheet सिंक की लाइव जांच\n"
            "• `/webhookinfo` — Webhook स्टेटस और पेंडिंग अपडेट्स देखें\n"
            "• `/syncsheet` — VIP + Groups + Blocked तुरंत सिंक करें\n"
            "• `/groups` या `/schedules` — सभी ग्रुप और उनके टाइम देखें\n"
            "• `/addgroup [-100xxx]` / `/removegroup [-100xxx]` — ग्रुप ON/OFF\n"
            "• `/setdaily [-100xxx] 21:30` (या `off`) — अलग-अलग ग्रुप का Daily टाइम\n"
            "• `/setsunday [-100xxx] 19:30` (या `off`) — अलग-अलग ग्रुप का Sunday टाइम\n"
            "• `/groupsubject [-100xxx] on/off` — ग्रुप में छात्रों के लिए `/subject` ON/OFF\n"
            "• `/daily -100xxx` / `/mock -100xxx` — किसी खास ग्रुप में तुरंत टेस्ट चलाएं\n"
            "• `/addvip <uid> [365]` / `/removevip <uid>` / `/viplist`\n"
            "• `/vipmode on/off` | `/stats` | `/broadcast <msg>`"
        )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def vip_info_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    user = update.effective_user
    if is_vip_user(user.id):
        exp = get_vip_expiry_str(user.id)
        kb = (
            InlineKeyboardMarkup([[InlineKeyboardButton("👁️ VIP QR & Payment Card देखें", callback_data="vip_open")]])
            if is_admin(user.id)
            else None
        )
        await update.message.reply_text(
            f"👑 *आपका VIP Pass सक्रिय है!*\n\n"
            f"• छात्र: *{user.first_name}*\n"
            f"• वैधता (Expiry): *{exp}*\n"
            f"• स्टेटस: *Unlimited Access Active* ✅",
            reply_markup=kb,
            parse_mode="Markdown",
        )
        return

    await send_vip_offer(update.message, user_id=user.id, limit_reached=False)


# -------------------- ADMIN DIAGNOSTICS, VIP & GROUP SCHEDULE COMMANDS --------------------
async def admin_sheet_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    status = await update.message.reply_text("⏳ Google Sheet कनेक्शन चेक हो रहा है...")
    ok, data, err = await _sheet_request({"action": "ping"})
    if ok:
        ver = data.get("version", "old")
        tabs = ", ".join(data.get("tabs", []))
        await status.edit_text(
            f"✅ *Google Sheet कनेक्शन 100% सफल!*\n\n"
            f"• स्क्रिप्ट वर्ज़न: *{ver}*\n"
            f"• टैब्स: `{tabs}`\n"
            f"• सर्वर टाइम: `{data.get('time_ist', '')}`",
            parse_mode="Markdown",
        )
    else:
        masked_url = (SHEET_URL[:45] + "...") if len(SHEET_URL) > 45 else SHEET_URL
        await status.edit_text(
            f"❌ *Google Sheet सिंक फेल हो रहा है!*\n\n"
            f"• कारण: `{err}`\n"
            f"• मौजूदा URL: `{masked_url}`\n\n"
            "🔧 *ठीक करने का तरीका:*\n"
            "1. Apps Script में नया `Code.gs` सेव करें।\n"
            "2. *Deploy → New deployment → Web app → Who has access: Anyone* चुनें।\n"
            "3. `/exec` वाला URL Render → Environment → `SHEET_WEBAPP_URL` में सेव करें।",
            parse_mode="Markdown",
        )


async def admin_webhook_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    try:
        info = await context.bot.get_webhook_info()
        wh_url = info.url or "(Not Set — Polling Mode)"
        last_err = info.last_error_message or "None ✅"
        await update.message.reply_text(
            f"🌐 *Webhook Status Report*\n\n"
            f"• मोड: *{RUNTIME_MODE}*\n"
            f"• URL: `{wh_url}`\n"
            f"• पेंडिंग अपडेट्स: *{info.pending_update_count}*\n"
            f"• आखिरी एरर: `{last_err}`",
            parse_mode="Markdown",
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Webhook जानकारी नहीं मिल सकी: `{e}`", parse_mode="Markdown")


async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.warning(f"Handled bot exception: {context.error}")


async def admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID != 0 and update.effective_user.id != ADMIN_ID:
        return
    civil_pool, comp_pool, upgs_pool = _get_bucket_pools()
    loaded_subs = len(set(q.get("subject", "") for q in QUESTIONS if q.get("subject")))
    active_vips = sum(1 for uid in VIP_CACHE if is_vip_user(uid))
    active_grps = get_active_group_ids()
    await update.message.reply_text(
        f"📊 *Admin Dashboard*\n\n"
        f"🌐 कनेक्शन मोड: *{RUNTIME_MODE}*\n"
        f"👥 कुल रजिस्टर्ड छात्र: *{len(USER_CACHE)}*\n"
        f"👑 सक्रिय VIP छात्र: *{active_vips}* (₹{VIP_PRICE}/{VIP_DAYS}D)\n"
        f"🔒 VIP लॉक मोड: *{'ON' if VIP_ENABLED else 'OFF'}* (फ्री: {FREE_DAILY_LIMIT}/दिन)\n"
        f"📢 सक्रिय ग्रुप: *{len(active_grps)}*\n"
        f"📚 प्री-लोडेड विषय: *{loaded_subs}*\n"
        f"🏗️ Civil स्टॉक: *{len(civil_pool):,}*\n"
        f"💻 Computer स्टॉक: *{len(comp_pool):,}*\n"
        f"🗺️ UP GS & CA स्टॉक: *{len(upgs_pool):,}*\n"
        f"🔥 Hard/Tricky सवाल: *{sum(1 for q in QUESTIONS if str(q.get('difficulty', '')).lower() == 'hard'):,}*\n"
        f"🔁 रिपीट कूलडाउन: *{int(REPEAT_COOLDOWN_DAYS)} दिन* (एक ही दिन में 0 रिपीट)\n"
        f"🚫 ब्लॉक सवाल: *{len(BLOCKED_SIGS)}*",
        parse_mode="Markdown",
    )


async def admin_sync_bank(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global QUESTIONS
    if not is_admin(update.effective_user.id):
        return
    save_bank([], QUESTIONS_FILE, overwrite=True)
    QUESTIONS = []
    SEEN_HISTORY.clear()
    _save_seen_history()
    asyncio.create_task(background_preloader())
    await update.message.reply_text("✅ पुराना स्टॉक साफ़ हो गया। बैकग्राउंड में सभी विषयों के नए *Hard & Tricky* बाइलिंगुअल प्रश्न लोड शुरू हो गए हैं।", parse_mode="Markdown")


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
    expiry, synced, sync_err = await sync_add_vip_to_sheet(target_uid, target_name, days=days, notes="Admin Manual")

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

    sheet_note = "✅ `VIP_Users` शीट में सिंक हो गया!" if synced else f"⚠️ बॉट मेमोरी में VIP चालू है, लेकिन शीट सिंक फेल हुआ: `{sync_err}` (`/sheettest` चलाएं)"
    await update.message.reply_text(
        f"✅ VIP एक्टिवेट हो गया!\n"
        f"• User ID: `{target_uid}` ({target_name})\n"
        f"• वैधता: *{expiry}* ({_vip_duration_label(days)})\n"
        f"• शीट स्टेटस: {sheet_note}",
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

    synced, err = await sync_remove_vip_from_sheet(target_uid)
    note = "`VIP_Users` शीट में अपडेट हो गया।" if synced else f"शीट सिंक एरर: `{err}`"
    await update.message.reply_text(
        f"⛔ User `{target_uid}` का VIP स्टेटस *REVOKED* कर दिया गया। ({note})",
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


async def admin_sync_all_sheets(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    ok_v, active_vips, err_v = await sync_load_vips()
    ok_b, blk_cnt, err_b = await sync_load_blocked()
    ok_g, active_grps, err_g = await sync_load_groups()
    if ok_v and ok_b and ok_g:
        await update.message.reply_text(
            f"🔄 *Google Sheet पूरा सिंक सफल!*\n"
            f"• 👑 सक्रिय VIP: *{active_vips}*\n"
            f"• 📢 सक्रिय ग्रुप/शेड्यूल: *{active_grps}*\n"
            f"• 🚫 ब्लॉक सवाल: *{blk_cnt}*",
            parse_mode="Markdown",
        )
    else:
        await update.message.reply_text(
            f"⚠️ *सिंक में समस्या आई:*\n"
            f"• VIP: `{'OK' if ok_v else err_v}`\n"
            f"• Groups: `{'OK' if ok_g else err_g}`\n"
            f"• Blocked: `{'OK' if ok_b else err_b}`\n\n"
            "विस्तार से जांचने के लिए `/sheettest` चलाएं।",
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


# -------------------- PER-GROUP DYNAMIC SCHEDULER & ACCESS COMMANDS --------------------
async def _resolve_target_group_and_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Tuple[Optional[int], Optional[str], str]:
    if update.effective_chat.type != "private":
        gid = update.effective_chat.id
        title = update.effective_chat.title or ""
        val = context.args[0].strip() if context.args else None
        return gid, val, title

    if len(context.args) >= 2:
        try:
            gid = int(context.args[0].strip())
            val = context.args[1].strip()
            title = ""
            try:
                chat = await context.bot.get_chat(gid)
                title = chat.title or ""
            except Exception:
                pass
            return gid, val, title
        except ValueError:
            return None, None, ""
    return None, None, ""


async def admin_add_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return

    target_id, title = None, ""
    if context.args:
        try:
            target_id = int(context.args[0].strip())
            try:
                chat = await context.bot.get_chat(target_id)
                title = chat.title or ""
            except Exception:
                pass
        except ValueError:
            await update.message.reply_text("❌ सही Group Chat ID लिखें। उदाहरण: `/addgroup -1001234567890`", parse_mode="Markdown")
            return
    elif update.effective_chat.type != "private":
        target_id = update.effective_chat.id
        title = update.effective_chat.title or ""

    if not target_id:
        await update.message.reply_text("उपयोग: ग्रुप में `/addgroup` लिखें या DM में `/addgroup -100xxxxxxxxxx` भेजें।", parse_mode="Markdown")
        return

    cfg = _ensure_group_config(target_id, default_active=True, name=title)
    cfg["active"] = True
    if title:
        cfg["name"] = title
    synced, err = await sync_save_group_to_sheet(target_id)
    sheet_txt = "✅ `Group_Schedules` शीट में स्थायी सेव हो गया।" if synced else f"⚠️ शीट सिंक एरर: `{err}`"

    await update.message.reply_text(
        f"✅ ग्रुप `{target_id}` ({cfg.get('name') or 'Group'}) अब *सक्रिय (ON)* है!\n"
        f"• ⏰ Daily 25Q टाइम: *{cfg['daily_time']} IST*\n"
        f"• 🔥 Sunday 100Q टाइम: *{cfg['sunday_time']} IST*\n"
        f"• 📚 छात्रों के लिए `/subject`: *{'ON' if cfg['allow_subject'] else 'OFF'}*\n"
        f"• {sheet_txt}",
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

    cfg = _ensure_group_config(target_id, default_active=False)
    cfg["active"] = False
    synced, err = await sync_save_group_to_sheet(target_id)
    sheet_txt = "✅ शीट में अपडेट हो गया।" if synced else f"⚠️ शीट सिंक एरर: `{err}`"

    await update.message.reply_text(
        f"⛔ ग्रुप `{target_id}` अब *बंद (OFF)* कर दिया गया है।\n"
        f"📢 शेष सक्रिय ग्रुप: *{len(get_active_group_ids())}*\n{sheet_txt}",
        parse_mode="Markdown",
    )


async def admin_set_daily_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    gid, raw_val, title = await _resolve_target_group_and_value(update, context)
    norm = normalize_time_str(raw_val) if raw_val else None
    if not gid or not norm:
        await update.message.reply_text(
            "⏰ *अलग-अलग ग्रुप का Daily 25Q टाइम सेट करें:*\n"
            "• ग्रुप के अंदर: `/setdaily 21:30` (या बंद करने को `/setdaily off`)\n"
            "• DM से किसी ग्रुप का: `/setdaily -1001234567890 21:30`\n"
            "_(समय 24-घंटे IST फॉर्मेट में लिखें, जैसे 20:30, 21:00, 21:30, 22:00)_",
            parse_mode="Markdown",
        )
        return

    cfg = _ensure_group_config(gid, default_active=True, name=title)
    cfg["active"] = True
    cfg["daily_time"] = norm
    if title:
        cfg["name"] = title
    synced, err = await sync_save_group_to_sheet(gid)
    sheet_txt = "✅ `Group_Schedules` शीट में स्थायी सेव।" if synced else f"⚠️ शीट सिंक एरर: `{err}`"
    await update.message.reply_text(
        f"⏰ ग्रुप `{gid}` का *Daily 25Q MCQ टाइम* अब *{norm} IST* सेट हो गया!\n{sheet_txt}",
        parse_mode="Markdown",
    )


async def admin_set_sunday_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    gid, raw_val, title = await _resolve_target_group_and_value(update, context)
    norm = normalize_time_str(raw_val) if raw_val else None
    if not gid or not norm:
        await update.message.reply_text(
            "🔥 *अलग-अलग ग्रुप का Sunday 100Q Mock टाइम सेट करें:*\n"
            "• ग्रुप के अंदर: `/setsunday 19:30` (या बंद करने को `/setsunday off`)\n"
            "• DM से किसी ग्रुप का: `/setsunday -1001234567890 19:30`",
            parse_mode="Markdown",
        )
        return

    cfg = _ensure_group_config(gid, default_active=True, name=title)
    cfg["active"] = True
    cfg["sunday_time"] = norm
    if title:
        cfg["name"] = title
    synced, err = await sync_save_group_to_sheet(gid)
    sheet_txt = "✅ `Group_Schedules` शीट में स्थायी सेव।" if synced else f"⚠️ शीट सिंक एरर: `{err}`"
    await update.message.reply_text(
        f"🔥 ग्रुप `{gid}` का *Sunday 100Q Grand Mock टाइम* अब *{norm} IST* सेट हो गया!\n{sheet_txt}",
        parse_mode="Markdown",
    )


async def admin_group_subject_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    gid, raw_val, title = await _resolve_target_group_and_value(update, context)
    val = (raw_val or "").strip().lower()
    if not gid or val not in ("on", "off", "yes", "no", "true", "false"):
        await update.message.reply_text(
            "📚 *ग्रुप में छात्रों के लिए `/subject` और `/quiz` चालू/बंद करें:*\n"
            "• ग्रुप के अंदर: `/groupsubject on` या `/groupsubject off`\n"
            "• DM से: `/groupsubject -1001234567890 on`\n"
            "_(नोट: आप Admin के रूप में किसी भी ग्रुप में कभी भी `/subject` चला सकते हैं।)_",
            parse_mode="Markdown",
        )
        return

    enabled = val in ("on", "yes", "true")
    cfg = _ensure_group_config(gid, default_active=True, name=title)
    cfg["allow_subject"] = enabled
    if title:
        cfg["name"] = title
    synced, err = await sync_save_group_to_sheet(gid)
    sheet_txt = "✅ शीट में सेव।" if synced else f"⚠️ शीट सिंक एरर: `{err}`"
    await update.message.reply_text(
        f"📚 ग्रुप `{gid}` में छात्रों के लिए `/subject` व `/quiz` अब *{'ON (चालू)' if enabled else 'OFF (केवल Admin)'}* है।\n{sheet_txt}",
        parse_mode="Markdown",
    )


async def admin_list_groups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return

    if not GROUP_CONFIGS:
        await update.message.reply_text("📢 अभी कोई भी ग्रुप रजिस्टर्ड नहीं है। ग्रुप में `/addgroup` चलाएं।", parse_mode="Markdown")
        return

    lines = ["📢 *ग्रुप कंट्रोल व टाइम शेड्यूल (IST):*\n"]
    for idx, gid in enumerate(sorted(GROUP_CONFIGS.keys()), 1):
        cfg = GROUP_CONFIGS[gid]
        title = cfg.get("name", "")
        if not title:
            try:
                chat = await context.bot.get_chat(gid)
                if chat and chat.title:
                    title = chat.title
                    cfg["name"] = title
            except Exception:
                pass
        st = "🟢 ON" if cfg.get("active") else "🔴 OFF"
        sub_st = "ON" if cfg.get("allow_subject") else "Admin-Only"
        lines.append(
            f"{idx}. `{gid}` {f'— *{title}*' if title else ''}\n"
            f"   {st} | Daily: `{cfg.get('daily_time', DEFAULT_DAILY_TIME)}` | Sunday: `{cfg.get('sunday_time', DEFAULT_SUNDAY_TIME)}` | Subject: `{sub_st}`"
        )

    lines.append("\n💡 _टाइम बदलने के लिए: `/setdaily <group_id> 21:30` या `/setsunday <group_id> 19:30`_")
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
        if LIVE_TESTS.get(cid, {}).get("active"):
            await update.message.reply_text("⚠️ इस ग्रुप में पहले से एक टेस्ट चल रहा है!")
            return
        asyncio.create_task(run_structured_exam(cid, context, spec=spec, lang="bi"))
        return

    active_grps = get_active_group_ids()
    if not active_grps:
        cid = update.effective_chat.id
        if LIVE_TESTS.get(cid, {}).get("active"):
            await update.message.reply_text("⚠️ पहले से एक टेस्ट चल रहा है!")
            return
        asyncio.create_task(run_structured_exam(cid, context, spec=spec, lang="bi"))
        return

    started = 0
    for gid in sorted(active_grps):
        if not LIVE_TESTS.get(gid, {}).get("active"):
            asyncio.create_task(run_structured_exam(gid, context, spec=spec, lang="bi"))
            started += 1
    await update.message.reply_text(f"🚀 *{started}* सक्रिय ग्रुप में *{spec['title']}* शुरू कर दिया गया है।", parse_mode="Markdown")


async def admin_livetest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _launch_admin_exam(update, context, DAILY_MCQ_SPEC)


async def admin_sundaytest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _launch_admin_exam(update, context, SUNDAY_MOCK_SPEC)


async def stop_test_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
                InlineKeyboardButton(f"✅ Approve VIP ({VIP_DAYS}D)", callback_data=f"vip_approve_{user.id}"),
                InlineKeyboardButton("❌ Reject", callback_data=f"vip_reject_{user.id}"),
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
async def handle_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    text = update.message.text.strip()
    user = update.effective_user
    chat = update.effective_chat
    is_group = chat.type != "private"

    if is_group:
        if text == "📚 Subject Wise MCQ" and (is_admin(user.id) or is_group_subject_allowed(chat.id)):
            await update.message.reply_text(
                f"📂 *पहले अपनी स्ट्रीम / सेक्शन चुनें:*\n_(भाषा मोड: {LANG_LABELS[get_user_lang(user.id)]})_",
                reply_markup=_build_stream_keyboard(user.id),
                parse_mode="Markdown",
            )
        return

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
        await cmd_mock(update, context)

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
        await send_progress_report(update.message, user)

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
            "• Daily MCQ (25Q: 12 Civil + 5 Computer + 8 UP GS/CA, +1)\n"
            "• Sunday Grand Mock (100Q: 65 Civil + 15 Computer + 20 UP GS/CA, +1/-0.25)\n"
            "• UPSSSC JE 4612 Rank & Department Predictor\n"
            f"• 👑 VIP Pass: *₹{VIP_PRICE}* में *{_vip_duration_label(VIP_DAYS)}* Unlimited एक्सेस\n\n"
            f"👨‍💻 *Powered by JE LOBBY* ({SUPPORT_USERNAME})"
        )
        await update.message.reply_text(msg, parse_mode="Markdown")


# -------------------- CALLBACKS --------------------
async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global QUESTIONS
    query = update.callback_query
    data = query.data
    user = query.from_user
    user_id = user.id
    chat_id = query.message.chat_id
    is_group = query.message.chat.type != "private"

    # ---- Report Question ----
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

    # ---- Admin Report Action ----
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
        synced, err = await sync_block_question_to_sheet(
            sig=sig,
            subject=str(q.get("subject", "")),
            question_text=str(q.get("question_en") or q.get("question", "")),
            reported_by="Student Report -> Admin Deleted",
        )
        sheet_msg = "`Blocked_Questions` शीट में सिंक हो गया।" if synced else f"⚠️ शीट सिंक एरर: `{err}`"
        try:
            await query.message.edit_text(
                f"🗑️ *सवाल डिलीट और ब्लॉक कर दिया गया!*\n\n"
                f"• विषय: *{q.get('subject', '')}*\n"
                f"• {sheet_msg}",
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

    # ---- Next Random MCQ ----
    if data == "rand_next":
        if is_group and not is_admin(user_id) and not is_group_subject_allowed(chat_id):
            return
        await send_random_mcq(query.message, user_id=user_id, chat_id=chat_id, is_group=is_group)
        return

    # ---- Terminate Subject Test Button ----
    if data.startswith("end_sub_"):
        if is_group and not is_admin(user_id) and not is_group_subject_allowed(chat_id):
            return
        payload = data.replace("end_sub_", "")
        _, subject = payload.split("|", 1) if "|" in payload else ("Civil", payload)
        sess_key = (chat_id, 0 if is_group else user_id)
        sess = SUBJECT_SESSIONS.pop(sess_key, None)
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
            "💡 _नया विषय शुरू करने के लिए `/subject` चलाएं।_"
        )
        await query.message.reply_text(report_msg, parse_mode="Markdown")
        return

    # ---- DM Mock Test Selection ----
    if data in ("dm_mock_daily", "dm_mock_sunday"):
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
                    "<i>(रविवार शाम को ग्रुप में होने वाला लाइव Grand Mock सभी के लिए फ्री है!)</i>"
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
        expiry, synced, sync_err = await sync_add_vip_to_sheet(
            target_uid, target_name, days=VIP_DAYS, notes="UPI Screenshot Approved"
        )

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

        sync_header = (
            "✅ *VIP APPROVED & SYNCED TO GOOGLE SHEET*"
            if synced
            else f"⚠️ *VIP APPROVED (SHEET SYNC FAILED)*\n❌ `{sync_err}`\n_(कृपया `/sheettest` चलाकर शीट ठीक करें)_"
        )
        try:
            await query.message.edit_caption(
                caption=(
                    f"{sync_header}\n"
                    f"👤 {target_name} (`{target_uid}`)\n"
                    f"⏳ Valid Till: *{expiry}* ({_vip_duration_label(VIP_DAYS)})"
                ),
                parse_mode="Markdown",
            )
        except Exception:
            await query.message.reply_text(f"{sync_header}\nUser: `{target_uid}` | Till: `{expiry}`", parse_mode="Markdown")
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
        if is_group and not is_admin(user_id) and not is_group_subject_allowed(chat_id):
            return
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
        if is_group and not is_admin(user_id) and not is_group_subject_allowed(chat_id):
            return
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
        if is_group and not is_admin(user_id) and not is_group_subject_allowed(chat_id):
            return

        if not is_group:
            allowed, _ = check_free_quota(user_id)
            if not allowed:
                await send_vip_offer(query.message, user_id=user_id, limit_reached=True)
                return

        payload = data.replace("sub_", "")
        cat, subject = payload.split("|", 1)

        sess_key = (chat_id, 0 if is_group else user_id)
        cur_sess = SUBJECT_SESSIONS.get(sess_key)
        if not cur_sess or cur_sess.get("subject") != subject:
            SUBJECT_SESSIONS[sess_key] = {
                "cat": cat,
                "subject": subject,
                "correct": 0,
                "wrong": 0,
                "total": 0,
                "active": True,
            }

        scope = _scope_key(chat_id, user_id, is_group)
        pool = [
            q for q in QUESTIONS
            if q.get("category", "Civil") == cat
            and q.get("subject") == subject
            and _q_sig(q) not in BLOCKED_SIGS
        ]
        q, fresh_cnt, was_fresh = pick_best_from_pool(pool, scope)

        if not was_fresh:
            wait_msg = await query.message.reply_text("⏳ नए कठिन प्रश्न लोड हो रहे हैं...")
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
            q, fresh_cnt, was_fresh = pick_best_from_pool(pool, scope)

        if q is None:
            await query.message.reply_text("⚠️ अभी नेटवर्क व्यस्त है, कृपया 5 सेकंड बाद पुनः प्रयास करें।")
            return

        if fresh_cnt <= 5:
            asyncio.create_task(_silent_refill_subject(cat, subject, count=DEFAULT_BATCH_SIZE))

        mark_question_seen(scope, q)
        if not is_group and VIP_ENABLED and not is_vip_user(user_id):
            increment_daily_usage(user_id, amount=1)

        qid = _register_sent_question(q)
        lang = get_user_lang(user_id)
        q_text, opts, exp = format_poll_content(q, lang=lang, prefix=f"[{subject}] ")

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
            "chat_id": chat_id,
            "is_live": False,
            "is_group": is_group,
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
            chat_id=chat_id,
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
                "is_group": True,
                "user_id": 0,
                "subject": q.get("subject", ""),
            }
            mark_question_seen(f"g_{chat_id}", q, persist=False)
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
        _save_seen_history()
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
        sess_key = (chat_id, 0 if poll_info.get("is_group") else user.id)
        sess = SUBJECT_SESSIONS.get(sess_key)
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


# -------------------- DYNAMIC PER-GROUP SCHEDULER (CHECKS EVERY 30 SEC) --------------------
async def minute_schedule_tick(context: ContextTypes.DEFAULT_TYPE):
    now_ist = datetime.datetime.now(IST)
    hm = now_ist.strftime("%H:%M")
    stamp = now_ist.strftime("%Y-%m-%d %H:%M")
    is_sunday = now_ist.weekday() == 6

    for gid, cfg in list(GROUP_CONFIGS.items()):
        if not cfg.get("active", False):
            continue

        daily_t = str(cfg.get("daily_time", DEFAULT_DAILY_TIME)).strip()
        if daily_t != "OFF" and daily_t == hm:
            key = (gid, "daily")
            if SCHEDULE_FIRED.get(key) != stamp and not LIVE_TESTS.get(gid, {}).get("active"):
                SCHEDULE_FIRED[key] = stamp
                logger.info(f"Scheduled Daily 25Q triggered for group {gid} at {stamp} IST")
                asyncio.create_task(run_structured_exam(gid, context, spec=DAILY_MCQ_SPEC, lang="bi"))

        if is_sunday:
            sun_t = str(cfg.get("sunday_time", DEFAULT_SUNDAY_TIME)).strip()
            if sun_t != "OFF" and sun_t == hm:
                key = (gid, "sunday")
                if SCHEDULE_FIRED.get(key) != stamp and not LIVE_TESTS.get(gid, {}).get("active"):
                    SCHEDULE_FIRED[key] = stamp
                    logger.info(f"Scheduled Sunday 100Q triggered for group {gid} at {stamp} IST")
                    asyncio.create_task(run_structured_exam(gid, context, spec=SUNDAY_MOCK_SPEC, lang="bi"))


async def periodic_sheet_sync(context: ContextTypes.DEFAULT_TYPE):
    await asyncio.gather(
        sync_load_vips(),
        sync_load_blocked(),
        sync_load_groups(),
        return_exceptions=True,
    )
    if RUNTIME_MODE == "Webhook" and PUBLIC_BASE_URL.startswith("https://"):
        expected_url = f"{PUBLIC_BASE_URL}{WEBHOOK_PATH}"
        try:
            info = await context.bot.get_webhook_info()
            if info.url != expected_url:
                await context.bot.set_webhook(
                    url=expected_url,
                    secret_token=WEBHOOK_SECRET,
                    allowed_updates=Update.ALL_TYPES,
                    drop_pending_updates=False,
                )
                logger.info(f"Webhook auto-restored to {expected_url}")
        except Exception as e:
            logger.warning(f"Webhook health check error: {e}")


# -------------------- RENDER HEALTH + OFFLINE QR + UPI REDIRECT SERVER --------------------
async def health_check(request):
    return web.Response(text=f"The Professor UPSSSC JE Bot is Running 24/7! (Mode: {RUNTIME_MODE})")


async def qr_png_route(request):
    uid_raw = (request.query.get("uid") or "").strip()
    uid_int = int(uid_raw) if uid_raw.isdigit() else None
    png_bytes = get_vip_qr_png_bytes(user_id=uid_int)
    return web.Response(body=png_bytes, content_type="image/png")


async def upi_pay_redirect_page(request):
    uid_raw = (request.query.get("uid") or "").strip()
    uid_int = int(uid_raw) if uid_raw.isdigit() else None

    upi_query = build_upi_query(uid_int)
    upi_generic = f"upi://pay?{upi_query}"
    upi_phonepe = f"phonepe://pay?{upi_query}"
    upi_gpay = f"tez://upi/pay?{upi_query}"
    upi_paytm = f"paytmmp://pay?{upi_query}"
    qr_src = f"/qr.png?uid={uid_int}" if uid_int else "/qr.png"

    esc_upi = html.escape(UPI_ID)
    esc_name = html.escape(UPI_NAME)
    esc_dur = html.escape(_vip_duration_label(VIP_DAYS))
    esc_generic = html.escape(upi_generic, quote=True)
    esc_phonepe = html.escape(upi_phonepe, quote=True)
    esc_gpay = html.escape(upi_gpay, quote=True)
    esc_paytm = html.escape(upi_paytm, quote=True)
    esc_qr = html.escape(qr_src, quote=True)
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
    global RUNTIME_MODE

    await asyncio.gather(
        sync_load_leaderboard(),
        sync_load_vips(),
        sync_load_blocked(),
        sync_load_groups(),
        return_exceptions=True,
    )

    webhook_mode = USE_WEBHOOK and PUBLIC_BASE_URL.startswith("https://")

    if webhook_mode:
        app = ApplicationBuilder().token(TOKEN).updater(None).build()
        RUNTIME_MODE = "Webhook"
    else:
        app = ApplicationBuilder().token(TOKEN).build()
        RUNTIME_MODE = "Polling"

    # Standard User Slash Commands
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("quiz", cmd_quiz))
    app.add_handler(CommandHandler("subject", cmd_subject))
    app.add_handler(CommandHandler("mock", cmd_mock))
    app.add_handler(CommandHandler("daily", cmd_daily))
    app.add_handler(CommandHandler("score", cmd_score))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("vip", vip_info_command))
    app.add_handler(CommandHandler("stoptest", stop_test_command))

    # Admin Control Commands
    app.add_handler(CommandHandler("sheettest", admin_sheet_test))
    app.add_handler(CommandHandler("webhookinfo", admin_webhook_info))
    app.add_handler(CommandHandler("stats", admin_stats))
    app.add_handler(CommandHandler("sync", admin_sync_bank))
    app.add_handler(CommandHandler("syncvip", admin_sync_all_sheets))
    app.add_handler(CommandHandler("syncsheet", admin_sync_all_sheets))
    app.add_handler(CommandHandler("addvip", admin_add_vip))
    app.add_handler(CommandHandler("removevip", admin_remove_vip))
    app.add_handler(CommandHandler("viplist", admin_vip_list))
    app.add_handler(CommandHandler("vipmode", admin_vip_mode))
    app.add_handler(CommandHandler("addgroup", admin_add_group))
    app.add_handler(CommandHandler("removegroup", admin_remove_group))
    app.add_handler(CommandHandler("groups", admin_list_groups))
    app.add_handler(CommandHandler("schedules", admin_list_groups))
    app.add_handler(CommandHandler("setdaily", admin_set_daily_time))
    app.add_handler(CommandHandler("setsunday", admin_set_sunday_time))
    app.add_handler(CommandHandler("groupsubject", admin_group_subject_toggle))
    app.add_handler(CommandHandler("livetest", admin_livetest))
    app.add_handler(CommandHandler("dailytest", admin_livetest))
    app.add_handler(CommandHandler("sundaytest", admin_sundaytest))
    app.add_handler(CommandHandler("grandtest", admin_sundaytest))
    app.add_handler(CommandHandler("broadcast", admin_broadcast))

    app.add_handler(MessageHandler(filters.PHOTO, handle_payment_screenshot))
    app.add_handler(MessageHandler(filters.Document.PDF, handle_admin_pdf))
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(PollAnswerHandler(handle_poll_answer))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_menu))
    app.add_error_handler(global_error_handler)

    if app.job_queue:
        app.job_queue.run_repeating(minute_schedule_tick, interval=30, first=10)
        app.job_queue.run_repeating(periodic_sheet_sync, interval=900, first=900)

    await app.initialize()
    try:
        await app.bot.set_my_commands(
            [
                BotCommand("start", "Start the bot"),
                BotCommand("subject", "Subject-wise Bilingual MCQ"),
                BotCommand("quiz", "Random MCQ"),
                BotCommand("daily", "Daily 25Q MCQ"),
                BotCommand("mock", "Full Mock Test"),
                BotCommand("score", "My Progress & VIP Status"),
                BotCommand("vip", "VIP Pass (QR & UPI)"),
                BotCommand("help", "Help & Commands"),
            ]
        )
    except Exception as e:
        logger.warning(f"set_my_commands skipped: {e}")

    await app.start()

    async def telegram_webhook_handler(request: web.Request) -> web.Response:
        if request.headers.get("X-Telegram-Bot-Api-Secret-Token", "") != WEBHOOK_SECRET:
            return web.Response(status=403, text="Forbidden")
        try:
            payload = await request.json()
            update = Update.de_json(payload, app.bot)
            if update is not None:
                await app.update_queue.put(update)
        except Exception as e:
            logger.warning(f"Webhook update parse error: {e}")
        return web.Response(text="OK")

    web_app = web.Application()
    web_app.router.add_get("/", health_check)
    web_app.router.add_get("/health", health_check)
    web_app.router.add_get("/pay", upi_pay_redirect_page)
    web_app.router.add_get("/qr.png", qr_png_route)
    if webhook_mode:
        web_app.router.add_post(WEBHOOK_PATH, telegram_webhook_handler)

    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    if webhook_mode:
        webhook_url = f"{PUBLIC_BASE_URL}{WEBHOOK_PATH}"
        for attempt in range(1, 4):
            try:
                await app.bot.set_webhook(
                    url=webhook_url,
                    secret_token=WEBHOOK_SECRET,
                    allowed_updates=Update.ALL_TYPES,
                    drop_pending_updates=False,
                )
                logger.info(f"Telegram Webhook registered successfully: {webhook_url}")
                break
            except Exception as e:
                logger.warning(f"set_webhook attempt {attempt}/3 failed: {e}")
                await asyncio.sleep(2 * attempt)
    else:
        try:
            await app.bot.delete_webhook(drop_pending_updates=False)
        except Exception as e:
            logger.warning(f"delete_webhook skipped: {e}")
        await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
        logger.info("Running in Polling mode (set PUBLIC_BASE_URL with https:// to enable Webhook).")

    asyncio.create_task(background_preloader())

    logger.info(
        f"Bot & Server live on port {PORT} | Mode: {RUNTIME_MODE} | Active Groups: {sorted(get_active_group_ids())} | VIP: ₹{VIP_PRICE}/{VIP_DAYS}D"
    )

    try:
        await asyncio.Event().wait()
    finally:
        if not webhook_mode and app.updater:
            await app.updater.stop()
        await app.stop()
        await app.shutdown()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
