"""
iCloud Reminders MCP Server (CalDAV-based)
--------------------------------------------
Works on Windows, Mac, or Linux — talks to iCloud directly over CalDAV,
no AppleScript or Mac required.

Runs as a remote HTTP server so the Claude iPhone app can connect to it
over the internet (not just local stdio).

Setup:
  1. Go to appleid.apple.com -> Sign-In and Security -> App-Specific Passwords
     -> generate one. This is NOT your normal Apple ID password.
  2. Set environment variables (see README) for your Apple ID email,
     the app-specific password, and a secret token you make up yourself
     (used to keep strangers from calling your server).
  3. pip install -r requirements.txt
  4. python server.py

Tools exposed:
  - list_reminder_lists()
  - get_pending_reminders(list_name)
  - add_reminder(list_name, title)
  - complete_reminder(list_name, title)
"""

import os
import secrets
import caldav
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

APPLE_ID = os.environ.get("APPLE_ID")
APP_SPECIFIC_PASSWORD = os.environ.get("APPLE_APP_PASSWORD")
PORT = int(os.environ.get("PORT", "8787"))
# Listen on localhost only: Caddy (same machine) is the one public entry
# point. Set BIND_HOST=0.0.0.0 only if the proxy runs on another host.
BIND_HOST = os.environ.get("BIND_HOST", "127.0.0.1")

# Required: a secret you make up yourself. Anyone with this key can read/
# write your reminders, so treat it like a password. Set it as an env var,
# never commit it to git.
API_KEY = os.environ.get("MCP_API_KEY")

if not APPLE_ID or not APP_SPECIFIC_PASSWORD:
    raise RuntimeError(
        "Set APPLE_ID and APPLE_APP_PASSWORD environment variables before running. "
        "See README.md for how to generate an app-specific password."
    )

if not API_KEY:
    raise RuntimeError(
        "Set MCP_API_KEY to a secret string of your choosing before running. "
        "This server is reachable from the public internet, so it must require "
        "a key. Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
    )

CALDAV_URL = "https://caldav.icloud.com"

# host="0.0.0.0" here is NOT the listen address (uvicorn.run below decides
# that). It keeps FastMCP from enabling its localhost-only Host-header check,
# which would reject requests Caddy forwards for the sslip.io hostname.
mcp = FastMCP("icloud-reminders", host="0.0.0.0", port=PORT)


def get_client():
    return caldav.DAVClient(
        url=CALDAV_URL,
        username=APPLE_ID,
        password=APP_SPECIFIC_PASSWORD,
    )


def get_calendars():
    """Return only Reminders lists (collections that hold VTODOs).

    iCloud returns event calendars (Home, Work...) and Reminders lists from
    the same CalDAV endpoint; event-only calendars are skipped here.
    """
    client = get_client()
    principal = client.principal()
    lists = []
    for cal in principal.calendars():
        try:
            components = cal.get_supported_components()
        except Exception:
            components = None  # unknown -> keep it rather than hide a list
        if components is None or "VTODO" in components:
            lists.append(cal)
    return lists


def find_list(list_name: str):
    for cal in get_calendars():
        if cal.name and cal.name.strip().lower() == list_name.strip().lower():
            return cal
    return None


@mcp.tool()
def list_reminder_lists() -> str:
    """Return the names of all Reminders lists in this iCloud account, one per line."""
    cals = get_calendars()
    names = [c.name for c in cals if c.name]
    if not names:
        return "No reminder lists found."
    return "\n".join(names)


@mcp.tool()
def get_pending_reminders(list_name: str) -> str:
    """Get all incomplete reminders (VTODOs) in the given list."""
    cal = find_list(list_name)
    if cal is None:
        return f'No list named "{list_name}" found. Use list_reminder_lists() to see options.'

    todos = cal.todos()
    pending = []
    for todo in todos:
        comp = todo.icalendar_component
        status = comp.get("status", "NEEDS-ACTION")
        if str(status).upper() != "COMPLETED":
            pending.append(str(comp.get("summary", "(untitled)")))

    if not pending:
        return f'The "{list_name}" list has no pending items.'
    return "\n".join(pending)


@mcp.tool()
def add_reminder(list_name: str, title: str) -> str:
    """Add a new reminder with the given title to the given list."""
    cal = find_list(list_name)
    if cal is None:
        return (
            f'No list named "{list_name}" found. '
            f"Create it in the Reminders app first, then try again "
            f"(CalDAV can't create new top-level lists reliably on iCloud)."
        )
    cal.save_todo(summary=title)
    return f'Added "{title}" to "{list_name}".'


@mcp.tool()
def complete_reminder(list_name: str, title: str) -> str:
    """Mark the reminder with the given title as completed in the given list."""
    cal = find_list(list_name)
    if cal is None:
        return f'No list named "{list_name}" found.'

    todos = cal.todos()
    for todo in todos:
        comp = todo.icalendar_component
        summary = str(comp.get("summary", ""))
        status = str(comp.get("status", "NEEDS-ACTION")).upper()
        if summary.strip().lower() == title.strip().lower() and status != "COMPLETED":
            todo.complete()
            return f'Marked "{title}" as done in "{list_name}".'

    return f'No pending reminder titled "{title}" found in "{list_name}".'


class ApiKeyMiddleware(BaseHTTPMiddleware):
    """
    Requires a valid API key on every request, since this server is reachable
    from the public internet. Caddy takes the key from the URL path
    (https://HOST/<MCP_API_KEY>/mcp) and forwards it as the 'x-api-key'
    header — see Caddyfile.
    """

    async def dispatch(self, request: Request, call_next):
        provided = request.headers.get("x-api-key", "")
        # Compare as bytes: compare_digest raises TypeError (-> 500) on
        # non-ASCII str input, so a junk header must still get a clean 401.
        if not secrets.compare_digest(provided.encode(), API_KEY.encode()):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


# Wrap the MCP app with the auth middleware before serving it.
app = mcp.streamable_http_app()
app.add_middleware(ApiKeyMiddleware)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=BIND_HOST, port=PORT)
