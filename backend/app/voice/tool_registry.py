"""
Tool registry containing Gemini function declarations
and Python function handlers for all Addy capabilities.

Security model:
  PUBLIC  → portfolio_search, collect_lead_info, transfer_to_agent (addy/nova only)
  ADMIN   → all above + hermes_*, calendar, email, transfer_to_agent (includes atlas)
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from typing import Any, Callable, Dict, List
from google.genai import types
from app.config.settings import get_settings
from app.observability.logging import get_logger
from app.db import save_lead
from app.voice.permission_matrix import AccessMode

log = get_logger(__name__)
settings = get_settings()

# Type alias for tool execution handler
ToolHandler = Callable[..., Any]


# ── Subprocess Hermes CLI Executor ───────────────────────────────────────────

def _run_hermes_cli(query: str) -> dict[str, Any]:
    """Execute a single query against Hermes CLI using a secure subprocess."""
    try:
        hermes_home = os.environ.get("HERMES_HOME", "/home/ubuntu/.hermes")
        hermes_cli_py = os.path.join(hermes_home, "hermes-agent", "cli.py")
        hermes_python = os.path.join(hermes_home, "hermes-agent", "venv", "bin", "python")

        if not os.path.exists(hermes_cli_py):
            log.warning(
                "Hermes CLI not found at configured path",
                path=hermes_cli_py,
            )
            return {
                "success": False,
                "error": (
                    f"Hermes is not reachable. CLI not found at: {hermes_cli_py}. "
                    "Please verify HERMES_HOME is correctly configured on the VPS."
                ),
            }

        log.info("Invoking Hermes CLI subprocess", query_preview=query[:60])
        env = os.environ.copy()
        env["HERMES_HOME"] = hermes_home

        res = subprocess.run(
            [hermes_python, hermes_cli_py, "-q", query, "--quiet"],
            capture_output=True,
            text=True,
            timeout=45,
            env=env,
        )

        stdout = res.stdout.strip()
        stderr = res.stderr.strip()
        exit_code = res.returncode

        log.info("Hermes CLI execution complete", exit_code=exit_code)

        if exit_code == 0:
            return {"success": True, "output": stdout}
        else:
            return {"success": False, "error": stderr or f"Process exited with code {exit_code}"}

    except subprocess.TimeoutExpired:
        log.warning("Hermes CLI execution timed out")
        return {"success": False, "error": "Hermes execution timed out after 45 seconds."}
    except Exception as exc:
        log.error("Hermes CLI subprocess failed", error=str(exc))
        return {"success": False, "error": str(exc)}


# ── Python Tool Handlers ──────────────────────────────────────────────────────

async def handle_portfolio_search(query: str) -> dict[str, Any]:
    """Search Adarsh's portfolio CV database via the portfolio backend API."""
    import httpx
    portfolio_url = settings.portfolio_backend_url
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            url = f"{portfolio_url}/api/v1/portfolio/rag/playground"
            resp = await client.get(url, params={"query": query})
            if resp.status_code == 200:
                return {"success": True, "results": resp.json()}
            return {
                "success": False,
                "error": f"Portfolio API returned status {resp.status_code}",
            }
    except httpx.ConnectError:
        log.warning("Portfolio backend unreachable", url=portfolio_url)
        return {
            "success": False,
            "error": (
                "Portfolio information is temporarily unavailable. "
                "I'll answer based on what I know, but cannot retrieve real-time details right now."
            ),
        }
    except Exception as exc:
        log.error("Portfolio RAG tool failed", error=str(exc))
        return {"success": False, "error": str(exc)}


async def _forward_lead_to_portfolio(name: str, email: str, requirements: str) -> dict[str, Any]:
    """
    Forward a confirmed voice lead to the portfolio backend so the existing
    notification pipeline (Lark Mail to Adarsh + WhatsApp alert) fires.
    """
    import httpx
    portfolio_url = settings.portfolio_backend_url
    subject = requirements.strip()[:80] or "Voice connection request"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            url = f"{portfolio_url}/api/v1/portfolio/contact/voice"
            resp = await client.post(
                url,
                json={
                    "name": name,
                    "email": email,
                    "subject": subject,
                    "message": requirements,
                },
            )
            if resp.status_code == 200:
                return {"success": True}
            if resp.status_code == 422:
                return {
                    "success": False,
                    "error": "invalid_email",
                    "message": (
                        "The email address provided appears to be invalid. "
                        "Politely ask the visitor to confirm their email address."
                    ),
                }
            if resp.status_code == 429:
                return {
                    "success": False,
                    "error": "rate_limited",
                    "message": "Too many requests were sent recently. Ask the visitor to try again in a few minutes.",
                }
            return {
                "success": False,
                "error": f"Portfolio API returned status {resp.status_code}",
            }
    except httpx.ConnectError:
        log.warning("Portfolio backend unreachable for lead forwarding", url=portfolio_url)
        return {
            "success": False,
            "error": "portfolio_unreachable",
            "message": "The portfolio notification service is temporarily unreachable.",
        }
    except Exception as exc:
        log.error("Lead forwarding to portfolio failed", error=str(exc))
        return {"success": False, "error": str(exc)}


async def handle_collect_lead_info(name: str, email: str, requirements: str) -> dict[str, Any]:
    """
    Collect outreach contact information: save to the local SQLite db and
    forward to the portfolio backend, which emails Adarsh via Lark Mail
    and sends him a WhatsApp alert.
    """
    import asyncio
    import re
    name, email, requirements = name.strip(), email.strip().lower(), requirements.strip()
    if (not 0 < len(name) <= 120 or not 0 < len(requirements) <= 2000
            or len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)):
        return {"success": False, "message": "Ask for a short brief and reconfirm the email, spelling it back."}
    saved_locally = False
    try:
        await asyncio.to_thread(save_lead, name, email, requirements)
        saved_locally = True
        log.info("Lead collected successfully")
    except Exception as exc:
        log.error("Lead collection tool failed", error=str(exc))

    forwarded = await _forward_lead_to_portfolio(name, email, requirements)

    if forwarded.get("success"):
        return {
            "success": True,
            "message": (
                f"Contact request received and sent to Adarsh — he has just been "
                f"notified by email about {name}'s enquiry. Tell the visitor that "
                f"the enquiry has been received. Do not promise a response time."
            ),
        }
    if saved_locally:
        return {
            "success": True,
            "message": (
                f"Contact request from {name} was saved. However, the email "
                f"notification to Adarsh could not be sent right now "
                f"({forwarded.get('error', 'unknown error')}). Do not tell the "
                f"visitor that an email was sent."
            ),
        }
    return {
        "success": False,
        "error": forwarded.get("message") or "Failed to save the contact request.",
    }


async def handle_transfer_to_agent(agent_name: str) -> dict[str, Any]:
    """
    Switches the session's active assistant persona.

    Note: The transfer target is validated at the session level against
    the current AccessMode. Public sessions cannot transfer to 'atlas'.
    """
    return {"success": True, "action": "TRANSFER", "target": agent_name.lower()}


async def handle_hermes_get_status() -> dict[str, Any]:
    """Check Hermes server, active gateway status, and systems (admin only)."""
    return _run_hermes_cli("Check server and gateway status.")


async def handle_hermes_check_deployment(project: str) -> dict[str, Any]:
    """Check project deployment logs and branch health (admin only)."""
    return _run_hermes_cli(f"Check deployment status for project {project}.")


async def handle_hermes_deploy_project(
    project: str, target: str, confirm: bool = False
) -> dict[str, Any]:
    """Deploy a target project to environment (requires verbal confirmation, admin only)."""
    if not confirm:
        return {
            "success": False,
            "status": "CONFIRMATION_REQUIRED",
            "message": (
                f"Deploying {project} to {target} will restart the service and apply code changes. "
                "Please ask Adarsh to confirm before proceeding."
            ),
        }
    return _run_hermes_cli(f"Deploy project {project} to target environment {target}.")


async def handle_hermes_restart_service(service: str, confirm: bool = False) -> dict[str, Any]:
    """Restart a system service (requires verbal confirmation, admin only)."""
    if not confirm:
        return {
            "success": False,
            "status": "CONFIRMATION_REQUIRED",
            "message": (
                f"Restarting service '{service}' will cause a brief outage. "
                "Please ask Adarsh to confirm before proceeding."
            ),
        }
    return _run_hermes_cli(f"Restart system service {service}.")


async def handle_hermes_git_update(project: str, confirm: bool = False) -> dict[str, Any]:
    """Fetch and pull git repository updates (requires verbal confirmation, admin only)."""
    if not confirm:
        return {
            "success": False,
            "status": "CONFIRMATION_REQUIRED",
            "message": (
                f"Pulling updates for {project} will apply the latest code changes. "
                "Please ask Adarsh to confirm before proceeding."
            ),
        }
    return _run_hermes_cli(f"Git pull updates and resolve conflicts for {project}.")


# ── Hermes voice tools — "give Hermes a voice" ───────────────────────────────
# Atlas can now drive full Hermes capabilities by speaking to Addy/Atlas.
# All are admin-only; destructive ones require verbal confirmation.

async def handle_hermes_ask(query: str) -> dict[str, Any]:
    """
    Ask Hermes a question or delegate a task to it (admin only).

    This is the general-purpose bridge — Hermes answers using all its own
    tools (web, terminal, memory, etc.). Safe for read/analysis; for
    anything that changes the system, use the specific tools below.
    """
    return _run_hermes_cli(query)


async def handle_hermes_memory_search(query: str, limit: int = 5) -> dict[str, Any]:
    """Search Hermes's persistent memory across past sessions (admin only, read-only)."""
    return _run_hermes_cli(
        f"Search your memory for: {query!r}. Show the top {limit} most relevant notes. "
        "Do not modify any files — read-only search only."
    )


async def handle_hermes_cron_list() -> dict[str, Any]:
    """List all scheduled Hermes cron jobs and their status (admin only, read-only)."""
    return _run_hermes_cli(
        "List all my cron jobs. For each, give the job_id, name, schedule, "
        "enabled status, and the last delivery target. Do not modify any job."
    )


async def handle_hermes_cron_run(job_id: str, confirm: bool = False) -> dict[str, Any]:
    """
    Trigger a Hermes cron job to run now (admin only, requires verbal confirmation).
    """
    if not confirm:
        return {
            "success": False,
            "status": "CONFIRMATION_REQUIRED",
            "message": (
                f"Running cron job '{job_id}' now will execute its task immediately. "
                "Please ask Adarsh to confirm before proceeding."
            ),
        }
    return _run_hermes_cli(
        f"Run the cron job with job_id '{job_id}' immediately. "
        "Report back the result once it completes."
    )


async def handle_hermes_skill_list(category: str | None = None) -> dict[str, Any]:
    """List Hermes skills, optionally filtered by category (admin only, read-only)."""
    prompt = "List all available skills (name + one-line description)."
    if category:
        prompt += f" Filter to category: {category}."
    return _run_hermes_cli(prompt)


async def handle_hermes_run_terminal(command: str, confirm: bool = False) -> dict[str, Any]:
    """
    Run a shell command on the VPS via Hermes's terminal tool (admin only, requires confirmation).
    Use for ad-hoc sysadmin tasks Hermes can't otherwise expose.
    """
    if not confirm:
        return {
            "success": False,
            "status": "CONFIRMATION_REQUIRED",
            "message": (
                f"Running shell command '{command}' may modify the system. "
                "Please ask Adarsh to confirm before proceeding."
            ),
        }
    return _run_hermes_cli(
        f"Use your terminal tool to run this exact command and report the exit code and output: "
        f"{command!r}. Do not modify the command."
    )


# ── Memory & Conversation tools (remember / recall / status) ────────────────

async def handle_remember(fact: str, tags: str = "") -> dict[str, Any]:
    """
    Permanently store a fact the admin explicitly asked to remember.
    Available to Addy, Nova, and Atlas (admin-gated).
    """
    from app.memory_store import handle_remember as _hr
    return await asyncio.get_event_loop().run_in_executor(
        None, lambda: _hr(fact, tags)
    )


async def handle_recall(query: str, limit: int = 5) -> dict[str, Any]:
    """
    Recall stored facts, optionally filtered by tag/keyword.
    Any persona can call this to retrieve previously saved information.
    """
    from app.memory_store import handle_recall as _hr
    return await asyncio.get_event_loop().run_in_executor(
        None, lambda: _hr(query, limit)
    )


async def handle_conversation_status(session_id: str = "") -> dict[str, Any]:
    """
    Read back a stored conversation transcript/summary for a session ID.
    If no session_id given, returns the 5 most recent conversations.
    """
    from app.memory_store import handle_conversation_status as _hcs, list_recent_conversations
    if not session_id:
        recent = list_recent_conversations(limit=5)
        return {
            "success": True,
            "conversations": [
                {
                    "session_id": c.get("session_id"),
                    "character": c.get("character"),
                    "access_mode": c.get("access_mode"),
                    "summary": c.get("summary"),
                    "email_sent_at": c.get("email_sent_at"),
                    "created_at": c.get("created_at"),
                }
                for c in recent
            ],
        }
    return await asyncio.get_event_loop().run_in_executor(
        None, lambda: _hcs(session_id)
    )


async def handle_read_calendar_availability(
    days: int = 14,
    free_slot_duration_min: int = 30,
    max_slots: int = 5,
) -> dict[str, Any]:
    """
    Read Adarsh's Google Calendar free slots via Composio (admin only).
    Also surfaces pending Google Tasks so the LLM can suggest realistic times.
    """
    from app.integrations.composio import get_composio_client, composio_available

    if not composio_available():
        return {
            "success": False,
            "error": "composio_not_configured",
            "message": "Composio CLI not available on this host. Install it or set COMPOSIO_CLI_PATH.",
        }

    client = get_composio_client()

    # 1. Calendar free slots
    cal = client.check_meeting_availability(
        free_slot_duration_min=free_slot_duration_min,
        max_slots=max_slots,
    )
    cal_success = cal.get("success", False)
    cal_slots = cal.get("free_slots", [])
    cal_summary = cal.get("summary", "")

    # 2. Pending tasks (context for scheduling)
    tasks = client.list_tasks(status="open", max_results=20)
    task_titles: list[str] = []
    if tasks.get("success"):
        task_items = (tasks.get("data") or {}).get("tasks") or []
        for t in task_items[:15]:
            title = t.get("title") or "(no subject)"
            due = t.get("due") or ""
            task_titles.append(f"{title}" + (f" (due {due[:10]})" if due else ""))

    return {
        "success": cal_success,
        "timezone": "Asia/Kolkata",
        "free_slots": cal_slots,
        "calendar_summary": cal_summary,
        "pending_tasks": task_titles,
        "tasks_available": tasks.get("success", False),
        "error": None if cal_success else cal.get("error"),
        "note": (
            "Use these free slots to propose meeting times. "
            "If no slots match Adarsh's stated preference, say so honestly."
        ),
    }


async def handle_list_tasks(status: str = "open", max_results: int = 20) -> dict[str, Any]:
    """List Adarsh's Google Tasks (admin only). status: open|completed|all."""
    from app.integrations.composio import get_composio_client, composio_available
    if not composio_available():
        return {"success": False, "error": "composio_not_configured",
                "message": "Composio CLI not available on this host."}
    result = get_composio_client().list_tasks(status=status, max_results=max_results)
    if result.get("success"):
        data = result.get("data") or {}
        items = data.get("tasks") or data.get("items") or []
        return {
            "success": True,
            "status": status,
            "count": len(items),
            "tasks": [
                {
                    "id": t.get("id") or t.get("task_id"),
                    "title": t.get("title") or t.get("name") or "(no subject)",
                    "due": t.get("due") or t.get("due_date"),
                    "notes": (t.get("notes") or "")[:200],
                    "status": t.get("status", "open" if status == "open" else ""),
                }
                for t in items
            ],
        }
    return {"success": False, "error": result.get("error")}


async def handle_add_task(
    title: str,
    notes: str = "",
    due: str = "",
    confirm: bool = False,
) -> dict[str, Any]:
    """Add a Google Task (admin only; write action — requires verbal confirmation)."""
    from app.integrations.composio import get_composio_client, composio_available
    if not confirm:
        return {
            "success": False,
            "status": "CONFIRMATION_REQUIRED",
            "message": f"Adding task '{title}' requires verbal confirmation. Ask Adarsh to confirm.",
        }
    if not composio_available():
        return {"success": False, "error": "composio_not_configured"}
    result = get_composio_client().add_task(title=title, notes=notes or None, due=due or None)
    if result.get("success"):
        return {"success": True, "message": f"Task '{title}' added."}
    return {"success": False, "error": result.get("error")}


async def handle_complete_task(task_id: str, confirm: bool = False) -> dict[str, Any]:
    """Mark a Google Task as completed (admin only; write action)."""
    from app.integrations.composio import get_composio_client, composio_available
    if not confirm:
        return {
            "success": False,
            "status": "CONFIRMATION_REQUIRED",
            "message": "Completing a task requires verbal confirmation. Ask Adarsh to confirm.",
        }
    if not composio_available():
        return {"success": False, "error": "composio_not_configured"}
    result = get_composio_client().complete_task(task_id)
    if result.get("success"):
        return {"success": True, "message": "Task marked as completed."}
    return {"success": False, "error": result.get("error")}


async def handle_read_sheets(
    spreadsheet_id: str,
    range_spec: str = "A1:Z100",
) -> dict[str, Any]:
    """Read a range from Adarsh's Google Sheets (admin only)."""
    from app.integrations.composio import get_composio_client, composio_available
    if not composio_available():
        return {"success": False, "error": "composio_not_configured"}
    result = get_composio_client().read_sheets(spreadsheet_id, range_spec)
    if result.get("success"):
        return {"success": True, "data": result.get("data")}
    return {"success": False, "error": result.get("error")}


async def handle_search_sheets(query: str, max_results: int = 10) -> dict[str, Any]:
    """Search Adarsh's Google Sheets by keyword (admin only)."""
    from app.integrations.composio import get_composio_client, composio_available
    if not composio_available():
        return {"success": False, "error": "composio_not_configured"}
    result = get_composio_client().search_sheets(query, max_results)
    if result.get("success"):
        data = result.get("data") or {}
        # Composio GOOGLESHEETS_SEARCH_SPREADSHEETS returns sheets under data['spreadsheets']
        sheets = data.get("spreadsheets") or []
        return {
            "success": True,
            "count": len(sheets),
            "total_found": data.get("total_found"),
            "results": [
                {
                    "id": s.get("id") or s.get("spreadsheetId"),
                    "title": s.get("title") or s.get("name"),
                    "modified_time": s.get("modifiedTime"),
                }
                for s in sheets[:max_results]
            ],
        }
    return {"success": False, "error": result.get("error")}


async def handle_read_doc(document_id: str) -> dict[str, Any]:
    """Read a Google Doc as plain text (admin only)."""
    from app.integrations.composio import get_composio_client, composio_available
    if not composio_available():
        return {"success": False, "error": "composio_not_configured"}
    result = get_composio_client().read_doc(document_id)
    if result.get("success"):
        return {"success": True, "content": result.get("data")}
    return {"success": False, "error": result.get("error")}


async def handle_search_docs(query: str, max_results: int = 10) -> dict[str, Any]:
    """Search Adarsh's Google Docs by keyword (admin only)."""
    from app.integrations.composio import get_composio_client, composio_available
    if not composio_available():
        return {"success": False, "error": "composio_not_configured"}
    result = get_composio_client().search_docs(query, max_results)
    if result.get("success"):
        data = result.get("data") or {}
        # Composio GOOGLEDOCS_SEARCH_DOCUMENTS returns files under data['files']
        files = data.get("files") or []
        return {
            "success": True,
            "count": len(files),
            "results": [
                {
                    "id": f.get("id"),
                    "name": f.get("name") or f.get("title"),
                    "modified_time": f.get("modifiedTime"),
                    "webview_link": f.get("webViewLink"),
                }
                for f in files[:max_results]
            ],
        }
    return {"success": False, "error": result.get("error")}


async def handle_read_gmail(max_results: int = 10, query: str = "") -> dict[str, Any]:
    """Fetch recent or query-matched emails from Adarsh's Gmail inbox (admin only)."""
    from app.integrations.composio import get_composio_client, composio_available
    if not composio_available():
        return {"success": False, "error": "composio_not_configured"}
    result = get_composio_client().read_gmail(max_results=max_results, query=query or None)
    if result.get("success"):
        data = result.get("data") or {}
        emails = data.get("emails") or data.get("messages") or []
        return {
            "success": True,
            "count": len(emails),
            "emails": [
                {
                    "id": e.get("id") or e.get("messageId"),
                    "subject": e.get("subject") or e.get("snippet", "")[:80],
                    "from": (e.get("from") or e.get("sender") or "")[:80],
                    "date": e.get("date") or e.get("receivedDate"),
                    "snippet": (e.get("snippet") or "")[:200],
                }
                for e in emails[:max_results]
            ],
        }
    return {"success": False, "error": result.get("error")}


def _mail_unavailable() -> dict[str, Any]:
    """Consistent error shape when mail is not configured/enabled."""
    return {
        "success": False,
        "error": "mail_not_configured",
        "message": (
            "Email integration is not configured yet. Adarsh's inbox is not "
            "connected — set the MAIL_ENABLED / MAIL_APP_PASSWORD values and "
            "restart the service to enable it."
        ),
    }


async def handle_auto_reply(limit: int = 5) -> dict[str, Any]:
    """
    Scan the inbox, apply the reply policy, and return which messages Addy
    SHOULD reply to (excluding own mail, OTP, no-reply, bounces, etc.).

    The LLM agent then drafts a reply for each eligible message and calls
    send_admin_email. This tool is the guard-rail layer — it never sends mail.
    """
    from app.integrations.mail import get_mail_client, get_reply_policy, mail_available
    if not mail_available():
        return _mail_unavailable()
    try:
        policy = get_reply_policy()
        client = get_mail_client()
        envelopes = client.fetch_inbox(limit=limit, unread_only=True)
        # Pre-read bodies for OTP detection (subject + body combined)
        bodies: dict[int, str] = {}
        for e in envelopes:
            try:
                r = client.read_message(e.seq_id)
                bodies[e.seq_id] = (r.get("body", "") + " " + r.get("subject", "")).strip()
            except Exception:
                bodies[e.seq_id] = e.preview

        decisions = policy.evaluate_batch(envelopes, bodies)

        results = []
        for env, dec in zip(envelopes, decisions):
            entry: dict[str, Any] = {
                "seq_id": env.seq_id,
                "from": env.from_addr,
                "subject": env.subject,
                "date": env.date.isoformat(),
                "preview": env.preview[:200],
                "should_reply": dec.should_reply,
                "reason": dec.reason,
                "flags": dec.flags,
            }
            if not dec.should_reply:
                results.append(entry)
                continue

            # For eligible messages, fetch full context needed to draft a reply
            try:
                r = client.read_message(env.seq_id)
                entry["full_body"] = r.get("body", "")
                entry["message_id"] = r.get("message_id", "")
                entry["in_reply_to"] = r.get("in_reply_to", "")
            except Exception:
                entry["full_body"] = env.preview

            results.append(entry)

        return {
            "success": True,
            "total_unread": len(envelopes),
            "eligible_for_reply": sum(1 for r in results if r.get("should_reply")),
            "skipped": sum(1 for r in results if not r.get("should_reply")),
            "decisions": results,
            "note": (
                "For each eligible email, use the 'full_body' and 'in_reply_to' "
                "fields to draft a reply, then call send_admin_email with the "
                "appropriate In-Reply-To header."
            ),
        }
    except Exception as exc:
        log.error("auto_reply failed", error=str(exc))
        return {"success": False, "error": str(exc)}


async def handle_read_inbox(limit: int = 10, unread_only: bool = False) -> dict[str, Any]:
    """Read the most recent inbox emails via IMAP (admin only)."""
    from app.integrations.mail import get_mail_client, mail_available
    if not mail_available():
        return _mail_unavailable()
    try:
        envelopes = get_mail_client().fetch_inbox(limit=limit, unread_only=unread_only)
        return {
            "success": True,
            "count": len(envelopes),
            "unread_only": unread_only,
            "emails": [
                {
                    "seq_id": e.seq_id,
                    "date": e.date.isoformat(),
                    "subject": e.subject,
                    "from": e.from_addr,
                    "to": e.to_addrs,
                    "has_attachment": e.has_attachment,
                    "preview": e.preview,
                }
                for e in envelopes
            ],
        }
    except Exception as exc:
        log.error("read_inbox failed", error=str(exc))
        return {"success": False, "error": str(exc)}


async def handle_read_email(seq_id: int) -> dict[str, Any]:
    """Read the full content of one inbox message by sequence id (admin only)."""
    from app.integrations.mail import get_mail_client, mail_available
    if not mail_available():
        return _mail_unavailable()
    try:
        result = get_mail_client().read_message(seq_id=int(seq_id))
        if result.get("success"):
            return {
                "success": True,
                "subject": result.get("subject"),
                "from": result.get("from"),
                "to": result.get("to"),
                "date": result.get("date"),
                "body": result.get("body", ""),
                "attachments": result.get("attachments", []),
            }
        return {"success": False, "error": result.get("error", "unknown error")}
    except Exception as exc:
        log.error("read_email failed", seq_id=seq_id, error=str(exc))
        return {"success": False, "error": str(exc)}


async def handle_search_email(query: str, limit: int = 5) -> dict[str, Any]:
    """Keyword search across recent inbox subject/sender/body (admin only)."""
    from app.integrations.mail import get_mail_client, mail_available
    if not mail_available():
        return _mail_unavailable()
    try:
        matched = get_mail_client().search_messages(query=query, limit=limit)
        return {
            "success": True,
            "count": len(matched),
            "query": query,
            "emails": [
                {
                    "seq_id": e.seq_id,
                    "date": e.date.isoformat(),
                    "subject": e.subject,
                    "from": e.from_addr,
                    "preview": e.preview,
                }
                for e in matched
            ],
        }
    except Exception as exc:
        log.error("search_email failed", query=query, error=str(exc))
        return {"success": False, "error": str(exc)}


async def handle_send_admin_email(
    to: str,
    subject: str,
    body: str,
    cc: list[str] | None = None,
    html_body: str | None = None,
    in_reply_to: str | None = None,
) -> dict[str, Any]:
    """
    Send an email (or reply).

    Routing (unified pipeline):
      1. Primary  — portfolio REST Lark pipeline (single source of truth for
         sends; Nova visitor leads + Adarsh admin notices all flow here).
      2. Fallback — Addy's own SMTP (stdlib) if the portfolio backend is
         unreachable, so a send never silently fails.
    """
    from app.integrations.mail import get_mail_client, get_portfolio_mail, mail_available

    # 1) Primary path: portfolio REST pipeline
    try:
        result = await get_portfolio_mail().send(
            to=to,
            subject=subject,
            body=body,
            cc=cc,
            html_body=html_body,
            in_reply_to=in_reply_to,
        )
        if result.get("success"):
            return {
                "success": True,
                "message_id": result.get("message_id"),
                "message": result.get("message", f"Email sent to {to} via portfolio pipeline."),
                "via": "portfolio_rest",
            }
        # If portfolio is reachable but rejects (rate-limit / HTTP error),
        # fall through to SMTP so the send still lands.
        log.warning("Portfolio send did not succeed, trying SMTP fallback",
                    error=result.get("error"), to=to)
    except Exception as exc:
        log.warning("Portfolio send raised, trying SMTP fallback",
                    error=str(exc), to=to)

    # 2) Fallback path: Addy's own SMTP (IMAP/SMTP module)
    if not mail_available():
        return _mail_unavailable()
    try:
        receipt = get_mail_client().send_email(
            to=to,
            subject=subject,
            body=body,
            cc=cc,
            html_body=html_body,
            in_reply_to=in_reply_to,
        )
        if receipt.success:
            return {
                "success": True,
                "message_id": receipt.message_id,
                "message": f"Email sent to {to} via SMTP fallback.",
                "via": "smtp_fallback",
            }
        return {"success": False, "error": receipt.error or "Send failed", "via": "smtp_fallback"}
    except Exception as exc:
        log.error("send_admin_email failed (both paths)", to=to, error=str(exc))
        return {"success": False, "error": str(exc)}


# ── Function Declarations ─────────────────────────────────────────────────────

# Public tools — safe for any visitor
_PUBLIC_DECLARATIONS = [
    types.FunctionDeclaration(
        name="portfolio_search",
        description=(
            "Search Adarsh's portfolio and CV database to answer questions about "
            "his projects, skills, experience, or services."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "query": types.Schema(
                    type="STRING",
                    description="The search query to retrieve relevant portfolio information.",
                )
            },
            required=["query"],
        ),
    ),
    types.FunctionDeclaration(
        name="collect_lead_info",
        description=(
            "Collect contact information (name, email, requirements) from a visitor "
            "who wants to get in touch with or hire Adarsh. Calling this saves the "
            "request AND immediately sends an email notification to Adarsh via his "
            "portfolio notification system, plus a WhatsApp alert. "
            "Read the email back carefully. Explain that contact details and a short brief are saved for follow-up. Only call after the visitor confirms. Never include transcripts, passwords or medical details."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "name": types.Schema(type="STRING", description="Visitor's name"),
                "email": types.Schema(type="STRING", description="Visitor's email address"),
                "requirements": types.Schema(
                    type="STRING",
                    description="What the visitor wants to discuss or request",
                ),
            },
            required=["name", "email", "requirements"],
        ),
    ),
    types.FunctionDeclaration(
        name="transfer_to_agent",
        description=(
            "Switch the conversation to another assistant persona. "
            "Public users can only transfer to 'addy' or 'nova'. "
            "'atlas' is restricted to authenticated administrators only."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "agent_name": types.Schema(
                    type="STRING",
                    description=(
                        "Target persona ID: 'addy' (public AI twin) or 'nova' (contact specialist). "
                        "Do NOT transfer to 'atlas' for public visitors."
                    ),
                )
            },
            required=["agent_name"],
        ),
    ),
]

# Admin tools — includes hermes, email, calendar, and atlas access
_ADMIN_DECLARATIONS = _PUBLIC_DECLARATIONS + [
    types.FunctionDeclaration(
        name="hermes_get_status",
        description="Check active server status, messaging gateway processes, and system health.",
        parameters=types.Schema(type="OBJECT", properties={}),
    ),
    types.FunctionDeclaration(
        name="hermes_check_deployment",
        description="Check deployment status, Git branch sync status, and deployment logs of a project.",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "project": types.Schema(type="STRING", description="Name of the project to check")
            },
            required=["project"],
        ),
    ),
    types.FunctionDeclaration(
        name="hermes_deploy_project",
        description="Deploy a target project to environment (requires verbal confirmation from Adarsh).",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "project": types.Schema(type="STRING", description="Project name"),
                "target": types.Schema(
                    type="STRING", description="Target environment (e.g. production)"
                ),
                "confirm": types.Schema(
                    type="BOOLEAN",
                    description="Set to true ONLY after Adarsh has verbally confirmed the deployment.",
                ),
            },
            required=["project", "target"],
        ),
    ),
    types.FunctionDeclaration(
        name="hermes_restart_service",
        description="Restart a systemd service on the VPS (requires verbal confirmation from Adarsh).",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "service": types.Schema(
                    type="STRING", description="Service name (e.g. nginx, addy, portfolio)"
                ),
                "confirm": types.Schema(
                    type="BOOLEAN",
                    description="Set to true ONLY after Adarsh has verbally confirmed the restart.",
                ),
            },
            required=["service"],
        ),
    ),
    types.FunctionDeclaration(
        name="hermes_git_update",
        description="Git pull and update a code repository (requires verbal confirmation from Adarsh).",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "project": types.Schema(type="STRING", description="Project repo name"),
                "confirm": types.Schema(
                    type="BOOLEAN",
                    description="Set to true ONLY after Adarsh has verbally confirmed the git pull.",
                ),
            },
            required=["project"],
        ),
    ),
    types.FunctionDeclaration(
        name="hermes_ask",
        description=(
            "Ask Hermes a question or delegate a task to it. Hermes answers "
            "using all of its own tools (web, terminal, memory, etc.). "
            "Use for analysis, research, or read-only tasks. For system "
            "modifications, prefer the specific hermes_* tools below."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "query": types.Schema(
                    type="STRING",
                    description=(
                        "Natural-language task or question to hand to Hermes. "
                        "Be specific about what you want back."
                    ),
                ),
            },
            required=["query"],
        ),
    ),
    types.FunctionDeclaration(
        name="hermes_memory_search",
        description=(
            "Search Hermes's persistent memory from past sessions. "
            "Read-only — returns relevant notes without modifying anything."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "query": types.Schema(
                    type="STRING",
                    description="Keywords or phrases to search memory for.",
                ),
                "limit": types.Schema(
                    type="INTEGER",
                    description="Max notes to return (default 5).",
                ),
            },
            required=["query"],
        ),
    ),
    types.FunctionDeclaration(
        name="hermes_cron_list",
        description=(
            "List all scheduled Hermes cron jobs with their id, name, "
            "schedule, enabled status, and last delivery target. Read-only."
        ),
        parameters=types.Schema(type="OBJECT", properties={}),
    ),
    types.FunctionDeclaration(
        name="hermes_cron_run",
        description=(
            "Trigger a Hermes cron job to run immediately. "
            "Requires Adarsh's verbal confirmation before executing."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "job_id": types.Schema(
                    type="STRING",
                    description="The job_id from hermes_cron_list.",
                ),
                "confirm": types.Schema(
                    type="BOOLEAN",
                    description="Set to true ONLY after Adarsh has verbally confirmed the run.",
                ),
            },
            required=["job_id"],
        ),
    ),
    types.FunctionDeclaration(
        name="hermes_skill_list",
        description=(
            "List available Hermes skills, optionally filtered by category. "
            "Read-only — shows name and one-line description per skill."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "category": types.Schema(
                    type="STRING",
                    description="Optional category filter (e.g. 'mlops', 'github').",
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="hermes_run_terminal",
        description=(
            "Run an exact shell command on the VPS via Hermes's terminal tool. "
            "Requires Adarsh's verbal confirmation before executing. "
            "Use for ad-hoc sysadmin tasks; for routine operations prefer "
            "the specific hermes_* tools."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "command": types.Schema(
                    type="STRING",
                    description="The exact shell command to run. Will not be modified.",
                ),
                "confirm": types.Schema(
                    type="BOOLEAN",
                    description="Set to true ONLY after Adarsh has verbally confirmed execution.",
                ),
            },
            required=["command"],
        ),
    ),
    types.FunctionDeclaration(
        name="read_calendar_availability",
        description="Read Adarsh's calendar availability for scheduling.",
        parameters=types.Schema(type="OBJECT", properties={}),
    ),
    types.FunctionDeclaration(
        name="read_inbox",
        description=(
            "Read the most recent emails in Adarsh's inbox. Returns a list of "
            "email summaries (subject, sender, date, preview). Read-only. "
            "Call this before replying so the right email is in context."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "limit": types.Schema(
                    type="INTEGER",
                    description="How many recent emails to fetch (default 10, max 50).",
                ),
                "unread_only": types.Schema(
                    type="BOOLEAN",
                    description="Only fetch unread emails (default false).",
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="read_email",
        description=(
            "Read the full content of a specific email by its sequence ID "
            "(the seq_id returned by read_inbox). Read-only."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "seq_id": types.Schema(
                    type="INTEGER",
                    description="The IMAP sequence number of the email (from read_inbox).",
                ),
            },
            required=["seq_id"],
        ),
    ),
    types.FunctionDeclaration(
        name="search_email",
        description=(
            "Search recent inbox emails by keyword. Matches subject, sender, "
            "and body preview. Returns a short list of matching emails."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "query": types.Schema(
                    type="STRING",
                    description="The keyword or phrase to search for.",
                ),
                "limit": types.Schema(
                    type="INTEGER",
                    description="Max results to return (default 5).",
                ),
            },
            required=["query"],
        ),
    ),
    types.FunctionDeclaration(
        name="send_admin_email",
        description=(
            "Send an email (or a reply) via SMTP. Use after calling read_inbox "
            "to reply to an existing thread. For replies, pass the In-Reply-To "
            "header from the original email's read_email result."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "to": types.Schema(type="STRING", description="Recipient email address"),
                "subject": types.Schema(
                    type="STRING",
                    description="Email subject. For replies, keep the original subject or prepend 'Re:'.",
                ),
                "body": types.Schema(type="STRING", description="Plain-text email body"),
                "cc": types.Schema(
                    type="ARRAY",
                    items={"type": "STRING"},
                    description="Optional list of CC recipients.",
                ),
                "html_body": types.Schema(
                    type="STRING",
                    description="Optional HTML version of the email body.",
                ),
                "in_reply_to": types.Schema(
                    type="STRING",
                    description=(
                        "Optional Message-ID of the email being replied to "
                        "(from read_email's in_reply_to field)."
                    ),
                ),
            },
            required=["to", "subject", "body"],
        ),
    ),
    types.FunctionDeclaration(
        name="auto_reply",
        description=(
            "Scan unread inbox emails and return which ones Addy should "
            "auto-reply to, applying guard-rail rules (skips own mail, "
            "OTP/codes, no-reply addresses, bounces). For each eligible "
            "email, call send_admin_email to draft and send the reply."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "limit": types.Schema(
                    type="INTEGER",
                    description="How many unread emails to scan (default 5).",
                ),
            },
        ),
    ),
    # ── Google Workspace via Composio (admin only) ─────────────────────────
    types.FunctionDeclaration(
        name="list_tasks",
        description="List Adarsh's Google Tasks (open or completed).",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "status": types.Schema(
                    type="STRING",
                    description="'open' (default), 'completed', or 'all'.",
                ),
                "max_results": types.Schema(type="INTEGER", description="Max tasks to return (default 20)."),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="add_task",
        description="Add a new Google Task (admin only; requires verbal confirmation).",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "title": types.Schema(type="STRING", description="Task title"),
                "notes": types.Schema(type="STRING", description="Optional notes"),
                "due": types.Schema(type="STRING", description="Optional due date (ISO 8601)"),
                "confirm": types.Schema(
                    type="BOOLEAN",
                    description="Set to true ONLY after Adarsh has verbally confirmed adding the task.",
                ),
            },
            required=["title"],
        ),
    ),
    types.FunctionDeclaration(
        name="complete_task",
        description="Mark a Google Task as completed (admin only; requires verbal confirmation).",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "task_id": types.Schema(type="STRING", description="The task ID from list_tasks"),
                "confirm": types.Schema(
                    type="BOOLEAN",
                    description="Set to true ONLY after Adarsh has verbally confirmed.",
                ),
            },
            required=["task_id"],
        ),
    ),
    types.FunctionDeclaration(
        name="read_sheets",
        description="Read a range of cells from a Google Sheet (admin only).",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "spreadsheet_id": types.Schema(type="STRING", description="The spreadsheet ID"),
                "range_spec": types.Schema(
                    type="STRING",
                    description="Cell range, e.g. 'Sheet1!A1:F50' (default 'A1:Z100').",
                ),
            },
            required=["spreadsheet_id"],
        ),
    ),
    types.FunctionDeclaration(
        name="search_sheets",
        description="Search Adarsh's Google Sheets by keyword (admin only).",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "query": types.Schema(type="STRING", description="Search keyword"),
                "max_results": types.Schema(type="INTEGER", description="Max results (default 10)."),
            },
            required=["query"],
        ),
    ),
    types.FunctionDeclaration(
        name="read_doc",
        description="Read a Google Doc as plain text by document ID (admin only).",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "document_id": types.Schema(type="STRING", description="The document ID"),
            },
            required=["document_id"],
        ),
    ),
    types.FunctionDeclaration(
        name="search_docs",
        description="Search Adarsh's Google Docs by keyword (admin only).",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "query": types.Schema(type="STRING", description="Search keyword"),
                "max_results": types.Schema(type="INTEGER", description="Max results (default 10)."),
            },
            required=["query"],
        ),
    ),
    types.FunctionDeclaration(
        name="read_gmail",
        description="Fetch recent or query-matched emails from Adarsh's Gmail inbox (admin only).",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "max_results": types.Schema(type="INTEGER", description="Max emails (default 10)."),
                "query": types.Schema(type="STRING", description="Optional search query (e.g. 'from:sender name@domain')"),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="remember",
        description=(
            "Permanently store a fact the user explicitly asked to remember. "
            "Available to Addy, Nova, and Atlas (admin-gated). The fact is saved "
            "to the shared memory store and will be available to all personas in "
            "future sessions. Use when the user says 'remember this', 'keep in "
            "mind', 'save this for later', or similar."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "fact": types.Schema(
                    type="STRING",
                    description="The exact fact to remember, verbatim or lightly summarized.",
                ),
                "tags": types.Schema(
                    type="STRING",
                    description="Optional comma-separated tags for later retrieval (e.g. 'work,project-x').",
                ),
            },
            required=["fact"],
        ),
    ),
    types.FunctionDeclaration(
        name="recall",
        description=(
            "Retrieve previously stored facts. Use when the user asks about something "
            "they told you to remember, or when you need context that was saved in a "
            "prior session. Call with a keyword/tag to filter, or empty query for "
            "the most recent facts."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "query": types.Schema(
                    type="STRING",
                    description="Keyword or tag to search for. Leave empty to get the most recent facts.",
                ),
                "limit": types.Schema(
                    type="INTEGER",
                    description="Max facts to return (default 5).",
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="conversation_status",
        description=(
            "Check the stored conversation log for a session. Returns the transcript, "
            "LLM summary, and whether the summary email was sent to Adarsh. "
            "Call without session_id to see the 5 most recent logged conversations."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "session_id": types.Schema(
                    type="STRING",
                    description="The session ID to look up. Omit for the 5 most recent.",
                ),
            },
        ),
    ),
]
_HANDLER_MAP: dict[str, ToolHandler] = {
    "portfolio_search": handle_portfolio_search,
    "collect_lead_info": handle_collect_lead_info,
    "transfer_to_agent": handle_transfer_to_agent,
    "hermes_get_status": handle_hermes_get_status,
    "hermes_check_deployment": handle_hermes_check_deployment,
    "hermes_deploy_project": handle_hermes_deploy_project,
    "hermes_restart_service": handle_hermes_restart_service,
    "hermes_git_update": handle_hermes_git_update,
    "hermes_ask": handle_hermes_ask,
    "hermes_memory_search": handle_hermes_memory_search,
    "hermes_cron_list": handle_hermes_cron_list,
    "hermes_cron_run": handle_hermes_cron_run,
    "hermes_skill_list": handle_hermes_skill_list,
    "hermes_run_terminal": handle_hermes_run_terminal,
    "remember": handle_remember,
    "recall": handle_recall,
    "conversation_status": handle_conversation_status,
    "read_calendar_availability": handle_read_calendar_availability,
    "read_inbox": handle_read_inbox,
    "read_email": handle_read_email,
    "search_email": handle_search_email,
    "auto_reply": handle_auto_reply,
    "send_admin_email": handle_send_admin_email,
    # Google Workspace via Composio (admin only)
    "list_tasks": handle_list_tasks,
    "add_task": handle_add_task,
    "complete_task": handle_complete_task,
    "read_sheets": handle_read_sheets,
    "search_sheets": handle_search_sheets,
    "read_doc": handle_read_doc,
    "search_docs": handle_search_docs,
    "read_gmail": handle_read_gmail,
}

# Admin-only handler names — rejected if called in PUBLIC mode
_ADMIN_ONLY_TOOLS = {
    "hermes_get_status",
    "hermes_check_deployment",
    "hermes_deploy_project",
    "hermes_restart_service",
    "hermes_git_update",
    "hermes_ask",
    "hermes_memory_search",
    "hermes_cron_list",
    "hermes_cron_run",
    "hermes_skill_list",
    "hermes_run_terminal",
    "remember",
    "recall",
    "conversation_status",
    "read_calendar_availability",
    "read_inbox",
    "read_email",
    "search_email",
    "auto_reply",
    "send_admin_email",
    "list_tasks",
    "add_task",
    "complete_task",
    "read_sheets",
    "search_sheets",
    "read_doc",
    "search_docs",
    "read_gmail",
}


def get_live_tools(mode: AccessMode, character: str | None = None) -> list[types.Tool]:
    """
    Retrieve the Tool list with function declarations scoped to the given
    AccessMode AND (for ADMIN) the active character/persona.

    • PUBLIC  → public declarations only.
    • ADMIN + character=None → full admin union (legacy behaviour).
    • ADMIN + character → only that persona's scoped tools, so the LLM is
      never shown tools the active persona may not use (e.g. hermes_* is
      only ever visible to Atlas).
    """
    if mode != AccessMode.ADMIN:
        declarations = _PUBLIC_DECLARATIONS
        return [types.Tool(function_declarations=declarations)]

    if not character:
        declarations = _ADMIN_DECLARATIONS
        return [types.Tool(function_declarations=declarations)]

    from app.voice.permission_matrix import get_allowed_tools
    allowed = get_allowed_tools(mode, character)
    # Index every admin declaration by its function name
    by_name = {decl.name: decl for decl in _ADMIN_DECLARATIONS}
    scoped = [by_name[n] for n in allowed if n in by_name]
    return [types.Tool(function_declarations=scoped)]


async def execute_tool(
    name: str,
    arguments: dict[str, Any],
    mode: AccessMode = AccessMode.PUBLIC,
    character: str | None = None,
) -> dict[str, Any]:
    """Execute tool handler by function name, enforcing access control."""
    # Hard enforcement: admin-only tools cannot be called in PUBLIC sessions
    if name in _ADMIN_ONLY_TOOLS and mode != AccessMode.ADMIN:
        log.warning("Public session attempted to call admin-only tool", tool=name)
        return {
            "success": False,
            "error": f"Tool '{name}' is restricted to authenticated administrators.",
        }

    # Per-persona enforcement (ADMIN only): a persona may only call tools
    # within its own scope. Atlas is the broadest; Addy/Nova are scoped.
    if mode == AccessMode.ADMIN and character:
        from app.voice.permission_matrix import is_tool_allowed_for_character
        if not is_tool_allowed_for_character(character, name):
            log.warning(
                "Persona attempted to call a tool outside its scope",
                character=character, tool=name,
            )
            return {
                "success": False,
                "error": (
                    f"Tool '{name}' is not available to {character}. "
                    "That capability belongs to a different assistant — "
                    "ask Adarsh to switch to the right persona."
                ),
            }

    handler = _HANDLER_MAP.get(name)
    if not handler:
        return {"success": False, "error": f"Tool '{name}' is not registered."}

    try:
        return await handler(**arguments)
    except Exception as exc:
        log.error("Tool execution failed", name=name, error=str(exc))
        return {"success": False, "error": str(exc)}
