from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

# ================= 2026 नई भर्ती — टारगेट कॉन्फ़िगरेशन (100 में से) =================
# ज़रूरत पड़ने पर आप यहाँ से किसी भी कैटेगरी का टारगेट आसानी से बदल सकते हैं
SAFE_TARGETS_2026 = {
    "UR":  68.0,
    "OBC": 65.5,
    "EWS": 65.0,
    "SC":  58.0,
    "ST":  50.0,
}

# UP PWD (टॉप विभाग) के लिए सेफ़ टारगेट से अतिरिक्त अंक
PWD_EXTRA_MARKS = 4.5

# क्षैतिज आरक्षण (Horizontal Quota) में अनुमानित छूट (अंकों में)
HORIZONTAL_RELAX = {
    "NONE":   0.0,
    "FEMALE": 5.0,
    "PH":     8.5,
    "EX":     10.0,
    "DFF":    9.0,
    "SPORTS": 6.0,
}

HOR_LABELS = {
    "NONE":   "सामान्य (No Horizontal)",
    "FEMALE": "Female (महिला)",
    "PH":     "Divyang (PH)",
    "EX":     "Ex-Serviceman",
    "DFF":    "DFF",
    "SPORTS": "Sports Quota",
}
# ====================================================================================


def _progress_bar(score: float, target: float, width: int = 10) -> str:
    ratio = min(max(score / target, 0.0), 1.0) if target > 0 else 0.0
    filled = int(round(ratio * width))
    return "🟩" * filled + "⬜" * (width - filled) + f" {int(round(ratio * 100))}%"


def _get_last_sunday_score(user_id: int, user_history: dict):
    hist = user_history.get(str(user_id), [])
    for h in reversed(hist):
        if "Sunday" in str(h.get("type", "")) or int(h.get("total", 0)) == 100:
            return float(h.get("score", 0.0)), str(h.get("date", ""))
    return None, None


def build_2026_analysis_report(marks: float, cat: str, hor: str, source_note: str = "") -> str:
    base_safe = SAFE_TARGETS_2026.get(cat, 68.0)
    relax = HORIZONTAL_RELAX.get(hor, 0.0)

    safe_target = max(40.0, round(base_safe - relax, 1))
    pwd_target = min(92.0, round(safe_target + PWD_EXTRA_MARKS, 1))

    gap_safe = round(marks - safe_target, 2)
    gap_pwd = round(marks - pwd_target, 2)

    if marks >= pwd_target:
        zone = "🏆 Top Ranker Zone (UP PWD लेवल)"
        rank_band = "Top 5% (संभावित Top 250–500 रैंक)"
        strategy = (
            "आपकी तैयारी टॉप विभाग (UP PWD / Irrigation) के स्तर की है। "
            "हर रविवार 100Q Grand Exam देकर स्पीड और निगेटिव मार्किंग (-0.25) पर नियंत्रण बनाए रखें।"
        )
    elif marks >= safe_target:
        zone = "✅ Safe Selection Zone (फाइनल मेरिट के अंदर)"
        rank_band = "Top 12% (मज़बूत चयन संभावना)"
        strategy = (
            f"आप फाइनल सेलेक्शन ज़ोन में हैं! UP PWD के लिए बस *{abs(gap_pwd)} अंक* और बढ़ाने हैं — "
            "UP GS (20Q) और Computer (15Q) के रिवीज़न से यह अंतर आसानी से पूरा हो जाएगा।"
        )
    elif marks >= safe_target - 6.0:
        zone = "🟡 Borderline Zone (लक्ष्य के बेहद करीब)"
        rank_band = "Top 25% (DV लेवल के आसपास)"
        strategy = (
            f"सेफ़ सेलेक्शन से आप केवल *{abs(gap_safe)} अंक* पीछे हैं। "
            "गलत उत्तरों (Negative Marking) को कम करें और रोज़ 1 Quick Mock (15Q) + कमजोर Civil विषय हल करें।"
        )
    else:
        zone = "🔴 Foundation Zone (बेसिक मज़बूत करें)"
        rank_band = "Top 40%+ (नियमित अभ्यास ज़रूरी)"
        strategy = (
            f"सेफ़ टारगेट तक पहुँचने के लिए *{abs(gap_safe)} अंक* और बढ़ाने होंगे। "
            "पहले Subject-wise Civil (65% वेटेज) पर पकड़ बनाएं, फिर हर रविवार 100Q Grand Exam से प्रगति मापें।"
        )

    safe_status = f"+{gap_safe} अंक आगे ✅" if gap_safe >= 0 else f"{abs(gap_safe)} अंक पीछे ⚠️"
    pwd_status = f"+{gap_pwd} अंक आगे 🏆" if gap_pwd >= 0 else f"{abs(gap_pwd)} अंक और चाहिए 🎯"
    hor_tag = "" if hor == "NONE" else f" + {HOR_LABELS.get(hor, hor)}"
    bar = _progress_bar(marks, safe_target)
    src_line = f"📅 स्रोत: _{source_note}_\n" if source_note else ""

    return (
        f"🆕 *UPSSSC JE 2026 — Target & Mock Analyzer*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📝 आपका स्कोर: *{marks} / 100*\n"
        f"{src_line}"
        f"🏷️ कैटेगरी: *{cat}{hor_tag}*\n"
        f"📊 टारगेट प्रगति: {bar}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 *सेफ़ सेलेक्शन टारगेट:* `{safe_target} / 100` ({safe_status})\n"
        f"🏛️ *UP PWD टारगेट:* `{pwd_target} / 100` ({pwd_status})\n"
        f"🏅 *अनुमानित रैंक बैंड:* {rank_band}\n"
        f"📌 *वर्तमान स्तर:* {zone}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💡 *सुधार की रणनीति:*\n{strategy}"
    )


async def show_rank_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, survey_2024_url: str):
    context.user_data.pop("rp_state", None)
    buttons = [
        [InlineKeyboardButton("🆕 2026 नई भर्ती — Target & Mock Analyzer", callback_data="rp_start_2026")],
    ]
    if survey_2024_url and survey_2024_url.startswith("http"):
        buttons.append(
            [InlineKeyboardButton("🏛️ UPSSSC JE 2024 — Rank & Dept Form", url=survey_2024_url)]
        )

    text = (
        "🎯 *UPSSSC JE — Target & Rank Predictor*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• *2026 नई भर्ती:* अपने Sunday Grand Exam या मॉक स्कोर से सेफ़ टारगेट और UP PWD लक्ष्य जांचें।\n"
        "• *UPSSSC JE 2024:* विभाग वरीयता (Post Preference) आधारित रैंक के लिए नीचे दिया गया फॉर्म/पोर्टल खोलें।"
    )

    if update.callback_query:
        await update.callback_query.message.reply_text(
            text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="Markdown"
        )
    else:
        await update.message.reply_text(
            text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="Markdown"
        )


async def handle_rp_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_history: dict,
    survey_2024_url: str,
) -> bool:
    """rp_ से शुरू होने वाले सभी कॉलबैक संभालता है। यदि हैंडल किया तो True लौटाता है।"""
    query = update.callback_query
    data = query.data
    if not data.startswith("rp_"):
        return False

    user_id = query.from_user.id

    if data == "rp_menu":
        await show_rank_menu(update, context, survey_2024_url)
        return True

    if data == "rp_start_2026":
        btns = [
            [
                InlineKeyboardButton("UR (General)", callback_data="rp_cat|UR"),
                InlineKeyboardButton("OBC", callback_data="rp_cat|OBC"),
                InlineKeyboardButton("EWS", callback_data="rp_cat|EWS"),
            ],
            [
                InlineKeyboardButton("SC", callback_data="rp_cat|SC"),
                InlineKeyboardButton("ST", callback_data="rp_cat|ST"),
            ],
        ]
        await query.message.reply_text(
            "🆕 *UPSSSC JE 2026 — Target Analyzer*\nकृपया अपनी *Vertical Category* चुनें:",
            reply_markup=InlineKeyboardMarkup(btns),
            parse_mode="Markdown",
        )
        return True

    if data.startswith("rp_cat|"):
        cat = data.split("|", 1)[1]
        btns = [
            [InlineKeyboardButton("सामान्य (No Horizontal Quota)", callback_data=f"rp_hor|{cat}|NONE")],
            [
                InlineKeyboardButton("👩 Female", callback_data=f"rp_hor|{cat}|FEMALE"),
                InlineKeyboardButton("♿ PH (Divyang)", callback_data=f"rp_hor|{cat}|PH"),
            ],
            [
                InlineKeyboardButton("🎖️ Ex-Serviceman", callback_data=f"rp_hor|{cat}|EX"),
                InlineKeyboardButton("🏅 DFF", callback_data=f"rp_hor|{cat}|DFF"),
            ],
            [InlineKeyboardButton("🏆 Sports Quota", callback_data=f"rp_hor|{cat}|SPORTS")],
        ]
        await query.message.reply_text(
            f"🏷️ चुनी गई कैटेगरी: *{cat}*\nक्या आपका कोई *Horizontal Quota* है?",
            reply_markup=InlineKeyboardMarkup(btns),
            parse_mode="Markdown",
        )
        return True

    if data.startswith("rp_hor|"):
        _, cat, hor = data.split("|", 2)
        context.user_data["rp_state"] = {"cat": cat, "hor": hor}

        last_score, last_date = _get_last_sunday_score(user_id, user_history)
        btns = []
        if last_score is not None:
            btns.append(
                [
                    InlineKeyboardButton(
                        f"🔥 पिछले Sunday Grand Exam स्कोर से जांचें ({last_score}/100)",
                        callback_data=f"rp_autoscore|{cat}|{hor}",
                    )
                ]
            )

        await query.message.reply_text(
            f"✍️ *अपने Mock Test या Sunday Grand Exam के अंक लिखकर भेजें (0 से 100 के बीच):*\n"
            f"_(उदाहरण: `61.5` या `67.25`)_",
            reply_markup=InlineKeyboardMarkup(btns) if btns else None,
            parse_mode="Markdown",
        )
        return True

    if data.startswith("rp_autoscore|"):
        _, cat, hor = data.split("|", 2)
        context.user_data.pop("rp_state", None)
        last_score, last_date = _get_last_sunday_score(user_id, user_history)
        if last_score is None:
            await query.message.reply_text("⚠️ अभी कोई Sunday Grand Exam स्कोर रिकॉर्ड नहीं मिला। कृपया अपने अंक लिखकर भेजें।")
            return True

        report = build_2026_analysis_report(
            last_score, cat, hor, source_note=f"Sunday Grand Exam ({last_date})"
        )
        btns = [
            [InlineKeyboardButton("🔄 दूसरी कैटेगरी / नया स्कोर चेक करें", callback_data="rp_start_2026")],
            [InlineKeyboardButton("📚 Subject-Wise प्रैक्टिस शुरू करें", callback_data="cat_Civil")],
        ]
        await query.message.reply_text(
            report, reply_markup=InlineKeyboardMarkup(btns), parse_mode="Markdown"
        )
        return True

    return False


async def handle_rp_text(update: Update, context: ContextTypes.DEFAULT_TYPE, raw_text: str) -> bool:
    """जब यूज़र अंक टाइप करे तो 2026 एनालिसिस रिपोर्ट भेजता है।"""
    state = context.user_data.get("rp_state")
    if not state:
        return False

    try:
        marks = float(raw_text.strip().replace(",", "."))
        if marks < 0 or marks > 100:
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            "❌ कृपया 0 से 100 के बीच केवल संख्या लिखें (जैसे: `62.5` या `69.75`)।",
            parse_mode="Markdown",
        )
        return True

    context.user_data.pop("rp_state", None)
    report = build_2026_analysis_report(marks, state["cat"], state["hor"])
    btns = [
        [InlineKeyboardButton("🔄 नया स्कोर / कैटेगरी चेक करें", callback_data="rp_start_2026")],
        [InlineKeyboardButton("📚 Subject-Wise प्रैक्टिस शुरू करें", callback_data="cat_Civil")],
    ]
    await update.message.reply_text(
        report, reply_markup=InlineKeyboardMarkup(btns), parse_mode="Markdown"
    )
    return True