"""
Yandex Music → Spotify migration tool.

Usage:
    python migrate.py --all                     # migrate liked tracks + all playlists
    python migrate.py --liked                   # only liked tracks
    python migrate.py --playlists "Rock" "90s"  # specific playlists (substring match)
    python migrate.py --all --dry-run           # simulate without touching Spotify
    python migrate.py --all --threshold 80      # more lenient fuzzy matching

Setup:
    1. Copy .env.example to .env and fill in tokens (see README instructions below).
    2. pip install -r requirements.txt
    3. Run the script.

Getting your Yandex token (no password needed):
    1. Open music.yandex.ru in a browser and log in.
    2. Open DevTools (F12) → Network tab → reload the page.
    3. Find any request to api.music.yandex.net.
    4. In request headers copy the value after "Authorization: OAuth ".
    5. Paste into .env as YANDEX_TOKEN=<value>.

Getting Spotify credentials:
    1. Go to developer.spotify.com/dashboard → Create App.
    2. Set Redirect URI to: http://localhost:8888/callback
    3. Copy Client ID and Client Secret into .env.
    4. On first run: approve in browser, paste the redirect URL back into terminal.
"""

import argparse
import json
import os
import re
import sys
import time

from dotenv import load_dotenv
from rapidfuzz import fuzz
from tqdm import tqdm

try:
    import yandex_music
    import spotipy
    from spotipy.oauth2 import SpotifyOAuth
    import spotipy.cache_handler
except ImportError as e:
    print(f"Missing dependency: {e}")
    print("Run: pip install -r requirements.txt")
    sys.exit(1)

STATE_FILE = "migration_state.json"
UNMATCHED_FILE = "unmatched.txt"
SPOTIFY_SCOPES = "playlist-modify-public playlist-modify-private"
MATCH_THRESHOLD = 85
SPOTIFY_ADD_BATCH = 100
YM_TRACKS_BATCH = 50
RATE_SLEEP = 0.3
MAX_RETRIES = 3

_VERSION_RE = re.compile(r"\s*\(.*?\)\s*$")


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config() -> dict:
    load_dotenv()
    required = {
        "ym_token": "YANDEX_TOKEN",
        "sp_client_id": "SPOTIPY_CLIENT_ID",
        "sp_secret": "SPOTIPY_CLIENT_SECRET",
        "sp_redirect": "SPOTIPY_REDIRECT_URI",
    }
    config = {}
    missing = []
    for key, env_var in required.items():
        val = os.environ.get(env_var, "").strip()
        if not val:
            missing.append(env_var)
        config[key] = val
    if missing:
        print("Missing required environment variables:")
        for m in missing:
            print(f"  {m}")
        print("\nCopy .env.example to .env and fill in the values.")
        sys.exit(1)
    return config


# ---------------------------------------------------------------------------
# Retry helper
# ---------------------------------------------------------------------------

def with_retry(fn, *args, retries: int = MAX_RETRIES, **kwargs):
    for attempt in range(retries):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            if attempt == retries - 1:
                raise
            sleep_time = 2 ** attempt
            print(f"\n  Retry {attempt + 1}/{retries - 1} after {sleep_time}s ({exc})")
            time.sleep(sleep_time)


# ---------------------------------------------------------------------------
# Yandex Music
# ---------------------------------------------------------------------------

def init_yandex_client(token: str) -> yandex_music.Client:
    client = yandex_music.Client(token).init()
    return client


def get_liked_tracks(ym: yandex_music.Client) -> list:
    tracks_list = ym.users_likes_tracks()
    if not tracks_list:
        return []
    track_ids = tracks_list.tracks_ids
    if not track_ids:
        return []
    full_tracks = []
    for i in range(0, len(track_ids), YM_TRACKS_BATCH):
        batch = with_retry(ym.tracks, track_ids[i : i + YM_TRACKS_BATCH])
        if batch:
            full_tracks.extend(t for t in batch if t is not None)
        time.sleep(0.1)
    return full_tracks


def get_user_playlists(ym: yandex_music.Client) -> list:
    return ym.users_playlists_list() or []


def get_playlist_tracks(ym: yandex_music.Client, playlist) -> list:
    full_pl = with_retry(ym.users_playlists, playlist.kind, playlist.owner.uid)
    if not full_pl or not full_pl.tracks:
        return []
    track_ids = [ts.track_id for ts in full_pl.tracks]
    full_tracks = []
    for i in range(0, len(track_ids), YM_TRACKS_BATCH):
        batch = with_retry(ym.tracks, track_ids[i : i + YM_TRACKS_BATCH])
        if batch:
            full_tracks.extend(t for t in batch if t is not None)
        time.sleep(0.1)
    return full_tracks


def normalize_track(track) -> tuple[str, str] | None:
    if not track.title or not track.artists:
        return None
    artist = track.artists[0].name.strip()
    title = _VERSION_RE.sub("", track.title).strip()
    if not artist or not title:
        return None
    return artist, title


# ---------------------------------------------------------------------------
# Spotify
# ---------------------------------------------------------------------------

def init_spotify_client(client_id: str, client_secret: str, redirect_uri: str) -> spotipy.Spotify:
    auth = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scope=SPOTIFY_SCOPES,
        cache_handler=spotipy.cache_handler.CacheFileHandler(".spotify_cache"),
        open_browser=True,
    )
    sp = spotipy.Spotify(auth_manager=auth)
    with_retry(sp.me)
    return sp


def search_spotify(sp: spotipy.Spotify, artist: str, title: str) -> str | None:
    def _search(query: str):
        result = with_retry(sp.search, q=query, limit=5, type="track")
        time.sleep(RATE_SLEEP)
        return result

    results = _search(f"track:{title} artist:{artist}")
    candidates = results["tracks"]["items"] if results else []

    if not candidates:
        results = _search(f"{artist} {title}")
        candidates = results["tracks"]["items"] if results else []

    if not candidates:
        return None

    best_uri, best_score = None, 0.0
    for item in candidates:
        sp_title = item.get("name", "")
        sp_artist = item["artists"][0]["name"] if item.get("artists") else ""
        title_score = fuzz.token_sort_ratio(title.lower(), sp_title.lower())
        artist_score = fuzz.token_sort_ratio(artist.lower(), sp_artist.lower())
        combined = 0.6 * title_score + 0.4 * artist_score
        if combined > best_score:
            best_score = combined
            best_uri = item["uri"]

    return best_uri if best_score >= MATCH_THRESHOLD else None


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def load_state(state_file: str) -> dict:
    if os.path.exists(state_file):
        with open(state_file, encoding="utf-8") as f:
            return json.load(f)
    return {
        "liked_tracks_done": False,
        "liked_spotify_playlist_id": None,
        "liked_migrated_uris": [],
        "migrated_playlists": {},
    }


def save_state(state: dict, state_file: str) -> None:
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Migration core
# ---------------------------------------------------------------------------

def migrate_track_list(
    sp: spotipy.Spotify,
    tracks: list,
    sp_playlist_id: str,
    already_migrated_uris: list,
    dry_run: bool,
    pbar: tqdm,
    state: dict,
    state_file: str,
) -> tuple[int, int]:
    already_set = set(already_migrated_uris)
    to_add = []
    matched = 0
    unmatched = 0

    for track in tracks:
        normalized = normalize_track(track)
        if normalized is None:
            pbar.update(1)
            continue

        artist, title = normalized
        uri = search_spotify(sp, artist, title)

        if uri is None:
            unmatched += 1
            if not dry_run:
                with open(UNMATCHED_FILE, "a", encoding="utf-8") as f:
                    f.write(f"{artist} - {title}\n")
        elif uri not in already_set:
            matched += 1
            to_add.append(uri)
            already_set.add(uri)

        pbar.update(1)

        if len(to_add) >= SPOTIFY_ADD_BATCH:
            if not dry_run:
                with_retry(sp.playlist_add_items, sp_playlist_id, to_add)
                already_migrated_uris.extend(to_add)
                save_state(state, state_file)
            to_add.clear()

    if to_add and not dry_run:
        with_retry(sp.playlist_add_items, sp_playlist_id, to_add)
        already_migrated_uris.extend(to_add)
        save_state(state, state_file)

    return matched, unmatched


def migrate_liked_tracks(
    sp: spotipy.Spotify,
    ym: yandex_music.Client,
    state: dict,
    state_file: str,
    dry_run: bool,
) -> None:
    if state.get("liked_tracks_done"):
        print("Liked tracks already fully migrated, skipping.")
        return

    print("Fetching liked tracks from Yandex Music...")
    tracks = get_liked_tracks(ym)
    print(f"  Found {len(tracks)} liked tracks.")

    if not state.get("liked_spotify_playlist_id"):
        if not dry_run:
            pl = with_retry(
                sp.current_user_playlist_create,
                "Yandex Likes",
                public=False,
                description="Migrated from Yandex Music",
            )
            state["liked_spotify_playlist_id"] = pl["id"]
            save_state(state, state_file)
        else:
            state["liked_spotify_playlist_id"] = "DRY_RUN"

    sp_pl_id = state["liked_spotify_playlist_id"]
    already = state.setdefault("liked_migrated_uris", [])

    with tqdm(total=len(tracks), desc="Liked tracks", unit="track") as pbar:
        matched, unmatched = migrate_track_list(
            sp, tracks, sp_pl_id, already, dry_run, pbar, state, state_file
        )

    if not dry_run:
        state["liked_tracks_done"] = True
        save_state(state, state_file)

    print(f"  Liked tracks: {matched} matched, {unmatched} unmatched.")


def migrate_playlist(
    sp: spotipy.Spotify,
    ym: yandex_music.Client,
    playlist,
    state: dict,
    state_file: str,
    dry_run: bool,
) -> None:
    pl_key = str(playlist.kind)
    pl_state = state["migrated_playlists"].setdefault(
        pl_key,
        {"spotify_playlist_id": None, "migrated_track_uris": [], "done": False},
    )

    if pl_state.get("done"):
        print(f"Playlist '{playlist.title}' already fully migrated, skipping.")
        return

    print(f"Fetching playlist '{playlist.title}' from Yandex Music...")
    tracks = get_playlist_tracks(ym, playlist)
    print(f"  Found {len(tracks)} tracks.")

    if not pl_state.get("spotify_playlist_id"):
        if not dry_run:
            sp_pl = with_retry(
                sp.current_user_playlist_create,
                playlist.title,
                public=False,
                description="Migrated from Yandex Music",
            )
            pl_state["spotify_playlist_id"] = sp_pl["id"]
            save_state(state, state_file)
        else:
            pl_state["spotify_playlist_id"] = "DRY_RUN"

    sp_pl_id = pl_state["spotify_playlist_id"]
    already = pl_state["migrated_track_uris"]

    with tqdm(total=len(tracks), desc=f"Playlist: {playlist.title}", unit="track") as pbar:
        matched, unmatched = migrate_track_list(
            sp, tracks, sp_pl_id, already, dry_run, pbar, state, state_file
        )

    if not dry_run:
        pl_state["done"] = True
        save_state(state, state_file)

    print(f"  Playlist '{playlist.title}': {matched} matched, {unmatched} unmatched.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Migrate music from Yandex Music to Spotify.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--liked", action="store_true", help="Migrate only liked tracks")
    group.add_argument(
        "--playlists",
        nargs="+",
        metavar="NAME",
        help="Migrate specific playlists by name (case-insensitive substring)",
    )
    group.add_argument(
        "--all",
        action="store_true",
        help="Migrate liked tracks + all user playlists (default)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Search tracks but do not create playlists or add anything to Spotify",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=MATCH_THRESHOLD,
        metavar="INT",
        help=f"Fuzzy match threshold 0-100 (default: {MATCH_THRESHOLD})",
    )
    parser.add_argument(
        "--state-file",
        default=STATE_FILE,
        metavar="PATH",
        help=f"State file path (default: {STATE_FILE})",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    # Apply CLI threshold override
    global MATCH_THRESHOLD
    MATCH_THRESHOLD = args.threshold

    config = load_config()

    print("Connecting to Yandex Music...")
    ym = init_yandex_client(config["ym_token"])
    print("  Connected.")

    print("Connecting to Spotify (browser will open if this is the first run)...")
    sp = init_spotify_client(config["sp_client_id"], config["sp_secret"], config["sp_redirect"])
    print("  Connected.")

    state = load_state(args.state_file)

    if args.dry_run:
        print("\n[DRY RUN] Yandex tracks will be searched but nothing will be added to Spotify.\n")

    do_liked = args.liked or args.all or (not args.liked and not args.playlists and not args.all)
    do_playlists = args.playlists or args.all

    if do_liked:
        migrate_liked_tracks(sp, ym, state, args.state_file, args.dry_run)

    if do_playlists:
        all_playlists = get_user_playlists(ym)
        if args.all:
            target_playlists = all_playlists
        else:
            target_playlists = [
                pl for pl in all_playlists
                if any(name.lower() in (pl.title or "").lower() for name in args.playlists)
            ]
        if not target_playlists:
            print("No matching playlists found.")
        for pl in target_playlists:
            migrate_playlist(sp, ym, pl, state, args.state_file, args.dry_run)

    print(f"\nDone! Check '{UNMATCHED_FILE}' for tracks that could not be matched.")


if __name__ == "__main__":
    main()
