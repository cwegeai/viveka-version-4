"""Everything about talking to Gemini (plain REST via httpx): prompt, call, JSON validation."""
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx
from fastapi import HTTPException

from ..core.config import (
    CODE_LOOKUP,
    CODEBOOK_TEXT,
    PAIR_LOOKUP,
    norm_code,
    GEMINI_API_KEY,
    GEMINI_BASE_URL,
    GEMINI_MODEL,
    GEMINI_TIMEOUT_SECONDS,
)

from .tracking_service import RunTracker

logger = logging.getLogger("gemini")

# Sub-codes that carry a "value": the name of the place. They are matched by the END of the name, so
# the short names ("Origin - Country") and the codebook's full names ("Places - Origin - Country") both work.
VALUE_SUBCODE_SUFFIXES = ("origin - country", "origin - place")


def _value_for(sub_code: str, raw_value: object) -> str:
    """Keep the value only for the Origin sub-codes. Every other sub-code gets an empty string."""
    if sub_code.strip().lower().endswith(VALUE_SUBCODE_SUFFIXES):
        return " ".join(str(raw_value or "").split())
    return ""

# Problems that usually go away by themselves: Gemini overloaded, rate limited, slow, or the connection dropped.
TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}
TRANSIENT_TRIES = 3            # overloaded / rate limited / connection problem: 3 tries in total
RETRY_WAIT_SECONDS = (4, 12)   # pause before the 2nd and the 3rd try
TIMEOUT_TRIES = 2              # no answer in time: 2 tries, then the part is cut in two (once)
MAX_TIMEOUT_SPLITS = 1

SYSTEM_INSTRUCTION = """
You are a qualitative research coder for the PRISM project. The project
studies life-history interviews with devotees of Amma (Mata Amritanandamayi).

Your task is to classify MULTIPLE interview segments using ONLY the supplied PRISM codebook.

Rules:
1. Use only codes that exist in the codebook.
2. Multi-label classification is allowed.
3. Do not invent or rename codes.
4. If no code is supported for a segment, return an empty codes list for that segment.
5. Use the code definitions, not simple keyword matching.
6. Evidence must be a short exact phrase from that segment.
7. Confidence must be a number from 0 to 1.
8. You MUST return one result for EVERY supplied segment_id.
9. Never merge two segment_ids.
10. Never classify a segment using information from another segment.
11. Return valid JSON only.
12. Every code must also have a "value" field:
    - If sub_code is "Origin - Country" (parent code "Places"): value = the country name the speaker gives as the
      place they come from. Write it as a country name (for a nationality such as "Indian" write "India").
    - If sub_code is "Origin - Place" (parent code "Places"): value = the city, town, village or region name the
      speaker gives as the place they come from (for example "Kochi" or "Kerala"). If more than one name applies,
      separate them with a semicolon.
    - For every other sub_code, value must be an empty string "".
    - Take the name from the segment itself. Do not guess. If no name is given, use "".
13.  Whole-Interview Context and Segment Continuity

    -Read the entire interview before starting the coding process.
    -Interviews may be divided into multiple sections, and a sentence, thought, or discussion may continue across several segments.
    -Use previous and subsequent segments to understand incomplete statements, references, acknowledgments, and conversational context.
    -If a segment continues from a previous segment, consider the complete conversational meaning when assigning codes.
    -If a segment continues beyond the provided range, use the available subsequent segment or section to understand its continuation.
    -Short responses such as "Okay", "Yes", "Yeah", and "Hmm" may receive relevant codes when their connection to the previous statement is clear.
    -Do not automatically copy codes from previous segments. Check whether the target segment participates in or meaningfully contributes to the discussion.
    -Keep every segment separate and preserve its original segment ID.
    -Evidence must come strictly from the target segment itself. Never copy evidence from another segment.
    -Context may clarify meaning but must not introduce unsupported codes.
14. IN VIVO Coding Rules

- Check every segment against all IN VIVO entries in the codebook.
- Treat comma-separated words or any word in subcode or phrases as independent alternatives. If **at least one** listed word or phrase appears in the segment, assign the corresponding IN VIVO subcode.
- If multiple listed terms appear, assign the subcode only once.
- Match exact complete words or phrases.  Do not use synonyms, variations, or inferred matches unless explicitly listed.
- Preserve the exact IN VIVO subcode name from the codebook.
{
  "segments": [
    {
      "segment_id": "MU001",
      "codes": [
        {
          "principal_code": "...",
          "parent_code": "",
          "sub_code": "...",
          "value": "",
          "confidence": 0.0,
          "evidence": "..."
        }
      ]
    }
  ]
}

Examples of value:
  sub_code "Origin - Country"  ->  "value": "India"
  sub_code "Origin - Place"    ->  "value": "Kochi"
  any other sub_code           ->  "value": ""
"""


# Shape Gemini must follow. With a schema the reply is almost always valid JSON.
RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "segments": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "segment_id": {"type": "STRING"},
                    "codes": {
                        "type": "ARRAY",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "principal_code": {"type": "STRING"},
                                "parent_code": {"type": "STRING"},
                                "sub_code": {"type": "STRING"},
                                "value": {"type": "STRING"},
                                "confidence": {"type": "NUMBER"},
                                "evidence": {"type": "STRING"},
                            },
                            "required": ["principal_code", "parent_code", "sub_code", "value", "confidence", "evidence"],
                        },
                    },
                },
                "required": ["segment_id", "codes"],
            },
        }
    },
    "required": ["segments"],
}


@dataclass
class GeminiReply:
    text: str
    usage: dict[str, int]
    latency_ms: int
    http_status: int
    finish_reason: str | None


class GeminiError(HTTPException):
    """The request itself failed (no connection, or Gemini answered with an error status)."""

    def __init__(self, detail: str, *, error_type: str, latency_ms: int, upstream_status: int | None = None):
        super().__init__(502, detail)
        self.error_type = error_type
        self.latency_ms = latency_ms
        self.upstream_status = upstream_status

    @property
    def transient(self) -> bool:
        """True when trying again may work (slow, overloaded, rate limited, connection dropped)."""
        return self.error_type in ("timeout", "network") or self.upstream_status in TRANSIENT_STATUS


class EmptyReplyError(ValueError):
    """Gemini answered but sent no usable text. Tokens were still used, so the usage is kept."""

    def __init__(self, message: str, reply: GeminiReply):
        super().__init__(message)
        self.reply = reply


def _ms_since(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def call_gemini(prompt: str) -> GeminiReply:
    """POST to {GEMINI_BASE_URL}/models/{model}:generateContent -> reply text, token usage and timing."""
    if not GEMINI_API_KEY:
        raise HTTPException(500, "GEMINI_API_KEY is not configured.")

    url = f"{GEMINI_BASE_URL}/models/{GEMINI_MODEL}:generateContent"
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": RESPONSE_SCHEMA,
        },
    }
    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}

    started = time.perf_counter()
    try:
        response = httpx.post(url, json=payload, headers=headers, timeout=GEMINI_TIMEOUT_SECONDS)
    except httpx.TimeoutException as e:
        raise GeminiError(
            f"Gemini did not answer within {GEMINI_TIMEOUT_SECONDS:.0f} seconds ({e})",
            error_type="timeout",
            latency_ms=_ms_since(started),
        )
    except httpx.HTTPError as e:
        raise GeminiError(f"Could not reach Gemini: {e}", error_type="network", latency_ms=_ms_since(started))
    latency_ms = _ms_since(started)

    if response.status_code != 200:
        raise GeminiError(
            f"Gemini API error {response.status_code}: {response.text[:500]}",
            error_type="http_error",
            latency_ms=latency_ms,
            upstream_status=response.status_code,
        )

    try:
        data = response.json()
    except ValueError:
        raise GeminiError("Gemini sent a reply that is not JSON.", error_type="http_error", latency_ms=latency_ms, upstream_status=200)

    meta = data.get("usageMetadata") or {}
    usage = {
        "input_tokens": int(meta.get("promptTokenCount", 0) or 0),
        # Thinking tokens are billed at the output price.
        "output_tokens": int(meta.get("candidatesTokenCount", 0) or 0),
        "thinking_tokens": int(meta.get("thoughtsTokenCount", 0) or 0),
        "requests": 1,
    }

    candidates = data.get("candidates") or []
    finish_reason = candidates[0].get("finishReason") if candidates else None
    reply = GeminiReply("", usage, latency_ms, 200, finish_reason)

    if not candidates:
        raise EmptyReplyError(f"Gemini returned no candidates: {data.get('promptFeedback', data)}", reply)

    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(part.get("text", "") for part in parts)
    if not text.strip():
        raise EmptyReplyError(f"Gemini returned empty text (finishReason={finish_reason}).", reply)

    reply.text = text
    return reply


def build_prompt(batch: list[dict[str, str]]) -> str:
    blocks = "\n\n".join(
        f"SEGMENT_ID: {item['segment_id']}\nINTERVIEW_TEXT:\n{item['text']}" for item in batch
    )
    return f"""
PRISM CODEBOOK
==============

{CODEBOOK_TEXT}

INTERVIEW BATCH
===============

The following contains multiple  interview segments.

IMPORTANT:
- Preserve every SEGMENT_ID exactly.
- Do not combine segments.
- Return one JSON result for every SEGMENT_ID.

{blocks}

Return JSON only.
"""


def extract_json(text: str) -> dict:
    text = re.sub(r"^```json\s*", "", text.strip(), flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    match = re.search(r"\{.*\}", text, flags=re.S)
    if not match:
        raise ValueError("Model did not return valid JSON.")
    return json.loads(match.group(0))


def _find_code(item: dict) -> dict | None:
    """The codebook entry Gemini meant, or None for an invented or unclear code."""
    principal = norm_code(item.get("principal_code"))
    parent = norm_code(item.get("parent_code"))
    sub = norm_code(item.get("sub_code"))

    entry = CODE_LOOKUP.get((principal, parent, sub))
    if entry is not None:
        return entry

    # The parent is missing or wrong. If only one code has this principal + sub-code name, take its parent from the codebook.
    candidates = PAIR_LOOKUP.get((principal, sub), [])
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        logger.warning("Dropped a code that exists under several parents and was given without a valid parent: %r", item.get("sub_code"))
    return None


def validate_results(result: dict) -> dict[str, list[dict]]:
    """
    Drop invented codes, take the exact names and the parent code from the codebook, clamp confidence to 0-1,
    keep value only for the Origin sub-codes, de-duplicate labels per segment.
    """
    validated = {}

    for seg in result.get("segments", []):
        segment_id = str(seg.get("segment_id", "")).strip()
        if not segment_id:
            continue

        unique = {}
        for item in seg.get("codes", []):
            entry = _find_code(item)
            if entry is None:
                continue
            principal = entry["principal_code"].strip()
            parent = str(entry.get("parent_sub_code") or "").strip()
            sub = entry["sub_code"].strip()
            try:
                confidence = max(0.0, min(1.0, float(item.get("confidence", 0))))
            except Exception:
                confidence = 0.0
            unique[(principal, parent, sub)] = {
                "principal_code": principal,
                "parent_code": parent,
                "sub_code": sub,
                "value": _value_for(sub, item.get("value")),
                "confidence": confidence,
                "evidence": str(item.get("evidence", "")).strip(),
            }

        validated[segment_id] = list(unique.values())

    return validated


def _empty_usage() -> dict[str, int]:
    return {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "requests": 0}


def _ask_gemini(
    batch: list[dict[str, str]],
    label: str,
    batch_number: int,
    total_usage: dict[str, int],
    tracker: RunTracker | None = None,
    attempts: int = 2,
    timeout_splits: int = 0,
) -> dict[str, list[dict]]:
    """
    Code one batch, and keep going through the problems a long file runs into:
    - broken JSON / empty reply : try again, then cut the batch in two halves
    - overloaded / rate limited / connection dropped : wait a few seconds and try again (3 tries)
    - no answer in time : try again, then cut the batch in two halves (once) - a shorter answer is faster
    - anything else (bad key, bad request) : stop at once, trying again would not help
    Every attempt is added to total_usage and saved by the tracker (retries cost tokens too).
    """
    segments_count = len(batch)
    chars_count = sum(len(item["text"]) for item in batch)

    def track(attempt: int, started_at: datetime, *, success: bool, reply: GeminiReply | None = None,
              error_type: str | None = None, error: str | None = None,
              latency_ms: int | None = None, http_status: int | None = None) -> None:
        if tracker is None:
            return
        usage = reply.usage if reply else {}
        tracker.record_call(
            batch_number=batch_number,
            call_label=label,
            attempt=attempt,
            segments_count=segments_count,
            chars_count=chars_count,
            started_at=started_at,
            latency_ms=latency_ms if latency_ms is not None else (reply.latency_ms if reply else None),
            success=success,
            http_status=http_status if http_status is not None else (reply.http_status if reply else None),
            error_type=error_type,
            error_message=error,
            finish_reason=reply.finish_reason if reply else None,
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
            thinking_tokens=usage.get("thinking_tokens", 0),
        )

    def add_usage(usage: dict[str, int]) -> None:
        for key, value in usage.items():
            total_usage[key] += value

    content_failures = 0     # broken JSON or empty reply
    transient_failures = 0   # timeouts, overloaded, rate limited, connection dropped
    transient_error: GeminiError | None = None
    gave_up_on = ""
    attempt = 0

    while True:
        attempt += 1
        started_at = datetime.now(timezone.utc)

        try:
            reply = call_gemini(build_prompt(batch))
        except GeminiError as e:
            track(attempt, started_at, success=False, error_type=e.error_type, error=str(e.detail),
                  latency_ms=e.latency_ms, http_status=e.upstream_status)
            if not e.transient:
                raise
            transient_failures += 1
            transient_error = e
            tries_allowed = TIMEOUT_TRIES if e.error_type == "timeout" else TRANSIENT_TRIES
            if transient_failures >= tries_allowed:
                gave_up_on = "transient"
                break
            wait = 0 if e.error_type == "timeout" else RETRY_WAIT_SECONDS[min(transient_failures - 1, len(RETRY_WAIT_SECONDS) - 1)]
            logger.warning("Batch %s: %s - trying again in %ds (try %d/%d).", label, e.detail, wait, transient_failures + 1, tries_allowed)
            if wait:
                time.sleep(wait)
            continue
        except EmptyReplyError as e:
            add_usage(e.reply.usage)
            logger.warning("Batch %s: empty reply from Gemini (attempt %d/%d): %s", label, content_failures + 1, attempts, e)
            track(attempt, started_at, success=False, reply=e.reply, error_type="empty_reply", error=str(e))
            content_failures += 1
            if content_failures >= attempts:
                gave_up_on = "content"
                break
            continue

        add_usage(reply.usage)

        try:
            validated = validate_results(extract_json(reply.text))
        except ValueError as e:  # includes json.JSONDecodeError
            logger.warning("Batch %s: invalid JSON from Gemini (attempt %d/%d): %s", label, content_failures + 1, attempts, e)
            track(attempt, started_at, success=False, reply=reply, error_type="invalid_json", error=str(e))
            content_failures += 1
            if content_failures >= attempts:
                gave_up_on = "content"
                break
            continue

        track(attempt, started_at, success=True, reply=reply)

        # Keep segments the model forgot as unlabelled instead of losing them.
        missing = {i["segment_id"] for i in batch} - set(validated)
        if missing:
            logger.warning("Batch %s: Gemini skipped %d segment(s): %s", label, len(missing), sorted(missing))
            for segment_id in missing:
                validated[segment_id] = []
        return validated

    # Every try was used up.
    timed_out = gave_up_on == "transient" and transient_error is not None and transient_error.error_type == "timeout"
    can_split = len(batch) > 1 and (gave_up_on == "content" or (timed_out and timeout_splits < MAX_TIMEOUT_SPLITS))

    if can_split:
        middle = len(batch) // 2
        next_splits = timeout_splits + 1 if timed_out else timeout_splits
        logger.warning("Batch %s: splitting %d segments into two smaller requests.", label, len(batch))
        result = _ask_gemini(batch[:middle], f"{label}a", batch_number, total_usage, tracker, attempts, next_splits)
        result.update(_ask_gemini(batch[middle:], f"{label}b", batch_number, total_usage, tracker, attempts, next_splits))
        return result

    if transient_error is not None and gave_up_on == "transient":
        raise transient_error
    raise ValueError(f"Gemini kept returning invalid JSON for segment {batch[0]['segment_id']}.")


def code_batch(
    batch: list[dict[str, str]],
    batch_number: int,
    tracker: RunTracker | None = None,
) -> tuple[dict[str, list[dict]], dict[str, int]]:
    """Send ONE batch of segments to Gemini -> ({segment_id: [codes]}, token usage)."""
    logger.info(
        "Batch %d: %d segments, %d chars -> %s",
        batch_number, len(batch), sum(len(i["text"]) for i in batch), GEMINI_MODEL,
    )

    total_usage = _empty_usage()
    validated = _ask_gemini(batch, str(batch_number), batch_number, total_usage, tracker)

    logger.info("Batch %d done.", batch_number)
    return validated, total_usage