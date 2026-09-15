"""
Access permission matrix defining AccessMode (PUBLIC vs ADMIN),
allowed assistant characters, and registered tool lists.

Per-persona scoping
-------------------
In ADMIN mode the three personas are NOT interchangeable:
  • Addy  — portfolio twin + mail/calendar/tasks/docs/sheets/gmail + memory
  • Nova  — contact & leads specialist + mail/calendar + memory
  • Atlas — full Hermes control (deploy, restart, git, cron, terminal, ask)
             + everything Addy has
Only Atlas may call hermes_* tools.
"""

from __future__ import annotations

from enum import Enum


class AccessMode(Enum):
    PUBLIC = "PUBLIC"
    ADMIN = "ADMIN"


# Allowed characters mapping
_ALLOWED_CHARACTERS = {
    AccessMode.PUBLIC: ["addy", "nova"],
    AccessMode.ADMIN: ["addy", "nova", "atlas"],
}

# Per-persona tool scopes (ADMIN only — PUBLIC has a separate flat list)
_PERSONA_TOOL_SCOPES = {
    # Addy: portfolio twin, mail, calendar, Google Workspace, memory
    "addy": [
        "portfolio_search",
        "collect_lead_info",
        "transfer_to_agent",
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
        "remember",
        "recall",
        "conversation_status",
    ],
    # Nova: contact/leads specialist + mail/calendar + memory (no Hermes)
    "nova": [
        "portfolio_search",
        "collect_lead_info",
        "transfer_to_agent",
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
        "remember",
        "recall",
        "conversation_status",
    ],
    # Atlas: everything Addy has + FULL Hermes control
    "atlas": [
        "portfolio_search",
        "collect_lead_info",
        "transfer_to_agent",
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
        "remember",
        "recall",
        "conversation_status",
    ],
}

# Flat lists (used when no character scoping is requested, e.g. PUBLIC)
_ALLOWED_TOOLS = {
    AccessMode.PUBLIC: [
        "portfolio_search",
        "collect_lead_info",
        "transfer_to_agent",
    ],
    AccessMode.ADMIN: [
        # Union of all persona scopes (used by get_allowed_tools when character=None)
        *sorted(set(t for scope in _PERSONA_TOOL_SCOPES.values() for t in scope)),
    ],
}


def get_allowed_characters(mode: AccessMode) -> list[str]:
    """Retrieve list of characters accessible under specified mode."""
    return _ALLOWED_CHARACTERS.get(mode, _ALLOWED_CHARACTERS[AccessMode.PUBLIC])


def is_character_allowed(character: str, mode: AccessMode) -> bool:
    """Check if a character profile is accessible under specified mode."""
    return character.lower() in get_allowed_characters(mode)


def get_allowed_tools(mode: AccessMode, character: str | None = None) -> list[str]:
    """
    Retrieve tool names available to the given mode + character.

    If `character` is None, returns the flat mode-level list (union for ADMIN).
    If `character` is provided (admin mode), returns that persona's scoped list
    so the LLM only sees tools the active persona is allowed to use.
    """
    if character and mode == AccessMode.ADMIN:
        scope = _PERSONA_TOOL_SCOPES.get(character.lower())
        if scope:
            return scope
    return _ALLOWED_TOOLS.get(mode, _ALLOWED_TOOLS[AccessMode.PUBLIC])


def is_tool_allowed_for_character(character: str, tool_name: str) -> bool:
    """
    Check whether a specific tool is within a persona's scoped list.
    Used by execute_tool to enforce per-persona boundaries at call time.
    """
    if not character or character.lower() == "atlas":
        # Atlas has the broadest scope; allow anything in the admin union
        return True
    scope = _PERSONA_TOOL_SCOPES.get(character.lower())
    if not scope:
        return True  # unknown character — fall back to mode-level check
    return tool_name in scope
