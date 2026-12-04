import os
import json
import logging
import asyncio
from typing import Any, Dict, List, Optional, Tuple
from pydantic import BaseModel, Field, field_validator
from google import genai
from google.genai import types

logger = logging.getLogger("professor_q_engine")

GENERATOR_MODEL = os.getenv("GEMINI_GENERATOR_MODEL", "gemini-2.5-flash")
REVIEWER_MODEL = os.getenv("GEMINI_REVIEWER_MODEL", "gemini-2.5-flash")
MAX_PDF_BYTES = int(os.getenv("MAX_PDF_BYTES", str(25 * 1024 * 1024)))
DEFAULT_BATCH_SIZE = int(os.getenv("BATCH_SIZE", "8"))
MAX_BATCH_SIZE = int(os.getenv("MAX_BATCH_SIZE", "20"))
RATE_LIMIT_DELAY_SEC = float(os.getenv("ENGINE_DELAY", "1.2"))

SUBJECTS_BY_CATEGORY = {
    "Civil": [
        "Soil Mechanics",
        "Strength of Materials",
        "Building Materials",
        "Fluid Mechanics",
        "Irrigation Engineering",
        "Estimating & Costing",
        "Surveying",
        "RCC & Steel Structures",
        "Environmental Engineering",
        "Transportation Engineering",
    ],
    "Non-Tech": [
        "Computer Knowledge",
        "UP General Knowledge",
        "General Studies",
    ],
}


class MCQOptions(BaseModel):
    A: str = Field(..., min_length=1, max_length=95)
    B: str = Field(..., min_length=1, max_length=95)
    C: str = Field(..., min_length=1, max_length=95)
    D: str = Field(..., min_length=1, max_length=95)


class GeneratedMCQ(BaseModel):
    question: str = Field(..., min_length=12, max_length=260)
    options: MCQOptions
    correct_answer: str = Field(..., pattern="^[ABCD]$")
    explanation: str = Field(..., min_length=10, max_length=190)
    difficulty: str = Field(..., pattern="^(Easy|Moderate|Hard)$")
    topic: str = Field(..., min_length=2, max_length=80)
    source_page: Optional[int] = Field(default=None, ge=1)
    question_type: str = Field(..., min_length=2, max_length=60)

    @field_validator("question", "explanation", "topic", "question_type")
    @classmethod
    def clean_text(cls, v: str) -> str:
        cleaned = " ".join(v.strip().split())
        low = cleaned.lower()
        bad = {"n/a", "none", "tbd", "unknown", "option a", "option b", "option c", "option d"}
        if not cleaned or low in bad:
            raise ValueError("Invalid placeholder text")
        return cleaned

    @field_validator("options")
    @classmethod
    def validate_options(cls, opts: MCQOptions) -> MCQOptions:
        vals = [
            " ".join(opts.A.strip().split()),
            " ".join(opts.B.strip().split()),
            " ".join(opts.C.strip().split()),
            " ".join(opts.D.strip().split()),
        ]
        if len(set(x.lower() for x in vals)) < 4:
            raise ValueError("Options must be four distinct values")
        cleaned_vals = []
        for x in vals:
            for prefix in ("A)", "B)", "C)", "D)", "a)", "b)", "c)", "d)", "A.", "B.", "C.", "D."):
                if x.startswith(prefix):
                    x = x[len(prefix):].strip()
            cleaned_vals.append(x)
        return MCQOptions(
            A=cleaned_vals[0],
            B=cleaned_vals[1],
            C=cleaned_vals[2],
            D=cleaned_vals[3],
        )


class QuestionBatchPayload(BaseModel):
    questions: List[GeneratedMCQ] = Field(default_factory=list)


class ReviewVerdict(BaseModel):
    index: int = Field(..., ge=0)
    approved: bool
    recalculated_correct_answer: Optional[str] = Field(default=None, pattern="^[ABCD]$")


class ReviewBatchPayload(BaseModel):
    reviews: List[ReviewVerdict] = Field(default_factory=list)


def _get_client() -> Optional[genai.Client]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.error("GEMINI_API_KEY missing in environment variables.")
        return None
    return genai.Client(api_key=api_key)


async def _call_with_retry(func, *args, max_retries: int = 3, base_delay: float = 2.0, **kwargs):
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            return await asyncio.to_thread(func, *args, **kwargs)
        except Exception as e:
            last_err = e
            err_str = str(e).lower()
            retryable = any(
                k in err_str
                for k in ("429", "resource_exhausted", "rate", "503", "500", "deadline", "timeout", "unavailable", "connection")
            )
            logger.warning(f"Provider call attempt {attempt}/{max_retries} failed: {e}")
            if not retryable or attempt == max_retries:
                break
            await asyncio.sleep(base_delay * (2 ** (attempt - 1)))
    raise RuntimeError(f"Provider failed after {max_retries} attempts: {last_err}")


def _finalize_reviewed(
    raw_items: List[GeneratedMCQ],
    verdict_map: Dict[int, ReviewVerdict],
    category: str,
    subject: str,
    existing_sigs: set,
) -> List[Dict[str, Any]]:
    letter_to_idx = {"A": 0, "B": 1, "C": 2, "D": 3}
    accepted: List[Dict[str, Any]] = []

    for idx, q in enumerate(raw_items):
        verdict = verdict_map.get(idx)
        if not verdict or not verdict.approved:
            continue
        ans_letter = verdict.recalculated_correct_answer or q.correct_answer
        if ans_letter not in letter_to_idx:
            continue

        sig = q.question.strip().lower()[:140]
        if sig in existing_sigs:
            continue

        accepted.append(
            {
                "category": category,
                "subject": subject,
                "question": q.question,
                "options": [q.options.A, q.options.B, q.options.C, q.options.D],
                "correct_id": letter_to_idx[ans_letter],
                "explanation": q.explanation,
                "difficulty": q.difficulty,
                "topic": q.topic,
                "question_type": q.question_type,
            }
        )
        existing_sigs.add(sig)

    return accepted


async def fetch_verified_subject_batch(
    category: str,
    subject: str,
    count: int = DEFAULT_BATCH_SIZE,
    existing_questions: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Silently builds & audits a fresh batch of UPSSSC JE exam questions for a subject."""
    client = _get_client()
    if client is None:
        return []

    n = max(1, min(int(count), MAX_BATCH_SIZE))
    existing_sigs = {
        str(x.get("question", "")).strip().lower()[:140]
        for x in (existing_questions or [])
        if x.get("question")
    }

    recent_samples = [
        str(x.get("question", ""))[:90]
        for x in (existing_questions or [])
        if x.get("subject") == subject
    ][-15:]
    avoid_block = (
        "Avoid repeating concepts from these already asked questions:\n- " + "\n- ".join(recent_samples)
        if recent_samples
        else ""
    )

    gen_prompt = f"""
You are a senior UPSSSC JE / SSC JE competitive examination paper setter ({category}).
Subject: {subject}

Create {n} completely original, high-standard, exam-oriented MCQs matching UPSSSC JE Civil / Non-Tech exam pattern.
Include a healthy mix of Conceptual, Formula-based, Numerical, IS-Code / Standard Value, Statement-based, and Practical Application questions.

STRICT RULES:
1. Every question must be 100% self-contained, grammatically clean, and within 250 characters.
2. Provide 4 concise, complete, distinct options (each under 90 characters). Do NOT include A)/B)/C)/D) prefixes or exam names/years inside options.
3. For numericals, keep calculations clean and verify units/formulas accurately.
4. Keep `explanation` crisp, clear, and under 185 characters (natural exam-style explanation; never mention AI or models).
5. Set `source_page` to null.
{avoid_block}
"""

    try:
        gen_resp = await _call_with_retry(
            client.models.generate_content,
            model=GENERATOR_MODEL,
            contents=gen_prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=QuestionBatchPayload,
                temperature=0.45,
            ),
        )
        raw_text = (getattr(gen_resp, "text", None) or "").strip()
        if not raw_text:
            return []

        batch = QuestionBatchPayload.model_validate_json(raw_text)
        raw_items = [
            q for q in batch.questions
            if q.question.strip().lower()[:140] not in existing_sigs
        ]
        if not raw_items:
            return []

        await asyncio.sleep(RATE_LIMIT_DELAY_SEC)

        audit_payload = [
            {
                "index": i,
                "question": q.question,
                "options": q.options.model_dump(),
                "correct_answer": q.correct_answer,
                "explanation": q.explanation,
            }
            for i, q in enumerate(raw_items)
        ]

        review_prompt = f"""
You are a strict independent engineering exam auditor.
Verify each MCQ below for technical accuracy, IS code / standard correctness, complete options, single correct key, and exact numerical math.
Reject (`approved: false`) any ambiguous, incomplete, wrong, or tricky-flawed item.
If a numerical key is wrong but one option is exact, provide `recalculated_correct_answer`.

Items:
{json.dumps(audit_payload, ensure_ascii=False)}
"""
        rev_resp = await _call_with_retry(
            client.models.generate_content,
            model=REVIEWER_MODEL,
            contents=review_prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ReviewBatchPayload,
                temperature=0.1,
            ),
        )
        rev_text = (getattr(rev_resp, "text", None) or "").strip()
        if not rev_text:
            return []

        rev_obj = ReviewBatchPayload.model_validate_json(rev_text)
        verdict_map = {v.index: v for v in rev_obj.reviews}
        return _finalize_reviewed(raw_items, verdict_map, category, subject, existing_sigs)

    except Exception as exc:
        logger.exception(f"Subject batch generation error ({subject}): {exc}")
        return []


async def fetch_verified_pdf_batch(
    pdf_path: str,
    count: int = 15,
    subject_hint: str = "Civil Engineering",
    category: str = "Civil",
    existing_questions: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], str]:
    """Admin-only direct native PDF to verified MCQ pipeline."""
    if not os.path.exists(pdf_path) or os.path.getsize(pdf_path) == 0:
        return [], "PDF फ़ाइल खाली या अमान्य है।"
    if os.path.getsize(pdf_path) > MAX_PDF_BYTES:
        return [], "PDF का आकार अधिकतम सीमा से अधिक है।"
    with open(pdf_path, "rb") as f:
        if f.read(5) != b"%PDF-":
            return [], "वैध PDF हेडर नहीं मिला।"

    client = _get_client()
    if client is None:
        return [], "API Key सेट नहीं है।"

    n = max(1, min(int(count), MAX_BATCH_SIZE))
    existing_sigs = {
        str(x.get("question", "")).strip().lower()[:140]
        for x in (existing_questions or [])
        if x.get("question")
    }

    uploaded_file = None
    try:
        uploaded_file = await _call_with_retry(
            client.files.upload,
            file=pdf_path,
            config={"mime_type": "application/pdf"},
        )
        for _ in range(10):
            if getattr(getattr(uploaded_file, "state", None), "name", "ACTIVE") == "ACTIVE":
                break
            await asyncio.sleep(1.5)
            uploaded_file = await asyncio.to_thread(client.files.get, name=uploaded_file.name)

        gen_prompt = f"""
Analyze the attached PDF carefully (concepts, formulas, tables, diagrams, numericals).
Create {n} complete, exam-grade MCQs for UPSSSC JE ({subject_hint}).
Rules:
1. Self-contained questions under 250 chars; 4 complete distinct options under 90 chars each (no A)/B) prefixes or exam/year tags in options).
2. Crisp explanation under 185 chars. Verify all numerical calculations and units.
3. Never invent facts not supported by the PDF.
"""
        gen_resp = await _call_with_retry(
            client.models.generate_content,
            model=GENERATOR_MODEL,
            contents=[uploaded_file, gen_prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=QuestionBatchPayload,
                temperature=0.35,
            ),
        )
        raw_text = (getattr(gen_resp, "text", None) or "").strip()
        if not raw_text:
            return [], "कोई सवाल प्राप्त नहीं हुआ।"

        batch = QuestionBatchPayload.model_validate_json(raw_text)
        raw_items = [
            q for q in batch.questions
            if q.question.strip().lower()[:140] not in existing_sigs
        ]
        if not raw_items:
            return [], "सभी सवाल पहले से मौजूद हैं।"

        await asyncio.sleep(RATE_LIMIT_DELAY_SEC)

        audit_payload = [
            {
                "index": i,
                "question": q.question,
                "options": q.options.model_dump(),
                "correct_answer": q.correct_answer,
                "explanation": q.explanation,
            }
            for i, q in enumerate(raw_items)
        ]
        review_prompt = f"""
Audit every MCQ below strictly against the attached PDF.
Check completeness, 4 distinct options, exact answer key, recalculated math/units, and source consistency.
Reject any flawed or unsupported item.

Items:
{json.dumps(audit_payload, ensure_ascii=False)}
"""
        rev_resp = await _call_with_retry(
            client.models.generate_content,
            model=REVIEWER_MODEL,
            contents=[uploaded_file, review_prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ReviewBatchPayload,
                temperature=0.1,
            ),
        )
        rev_text = (getattr(rev_resp, "text", None) or "").strip()
        if not rev_text:
            return [], "ऑडिट प्रक्रिया पूरी नहीं हुई।"

        rev_obj = ReviewBatchPayload.model_validate_json(rev_text)
        verdict_map = {v.index: v for v in rev_obj.reviews}
        accepted = _finalize_reviewed(raw_items, verdict_map, category, subject_hint, existing_sigs)
        return accepted, "OK"

    except Exception as exc:
        logger.exception("PDF processing error")
        return [], str(exc)

    finally:
        if uploaded_file is not None and getattr(uploaded_file, "name", None):
            try:
                await asyncio.to_thread(client.files.delete, name=uploaded_file.name)
            except Exception:
                pass


def save_bank(
    questions: List[Dict[str, Any]],
    json_path: str = "questions.json",
    overwrite: bool = False,
) -> int:
    existing: List[Dict[str, Any]] = []
    if not overwrite and os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, list):
                    existing = loaded
        except Exception:
            existing = []

    seen = {str(x.get("question", "")).strip().lower()[:140] for x in existing}
    added = 0
    for q in questions:
        sig = str(q.get("question", "")).strip().lower()[:140]
        if sig and sig not in seen:
            existing.append(q)
            seen.add(sig)
            added += 1

    if overwrite or added > 0:
        tmp = f"{json_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(existing, f, ensure_ascii=False, indent=2)
        os.replace(tmp, json_path)

    return added
