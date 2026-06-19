# yandex-to-spotify

Self-hosted CLI tool to migrate your music library from Yandex Music to Spotify.

**No third-party services involved** — everything runs locally on your machine. Your Yandex credentials stay in your browser; only a read-only session token is used.

## How it works

1. Reads your liked tracks and playlists from Yandex Music via the unofficial (but local) API
2. Searches each track on Spotify using a two-tier fuzzy matching strategy
3. Creates matching playlists in your Spotify account and adds the found tracks
4. Saves unmatched tracks to `unmatched.txt` for manual review
5. Persists progress to `migration_state.json` — safe to interrupt and resume

## Requirements

- Python 3.10+
- A Spotify account (free tier works)

## Installation

```bash
cd yandex_to_spotify
pip install -r requirements.txt
cp .env.example .env
```

## Configuration

Fill in `.env` with your tokens (see instructions below).

### Getting your Yandex Music token (no password needed)

1. Open [music.yandex.ru](https://music.yandex.ru) in a browser and log in.
2. Open DevTools (`F12`) → **Network** tab → reload the page.
3. Click any request to `api.music.yandex.net`.
4. In **Request Headers**, copy the value after `Authorization: OAuth `.
5. Paste it into `.env` as `YANDEX_TOKEN=<value>`.

The token does not expire unless you explicitly log out of Yandex.

### Setting up Spotify OAuth

1. Go to [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard) → **Create App**.
2. Set **Redirect URI** to exactly: `http://localhost:8888/callback`
3. Copy **Client ID** and **Client Secret** into `.env`.
4. On first run the browser opens — approve the permissions, then paste the full redirect URL back into the terminal.
5. The token is cached in `.spotify_cache` for all future runs.

## Usage

```bash
# Migrate liked tracks + all playlists
python migrate.py --all

# Only liked tracks ("Мне нравится")
python migrate.py --liked

# Specific playlists by name (case-insensitive substring)
python migrate.py --playlists "Rock" "90s"

# Simulate without touching Spotify (dry run)
python migrate.py --all --dry-run

# More lenient fuzzy matching (default threshold is 85/100)
python migrate.py --all --threshold 80
```

## Output files

| File | Description |
|---|---|
| `unmatched.txt` | Tracks not found on Spotify (`Artist - Title`, one per line) |
| `migration_state.json` | Progress state — delete to start over, keep to resume |

## Security notes

- `.env` is in `.gitignore` — your tokens are never committed
- The Yandex token is read-only (no write API exists for Yandex Music)
- Spotify OAuth uses only `playlist-modify-public` and `playlist-modify-private` scopes
