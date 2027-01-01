import os
import re
import logging
import asyncio
import time
from typing import Optional, List, Dict, Any, Tuple
import yt_dlp

_NON_MUSIC_RE = re.compile(
    r"(?:реакци\w*|разбор\w*|слушает|listens?\s+to|react(?:s|ion)?|интервью|interview|"
    r"подкаст\w*|podcast|новост\w*|news|обзор\w*|review|стрим\w*|\bstream\b|выход на сцену|"
    r"выпуск\w*|\bшоу\b|эфир\w*|аудиокниг\w*|audiobook|episode)",
    re.IGNORECASE,
)
_MUSIC_HINT_RE = re.compile(
    r"(?:official\s+(?:audio|video|music)|премьера\s+клипа|lyric|audio|клип)",
    re.IGNORECASE,
)
_LONG_OK_RE = re.compile(r"(?:микс|\bmix\b|альбом|album|концерт|concert|час|hour|\bset\b|\bсет\b)", re.IGNORECASE)
MAX_SONG_SECONDS = 600  # 10 min cap for normal song requests so podcasts/streams do not slip through


def pick_best_entry(
    entries: List[Dict[str, Any]],
    query: str,
    max_seconds: int = 7200,
    exclude_ids: Optional[set] = None,
) -> Optional[Dict[str, Any]]:
    """Prefer real songs over streamer reactions, news, podcasts, and long live talks."""
    words = [w for w in re.findall(r"[\wа-яё]{3,}", (query or "").lower())]
    limit_sec = max_seconds if _LONG_OK_RE.search(query or "") else min(max_seconds, MAX_SONG_SECONDS)
    excluded = exclude_ids or set()
    best, best_score = None, -1e9
    for idx, e in enumerate(entries or []):
        if not e or not e.get("id") or e.get("is_live"):
            continue
        if e["id"] in excluded:
            continue
        dur = e.get("duration") or 0
        if (0 < dur <= 45) or dur > limit_sec:
            continue
        title = str(e.get("title") or "")
        uploader = str(e.get("uploader") or e.get("channel") or "")
        hay = f"{uploader} {title}".lower()
        score = -idx * 0.1
        score += sum(2.0 for w in words if w in hay)
        if uploader.endswith(" - Topic"):
            score += 3.0
        if _MUSIC_HINT_RE.search(title):
            score += 2.0
        if 60 <= dur <= 420:
            score += 2.0
        elif dur > 480:
            score -= 3.0
        if _NON_MUSIC_RE.search(title) or _NON_MUSIC_RE.search(uploader):
            score -= 8.0
        if score > best_score:
            best, best_score = e, score
    return best

logger = logging.getLogger(__name__)

class MusicService:
    CACHE_DIR = "/app/data/music_cache" if os.path.isdir("/app/data") and os.access("/app/data", os.W_OK) else "/tmp/music_cache"
    KEEP_SECONDS = 24 * 3600
    MAX_SECONDS = 2 * 3600  # longer than any song: streams and day-long mixes would fill the disk
    # YouTube asks servers to "confirm you're not a bot"; cookies of a signed-in account get past that.
    # yt-dlp writes refreshed cookies back, so the file must be writable. ./data is mounted from the host.
    COOKIE_PATHS = ["/app/data/cookies.txt"]

    def __init__(self):
        os.makedirs(self.CACHE_DIR, exist_ok=True)

    def _get_cookie_file(self) -> Optional[str]:
        for p in self.COOKIE_PATHS:
            if os.path.exists(p) and os.path.getsize(p) > 0:
                return p
        return None

    def _get_base_ydl_opts(self) -> dict:
        cookie_file = self._get_cookie_file()
        opts = {
            'quiet': True,
            'no_warnings': True,
            'noprogress': True,
            'remote_components': {'ejs:github': True},
        }
        if os.path.exists('/usr/bin/node'):
            opts['js_runtimes'] = {'node': {'path': '/usr/bin/node'}}
        if cookie_file:
            opts['cookiefile'] = cookie_file
        return opts

    async def search_music(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._search_sync, query, limit)

    def _search_sync(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        opts = self._get_base_ydl_opts()
        opts['extract_flat'] = True
        opts['skip_download'] = True

        tracks = []
        # 1. Try YouTube Search first
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                res = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
                for e in res.get("entries", []):
                    if not e or not e.get("id") or e.get("is_live"):
                        continue
                    dur = e.get("duration") or 0
                    if 0 < dur <= 45:
                        continue  # Skip short snippets
                    dur_str = f"{int(dur // 60)}:{int(dur % 60):02d}" if dur else "unknown"
                    tracks.append({
                        "track_id": f"yt_{e['id']}",
                        "title": e.get("title") or query,
                        "uploader": e.get("uploader") or e.get("channel") or "YouTube",
                        "duration": dur_str
                    })
        except Exception as yt_err:
            logger.warning(f"YouTube search error for '{query}': {yt_err}")

        # 2. Fallback to SoundCloud Search (filtering out 30s snippets)
        if not tracks:
            try:
                sc_opts = dict(opts)
                with yt_dlp.YoutubeDL(sc_opts) as ydl:
                    res = ydl.extract_info(f"scsearch{limit * 2}:{query}", download=False)
                    for e in res.get("entries", []):
                        if not e or not e.get("id"):
                            continue
                        dur = e.get("duration") or 0
                        if 0 < dur <= 45:
                            continue  # Skip SoundCloud 30s preview snippets!
                        dur_str = f"{int(dur // 60)}:{int(dur % 60):02d}" if dur else "unknown"
                        tracks.append({
                            "track_id": f"sc_{e['id']}",
                            "title": e.get("title") or query,
                            "uploader": e.get("uploader") or e.get("artist") or "SoundCloud",
                            "duration": dur_str
                        })
                        if len(tracks) >= limit:
                            break
            except Exception as sc_err:
                logger.warning(f"SoundCloud search error for '{query}': {sc_err}")

        return tracks

    async def download_track(self, track_id: Optional[str] = None, query: Optional[str] = None,
                             as_mp3: bool = True, exclude_ids: Optional[set] = None) -> Tuple[Optional[str], str, str]:
        """(path, title, performer). Without `as_mp3` the file stays as it comes, which is some seconds faster."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._download_sync, track_id, query, as_mp3, exclude_ids)

    def _forget_old_files(self) -> None:
        for file in os.scandir(self.CACHE_DIR):
            try:
                if time.time() - file.stat().st_mtime > self.KEEP_SECONDS:
                    os.remove(file.path)
            except OSError:
                pass

    def _download_sync(self, track_id: Optional[str] = None, query: Optional[str] = None, as_mp3: bool = True, exclude_ids: Optional[set] = None) -> Tuple[Optional[str], str, str]:
        os.makedirs(self.CACHE_DIR, exist_ok=True)
        self._forget_old_files()
        outtmpl = os.path.join(self.CACHE_DIR, "%(id)s.%(ext)s")
        opts = self._get_base_ydl_opts()
        opts.update({
            'format': 'bestaudio[ext=m4a]/bestaudio/best',
            'outtmpl': outtmpl,
            'match_filter': yt_dlp.utils.match_filter_func(f"!is_live & duration<?{self.MAX_SECONDS}"),
        })
        if as_mp3:
            opts['postprocessors'] = [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }]

        targets = []
        if track_id:
            tid = str(track_id).strip()
            if tid.startswith("http"):
                targets.append(tid)
            elif tid.startswith("yt_"):
                targets.append(f"https://www.youtube.com/watch?v={tid[3:]}")
            elif tid.startswith("sc_"):
                targets.append(f"https://api.soundcloud.com/tracks/{tid[3:]}")
            elif len(tid) == 11 and not tid.isdigit():
                targets.append(f"https://www.youtube.com/watch?v={tid}")
            else:
                targets.append(f"https://api.soundcloud.com/tracks/{tid}")

        if query:
            try:
                flat_opts = self._get_base_ydl_opts()
                flat_opts.update({"extract_flat": True, "skip_download": True})
                n_search = 8 if exclude_ids else 5
                with yt_dlp.YoutubeDL(flat_opts) as flat_ydl:
                    res = flat_ydl.extract_info(f"ytsearch{n_search}:{query}", download=False)
                picked = pick_best_entry(res.get("entries") or [], query, self.MAX_SECONDS, exclude_ids=exclude_ids)
                if picked and picked.get("id"):
                    targets.append(f"https://www.youtube.com/watch?v={picked['id']}")
            except Exception as search_err:
                logger.debug(f"Flat YouTube search failed for '{query}': {search_err}")
            targets.append(f"ytsearch1:{query}")
            targets.append(f"scsearch5:{query}")

        with yt_dlp.YoutubeDL(opts) as ydl:
            for t in targets:
                try:
                    info = ydl.extract_info(t, download=True)
                    entry = info['entries'][0] if ('entries' in info and info['entries']) else info
                    dur = entry.get('duration') or 0
                    if 0 < dur <= 45 and 'scsearch' in t:
                        logger.debug("Skipping SoundCloud 30s snippet")
                        continue
                    out_id = entry.get('id')
                    title = entry.get('title') or query or "Music Track"
                    uploader = entry.get('uploader') or entry.get('artist') or "Music"
                    if as_mp3:
                        path = os.path.join(self.CACHE_DIR, f"{out_id}.mp3")
                    else:
                        path = next((d.get('filepath') for d in entry.get('requested_downloads') or []), None) or ""
                    if os.path.exists(path) and os.path.getsize(path) > 100000:
                        return path, title, uploader
                except Exception as dl_err:
                    logger.debug(f"Target {t} download failed, trying next: {dl_err}")
                    continue

        return None, "", ""
