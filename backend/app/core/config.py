"""Settings + codebook loading."""
import json
from collections import Counter
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parents[1]  # project root (next to main.py)
load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_BASE_URL = os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
GEMINI_TIMEOUT_SECONDS = float(os.getenv("GEMINI_TIMEOUT_SECONDS", "180"))

# Cost printing. gemini-2.5-flash list price, USD per 1 million tokens
# (output price also covers the model's "thinking" tokens).
GEMINI_INPUT_PRICE_PER_M = float(os.getenv("GEMINI_INPUT_PRICE_PER_M", "0.30"))
GEMINI_OUTPUT_PRICE_PER_M = float(os.getenv("GEMINI_OUTPUT_PRICE_PER_M", "2.50"))
# Approximate exchange rate - change it in .env (USD_TO_INR=...) to the current rate.
USD_TO_INR = float(os.getenv("USD_TO_INR", "96.5"))
CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:5173").split(",")]

CODEBOOK_PATH = BASE_DIR / "codebook.json"

# Interview-content characters per Gemini request (not the codebook size).
BATCH_CHAR_LIMIT = 5000
# Max Gemini requests running at the same time.
MAX_CONCURRENT_GEMINI_BATCHES = 4


def _load_codebook() -> list[dict]:
    with open(CODEBOOK_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["codes"]


CODEBOOK = _load_codebook()

def norm_code(text: object) -> str:
    """Compare codes ignoring upper/lower case and extra spaces (the codebook has names like '3  - What do you give back')."""
    return " ".join(str(text or "").split()).casefold()


def _parent_of(code: dict) -> str:
    return str(code.get("parent_sub_code") or "").strip()


# The codebook as plain text for the Gemini prompt. "Parent code" is shown only for nested sub-codes.
CODEBOOK_TEXT = "\n\n".join(
    f"Principal Code: {c['principal_code']}\n"
    + (f"Parent code: {_parent_of(c)}\n" if _parent_of(c) else "")
    + f"Sub-code: {c['sub_code']}\n"
    + f"Explanation: {c.get('explanation', '')}"
    for c in CODEBOOK
)

# (principal, parent, sub) -> the codebook entry. parent is "" for a top-level sub-code.
# Used to reject invented codes and to take the exact spelling and the parent code from the codebook.
CODE_LOOKUP = {(norm_code(c["principal_code"]), norm_code(_parent_of(c)), norm_code(c["sub_code"])): c for c in CODEBOOK}

# (principal, sub) -> entries. A few sub-codes (for example "Everything") exist under several parents.
PAIR_LOOKUP: dict[tuple[str, str], list[dict]] = {}
for _c in CODEBOOK:
    PAIR_LOOKUP.setdefault((norm_code(_c["principal_code"]), norm_code(_c["sub_code"])), []).append(_c)

# Valid (principal, sub) pairs (kept for older code that imports it).
ALLOWED_CODES = {(c["principal_code"].strip(), c["sub_code"].strip()) for c in CODEBOOK}


def _hex(code: dict) -> str | None:
    return str(code["color"]).lstrip("#").upper() if code.get("color") else None


# Colors come from the codebook, one per code, as hex without '#', e.g. "0A8DAF".
CODE_COLORS = {key: _hex(c) for key, c in CODE_LOOKUP.items() if _hex(c)}

# Fallback for a code without its own color: the color most of that principal code's codes use.
_colors_by_principal: dict[str, Counter] = {}
for _c in CODEBOOK:
    if _hex(_c):
        _colors_by_principal.setdefault(norm_code(_c["principal_code"]), Counter())[_hex(_c)] += 1
PRINCIPAL_COLORS = {principal: counter.most_common(1)[0][0] for principal, counter in _colors_by_principal.items()}


def color_for(principal_code: str, parent_code: str, sub_code: str) -> str | None:
    """Hex color of one code (its own color from the codebook, else its principal code's color)."""
    return CODE_COLORS.get((norm_code(principal_code), norm_code(parent_code), norm_code(sub_code))) or PRINCIPAL_COLORS.get(
        norm_code(principal_code)
    )


# Neon (PostgreSQL) connection string, e.g.
# postgresql://user:password@ep-xxxx-pooler.region.aws.neon.tech/neondb?sslmode=require
# Leave empty to run without saving anything to a database.
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()