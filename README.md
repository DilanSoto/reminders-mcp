# iCloud Reminders MCP Server

Lets Claude read and manage your **current** Apple Reminders through a custom
MCP connector — ask Claude "what's on my groceries list", "add milk for
tomorrow 3pm" or "what do I have to do today?" from any Claude client,
including the iPhone app. No Mac required.

## Why not CalDAV (the earlier version of this repo)

Since iOS 13, Apple stores "upgraded" Reminders — i.e. every modern account —
in **CloudKit**. The CalDAV endpoint (`caldav.icloud.com`) then only shows an
empty legacy list called `Reminders ⚠️` with a note saying the reminders were
upgraded ([Apple HT210220](https://support.apple.com/HT210220)). Anything a
CalDAV client writes goes to that legacy list and never appears in the
Reminders app.

This server uses [pyicloud](https://github.com/timlaing/pyicloud), which talks
to the same CloudKit service as icloud.com. That is **not an official Apple
API**: Apple can change it and break things until pyicloud catches up.

## How auth works

- **iCloud:** you log in **once** with your normal Apple ID password and a 2FA
  code (`login.py`). The password is used for that login only and never
  stored. pyicloud saves a *trusted session* (cookies) in `ICLOUD_SESSION_DIR`
  and the server reuses it. Apple expires trusted sessions after weeks or
  months; then the tools answer "session expired" and you run `login.py`
  again. Treat that directory as your iCloud account: it grants access to
  everything in it, not just Reminders. You can revoke it from
  appleid.apple.com → Devices.
- **Claude → server:** the reverse proxy only forwards requests whose path
  starts with your `MCP_API_KEY` and adds it as the `x-api-key` header; the
  server rejects anything else with 401. The connector URL itself is the
  secret.

## Architecture

```
Claude (iPhone/desktop/web)
        |  HTTPS  https://HOST/<MCP_API_KEY>/mcp
        v
Anthropic's cloud
        |
        v
Reverse proxy (Caddy or nginx, Let's Encrypt)  -- adds x-api-key
        |  127.0.0.1:8787
        v
server.py (FastMCP + pyicloud)  -- trusted session in ICLOUD_SESSION_DIR
        |  CloudKit (HTTPS)
        v
iCloud Reminders
```

Custom connectors are called from Anthropic's cloud, so the server must be
publicly reachable over HTTPS (any small Linux VPS works).

## Tools

| Tool | What it does |
|---|---|
| `list_reminder_lists()` | Your lists, with the number of pending items each |
| `get_pending_reminders(list_name)` | Pending items of one list, with due dates and notes |
| `get_due_reminders(days_ahead=0)` | Overdue + due within N days, across all lists |
| `add_reminder(list_name, title, notes="", due="")` | Adds to an existing list; `due` is `YYYY-MM-DD` or `YYYY-MM-DD HH:MM` (owner's local time) |
| `complete_reminder(list_name, title)` | Marks a pending item done |

List and title lookups ignore case, extra spaces and accents (`super` finds
`Súper`), and accept a unique partial match.

## Setup (Ubuntu VPS)

```bash
sudo useradd --system --home /opt/reminders-mcp --shell /usr/sbin/nologin reminders
sudo git clone https://github.com/YOUR_USERNAME/reminders-mcp.git /opt/reminders-mcp
cd /opt/reminders-mcp
sudo python3 -m venv venv && sudo ./venv/bin/pip install -r requirements.txt
```

Create `/opt/reminders-mcp/.env` (`chmod 600`, owned by `reminders`):

```
APPLE_ID=you@example.com
ICLOUD_SESSION_DIR=/var/lib/reminders-mcp
REMINDERS_TZ=America/New_York
MCP_API_KEY=<python3 -c "import secrets; print(secrets.token_urlsafe(32))">
PORT=8787
BIND_HOST=127.0.0.1
```

Install the service (it creates `/var/lib/reminders-mcp`, mode 700):

```bash
sudo chown -R reminders:reminders /opt/reminders-mcp
sudo cp reminders-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload
```

Log in to iCloud (password + 2FA code; stop the service first, since only
one process may own the session directory):

```bash
sudo systemctl stop reminders-mcp
sudo install -d -o reminders -g reminders -m 700 /var/lib/reminders-mcp
sudo -u reminders bash -c 'set -a; . /opt/reminders-mcp/.env; set +a; \
  export HOME=/var/lib/reminders-mcp; cd /opt/reminders-mcp && ./venv/bin/python login.py'
sudo systemctl enable --now reminders-mcp
```

Reverse proxy: see `Caddyfile` (Caddy + sslip.io, no domain needed). With
nginx, the equivalent is a `location /<MCP_API_KEY>/` block that
`proxy_pass`es to `http://127.0.0.1:8787/`, sets
`proxy_set_header x-api-key "<MCP_API_KEY>"`, `proxy_buffering off`, and
returns 404 for everything else — then `certbot --nginx`. Turn the access log
off for that host: the URL contains the key.

Finally, on claude.ai: **Customize → Connectors → Add custom connector** with
URL `https://HOST/<MCP_API_KEY>/mcp`. It then works in every Claude client
signed in to that account.

Check the session at any time (with the service stopped):
`python login.py --check` → `SESSION_OK` / `SESSION_EXPIRED`.

## Notes

- Discovering lists makes Apple replay the whole Reminders change feed
  (~15 s on a real account), so the server caches the list set for 6 h and
  refreshes it when you name a list it doesn't know. Reading a list is ~0.5 s.
- Accounts protected by a physical security key, or still on legacy two-step
  verification (2SA), aren't supported by `login.py`.
- `add_reminder` needs the list to exist; create new lists in the Reminders app.
