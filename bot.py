import os
import io
import html
import shlex
import base64
import asyncio
import threading
import posixpath
import cloudscraper
import paramiko
from flask import Flask
from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, ForceReply
from pyrogram.errors import FloodWait

def _require_env(names, environ=None):
    """Stop with a readable message when a mandatory setting is missing."""
    environ = os.environ if environ is None else environ
    missing = [n for n in names if not (environ.get(n) or "").strip()]
    if missing:
        raise SystemExit("Missing required environment variable(s): " + ", ".join(missing))

_require_env(("BOT_TOKEN", "API_ID", "API_HASH"))
BOT_TOKEN = os.environ.get("BOT_TOKEN")
try:
    API_ID = int(os.environ.get("API_ID"))
except ValueError:
    raise SystemExit("API_ID must be a number (the api_id from my.telegram.org)")
API_HASH = os.environ.get("API_HASH")
# No trailing slash, so f"{QB_URL}/api/..." never produces "//api/...".
QB_URL = os.environ.get("QB_URL", "http://localhost:8080").strip().rstrip("/")
QB_USERNAME = os.environ.get("QB_USERNAME")
QB_PASSWORD = os.environ.get("QB_PASSWORD")
def _parse_allowed_users(raw):
    """Parse a comma-separated list of Telegram user ids, tolerating spaces."""
    users = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            users.append(int(part))
        except ValueError:
            raise SystemExit(f"ALLOWED_USERS must be comma-separated numeric Telegram user ids (bad entry: {part!r})")
    return users

ALLOWED_USERS = _parse_allowed_users(os.environ.get("ALLOWED_USERS", ""))
if not ALLOWED_USERS:
    # Fail closed: without an allowlist every Telegram user could add torrents
    # and rename files on the media server.
    raise SystemExit("ALLOWED_USERS is required: set it to a comma-separated list of Telegram user ids")

# Optional Cloudflare Access service token for the WebUI. Never send its secret
# in cleartext: an HTTPS redirect would come too late to protect the first request.
CF_ACCESS_CLIENT_ID = os.environ.get("CF_ACCESS_CLIENT_ID")
CF_ACCESS_CLIENT_SECRET = os.environ.get("CF_ACCESS_CLIENT_SECRET")
if CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET and not QB_URL.lower().startswith("https://"):
    raise SystemExit("QB_URL must use https:// when CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET are set")

# --- SSH (for renaming sorted media files on the home server) ---------------
SSH_HOST = os.environ.get("SSH_HOST", "ssh.aswincloud.com")
try:
    SSH_PORT = int(os.environ.get("SSH_PORT", "").strip() or "22")
except ValueError:
    raise SystemExit("SSH_PORT must be a number")
SSH_USER = os.environ.get("SSH_USER", "aswin")
SSH_KEY = os.environ.get("SSH_KEY", "")          # private key contents (PEM/OpenSSH)
# Token->path queue file on the server (written by the qBittorrent sort hook),
# in the SSH user's home so the bot can read it over SSH.
RENAME_QUEUE = os.environ.get("RENAME_QUEUE", "/home/aswin/Movies/.rename_queue.tsv")
# Optional but strongly recommended: the server's public host key, as printed by
# `ssh-keyscan` or found in known_hosts ("ssh-ed25519 AAAA...", with or without
# a leading hostname). When set, the bot refuses to talk to any other server.
SSH_HOST_KEY = os.environ.get("SSH_HOST_KEY", "").strip()
# Optional: colon-separated list of directories on the server (like $PATH).
# When set, only files inside one of them can be renamed.
RENAME_ROOTS = [posixpath.normpath(p) for p in os.environ.get("RENAME_ROOTS", "").split(":") if p.strip()]
if any(not p.startswith("/") for p in RENAME_ROOTS):
    raise SystemExit("RENAME_ROOTS must be a colon-separated list of absolute paths")

# Seconds to wait for output from a command run over SSH before giving up.
SSH_CMD_TIMEOUT = 30

# Telegram bots can receive files up to 2 GB; real .torrent files are tiny.
MAX_TORRENT_BYTES = 10 * 1024 * 1024
# Longest file name most Linux filesystems accept, in bytes.
MAX_NAME_BYTES = 255

def _parse_host_key(line):
    """Parse a known_hosts-style line into a paramiko key. Returns None if invalid."""
    parts = line.split()
    for i, part in enumerate(parts[:-1]):
        if part.startswith(("ssh-", "ecdsa-", "sk-")):
            try:
                return paramiko.PKey.from_type_string(part, base64.b64decode(parts[i + 1], validate=True))
            except Exception:
                return None
    return None

_ssh_host_key = _parse_host_key(SSH_HOST_KEY) if SSH_HOST_KEY else None
if SSH_HOST_KEY and _ssh_host_key is None:
    raise SystemExit("SSH_HOST_KEY is set but could not be parsed; expected e.g. 'ssh-ed25519 AAAA...'")
if SSH_KEY and _ssh_host_key is None:
    print("WARNING: SSH_HOST_KEY is not set; the SSH server's identity cannot be verified "
          "on the first connection. Set it to the server's public host key (see README).")

class _TrustFirstKeyPolicy(paramiko.MissingHostKeyPolicy):
    """Fallback when SSH_HOST_KEY is not configured: trust on first use.

    The first key the server presents is remembered for the life of the
    process and every later connection must present the same one. This is
    weaker than SSH_HOST_KEY (the first connection is taken on faith, and the
    memory is lost on restart), so the key is logged for the owner to check
    and pin.
    """
    def missing_host_key(self, client, hostname, key):
        global _ssh_host_key
        with _ssh_trust_lock:
            if _ssh_host_key is None:
                _ssh_host_key = key
                print("SSH host key accepted on first connection (not verified). Check it matches "
                      f"the server, then set SSH_HOST_KEY to: {key.get_name()} {key.get_base64()}")
                return
            if _ssh_host_key == key:
                return
            expected = _ssh_host_key
        # Another connection pinned a different key in the meantime.
        raise paramiko.BadHostKeyException(hostname, key, expected)

_ssh_trust_lock = threading.Lock()

def _ssh_client():
    """Build an SSH client that only trusts the known host key, if there is one."""
    cli = paramiko.SSHClient()
    known = _ssh_host_key
    if known is not None:
        # Same name paramiko looks up on connect: "host" or "[host]:port".
        name = SSH_HOST if SSH_PORT == 22 else f"[{SSH_HOST}]:{SSH_PORT}"
        cli.get_host_keys().add(name, known.get_name(), known)
        cli.set_missing_host_key_policy(paramiko.RejectPolicy())
    else:
        cli.set_missing_host_key_policy(_TrustFirstKeyPolicy())
    return cli

def _normalise_private_key(text):
    """Undo what env-var editors commonly do to a multi-line private key.

    Some dashboards store the key on one line with literal "\\n" between the
    lines, or strip the final newline; both make an otherwise valid key
    unreadable.
    """
    text = text.strip()
    if "\n" not in text and "\\n" in text:
        text = text.replace("\\r", "").replace("\\n", "\n")
    return text.replace("\r\n", "\n") + "\n" if text else ""

def _load_private_key(text):
    """Parse SSH_KEY (Ed25519, RSA or ECDSA). Returns None when it is unusable."""
    text = _normalise_private_key(text)
    for loader in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
        try:
            return loader.from_private_key(io.StringIO(text))
        except Exception:
            continue
    return None

def _ssh_run(cmd):
    """Run a command over SSH as SSH_USER, return (rc, stdout, stderr)."""
    if not SSH_KEY.strip():
        return (1, "", "SSH_KEY not configured")
    key = _load_private_key(SSH_KEY)
    if key is None:
        return (1, "", "could not parse SSH_KEY")
    cli = _ssh_client()
    try:
        cli.connect(SSH_HOST, port=SSH_PORT, username=SSH_USER, pkey=key, timeout=20,
                    banner_timeout=20, auth_timeout=20,
                    allow_agent=False, look_for_keys=False)
        _in, _out, _err = cli.exec_command(cmd, timeout=SSH_CMD_TIMEOUT)
        # Read before asking for the exit status: reads honour the timeout,
        # while recv_exit_status() alone would wait forever on a stuck command.
        out = _out.read().decode(errors="replace")
        err = _err.read().decode(errors="replace")
        rc = _out.channel.recv_exit_status()
        return (rc, out, err)
    except Exception as e:
        return (1, "", f"ssh error: {e or type(e).__name__}")
    finally:
        try: cli.close()
        except Exception: pass

class ServerUnavailable(Exception):
    """The media server could not be asked (SSH not configured or failing)."""

def _safe_token(token):
    """Keep only the characters a rename token may contain (ASCII letters and digits)."""
    return "".join(c for c in token if c.isascii() and c.isalnum())

def _lookup_path(token):
    """Resolve a short token to its real file path via the server queue file.

    Returns None when the token is unknown; raises ServerUnavailable when the
    server could not be asked at all, so the two are not confused.
    """
    safe = _safe_token(token)
    if not safe:
        return None
    # The last line for a token wins: _do_rename appends the file's new path
    # after a rename, so the same button keeps working afterwards.
    rc, out, err = _ssh_run(
        f"awk -F'\\t' '$1==\"{safe}\"{{p=$2}} END{{if(p!=\"\")print p}}' "
        f"{shlex.quote(RENAME_QUEUE)} 2>/dev/null"
    )
    p = out.strip()
    # The command silences its own stderr, so any error text here comes from
    # the SSH layer (no key, connection refused, host key mismatch, timeout).
    if not p and rc != 0 and err.strip():
        raise ServerUnavailable(err.strip()[:150])
    return p or None

def _build_new_name(old_path, requested):
    """Turn the name a user typed into a safe file name next to old_path.

    The original extension is always kept. Returns (new_name, None) on success
    or (None, reason) when the request cannot be used.
    """
    # Path separators would move the file; control characters (newlines, NUL,
    # ...) make names that break shell tools and media scanners.
    name = "".join(c for c in requested if c not in "/\\" and c.isprintable()).strip()
    if not name or name in (".", ".."):
        return (None, "empty name")
    _, ext = posixpath.splitext(old_path)
    # Always keep the real extension. Only treat what the user typed as an
    # extension when it IS the original one; titles such as "Dr. Strangelove
    # (1964)" or "Movie 2.0" contain dots that are not extensions.
    if ext and name.lower().endswith(ext.lower()):
        name = name[:len(name) - len(ext)].rstrip()
        if not name:
            return (None, "empty name")
    name += ext
    if len(name.encode("utf-8")) > MAX_NAME_BYTES:
        return (None, "name too long")
    return (name, None)

def _path_allowed(path):
    """True when path may be renamed under the RENAME_ROOTS setting (if any)."""
    if not RENAME_ROOTS:
        return True
    # No symlink resolution is possible from here; refusing ".." keeps the
    # comparison below honest for plain paths.
    if not path.startswith("/") or ".." in path.split("/"):
        return False
    norm = posixpath.normpath(path)
    return any(norm.startswith(root.rstrip("/") + "/") for root in RENAME_ROOTS)

def _do_rename(old_path, new_base, token=None):
    """Rename old_path's basename to new_base (extension preserved). Returns (ok, msg).

    When the token the path was looked up with is given, the new path is
    recorded under it in the queue file, so the file can be renamed again
    from the same button (to fix a typo, say).
    """
    old_path = old_path.strip()
    if not old_path or "\n" in old_path or "\x00" in old_path:
        return (False, "bad source path")
    if not _path_allowed(old_path):
        return (False, "that file is outside the folders this bot may rename in")
    new_base, problem = _build_new_name(old_path, new_base)
    if problem:
        return (False, problem)
    d = posixpath.dirname(old_path)
    new_path = posixpath.join(d, new_base)
    if new_path == old_path:
        return (True, new_base)
    # "--" stops a path that starts with "-" from being read as an option.
    q = shlex.quote
    # "mv -n" exits 0 without moving anything when the target appeared in the
    # meantime, so only report success once the old path is really gone.
    cmd = (f"test -e {q(old_path)} && ! test -e {q(new_path)} "
           f"&& mv -n -- {q(old_path)} {q(new_path)} && ! test -e {q(old_path)} && echo OK")
    safe = _safe_token(token or "")
    if safe and "\t" not in new_path:
        # Best effort: the rename itself has already succeeded by this point.
        cmd += f" && printf '%s\\t%s\\n' {safe} {q(new_path)} >> {q(RENAME_QUEUE)} 2>/dev/null"
    rc, out, err = _ssh_run(cmd)
    if "OK" in out:
        return (True, new_base)
    if rc == 1 and not out and not err.strip():
        return (False, "source missing or target already exists")
    return (False, (err or out or "rename failed").strip()[:200])

# Plain text by default: Pyrogram would otherwise read Markdown/HTML out of
# torrent names, file names and error text ("__", "**", "<...>") and silently
# drop those characters. Messages that want formatting opt in explicitly.
app = Client("torrent_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN,
             parse_mode=ParseMode.DISABLED,
             # Wait out Telegram rate limits of up to a minute and retry,
             # instead of failing the handler (the default gives up after 10 s).
             sleep_threshold=60)
server = Flask(__name__)

# Cached session
_qb_session = None
_qb_lock = threading.Lock()

def _is_qb_version(r):
    """True when r is a real qBittorrent /app/version reply (e.g. "v5.0.2").

    A 200 alone is not proof of a working session: a proxy or login page in
    front of the WebUI (Cloudflare Access, a captive portal) also answers 200.
    """
    if r is None or r.status_code != 200:
        return False
    body = (r.text or "").strip()
    return 0 < len(body) <= 32 and body.lstrip("v")[:1].isdigit() and "<" not in body

def _qb_add_ok(r):
    """True when qBittorrent accepted a torrents/add request.

    Older WebUI versions answer 200 with the body "Fails." when nothing was
    added (invalid link, duplicate torrent), so the status code is not enough.
    Version 5.2 and later answer 202 for a web address, which they download in
    the background.
    """
    if r is None or r.status_code not in (200, 202):
        return False
    return (r.text or "").strip().lower() != "fails."

def _qb_failure_text(r):
    """Short, chat-safe explanation of a failed qBittorrent request."""
    if r is None:
        return "could not reach or log in to qBittorrent"
    body = (r.text or "").strip()
    if body.lower() == "fails.":
        return "qBittorrent rejected it (invalid or already added)"
    if not body or "<" in body:
        return f"HTTP {r.status_code}"
    return f"HTTP {r.status_code}: {body[:200]}"

def get_qb_session():
    with _qb_lock:
        return _get_qb_session_locked()

def _get_qb_session_locked():
    global _qb_session
    if _qb_session:
        # Test if still valid
        try:
            if _is_qb_version(_qb_session.get(f"{QB_URL}/api/v2/app/version", timeout=10)):
                return _qb_session
        except Exception:
            pass
        _qb_session = None

    session = cloudscraper.create_scraper()
    # Cloudflare Access service token: lets this bot through the Access login in
    # front of the qBittorrent WebUI. Ignored by Cloudflare when Access is off.
    if CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET:
        session.headers.update({"CF-Access-Client-Id": CF_ACCESS_CLIENT_ID, "CF-Access-Client-Secret": CF_ACCESS_CLIENT_SECRET})
    try:
        session.post(
            f"{QB_URL}/api/v2/auth/login",
            data={"username": QB_USERNAME, "password": QB_PASSWORD},
            timeout=30,
        )
        # Verify via an authenticated call — works whether the server
        # replies "Ok." (200) or 204 No Content on a successful login.
        if _is_qb_version(session.get(f"{QB_URL}/api/v2/app/version", timeout=10)):
            _qb_session = session
            return session
        print("qB login failed: version check did not return a qBittorrent version")
    except Exception as e:
        # Only the exception type: the message can include the request URL.
        print(f"qB login error: {type(e).__name__}")
    return None

def _qb_request(method, path, **kwargs):
    """Call the qBittorrent WebUI API. Returns the response, or None when the
    login failed or the request itself failed (timeout, connection error)."""
    s = get_qb_session()
    if not s:
        return None
    try:
        return s.request(method, f"{QB_URL}{path}", **kwargs)
    except Exception as e:
        # Only the exception type: the message can include the request URL.
        print(f"qB request error on {path}: {type(e).__name__}")
        return None

def _num(value):
    """A number from a qBittorrent JSON field, or 0 when it is missing or odd."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return 0
    return value

def _format_speed(bytes_per_second):
    """Human-readable transfer speed, e.g. "1.4 MB/s"."""
    value = float(bytes_per_second)
    for unit in ("B/s", "KB/s", "MB/s"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B/s" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB/s"

def _format_size(num_bytes):
    """Human-readable size, e.g. "120.5 GB"."""
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"

# qBittorrent reports 8640000 seconds (100 days) when it cannot estimate.
QB_ETA_UNKNOWN = 8640000

def _format_eta(seconds):
    """Human-readable time left ("45s", "12m", "3h 05m", "2d 4h"), or "" when unknown."""
    seconds = _num(seconds)
    if seconds <= 0 or seconds >= QB_ETA_UNKNOWN:
        return ""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes:02d}m"
    return f"{hours // 24}d {hours % 24}h"

def _format_totals(server_state):
    """One-line /status footer: overall speeds and free disk space.

    Takes the "server_state" object of qBittorrent's sync/maindata reply and
    returns "" when it holds nothing usable, so the footer is simply left out.
    """
    if not isinstance(server_state, dict):
        return ""
    parts = []
    if "dl_info_speed" in server_state or "up_info_speed" in server_state:
        parts.append(f"⬇️ {_format_speed(_num(server_state.get('dl_info_speed')))}")
        parts.append(f"⬆️ {_format_speed(_num(server_state.get('up_info_speed')))}")
    free = server_state.get("free_space_on_disk")
    # Zero is shown too: a full disk is exactly when this line matters.
    if type(free) in (int, float) and free >= 0:
        parts.append(f"💾 {_format_size(free)} free")
    return " · ".join(parts)

# qBittorrent's internal state names, as words. Version 5 renamed "paused" to
# "stopped"; both are listed. Unknown states are shown as they are.
STATE_LABELS = {
    "error": "error",
    "missingFiles": "files missing",
    "allocating": "allocating space",
    "downloading": "downloading",
    "forcedDL": "downloading",
    "metaDL": "fetching metadata",
    "forcedMetaDL": "fetching metadata",
    "stalledDL": "stalled",
    "queuedDL": "queued",
    "pausedDL": "paused",
    "stoppedDL": "paused",
    "checkingDL": "checking",
    "checkingUP": "checking",
    "checkingResumeData": "checking",
    "moving": "moving",
    "uploading": "seeding",
    "forcedUP": "seeding",
    "stalledUP": "seeding",
    "queuedUP": "queued to seed",
    "pausedUP": "done",
    "stoppedUP": "done",
}
# States that need the owner's attention, or explain why nothing is moving.
_PROBLEM_STATES = ("error", "missingFiles")
_PAUSED_STATES = ("pausedDL", "stoppedDL")

def _matching_torrents(torrents, query):
    """The torrent objects whose name contains every word of query (any case)."""
    torrents = [t for t in torrents or [] if isinstance(t, dict)]
    words = query.lower().split()
    if not words:
        return torrents
    return [t for t in torrents if all(w in str(t.get("name") or "").lower() for w in words)]

def _shorten(text, limit=60):
    return text if len(text) <= limit else text[:limit] + "…"

def _format_status(torrents, limit=20, query=""):
    """Render the /status reply: unfinished downloads first, newest first.

    With a query, only torrents whose name contains every word of it (in any
    letter case) are listed.
    """
    # Anything that is not a torrent object is skipped rather than crashing.
    torrents = [t for t in torrents or [] if isinstance(t, dict)]
    if not torrents:
        return "📭 No torrents in qBittorrent."
    torrents = _matching_torrents(torrents, query)
    if not torrents:
        return f"🔍 No torrents match: {_shorten(query)}"
    def _progress(t):
        try:
            return float(t.get("progress") or 0)
        except (TypeError, ValueError):
            return 0.0
    ordered = sorted(torrents, key=lambda t: (_progress(t) >= 1, -_num(t.get("added_on"))))
    lines = []
    for t in ordered[:limit]:
        done = _progress(t) >= 1
        name = str(t.get("name") or "?")[:50]
        state = t.get("state", "unknown")
        if state in _PROBLEM_STATES:
            icon = "⚠️"
        elif state in _PAUSED_STATES:
            icon = "⏸"
        else:
            icon = "✅" if done else "📥"
        label = STATE_LABELS.get(state, state) if isinstance(state, str) else state
        line = f"{icon} {name} — {_progress(t) * 100:.1f}% ({label})"
        # Speed and time left only mean something while data is arriving.
        speed = _num(t.get("dlspeed"))
        if not done and speed > 0:
            line += f" · {_format_speed(speed)}"
            eta = _format_eta(t.get("eta"))
            if eta:
                line += f" · ETA {eta}"
        lines.append(line)
    if len(ordered) > limit:
        lines.append(f"…and {len(ordered) - limit} more")
    return "\n".join(lines)

@server.route("/")
def home():
    return "Bot is running!", 200

def user_allowed(message):
    # from_user is None for anonymous/channel senders: never allowed.
    return bool(message.from_user) and message.from_user.id in ALLOWED_USERS

HELP_TEXT = (
    "🤖 tg-torrent\n\n"
    "/magnet <link> — add a magnet link (or just send the link, a .torrent "
    "web address or an info hash)\n"
    "Send a .torrent file — add it to qBittorrent\n"
    "/status — list torrents with progress\n"
    "/status <words> — only torrents whose name contains them\n"
    "/pause, /resume — pause or resume all torrents, or only those whose name "
    "contains the words that follow\n"
    "/delete <words> — remove the torrent whose name contains them (asks first)\n"
    "/ping — check the bot is alive\n"
    "/help — show this message"
)

@app.on_message(filters.command(["start", "help"]) & filters.private)
async def help_command(client, message):
    if not user_allowed(message): return
    await message.reply(HELP_TEXT)

@app.on_message(filters.command("ping") & filters.private)
async def ping(client, message):
    if not user_allowed(message): return
    await message.reply("🏓 Pong!")

def _parse_links(text):
    """Split what a user sent into links for qBittorrent, one per line.

    Returns (links, None), or (None, bad_line) for the first line that is not
    a magnet link, an http(s) link to a .torrent file, or a bare info hash.
    Newer qBittorrent versions answer "Ok." to anything, so without this
    check a typo would be reported as added.
    """
    links = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        low = line.lower()
        is_hash = len(line) == 40 and all(c in "0123456789abcdef" for c in low)
        if not (low.startswith(("magnet:?", "http://", "https://")) or is_hash):
            return (None, line)
        links.append(line)
    return (links, None)

async def _queue_magnet(message, text):
    links, bad = _parse_links(text)
    if bad is not None:
        shown = bad if len(bad) <= 60 else bad[:60] + "…"
        await message.reply(f"⚠️ That doesn't look like a magnet link: {shown}\n"
                            "Links start with magnet:? (one per line for several).")
        return
    if not links:
        await message.reply("Usage: /magnet <magnet_link>")
        return
    r = await asyncio.to_thread(_qb_request, "POST", "/api/v2/torrents/add",
                                data={"urls": "\n".join(links)}, timeout=30)
    if _qb_add_ok(r):
        await message.reply("✅ Magnet added!" if len(links) == 1 else f"✅ {len(links)} links added!")
    else:
        await message.reply(f"❌ Failed to add magnet: {_qb_failure_text(r)}")

@app.on_message(filters.command("magnet") & filters.private)
async def add_magnet(client, message):
    if not user_allowed(message): return
    if len(message.command) < 2:
        await message.reply("Usage: /magnet <magnet_link>")
        return
    await _queue_magnet(message, message.text.split(None, 1)[1])

UNRECOGNISED_TEXT = ("🤔 I didn't understand that. Send a magnet link or a .torrent file, "
                     "or use /help to see the commands.")

def _is_bare_link(line):
    """True when a line is unmistakably something to download.

    A magnet link, a bare 40-character info hash, or an http(s) address whose
    path ends in ".torrent". Other web addresses are not guessed at: they
    still need the /magnet command.
    """
    low = line.strip().lower()
    if low.startswith("magnet:?"):
        return True
    if len(low) == 40 and all(c in "0123456789abcdef" for c in low):
        return True
    if low.startswith(("http://", "https://")) and not any(c.isspace() for c in low):
        return low.split("#", 1)[0].split("?", 1)[0].endswith(".torrent")
    return False

def _is_bare_magnet(_, __, message):
    text = (message.text or "").strip()
    if text.lower().startswith("magnet:?"):
        return True
    lines = [line for line in text.splitlines() if line.strip()]
    return bool(lines) and all(_is_bare_link(line) for line in lines)

# A link pasted on its own, without the /magnet command. Replies are
# left alone so a rename answer is never mistaken for a link.
@app.on_message(filters.private & filters.text & ~filters.reply & filters.create(_is_bare_magnet))
async def add_bare_magnet(client, message):
    if not user_allowed(message): return
    await _queue_magnet(message, message.text.strip())

@app.on_message(filters.document & filters.private)
async def handle_torrent(client, message):
    if not user_allowed(message): return

    fname = (message.document.file_name or "").lower()
    if not fname.endswith(".torrent"):
        await message.reply("⚠️ Please send a .torrent file.")
        return
    if (message.document.file_size or 0) > MAX_TORRENT_BYTES:
        await message.reply("⚠️ That file is too large to be a .torrent file.")
        return

    try:
        status_msg = await message.reply("⬇️ Downloading...")
        # Keep the file in memory: nothing is written to disk, so the name the
        # sender gave the file never becomes part of a local path.
        buf = await message.download(in_memory=True)
        if buf is None:
            await status_msg.edit("❌ Failed: could not download the file from Telegram.")
            return
        data = buf.getvalue()
        r = await asyncio.to_thread(
            _qb_request, "POST", "/api/v2/torrents/add",
            files={"torrents": ("upload.torrent", data, "application/x-bittorrent")}, timeout=60)
        if _qb_add_ok(r):
            await status_msg.edit("✅ Torrent added!")
        else:
            await status_msg.edit(f"❌ Failed: {_qb_failure_text(r)}")
    except FloodWait as e:
        await asyncio.sleep(e.value)
    except Exception as e:
        await message.reply(f"❌ Error: {type(e).__name__}")

@app.on_message(filters.command("status") & filters.private)
async def status(client, message):
    if not user_allowed(message): return

    r = await asyncio.to_thread(_qb_request, "GET", "/api/v2/torrents/info", timeout=30)
    if r is None or r.status_code != 200:
        await message.reply("⚠️ Failed to fetch info.")
        return

    try:
        torrents = r.json()
    except ValueError:
        torrents = None
    if not isinstance(torrents, list):
        await message.reply("⚠️ qBittorrent sent an unexpected reply.")
        return
    # "/status some words" narrows the list down by name.
    query = " ".join((message.text or "").split()[1:])
    text = _format_status(torrents, query=query)
    # Overall speeds and free disk space: a nicety, so any failure just
    # leaves the footer out.
    totals = ""
    r = await asyncio.to_thread(_qb_request, "GET", "/api/v2/sync/maindata",
                                params={"rid": 0}, timeout=30)
    if r is not None and r.status_code == 200:
        try:
            data = r.json()
        except ValueError:
            data = None
        if isinstance(data, dict):
            totals = _format_totals(data.get("server_state"))
    await message.reply(f"{text}\n\n{totals}" if totals else text)

# --- /delete: remove a torrent, after a confirmation button -------------------

def _is_torrent_hash(value):
    """True for a qBittorrent torrent id: exactly 40 hexadecimal characters."""
    return isinstance(value, str) and len(value) == 40 and all(c in "0123456789abcdef" for c in value.lower())

def _fetch_torrents(**params):
    """List torrents from qBittorrent. Returns a list, or None when that failed."""
    r = _qb_request("GET", "/api/v2/torrents/info", params=params or None, timeout=30)
    if r is None or r.status_code != 200:
        return None
    try:
        torrents = r.json()
    except ValueError:
        return None
    return torrents if isinstance(torrents, list) else None

def _delete_torrent(torrent_hash, delete_files):
    """Remove one torrent from qBittorrent. Returns (ok, text for the chat)."""
    found = _fetch_torrents(hashes=torrent_hash)
    if found is None:
        return (False, "⚠️ Could not reach qBittorrent; nothing was removed.")
    # Never trust the server-side filter alone: only act on an exact match.
    found = [t for t in found if isinstance(t, dict) and str(t.get("hash") or "").lower() == torrent_hash.lower()]
    if not found:
        return (False, "⚠️ That torrent is no longer in qBittorrent.")
    name = str(found[0].get("name") or "?")[:100]
    r = _qb_request("POST", "/api/v2/torrents/delete", timeout=30,
                    data={"hashes": torrent_hash, "deleteFiles": "true" if delete_files else "false"})
    if r is None or r.status_code != 200:
        return (False, f"❌ Could not remove {name}: {_qb_failure_text(r)}")
    return (True, f"🗑 Removed: {name}\n" + ("Its files were deleted." if delete_files else "Its files were kept."))

@app.on_message(filters.command("delete") & filters.private)
async def delete_command(client, message):
    if not user_allowed(message): return
    query = " ".join((message.text or "").split()[1:])
    if not query:
        await message.reply("Usage: /delete <part of the torrent's name>")
        return
    torrents = await asyncio.to_thread(_fetch_torrents)
    if torrents is None:
        await message.reply("⚠️ Failed to fetch info.")
        return
    matches = [t for t in _matching_torrents(torrents, query) if _is_torrent_hash(t.get("hash"))]
    if not matches:
        await message.reply(f"🔍 No torrents match: {_shorten(query)}")
        return
    if len(matches) > 1:
        names = [f"• {str(t.get('name') or '?')[:60]}" for t in matches[:10]]
        if len(matches) > 10:
            names.append(f"…and {len(matches) - 10} more")
        await message.reply(f"{len(matches)} torrents match. Add more words so that only one does:\n"
                            + "\n".join(names))
        return
    t = matches[0]
    h = t["hash"].lower()
    # Nothing is removed until one of these buttons is pressed.
    await message.reply(
        f"Remove this torrent?\n{str(t.get('name') or '?')[:100]}",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🗑 Remove, keep files", callback_data=f"del:k:{h}")],
            [InlineKeyboardButton("🔥 Remove and delete files", callback_data=f"del:f:{h}")],
            [InlineKeyboardButton("Cancel", callback_data=f"del:x:{h}")],
        ]),
    )

# --- /pause and /resume --------------------------------------------------------

def _set_paused(hashes, pause):
    """Pause or resume torrents ("all", or ids joined with "|"). Returns the response.

    qBittorrent 5 renamed the endpoints (pause/resume became stop/start) and
    answers 404 for the old names, as version 4 does for the new ones, so the
    other name is tried when the first is not found.
    """
    r = None
    for name in (("stop", "pause") if pause else ("start", "resume")):
        r = _qb_request("POST", f"/api/v2/torrents/{name}", data={"hashes": hashes}, timeout=30)
        if r is None or r.status_code != 404:
            break
    return r

async def _pause_or_resume(message, pause):
    done, icon = ("Paused", "⏸") if pause else ("Resumed", "▶️")
    query = " ".join((message.text or "").split()[1:])
    names = []
    if query:
        torrents = await asyncio.to_thread(_fetch_torrents)
        if torrents is None:
            await message.reply("⚠️ Failed to fetch info.")
            return
        matches = [t for t in _matching_torrents(torrents, query) if _is_torrent_hash(t.get("hash"))]
        if not matches:
            await message.reply(f"🔍 No torrents match: {_shorten(query)}")
            return
        hashes = "|".join(t["hash"] for t in matches)
        names = [f"• {str(t.get('name') or '?')[:60]}" for t in matches[:10]]
        if len(matches) > 10:
            names.append(f"…and {len(matches) - 10} more")
    else:
        hashes = "all"
    r = await asyncio.to_thread(_set_paused, hashes, pause)
    if r is None or r.status_code != 200:
        await message.reply(f"❌ Failed: {_qb_failure_text(r)}")
    elif names:
        await message.reply(f"{icon} {done}:\n" + "\n".join(names))
    else:
        await message.reply(f"{icon} {done} all torrents.")

@app.on_message(filters.command("pause") & filters.private)
async def pause_command(client, message):
    if not user_allowed(message): return
    await _pause_or_resume(message, True)

@app.on_message(filters.command("resume") & filters.private)
async def resume_command(client, message):
    if not user_allowed(message): return
    await _pause_or_resume(message, False)

from pyrogram import filters as _filters

def _user_id_allowed(uid):
    return uid in ALLOWED_USERS

async def _answer(cq, text=None):
    """Answer a button press without letting a failure stop the handler.

    Telegram only accepts an answer for a short while; when the SSH lookup
    was slow the answer is rejected, and that must not swallow what follows.
    """
    try:
        if text is None:
            await cq.answer()
        else:
            await cq.answer(text, show_alert=True)
    except Exception as e:
        print(f"could not answer callback query: {type(e).__name__}")

@app.on_callback_query(_filters.regex(r"^del:"))
async def on_delete_button(client, cq):
    if not cq.from_user or not _user_id_allowed(cq.from_user.id):
        await _answer(cq, "Not allowed"); return
    parts = cq.data.split(":") if isinstance(cq.data, str) else []
    if len(parts) != 3 or parts[1] not in ("k", "f", "x") or not _is_torrent_hash(parts[2]):
        await _answer(cq, "That button is no longer valid."); return
    if parts[1] == "x":
        text = "Cancelled — nothing was removed."
    else:
        _ok, text = await asyncio.to_thread(_delete_torrent, parts[2], parts[1] == "f")
    await _answer(cq)
    # Replacing the question also removes its buttons, so it cannot be
    # pressed twice.
    try:
        if cq.message:
            await cq.message.edit_text(text)
        else:
            await client.send_message(cq.from_user.id, text)
    except Exception as e:
        print(f"could not report the result of a delete button: {type(e).__name__}")

@app.on_callback_query(_filters.regex(r"^rn:"))
async def on_rename_button(client, cq):
    if not _user_id_allowed(cq.from_user.id):
        await _answer(cq, "Not allowed"); return
    token = cq.data.split(":", 1)[1]
    try:
        path = await asyncio.to_thread(_lookup_path, token)
    except ServerUnavailable as e:
        await _answer(cq, f"Can't reach the media server: {e}")
        return
    if not path:
        await _answer(cq, "File not found (already renamed or removed).")
        return
    cur = posixpath.basename(path)
    await _answer(cq)
    # The button's message can be missing for very old messages; fall back to
    # the user's private chat.
    chat_id = cq.message.chat.id if cq.message else cq.from_user.id
    # ForceReply prompt carrying the token so the reply handler knows the target.
    await client.send_message(
        chat_id,
        f"✏️ Current name:\n<code>{html.escape(cur)}</code>\n\nReply with the new name "
        f"(extension optional).\n⁣rn-token:{html.escape(token)}",
        parse_mode=ParseMode.HTML,
        reply_markup=ForceReply(placeholder="Title (Year)"),
    )

@app.on_message(_filters.private & _filters.reply & _filters.text)
async def on_rename_reply(client, message):
    if not user_allowed(message):
        return
    replied = message.reply_to_message
    if not replied or not replied.text or "rn-token:" not in replied.text:
        # Not an answer to a rename prompt: the user replied to some other
        # message (Telegram also does this on a swipe). Treat the text as if
        # it had been sent on its own instead of ignoring it.
        if _is_bare_magnet(None, None, message):
            await _queue_magnet(message, message.text.strip())
        else:
            await message.reply(UNRECOGNISED_TEXT)
        return
    # The token is the last thing in the prompt; the file name shown above it
    # may itself contain "rn-token:".
    token = replied.text.rsplit("rn-token:", 1)[1].strip()
    new_name = message.text.strip()
    try:
        path = await asyncio.to_thread(_lookup_path, token)
    except ServerUnavailable as e:
        await message.reply(f"⚠️ Can't reach the media server: {e}")
        return
    if not path:
        await message.reply("⚠️ File not found (already renamed or removed).")
        return
    ok, msg = await asyncio.to_thread(_do_rename, path, new_name, token)
    if ok:
        await message.reply(f"✅ Renamed to:\n<code>{html.escape(msg)}</code>\n\nJellyfin will rescan shortly.",
                            parse_mode=ParseMode.HTML)
    else:
        await message.reply(f"❌ Rename failed: {msg}")

# Registered last, so it only sees what no handler above wanted: plain text
# that is neither a known command nor a magnet link. Replies are left alone
# (they belong to the rename flow).
@app.on_message(filters.private & filters.text & ~filters.reply)
async def unrecognised(client, message):
    if not user_allowed(message): return
    await message.reply(UNRECOGNISED_TEXT)

def start_server():
    server.run(host="0.0.0.0", port=8000)

if __name__ == "__main__":
    threading.Thread(target=start_server, daemon=True).start()
    print("🚀 Starting bot...")
    app.run()
