#!/usr/bin/env python3
"""
Estimate GitHub Copilot AI credit usage generated via opencode — TUI edition.

opencode logs per-message token counts (input/output/reasoning/cache) locally
in ~/.local/share/opencode/opencode.db for every request, tagged with the
providerID and modelID actually used. This script reads those logs and shows a
real-time cumulative chart of AI credit consumption across three time ranges:
today, this week, and this month.

This is a *local estimate* based only on requests made through opencode on
this machine. It does not include Copilot usage from other IDEs/clients, and
it will not exactly match GitHub's own billing (rounding, promo pricing
windows, price changes, etc).

Usage:
    uv run estimator.py
    uv run estimator.py --budget 30000
    uv run estimator.py --db /path/to/opencode.db
    uv run estimator.py --interval 15
"""

import argparse
import calendar
import math
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from itertools import accumulate

from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.geometry import Size
from textual.containers import Horizontal, Vertical
from textual.reactive import reactive
from textual.widgets import DataTable, Footer, Header, Label, Tab, Tabs
from textual_plotext import PlotextPlot

if __package__:
    from . import pricing as pricing_source
else:
    import pricing as pricing_source

# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------

DEFAULT_DB = os.path.expanduser("~/.local/share/opencode/opencode.db")
DEFAULT_BUDGET = 50_000
DEFAULT_INTERVAL = 30  # seconds

# Per 1,000,000 tokens in USD: (input, cached_input, cache_write, output).
# Sourced from GitHub's published Copilot pricing docs (see pricing.py),
# cached on disk and refreshed automatically when stale. Populated here from
# the on-disk cache / bundled snapshot only (no network call at import time);
# `main()` and the TUI's background refresh may update it with live data.
PRICING: dict[str, tuple[float, float, float | None, float]]
PRICING_META: pricing_source.PricingMeta
PRICING, PRICING_META = pricing_source.load_pricing(refresh=False)

# ---------------------------------------------------------------------------
# Data layer
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TimeRange:
    """An inclusive-start, exclusive-end range in an aware local timezone."""

    start: datetime
    end: datetime
    label: str

    @property
    def start_ms(self) -> int:
        return int(self.start.timestamp() * 1000)

    @property
    def end_ms(self) -> int:
        return int(self.end.timestamp() * 1000)


def _local_now(now: datetime | None = None) -> datetime:
    return now if now is not None else datetime.now().astimezone()


def _day_range(day: date, now: datetime) -> TimeRange:
    start = datetime.combine(day, datetime.min.time(), tzinfo=now.tzinfo)
    end = start + timedelta(days=1)
    if end > now:
        end = now
    return TimeRange(start, end, day.isoformat())


def parse_week(value: str, now: datetime | None = None) -> date:
    """Parse an ISO week selector and return its Monday."""
    match = re.fullmatch(r"(?:(\d{4})-?W)?(\d{1,2})", value, re.IGNORECASE)
    if not match:
        raise argparse.ArgumentTypeError("week must use YYYY-Www, YYYYWww, or ww format")
    year = int(match.group(1) or _local_now(now).year)
    week = int(match.group(2))
    try:
        return date.fromisocalendar(year, week, 1)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("week must be a valid ISO week number") from exc


def parse_day(value: str, now: datetime | None = None) -> date:
    """Parse an ISO date or the most recent matching bare day of month."""
    current = _local_now(now)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("day must be an ISO date or day number") from exc
    if not re.fullmatch(r"\d{1,2}", value) or not 1 <= int(value) <= 31:
        raise argparse.ArgumentTypeError("day must be an ISO date or a number from 1 to 31")
    wanted = int(value)
    candidate = current.date()
    for _ in range(31):
        if candidate.day == wanted:
            return candidate
        candidate -= timedelta(days=1)
    raise argparse.ArgumentTypeError("day number was not found in the last 31 days")


def parse_hour(value: str, now: datetime | None = None) -> datetime:
    """Parse a local ISO date/hour or the most recent bare hour."""
    current = _local_now(now).replace(minute=0, second=0, microsecond=0)
    if re.fullmatch(r"\d{1,2}", value):
        hour = int(value)
        if not 0 <= hour <= 23:
            raise argparse.ArgumentTypeError("hour must be an ISO hour or a number from 0 to 23")
        candidate = current.replace(hour=hour)
        if candidate > current:
            candidate -= timedelta(days=1)
        return candidate
    normalized = value.replace(" ", "T")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("hour must use YYYY-MM-DDTHH or YYYY-MM-DD HH format") from exc
    was_naive = parsed.tzinfo is None
    if was_naive:
        parsed = parsed.replace(tzinfo=current.tzinfo)
    parsed = parsed.replace(minute=0, second=0, microsecond=0)
    return parsed if was_naive else parsed.astimezone()


def selected_time_range(kind: str, value: str | date | datetime | None = None,
                        now: datetime | None = None) -> TimeRange:
    """Build a calendar or rolling range for a CLI selector or TUI tab."""
    current = _local_now(now)
    if kind == "month":
        month = value if isinstance(value, date) else current.date().replace(day=1)
        start = datetime(month.year, month.month, 1, tzinfo=current.tzinfo)
        end = (start.replace(year=start.year + 1, month=1)
               if start.month == 12 else start.replace(month=start.month + 1))
        if end > current:
            end = current
        return TimeRange(start, end, start.strftime("%Y-%m"))
    if kind == "week":
        monday = value if isinstance(value, date) else current.date() - timedelta(days=current.weekday())
        start = datetime.combine(monday, datetime.min.time(), tzinfo=current.tzinfo)
        return TimeRange(start, min(start + timedelta(days=7), current),
                         f"{monday.isocalendar().year}-W{monday.isocalendar().week:02d}")
    if kind in ("today", "day"):
        day = value if isinstance(value, date) else current.date()
        return _day_range(day, current)
    if kind in ("hour", "hours"):
        hour = value if isinstance(value, datetime) else current - timedelta(hours=1)
        return TimeRange(hour, min(hour + timedelta(hours=1), current),
                         hour.strftime("%Y-%m-%dT%H"))
    raise ValueError(f"Unknown range: {kind}")


def derived_time_ranges(kind: str, value: date | datetime,
                        now: datetime | None = None) -> dict[str, TimeRange]:
    """Build all four calendar ranges around a selected time anchor."""
    current = _local_now(now)
    if kind == "hour":
        hour = value if isinstance(value, datetime) else datetime.combine(
            value, datetime.min.time(), tzinfo=current.tzinfo
        )
        anchor = hour.date()
    elif kind == "day":
        anchor = value if isinstance(value, date) else value.date()
        hour = datetime.combine(anchor, datetime.min.time(), tzinfo=current.tzinfo) + timedelta(hours=12)
    elif kind == "week":
        monday = value if isinstance(value, date) else value.date()
        anchor = monday + timedelta(days=2)
        hour = datetime.combine(anchor, datetime.min.time(), tzinfo=current.tzinfo) + timedelta(hours=12)
    elif kind == "month":
        month = value if isinstance(value, date) else value.date()
        anchor = month.replace(day=15)
        hour = datetime.combine(anchor, datetime.min.time(), tzinfo=current.tzinfo) + timedelta(hours=12)
    else:
        raise ValueError(f"Unknown selector: {kind}")

    week_monday = anchor - timedelta(days=anchor.weekday())
    month = anchor.replace(day=1)
    ranges = {
        "hour": selected_time_range("hour", hour, current),
        "today": selected_time_range("day", anchor, current),
        "week": selected_time_range("week", week_monday, current),
        "month": selected_time_range("month", month, current),
    }
    if kind == "hour":
        ranges["hour"] = selected_time_range("hour", value, current)
    return ranges

def parse_month(value: str) -> date:
    """Parse a YYYY-MM month selector into its first day."""
    if not re.fullmatch(r"\d{4}-\d{2}", value):
        raise argparse.ArgumentTypeError("month must use YYYY-MM format")
    try:
        parsed = datetime.strptime(value, "%Y-%m").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError("month must use YYYY-MM format") from exc
    return parsed.replace(day=1)


def month_bounds(month: date | None = None) -> tuple[datetime, datetime]:
    """Return local start and exclusive end datetimes for a calendar month."""
    if month is None:
        now = datetime.now().astimezone()
        month = now.date().replace(day=1)
    local_tz = datetime.now().astimezone().tzinfo
    start = datetime(month.year, month.month, 1, tzinfo=local_tz)
    if month.month == 12:
        end = datetime(month.year + 1, 1, 1, tzinfo=local_tz)
    else:
        end = datetime(month.year, month.month + 1, 1, tzinfo=local_tz)
    return start, end


def month_label(month: date | None = None) -> str:
    """Return the selected month as YYYY-MM for output labels."""
    if month is None:
        month = datetime.now(timezone.utc).date()
    return month.strftime("%Y-%m")


def is_current_month(month: date | None) -> bool:
    now = datetime.now(timezone.utc).date()
    return month is None or (month.year == now.year and month.month == now.month)


def is_current_period_month(time_range: TimeRange | None, month: date | None) -> bool:
    """Whether a selected range represents the current calendar month."""
    if time_range is not None:
        return False
    return is_current_month(month)


def range_bounds(range_key: str, month: date | None = None) -> tuple[int, int]:
    """Return (start_ms, end_ms) UTC for the given range key."""
    kind = "month" if range_key == "month" else range_key
    period = selected_time_range(kind, month)
    return period.start_ms, period.end_ms


def fetch_rows(db_path: str, time_range: TimeRange) -> list[dict]:
    """
    Return one dict per assistant message within [start_ms, end_ms).
    Each dict has: ts_ms, session_id, session_title, project_name, model, input,
    output, reasoning, cache_read, cache_write.
    """
    if not os.path.exists(db_path):
        return []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    tables = {
        r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    has_v2 = "session_message" in tables
    has_legacy = "message" in tables

    # Newer opencode versions write to session_message (model under $.model);
    # the legacy message table (model under $.modelID) was migrated into it, so
    # only include legacy rows that are missing from session_message.
    selects = []
    if has_v2:
        selects.append(
            """
            SELECT
                sm.time_created AS ts_ms,
                sm.session_id AS session_id,
                COALESCE(s.title, '') AS session_title,
                COALESCE(NULLIF(p.name, ''), p.worktree, '') AS project_name,
                CASE WHEN NULLIF(p.name, '') IS NULL THEN 1 ELSE 0 END AS project_is_path,
                json_extract(sm.data, '$.model.id')            AS model,
                COALESCE(json_extract(sm.data, '$.tokens.input'),       0) AS input,
                COALESCE(json_extract(sm.data, '$.tokens.output'),      0) AS output,
                COALESCE(json_extract(sm.data, '$.tokens.reasoning'),   0) AS reasoning,
                COALESCE(json_extract(sm.data, '$.tokens.cache.read'),  0) AS cache_read,
                COALESCE(json_extract(sm.data, '$.tokens.cache.write'), 0) AS cache_write
            FROM session_message AS sm
            LEFT JOIN session AS s ON s.id = sm.session_id
            LEFT JOIN project AS p ON p.id = s.project_id
            WHERE sm.type = 'assistant'
              AND json_extract(sm.data, '$.model.providerID') = 'github-copilot'
              AND sm.time_created >= :start AND sm.time_created < :end
            """
        )
    if has_legacy:
        dedupe = (
            "AND NOT EXISTS (SELECT 1 FROM session_message s WHERE s.id = m.id)"
            if has_v2
            else ""
        )
        selects.append(
            f"""
            SELECT
                m.time_created AS ts_ms,
                m.session_id AS session_id,
                COALESCE(s.title, '') AS session_title,
                COALESCE(NULLIF(p.name, ''), p.worktree, '') AS project_name,
                CASE WHEN NULLIF(p.name, '') IS NULL THEN 1 ELSE 0 END AS project_is_path,
                json_extract(m.data, '$.modelID')            AS model,
                COALESCE(json_extract(m.data, '$.tokens.input'),       0) AS input,
                COALESCE(json_extract(m.data, '$.tokens.output'),      0) AS output,
                COALESCE(json_extract(m.data, '$.tokens.reasoning'),   0) AS reasoning,
                COALESCE(json_extract(m.data, '$.tokens.cache.read'),  0) AS cache_read,
                COALESCE(json_extract(m.data, '$.tokens.cache.write'), 0) AS cache_write
            FROM message AS m
            LEFT JOIN session AS s ON s.id = m.session_id
            LEFT JOIN project AS p ON p.id = s.project_id
            WHERE json_extract(m.data, '$.role')       = 'assistant'
              AND json_extract(m.data, '$.providerID') = 'github-copilot'
              AND m.time_created >= :start AND m.time_created < :end
              {dedupe}
            """
        )
    if not selects:
        con.close()
        return []
    cur.execute(
        " UNION ALL ".join(selects) + " ORDER BY ts_ms",
        {"start": time_range.start_ms, "end": time_range.end_ms},
    )
    rows = [dict(r) for r in cur.fetchall()]
    con.close()
    return rows


def filter_session_rows(rows: list[dict], session_id: str | None) -> list[dict]:
    """Limit rows to one OpenCode session when a session was selected."""
    if session_id is None:
        return rows
    return [row for row in rows if row.get("session_id") == session_id]


def fetch_prompts(db_path: str, session_id: str | None, time_range: TimeRange) -> list[dict]:
    """Return user prompts and their metadata for a time range."""
    if not os.path.exists(db_path):
        return []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    cur.execute(
        """
        SELECT
            m.id AS message_id,
            m.time_created AS ts_ms,
            m.session_id AS session_id,
            COALESCE(s.title, '') AS session_title,
            COALESCE(NULLIF(p.name, ''), p.worktree, '') AS project_name,
            CASE WHEN NULLIF(p.name, '') IS NULL THEN 1 ELSE 0 END AS project_is_path,
            COALESCE(
                NULLIF(GROUP_CONCAT(json_extract(pt.data, '$.text'), char(10)), ''),
                json_extract(m.data, '$.content'),
                ''
            ) AS prompt
        FROM message AS m
        LEFT JOIN session AS s ON s.id = m.session_id
        LEFT JOIN project AS p ON p.id = s.project_id
        LEFT JOIN part AS pt ON pt.message_id = m.id
            AND json_extract(pt.data, '$.type') = 'text'
        WHERE (? IS NULL OR m.session_id = ?)
          AND json_extract(m.data, '$.role') = 'user'
          AND m.time_created >= ? AND m.time_created < ?
        GROUP BY m.id, m.time_created, m.session_id, s.title, p.name, p.worktree
        ORDER BY m.time_created, m.id
        """,
        (session_id, session_id, time_range.start_ms, time_range.end_ms),
    )
    rows = [dict(r) for r in cur.fetchall()]
    con.close()
    return rows


def attach_prompt_usage(prompts: list[dict], rows: list[dict]) -> list[dict]:
    """Attach assistant request, token, and credit totals to each prompt."""
    for prompt in prompts:
        prompt.update({
            "requests": 0,
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_write": 0,
            "credits": 0.0,
        })
    for row in rows:
        target = next(
            (
                prompt for prompt in reversed(prompts)
                if prompt.get("session_id") == row.get("session_id")
                and prompt["ts_ms"] <= row["ts_ms"]
            ),
            None,
        )
        if target is None:
            continue
        target["requests"] += 1
        target["input"] += row["input"]
        target["output"] += row["output"] + row["reasoning"]
        target["cache_read"] += row["cache_read"]
        target["cache_write"] += row["cache_write"]
        target["credits"] += credits(cost_usd(
            row["model"] or "", row["input"], row["output"], row["reasoning"],
            row["cache_read"], row["cache_write"],
        ))
    return prompts


def cost_usd(model: str, inp: int, out: int, reasoning: int, cr: int, cw: int) -> float:
    if model not in PRICING:
        return 0.0
    p_in, p_cr, p_cw, p_out = PRICING[model]
    total = (inp / 1_000_000) * p_in
    total += (cr / 1_000_000) * p_cr
    total += (cw / 1_000_000) * (p_cw if p_cw is not None else p_in)
    total += ((out + reasoning) / 1_000_000) * p_out
    return total


def credits(usd: float) -> float:
    return usd * 100  # 1 AI credit = $0.01 USD


def days_until_budget_reset(now: datetime | None = None) -> int:
    """Whole days until the budget resets on the first of next month (local time)."""
    if now is None:
        now = datetime.now().astimezone()
    today = now.date()
    if today.month == 12:
        reset = today.replace(year=today.year + 1, month=1, day=1)
    else:
        reset = today.replace(month=today.month + 1, day=1)
    return (reset - today).days


def build_series(
    rows: list[dict], range_key: str, month: date | None = None,
    time_range: TimeRange | None = None,
) -> tuple[list[str], list[float]]:
    """
    Bucket rows into time slots and return (x_labels, cumulative_credits).
    Buckets: per-minute for hour, hourly for today/week, daily for month.
    """
    if not rows:
        return [], []

    # Selected ranges carry the timezone in which their calendar boundaries
    # were created. Keep chart buckets in that timezone rather than silently
    # converting them to the current timezone.
    local_tz = (
        time_range.start.tzinfo if time_range
        else datetime.now().astimezone().tzinfo
    )
    now_local = datetime.now(local_tz)
    now_utc = now_local.astimezone(timezone.utc)

    if range_key == "hour":
        # Per-minute buckets over the last 60 minutes
        start = (time_range.start.astimezone(timezone.utc) if time_range
                 else now_utc - timedelta(hours=1))
        start_local = start.astimezone(local_tz)
        n_buckets = 60
        def bucket_fn(ts_ms):
            dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
            return int((dt - start).total_seconds() / 60)
        def label_fn(i):
            dt = start_local + timedelta(minutes=i)
            return dt.strftime("%H:%M") if i % 10 == 0 else ""
    elif range_key == "today":
        # Hourly buckets from midnight to now
        start = (time_range.start.astimezone(local_tz) if time_range
                 else now_local.replace(
                     hour=0, minute=0, second=0, microsecond=0))
        end = time_range.end.astimezone(local_tz) if time_range else now_local
        elapsed = (
            end.astimezone(timezone.utc) - start.astimezone(timezone.utc)
        ).total_seconds()
        n_buckets = max(math.ceil(elapsed / 3600), 1)
        def bucket_fn(ts_ms):
            dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
            return int((dt - start.astimezone(timezone.utc)).total_seconds() / 3600)
        def label_fn(i):
            dt = start.astimezone(timezone.utc) + timedelta(hours=i)
            return dt.astimezone(local_tz).strftime("%H:%M")
    elif range_key == "week":
        # Hourly buckets from Monday 00:00 to now
        start = (time_range.start.astimezone(local_tz) if time_range else
                 now_local.replace(
                     hour=0, minute=0, second=0, microsecond=0) -
                 timedelta(days=now_local.weekday()))
        end = time_range.end.astimezone(local_tz) if time_range else now_local
        elapsed = (
            end.astimezone(timezone.utc) - start.astimezone(timezone.utc)
        ).total_seconds()
        n_buckets = max(math.ceil(elapsed / 3600), 1)
        day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        def bucket_fn(ts_ms):
            dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
            return int((dt - start.astimezone(timezone.utc)).total_seconds() / 3600)
        def label_fn(i):
            dt = (start.astimezone(timezone.utc) + timedelta(hours=i)).astimezone(local_tz)
            if dt.hour == 0:
                return day_names[dt.weekday()]
            return ""
    else:  # month
        # Daily buckets from the first through the last selected month day.
        if time_range:
            start = time_range.start.astimezone(local_tz)
            month_end = time_range.end.astimezone(local_tz)
        else:
            start, month_end = month_bounds(month)
        end = min(month_end, now_local)
        n_buckets = (end.date() - start.date()).days
        if end.time() != datetime.min.time():
            n_buckets += 1
        n_buckets = max(n_buckets, 1)
        def bucket_fn(ts_ms):
            dt = datetime.fromtimestamp(ts_ms / 1000, tz=local_tz)
            return (dt.date() - start.date()).days
        def label_fn(i):
            return str(i + 1)

    buckets: list[float] = [0.0] * n_buckets
    for r in rows:
        idx = bucket_fn(r["ts_ms"])
        if 0 <= idx < n_buckets:
            buckets[idx] += credits(
                cost_usd(r["model"] or "", r["input"], r["output"],
                         r["reasoning"], r["cache_read"], r["cache_write"])
            )

    cumulative = list(accumulate(buckets))
    labels = [label_fn(i) for i in range(n_buckets)]
    return labels, cumulative


def summarize_by_model(rows: list[dict]) -> list[tuple[str, dict]]:
    """Aggregate rows by model, compute cost, return sorted list."""
    by_model: dict[str, dict] = {}
    for r in rows:
        model = r["model"] or "unknown"
        m = by_model.setdefault(
            model,
            {"requests": 0, "input": 0, "output": 0,
             "cache_read": 0, "cache_write": 0, "usd": 0.0, "priced": True}
        )
        m["requests"] += 1
        m["input"] += r["input"]
        m["output"] += r["output"] + r["reasoning"]
        m["cache_read"] += r["cache_read"]
        m["cache_write"] += r["cache_write"]
        usd = cost_usd(model, r["input"], r["output"], r["reasoning"],
                       r["cache_read"], r["cache_write"])
        m["usd"] += usd
        if model not in PRICING:
            m["priced"] = False

    return sorted(by_model.items(), key=lambda kv: -kv[1]["usd"])


def summarize_by_session(rows: list[dict]) -> list[tuple[str, dict]]:
    """Aggregate rows by OpenCode session, compute cost, and sort by cost."""
    by_session: dict[str, dict] = {}
    for r in rows:
        session_id = r.get("session_id") or "unknown"
        session = by_session.setdefault(
            session_id,
            {
                "title": r.get("session_title") or "Untitled session",
                "project": r.get("project_name") or "Unknown project",
                "project_is_path": bool(r.get("project_is_path", False)),
                "requests": 0,
                "input": 0,
                "output": 0,
                "cache_read": 0,
                "cache_write": 0,
                "first_ts_ms": r["ts_ms"],
                "last_ts_ms": r["ts_ms"],
                "usd": 0.0,
                "priced": True,
            },
        )
        session["requests"] += 1
        session["input"] += r["input"]
        session["output"] += r["output"] + r["reasoning"]
        session["cache_read"] += r["cache_read"]
        session["cache_write"] += r["cache_write"]
        session["first_ts_ms"] = min(session["first_ts_ms"], r["ts_ms"])
        session["last_ts_ms"] = max(session["last_ts_ms"], r["ts_ms"])
        session["usd"] += cost_usd(
            r["model"] or "",
            r["input"],
            r["output"],
            r["reasoning"],
            r["cache_read"],
            r["cache_write"],
        )
        if (r["model"] or "") not in PRICING:
            session["priced"] = False

    return sorted(by_session.items(), key=lambda kv: -kv[1]["usd"])


def summarize_by_project(rows: list[dict]) -> list[tuple[str, dict]]:
    """Aggregate rows by project, compute cost, and sort by cost."""
    by_project: dict[str, dict] = {}
    for r in rows:
        project = r.get("project_name") or "Unknown project"
        summary = by_project.setdefault(
            project,
            {
                "requests": 0,
                "usd": 0.0,
                "priced": True,
                "project_is_path": bool(r.get("project_is_path", False)),
                "first_ts_ms": r["ts_ms"],
                "last_ts_ms": r["ts_ms"],
            },
        )
        summary["requests"] += 1
        summary["first_ts_ms"] = min(summary["first_ts_ms"], r["ts_ms"])
        summary["last_ts_ms"] = max(summary["last_ts_ms"], r["ts_ms"])
        model = r["model"] or ""
        summary["usd"] += cost_usd(
            model, r["input"], r["output"], r["reasoning"],
            r["cache_read"], r["cache_write"],
        )
        if model not in PRICING:
            summary["priced"] = False

    return sorted(by_project.items(), key=lambda kv: -kv[1]["usd"])


def sort_usage_rows(rows: list[tuple[str, dict]], sort_by: str) -> list[tuple[str, dict]]:
    """Sort session or project rows by credit, end time, or start time."""
    if sort_by == "end":
        return sorted(rows, key=lambda kv: (-kv[1].get("last_ts_ms", 0), -kv[1]["usd"]))
    if sort_by == "start":
        return sorted(rows, key=lambda kv: (kv[1].get("first_ts_ms", 0), -kv[1]["usd"]))
    return sorted(rows, key=lambda kv: -kv[1]["usd"])


def sort_prompt_rows(rows: list[dict], sort_by: str) -> list[dict]:
    """Sort prompts by newest time, usage, or oldest time."""
    if sort_by == "usage":
        return sorted(rows, key=lambda row: (-row["credits"], -row["ts_ms"]))
    if sort_by == "time_asc":
        return sorted(rows, key=lambda row: (row["ts_ms"], -row["credits"]))
    return sorted(rows, key=lambda row: (-row["ts_ms"], -row["credits"]))


# ---------------------------------------------------------------------------
# TUI
# ---------------------------------------------------------------------------

RANGES = [
    ("hour",  "Last hour",  "Hour"),
    ("today", "Today",      "Today"),
    ("week",  "This week",  "Week"),
    ("month", "This month", "Month"),
]

# Terminal size thresholds below which the app switches to compact mode.
COMPACT_WIDTH = 80
COMPACT_HEIGHT = 30

# Below this width, the status bar drops the last-updated timestamp.
STATUS_TIME_MIN_WIDTH = 70


class CreditChart(PlotextPlot):
    """Cumulative credit chart for a given time range."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._labels: list[str] = []
        self._values: list[float] = []
        self._range_label: str = ""
        self._total: float = 0.0
        self._budget: float = DEFAULT_BUDGET

    def update_data(
        self,
        labels: list[str],
        values: list[float],
        range_label: str,
        budget: float,
    ) -> None:
        self._labels = labels
        self._values = values
        self._range_label = range_label
        self._budget = budget
        self._total = values[-1] if values else 0.0
        self._draw()
        self.refresh()

    def on_mount(self) -> None:
        self._draw()

    def _draw(self) -> None:
        plt = self.plt
        plt.clear_figure()
        if not self._values:
            plt.title("No data")
            return

        # Daily values are measured at each day's midnight. Add the following
        # midnight as an unlabeled endpoint so the final day's value reaches
        # the right edge without displaying a fictitious day 32.
        is_daily = bool(self._labels and self._labels[-1].isdigit())
        xs = list(range(1, len(self._values) + 1))
        values = self._values
        if is_daily:
            xs = list(range(1, len(self._values) + 2))
            values = [0.0, *self._values]
            plt.xlim(1, len(self._labels) + 1)
        plt.plot(xs, values, color="cyan", label="Credits used")

        pct = (self._total / self._budget * 100) if self._budget else 0
        plt.title(
            f"{self._range_label}  —  {self._total:,.1f} of {self._budget:,.0f} AI credits used ({pct:.1f}%)"
        )

        # Show only a sparse set of x-tick labels to avoid overlap
        tick_step = max(1, len(self._labels) // 12)
        tick_xs = sorted({
            *range(1, len(self._labels) + 1, tick_step),
            *(i + 1 for i, label in enumerate(self._labels) if label),
        })
        tick_labels = [self._labels[i - 1] for i in tick_xs]
        plt.xticks(tick_xs, tick_labels)


class ModelTable(DataTable):
    """Per-model breakdown table.

    Supports two column schemas: the full nine-column schema used in regular
    mode, and a compact three-column schema (model, requests, % of budget)
    used when the terminal is small.
    """

    FULL_COLUMNS = (
        "Model", "Reqs", "Input tok", "Output tok", "Cache R", "Cache W",
        "Credits", "% of used credits", "% of budget", "Usage",
    )
    COMPACT_COLUMNS = ("Model", "Reqs", "% budget")
    SESSION_COLUMNS = (
        "Project", "Session", "Start", "End", "Reqs", "Input tok", "Output tok", "Cache R", "Cache W",
        "Credits", "% of used credits", "% of budget", "Usage",
    )
    SESSION_COMPACT_COLUMNS = ("Session", "Start", "End", "Reqs", "% budget")
    PROJECT_COLUMNS = (
        "Project", "Start", "End", "Reqs", "Credits",
        "% of used credits", "% of budget", "Usage",
    )
    PROJECT_COMPACT_COLUMNS = ("Project", "Start", "End", "Credits")
    PROMPT_COLUMNS = (
        "Timestamp", "Project", "Prompt", "Reqs", "Input tok", "Output tok", "Cache R", "Cache W",
        "Credits", "Usage",
    )
    PROMPT_COMPACT_COLUMNS = ("Timestamp", "Project", "Prompt", "Reqs", "Credits")
    PROMPT_PROJECT_WIDTH = 18
    SESSION_PROJECT_WIDTH = 36
    PROJECT_NAME_WIDTH = 36
    PROJECT_COMPACT_NAME_WIDTH = 22
    COMPACT_COLUMN_WIDTHS = (15, 7, 8)
    USAGE_BAR_WIDTH = 16

    MAX_MODEL_NAME_LEN = 24

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._compact = False
        self._model_rows: list[tuple[str, dict]] = []
        self._total_credits: float = 0.0
        self._budget: float = DEFAULT_BUDGET
        self._view = "models"
        self._usage_sort = "credits"
        self._prompt_sort = "time_desc"
        self._show_usage_bar = True
        self._prompt_view_initialized = False
        self._session_rows: list[tuple[str, dict]] = []
        self._project_rows: list[tuple[str, dict]] = []
        self._prompt_rows: list[dict] = []
        self._width_signature: tuple[int, ...] = ()

    def on_mount(self) -> None:
        self._rebuild_columns()
        self.call_after_refresh(self._fit_prompt_column)

    def on_resize(self, event: events.Resize) -> None:
        self.call_after_refresh(self._fit_prompt_column)

    def on_idle(self, event: events.Idle) -> None:
        self._fit_prompt_column()

    def _update_dimensions(self, new_rows):
        super()._update_dimensions(new_rows)
        if self._view in ("models", "prompts", "sessions", "projects"):
            self._fit_flexible_column()
            self.virtual_size = Size(
                sum(column.get_render_width(self) for column in self.columns.values()),
                self.virtual_size.height,
            )
        self._invalidate_if_widths_changed()

    def _invalidate_if_widths_changed(self) -> None:
        """Drop cached lines that were drawn with out-of-date column widths.

        Column widths are measured (and the flexible column sized) after rows
        are added.  DataTable caches rendered lines, so anything drawn with the
        earlier, narrower widths would otherwise stay on screen until the next
        full clear, i.e. the next data refresh.
        """
        signature = tuple(column.get_render_width(self) for column in self.columns.values())
        if signature != self._width_signature:
            self._width_signature = signature
            self._clear_caches()
            self._update_count += 1
            self.refresh()

    def _measure_now(self) -> None:
        """Measure freshly added rows immediately instead of on the next idle."""
        if not self._require_update_dimensions:
            return
        new_rows = self._new_rows.copy()
        self._new_rows.clear()
        self._require_update_dimensions = False
        self._update_dimensions(new_rows)

    def _rebuild_columns(self) -> None:
        self.clear(columns=True)
        if self._view == "sessions":
            columns = self.SESSION_COMPACT_COLUMNS if self._compact else self.SESSION_COLUMNS
            widths = (
                (1, 11, 11, 3, 5)
                if self._compact
                else (
                    None, 1, 11, 11, 5, 6, 6, 5, 5, 6, 7, 7,
                    self.USAGE_BAR_WIDTH,
                )
            )
        elif self._view == "projects":
            columns = self.PROJECT_COMPACT_COLUMNS if self._compact else self.PROJECT_COLUMNS
            widths = (
                (10, 7, 7, 6)
                if self._compact
                else (None, 16, 16, 5, 6, 16, 16, self.USAGE_BAR_WIDTH)
            )
        elif self._view == "prompts":
            columns = self.PROMPT_COMPACT_COLUMNS if self._compact else self.PROMPT_COLUMNS
            # The prompt is the only unbounded field. DataTable gives the other
            # columns their content widths and the prompt receives the rest.
            widths = (None,) * len(columns)
        else:
            columns = self.COMPACT_COLUMNS if self._compact else self.FULL_COLUMNS
            widths = (13, 7, 8) if self._compact else (None,) * len(columns)
        for col, width in zip(columns, widths):
            if col == "Usage" and not self._show_usage_bar:
                continue
            if self._view == "prompts" and col == "Prompt":
                width = 1
            elif self._view == "prompts" and col == "Project":
                width = self.PROMPT_PROJECT_WIDTH
            elif self._view == "sessions" and col == "Project":
                width = self.SESSION_PROJECT_WIDTH
            elif self._view == "sessions" and col == "Session":
                width = 1
            elif col == "Usage":
                width = 2 if self._compact else self.USAGE_BAR_WIDTH
            self.add_column(col, key=col, width=width)

    def _fit_prompt_column(self) -> None:
        self._fit_flexible_column()

    def _fit_flexible_column(self) -> None:
        flexible_name = {
            "models": "Model",
            "prompts": "Prompt",
            "sessions": "Session",
            "projects": "Project",
        }.get(self._view)
        if flexible_name is None or flexible_name not in self.columns:
            return
        self.columns[flexible_name].auto_width = False
        other_width = sum(
            column.get_render_width(self)
            for key, column in self.columns.items()
            if key != flexible_name
        )
        prompt_padding = 2 * self.cell_padding
        available_width = self._container_size.width if self._container_size else self.content_region.width
        self.columns[flexible_name].width = max(
            1, available_width - other_width - prompt_padding
        )
        self._invalidate_if_widths_changed()

    def set_compact(self, compact: bool) -> None:
        """Switch column schema. No-op if already in the requested mode."""
        if compact == self._compact:
            return
        self._compact = compact
        self._rebuild_columns()
        self._render_rows()

    def show_models(self) -> None:
        self._view = "models"
        self._rebuild_columns()
        self._render_rows()

    def show_sessions(self, session_rows: list[tuple[str, dict]]) -> None:
        self._view = "sessions"
        self._session_rows = sort_usage_rows(session_rows, self._usage_sort)
        self._rebuild_columns()
        self._render_rows()

    def show_projects(self, project_rows: list[tuple[str, dict]]) -> None:
        self._view = "projects"
        self._project_rows = sort_usage_rows(project_rows, self._usage_sort)
        self._rebuild_columns()
        self._render_rows()

    def show_prompts(self, prompt_rows: list[dict]) -> None:
        self._view = "prompts"
        self._prompt_rows = sort_prompt_rows(prompt_rows, self._prompt_sort)
        if not self._prompt_view_initialized:
            self._show_usage_bar = False
            self._prompt_view_initialized = True
        self._rebuild_columns()
        self._render_rows()

    def toggle_usage_sort(self) -> None:
        """Cycle session, project, or prompt listings through their sort orders."""
        if self._view == "prompts":
            self._prompt_sort = {
                "time_desc": "usage",
                "usage": "time_asc",
                "time_asc": "time_desc",
            }[self._prompt_sort]
            self._prompt_rows = sort_prompt_rows(self._prompt_rows, self._prompt_sort)
            self._render_rows()
            return
        if self._view not in ("sessions", "projects"):
            return
        self._usage_sort = {
            "credits": "end",
            "end": "start",
            "start": "credits",
        }[self._usage_sort]
        if self._view == "sessions":
            self._session_rows = sort_usage_rows(self._session_rows, self._usage_sort)
            self._render_rows()
        elif self._view == "projects":
            self._project_rows = sort_usage_rows(self._project_rows, self._usage_sort)
            self._render_rows()

    def toggle_usage_bar(self) -> None:
        """Show or hide the per-row credit usage histogram."""
        self._show_usage_bar = not self._show_usage_bar
        self._rebuild_columns()
        self._render_rows()

    def _usage_bar(self, value: float, maximum: float) -> str:
        width = self.USAGE_BAR_WIDTH
        if value <= 0 or maximum <= 0:
            return " " * width
        filled = min(width, max(1, round(value / maximum * width)))
        return "█" * filled + " " * (width - filled)

    def update_data(
        self,
        model_rows: list[tuple[str, dict]],
        total_credits: float,
        budget: float,
    ) -> None:
        self._model_rows = model_rows
        self._total_credits = total_credits
        self._budget = budget
        self._render_rows()

    @classmethod
    def _truncate(cls, name: str, max_len: int | None = None) -> str:
        max_len = max_len or cls.MAX_MODEL_NAME_LEN
        if len(name) <= max_len:
            return name
        return name[: max_len - 1] + "…"

    def _add_view_row(self, cells: list[str]) -> None:
        """Add cells in the active schema, omitting Usage when hidden."""
        schema = {
            ("models", False): self.FULL_COLUMNS,
            ("models", True): self.COMPACT_COLUMNS,
            ("sessions", False): self.SESSION_COLUMNS,
            ("sessions", True): self.SESSION_COMPACT_COLUMNS,
            ("projects", False): self.PROJECT_COLUMNS,
            ("projects", True): self.PROJECT_COMPACT_COLUMNS,
            ("prompts", False): self.PROMPT_COLUMNS,
            ("prompts", True): self.PROMPT_COMPACT_COLUMNS,
        }[(self._view, self._compact)]
        if self._compact:
            cells = cells[:-1]
        row = dict(zip(schema, cells))
        self.add_row(*(row[column] for column in self.columns))

    def _render_rows(self) -> None:
        scroll_y = self.scroll_y
        self.clear()
        if self._view == "sessions":
            self._render_session_rows()
        elif self._view == "projects":
            self._render_project_rows()
        elif self._view == "prompts":
            self._render_prompt_rows()
        else:
            max_credits = max(
                (credits(m["usd"]) for _, m in self._model_rows if m["priced"]),
                default=0.0,
            )
            for model, m in self._model_rows:
                cred_val = credits(m["usd"])
                cred = f"{cred_val:,.1f}" if m["priced"] else "?"
                usage_bar = self._usage_bar(cred_val, max_credits) if m["priced"] else self._usage_bar(0, 0)
                pct_used = (
                    f"{cred_val / self._total_credits * 100:.1f}%"
                    if (m["priced"] and self._total_credits) else "?"
                )
                pct_budget = (
                    f"{cred_val / self._budget * 100:.2f}%"
                    if (m["priced"] and self._budget) else "?"
                )
                name = self._truncate(model)
                if self._compact:
                    self._add_view_row([name, f"{m['requests']:,}", pct_budget, usage_bar])
                else:
                    self._add_view_row([
                        name,
                        f"{m['requests']:,}",
                        f"{m['input']:,}",
                        f"{m['output']:,}",
                        f"{m['cache_read']:,}",
                        f"{m['cache_write']:,}",
                        cred,
                        pct_used,
                        pct_budget,
                        usage_bar,
                    ])
        # Measure and size now so the first frame already has final widths.
        self._measure_now()
        if self._view in ("models", "sessions", "projects", "prompts"):
            self.call_after_refresh(self._fit_flexible_column)
        self.call_after_refresh(self._restore_scroll_position, scroll_y)

    def _restore_scroll_position(self, scroll_y: float) -> None:
        self.scroll_to(y=scroll_y, animate=False, immediate=True)

    def _render_session_rows(self) -> None:
        max_credits = max(
            (credits(session["usd"]) for _, session in self._session_rows if session["priced"]),
            default=0.0,
        )
        for session_id, session in self._session_rows:
            cred_val = credits(session["usd"])
            cred = f"{cred_val:,.1f}" if session["priced"] else "?"
            usage_bar = self._usage_bar(cred_val, max_credits) if session["priced"] else self._usage_bar(0, 0)
            pct_used = (
                f"{cred_val / self._total_credits * 100:.1f}%"
                if (session["priced"] and self._total_credits) else "?"
            )
            pct_budget = (
                f"{cred_val / self._budget * 100:.2f}%"
                if (session["priced"] and self._budget) else "?"
            )
            project = self._truncate(display_project_name(
                session.get("project"), session.get("project_is_path", False)
            ), self.SESSION_PROJECT_WIDTH)
            title = session.get("title") or session_id
            first = project_timestamp(session["first_ts_ms"], compact=True)
            last = project_timestamp(session["last_ts_ms"], compact=True)
            if self._compact:
                self._add_view_row([
                    title, first, last, f"{session['requests']:,}", pct_budget, usage_bar,
                ])
            else:
                self._add_view_row([
                    project, title, first, last, f"{session['requests']:,}",
                    f"{session['input']:,}", f"{session['output']:,}",
                    f"{session['cache_read']:,}", f"{session['cache_write']:,}",
                    cred, pct_used, pct_budget, usage_bar,
                ])

    def _render_project_rows(self) -> None:
        max_credits = max(
            (credits(summary["usd"]) for _, summary in self._project_rows if summary["priced"]),
            default=0.0,
        )
        for project, summary in self._project_rows:
            cred_val = credits(summary["usd"])
            cred = f"{cred_val:,.1f}" if summary["priced"] else "?"
            usage_bar = self._usage_bar(cred_val, max_credits) if summary["priced"] else self._usage_bar(0, 0)
            pct_used = (
                f"{cred_val / self._total_credits * 100:.1f}%"
                if (summary["priced"] and self._total_credits) else "?"
            )
            pct_budget = (
                f"{cred_val / self._budget * 100:.2f}%"
                if (summary["priced"] and self._budget) else "?"
            )
            name = self._truncate(
                display_project_name(project, summary.get("project_is_path", False)),
                self.PROJECT_COMPACT_NAME_WIDTH if self._compact else self.PROJECT_NAME_WIDTH,
            )
            first = project_timestamp(summary["first_ts_ms"], compact=self._compact)
            last = project_timestamp(summary["last_ts_ms"], compact=self._compact)
            if self._compact:
                self._add_view_row([name, first, last, cred, usage_bar])
            else:
                self._add_view_row([
                    name, first, last, f"{summary['requests']:,}",
                    cred, pct_used, pct_budget, usage_bar,
                ])

    def _render_prompt_rows(self) -> None:
        max_credits = max((prompt["credits"] for prompt in self._prompt_rows), default=0.0)
        for prompt in self._prompt_rows:
            timestamp = prompt_timestamp(prompt)
            project = self._truncate(display_project_name(
                prompt.get("project_name"), prompt.get("project_is_path", False)
            ))
            text = " ".join(prompt.get("prompt", "").split())
            credits_value = prompt["credits"]
            credits_text = f"{credits_value:,.1f}"
            usage_bar = self._usage_bar(credits_value, max_credits)
            if self._compact:
                self._add_view_row([timestamp, project, text, f"{prompt['requests']:,}", credits_text, usage_bar])
            else:
                self._add_view_row([
                    timestamp,
                    project,
                    text,
                    f"{prompt['requests']:,}",
                    f"{prompt['input']:,}",
                    f"{prompt['output']:,}",
                    f"{prompt['cache_read']:,}",
                    f"{prompt['cache_write']:,}",
                    credits_text,
                    usage_bar,
                ])


class UsageSummary(Label):
    """Always-visible summary of credits used, total budget, and percentage.

    This is the highest-priority metric and must stay visible regardless of
    terminal size or compact/regular mode.
    """

    def update_summary(self, total: float, budget: float, month: date | None = None) -> None:
        pct = (total / budget * 100) if budget else 0.0
        if is_current_month(month):
            days = days_until_budget_reset()
            reset_line = (
                "Budget resets tomorrow"
                if days == 1
                else f"Budget resets in {days} days"
            )
        else:
            reset_line = "Historical month"
        self.update(
            f"{total:,.1f} / {budget:,.0f} credits used  ({pct:.1f}% of budget)\n"
            f"{reset_line}"
        )


class StatusBar(Label):
    pass


class CreditEstimatorApp(App):
    """opencode Copilot credit estimator TUI."""

    CSS = """
    Tabs { dock: top; }
    UsageSummary { width: 100%; height: auto; padding: 0 1; text-style: bold; }
    #main { height: 1fr; }
    CreditChart { height: 65%; border: round $primary; }
    ModelTable { height: 1fr; border: round $surface-lighten-2; overflow-x: hidden; }
    #main.expanded-list CreditChart { height: 35%; }
    StatusBar { dock: bottom; height: 1; color: $text-muted; padding: 0 1; }
    #main.compact CreditChart { display: none; }
    #main.compact ModelTable { height: 1fr; }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("ctrl+c", "quit", "Quit", show=False, priority=True),
        Binding("m", "show_models", "Models"),
        Binding("o", "show_projects", "Projects"),
        Binding("s", "show_sessions", "Sessions"),
        Binding("p", "show_prompts", "Prompts"),
        Binding("u", "toggle_usage_bar", "Usage bars"),
        Binding("t", "toggle_sort", "Sort order"),
        Binding("down,b", "previous_period", "Backward", key_display="↓/b"),
        Binding("up,f", "next_period", "Forward", key_display="↑/f"),
        Binding("r", "refresh", "Refresh now"),
        Binding("1", "switch_tab('hour')", "Hour"),
        Binding("2", "switch_tab('today')", "Day"),
        Binding("3", "switch_tab('week')", "Week"),
        Binding("4", "switch_tab('month')", "Month"),
    ]

    active_range: reactive[str] = reactive("month")
    compact: reactive[bool] = reactive(False)

    def __init__(self, db: str, budget: float, interval: int,
                 compact_width: int = COMPACT_WIDTH, compact_height: int = COMPACT_HEIGHT,
                 offline: bool = False, month: date | None = None,
                 selected_range: TimeRange | None = None,
                 selected_ranges: dict[str, TimeRange] | None = None,
                 initial_tab: str = "month",
                 session_id: str | None = None):
        super().__init__()
        self.db = db
        self.budget = budget
        self.interval = interval
        self.compact_width = compact_width
        self.compact_height = compact_height
        self.offline = offline
        self.month = month
        self.selected_range = selected_range
        self.selected_ranges = selected_ranges or {}
        self.initial_tab = initial_tab
        self.session_id = session_id
        self._session_rows: list[tuple[str, dict]] = []
        self._project_rows: list[tuple[str, dict]] = []
        if self.selected_ranges:
            self.BINDINGS = [
                Binding("q", "quit", "Quit"),
                Binding("ctrl+c", "quit", "Quit", show=False, priority=True),
                Binding("m", "show_models", "Models"),
                Binding("o", "show_projects", "Projects"),
                Binding("s", "show_sessions", "Sessions"),
                Binding("p", "show_prompts", "Prompts"),
                Binding("u", "toggle_usage_bar", "Usage bars"),
                Binding("t", "toggle_sort", "Sort order"),
                Binding("down,b", "previous_period", "Backward", key_display="↓/b"),
                Binding("up,f", "next_period", "Forward", key_display="↑/f"),
                Binding("r", "refresh", "Refresh now"),
                Binding("1", "switch_tab('hour')", "Hour"),
                Binding("2", "switch_tab('today')", "Day"),
                Binding("3", "switch_tab('week')", "Week"),
                Binding("4", "switch_tab('month')", "Month"),
            ]

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Tabs(
            *[Tab(label, id=key) for key, label, _ in RANGES],
            active=self.initial_tab,
            id="range-tabs",
        )
        yield UsageSummary("", id="summary")
        with Vertical(id="main"):
            yield CreditChart(id="chart")
            yield ModelTable(id="table", zebra_stripes=True, cursor_type="none")
        yield StatusBar("", id="status")
        yield Footer()

    def on_mount(self) -> None:
        self._update_compact(self.size.width, self.size.height)
        # Let the composed screen finish mounting before querying child widgets.
        self.call_after_refresh(self.refresh_data)
        self.set_interval(self.interval, self._refresh_if_live)
        if not self.offline:
            self.run_worker(self._refresh_pricing, thread=True, exclusive=True)

    def _refresh_pricing(self) -> None:
        """Refresh the GitHub Copilot pricing table in a background thread.

        Only does anything if the cached/bundled snapshot is stale; on any
        failure (offline, parsing error) the existing table is left as-is.
        """
        global PRICING, PRICING_META
        table, meta = pricing_source.load_pricing(refresh=True)
        if table:
            PRICING, PRICING_META = table, meta
            self.call_from_thread(self.refresh_data)

    def on_resize(self, event: events.Resize) -> None:
        self._update_compact(event.size.width, event.size.height)
        self._update_status(event.size.width)

    def _update_compact(self, width: int, height: int) -> None:
        self.compact = width < self.compact_width or height < self.compact_height

    def watch_compact(self, compact: bool) -> None:
        main = self.query_one("#main", Vertical)
        main.set_class(compact, "compact")

        table = self.query_one("#table", ModelTable)
        table.set_compact(compact)

        self._update_tab_labels(compact)

    def _update_tab_labels(self, compact: bool) -> None:
        try:
            tabs = self.query_one("#range-tabs", Tabs)
        except Exception:
            return
        for key, full_label, short_label in RANGES:
            try:
                tab = tabs.query_one(f"#{key}", Tab)
            except Exception:
                continue
            selected = self.selected_ranges.get(key)
            if selected is None and key == self.initial_tab:
                selected = self.selected_range
            if selected is not None:
                full_label = selected.label
                short_label = full_label
            elif key == "month" and self.month is not None:
                full_label = month_label(self.month)
                short_label = full_label
            tab.label = short_label if compact else full_label

    @on(Tabs.TabActivated, "#range-tabs")
    def tab_activated(self, event: Tabs.TabActivated) -> None:
        if event.tab:
            self.active_range = event.tab.id  # type: ignore[assignment]
            self.refresh_data()

    def action_switch_tab(self, key: str) -> None:
        self.query_one("#range-tabs", Tabs).active = key

    def action_refresh(self) -> None:
        self.selected_range = None
        self.selected_ranges = {}
        self.month = None
        if self._screen_stack:
            self._update_tab_labels(self.compact)
            self.refresh_data()

    def _is_live_mode(self) -> bool:
        """Whether the app is following current time rather than a fixed period."""
        return (
            self.month is None
            and self.selected_range is None
            and not self.selected_ranges
        )

    def _refresh_if_live(self) -> None:
        if self._is_live_mode():
            self.refresh_data()

    def action_show_sessions(self) -> None:
        self._show_session_table()
        self._update_listing_layout()

    def action_show_models(self) -> None:
        table = self.query_one("#table", ModelTable)
        table.show_models()
        self._update_listing_layout()

    def action_show_prompts(self) -> None:
        self._show_prompt_table()
        self._update_listing_layout()

    def action_show_projects(self) -> None:
        table = self.query_one("#table", ModelTable)
        table.show_projects(self._project_rows)
        self._update_listing_layout()

    def _update_listing_layout(self) -> None:
        table = self.query_one("#table", ModelTable)
        main = self.query_one("#main", Vertical)
        main.set_class(table._view in ("sessions", "prompts"), "expanded-list")

    def action_toggle_sort(self) -> None:
        self.query_one("#table", ModelTable).toggle_usage_sort()

    def action_toggle_usage_bar(self) -> None:
        self.query_one("#table", ModelTable).toggle_usage_bar()

    def _show_session_table(self) -> None:
        table = self.query_one("#table", ModelTable)
        table.show_sessions(self._session_rows)

    def _show_prompt_table(self) -> None:
        table = self.query_one("#table", ModelTable)
        table.show_prompts(self._prompt_rows)

    def action_next_period(self) -> None:
        self._move_period(1)

    def action_previous_period(self) -> None:
        self._move_period(-1)

    def _move_period(self, direction: int) -> None:
        """Move the active period and derive all other tabs from it."""
        range_key = self.active_range
        selector_kind = {"hour": "hour", "today": "day", "week": "week", "month": "month"}[range_key]
        current = _local_now()
        selected = self.selected_ranges.get(range_key)
        if selected is None:
            if range_key == "hour":
                anchor = current.replace(minute=0, second=0, microsecond=0)
            elif range_key == "today":
                anchor = current.date()
            elif range_key == "week":
                anchor = current.date() - timedelta(days=current.weekday())
            else:
                anchor = current.date().replace(day=1)
        elif range_key == "hour":
            anchor = selected.start + timedelta(hours=direction)
        elif range_key == "today":
            anchor = selected.start.date() + timedelta(days=direction)
        elif range_key == "week":
            anchor = selected.start.date() + timedelta(days=7 * direction)
        else:
            month = selected.start.date()
            month_index = month.year * 12 + month.month - 1 + direction
            anchor = date(month_index // 12, month_index % 12 + 1, 1)
        if selected is None:
            if selector_kind == "hour":
                anchor += timedelta(hours=direction)
            elif selector_kind == "day":
                anchor += timedelta(days=direction)
            elif selector_kind == "week":
                anchor += timedelta(days=7 * direction)
            else:
                month_index = anchor.year * 12 + anchor.month - 1 + direction
                anchor = date(month_index // 12, month_index % 12 + 1, 1)
        self.selected_ranges = derived_time_ranges(selector_kind, anchor, current)
        self.selected_range = self.selected_ranges[range_key]
        self.initial_tab = range_key
        if self._screen_stack:
            self._update_tab_labels(self.compact)
            self.refresh_data()

    def refresh_data(self) -> None:
        range_key = self.active_range
        range_label = {key: label for key, label, _ in RANGES}[range_key]
        if range_key == "month" and self.month is not None:
            range_label = f"{range_label} ({month_label(self.month)})"

        time_range = self.selected_ranges.get(range_key)
        if time_range is None and range_key == self.initial_tab:
            time_range = self.selected_range
        if time_range is None:
            time_range = selected_time_range(range_key, self.month if range_key == "month" else None)
        rows = filter_session_rows(fetch_rows(self.db, time_range), self.session_id)

        labels, cumulative = build_series(rows, range_key, self.month, time_range)
        model_rows = summarize_by_model(rows)
        self._session_rows = summarize_by_session(rows)
        self._project_rows = summarize_by_project(rows)
        self._prompt_rows = attach_prompt_usage(
            fetch_prompts(self.db, self.session_id, time_range), rows
        )
        total = cumulative[-1] if cumulative else 0.0

        chart = self.query_one("#chart", CreditChart)
        chart.update_data(labels, cumulative, range_label, self.budget)

        table = self.query_one("#table", ModelTable)
        table.update_data(model_rows, total, self.budget)
        if table._view == "sessions":
            table.show_sessions(self._session_rows)
        elif table._view == "prompts":
            table.show_prompts(self._prompt_rows)
        elif table._view == "projects":
            table.show_projects(self._project_rows)

        summary = self.query_one("#summary", UsageSummary)
        summary.update_summary(total, self.budget, self.month)

        self._update_status()

    def _update_status(self, width: int | None = None) -> None:
        now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
        status = self.query_one("#status", StatusBar)
        parts = []
        if (self.size.width if width is None else width) >= STATUS_TIME_MIN_WIDTH:
            parts.append(f"Last updated: {now_str}")
        parts.append(f"refreshes every {self.interval}s")
        parts.append("q to quit")
        status.update("  |  ".join(parts))


# ---------------------------------------------------------------------------
# Non-interactive output modes
# ---------------------------------------------------------------------------

def session_output_rows(
    session_rows: list[tuple[str, dict]], total_credits: float, budget: float
) -> list[dict]:
    rows = []
    for session_id, session in session_rows:
        cred_val = credits(session["usd"])
        rows.append({
            "session_id": session_id,
            "project": display_project_name(
                session["project"], session.get("project_is_path", False)
            ),
            "title": session["title"],
            "requests": session["requests"],
            "input_tokens": session["input"],
            "output_tokens": session["output"],
            "cache_read_tokens": session["cache_read"],
            "cache_write_tokens": session["cache_write"],
            "first_timestamp_ms": session["first_ts_ms"],
            "last_timestamp_ms": session["last_ts_ms"],
            "credits": round(cred_val, 4) if session["priced"] else None,
            "pct_of_used": round(cred_val / total_credits * 100, 2)
            if (session["priced"] and total_credits) else None,
            "pct_of_budget": round(cred_val / budget * 100, 4)
            if (session["priced"] and budget) else None,
        })
    return rows


def output_json(model_rows: list[tuple[str, dict]], total_credits: float, budget: float,
                month: date | None = None, time_range: TimeRange | None = None) -> None:
    import json as _json
    rows = []
    for model, m in model_rows:
        cred_val = credits(m["usd"])
        rows.append({
            "model": model,
            "requests": m["requests"],
            "input_tokens": m["input"],
            "output_tokens": m["output"],
            "cache_read_tokens": m["cache_read"],
            "cache_write_tokens": m["cache_write"],
            "credits": round(cred_val, 4) if m["priced"] else None,
            "pct_of_used": round(cred_val / total_credits * 100, 2) if (m["priced"] and total_credits) else None,
            "pct_of_budget": round(cred_val / budget * 100, 4) if (m["priced"] and budget) else None,
        })
    print(_json.dumps({
        "period": time_range.label if time_range else month_label(month),
        "budget": budget,
        "total_credits": round(total_credits, 4),
        "pct_of_budget": round(total_credits / budget * 100, 2) if budget else None,
        "remaining_credits": round(budget - total_credits, 4),
        "pct_remaining": round((budget - total_credits) / budget * 100, 2) if budget else None,
        "days_until_reset": days_until_budget_reset()
        if is_current_period_month(time_range, month) else None,
        "models": rows,
        "pricing_source": PRICING_META.get("source"),
        "pricing_retrieved_at": PRICING_META.get("retrieved_at"),
    }, indent=2))


def output_remaining(total_credits: float, budget: float) -> None:
    """Print the AI credits left this month as a bare number."""
    print(f"{budget - total_credits:.1f}")


def output_table(model_rows: list[tuple[str, dict]], total_credits: float, budget: float,
                  month: date | None = None, time_range: TimeRange | None = None) -> None:
    pct_budget_total = total_credits / budget * 100 if budget else 0
    header = (
        f"{'Model':<26} {'Reqs':>6} {'Input':>12} {'Output':>10} "
        f"{'Cache R':>10} {'Cache W':>10} {'Credits':>10} {'% used':>8} {'% budget':>10}"
    )
    print(f"\nOpencode -> GitHub Copilot AI credit estimate ({time_range.label if time_range else month_label(month)})")
    print("=" * len(header))
    print(header)
    print("-" * len(header))
    for model, m in model_rows:
        cred_val = credits(m["usd"])
        cred = f"{cred_val:,.1f}" if m["priced"] else "?"
        pct_used = f"{cred_val / total_credits * 100:.1f}%" if (m["priced"] and total_credits) else "?"
        pct_bud = f"{cred_val / budget * 100:.2f}%" if (m["priced"] and budget) else "?"
        print(
            f"{model:<26} {m['requests']:>6,} {m['input']:>12,} {m['output']:>10,} "
            f"{m['cache_read']:>10,} {m['cache_write']:>10,} {cred:>10} {pct_used:>8} {pct_bud:>10}"
        )
    print("-" * len(header))
    print(f"{'TOTAL':<26} {'':>6} {'':>12} {'':>10} {'':>10} {'':>10} "
          f"{total_credits:>10,.1f} {'100.0%':>8} {pct_budget_total:>9.2f}%")
    print(f"\nBudget: {budget:,.0f} AI credits")
    remaining = budget - total_credits
    pct_remaining = f" ({remaining / budget * 100:.1f}%)" if budget else ""
    if is_current_period_month(time_range, month):
        days = days_until_budget_reset()
        reset = "resets tomorrow" if days == 1 else f"resets in {days} days"
        reset_suffix = f" — budget {reset}"
    else:
        reset_suffix = " — historical period"
    print(f"Remaining: {remaining:,.1f} AI credits{pct_remaining}{reset_suffix}")
    retrieved_at = PRICING_META.get("retrieved_at")
    if retrieved_at:
        print(f"Pricing last refreshed: {retrieved_at}")
    print("Local estimate from opencode logs only — https://github.com/settings/copilot/features for actuals.")


def output_sessions_table(
    session_rows: list[tuple[str, dict]], total_credits: float, budget: float,
    month: date | None = None, time_range: TimeRange | None = None,
) -> None:
    """Print the current month's estimated credits grouped by OpenCode session."""
    header = (
        f"{'Project':<36} {'Session':<60} {'Reqs':>6} {'Input':>12} {'Output':>10} "
        f"{'Cache R':>10} {'Cache W':>10} {'Credits':>10} {'% used':>8} {'% budget':>10}"
    )
    print(f"\nOpencode -> GitHub Copilot AI credit estimate by session ({time_range.label if time_range else month_label(month)})")
    print("=" * len(header))
    print(header)
    print("-" * len(header))
    for session_id, session in session_rows:
        cred_val = credits(session["usd"])
        cred = f"{cred_val:,.1f}" if session["priced"] else "?"
        pct_used = (
            f"{cred_val / total_credits * 100:.1f}%"
            if (session["priced"] and total_credits) else "?"
        )
        pct_budget = (
            f"{cred_val / budget * 100:.2f}%"
            if (session["priced"] and budget) else "?"
        )
        project = display_project_name(
            session.get("project"), session.get("project_is_path", False)
        )
        if len(project) > 34:
            project = project[:33] + "..."
        label = session["title"] or "Untitled session"
        if len(label) > 58:
            label = label[:57] + "..."
        print(
            f"{project:<36} {label:<60} {session['requests']:>6,} {session['input']:>12,} "
            f"{session['output']:>10,} {session['cache_read']:>10,} "
            f"{session['cache_write']:>10,} {cred:>10} {pct_used:>8} {pct_budget:>10}"
        )
        print(f"{'':36}   {session_id}")
    print("-" * len(header))
    pct_budget_total = total_credits / budget * 100 if budget else 0
    print(
        f"{'TOTAL':<36} {'':<60} {'':>6} {'':>12} {'':>10} {'':>10} {'':>10} "
        f"{total_credits:>10,.1f} {'100.0%':>8} {pct_budget_total:>9.2f}%"
    )
    print(f"\nBudget: {budget:,.0f} AI credits")
    remaining = budget - total_credits
    pct_remaining = f" ({remaining / budget * 100:.1f}%)" if budget else ""
    days = days_until_budget_reset()
    reset = "resets tomorrow" if days == 1 else f"resets in {days} days"
    print(f"Remaining: {remaining:,.1f} AI credits{pct_remaining} — budget {reset}")
    retrieved_at = PRICING_META.get("retrieved_at")
    if retrieved_at:
        print(f"Pricing last refreshed: {retrieved_at}")
    print("Local estimate from opencode logs only — https://github.com/settings/copilot/features for actuals.")


def output_sessions_json(
    session_rows: list[tuple[str, dict]], total_credits: float, budget: float,
    month: date | None = None, time_range: TimeRange | None = None,
) -> None:
    import json as _json
    print(_json.dumps({
        "period": time_range.label if time_range else month_label(month),
        "budget": budget,
        "total_credits": round(total_credits, 4),
        "pct_of_budget": round(total_credits / budget * 100, 2) if budget else None,
        "remaining_credits": round(budget - total_credits, 4),
        "pct_remaining": round((budget - total_credits) / budget * 100, 2)
        if budget else None,
        "days_until_reset": days_until_budget_reset()
        if is_current_period_month(time_range, month) else None,
        "sessions": session_output_rows(session_rows, total_credits, budget),
        "pricing_source": PRICING_META.get("source"),
        "pricing_retrieved_at": PRICING_META.get("retrieved_at"),
    }, indent=2))


def prompt_preview(text: str, mode: str) -> str:
    """Format a prompt according to the requested display mode."""
    first_line = text.splitlines()[0] if text.splitlines() else ""
    if mode == "short":
        return first_line[:80]
    if mode == "long":
        return first_line[:300]
    return text


def prompt_data_line(prompt: dict) -> str:
    return (
        f"{prompt['requests']:,} requests  "
        f"{prompt['input']:,} input  {prompt['output']:,} output  "
        f"{prompt['cache_read']:,} cache read  {prompt['cache_write']:,} cache write"
    )


def prompt_timestamp(prompt: dict) -> str:
    """Format a prompt timestamp in local time at minute precision."""
    return datetime.fromtimestamp(prompt["ts_ms"] / 1000).astimezone().strftime(
        "%Y-%m-%dT%H:%M"
    )


def display_project_name(name: str | None, is_path: bool = False) -> str:
    """Use the final two path components when no project name exists."""
    if not name:
        return "Unknown project"
    if is_path:
        components = name.rstrip("/\\").replace("\\", "/").split("/")
        return "/".join(components[-2:]) or name
    return name


def project_timestamp(ts_ms: int, compact: bool = False) -> str:
    """Format a project usage boundary in local time at minute precision."""
    timestamp_format = "%m-%d %H:%M" if compact else "%Y-%m-%d %H:%M"
    return datetime.fromtimestamp(ts_ms / 1000).astimezone().strftime(timestamp_format)


def output_prompts_table(prompts: list[dict], mode: str) -> None:
    """Print prompts and their usage data for one session."""
    if not prompts:
        print("No prompts found for the selected session and period.")
        return
    first = prompts[0]
    print(f"Session: {first['session_id']}")
    print(f"Name: {first['session_title'] or 'Untitled session'}")
    print(f"Project: {display_project_name(first.get('project_name'), first.get('project_is_path', False))}")
    print()
    if mode == "short":
        print(
            f"{'Timestamp':<16} {'Prompt':<80} {'Reqs':>6} {'Input':>10} "
            f"{'Output':>10} {'Cache R':>10} {'Cache W':>10} {'Credits':>10}"
        )
        print("-" * 156)
    for prompt in prompts:
        text = prompt_preview(prompt["prompt"], mode)
        if mode == "short":
            print(
                f"{prompt_timestamp(prompt):<16} {text:<80} "
                f"{prompt['requests']:>6,} {prompt['input']:>10,} "
                f"{prompt['output']:>10,} {prompt['cache_read']:>10,} "
                f"{prompt['cache_write']:>10,} {prompt['credits']:>10,.1f}"
            )
        else:
            lines = text.splitlines() or [""]
            print(f"{prompt_timestamp(prompt)} {lines[0]}")
            if len(lines) > 1:
                print("\n".join(lines[1:]))
            if mode == "full":
                print()
            print(f"    {prompt_data_line(prompt)}")
            print(f"    CREDITS: {prompt['credits']:,.1f}")
            print()


def output_prompts_json(prompts: list[dict], mode: str, month: date | None,
                        time_range: TimeRange | None = None) -> None:
    import json as _json
    print(_json.dumps({
        "period": time_range.label if time_range else month_label(month),
        "session_id": prompts[0]["session_id"] if prompts else None,
        "session_title": prompts[0]["session_title"] if prompts else None,
        "project": display_project_name(
            prompts[0].get("project_name"), prompts[0].get("project_is_path", False)
        ) if prompts else None,
        "prompt_mode": mode,
        "prompts": [
            {
                "timestamp_ms": prompt["ts_ms"],
                "prompt": prompt_preview(prompt["prompt"], mode),
                "requests": prompt["requests"],
                "input_tokens": prompt["input"],
                "output_tokens": prompt["output"],
                "cache_read_tokens": prompt["cache_read"],
                "cache_write_tokens": prompt["cache_write"],
                "credits": round(prompt["credits"], 4),
            }
            for prompt in prompts
        ],
    }, indent=2))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--budget", type=float, default=DEFAULT_BUDGET,
                     help=f"Monthly AI credit budget (default {DEFAULT_BUDGET:,})")
    ap.add_argument("--month", type=parse_month,
                    help="Calendar month to estimate in YYYY-MM format (default: current month)")
    ap.add_argument("--week", type=str,
                    help="ISO week as YYYY-Www, YYYYWww, or week number (default: current week)")
    ap.add_argument("--day", type=str,
                    help="Day as YYYY-MM-DD or day number in the last 31 days")
    ap.add_argument("--hour", type=str,
                    help="Hour as YYYY-MM-DDTHH, YYYY-MM-DD HH, or hour number in the last 24 hours")
    ap.add_argument("--db", default=DEFAULT_DB,
                    help="Path to opencode's SQLite database")
    ap.add_argument("--interval", type=int, default=DEFAULT_INTERVAL,
                    help=f"Auto-refresh interval in seconds (default {DEFAULT_INTERVAL})")
    ap.add_argument("--compact-width", type=int, default=COMPACT_WIDTH,
                    help=f"Terminal width threshold below which compact mode activates (default {COMPACT_WIDTH})")
    ap.add_argument("--compact-height", type=int, default=COMPACT_HEIGHT,
                    help=f"Terminal height threshold below which compact mode activates (default {COMPACT_HEIGHT})")
    ap.add_argument("--output", choices=["json", "table"], default=None,
                     help="Print monthly data in the given format and exit (no TUI)")
    ap.add_argument("--sessions", action="store_true",
                     help="Report monthly data grouped by OpenCode session (no TUI)")
    ap.add_argument("--session", dest="session_id",
                    help="Limit data to one OpenCode session ID")
    ap.add_argument("--prompts", nargs="?", const="short",
                    choices=["short", "long", "full"],
                    help="Print prompts for --session (short, long, or full)")
    ap.add_argument("--remaining", action="store_true",
                    help="Print the number of AI credits left this month and exit "
                         "(cannot be combined with --output)")
    ap.add_argument("--offline", action="store_true",
                    help="Never fetch pricing over the network; use cached/bundled pricing only")
    args = ap.parse_args()

    selectors = [name for name in ("month", "week", "day", "hour") if getattr(args, name) is not None]
    if len(selectors) > 1:
        ap.error("--month, --week, --day, and --hour are mutually exclusive")
    now = _local_now()
    if args.week is not None:
        selected_value = parse_week(args.week, now)
        initial_tab = "week"
    elif args.day is not None:
        selected_value = parse_day(args.day, now)
        initial_tab = "today"
    elif args.hour is not None:
        selected_value = parse_hour(args.hour, now)
        initial_tab = "hour"
    elif args.month is not None:
        selected_value = args.month
        initial_tab = "month"
    else:
        selected_value = None
        initial_tab = "month"
    selected_range = selected_time_range(
        "month" if args.month is not None or selected_value is None else initial_tab,
        selected_value, now,
    )
    selected_ranges = (
        derived_time_ranges(
            {"today": "day"}.get(
                "month" if args.month is not None else initial_tab,
                "month" if args.month is not None else initial_tab,
            ),
            selected_value if selected_value is not None else now.date().replace(day=1),
            now,
        )
        if selectors else {}
    )

    if args.prompts and not args.session_id:
        ap.error("--prompts requires --session SESSION_ID")
    if args.prompts and args.sessions:
        ap.error("--prompts cannot be combined with --sessions")
    if args.remaining and (args.output or args.sessions or args.session_id or args.prompts):
        ap.error("--remaining cannot be combined with --output, --sessions, --session, or --prompts; "
                 "use --output json, which already reports remaining_credits")

    global PRICING, PRICING_META
    if not args.offline:
        PRICING, PRICING_META = pricing_source.load_pricing(refresh=True)

    if args.output or args.remaining or args.sessions or args.prompts:
        time_range = selected_range
        output_range = time_range if args.week or args.day or args.hour else None
        rows = filter_session_rows(
            fetch_rows(args.db, time_range), args.session_id
        )
        if args.prompts:
            prompts = attach_prompt_usage(
                fetch_prompts(args.db, args.session_id, time_range), rows
            )
            if args.output == "json":
                output_prompts_json(prompts, args.prompts, args.month, output_range)
            else:
                output_prompts_table(prompts, args.prompts)
            return
        model_rows = summarize_by_model(rows)
        session_rows = summarize_by_session(rows)
        total = sum(credits(m["usd"]) for _, m in model_rows if m["priced"])
        if args.remaining:
            output_remaining(total, args.budget)
        elif args.sessions and args.output == "json":
            output_sessions_json(session_rows, total, args.budget, args.month, output_range)
        elif args.sessions:
            output_sessions_table(session_rows, total, args.budget, args.month, output_range)
        elif args.output == "json":
            output_json(model_rows, total, args.budget, args.month, output_range)
        else:
            output_table(model_rows, total, args.budget, args.month, output_range)
        return

    app = CreditEstimatorApp(db=args.db, budget=args.budget, interval=args.interval,
                              compact_width=args.compact_width, compact_height=args.compact_height,
                              offline=args.offline, month=args.month,
                              selected_range=selected_range if selectors else None,
                              initial_tab=initial_tab,
                              selected_ranges=selected_ranges,
                              session_id=args.session_id)
    app.run()


if __name__ == "__main__":
    main()
