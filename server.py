"""
iCloud Reminders MCP Server (CloudKit via pyicloud)
---------------------------------------------------
Lets Claude read and manage your *current* Apple Reminders (the ones in the
Reminders app since iOS 13) from any Claude client, including the iPhone app.

Why not CalDAV: once an account's Reminders are "upgraded" (iOS 13+, i.e.
practically every account today), Apple stores them in CloudKit and the
CalDAV endpoint only shows an empty legacy list named "Reminders ⚠️".
pyicloud talks to the same CloudKit service icloud.com uses.

Auth model:
  - Log in ONCE with your Apple ID password + a 2FA code using login.py.
    The password is never stored: only the trusted iCloud session (cookies)
    in ICLOUD_SESSION_DIR, which this server reuses.
  - Apple expires trusted sessions after weeks/months. When that happens
    the tools say so and you re-run login.py.

Tools exposed:
  - list_reminder_lists()
  - get_pending_reminders(list_name)
  - get_due_reminders(days_ahead)
  - add_reminder(list_name, title, notes, due)
  - complete_reminder(list_name, title)
"""

import os

# No desktop keyring on a server: make pyicloud's password lookup return None
# instead of raising. Must be set before pyicloud imports keyring.
os.environ.setdefault("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")

import secrets
import threading
import time as _time
import unicodedata
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from mcp.server.fastmcp import FastMCP
from pyicloud import PyiCloudService
from pyicloud.exceptions import PyiCloudException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

APPLE_ID = os.environ.get("APPLE_ID", "").strip().lower()
SESSION_DIR = os.environ.get("ICLOUD_SESSION_DIR", os.path.expanduser("~/.reminders-mcp"))
TZ = ZoneInfo(os.environ.get("REMINDERS_TZ", "America/Puerto_Rico"))
PORT = int(os.environ.get("PORT", "8787"))
# Listen on localhost only: the reverse proxy (same machine) is the one public
# entry point. Set BIND_HOST=0.0.0.0 only if the proxy runs on another host.
BIND_HOST = os.environ.get("BIND_HOST", "127.0.0.1")

# Required: a secret you make up yourself. Anyone with this key can read/
# write your reminders, so treat it like a password.
API_KEY = os.environ.get("MCP_API_KEY")

if not APPLE_ID:
    raise RuntimeError("Set APPLE_ID (your Apple ID email) before running.")

if not API_KEY:
    raise RuntimeError(
        "Set MCP_API_KEY to a secret string of your choosing before running. "
        "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
    )

RELOGIN_HINT = (
    "The iCloud session is missing or expired. Ask the owner to log in again "
    "on the server (login.py / reminders-icloud-login) with their Apple ID "
    "password and a 2FA code."
)

# host="0.0.0.0" here is NOT the listen address (uvicorn.run below decides
# that). It keeps FastMCP from enabling its localhost-only Host-header check,
# which would reject requests the proxy forwards for the public hostname.
mcp = FastMCP("icloud-reminders", host="0.0.0.0", port=PORT)

# pyicloud sessions are not thread-safe and one process must own the cookie
# directory, so every iCloud call goes through this lock.
_lock = threading.Lock()
_api: PyiCloudService | None = None

# Discovering lists makes Apple replay the whole Reminders change feed
# (~15 s on a real account), while reading one list is ~0.5 s. Lists rarely
# change, so cache them; a lookup miss forces a fresh discovery.
LISTS_TTL_S = 6 * 3600
_lists_cache: tuple[float, list] | None = None


class SessionExpired(Exception):
    pass


def _open_session() -> PyiCloudService:
    """Reuse the trusted session saved by login.py (no password needed)."""
    try:
        api = PyiCloudService(
            APPLE_ID,
            None,
            cookie_directory=SESSION_DIR,
            refresh_interval=None,  # no background Find My polling
        )
    except PyiCloudException as e:
        raise SessionExpired(str(e)) from e
    if api.requires_2fa or api.requires_2sa or not api.is_trusted_session:
        raise SessionExpired("session not trusted")
    return api


def _reminders():
    global _api
    if _api is None:
        _api = _open_session()
    return _api.reminders


def _get_lists(svc, force: bool = False) -> list:
    global _lists_cache
    if force or _lists_cache is None or _time.time() - _lists_cache[0] > LISTS_TTL_S:
        fresh = [l for l in svc.lists() if not l.deleted and not l.is_group]
        _lists_cache = (_time.time(), fresh)
    return _lists_cache[1]


def _with_icloud(fn):
    """Run fn(reminders_service); on an auth/API failure reopen once."""
    global _api, _lists_cache
    with _lock:
        for attempt in (1, 2):
            try:
                return fn(_reminders())
            except SessionExpired:
                _api = None
                return RELOGIN_HINT
            except PyiCloudException as e:
                _api = None
                _lists_cache = None
                if attempt == 2:
                    return f"iCloud error ({type(e).__name__}): {str(e)[:200]}"


def _norm(s: str) -> str:
    """Case-, space- and accent-insensitive key ("Súper" == "super")."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.casefold().split())


def _match_list(lists: list, list_name: str):
    """Exact (case/space/accent-insensitive) match first, then a unique partial one."""
    want = _norm(list_name)
    exact = [l for l in lists if _norm(l.title) == want]
    if exact:
        return exact[0]
    partial = [l for l in lists if want and want in _norm(l.title)]
    return partial[0] if len(partial) == 1 else None


def _find_list(svc, list_name: str):
    lists = _get_lists(svc)
    found = _match_list(lists, list_name)
    if found is None:  # maybe a new/renamed list: rediscover once
        lists = _get_lists(svc, force=True)
        found = _match_list(lists, list_name)
    return found, lists


def _no_list(list_name: str, lists) -> str:
    names = ", ".join(l.title for l in lists) or "(none)"
    return f'No list named "{list_name}". Available lists: {names}'


def _fmt_due(r) -> str:
    if not r.due_date:
        return ""
    d = r.due_date
    if d.tzinfo is not None:
        d = d.astimezone(TZ)
    return f" (due {d:%Y-%m-%d})" if r.all_day else f" (due {d:%Y-%m-%d %H:%M})"


def _fmt(r, with_list: str = "") -> str:
    line = f"- {r.title}{_fmt_due(r)}"
    if r.flagged:
        line += " [flagged]"
    if with_list:
        line += f" — {with_list}"
    if r.desc:
        line += f"\n    notes: {r.desc.strip()[:200]}"
    return line


def _pending(svc, lst):
    res = svc.list_reminders(lst, include_completed=False, download_assets=False)
    return [r for r in res.reminders if not r.completed and not r.deleted]


def _parse_due(due: str):
    """'' -> None; 'YYYY-MM-DD' -> all-day; 'YYYY-MM-DD HH:MM' -> local time."""
    due = (due or "").strip()
    if not due:
        return None, False
    try:
        d = date.fromisoformat(due)
        return datetime.combine(d, time(9, 0), tzinfo=TZ), True
    except ValueError:
        pass
    dt = datetime.fromisoformat(due.replace(" ", "T"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt, False


@mcp.tool()
def list_reminder_lists() -> str:
    """Return the names of all Reminders lists, with how many pending items each has."""

    def run(svc):
        lists = _get_lists(svc)
        if not lists:
            return "No reminder lists found."
        return "\n".join(f"{l.title} ({len(_pending(svc, l))} pending)" for l in lists)

    return _with_icloud(run)


@mcp.tool()
def get_pending_reminders(list_name: str) -> str:
    """Get all incomplete reminders in the given list, with due dates and notes."""

    def run(svc):
        lst, lists = _find_list(svc, list_name)
        if lst is None:
            return _no_list(list_name, lists)
        items = _pending(svc, lst)
        if not items:
            return f'The "{lst.title}" list has no pending items.'
        return "\n".join(_fmt(r) for r in items)

    return _with_icloud(run)


@mcp.tool()
def get_due_reminders(days_ahead: int = 0) -> str:
    """Pending reminders across ALL lists that are overdue or due within
    `days_ahead` days (0 = today). Use for "what do I have to do today/this week"."""

    def run(svc):
        days = max(0, min(int(days_ahead), 60))
        end = datetime.combine(datetime.now(TZ).date() + timedelta(days=days), time.max, tzinfo=TZ)
        rows = []
        for lst in _get_lists(svc):
            for r in _pending(svc, lst):
                if r.due_date:
                    d = r.due_date if r.due_date.tzinfo else r.due_date.replace(tzinfo=TZ)
                    if d <= end:
                        rows.append((d, _fmt(r, lst.title)))
        if not rows:
            return "Nothing overdue or due in that window."
        rows.sort(key=lambda x: x[0])
        return "\n".join(line for _, line in rows)

    return _with_icloud(run)


@mcp.tool()
def add_reminder(list_name: str, title: str, notes: str = "", due: str = "") -> str:
    """Add a reminder to an existing list. `due` is optional: 'YYYY-MM-DD' for a
    day, or 'YYYY-MM-DD HH:MM' for a time (local time of the owner)."""
    try:
        due_dt, all_day = _parse_due(due)
    except ValueError:
        return f'Could not read due date "{due}". Use YYYY-MM-DD or YYYY-MM-DD HH:MM.'

    def run(svc):
        lst, lists = _find_list(svc, list_name)
        if lst is None:
            return _no_list(list_name, lists) + " (create the list in the Reminders app first)."
        svc.create(
            list_id=lst,
            title=title.strip(),
            desc=notes.strip(),
            due_date=due_dt,
            all_day=all_day,
        )
        when = f" for {due}" if due_dt else ""
        return f'Added "{title.strip()}" to "{lst.title}"{when}.'

    return _with_icloud(run)


@mcp.tool()
def complete_reminder(list_name: str, title: str) -> str:
    """Mark the pending reminder with the given title as completed in the given list."""

    def run(svc):
        lst, lists = _find_list(svc, list_name)
        if lst is None:
            return _no_list(list_name, lists)
        want = _norm(title)
        items = _pending(svc, lst)
        matches = [r for r in items if _norm(r.title) == want]
        if not matches:
            matches = [r for r in items if want and want in _norm(r.title)]
        if not matches:
            return f'No pending reminder titled "{title}" in "{lst.title}".'
        if len(matches) > 1:
            names = "; ".join(r.title for r in matches)
            return f'Several pending reminders match "{title}": {names}. Use the exact title.'
        r = matches[0]
        r.completed = True
        svc.update(r)
        return f'Marked "{r.title}" as done in "{lst.title}".'

    return _with_icloud(run)


class ApiKeyMiddleware(BaseHTTPMiddleware):
    """
    Requires a valid API key on every request, since this server is reachable
    from the public internet. The reverse proxy takes the key from the URL path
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


def _warm_up():
    """Fill the list cache at startup so the first real request is fast."""
    _with_icloud(lambda svc: _get_lists(svc, force=True))


# Wrap the MCP app with the auth middleware before serving it.
app = mcp.streamable_http_app()
app.add_middleware(ApiKeyMiddleware)


if __name__ == "__main__":
    import uvicorn

    threading.Thread(target=_warm_up, daemon=True).start()
    uvicorn.run(app, host=BIND_HOST, port=PORT)
