"""Weekly report - run results storage (P3)

Two things need to outlive the request that produced them:

1. the rendered report, so a report generated on Saturday can still be opened
   on Tuesday without re-hitting every upstream source;
2. a short status record, so "did the scheduled job run, and did every step
   succeed" is answerable from the UI instead of the container log.

Storage: one HTML file per week plus one small JSON status file, under
`<data dir>/weekly_reports/`. The data dir is the volume Docker already
mounts, so reports survive a container rebuild.

A week's file is overwritten by a newer successful run (same week, newer NAV).
Only the status JSON carries "last run failed" - a failed run never replaces
the last good report.
"""

import json
import logging
import os
import re
from typing import Optional

logger = logging.getLogger(__name__)

_SUBDIR = "weekly_reports"
_STATUS_FILE = "last_run.json"
_MAX_REPORTS = 60          # keep about a year; oldest removed first
_WEEK_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _base_dir() -> str:
    from backend.config import settings

    return os.path.join(str(settings.DATABASE_DIR), _SUBDIR)


def _week_file(base: str, week_end: str) -> str:
    return os.path.join(base, f"weekly_report_{week_end}.html")


def _status_path(base: str) -> str:
    return os.path.join(base, _STATUS_FILE)


def _write_atomic(path: str, text: str) -> None:
    """Write via a temp file + rename so a crash mid-write leaves no half file."""
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _prune(base: str) -> None:
    try:
        names = sorted(
            n for n in os.listdir(base)
            if n.startswith("weekly_report_") and n.endswith(".html")
        )
        for name in names[:-_MAX_REPORTS] if len(names) > _MAX_REPORTS else []:
            os.remove(os.path.join(base, name))
    except OSError as e:
        logger.warning(f"周报历史清理失败: {e}")


def save_run(result: dict) -> dict:
    """Persist one run's output. Never raises - called from the scheduler.

    The report file is only written when collection succeeded (facts present)
    and rendering produced HTML. The status file is always written, including
    for failures, so the UI can show why the last run has no report.
    """
    try:
        base = _base_dir()
        os.makedirs(base, exist_ok=True)
        week_end = str(result.get("week_end") or "")
        errors = list(result.get("errors") or [])
        html = result.get("html") or ""
        saved_path: Optional[str] = None
        if _WEEK_RE.match(week_end) and html and result.get("facts") is not None:
            path = _week_file(base, week_end)
            _write_atomic(path, html)
            saved_path = path
            _prune(base)

        from backend.utils.timezone import now_beijing

        status = {
            "ran_at": now_beijing().strftime("%Y-%m-%d %H:%M:%S"),
            "week_end": week_end,
            "ok": bool(saved_path) and not errors,
            "has_report": saved_path is not None,
            "errors": errors[:10],
            "pool_count": result.get("pool_count"),
            "pool_unavailable": result.get("pool_unavailable"),
            "narrated": bool((result.get("narrative") or {}).get("text")),
            "narrative_model": (result.get("narrative") or {}).get("model") or "",
            "narrative_audit": (result.get("narrative") or {}).get("audit"),
        }
        _write_atomic(_status_path(base), json.dumps(status, ensure_ascii=False))
        return status
    except Exception as e:  # noqa: BLE001 - persistence must not break the job
        logger.error(f"周报结果落盘失败: {type(e).__name__}: {e}")
        return {"ok": False, "has_report": False, "errors": [f"store: {type(e).__name__}"]}


def is_valid_week(week_end) -> bool:
    """YYYY-MM-DD only - this key builds a file path, so anything else is rejected."""
    return bool(_WEEK_RE.match(week_end or ""))


def read_report(week_end: str) -> Optional[str]:
    """Stored HTML for a week, or None if absent / bad key."""
    if not is_valid_week(week_end):
        return None
    path = _week_file(_base_dir(), week_end)
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def read_status() -> Optional[dict]:
    try:
        with open(_status_path(_base_dir()), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def list_reports() -> list[dict]:
    """Stored reports, newest week first: [{week_end, size, mtime}]

    mtime 走 format_beijing：python:3.9-slim 镜像无 tzdata，进程本地时区
    实际是 UTC，`time.localtime` 会把 22:25 的报告显示成 14:25（NAS 实测）。
    """
    from backend.utils.timezone import format_beijing

    base = _base_dir()
    try:
        names = os.listdir(base)
    except OSError:
        return []
    out: list[dict] = []
    for name in names:
        if not (name.startswith("weekly_report_") and name.endswith(".html")):
            continue
        week_end = name[len("weekly_report_"):-len(".html")]
        if not _WEEK_RE.match(week_end):
            continue
        path = os.path.join(base, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        out.append({"week_end": week_end, "size": st.st_size,
                    "mtime": format_beijing(st.st_mtime)})
    out.sort(key=lambda r: r["week_end"], reverse=True)
    return out
