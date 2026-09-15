"""
Composio bridge for Addy — Google Workspace (Calendar, Tasks, Sheets, Docs, Gmail).

Reuses the already-authenticated Composio CLI on the VPS
(`~/.local/bin/composio`). No new credentials or OAuth flows are
introduced; the CLI's existing login (org: adarshsingh) carries
the Google Workspace authorization.

The bridge is a thin subprocess wrapper around `composio execute <SLUG> -d '<json>'`.
All Google Workspace tools are admin-gated in the tool registry — visitors
(PUBLIC mode) cannot call them.

Design notes:
  - Composio slugs use SNAKE_CASE parameter names (time_min, calendar_id, ...).
  - Some read-only tools return large payloads to a temp file (look for
    "storedInFile": true and read `outputFilePath` instead of inline data).
  - Timezone: the user is in Asia/Kolkata. Where a tool accepts a timezone
    parameter, we default to IST.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.config.settings import get_settings
from app.observability.logging import get_logger

log = get_logger(__name__)

# ── Composio CLI location ────────────────────────────────────────────────────
_COMPOSIO_BIN_ENV = "COMPOSIO_CLI_PATH"
_DEFAULT_COMPOSIO_BIN = os.path.expanduser("~/.local/bin/composio")


def _composio_bin() -> str:
    path = os.environ.get(_COMPOSIO_BIN_ENV, _DEFAULT_COMPOSIO_BIN)
    if not os.path.exists(path):
        path = shutil.which("composio") or ""
    return path


# ── Timezone helper ──────────────────────────────────────────────────────────
_IST = ZoneInfo("Asia/Kolkata")


def _now_ist() -> str:
    """RFC3339 current time in IST, formatted for Composio time_min/time_max."""
    return datetime.now(_IST).isoformat()


# ── Composio bridge (subprocess, same pattern as _run_hermes_cli) ───────────


class ComposioClient:
    """
    Thin wrapper over `composio execute <SLUG> -d '<json>'`.

    Returns a dict with `success` and either `data` or `error`.
    For large payloads, reads the `outputFilePath` and returns that.
    """

    def __init__(self, timeout_s: int = 60):
        self.timeout_s = timeout_s
        self.bin = _composio_bin()

    def _run(self, slug: str, data: dict[str, Any]) -> dict[str, Any]:
        if not self.bin or not os.path.exists(self.bin):
            return {"success": False, "error": f"Composio CLI not found at {self.bin or 'PATH'}"}

        cmd = [self.bin, "execute", slug, "-d", json.dumps(data)]
        log.info("Composio execute", slug=slug, keys=list(data.keys()))
        try:
            res = subprocess.run(
                cmd, capture_output=True, text=True, timeout=self.timeout_s
            )
        except subprocess.TimeoutExpired:
            log.warning("Composio execute timed out", slug=slug, timeout_s=self.timeout_s)
            return {"success": False, "error": f"Composio {slug} timed out after {self.timeout_s}s"}
        except Exception as exc:
            log.error("Composio subprocess failed", slug=slug, error=str(exc))
            return {"success": False, "error": str(exc)}

        stdout = res.stdout.strip()
        if res.returncode != 0 and not stdout:
            return {"success": False, "error": res.stderr.strip() or f"exit code {res.returncode}"}

        try:
            out = json.loads(stdout)
        except json.JSONDecodeError:
            return {"success": False, "error": f"Non-JSON response: {stdout[:400]}"}

        if not out.get("successful", False):
            return {"success": False, "error": out.get("error", "unknown Composio error")}

        # Large payloads are offloaded to a temp file
        data_field = out.get("data")
        if out.get("storedInFile") and out.get("outputFilePath"):
            try:
                with open(out["outputFilePath"], "r") as f:
                    data_field = json.load(f)
            except Exception as exc:
                log.warning("Could not read Composio output file", path=out.get("outputFilePath"), error=str(exc))
                data_field = out.get("data")

        return {"success": True, "data": data_field}

    # ── Calendar ─────────────────────────────────────────────────────────────

    def list_events(
        self,
        time_min: Optional[str] = None,
        time_max: Optional[str] = None,
        calendar_id: str = "primary",
    ) -> dict[str, Any]:
        """List events in a time window. Defaults: today IST → +14 days."""
        data: dict[str, Any] = {"calendar_id": calendar_id}
        data["time_min"] = time_min or _now_ist()
        data["time_max"] = time_max or datetime.now(_IST).replace(day=datetime.now(_IST).day + 14).isoformat()
        return self._run("GOOGLECALENDAR_EVENTS_LIST", data)

    def find_free_slots(
        self,
        time_min: str,
        time_max: str,
        free_slot_duration_min: int = 30,
        calendar_id: str = "primary",
    ) -> dict[str, Any]:
        """Find free slots between time_min and time_max (IST default)."""
        data: dict[str, Any] = {
            "time_min": time_min,
            "time_max": time_max,
            "timezone": "Asia/Kolkata",
        }
        return self._run("GOOGLECALENDAR_FIND_FREE_SLOTS", data)

    def check_meeting_availability(
        self,
        start: Optional[str] = None,
        end: Optional[str] = None,
        free_slot_duration_min: int = 30,
        max_slots: int = 5,
    ) -> dict[str, Any]:
        """
        'Set up a meeting' flow:
          1. Get free calendar slots in the window (defaults: next 7 days IST).
          2. Return the first `max_slots` free windows plus a human-readable
             summary so the LLM can suggest times to the user.
        """
        from app.config.settings import get_settings
        s = get_settings()
        user_tz = s.user_timezone or "Asia/Kolkata"

        tz = ZoneInfo(user_tz)
        now = datetime.now(tz)
        start_str = start or now.isoformat()
        end_str = end or (now + _days_from_dt(7)).isoformat()

        slots_result = self.find_free_slots(
            time_min=start_str,
            time_max=end_str,
            free_slot_duration_min=free_slot_duration_min,
        )
        if not slots_result.get("success"):
            return slots_result

        data = slots_result.get("data") or {}
        calendars = data.get("calendars", {})
        # Flatten all free slots across calendars
        all_free: list[dict] = []
        for cal in calendars.values():
            all_free.extend(cal.get("free", []))
        all_free.sort(key=lambda s: s.get("start", ""))
        top = all_free[:max_slots]

        return {
            "success": True,
            "timezone": user_tz,
            "window": {"start": start_str, "end": end_str},
            "free_slots": top,
            "summary": (
                f"Found {len(all_free)} free slots between {start_str[:10]} and "
                f"{end_str[:10]} ({user_tz}). "
                f"Top {len(top)}: " +
                "; ".join(f"{s.get('start','?')[:16]}–{s.get('end','?')[:16]}" for s in top)
            ),
        }

    # ── Tasks ────────────────────────────────────────────────────────────────

    def list_tasks(
        self,
        status: Optional[str] = "open",
        max_results: int = 50,
        tasklist_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        List Google Tasks.

        status: 'open' (completedMax=0, completedMin=0), 'completed', or 'all'.
        Uses Composio's documented keys: showCompleted / completedMax / max_tasks_total.
        """
        data: dict[str, Any] = {}
        if tasklist_id:
            data["showAssigned"] = True  # include all tasklists
        if status == "open":
            data["showCompleted"] = False
        elif status == "completed":
            data["showCompleted"] = True
        else:
            data["showCompleted"] = False
            data["showDeleted"] = True
        data["max_tasks_total"] = max_results
        return self._run("GOOGLETASKS_LIST_ALL_TASKS", data)

    def add_task(self, title: str, notes: Optional[str] = None,
                 due: Optional[str] = None, tasklist_id: Optional[str] = None) -> dict[str, Any]:
        data: dict[str, Any] = {"title": title}
        if notes:
            data["notes"] = notes
        if due:
            data["due"] = due
        if tasklist_id:
            data["tasklist_id"] = tasklist_id
        return self._run("GOOGLETASKS_INSERT_TASK", data)

    def complete_task(self, task_id: str, tasklist_id: Optional[str] = None) -> dict[str, Any]:
        data: dict[str, Any] = {"task_id": task_id, "status": "completed"}
        if tasklist_id:
            data["tasklist_id"] = tasklist_id
        return self._run("GOOGLETASKS_PATCH_TASK", data)

    # ── Sheets ───────────────────────────────────────────────────────────────

    def read_sheets(self, spreadsheet_id: str, range_spec: str = "A1:Z100") -> dict[str, Any]:
        """Read a range from a Google Sheet. range_spec e.g. 'Sheet1!A1:F50'."""
        return self._run(
            "GOOGLESHEETS_VALUES_GET",
            {"spreadsheet_id": spreadsheet_id, "range": range_spec},
        )

    def search_sheets(self, query: str, max_results: int = 10) -> dict[str, Any]:
        return self._run(
            "GOOGLESHEETS_SEARCH_SPREADSHEETS",
            {"query": query, "max_results": max_results},
        )

    # ── Docs ─────────────────────────────────────────────────────────────────

    def read_doc(self, document_id: str) -> dict[str, Any]:
        return self._run(
            "GOOGLEDOCS_GET_DOCUMENT_PLAINTEXT",
            {"document_id": document_id},
        )

    def search_docs(self, query: str, max_results: int = 10) -> dict[str, Any]:
        return self._run(
            "GOOGLEDOCS_SEARCH_DOCUMENTS",
            {"query": query, "max_results": max_results},
        )

    # ── Gmail ────────────────────────────────────────────────────────────────

    def read_gmail(self, max_results: int = 10, query: Optional[str] = None) -> dict[str, Any]:
        """Fetch recent (or query-matched) emails from Adarsh's Gmail inbox."""
        data: dict[str, Any] = {}
        if max_results:
            data["max_results"] = max_results
        if query:
            data["query"] = query
        return self._run("GMAIL_FETCH_EMAILS", data)

    def search_gmail(self, query: str, max_results: int = 5) -> dict[str, Any]:
        return self._run("GMAIL_FETCH_EMAILS", {"query": query, "max_results": max_results})


# ── helpers ──────────────────────────────────────────────────────────────────

def _days_from_dt(n: int) -> Any:
    from datetime import timedelta
    return timedelta(days=n)


# ── Singleton ────────────────────────────────────────────────────────────────

_instance: Optional[ComposioClient] = None


def get_composio_client() -> ComposioClient:
    global _instance
    if _instance is None:
        s = get_settings()
        _instance = ComposioClient(timeout_s=s.hermes_timeout_s)
    return _instance


def composio_available() -> bool:
    """True if the Composio CLI binary exists on disk."""
    path = _composio_bin()
    return bool(path and os.path.exists(path))


def reset_composio_client() -> None:
    global _instance
    _instance = None
