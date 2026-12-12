# CastCharm

A self-hosted podcast manager with a clean web UI. Subscribe to RSS feeds, auto-download episodes, track playback, and manage your library — all from a single Docker container.

**[castcharm.org](https://www.castcharm.org)** · [Installation guide](https://www.castcharm.org/install.html) · [Android app](https://www.castcharm.org/android.html) · [Android source](https://github.com/CastCharm/castcharm-android)

[![Version](https://img.shields.io/github/v/tag/CastCharm/castcharm?label=version&cacheSeconds=3600)](https://github.com/CastCharm/castcharm/tags)
![License](https://img.shields.io/github/license/CastCharm/castcharm?cacheSeconds=3600)
![Docker Image](https://img.shields.io/github/actions/workflow/status/CastCharm/castcharm/docker.yml?label=docker%20build)
[![Issues](https://img.shields.io/github/issues/CastCharm/castcharm)](https://github.com/CastCharm/castcharm/issues)
---

## Features

- **Feed management** — subscribe via RSS URL or add offline/manual feeds
- **Auto-download** — automatically download new episodes, with per-feed overrides and a keep-latest-N cleanup option
- **Playback tracking** — remembers position, marks episodes played, backlog stats
- **ID3 tagging** — write metadata to MP3 files with configurable field mappings
- **Clean RSS** — generates clean RSS feeds for use with podcast apps
- **Search** — full-text search across all episodes
- **Stats** — library-wide and per-feed statistics with charts
- **Themes** — 20+ built-in colour themes
- **Users** — optional login with per-account libraries, listening progress and settings; share a podcast with someone and choose what they may touch; an admin manages accounts (see [docs/users.html](https://castcharm.github.io/castcharm/users.html))
- **API** — full REST API with Swagger docs at `/api/docs`, usable by external clients via API keys

---

## Quick Start

```bash
# 1. Download the compose file
curl -O https://raw.githubusercontent.com/CastCharm/castcharm/main/docker-compose.yml

# 2. (Optional) configure paths and port
cp .env.example .env
$EDITOR .env

# 3. Start
docker compose up -d
```

Open **http://localhost:8000** — the setup wizard will guide you through initial configuration.

---

## Configuration

All configuration is done via environment variables (or a `.env` file next to `docker-compose.yml`). Most people only need these three:

| Variable | Default | Description |
|---|---|---|
| `PORT` | `8000` | Host port to expose |
| `DATA_PATH` | `./data` | Host path for the SQLite database and app state |
| `DOWNLOAD_PATH` | `./downloads` | Host path for downloaded audio files |

The `DATABASE_URL`, `DEFAULT_DOWNLOAD_PATH`, and `CLEAN_RSS_PATH` variables inside the container are set automatically by `docker-compose.yml` and don't normally need to be changed.

### Advanced options

Skip this unless you're running behind a reverse proxy in another container, sharing the downloads folder with other apps or a NAS, or building your own image.

| Variable | Default | Description |
|---|---|---|
| `CASTCHARM_TRUSTED_PROXIES` | *(empty)* | Comma-separated IPs or ranges (e.g. `172.18.0.5`, `172.16.0.0/12`) allowed to set `X-Forwarded-For`. Only `127.0.0.1` and `::1` are trusted by default. See [Running behind a reverse proxy](#running-behind-a-reverse-proxy). |
| `CASTCHARM_MAX_DOWNLOAD_MB` | `4096` | Largest single episode file the server will download, in MB. |
| `CASTCHARM_MIN_FREE_MB` | `1024` | Downloads stop when the download disk would drop below this much free space, in MB. |
| `CASTCHARM_MAX_REDIRECTS` | `20` | How many redirects the server follows for one feed, artwork or episode download. Ad-supported podcasts often pass through several tracking services first. |
| `PUID` / `PGID` | `1000` | User and group IDs the server runs as, and that own `/data` and `/downloads`. Set them to your own user's IDs (`id -u`, `id -g`) when the downloads folder is shared with other apps or lives on a NAS. 0 (root) isn't allowed. Use these rather than Docker's `user:` setting, which CastCharm doesn't support. |
| `APP_VERSION` | `dev` | Version string reported by `/api/status` and shown in the API docs. Set automatically by official container images. |

The login cookie's `Secure` flag is set automatically based on whether the current request came in over HTTPS — no configuration needed for either plain-HTTP or HTTPS deployments.

### Running behind a reverse proxy

CastCharm works behind nginx, Caddy, Traefik, or any other reverse proxy. It only believes the `X-Forwarded-For` header from addresses you trust, so nobody can pretend to be someone else to dodge the login rate-limit.

From inside the container, a proxy usually doesn't connect from `127.0.0.1`: a proxy in another container connects from its container IP, and one on the Docker host from the Docker network's gateway (often `172.17.0.1`). If CastCharm sees a forwarded request from an address it doesn't trust, it logs that address once ("Ignoring X-Forwarded-For from …"). Put it in `CASTCHARM_TRUSTED_PROXIES`, or the whole Docker range with `172.16.0.0/12`. Until you do, everything still works; the login rate-limit just counts all failed attempts under the proxy's address.

---

## Docker

### Pre-built image (GitHub Container Registry)

```yaml
services:
  castcharm:
    image: ghcr.io/castcharm/castcharm:latest
    container_name: castcharm
    ports:
      - "${PORT:-8000}:8000"
    volumes:
      - ${DATA_PATH:-./data}:/data
      - ${DOWNLOAD_PATH:-./downloads}:/downloads
    environment:
      - DATABASE_URL=sqlite:////data/castcharm.db
      - DEFAULT_DOWNLOAD_PATH=/downloads
      - CLEAN_RSS_PATH=/downloads/clean-rss
    restart: unless-stopped
    security_opt:
      - no-new-privileges:true
```

### Build from source

```bash
git clone https://github.com/CastCharm/castcharm
cd castcharm
docker compose up -d --build
```

---

## API

Everything the web interface does goes through a REST API, and external clients
can use the same endpoints. Interactive reference: **`/api/docs`**.

### Enabling access

External API access is **on by default** — you're asked about it during the setup
wizard, and it can be changed any time under **Settings → External API**. On its
own it grants nothing: a client also needs a key.

To create one, press **Generate new key**, give it a name (e.g. `Android phone`),
and copy the key — it's shown once and never again.

Give each device or script its own key so you can revoke one without disturbing
the rest. The list shows when each key was last used, which is a quick way to tell
whether a client is actually connecting.

Turning the toggle **off** is a kill switch: every key stops working immediately,
including ones held by the mobile app. Keys aren't deleted, so switching it back
on restores all of them.

### Using a key

Send it as either header:

```bash
curl -H "Authorization: Bearer cc_your_key_here" http://localhost:8000/api/feeds
curl -H "X-API-Key: cc_your_key_here"            http://localhost:8000/api/status
```

### Native clients

Apps can enroll themselves instead of asking you to paste a key by hand. After a
normal username/password login, a client may call:

```
POST /api/auth/exchange-key    {"name": "Pixel 9"}
```

which trades the login session for a permanent key. The device then shows up in
the key list like any other client, and revoking it there cuts that device off.
This requires a real login session — a caller holding only an API key cannot
exchange for another one.

### Notes

- **A key has the same power as the account it belongs to** — it can read that
  account's library, change its settings, and delete its downloaded files, and
  nothing another account owns. There are no read-only keys.
- **Keys can't manage keys.** Creating and revoking keys requires a browser
  session, so a leaked key can't mint replacements or hide its own revocation.
  (A device may list and rename the one key it holds, so an app can confirm
  its own enrollment.)
- **Creating keys is a per-account permission** on a server with several
  accounts; admins always have it and can create keys for other (non-admin)
  accounts.
- **URLs you give the server are fetched by the server.** Feed URLs, artwork
  and enclosures are fetched through a guard that refuses loopback, private
  and link-local hosts, redirects included, for every account except admins —
  so a low-trust account cannot use the server to probe its network, while an
  admin can still follow a podcast hosted on the LAN.
- **Turning off the toggle disables every key at once**, without deleting them.
- **If login is disabled, the whole instance is already open** to anyone who can
  reach it, with or without a key. Enable login under Settings → Security if you
  want keys to actually restrict anything.
- Browser-based apps on other origins aren't supported — there's no CORS layer.
  Scripts, native mobile apps, and anything server-side work fine.

---

## Data & Backups

- **Database**: `DATA_PATH/castcharm.db` — copy this file to back up all feeds, episodes, settings, and playback history.
- **Downloads**: `DOWNLOAD_PATH/` — your audio files, organised as `Podcast Name/YYYY/filename.mp3`.

To restore: stop the container, replace the files, start again.

---

## Development

```bash
# Install dependencies
pip install -r requirements.txt

# Run locally (SQLite in ./data, downloads in ./downloads)
DATABASE_URL=sqlite:///./data/castcharm.db \
DEFAULT_DOWNLOAD_PATH=./downloads \
uvicorn app.main:app --reload --port 8000
```

The frontend is plain HTML/CSS/JS — no build step required.

Want to contribute? See [CONTRIBUTING.md](CONTRIBUTING.md).

---

## License

MIT — see [LICENSE](LICENSE).

## AI Disclosure

Generative AI is being used for some aspects of development. All generated code is human-reviewed, human-modified where improvements can be made, and tested by humans. This also helps me work a little bit more slowly and methodically — if I have to manually review all code, it means that I'm not burning through 500,000 tokens/day. After all, I'm an impoverished academic, I'm not made of tokens!
If you wish to become a contributor, I have no major objections to genAI being a part of how you get there. My own golden rule applies: if I can't figure out what your code does, I won't merge it. However clever the thing that wrote it, human or otherwise, I can only evaluate what I can understand.