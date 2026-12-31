# tg-torrent 🤖


A Telegram bot that lets you add torrents to your qBittorrent instance remotely — send a magnet link or `.torrent` file and it gets queued instantly.

## Features

- `/magnet <link>` — add a magnet link to qBittorrent (or just paste the link on its own; several links, one per line, are added together). A web address ending in `.torrent` or a bare 40-character info hash can be pasted the same way
- Send a `.torrent` file directly — auto-uploaded
- `/status` — list torrents with progress (unfinished downloads first) and a readable state (paused, stalled, seeding, error…), plus speed and time left for active downloads
- `/status <words>` — only torrents whose name contains those words; every `/status` reply ends with the overall download/upload speed and the free disk space qBittorrent reports
- `/pause` and `/resume` — pause or resume every torrent, or only those whose name contains the words that follow (works with qBittorrent 4 and 5)
- `/delete <words>` — remove the one torrent whose name contains those words. The bot shows the torrent and asks first, with buttons to keep or delete its files, or cancel
- `/ping` — health check
- `/help` — list the commands
- Rename button — rename a finished, sorted media file on the server over SSH (optional, see below); the same button keeps working after a rename, so a typo can be fixed
- User allowlist to restrict access

## Deployment

Deployed on [Koyeb](https://koyeb.com) as a containerized service using Docker.

### Environment Variables

| Variable | Description |
|----------|-------------|
| `BOT_TOKEN` | Telegram bot token from @BotFather |
| `API_ID` | Telegram API ID from my.telegram.org |
| `API_HASH` | Telegram API Hash from my.telegram.org |
| `QB_URL` | qBittorrent Web UI URL |
| `QB_USERNAME` | qBittorrent username |
| `QB_PASSWORD` | qBittorrent password |
| `ALLOWED_USERS` | **Required.** Comma-separated Telegram user IDs allowed to use the bot; the bot refuses to start without it |
| `CHAT_ID` | Primary chat/user ID (not read by `bot.py` itself) |
| `CF_ACCESS_CLIENT_ID` | Cloudflare Access service-token ID, when the WebUI is behind Cloudflare Access |
| `CF_ACCESS_CLIENT_SECRET` | Cloudflare Access service-token secret (pair of the above) |

#### Rename over SSH (optional)

The Rename button (attached to notifications sent by the server's sort hook) renames a media file on the server over SSH. It is only active when `SSH_KEY` is set.

| Variable | Description |
|----------|-------------|
| `SSH_HOST` / `SSH_PORT` / `SSH_USER` | SSH server, port (default `22`) and login user |
| `SSH_KEY` | Private key contents (Ed25519, RSA or ECDSA, PEM/OpenSSH format). A key pasted as one line with literal `\n` between its lines is accepted too |
| `SSH_HOST_KEY` | **Recommended.** The server's public host key, e.g. `ssh-ed25519 AAAA...`. When set, the bot refuses to connect to a server presenting any other key. Without it the bot trusts whatever key it sees on its first connection after each start (and only that key until it restarts), and logs that key so you can check it and pin it here |
| `RENAME_ROOTS` | **Recommended.** Colon-separated list of directories (e.g. `/srv/media/Movies:/srv/media/TV`). When set, only files inside them can be renamed; without it any path found in the queue file is accepted |
| `RENAME_QUEUE` | Path on the server of the token → file path queue written by the sort hook. Tab-separated `token<TAB>path` lines; after a rename the bot appends a line with the file's new path, and the last line for a token wins |

The bot logs the key it saw (`... set SSH_HOST_KEY to: ssh-ed25519 AAAA...`) the first time the rename feature is used; compare it with the server's real key before pinning it. You can also get the value for `SSH_HOST_KEY` from a machine that already trusts the server (`ssh-keygen -F your-ssh-host`) or on the server itself (`cat /etc/ssh/ssh_host_ed25519_key.pub`), and paste the `ssh-ed25519 AAAA...` part.

### Run with Docker

```bash
docker build -t tg-torrent .
docker run -d \
  -e BOT_TOKEN=your_token \
  -e API_ID=your_api_id \
  -e API_HASH=your_api_hash \
  -e QB_URL=https://your-qbittorrent-url \
  -e QB_USERNAME=admin \
  -e QB_PASSWORD=your_password \
  -e ALLOWED_USERS=123456789 \
  -p 8000:8000 \
  tg-torrent
```

## Stack

- [Pyrogram](https://pyrogram.org) — Telegram MTProto client
- [Flask](https://flask.palletsprojects.com) — lightweight HTTP server for health checks
- [cloudscraper](https://github.com/VeNoMouS/cloudscraper) — qBittorrent session management
- [Paramiko](https://www.paramiko.org) — SSH for the rename feature
- Python 3.11

## Development

```bash
pip install -r requirements-dev.txt
python -m pytest
```

The tests import `bot.py` with dummy credentials and never contact Telegram or qBittorrent.
