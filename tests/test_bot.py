import base64
import socket
import threading
from types import SimpleNamespace

import paramiko
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives import serialization

import bot


class FakeResponse:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text

    def __bool__(self):  # mirrors requests.Response: falsy on 4xx/5xx
        return self.status_code < 400


# --- allowlist ---------------------------------------------------------------

def test_parse_allowed_users_tolerates_spaces_and_blanks():
    assert bot._parse_allowed_users("1, 2 ,,3,") == [1, 2, 3]
    assert bot._parse_allowed_users(" ") == []
    assert bot._parse_allowed_users(None) == []


def test_parse_allowed_users_rejects_garbage():
    with pytest.raises(SystemExit):
        bot._parse_allowed_users("1,@someone")


def test_user_allowed():
    assert bot.user_allowed(SimpleNamespace(from_user=SimpleNamespace(id=111)))
    assert not bot.user_allowed(SimpleNamespace(from_user=SimpleNamespace(id=999)))
    assert not bot.user_allowed(SimpleNamespace(from_user=None))


# --- rename ------------------------------------------------------------------

@pytest.mark.parametrize("requested, expected", [
    ("Heat (1995)", "Heat (1995).mkv"),
    ("Heat (1995).mkv", "Heat (1995).mkv"),
    ("Heat (1995).MKV", "Heat (1995).mkv"),
    # Dots in a title are not an extension: the real one must survive.
    ("Dr. Strangelove (1964)", "Dr. Strangelove (1964).mkv"),
    ("Movie 2.0", "Movie 2.0.mkv"),
    ("Movie.mp4", "Movie.mp4.mkv"),
    # Nothing that could move the file or smuggle control characters.
    ("../../etc/passwd", "....etcpasswd.mkv"),
    ("a\\b", "ab.mkv"),
    ("two\nlines\x00", "twolines.mkv"),
    ("  padded  ", "padded.mkv"),
    ("-n", "-n.mkv"),
])
def test_build_new_name(requested, expected):
    assert bot._build_new_name("/media/Movies/old name.mkv", requested) == (expected, None)


@pytest.mark.parametrize("requested", ["", "   ", "/", "..", ".", "\n", ".mkv"])
def test_build_new_name_rejects_empty(requested):
    name, problem = bot._build_new_name("/media/Movies/old.mkv", requested)
    assert name is None and problem == "empty name"


def test_build_new_name_rejects_too_long():
    assert bot._build_new_name("/m/old.mkv", "x" * 300) == (None, "name too long")
    assert bot._build_new_name("/m/old.mkv", "é" * 126)[1] == "name too long"
    assert bot._build_new_name("/m/old.mkv", "x" * 251)[0] == "x" * 251 + ".mkv"


def test_build_new_name_without_original_extension():
    assert bot._build_new_name("/m/README", "notes") == ("notes", None)


def test_do_rename_quotes_paths(monkeypatch):
    seen = []
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: (seen.append(cmd), (0, "OK\n", ""))[1])
    ok, name = bot._do_rename("/media/It's here/old.mkv", "new; rm -rf $HOME `id`")
    assert (ok, name) == (True, "new; rm -rf $HOME `id`.mkv")
    assert seen == [
        "test -e '/media/It'\"'\"'s here/old.mkv' "
        "&& ! test -e '/media/It'\"'\"'s here/new; rm -rf $HOME `id`.mkv' "
        "&& mv -n -- '/media/It'\"'\"'s here/old.mkv' "
        "'/media/It'\"'\"'s here/new; rm -rf $HOME `id`.mkv' "
        "&& ! test -e '/media/It'\"'\"'s here/old.mkv' && echo OK"
    ]


def test_do_rename_same_name_is_a_noop(monkeypatch):
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: pytest.fail("should not run"))
    assert bot._do_rename("/m/Same.mkv", "Same") == (True, "Same.mkv")


def test_do_rename_reports_ssh_errors(monkeypatch):
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: (1, "", "ssh error: boom"))
    assert bot._do_rename("/m/old.mkv", "new") == (False, "ssh error: boom")
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: (1, "", ""))
    assert bot._do_rename("/m/old.mkv", "new") == (False, "source missing or target already exists")


def test_lookup_path_only_passes_alnum_tokens(monkeypatch):
    seen = []
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: (seen.append(cmd), (0, "/m/a.mkv\n", ""))[1])
    assert bot._lookup_path("ab'12\"; id") == "/m/a.mkv"
    assert "$1==\"ab12id\"" in seen[0]
    assert bot._lookup_path("';") is None
    assert len(seen) == 1


# --- qBittorrent replies -----------------------------------------------------

@pytest.mark.parametrize("response, expected", [
    (FakeResponse(200, "v5.0.2"), True),
    (FakeResponse(200, "v4.6.7\n"), True),
    (FakeResponse(200, "5.1.0beta1"), True),
    (FakeResponse(200, "<!DOCTYPE html><title>Sign in</title>"), False),
    (FakeResponse(200, ""), False),
    (FakeResponse(200, "Forbidden"), False),
    (FakeResponse(403, "v5.0.2"), False),
    (None, False),
])
def test_is_qb_version(response, expected):
    assert bot._is_qb_version(response) is expected


@pytest.mark.parametrize("response, expected", [
    (FakeResponse(200, "Ok."), True),
    (FakeResponse(200, ""), True),
    (FakeResponse(200, "Fails."), False),
    (FakeResponse(415, ""), False),
    (FakeResponse(202, '{"failure_count":0,"pending_count":1,"success_count":0}'), True),
    (None, False),
])
def test_qb_add_ok(response, expected):
    assert bot._qb_add_ok(response) is expected


def test_qb_failure_text_is_short_and_plain():
    assert "log in" in bot._qb_failure_text(None)
    assert "already added" in bot._qb_failure_text(FakeResponse(200, "Fails."))
    assert bot._qb_failure_text(FakeResponse(502, "<html>" + "x" * 9000)) == "HTTP 502"
    assert len(bot._qb_failure_text(FakeResponse(500, "e" * 9000))) < 250


def test_login_page_is_not_a_session(monkeypatch):
    class Scraper:
        headers = {}

        def post(self, *a, **k):
            return FakeResponse(200, "<html>login</html>")

        def get(self, *a, **k):
            return FakeResponse(200, "<html>login</html>")

    monkeypatch.setattr(bot, "_qb_session", None)
    monkeypatch.setattr(bot.cloudscraper, "create_scraper", lambda: Scraper())
    assert bot.get_qb_session() is None
    assert bot._qb_session is None


def test_session_is_cached_and_revalidated(monkeypatch):
    class Scraper:
        headers = {}
        version = "v5.0.2"

        def post(self, *a, **k):
            return FakeResponse(200, "Ok.")

        def get(self, *a, **k):
            return FakeResponse(200, self.version)

    made = []
    monkeypatch.setattr(bot, "_qb_session", None)
    monkeypatch.setattr(bot.cloudscraper, "create_scraper", lambda: made.append(Scraper()) or made[-1])
    first = bot.get_qb_session()
    assert first is made[0] and bot.get_qb_session() is first
    first.version = "<html>expired</html>"
    assert bot.get_qb_session() is made[1]


# --- /status -----------------------------------------------------------------

def test_format_status_empty():
    assert "No torrents" in bot._format_status([])


def test_format_status_puts_unfinished_first_and_counts_the_rest():
    torrents = [{"name": f"done{i}", "progress": 1, "state": "uploading", "added_on": i} for i in range(25)]
    torrents.append({"name": "old", "progress": 0.5, "state": "downloading", "added_on": 1})
    torrents.append({"name": "new", "progress": 0.25, "state": "stalledDL", "added_on": 2})
    lines = bot._format_status(torrents).split("\n")
    assert lines[0] == "📥 new — 25.0% (stalled)"
    assert lines[1] == "📥 old — 50.0% (downloading)"
    assert lines[2] == "✅ done24 — 100.0% (seeding)"
    assert lines[-1] == "…and 7 more"
    assert len(lines) == 21


def test_format_status_survives_missing_fields():
    assert bot._format_status([{}]) == "📥 ? — 0.0% (unknown)"


# --- SSH host key ------------------------------------------------------------

def _new_key():
    pem = ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption())
    import io
    return paramiko.Ed25519Key.from_private_key(io.StringIO(pem.decode()))


def test_parse_host_key_accepts_keyscan_and_bare_forms():
    key = _new_key()
    for line in (f"ssh-ed25519 {key.get_base64()}",
                 f"example.com ssh-ed25519 {key.get_base64()} comment",
                 f"[example.com]:2222 ssh-ed25519 {key.get_base64()}"):
        assert bot._parse_host_key(line) == key
    assert bot._parse_host_key("ssh-ed25519") is None
    assert bot._parse_host_key("ssh-ed25519 not-base64!") is None
    assert bot._parse_host_key("nonsense") is None


class _Server(paramiko.ServerInterface):
    def check_auth_publickey(self, username, key):
        return paramiko.AUTH_SUCCESSFUL

    def get_allowed_auths(self, username):
        return "publickey"


def _serve_once(host_key):
    """Start a one-connection SSH server on localhost; returns its port."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)

    def run():
        conn, _ = sock.accept()
        transport = paramiko.Transport(conn)
        transport.add_server_key(host_key)
        try:
            transport.start_server(server=_Server())
            transport.join(5)
        except Exception:
            pass
        finally:
            transport.close()
            sock.close()

    threading.Thread(target=run, daemon=True).start()
    return sock.getsockname()[1]


@pytest.mark.parametrize("pinned_matches", [True, False])
def test_ssh_client_enforces_pinned_host_key(monkeypatch, pinned_matches):
    server_key, client_key = _new_key(), _new_key()
    port = _serve_once(server_key)
    monkeypatch.setattr(bot, "SSH_HOST", "127.0.0.1")
    monkeypatch.setattr(bot, "SSH_PORT", port)
    monkeypatch.setattr(bot, "_ssh_host_key", server_key if pinned_matches else _new_key())
    cli = bot._ssh_client()
    try:
        if pinned_matches:
            cli.connect("127.0.0.1", port=port, username="u", pkey=client_key,
                        timeout=10, allow_agent=False, look_for_keys=False)
            assert cli.get_transport().is_authenticated()
        else:
            with pytest.raises(paramiko.BadHostKeyException):
                cli.connect("127.0.0.1", port=port, username="u", pkey=client_key,
                            timeout=10, allow_agent=False, look_for_keys=False)
    finally:
        cli.close()


# --- health check ------------------------------------------------------------

def test_health_endpoint():
    r = bot.server.test_client().get("/")
    assert r.status_code == 200 and b"running" in r.data


# --- message formatting and handlers -----------------------------------------

import asyncio

from pyrogram.enums import ParseMode
from pyrogram.parser import Parser


def _rendered(text, mode):
    """What Telegram would display for text sent with the given parse mode."""
    return asyncio.run(Parser(None).parse(text, mode))["message"]


class FakeMessage:
    def __init__(self, text="", user_id=111, reply_to=None):
        self.text = text
        self.command = text.split() if text.startswith("/") else None
        self.from_user = SimpleNamespace(id=user_id)
        self.reply_to_message = reply_to
        self.chat = SimpleNamespace(id=user_id)
        self.sent = []  # (text, parse_mode) of every reply

    async def reply(self, text, parse_mode=None, **kwargs):
        self.sent.append((text, parse_mode))
        return self

    def shown(self):
        """Replies as the user would see them (client default: plain text)."""
        return [_rendered(t, m or ParseMode.DISABLED) for t, m in self.sent]


def test_client_sends_plain_text_by_default():
    assert bot.app.parse_mode == ParseMode.DISABLED


def test_usage_and_help_keep_their_placeholders():
    msg = FakeMessage("/magnet")
    asyncio.run(bot.add_magnet(None, msg))
    assert msg.shown() == ["Usage: /magnet <magnet_link>"]
    msg = FakeMessage("/help")
    asyncio.run(bot.help_command(None, msg))
    assert "/magnet <link>" in msg.shown()[0]


def test_status_shows_names_verbatim(monkeypatch):
    class Session:
        def request(self, *a, **k):
            r = FakeResponse(200, "")
            r.json = lambda: [{"name": "Some__Show__S01 **x** <b>`y`", "progress": 0.5, "state": "downloading"}]
            return r

    monkeypatch.setattr(bot, "get_qb_session", lambda: Session())
    msg = FakeMessage("/status")
    asyncio.run(bot.status(None, msg))
    assert msg.shown() == ["📥 Some__Show__S01 **x** <b>`y` — 50.0% (downloading)"]


def test_status_handles_non_json_reply(monkeypatch):
    class Session:
        def request(self, *a, **k):
            r = FakeResponse(200, "<html>")
            r.json = lambda: (_ for _ in ()).throw(ValueError("no json"))
            return r

    monkeypatch.setattr(bot, "get_qb_session", lambda: Session())
    msg = FakeMessage("/status")
    asyncio.run(bot.status(None, msg))
    assert msg.shown() == ["⚠️ qBittorrent sent an unexpected reply."]


class _AddSession:
    def __init__(self, body="Ok."):
        self.body, self.posted = body, []

    def request(self, method, url, data=None, files=None, **k):
        assert (method, url) == ("POST", "http://qb.invalid/api/v2/torrents/add")
        self.posted.append(data if files is None else files)
        return FakeResponse(200, self.body)


def test_magnet_command_and_bare_link_are_queued(monkeypatch):
    session = _AddSession()
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    link = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Some__Name"
    for text in ("/magnet " + link, "  " + link + "\n"):
        msg = FakeMessage(text)
        handler = bot.add_magnet if text.startswith("/") else bot.add_bare_magnet
        asyncio.run(handler(None, msg))
        assert msg.shown() == ["✅ Magnet added!"]
    assert session.posted == [{"urls": link}, {"urls": link}]


def test_bare_magnet_filter():
    match = lambda text: bot._is_bare_magnet(None, None, SimpleNamespace(text=text))
    assert match("magnet:?xt=urn:btih:abc") and match(" MAGNET:?xt=1")
    assert not match("see magnet:?xt=1") and not match("magnets are cool") and not match(None)


def test_magnet_rejected_by_qbittorrent_is_reported(monkeypatch):
    monkeypatch.setattr(bot, "get_qb_session", lambda: _AddSession("Fails."))
    msg = FakeMessage("/magnet magnet:?xt=urn:btih:" + "a" * 40)
    asyncio.run(bot.add_magnet(None, msg))
    assert msg.shown() == ["❌ Failed to add magnet: qBittorrent rejected it (invalid or already added)"]


def test_handlers_ignore_users_not_on_the_allowlist(monkeypatch):
    monkeypatch.setattr(bot, "get_qb_session", lambda: pytest.fail("must not reach qBittorrent"))
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: pytest.fail("must not reach SSH"))
    prompt = SimpleNamespace(text="x\nrn-token:abc")
    for handler, text in ((bot.add_magnet, "/magnet magnet:?xt=1"), (bot.add_bare_magnet, "magnet:?xt=1"),
                          (bot.status, "/status"), (bot.help_command, "/help"), (bot.ping, "/ping"),
                          (bot.on_rename_reply, "New name")):
        msg = FakeMessage(text, user_id=999, reply_to=prompt)
        asyncio.run(handler(None, msg))
        assert msg.sent == []


def test_rename_flow_shows_awkward_names_verbatim(monkeypatch):
    old = "/media/Movies/it`s __old__ <1>.mkv"
    commands = []

    def fake_ssh(cmd):
        commands.append(cmd)
        return (0, old + "\n", "") if cmd.startswith("awk") else (0, "OK\n", "")

    monkeypatch.setattr(bot, "_ssh_run", fake_ssh)

    sent = []

    class Client:
        async def send_message(self, chat_id, text, parse_mode=None, **kwargs):
            sent.append((chat_id, text, parse_mode))

    class Callback:
        data = "rn:tok123"
        from_user = SimpleNamespace(id=111)
        message = None  # button message no longer available

        async def answer(self, *a, **k):
            pass

    asyncio.run(bot.on_rename_button(Client(), Callback()))
    chat_id, prompt = sent[0][0], _rendered(sent[0][1], sent[0][2])
    assert chat_id == 111
    assert "it`s __old__ <1>.mkv" in prompt and prompt.endswith("rn-token:tok123")

    msg = FakeMessage("A & B: __new__ <2>", reply_to=SimpleNamespace(text=prompt))
    asyncio.run(bot.on_rename_reply(None, msg))
    assert msg.shown() == ["✅ Renamed to:\nA & B: __new__ <2>.mkv\n\nJellyfin will rescan shortly."]
    assert "'/media/Movies/A & B: __new__ <2>.mkv'" in commands[-1]


# --- RENAME_ROOTS ------------------------------------------------------------

def test_path_allowed_without_roots_allows_everything(monkeypatch):
    monkeypatch.setattr(bot, "RENAME_ROOTS", [])
    assert bot._path_allowed("/anywhere/file.mkv")


@pytest.mark.parametrize("path, allowed", [
    ("/media/Movies/a.mkv", True),
    ("/media/Movies/sub/dir/a.mkv", True),
    ("/media/TV/a.mkv", True),
    ("/media/Movies", False),            # the root itself
    ("/media/Movies2/a.mkv", False),     # sibling sharing a prefix
    ("/media/Movies/../../etc/passwd", False),
    ("/media/Movies/../Movies/a.mkv", False),
    ("/etc/passwd", False),
    ("media/Movies/a.mkv", False),
])
def test_path_allowed_with_roots(monkeypatch, path, allowed):
    monkeypatch.setattr(bot, "RENAME_ROOTS", ["/media/Movies", "/media/TV"])
    assert bot._path_allowed(path) is allowed


def test_do_rename_refuses_paths_outside_roots(monkeypatch):
    monkeypatch.setattr(bot, "RENAME_ROOTS", ["/media/Movies"])
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: pytest.fail("should not run"))
    ok, reason = bot._do_rename("/home/user/.ssh/authorized_keys", "x")
    assert not ok and "outside" in reason


# --- qBittorrent request failures ---------------------------------------------

class _BrokenSession:
    def request(self, *a, **k):
        raise ConnectionError("http://qb.invalid/api secret-looking detail")


def test_network_errors_get_a_reply_instead_of_silence(monkeypatch, capsys):
    monkeypatch.setattr(bot, "get_qb_session", lambda: _BrokenSession())
    msg = FakeMessage("/magnet magnet:?xt=1")
    asyncio.run(bot.add_magnet(None, msg))
    assert msg.shown() == ["❌ Failed to add magnet: could not reach or log in to qBittorrent"]
    msg = FakeMessage("/status")
    asyncio.run(bot.status(None, msg))
    assert msg.shown() == ["⚠️ Failed to fetch info."]
    assert "qb.invalid" not in capsys.readouterr().out


# --- .torrent uploads ---------------------------------------------------------

class FakeDocumentMessage(FakeMessage):
    def __init__(self, file_name, payload=b"d4:infoe", file_size=None):
        super().__init__("")
        self.document = SimpleNamespace(file_name=file_name,
                                        file_size=len(payload) if file_size is None else file_size)
        self.payload, self.download_calls = payload, []

    async def download(self, **kwargs):
        self.download_calls.append(kwargs)
        import io
        return io.BytesIO(self.payload)

    async def edit(self, text, parse_mode=None, **kwargs):
        self.sent.append((text, parse_mode))


def test_torrent_upload_stays_in_memory_and_ignores_sender_file_name(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    session = _AddSession()
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    msg = FakeDocumentMessage("../../outside/Evil Name.TORRENT")
    asyncio.run(bot.handle_torrent(None, msg))
    assert msg.download_calls == [{"in_memory": True}]
    assert session.posted == [{"torrents": ("upload.torrent", b"d4:infoe", "application/x-bittorrent")}]
    assert msg.shown() == ["⬇️ Downloading...", "✅ Torrent added!"]
    assert list(tmp_path.iterdir()) == []


def test_torrent_upload_rejects_wrong_type_and_oversize(monkeypatch):
    monkeypatch.setattr(bot, "get_qb_session", lambda: pytest.fail("must not reach qBittorrent"))
    msg = FakeDocumentMessage("holiday.jpg")
    asyncio.run(bot.handle_torrent(None, msg))
    big = FakeDocumentMessage("big.torrent", file_size=bot.MAX_TORRENT_BYTES + 1)
    asyncio.run(bot.handle_torrent(None, big))
    assert msg.download_calls == [] and big.download_calls == []
    assert "Please send a .torrent" in msg.shown()[0] and "too large" in big.shown()[0]


def test_torrent_upload_reports_qbittorrent_failure(monkeypatch):
    monkeypatch.setattr(bot, "get_qb_session", lambda: _BrokenSession())
    msg = FakeDocumentMessage("a.torrent")
    asyncio.run(bot.handle_torrent(None, msg))
    assert msg.shown()[-1] == "❌ Failed: could not reach or log in to qBittorrent"


# --- startup configuration ----------------------------------------------------

def test_require_env_names_what_is_missing():
    bot._require_env(("A", "B"), {"A": "1", "B": "2"})
    with pytest.raises(SystemExit) as exc:
        bot._require_env(("A", "B", "C"), {"A": "1", "B": " "})
    assert "B, C" in str(exc.value)


def test_qb_url_has_no_trailing_slash():
    assert not bot.QB_URL.endswith("/")


# --- running commands over SSH ------------------------------------------------

class _ExecServer(paramiko.ServerInterface):
    def __init__(self):
        self.command = None
        self.got_exec = threading.Event()

    def check_auth_publickey(self, username, key):
        return paramiko.AUTH_SUCCESSFUL

    def get_allowed_auths(self, username):
        return "publickey"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel, command):
        self.command = command.decode()
        self.got_exec.set()
        return True


def _serve_exec(host_key, respond):
    """One-connection SSH server; respond(channel) answers the exec request."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    server = _ExecServer()

    def run():
        conn, _ = sock.accept()
        transport = paramiko.Transport(conn)
        transport.add_server_key(host_key)
        try:
            transport.start_server(server=server)
            channel = transport.accept(10)
            if channel is not None and server.got_exec.wait(10):
                respond(channel)
            transport.join(5)
        except Exception:
            pass
        finally:
            transport.close()
            sock.close()

    threading.Thread(target=run, daemon=True).start()
    return server, sock.getsockname()[1]


def _private_pem():
    return ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption()).decode()


def _point_bot_at(monkeypatch, port, host_key):
    monkeypatch.setattr(bot, "SSH_HOST", "127.0.0.1")
    monkeypatch.setattr(bot, "SSH_PORT", port)
    monkeypatch.setattr(bot, "SSH_KEY", _private_pem())
    monkeypatch.setattr(bot, "_ssh_host_key", host_key)


def test_ssh_run_returns_output_and_exit_status(monkeypatch):
    def respond(channel):
        channel.sendall(b"hello\n")
        channel.sendall_stderr(b"warn\n")
        channel.send_exit_status(3)
        channel.close()

    host_key = _new_key()
    server, port = _serve_exec(host_key, respond)
    _point_bot_at(monkeypatch, port, host_key)
    assert bot._ssh_run("echo hello") == (3, "hello\n", "warn\n")
    assert server.command == "echo hello"


def test_ssh_run_gives_up_on_a_stuck_command(monkeypatch):
    release = threading.Event()
    host_key = _new_key()
    server, port = _serve_exec(host_key, lambda channel: release.wait(20))
    _point_bot_at(monkeypatch, port, host_key)
    monkeypatch.setattr(bot, "SSH_CMD_TIMEOUT", 0.5)
    try:
        rc, out, err = bot._ssh_run("sleep forever")
    finally:
        release.set()
    assert rc == 1 and out == "" and err.startswith("ssh error")


def test_ssh_run_refuses_a_server_with_the_wrong_host_key(monkeypatch):
    server, port = _serve_exec(_new_key(), lambda channel: channel.close())
    _point_bot_at(monkeypatch, port, _new_key())
    rc, out, err = bot._ssh_run("echo hello")
    assert rc == 1 and err.startswith("ssh error") and server.command is None


def test_ssh_run_without_a_key_does_not_connect(monkeypatch):
    monkeypatch.setattr(bot, "SSH_KEY", "")
    assert bot._ssh_run("true") == (1, "", "SSH_KEY not configured")


# --- token lookup when the server cannot be reached ---------------------------

def test_lookup_path_tells_unknown_token_from_unreachable_server(monkeypatch):
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: (0, "", ""))
    assert bot._lookup_path("abc") is None
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: (2, "", ""))  # queue file missing
    assert bot._lookup_path("abc") is None
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: (1, "", "ssh error: host key mismatch"))
    with pytest.raises(bot.ServerUnavailable, match="host key mismatch"):
        bot._lookup_path("abc")


def test_lookup_path_drops_non_ascii_token_characters(monkeypatch):
    seen = []
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: (seen.append(cmd), (0, "", ""))[1])
    bot._lookup_path("a\u00b2\u00e9b1")
    assert '$1=="ab1"' in seen[0]


def test_rename_handlers_report_an_unreachable_server(monkeypatch):
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: (1, "", "ssh error: timed out"))
    alerts = []

    class Callback:
        data = "rn:tok123"
        from_user = SimpleNamespace(id=111)
        message = None

        async def answer(self, text=None, **k):
            alerts.append(text)

    class Client:
        async def send_message(self, *a, **k):
            pytest.fail("no prompt should be sent")

    asyncio.run(bot.on_rename_button(Client(), Callback()))
    assert alerts == ["Can't reach the media server: ssh error: timed out"]
    assert len(alerts[0]) <= 200  # Telegram's limit for callback alerts

    msg = FakeMessage("New name", reply_to=SimpleNamespace(text="x\nrn-token:tok123"))
    asyncio.run(bot.on_rename_reply(None, msg))
    assert msg.shown() == ["⚠️ Can't reach the media server: ssh error: timed out"]


# --- SSH without SSH_HOST_KEY: trust on first use -----------------------------

def test_without_pinned_key_first_host_key_is_remembered(monkeypatch, capsys):
    def respond(channel):
        channel.sendall(b"ok\n")
        channel.send_exit_status(0)
        channel.close()

    real_key, other_key = _new_key(), _new_key()

    server, port = _serve_exec(real_key, respond)
    _point_bot_at(monkeypatch, port, None)
    assert bot._ssh_run("true") == (0, "ok\n", "")
    assert bot._ssh_host_key == real_key
    # The accepted key is logged in the exact form SSH_HOST_KEY expects.
    logged = capsys.readouterr().out
    assert f"ssh-ed25519 {real_key.get_base64()}" in logged
    assert bot._parse_host_key(logged.split("SSH_HOST_KEY to: ")[1]) == real_key

    # Same server again: fine.
    server, port = _serve_exec(real_key, respond)
    monkeypatch.setattr(bot, "SSH_PORT", port)
    assert bot._ssh_run("true") == (0, "ok\n", "")

    # A different key later in the same process: refused before any command.
    server, port = _serve_exec(other_key, respond)
    monkeypatch.setattr(bot, "SSH_PORT", port)
    rc, out, err = bot._ssh_run("true")
    assert rc == 1 and err.startswith("ssh error") and server.command is None
    assert bot._ssh_host_key == real_key


def test_trust_first_policy_rejects_a_second_key():
    policy = bot._TrustFirstKeyPolicy()
    first, second = _new_key(), _new_key()
    saved = bot._ssh_host_key
    try:
        bot._ssh_host_key = None
        policy.missing_host_key(None, "host", first)
        policy.missing_host_key(None, "host", first)
        with pytest.raises(paramiko.BadHostKeyException):
            policy.missing_host_key(None, "host", second)
    finally:
        bot._ssh_host_key = saved


# --- rename commands run for real (in a local shell instead of over SSH) --------

def _local_shell(cmd):
    import subprocess
    r = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, timeout=10)
    return (r.returncode, r.stdout, r.stderr)


@pytest.fixture
def media(monkeypatch, tmp_path):
    """A media folder with one queued file; the bot's commands run in a local shell."""
    movie = tmp_path / "Movies" / "old name.mkv"
    movie.parent.mkdir()
    movie.write_text("x")
    queue = tmp_path / "queue's file.tsv"
    queue.write_text(f"other1\t/somewhere/else.mkv\ntok123\t{movie}\n")
    monkeypatch.setattr(bot, "RENAME_QUEUE", str(queue))
    monkeypatch.setattr(bot, "_ssh_run", _local_shell)
    return movie.parent


def test_file_can_be_renamed_again_from_the_same_button(media):
    path = bot._lookup_path("tok123")
    assert path == str(media / "old name.mkv")
    assert bot._do_rename(path, "Haet (1995)", "tok123") == (True, "Haet (1995).mkv")

    # The token now leads to the renamed file, so the typo can be fixed.
    path = bot._lookup_path("tok123")
    assert path == str(media / "Haet (1995).mkv")
    awkward = "It's $HOME `Heat` (1995)"
    assert bot._do_rename(path, awkward, "tok123") == (True, awkward + ".mkv")
    assert bot._lookup_path("tok123") == str(media / (awkward + ".mkv"))
    assert sorted(p.name for p in media.iterdir()) == [awkward + ".mkv"]
    # Other tokens are untouched.
    assert bot._lookup_path("other1") == "/somewhere/else.mkv"
    assert bot._lookup_path("nosuch") is None


def test_rename_never_overwrites_and_reports_a_missing_source(media):
    (media / "taken.mkv").write_text("keep me")
    old = str(media / "old name.mkv")
    assert bot._do_rename(old, "taken", "tok123") == (False, "source missing or target already exists")
    assert (media / "taken.mkv").read_text() == "keep me"
    assert bot._lookup_path("tok123") == old  # nothing recorded for a failed rename
    assert bot._do_rename(str(media / "gone.mkv"), "new", "tok123") == (
        False, "source missing or target already exists")


def test_rename_succeeds_even_when_the_queue_cannot_be_updated(media, monkeypatch):
    monkeypatch.setattr(bot, "RENAME_QUEUE", str(media / "no such dir" / "queue.tsv"))
    assert bot._do_rename(str(media / "old name.mkv"), "new", "tok123") == (True, "new.mkv")
    assert (media / "new.mkv").exists()


def test_do_rename_only_records_clean_tokens(monkeypatch):
    seen = []
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: (seen.append(cmd), (0, "OK\n", ""))[1])
    assert bot._do_rename("/m/old.mkv", "new") == (True, "new.mkv")
    assert bot._do_rename("/m/old.mkv", "new", "';!") == (True, "new.mkv")
    assert all(">>" not in cmd for cmd in seen)
    assert bot._do_rename("/m/old.mkv", "new", "ab'1;") == (True, "new.mkv")
    assert seen[-1].endswith(
        "&& printf '%s\\t%s\\n' ab1 /m/new.mkv >> " + bot.shlex.quote(bot.RENAME_QUEUE) + " 2>/dev/null")


def test_rename_reply_reads_the_token_after_an_awkward_file_name(monkeypatch):
    looked_up = []
    monkeypatch.setattr(bot, "_lookup_path", lambda token: looked_up.append(token))
    prompt = ("✏️ Current name:\nrn-token:evil.mkv\n\nReply with the new name "
              "(extension optional).\n⁣rn-token:tok123")
    msg = FakeMessage("New", reply_to=SimpleNamespace(text=prompt))
    asyncio.run(bot.on_rename_reply(None, msg))
    assert looked_up == ["tok123"]


# --- /status details ----------------------------------------------------------

@pytest.mark.parametrize("seconds, expected", [
    (45, "45s"), (60, "1m"), (3599, "59m"), (3 * 3600 + 5 * 60, "3h 05m"),
    (2 * 86400 + 4 * 3600 + 59, "2d 4h"),
    (0, ""), (-1, ""), (8640000, ""), (None, ""), ("soon", ""), (float("nan"), ""),
])
def test_format_eta(seconds, expected):
    assert bot._format_eta(seconds) == expected


@pytest.mark.parametrize("speed, expected", [
    (512, "512 B/s"), (1536, "1.5 KB/s"), (5 * 1024 * 1024, "5.0 MB/s"), (3 * 1024 ** 3, "3.0 GB/s"),
])
def test_format_speed(speed, expected):
    assert bot._format_speed(speed) == expected


def test_format_status_shows_speed_and_eta_for_active_downloads():
    out = bot._format_status([
        {"name": "active", "progress": 0.25, "state": "downloading", "dlspeed": 2 * 1024 * 1024, "eta": 600},
        {"name": "no eta", "progress": 0.5, "state": "downloading", "dlspeed": 100, "eta": 8640000},
        {"name": "stalled", "progress": 0.5, "state": "stalledDL", "dlspeed": 0, "eta": 8640000},
        {"name": "seeding", "progress": 1, "state": "uploading", "dlspeed": 50, "eta": 10},
    ]).splitlines()
    assert out == [
        "📥 active — 25.0% (downloading) · 2.0 MB/s · ETA 10m",
        "📥 no eta — 50.0% (downloading) · 100 B/s",
        "📥 stalled — 50.0% (stalled)",
        "✅ seeding — 100.0% (seeding)",
    ]


def test_format_status_survives_odd_entries():
    out = bot._format_status([None, "x", {"name": "a", "added_on": "yesterday", "dlspeed": "fast"}, {"added_on": None}])
    assert out.splitlines() == ["📥 a — 0.0% (unknown)", "📥 ? — 0.0% (unknown)"]
    assert bot._format_status([None, 3]) == "📭 No torrents in qBittorrent."


# --- messages the bot does not understand ---------------------------------------

def test_unrecognised_text_gets_a_hint_but_only_for_allowed_users():
    msg = FakeMessage("hello there")
    asyncio.run(bot.unrecognised(None, msg))
    assert "/help" in msg.shown()[0]
    msg = FakeMessage("hello there", user_id=999)
    asyncio.run(bot.unrecognised(None, msg))
    assert msg.sent == []


def test_unrecognised_handler_is_registered_last():
    # Pyrogram runs only the first matching handler of a group, so the
    # catch-all must come after every specific one.
    # Registration is queued on the dispatcher's loop; let it happen.
    bot.app.dispatcher.loop.run_until_complete(asyncio.sleep(0))
    handlers = [h.callback for group in bot.app.dispatcher.groups.values() for h in group
                if type(h).__name__ == "MessageHandler"]
    assert handlers[-1] is bot.unrecognised
    assert bot.on_rename_reply in handlers and bot.add_bare_magnet in handlers


def test_ssh_port_must_be_a_number():
    import os
    import subprocess
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", "import bot"], env=dict(os.environ, SSH_PORT="twenty-two"),
                       capture_output=True, text=True, cwd=root)
    assert r.returncode != 0
    assert r.stderr.strip().splitlines()[-1] == "SSH_PORT must be a number"


# --- link validation -----------------------------------------------------------

def test_parse_links():
    magnet = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Name With Spaces"
    assert bot._parse_links(magnet) == ([magnet], None)
    assert bot._parse_links(f"  {magnet} \n\n MAGNET:?xt=1\r\nhttps://example.org/a.torrent\n" + "AB" * 20) == (
        [magnet, "MAGNET:?xt=1", "https://example.org/a.torrent", "AB" * 20], None)
    assert bot._parse_links("nonsense") == (None, "nonsense")
    assert bot._parse_links(magnet + "\nfile:///etc/passwd") == (None, "file:///etc/passwd")
    assert bot._parse_links("g" * 40) == (None, "g" * 40)
    assert bot._parse_links(" \n ") == ([], None)
    assert bot._parse_links(None) == ([], None)


def test_text_that_is_not_a_link_never_reaches_qbittorrent(monkeypatch):
    # Newer qBittorrent versions answer "Ok." to anything, which used to be
    # reported as "Magnet added!".
    monkeypatch.setattr(bot, "get_qb_session", lambda: pytest.fail("must not reach qBittorrent"))
    msg = FakeMessage("/magnet __not__ a <link> " + "x" * 100)
    asyncio.run(bot.add_magnet(None, msg))
    (reply,) = msg.shown()
    assert reply.startswith("⚠️ That doesn't look like a magnet link: __not__ a <link> x")
    assert len(reply) < 200


def test_several_links_are_added_in_one_request(monkeypatch):
    session = _AddSession()
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    a, b = "magnet:?xt=urn:btih:" + "a" * 40, "magnet:?xt=urn:btih:" + "b" * 40
    msg = FakeMessage(f"{a}\n{b}\n")
    asyncio.run(bot.add_bare_magnet(None, msg))
    assert msg.shown() == ["✅ 2 links added!"]
    assert session.posted == [{"urls": f"{a}\n{b}"}]


# --- SSH_KEY formats -------------------------------------------------------------

def _pem_of(key):
    import io
    buf = io.StringIO()
    key.write_private_key(buf)
    return buf.getvalue()


def test_load_private_key_accepts_ecdsa_and_mangled_env_values():
    ecdsa = paramiko.ECDSAKey.generate()
    assert bot._load_private_key(_pem_of(ecdsa)) == ecdsa
    ed = _private_pem()
    expected = bot._load_private_key(ed)
    assert isinstance(expected, paramiko.Ed25519Key)
    # One line with literal "\n", CRLF line ends, and a stripped final newline.
    for mangled in (ed.replace("\n", "\\n"), ed.replace("\n", "\r\n"), "  " + ed.strip()):
        assert bot._load_private_key(mangled) == expected
    assert bot._load_private_key("not a key") is None
    assert bot._load_private_key("") is None


def test_blank_ssh_key_counts_as_not_configured(monkeypatch):
    monkeypatch.setattr(bot, "SSH_KEY", " \n")
    assert bot._ssh_run("true") == (1, "", "SSH_KEY not configured")


# --- button answers that Telegram no longer accepts -----------------------------

def test_rename_prompt_is_still_sent_when_the_button_answer_expired(monkeypatch, capsys):
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: (0, "/m/old.mkv\n", ""))
    sent = []

    class Client:
        async def send_message(self, chat_id, text, **kwargs):
            sent.append((chat_id, text))

    class Callback:
        data = "rn:tok123"
        from_user = SimpleNamespace(id=111)
        message = None

        async def answer(self, *a, **k):
            raise RuntimeError("QUERY_ID_INVALID")

    asyncio.run(bot.on_rename_button(Client(), Callback()))
    assert len(sent) == 1 and sent[0][0] == 111 and "old.mkv" in sent[0][1]
    assert "could not answer callback query: RuntimeError" in capsys.readouterr().out


# --- replies that are not rename answers ----------------------------------------

def test_reply_to_an_ordinary_message_is_not_silently_dropped(monkeypatch):
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: pytest.fail("must not reach SSH"))
    session = _AddSession()
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    link = "magnet:?xt=urn:btih:" + "b" * 40
    # Replying to, say, an earlier "Failed" message with the link again.
    for earlier in (SimpleNamespace(text="❌ Failed to add magnet: HTTP 502"), SimpleNamespace(text=None)):
        msg = FakeMessage(link, reply_to=earlier)
        asyncio.run(bot.on_rename_reply(None, msg))
        assert msg.shown() == ["✅ Magnet added!"]
    assert session.posted == [{"urls": link}] * 2

    msg = FakeMessage("thanks", reply_to=SimpleNamespace(text="✅ Magnet added!"))
    asyncio.run(bot.on_rename_reply(None, msg))
    assert msg.shown() == [bot.UNRECOGNISED_TEXT]
    assert len(session.posted) == 2


def test_rename_reply_without_a_sender_is_ignored(monkeypatch):
    monkeypatch.setattr(bot, "_ssh_run", lambda cmd: pytest.fail("must not reach SSH"))
    msg = FakeMessage("New name", reply_to=SimpleNamespace(text="x\nrn-token:abc"))
    msg.from_user = None
    asyncio.run(bot.on_rename_reply(None, msg))
    assert msg.sent == []


# --- /status: name filter and totals --------------------------------------------

def test_format_status_filters_by_name():
    torrents = [{"name": "Ubuntu.24.04.Desktop", "progress": 1, "state": "uploading"},
                {"name": "debian-13-netinst", "progress": 0.5, "state": "downloading"}]
    assert bot._format_status(torrents, query="DESKTOP ubuntu").splitlines() == \
        ["✅ Ubuntu.24.04.Desktop — 100.0% (seeding)"]
    assert len(bot._format_status(torrents, query="  ").splitlines()) == 2
    assert bot._format_status(torrents, query="fedora") == "🔍 No torrents match: fedora"
    assert bot._format_status(torrents, query="x" * 500).endswith("x" * 60 + "…")
    # An empty client is reported as such, whatever was searched for.
    assert bot._format_status([], query="fedora") == "📭 No torrents in qBittorrent."


@pytest.mark.parametrize("size, expected", [
    (0, "0 B"), (1023, "1023 B"), (1536, "1.5 KB"), (5 * 1024 ** 3, "5.0 GB"), (3 * 1024 ** 4, "3.0 TB"),
    (2000 * 1024 ** 4, "2000.0 TB"),
])
def test_format_size(size, expected):
    assert bot._format_size(size) == expected


def test_format_totals():
    state = {"dl_info_speed": 1536, "up_info_speed": 0, "free_space_on_disk": 5 * 1024 ** 3}
    assert bot._format_totals(state) == "⬇️ 1.5 KB/s · ⬆️ 0 B/s · 💾 5.0 GB free"
    assert bot._format_totals({"free_space_on_disk": 0}) == "💾 0 B free"
    assert bot._format_totals({"dl_info_speed": "fast", "free_space_on_disk": None}) == "⬇️ 0 B/s · ⬆️ 0 B/s"
    for odd in (None, [], "x", {}, {"free_space_on_disk": True}, {"free_space_on_disk": -1},
                {"free_space_on_disk": float("nan")}):
        assert bot._format_totals(odd) == ""


class _StatusSession:
    """torrents/info plus a configurable sync/maindata reply."""
    def __init__(self, maindata):
        self.maindata, self.calls = maindata, []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url.replace("http://qb.invalid", ""), kwargs.get("params")))
        r = FakeResponse(200, "")
        if url.endswith("/torrents/info"):
            r.json = lambda: [{"name": "Ubuntu", "progress": 1, "state": "uploading"},
                              {"name": "Debian", "progress": 1, "state": "uploading"}]
        elif isinstance(self.maindata, Exception):
            raise self.maindata
        else:
            r.json = lambda: self.maindata
        return r


def test_status_filters_by_name_and_appends_totals(monkeypatch):
    session = _StatusSession({"rid": 1, "server_state": {"dl_info_speed": 0, "up_info_speed": 2048,
                                                         "free_space_on_disk": 1024 ** 4}})
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    msg = FakeMessage("/status  ubu")
    asyncio.run(bot.status(None, msg))
    assert msg.shown() == ["✅ Ubuntu — 100.0% (seeding)\n\n⬇️ 0 B/s · ⬆️ 2.0 KB/s · 💾 1.0 TB free"]
    assert session.calls == [("GET", "/api/v2/torrents/info", None),
                             ("GET", "/api/v2/sync/maindata", {"rid": 0})]


@pytest.mark.parametrize("maindata", [OSError("boom"), [], {"server_state": None}, {}, "nope"])
def test_status_still_answers_when_totals_are_unavailable(monkeypatch, maindata, capsys):
    monkeypatch.setattr(bot, "get_qb_session", lambda: _StatusSession(maindata))
    msg = FakeMessage("/status")
    asyncio.run(bot.status(None, msg))
    assert msg.shown() == ["✅ Ubuntu — 100.0% (seeding)\n✅ Debian — 100.0% (seeding)"]


# --- /status: readable states ---------------------------------------------------

@pytest.mark.parametrize("state, progress, expected", [
    ("pausedDL", 0.5, "⏸ t — 50.0% (paused)"),
    ("stoppedDL", 0.5, "⏸ t — 50.0% (paused)"),      # qBittorrent 5 name
    ("stoppedUP", 1, "✅ t — 100.0% (done)"),
    ("metaDL", 0, "📥 t — 0.0% (fetching metadata)"),
    ("error", 0.5, "⚠️ t — 50.0% (error)"),
    ("missingFiles", 1, "⚠️ t — 100.0% (files missing)"),
    ("somethingNew", 0.5, "📥 t — 50.0% (somethingNew)"),  # unknown states pass through
    (None, 0.5, "📥 t — 50.0% (None)"),
    (["odd"], 0.5, "📥 t — 50.0% (['odd'])"),
])
def test_format_status_uses_readable_states(state, progress, expected):
    assert bot._format_status([{"name": "t", "progress": progress, "state": state}]) == expected


# --- /delete --------------------------------------------------------------------

HASH_A, HASH_B = "a" * 40, "B" * 40


class _DeleteSession:
    """A tiny qBittorrent: torrents/info (with the hashes filter) and torrents/delete."""
    def __init__(self, torrents=None, delete_status=200):
        self.torrents = torrents if torrents is not None else [
            {"hash": HASH_A, "name": "Ubuntu __24.04__ <iso>"}, {"hash": HASH_B, "name": "Ubuntu 22.04"},
            {"hash": "short", "name": "Fedora"}, "junk"]
        self.delete_status, self.deleted = delete_status, []

    def request(self, method, url, params=None, data=None, **kwargs):
        path = url.replace("http://qb.invalid", "")
        if (method, path) == ("GET", "/api/v2/torrents/info"):
            wanted = (params or {}).get("hashes")
            r = FakeResponse(200, "")
            r.json = lambda: [t for t in self.torrents
                              if wanted is None or (isinstance(t, dict) and t["hash"] == wanted)]
            return r
        assert (method, path) == ("POST", "/api/v2/torrents/delete")
        self.deleted.append(data)
        return FakeResponse(self.delete_status, "")


class FakeKeyboardMessage(FakeMessage):
    async def reply(self, text, parse_mode=None, reply_markup=None, **kwargs):
        self.markup = reply_markup
        return await super().reply(text, parse_mode=parse_mode)


class _DeleteCallback:
    def __init__(self, data, user_id=111, with_message=True):
        self.data, self.from_user = data, SimpleNamespace(id=user_id)
        self.alerts, self.edits = [], []
        self.message = SimpleNamespace(edit_text=self._edit) if with_message else None

    async def _edit(self, text, **kwargs):
        assert "reply_markup" not in kwargs  # the buttons must go away
        self.edits.append(text)

    async def answer(self, text=None, **k):
        self.alerts.append(text)


def test_delete_asks_before_removing_anything(monkeypatch):
    session = _DeleteSession()
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    msg = FakeKeyboardMessage("/delete ubuntu 24.04")
    asyncio.run(bot.delete_command(None, msg))
    assert msg.shown() == ["Remove this torrent?\nUbuntu __24.04__ <iso>"]
    buttons = [row[0].callback_data for row in msg.markup.inline_keyboard]
    assert buttons == [f"del:k:{HASH_A}", f"del:f:{HASH_A}", f"del:x:{HASH_A}"]
    assert all(len(b.encode()) <= 64 for b in buttons)  # Telegram's limit
    assert session.deleted == []


def test_delete_needs_exactly_one_match(monkeypatch):
    session = _DeleteSession()
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    for text, expected in (
        ("/delete", "Usage: /delete <part of the torrent's name>"),
        ("/delete debian", "🔍 No torrents match: debian"),
        # A torrent without a usable id cannot be removed by a button.
        ("/delete fedora", "🔍 No torrents match: fedora"),
        ("/delete ubuntu", "2 torrents match. Add more words so that only one does:\n"
                           "• Ubuntu __24.04__ <iso>\n• Ubuntu 22.04"),
    ):
        msg = FakeKeyboardMessage(text)
        asyncio.run(bot.delete_command(None, msg))
        assert msg.shown() == [expected]
        assert not hasattr(msg, "markup") or msg.markup is None
    assert session.deleted == []


def test_delete_lists_at_most_ten_matches(monkeypatch):
    session = _DeleteSession([{"hash": f"{i:040x}", "name": f"show e{i}"} for i in range(13)])
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    msg = FakeKeyboardMessage("/delete show")
    asyncio.run(bot.delete_command(None, msg))
    lines = msg.shown()[0].splitlines()
    assert len(lines) == 12 and lines[-1] == "…and 3 more"


@pytest.mark.parametrize("action, flag, outcome", [
    ("k", "false", "Its files were kept."), ("f", "true", "Its files were deleted.")])
def test_delete_buttons_remove_the_torrent(monkeypatch, action, flag, outcome):
    session = _DeleteSession()
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    cq = _DeleteCallback(f"del:{action}:{HASH_A}")
    asyncio.run(bot.on_delete_button(None, cq))
    assert session.deleted == [{"hashes": HASH_A, "deleteFiles": flag}]
    assert cq.edits == [f"🗑 Removed: Ubuntu __24.04__ <iso>\n{outcome}"]
    assert cq.alerts == [None]


def test_delete_cancel_and_stale_buttons_remove_nothing(monkeypatch):
    session = _DeleteSession()
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    cq = _DeleteCallback(f"del:x:{HASH_A}")
    asyncio.run(bot.on_delete_button(None, cq))
    assert cq.edits == ["Cancelled — nothing was removed."]

    # The torrent has gone in the meantime (or was removed by the first press).
    cq = _DeleteCallback("del:f:" + "c" * 40)
    asyncio.run(bot.on_delete_button(None, cq))
    assert cq.edits == ["⚠️ That torrent is no longer in qBittorrent."]
    assert session.deleted == []


@pytest.mark.parametrize("data", ["del:", "del:f:", "del:f:all", "del:z:" + "a" * 40, "del:f:" + "a" * 39,
                                  "del:f:" + "a" * 40 + "|" + "b" * 40, "del:f:" + "a" * 40 + ":x",
                                  "del:f:" + "g" * 40, b"del:f:" + b"a" * 40])
def test_delete_button_rejects_malformed_data(monkeypatch, data):
    monkeypatch.setattr(bot, "get_qb_session", lambda: pytest.fail("must not reach qBittorrent"))
    cq = _DeleteCallback(data)
    asyncio.run(bot.on_delete_button(None, cq))
    assert cq.alerts == ["That button is no longer valid."] and cq.edits == []


def test_delete_is_only_for_the_allowlist(monkeypatch):
    monkeypatch.setattr(bot, "get_qb_session", lambda: pytest.fail("must not reach qBittorrent"))
    msg = FakeKeyboardMessage("/delete ubuntu", user_id=999)
    asyncio.run(bot.delete_command(None, msg))
    assert msg.sent == []
    cq = _DeleteCallback(f"del:f:{HASH_A}", user_id=999)
    asyncio.run(bot.on_delete_button(None, cq))
    assert cq.alerts == ["Not allowed"] and cq.edits == []


def test_delete_reports_failures(monkeypatch, capsys):
    session = _DeleteSession(delete_status=500)
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    cq = _DeleteCallback(f"del:k:{HASH_A}")
    asyncio.run(bot.on_delete_button(None, cq))
    assert cq.edits == ["❌ Could not remove Ubuntu __24.04__ <iso>: HTTP 500"]

    monkeypatch.setattr(bot, "get_qb_session", lambda: None)
    cq = _DeleteCallback(f"del:k:{HASH_A}")
    asyncio.run(bot.on_delete_button(None, cq))
    assert cq.edits == ["⚠️ Could not reach qBittorrent; nothing was removed."]
    msg = FakeKeyboardMessage("/delete ubuntu")
    asyncio.run(bot.delete_command(None, msg))
    assert msg.shown() == ["⚠️ Failed to fetch info."]


def test_delete_ignores_a_server_that_returns_the_wrong_torrent(monkeypatch):
    # A WebUI that ignored the hashes filter must not get a different torrent removed.
    class Session(_DeleteSession):
        def request(self, method, url, params=None, **kwargs):
            return super().request(method, url, params=None, **kwargs)

    session = Session([{"hash": HASH_B, "name": "other"}])
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    cq = _DeleteCallback(f"del:f:{HASH_A}")
    asyncio.run(bot.on_delete_button(None, cq))
    assert cq.edits == ["⚠️ That torrent is no longer in qBittorrent."] and session.deleted == []


def test_delete_result_is_sent_when_the_button_message_is_gone(monkeypatch):
    monkeypatch.setattr(bot, "get_qb_session", lambda: _DeleteSession())
    sent = []

    class Client:
        async def send_message(self, chat_id, text, **kwargs):
            sent.append((chat_id, text))

    asyncio.run(bot.on_delete_button(Client(), _DeleteCallback(f"del:x:{HASH_A}", with_message=False)))
    assert sent == [(111, "Cancelled — nothing was removed.")]


def test_delete_command_is_registered_before_the_catch_alls():
    bot.app.dispatcher.loop.run_until_complete(asyncio.sleep(0))
    handlers = [h.callback for group in bot.app.dispatcher.groups.values() for h in group
                if type(h).__name__ == "MessageHandler"]
    assert handlers.index(bot.delete_command) < handlers.index(bot.on_rename_reply) < handlers.index(bot.unrecognised)


def test_client_waits_out_short_rate_limits():
    assert bot.app.sleep_threshold == 60


# --- links pasted without /magnet ------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("magnet:?xt=urn:btih:abc", True),
    ("A" * 40, True),
    ("https://example.org/files/ubuntu.torrent", True),
    ("HTTP://example.org/a.TORRENT?key=1#frag", True),
    ("https://example.org/a.torrent\n\n" + "b" * 40 + "\nmagnet:?xt=1", True),
    # A magnet link first keeps its precise error message for the bad line.
    ("magnet:?xt=1\nnot a link", True),
    ("https://example.org/page.html", False),
    ("https://example.org/?file=a.torrent", False),
    ("https://example.org/a.torrent and more", False),
    ("https://example.org/a.torrent\nhello", False),
    ("a" * 39, False), ("g" * 40, False), ("ftp://example.org/a.torrent", False),
    ("", False), ("  \n ", False), (None, False),
])
def test_bare_links_are_recognised(text, expected):
    assert bot._is_bare_magnet(None, None, SimpleNamespace(text=text)) is expected


def test_bare_torrent_address_is_queued(monkeypatch):
    session = _AddSession()
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    msg = FakeMessage(" https://example.org/a.torrent\n")
    asyncio.run(bot.add_bare_magnet(None, msg))
    assert msg.shown() == ["✅ Magnet added!"]
    assert session.posted == [{"urls": "https://example.org/a.torrent"}]


# --- /pause and /resume -----------------------------------------------------------

class _PauseSession(_DeleteSession):
    """qBittorrent that only knows one generation of the pause/resume endpoints."""
    def __init__(self, known, status=200):
        super().__init__()
        self.known, self.status, self.posts = known, status, []

    def request(self, method, url, params=None, data=None, **kwargs):
        path = url.replace("http://qb.invalid/api/v2/torrents/", "")
        if method == "GET":
            return super().request(method, url, params=params, data=data, **kwargs)
        self.posts.append((path, data))
        return FakeResponse(self.status if path in self.known else 404, "")


@pytest.mark.parametrize("known, handler, text, posts, reply", [
    (("stop", "start"), "pause_command", "/pause", [("stop", {"hashes": "all"})], "⏸ Paused all torrents."),
    (("pause", "resume"), "pause_command", "/pause",
     [("stop", {"hashes": "all"}), ("pause", {"hashes": "all"})], "⏸ Paused all torrents."),
    (("stop", "start"), "resume_command", "/resume", [("start", {"hashes": "all"})], "▶️ Resumed all torrents."),
    (("pause", "resume"), "resume_command", "/resume  ubuntu",
     [("start", {"hashes": HASH_A + "|" + HASH_B}), ("resume", {"hashes": HASH_A + "|" + HASH_B})],
     "▶️ Resumed:\n• Ubuntu __24.04__ <iso>\n• Ubuntu 22.04"),
    (("stop", "start"), "pause_command", "/pause 24.04", [("stop", {"hashes": HASH_A})],
     "⏸ Paused:\n• Ubuntu __24.04__ <iso>"),
    # Nothing matches, or only a torrent without a usable id: no request at all.
    (("stop", "start"), "pause_command", "/pause debian", [], "🔍 No torrents match: debian"),
    (("stop", "start"), "pause_command", "/pause fedora", [], "🔍 No torrents match: fedora"),
    ((), "pause_command", "/pause", [("stop", {"hashes": "all"}), ("pause", {"hashes": "all"})],
     "❌ Failed: HTTP 404"),
])
def test_pause_and_resume(monkeypatch, known, handler, text, posts, reply):
    session = _PauseSession(known)
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    msg = FakeMessage(text)
    asyncio.run(getattr(bot, handler)(None, msg))
    assert session.posts == posts
    assert msg.shown() == [reply]


def test_pause_does_not_retry_real_failures_and_respects_the_allowlist(monkeypatch, capsys):
    session = _PauseSession(("stop", "start"), status=500)
    monkeypatch.setattr(bot, "get_qb_session", lambda: session)
    msg = FakeMessage("/pause")
    asyncio.run(bot.pause_command(None, msg))
    assert session.posts == [("stop", {"hashes": "all"})] and msg.shown() == ["❌ Failed: HTTP 500"]

    monkeypatch.setattr(bot, "get_qb_session", lambda: None)
    for text, reply in (("/resume", "❌ Failed: could not reach or log in to qBittorrent"),
                        ("/resume x", "⚠️ Failed to fetch info.")):
        msg = FakeMessage(text)
        asyncio.run(bot.resume_command(None, msg))
        assert msg.shown() == [reply]

    monkeypatch.setattr(bot, "get_qb_session", lambda: pytest.fail("must not reach qBittorrent"))
    for handler in (bot.pause_command, bot.resume_command):
        msg = FakeMessage("/pause", user_id=999)
        asyncio.run(handler(None, msg))
        assert msg.sent == []


def test_pause_and_resume_are_registered_before_the_catch_alls():
    bot.app.dispatcher.loop.run_until_complete(asyncio.sleep(0))
    handlers = [h.callback for group in bot.app.dispatcher.groups.values() for h in group
                if type(h).__name__ == "MessageHandler"]
    for h in (bot.pause_command, bot.resume_command):
        assert handlers.index(h) < handlers.index(bot.on_rename_reply)
