"""Saves every analysis run and every Gemini call to the database (Neon).

Best effort: if the database is missing, slow or down, the problem is logged and the
user's coding run carries on. Tracking is switched off when DATABASE_URL is empty.
"""
import hashlib
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import UUID, uuid4

import psycopg

from ..core.config import (
    BATCH_CHAR_LIMIT,
    DATABASE_URL,
    GEMINI_INPUT_PRICE_PER_M,
    GEMINI_MODEL,
    GEMINI_OUTPUT_PRICE_PER_M,
    MAX_CONCURRENT_GEMINI_BATCHES,
    USD_TO_INR,
)
from ..core.database import CALL_COLUMNS, CALLS_TABLE, RUN_COLUMNS, RUNS_TABLE, connect, ensure_tables

logger = logging.getLogger("tracking")


def calc_cost(input_tokens: int, output_tokens: int, thinking_tokens: int = 0) -> tuple[float, float]:
    """(USD, INR). Thinking tokens are billed at the output price."""
    usd = (
        input_tokens * GEMINI_INPUT_PRICE_PER_M + (output_tokens + thinking_tokens) * GEMINI_OUTPUT_PRICE_PER_M
    ) / 1_000_000
    return usd, usd * USD_TO_INR


class RunTracker:
    """One instance per uploaded file. Safe to use from several threads."""

    def __init__(self, run_id: UUID, enabled: bool, t0: float | None):
        self.run_id = run_id
        self.enabled = enabled
        self._t0 = t0  # time.perf_counter() when the upload was received
        self._lock = threading.Lock()
        self._totals_lock = threading.Lock()  # one writer of the run totals at a time
        self._finished = False
        self._totals = {"requests": 0, "failed": 0, "input": 0, "output": 0, "thinking": 0}
        self._conn: psycopg.Connection | None = None  # one connection per run, reused for all its writes
        self._conn_lock = threading.Lock()

    # ------------------------------------------------------------ start
    @classmethod
    def start(
        cls,
        *,
        file_name: str,
        raw: bytes,
        content_type: str | None,
        endpoint: str,
        user_id: str | None = None,
        t0: float | None = None,
    ) -> "RunTracker":
        """Open a 'running' record for an uploaded file. Never raises. user_id = app_users.id of the logged-in user."""
        tracker = cls(uuid4(), enabled=bool(DATABASE_URL), t0=t0)
        if not tracker.enabled:
            return tracker

        size = len(raw)
        values = {
            "id": tracker.run_id,
            "user_id": user_id,
            "status": "running",
            "endpoint": endpoint,
            "file_name": file_name or "",
            "file_extension": Path(file_name or "").suffix.lower().lstrip("."),
            "file_content_type": content_type,
            "file_size_bytes": size,
            "file_size_mb": round(size / 1024 / 1024, 3),
            "file_sha256": hashlib.sha256(raw).hexdigest(),
            "model": GEMINI_MODEL,
            "input_price_per_m": GEMINI_INPUT_PRICE_PER_M,
            "output_price_per_m": GEMINI_OUTPUT_PRICE_PER_M,
            "usd_to_inr": USD_TO_INR,
            "batch_char_limit": BATCH_CHAR_LIMIT,
            "max_parallel": MAX_CONCURRENT_GEMINI_BATCHES,
            "gemini_requests": 0,
            "gemini_failed_requests": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "total_tokens": 0,
            "cost_usd": 0,
            "cost_inr": 0,
            "started_at": datetime.now(timezone.utc),
        }

        tracker._save(lambda: tracker._insert(RUNS_TABLE, RUN_COLUMNS, values), "the new run", create_tables=True)
        # TESTING ONLY - print the saved run row (remove the "# " to turn on):
        tracker._print_saved_row(RUNS_TABLE, "id = %(id)s", {"id": tracker.run_id})
        return tracker

    # ------------------------------------------------------------ during the run
    def set_plan(self, *, total_rows: int, total_segments: int, total_batches: int) -> None:
        """How big the job turned out to be."""
        self._update(
            {"total_rows": total_rows, "total_segments": total_segments, "total_batches": total_batches},
            "the job size",
        )

    def record_call(
        self,
        *,
        batch_number: int,
        call_label: str,
        attempt: int,
        segments_count: int,
        chars_count: int,
        started_at: datetime,
        latency_ms: int | None,
        success: bool,
        http_status: int | None = None,
        error_type: str | None = None,
        error_message: str | None = None,
        finish_reason: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        thinking_tokens: int = 0,
    ) -> None:
        """Save one request to Gemini (called from the worker threads)."""
        cost_usd, _ = calc_cost(input_tokens, output_tokens, thinking_tokens)
        with self._lock:
            self._totals["requests"] += 1
            self._totals["failed"] += 0 if success else 1
            self._totals["input"] += input_tokens
            self._totals["output"] += output_tokens
            self._totals["thinking"] += thinking_tokens
            arrived_late = self._finished  # the run was already closed (e.g. the user cancelled)

        values = {
            "run_id": self.run_id,
            "batch_number": batch_number,
            "call_label": call_label,
            "attempt": attempt,
            "segments_count": segments_count,
            "chars_count": chars_count,
            "started_at": started_at,
            "latency_ms": latency_ms,
            "http_status": http_status,
            "success": success,
            "error_type": error_type,
            "error_message": (error_message or None) and error_message[:2000],
            "finish_reason": finish_reason,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "thinking_tokens": thinking_tokens,
            "total_tokens": input_tokens + output_tokens + thinking_tokens,
            "cost_usd": cost_usd,
        }
        self._save(lambda: self._insert(CALLS_TABLE, CALL_COLUMNS, values), "a Gemini call")
        # TESTING ONLY - print the saved call row (remove the "# " to turn on):
        self._print_saved_row(
            CALLS_TABLE,
            "run_id = %(run_id)s AND call_label = %(call_label)s AND attempt = %(attempt)s",
            {"run_id": self.run_id, "call_label": call_label, "attempt": attempt},
        )

        if arrived_late:
            # Requests that were already with Gemini still cost tokens - keep the run totals right.
            self._write_totals({}, "the final token totals")

    # ------------------------------------------------------------ end
    def finish(
        self,
        status: str,
        *,
        error: str | None = None,
        summary: dict[str, int] | None = None,
        output_rows: int | None = None,
        timings: dict[str, int] | None = None,
    ) -> None:
        """Close the run: totals, cost, timings and result. status = completed | failed | cancelled."""
        with self._lock:
            self._finished = True

        values: dict[str, Any] = {
            "status": status,
            "error_message": (error or None) and error[:2000],
            "finished_at": datetime.now(timezone.utc),
            "total_latency_ms": int((time.perf_counter() - self._t0) * 1000) if self._t0 else None,
            "output_rows": output_rows,
            **(timings or {}),
        }
        if summary:
            values["segments_with_code"] = summary["coded"]
            values["segments_without_code"] = summary["uncoded"]

        self._write_totals(values, "the run result")
        # TESTING ONLY - print the final run row (remove the "# " to turn on):
        self._print_saved_row(RUNS_TABLE, "id = %(id)s", {"id": self.run_id})

    # ------------------------------------------------------------ internals
    def _write_totals(self, extra: dict[str, Any], what: str) -> None:
        """Save the token totals and cost (plus any extra values). Always writes the newest totals."""
        with self._totals_lock:
            with self._lock:
                t = dict(self._totals)
            cost_usd, cost_inr = calc_cost(t["input"], t["output"], t["thinking"])
            self._update(
                {
                    "gemini_requests": t["requests"],
                    "gemini_failed_requests": t["failed"],
                    "input_tokens": t["input"],
                    "output_tokens": t["output"],
                    "thinking_tokens": t["thinking"],
                    "total_tokens": t["input"] + t["output"] + t["thinking"],
                    "cost_usd": cost_usd,
                    "cost_inr": cost_inr,
                    **extra,
                },
                what,
            )

    def _update(self, values: dict[str, Any], what: str) -> None:
        self._save(lambda: self._update_run(values), what)

    def _save(self, work: Callable[[], Any], what: str, create_tables: bool = False) -> None:
        if not self.enabled:
            return
        try:
            if create_tables:
                ensure_tables()
            work()
        except Exception:
            logger.exception("Could not save %s to the database. The analysis itself is not affected.", what)
            self.enabled = False  # stop trying for this run - avoids waiting on a broken connection again
            self._close()
        else:
            if self._finished:
                self._close()  # the run is closed: do not keep the connection open

    # ------------------------------------------------------------ plain SQL
    @staticmethod
    def _checked(values: dict[str, Any], allowed: frozenset[str]) -> list[str]:
        unknown = set(values) - allowed
        if unknown:
            raise ValueError(f"Unknown column(s): {sorted(unknown)}")
        return list(values)

    def _insert(self, table: str, allowed: frozenset[str], values: dict[str, Any]) -> None:
        columns = self._checked(values, allowed)
        sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(f'%({c})s' for c in columns)})"
        self._execute(sql, values)

    def _update_run(self, values: dict[str, Any]) -> None:
        columns = self._checked(values, RUN_COLUMNS)
        assignments = ", ".join(f"{c} = %({c})s" for c in columns)
        self._execute(f"UPDATE {RUNS_TABLE} SET {assignments} WHERE id = %(_run_id)s", {**values, "_run_id": self.run_id})

    def _execute(self, sql: str, params: dict[str, Any]) -> None:
        """Run one statement on this run's connection. If Neon closed the idle connection, open a new one and retry once."""
        with self._conn_lock:
            for attempt in (1, 2):
                try:
                    if self._conn is None or self._conn.closed or self._conn.broken:
                        self._conn = connect()
                    self._conn.execute(sql, params)
                    return
                except (psycopg.OperationalError, psycopg.InterfaceError):
                    self._close_locked()
                    if attempt == 2:
                        raise

    def _close(self) -> None:
        with self._conn_lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    # ===== TESTING ONLY: print a row after it was saved ==================================
    # To turn on: remove the "# " in front of every line of this block, and in front of the
    # "tracker._print_saved_row(...)" / "self._print_saved_row(...)" lines marked TESTING ONLY above.
    # Do not leave it on in production: it reads the row back from Neon after every save.
    #
    def _print_saved_row(self, table: str, where: str, params: dict[str, Any]) -> None:
        """Read the row back from the database and print it in the terminal."""
        if not self.enabled:
            return
        try:
            with connect() as connection:
                cursor = connection.execute(f"SELECT * FROM {table} WHERE {where} ORDER BY 1 DESC LIMIT 1", params)
                row = cursor.fetchone()
                names = [column.name for column in cursor.description]
            print(f"\n======== SAVED ROW in {table} ========", flush=True)
            if row is None:
                print("  (no row found)", flush=True)
            else:
                for name, value in zip(names, row):
                    print(f"  {name:24s} {value}", flush=True)
            print("=" * 40, flush=True)
        except Exception:
            logger.exception("TESTING: could not read the saved row back.")
    # ===== END TESTING ONLY ==============================================================