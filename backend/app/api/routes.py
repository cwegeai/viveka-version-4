"""HTTP endpoints only. All real work is done in /services."""
import asyncio
import base64
import io
import json
import logging
import time
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, File, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from ..auth_repository import AuthRepository
from ..config import get_settings
from ..core.config import BATCH_CHAR_LIMIT, CODEBOOK, MAX_CONCURRENT_GEMINI_BATCHES
from ..services.file_service import (
    DOCX_MEDIA_TYPE,
    XLSX_MEDIA_TYPE,
    build_docx_bytes,
    build_output_filename,
    build_xlsx_bytes,
    read_input_file,
)
from ..services.processing_service import process_segments, summarize_coding
from ..services.tracking_service import RunTracker

logger = logging.getLogger("api")

router = APIRouter()


def _content_disposition(filename: str) -> str:
    """Header that also works for non-English file names."""
    ascii_name = filename.encode("ascii", "ignore").decode().replace('"', "") or "prism_coded"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


def _file_response(content: bytes, media_type: str, filename: str) -> StreamingResponse:
    return StreamingResponse(
        io.BytesIO(content),
        media_type=media_type,
        headers={"Content-Disposition": _content_disposition(filename)},
    )


def _ms(since: float) -> int:
    return int((time.perf_counter() - since) * 1000)


_auth_repository: AuthRepository | None = None


def _bearer_token(authorization: str | None) -> str | None:
    """'Bearer abc123' -> 'abc123' (same rule as the rest of the app)."""
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


async def _current_user_id(authorization: str | None) -> str | None:
    """
    app_users.id of the logged-in user, or None when nobody is logged in, the login has expired,
    or the users database cannot be reached. Coding never waits on, or fails because of, this check.
    """
    token = _bearer_token(authorization)
    if not token:
        return None

    global _auth_repository
    try:
        if _auth_repository is None:
            _auth_repository = AuthRepository(get_settings())
        user = await asyncio.to_thread(_auth_repository.get_user_by_session_token, token)
        return user.id if user else None
    except Exception:
        logger.warning("Could not check the login for this upload; saving it without a user.", exc_info=True)
        return None


async def _receive_upload(
    file: UploadFile, endpoint: str, user_id: str | None = None
) -> tuple[list[dict[str, Any]], RunTracker, dict[str, int]]:
    """Read the upload, open its tracking record, and parse the rows. Bad files are recorded as failed runs."""
    t0 = time.perf_counter()
    raw = await file.read()
    tracker = await asyncio.to_thread(
        RunTracker.start,
        file_name=file.filename or "",
        raw=raw,
        content_type=file.content_type,
        endpoint=endpoint,
        user_id=user_id,
        t0=t0,
    )

    timings: dict[str, int] = {}
    try:
        if not raw:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")
        t_read = time.perf_counter()
        rows = read_input_file(file.filename or "", raw)
        timings["file_read_ms"] = _ms(t_read)
    except Exception as e:
        message = str(e.detail) if isinstance(e, HTTPException) else str(e)
        await asyncio.to_thread(tracker.finish, "failed", error=message, timings=timings)
        raise
    return rows, tracker, timings


@router.get("/health")
def health():
    return {
        "status": "ok",
        "codes": len(CODEBOOK),
        "batch_char_limit": BATCH_CHAR_LIMIT,
        "max_concurrent_batches": MAX_CONCURRENT_GEMINI_BATCHES,
    }


@router.post("/api/code")
async def code_interview_file(
    file: UploadFile = File(...),
    format: Literal["xlsx", "docx", "both"] = "xlsx",
    authorization: str | None = Header(default=None),
):
    """
    format=xlsx  -> colored Excel file          (default)
    format=docx  -> Word file
    format=both  -> JSON {"excel": <base64>, "word": <base64>}  (one Gemini run, two files)
    """
    logger.info("File received: %s (format=%s)", file.filename, format)

    user_id = await _current_user_id(authorization)
    rows, tracker, timings = await _receive_upload(file, format, user_id)

    t_gemini = time.perf_counter()
    try:
        output = await process_segments(rows, tracker=tracker)
        timings["gemini_ms"] = _ms(t_gemini)

        t_report = time.perf_counter()
        excel = build_xlsx_bytes(output) if format in ("xlsx", "both") else None
        word = build_docx_bytes(output) if format in ("docx", "both") else None
        timings["report_build_ms"] = _ms(t_report)
    except asyncio.CancelledError:
        timings.setdefault("gemini_ms", _ms(t_gemini))
        tracker.finish("cancelled", timings=timings)
        raise
    except Exception as e:
        timings.setdefault("gemini_ms", _ms(t_gemini))
        if isinstance(e, HTTPException):
            message, error = str(e.detail), e
        else:
            logger.exception("Batch processing failed")
            message, error = str(e), HTTPException(status_code=502, detail=str(e))
        await asyncio.to_thread(tracker.finish, "failed", error=message, timings=timings)
        raise error

    await asyncio.to_thread(
        tracker.finish,
        "completed",
        summary=summarize_coding(output),
        output_rows=len(output),
        timings=timings,
    )

    if format == "docx":
        return _file_response(word, DOCX_MEDIA_TYPE, build_output_filename(file.filename or "", "docx"))

    if format == "both":
        return JSONResponse(
            {
                "excel": base64.b64encode(excel).decode("ascii"),
                "word": base64.b64encode(word).decode("ascii"),
            }
        )

    return _file_response(excel, XLSX_MEDIA_TYPE, build_output_filename(file.filename or "", "xlsx"))


@router.post("/api/code/stream")
async def code_interview_file_stream(
    file: UploadFile = File(...),
    authorization: str | None = Header(default=None),
):
    """
    Same work as /api/code?format=both, but the reply is a live stream (one JSON object per line):
      {"type":"start", run_id, total_batches, total_segments, max_parallel, batches:[...]}
      {"type":"batch", batch, status:"running"|"done"|"failed", pending, running, completed, failed, total}
      {"type":"finalizing"}
      {"type":"done", run_id, "summary": {segments, coded, uncoded}, "excel": <base64>, "word": <base64>}
      or {"type":"error", "detail": "..."}
    A bad file is rejected up front with a normal 400 error, before the stream starts.
    """
    logger.info("File received (stream): %s", file.filename)

    user_id = await _current_user_id(authorization)
    rows, tracker, timings = await _receive_upload(file, "stream", user_id)
    queue: asyncio.Queue = asyncio.Queue()

    async def work() -> None:
        t_gemini = time.perf_counter()
        try:
            output = await process_segments(rows, on_progress=queue.put_nowait, tracker=tracker)
            timings["gemini_ms"] = _ms(t_gemini)

            queue.put_nowait({"type": "finalizing"})
            t_report = time.perf_counter()
            excel = await asyncio.to_thread(build_xlsx_bytes, output)
            word = await asyncio.to_thread(build_docx_bytes, output)
            timings["report_build_ms"] = _ms(t_report)

            summary = summarize_coding(output)
            await asyncio.to_thread(
                tracker.finish, "completed", summary=summary, output_rows=len(output), timings=timings
            )
            queue.put_nowait(
                {
                    "type": "done",
                    "run_id": str(tracker.run_id) if tracker.enabled else None,
                    "summary": summary,
                    "excel": base64.b64encode(excel).decode("ascii"),
                    "word": base64.b64encode(word).decode("ascii"),
                }
            )
        except asyncio.CancelledError:
            timings.setdefault("gemini_ms", _ms(t_gemini))
            tracker.finish("cancelled", timings=timings)
            raise
        except Exception as e:
            timings.setdefault("gemini_ms", _ms(t_gemini))
            message = str(e.detail) if isinstance(e, HTTPException) else str(e)
            if not isinstance(e, HTTPException):
                logger.exception("Batch processing failed")
            await asyncio.to_thread(tracker.finish, "failed", error=message, timings=timings)
            queue.put_nowait({"type": "error", "detail": message})
        finally:
            queue.put_nowait(None)  # end of stream

    async def events():
        task = asyncio.create_task(work())
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield json.dumps(event) + "\n"
        finally:
            task.cancel()  # does nothing if finished; stops the work if the browser disconnected

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )