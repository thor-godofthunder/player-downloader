# language: Python, file: main.py, runtime: Python 3.10+
#
# Multi-platform downloader bot — no official APIs.
# Full admin panel — config, proxies, users, cookies, queue, maintenance.
# Everything toggleable from inline buttons.

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path

import httpx
import yt_dlp
from dotenv import load_dotenv
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Conflict, Forbidden, NetworkError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

# ─── BOOTSTRAP CONFIG ─────────────────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN")
LOCAL_API_URL = os.getenv("LOCAL_API_URL", "http://127.0.0.1:8081/bot").rstrip("/")
OWNER_IDS = {
    int(x.strip())
    for x in os.getenv("OWNER_IDS", "").split(",")
    if x.strip().isdigit()
}
OWNER_USERNAME = os.getenv("OWNER_USERNAME", "jameendar")

if not BOT_TOKEN or not OWNER_IDS:
    raise SystemExit("Missing BOT_TOKEN or OWNER_IDS")

DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
COOKIES_FILE = Path(os.getenv("COOKIES_FILE", "cookies.txt"))
PROXY_FILE = Path("proxies.txt")
DATA_FILE = Path("bot_data.json")

YT_EXTRACTOR_ARGS = {"youtube": {"player_client": ["mweb", "tv", "web_safari"]}}

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("dl_bot")
logging.getLogger("httpx").setLevel(logging.WARNING)


# ─── CONFIG DEFAULTS ──────────────────────────────────────────────────────────
def _default_config() -> dict:
    return {
        "max_concurrent": int(os.getenv("MAX_CONCURRENT", "3")),
        "user_cooldown": float(os.getenv("USER_COOLDOWN", "5")),
        "default_quality": "720",
        "daily_limit": 0,              # 0 = unlimited
        "auto_mode": False,            # skip quality picker
        "yt_enabled": True,
        "ig_enabled": True,
        "stories_enabled": True,
        "generic_enabled": True,
        "maintenance": False,
        "insta_username": os.getenv("INSTA_USERNAME", "").strip(),
        "max_file_size_mb": 2000,
        "unlimited_users": [],
    }


def _default_data() -> dict:
    return {
        "config": _default_config(),
        "users": {},          # uid_str -> {"first_seen": ts, "username": "..."}
        "bans": [],
        "daily_usage": {},    # uid_str -> {"date": "YYYY-MM-DD", "count": int}
        "bad_proxies": [],
        "started_at": time.time(),
    }


def load_data() -> dict:
    if DATA_FILE.exists():
        try:
            raw = json.loads(DATA_FILE.read_text())
            base = _default_data()
            base["config"].update(raw.get("config", {}))
            for k in ("users", "bans", "daily_usage", "bad_proxies"):
                if k in raw:
                    base[k] = raw[k]
            base["started_at"] = raw.get("started_at", base["started_at"])
            return base
        except Exception as e:
            log.error("load bot_data failed: %s", e)
    return _default_data()


def save_data(data: dict) -> None:
    try:
        DATA_FILE.write_text(json.dumps(data, indent=2))
    except Exception as e:
        log.error("save bot_data failed: %s", e)


# ─── CACHE ────────────────────────────────────────────────────────────────────
_cfg_cache: dict = {}
_bans_cache: set[int] = set()
_unlim_cache: set[int] = set()
_users_cache: dict[str, dict] = {}
_usage_cache: dict[str, dict] = {}
_bad_proxy_cache: set[str] = set()


def _refresh_caches() -> None:
    global _cfg_cache, _bans_cache, _unlim_cache, _users_cache, _usage_cache, _bad_proxy_cache
    d = load_data()
    _cfg_cache = d["config"]
    _bans_cache = {int(x) for x in d.get("bans", []) if str(x).lstrip("-").isdigit()}
    _unlim_cache = {int(x) for x in _cfg_cache.get("unlimited_users", []) if str(x).lstrip("-").isdigit()}
    _users_cache = d.get("users", {})
    _usage_cache = d.get("daily_usage", {})
    _bad_proxy_cache = set(d.get("bad_proxies", []))


def _mutate(fn):
    data = load_data()
    fn(data)
    save_data(data)
    _refresh_caches()


_refresh_caches()


def cfg() -> dict:
    return _cfg_cache


def is_owner(uid: int) -> bool:
    return uid in OWNER_IDS


def is_banned(uid: int) -> bool:
    return uid in _bans_cache


def is_unlimited(uid: int) -> bool:
    return uid in _unlim_cache or is_owner(uid)


def register_user(uid: int, username: str | None = None) -> None:
    key = str(uid)
    if key in _users_cache:
        return
    def _m(d):
        d.setdefault("users", {})[key] = {
            "first_seen": int(time.time()),
            "username": username or "",
        }
    _mutate(_m)


def set_ban(uid: int, banned: bool) -> None:
    def _m(d):
        bans = set(int(x) for x in d.get("bans", []))
        if banned:
            bans.add(uid)
        else:
            bans.discard(uid)
        d["bans"] = sorted(bans)
    _mutate(_m)


def set_unlimited(uid: int, flag: bool) -> None:
    def _m(d):
        c = d.setdefault("config", {})
        unlim = set(int(x) for x in c.get("unlimited_users", []))
        if flag:
            unlim.add(uid)
        else:
            unlim.discard(uid)
        c["unlimited_users"] = sorted(unlim)
    _mutate(_m)


def set_config(key: str, value) -> None:
    def _m(d):
        d.setdefault("config", {})[key] = value
    _mutate(_m)
    # wake any waiting download slots if concurrency changed
    if key == "max_concurrent":
        _wake_slots()


# ─── DAILY QUOTA ──────────────────────────────────────────────────────────────
def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def get_daily_count(uid: int) -> int:
    u = _usage_cache.get(str(uid))
    if not u or u.get("date") != today_str():
        return 0
    return int(u.get("count", 0))


def check_quota(uid: int) -> tuple[bool, int, int]:
    """→ (allowed, used, limit)"""
    if is_unlimited(uid):
        return True, 0, 0
    limit = int(cfg().get("daily_limit", 0))
    if limit <= 0:
        return True, get_daily_count(uid), 0
    used = get_daily_count(uid)
    return (used < limit), used, limit


def increment_quota(uid: int) -> None:
    def _m(d):
        du = d.setdefault("daily_usage", {})
        key = str(uid)
        today = today_str()
        cur = du.get(key)
        if not cur or cur.get("date") != today:
            du[key] = {"date": today, "count": 1}
        else:
            du[key]["count"] = int(cur.get("count", 0)) + 1
    _mutate(_m)


def reset_quota(uid: int) -> None:
    def _m(d):
        d.setdefault("daily_usage", {}).pop(str(uid), None)
    _mutate(_m)


# ─── PROXY POOL ───────────────────────────────────────────────────────────────
class ProxyPool:
    def __init__(self):
        self._pool: deque[str] = deque()
        self._bad: set[str] = set()
        self.load()

    def load(self) -> None:
        lines: list[str] = []
        if PROXY_FILE.exists():
            lines += PROXY_FILE.read_text().splitlines()
        env = os.getenv("PROXY_LIST", "")
        if env:
            lines += env.splitlines()
        # reload bad list from persisted state
        self._bad = set(_bad_proxy_cache)
        self._pool.clear()
        for raw in lines:
            raw = raw.strip()
            if not raw or raw.startswith("#"):
                continue
            url = self._parse(raw)
            if url and url not in self._bad:
                self._pool.append(url)
        log.info("ProxyPool: %d active / %d disabled", len(self._pool), len(self._bad))

    @staticmethod
    def _parse(line: str) -> str | None:
        parts = line.split(":")
        if len(parts) == 4:
            u, p, h, port = parts
            return f"http://{u}:{p}@{h}:{port}"
        if "://" in line:
            return line
        return None

    def next(self) -> str | None:
        if not self._pool:
            return None
        self._pool.rotate(-1)
        return self._pool[0]

    def mark_bad(self, url: str | None) -> None:
        if not url:
            return
        self._bad.add(url)
        try:
            self._pool.remove(url)
        except ValueError:
            pass
        # persist bad list
        def _m(d):
            bp = set(d.get("bad_proxies", []))
            bp.add(url)
            d["bad_proxies"] = list(bp)
        _mutate(_m)

    def reset_bad(self) -> None:
        def _m(d):
            d["bad_proxies"] = []
        _mutate(_m)
        self.load()

    @property
    def size(self) -> int:
        return len(self._pool)

    @property
    def bad_count(self) -> int:
        return len(self._bad)

    @property
    def total(self) -> int:
        return self.size + self.bad_count


proxy_pool = ProxyPool()


async def test_one_proxy(url: str, timeout: float = 8.0) -> bool:
    try:
        async with httpx.AsyncClient(proxy=url, timeout=timeout) as c:
            r = await c.get("https://api.ipify.org?format=json")
            return r.status_code == 200
    except Exception:
        return False


async def test_all_proxies() -> tuple[int, int, list[str]]:
    urls = list(proxy_pool._pool)
    if not urls:
        return 0, 0, []
    sem = asyncio.Semaphore(25)
    good, bad = 0, []
    async def _chk(u):
        nonlocal good
        async with sem:
            ok = await test_one_proxy(u)
            if ok:
                good += 1
            else:
                bad.append(u)
    await asyncio.gather(*(_chk(u) for u in urls))
    # mark bad
    for u in bad:
        proxy_pool.mark_bad(u)
    return good, len(bad), bad


# ─── CONCURRENCY CONTROL (dynamic) ────────────────────────────────────────────
_running = 0
_cond: asyncio.Condition | None = None


def _get_cond() -> asyncio.Condition:
    global _cond
    if _cond is None:
        _cond = asyncio.Condition()
    return _cond


def _wake_slots() -> None:
    """Notify waiting downloads to re-check concurrency."""
    async def _n():
        try:
            c = _get_cond()
            async with c:
                c.notify_all()
        except Exception:
            pass
    try:
        asyncio.create_task(_n())
    except RuntimeError:
        pass


async def acquire_slot():
    global _running
    c = _get_cond()
    async with c:
        while _running >= int(cfg().get("max_concurrent", 3)):
            await c.wait(timeout=5.0)
        _running += 1


async def release_slot():
    global _running
    c = _get_cond()
    async with c:
        _running = max(0, _running - 1)
        c.notify_all()


# ─── STATE ────────────────────────────────────────────────────────────────────
_user_last: dict[int, float] = {}
pending_jobs: dict[str, dict] = {}
progress_state: dict[str, dict] = {}
cancel_flags: set[str] = set()
running_jobs: dict[str, dict] = {}
pending_input: dict[int, str] = {}
_job_counter = 0


# ─── URL CLASSIFIER ───────────────────────────────────────────────────────────
YT_RE = re.compile(
    r"^https?://(?:www\.)?(?:youtube\.com/(?:watch\?v=|shorts/|embed/|live/)|youtu\.be/)[\w\-?=&%./]+"
)
IG_RE = re.compile(
    r"^https?://(?:www\.)?instagram\.com/(?:p|reel|reels|tv|share)/[\w\-?=&%./]+"
)
IG_STORY_RE = re.compile(
    r"^https?://(?:www\.)?instagram\.com/stories/([^/]+)/(\d+)"
)


def classify_url(url: str) -> str | None:
    url = url.strip().strip("<>()[]")
    if IG_STORY_RE.match(url):
        return "ig_story"
    if IG_RE.match(url):
        return "instagram"
    if YT_RE.match(url):
        return "youtube"
    if url.startswith("http://") or url.startswith("https://"):
        return "generic"
    return None


def extract_first_url(text: str) -> str | None:
    m = re.search(r"https?://[^\s]+", text or "")
    if not m:
        return None
    return m.group(0).rstrip(".,;:!?")


def feature_allowed(kind: str) -> tuple[bool, str]:
    c = cfg()
    if kind == "youtube" and not c.get("yt_enabled", True):
        return False, "YouTube downloads are disabled"
    if kind == "instagram" and not c.get("ig_enabled", True):
        return False, "Instagram downloads are disabled"
    if kind == "ig_story" and not c.get("stories_enabled", True):
        return False, "Instagram Stories are disabled"
    if kind == "generic" and not c.get("generic_enabled", True):
        return False, "Generic downloads are disabled"
    return True, ""


# ─── HELPERS ──────────────────────────────────────────────────────────────────
def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024.0:
            return f"{n:3.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}TB"


def make_bar(pct: float, width: int = 12) -> str:
    filled = int(width * pct / 100)
    return "█" * filled + "░" * (width - filled)


async def _safe_edit(msg, text: str, **kw) -> None:
    try:
        await msg.edit_text(text, **kw)
    except BadRequest as e:
        low = str(e).lower()
        if "not modified" in low or "message to edit not found" in low:
            return
        raise


async def _safe_answer(q, *args, **kw) -> None:
    try:
        await q.answer(*args, **kw)
    except BadRequest:
        return


def log_exception(ctx: str, exc: BaseException) -> None:
    log.error("%s: %s\n%s", ctx, exc, traceback.format_exc())


def pill(label: str, data: str, url: str | None = None) -> InlineKeyboardButton:
    if url:
        return InlineKeyboardButton(label, url=url)
    return InlineKeyboardButton(label, callback_data=data)


def back_row(label: str = "⚪  Back", data: str = "adm:panel") -> list[InlineKeyboardButton]:
    return [pill(label, data)]


# ─── DOWNLOADERS ──────────────────────────────────────────────────────────────
def _yt_progress_hook(job_id: str):
    def hook(d: dict) -> None:
        if job_id in cancel_flags:
            raise yt_dlp.utils.DownloadCancelled("cancelled by user")
        progress_state.setdefault(job_id, {}).update(d)
    return hook


def run_ytdlp(
    url: str, format_selector: str, out_dir: Path,
    job_id: str, proxy: str | None, audio_only: bool = False,
) -> Path | None:
    tmpl = str(out_dir / "%(title).80s.%(ext)s")
    opts: dict = {
        "outtmpl": tmpl,
        "format": format_selector,
        "proxy": proxy,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "progress_hooks": [_yt_progress_hook(job_id)],
        "extractor_args": YT_EXTRACTOR_ARGS,
        "restrictfilenames": False,
        "windowsfilenames": True,
    }
    if COOKIES_FILE.exists():
        opts["cookiefile"] = str(COOKIES_FILE)
    if audio_only:
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
            return None
        fname = ydl.prepare_filename(info)
        p = Path(fname)
        if audio_only:
            p = p.with_suffix(".mp3")
        if p.exists():
            return p
        files = sorted(out_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True)
        return files[0] if files else None


def yt_analyze(url: str, proxy: str | None) -> dict | None:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "proxy": proxy,
        "noplaylist": True,
        "extractor_args": YT_EXTRACTOR_ARGS,
    }
    if COOKIES_FILE.exists():
        opts["cookiefile"] = str(COOKIES_FILE)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)
    except Exception as e:
        log.warning("analyze failed %s: %s", url, e)
        return None


def run_gallery_dl(url: str, out_dir: Path) -> list[Path]:
    try:
        import gallery_dl
    except ImportError:
        return []
    try:
        gallery_dl.config.set(("extractor", "instagram"), "directory", [str(out_dir)])
        if COOKIES_FILE.exists():
            gallery_dl.config.set(("extractor", "instagram"), "cookies", str(COOKIES_FILE))
        job = gallery_dl.job.DownloadJob(url)
        job.run()
    except Exception as e:
        log.warning("gallery-dl failed: %s", e)
        return []
    files = sorted(out_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True)
    return [f for f in files if f.is_file()]


def run_instaloader_story(username: str, media_id: int, out_dir: Path) -> Path | None:
    try:
        import instaloader
    except ImportError:
        return None
    insta_user = cfg().get("insta_username") or ""
    if not insta_user:
        return None
    try:
        L = instaloader.Instaloader(
            dirname_pattern=str(out_dir),
            download_pictures=True,
            download_videos=True,
            download_video_thumbnails=False,
            save_metadata=False,
            post_metadata_txt_pattern="",
        )
        L.load_session_from_file(insta_user)
        item = instaloader.StoryItem.from_mediaid(L.context, media_id)
        L.download_storyitem(item, target=f"{username}_story")
    except Exception as e:
        log.warning("instaloader story failed: %s", e)
        return None
    files = sorted(out_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True)
    return files[0] if files else None


YT_QUALITIES = {
    "1080": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/best[height<=1080]",
    "720": "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/best[height<=720]",
    "480": "bv*[height<=480][ext=mp4]+ba[ext=m4a]/b[height<=480][ext=mp4]/best[height<=480]",
    "360": "bv*[height<=360][ext=mp4]+ba[ext=m4a]/b[height<=360][ext=mp4]/best[height<=360]",
    "audio": "bestaudio/best",
}


# ─── JOB CREATION ─────────────────────────────────────────────────────────────
def _new_job(user_id: int, url: str, kind: str, meta: dict | None = None) -> str:
    global _job_counter
    _job_counter += 1
    jid = f"{_job_counter:x}"
    pending_jobs[jid] = {
        "user_id": user_id,
        "url": url,
        "kind": kind,
        "meta": meta or {},
        "created": time.time(),
    }
    if len(pending_jobs) > 200:
        oldest = sorted(pending_jobs, key=lambda k: pending_jobs[k]["created"])[:50]
        for k in oldest:
            pending_jobs.pop(k, None)
    return jid


def _quality_keyboard(job_id: str, kind: str) -> InlineKeyboardMarkup:
    rows = []
    if kind in ("youtube", "generic"):
        rows.append([
            pill("🎬  1080p", f"q:{job_id}:1080"),
            pill("🎬  720p", f"q:{job_id}:720"),
        ])
        rows.append([
            pill("🎬  480p", f"q:{job_id}:480"),
            pill("🎬  360p", f"q:{job_id}:360"),
        ])
        rows.append([
            pill("🎵  Audio only", f"q:{job_id}:audio"),
        ])
    else:
        rows.append([pill("📥  Download", f"q:{job_id}:best")])
    rows.append([pill("⚪  Cancel", f"q:{job_id}:cancel")])
    return InlineKeyboardMarkup(rows)


def _cancel_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[pill("🔴  Cancel download", f"c:{job_id}")]])


# ─── PROGRESS LOOP ────────────────────────────────────────────────────────────
async def _progress_loop(bot, chat_id: int, msg_id: int, job_id: str, stop: asyncio.Event):
    last_pct = -1.0
    while not stop.is_set():
        await asyncio.sleep(4)
        if stop.is_set():
            break
        d = progress_state.get(job_id)
        if not d:
            continue
        status = d.get("status")
        if status == "downloading":
            downloaded = d.get("downloaded_bytes", 0)
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            speed = d.get("speed") or 0
            pct = (downloaded / total * 100) if total else 0
            if abs(pct - last_pct) < 3 and last_pct >= 0:
                continue  # skip unchanged
            last_pct = pct
            bar = make_bar(pct)
            text = (
                "<b>Downloading…</b>\n"
                f"<blockquote>{bar} {pct:.1f}%\n"
                f"📦 {human_size(downloaded)} / {human_size(total)}\n"
                f"⚡ {human_size(speed)}/s</blockquote>"
            )
        elif status == "finished":
            text = "<b>Download finished</b>\n<blockquote>📤 Uploading to Telegram…</blockquote>"
        else:
            continue
        try:
            await bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=msg_id,
                parse_mode=ParseMode.HTML,
                reply_markup=_cancel_keyboard(job_id),
            )
        except BadRequest:
            pass


# ─── DOWNLOAD FLOW ────────────────────────────────────────────────────────────
async def _start_download(
    bot, chat_id: int, msg_id: int, job_id: str, choice: str,
    user_id: int, url: str, kind: str,
):
    msg = None
    try:
        msg = await bot.edit_message_text(
            "<b>Queued…</b>\n<blockquote>⏳ Waiting for a download slot.</blockquote>",
            chat_id=chat_id, message_id=msg_id,
            parse_mode=ParseMode.HTML,
        )
    except BadRequest:
        pass

    job_dir = DOWNLOAD_DIR / f"job_{job_id}_{int(time.time())}"
    job_dir.mkdir(parents=True, exist_ok=True)

    stop_event = asyncio.Event()
    progress_state[job_id] = {}

    running_jobs[job_id] = {
        "user_id": user_id, "url": url, "kind": kind,
        "chat_id": chat_id, "msg_id": msg_id,
        "started": time.time(),
    }

    await acquire_slot()
    try:
        updater = asyncio.create_task(_progress_loop(bot, chat_id, msg_id, job_id, stop_event))
        files: list[Path] = []

        if kind == "ig_story":
            m = IG_STORY_RE.match(url)
            if m:
                username, sid = m.group(1), int(m.group(2))
                p = await asyncio.to_thread(run_instaloader_story, username, sid, job_dir)
                if p:
                    files = [p]

        if not files and kind in ("instagram", "generic"):
            proxy = proxy_pool.next()
            fmt = YT_QUALITIES.get(choice) if choice in YT_QUALITIES else YT_QUALITIES["1080"]
            try:
                p = await asyncio.to_thread(run_ytdlp, url, fmt, job_dir, job_id, proxy)
                if p:
                    files = [p]
            except Exception as e:
                log.warning("yt-dlp failed for %s: %s", url, e)
            if not files:
                files = await asyncio.to_thread(run_gallery_dl, url, job_dir)

        if not files and kind == "youtube":
            proxy = proxy_pool.next()
            fmt = YT_QUALITIES.get(choice, YT_QUALITIES["720"])
            audio_only = choice == "audio"
            p = await asyncio.to_thread(run_ytdlp, url, fmt, job_dir, job_id, proxy, audio_only)
            if p:
                files = [p]

        stop_event.set()
        await updater

        if not files:
            await _safe_edit_message(
                bot, chat_id, msg_id,
                "<b>Download failed</b>\n"
                "<blockquote>❌ Could not fetch media.\n"
                "Try again later or use a different link.</blockquote>",
            )
            return

        total_bytes = sum(f.stat().st_size for f in files)
        await _safe_edit_message(
            bot, chat_id, msg_id,
            "<b>Uploading…</b>\n"
            f"<blockquote>📤 {len(files)} file(s) · {human_size(total_bytes)}</blockquote>",
        )

        sent = 0
        for f in files[:10]:
            try:
                sz = f.stat().st_size
                if sz > cfg().get("max_file_size_mb", 2000) * 1024 * 1024:
                    await bot.send_message(
                        chat_id,
                        f"<b>Skipped</b>\n<blockquote>❌ {f.name} exceeds size limit.</blockquote>",
                        parse_mode=ParseMode.HTML,
                    )
                    continue
                if f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                    with open(f, "rb") as fh:
                        await bot.send_photo(chat_id, fh)
                elif f.suffix.lower() in (".mp3", ".m4a", ".opus", ".ogg"):
                    with open(f, "rb") as fh:
                        await bot.send_audio(chat_id, fh)
                else:
                    with open(f, "rb") as fh:
                        await bot.send_video(chat_id, fh, supports_streaming=True)
                sent += 1
            except Exception as e:
                log.warning("send_video/photo fail %s: %s", f, e)
                try:
                    with open(f, "rb") as fh:
                        await bot.send_document(chat_id, fh)
                    sent += 1
                except Exception as e2:
                    log.warning("send_document fail: %s", e2)

        await _safe_edit_message(
            bot, chat_id, msg_id,
            f"<b>Done</b>\n<blockquote>✅ Sent {sent} file(s).</blockquote>",
        )

    except yt_dlp.utils.DownloadCancelled:
        stop_event.set()
        try:
            await updater
        except Exception:
            pass
        await _safe_edit_message(bot, chat_id, msg_id,
            "<b>Cancelled</b>\n<blockquote>⚪ Download stopped.</blockquote>")
    except asyncio.CancelledError:
        stop_event.set()
        try:
            await updater
        except Exception:
            pass
        await _safe_edit_message(bot, chat_id, msg_id,
            "<b>Cancelled</b>\n<blockquote>⚪ Download killed.</blockquote>")
        raise
    except Exception as e:
        log_exception("download flow", e)
        stop_event.set()
        try:
            await updater
        except Exception:
            pass
        await _safe_edit_message(bot, chat_id, msg_id,
            f"<b>Error</b>\n<blockquote>❌ {type(e).__name__}: {str(e)[:200]}</blockquote>")
    finally:
        cancel_flags.discard(job_id)
        progress_state.pop(job_id, None)
        running_jobs.pop(job_id, None)
        await release_slot()
        try:
            for f in job_dir.iterdir():
                f.unlink(missing_ok=True)
            job_dir.rmdir()
        except Exception:
            pass


async def _safe_edit_message(bot, chat_id: int, msg_id: int, text: str):
    try:
        await bot.edit_message_text(
            text, chat_id=chat_id, message_id=msg_id, parse_mode=ParseMode.HTML,
        )
    except BadRequest:
        pass


# ─── ADMIN PANEL KEYBOARDS ────────────────────────────────────────────────────
def kb_admin_main() -> InlineKeyboardMarkup:
    m = cfg()
    maint_label = "🟢  Maint: OFF" if not m.get("maintenance") else "🔴  Maint: ON"
    return InlineKeyboardMarkup([
        [pill("📊  Stats", "adm:stats"), pill("⚙️  Config", "adm:cfg")],
        [pill("👥  Users", "adm:users"), pill("🌐  Proxies", "adm:px")],
        [pill("📋  Queue", "adm:q"), pill("📣  Broadcast", "adm:bc")],
        [pill("🍪  Cookies", "adm:ck"), pill("📸  Instagram", "adm:ig")],
        [pill(maint_label, "adm:maint")],
    ])


def kb_cfg() -> InlineKeyboardMarkup:
    c = cfg()
    auto = "🟢 ON" if c.get("auto_mode") else "🔴 OFF"
    yt = "🟢" if c.get("yt_enabled", True) else "🔴"
    ig = "🟢" if c.get("ig_enabled", True) else "🔴"
    st = "🟢" if c.get("stories_enabled", True) else "🔴"
    ge = "🟢" if c.get("generic_enabled", True) else "🔴"
    daily = c.get("daily_limit", 0)
    daily_label = f"{daily}" if daily > 0 else "∞"
    return InlineKeyboardMarkup([
        [pill(f"⚡ Concurrency: {c.get('max_concurrent', 3)}", "adm:cfg:maxc"),
         pill(f"⏱ Cooldown: {c.get('user_cooldown', 5)}s", "adm:cfg:cool")],
        [pill(f"🎬 Quality: {c.get('default_quality', '720')}p", "adm:cfg:dq"),
         pill(f"📊 Daily: {daily_label}", "adm:cfg:daily")],
        [pill(f"⚡ Auto Mode: {auto}", "adm:cfg:auto")],
        [pill(f"{yt}  YouTube", "adm:cfg:yt"),
         pill(f"{ig}  Instagram", "adm:cfg:ig")],
        [pill(f"{st}  Stories", "adm:cfg:st"),
         pill(f"{ge}  Generic", "adm:cfg:gen")],
        [pill("⚪  Back", "adm:panel")],
    ])


def kb_users_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [pill("🚫  Ban", "adm:u:ban"), pill("✅  Unban", "adm:u:unban")],
        [pill("♾  Add Unlimited", "adm:u:unlim"), pill("🚫  Remove Unlimited", "adm:u:ununlim")],
        [pill("🔄  Reset Daily", "adm:u:reset"), pill("📋  List Banned", "adm:u:listban")],
        [pill("📊  List Users", "adm:u:list"), pill("♾  List Unlimited", "adm:u:listunlim")],
        [pill("⚪  Back", "adm:panel")],
    ])


def kb_proxies() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [pill("🔄  Reload from File", "adm:px:reload"),
         pill("🔍  Test All", "adm:px:test")],
        [pill("♻️  Re-enable All Bad", "adm:px:reset")],
        [pill("⚪  Back", "adm:panel")],
    ])


def kb_cookies() -> InlineKeyboardMarkup:
    status = "✅ present" if COOKIES_FILE.exists() else "❌ missing"
    return InlineKeyboardMarkup([
        [pill(f"📄 Status: {status}", "adm:ck:status")],
        [pill("📤  Upload Cookies", "adm:ck:upload"),
         pill("🗑  Clear", "adm:ck:clear")],
        [pill("⚪  Back", "adm:panel")],
    ])


def kb_ig() -> InlineKeyboardMarkup:
    user = cfg().get("insta_username") or "—"
    return InlineKeyboardMarkup([
        [pill(f"👤 {user}", "adm:ig:status")],
        [pill("📝  Set Username", "adm:ig:set"),
         pill("🗑  Clear", "adm:ig:clear")],
        [pill("⚪  Back", "adm:panel")],
    ])


def kb_queue(refresh: bool = False) -> InlineKeyboardMarkup:
    rows = []
    for jid, info in list(running_jobs.items())[:8]:
        short_url = info["url"][:30] + "…" if len(info["url"]) > 30 else info["url"]
        uid = info["user_id"]
        rows.append([pill(f"🔴 Kill #{jid} — {uid}", f"adm:q:kill:{jid}")])
    if not rows:
        rows.append([pill("ℹ️ No running jobs", "adm:q")])
    rows.append([pill("🔄  Refresh", "adm:q"), pill("⚪  Back", "adm:panel")])
    return InlineKeyboardMarkup(rows)


def kb_cancel(cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[pill("🔴  Cancel", cb)]])


# ─── MESSAGE BUILDERS ─────────────────────────────────────────────────────────
def build_admin_main() -> str:
    c = cfg()
    uptime = int(time.time() - load_data().get("started_at", time.time()))
    h, rem = divmod(uptime, 3600)
    m, s = divmod(rem, 60)
    return (
        "<b>Admin Panel</b>\n"
        "<blockquote>"
        f"⚡ Running jobs: {len(running_jobs)}\n"
        f"⏳ Pending: {len(pending_jobs)}\n"
        f"👥 Known users: {len(_users_cache)}\n"
        f"🚫 Banned: {len(_bans_cache)}\n"
        f"🌐 Proxies: {proxy_pool.size}/{proxy_pool.total}\n"
        f"🕒 Uptime: {h}h {m}m {s}s"
        "</blockquote>"
    )


def build_stats() -> str:
    c = cfg()
    now = time.time()
    today = today_str()
    total_daily = 0
    for uid_str, u in _usage_cache.items():
        if u.get("date") == today:
            total_daily += int(u.get("count", 0))
    return (
        "<b>Bot Statistics</b>\n\n"
        "<b>Activity</b>\n"
        "<blockquote>"
        f"⚡ Running: {len(running_jobs)}\n"
        f"⏳ Pending: {len(pending_jobs)}\n"
        f"📊 Today downloads: {total_daily}\n"
        f"👥 Users: {len(_users_cache)}\n"
        f"🚫 Banned: {len(_bans_cache)}\n"
        f"♾ Unlimited: {len(_unlim_cache)}"
        "</blockquote>\n\n"
        "<b>Infrastructure</b>\n"
        "<blockquote>"
        f"🌐 Proxies alive: {proxy_pool.size}\n"
        f"🌐 Proxies dead: {proxy_pool.bad_count}\n"
        f"📦 Concurrency: {c.get('max_concurrent', 3)}\n"
        f"⏱ Cooldown: {c.get('user_cooldown', 5)}s\n"
        f"📊 Daily limit: {c.get('daily_limit', 0) or '∞'}"
        "</blockquote>\n\n"
        "<b>Features</b>\n"
        "<blockquote>"
        f"YouTube: {'✅' if c.get('yt_enabled') else '❌'} · "
        f"Instagram: {'✅' if c.get('ig_enabled') else '❌'}\n"
        f"Stories: {'✅' if c.get('stories_enabled') else '❌'} · "
        f"Generic: {'✅' if c.get('generic_enabled') else '❌'}\n"
        f"Auto mode: {'✅' if c.get('auto_mode') else '❌'} · "
        f"Maintenance: {'✅' if c.get('maintenance') else '❌'}"
        "</blockquote>"
    )


def build_queue_info() -> str:
    if not running_jobs:
        return (
            "<b>Queue</b>\n"
            "<blockquote>ℹ️ No running jobs right now.</blockquote>"
        )
    lines = []
    for jid, info in list(running_jobs.items())[:10]:
        dur = int(time.time() - info["started"])
        short = info["url"][:40] + "…" if len(info["url"]) > 40 else info["url"]
        lines.append(f"#{jid} · uid={info['user_id']} · {dur}s · {info['kind']}\n<code>{short}</code>")
    return (
        f"<b>Queue — {len(running_jobs)} running</b>\n"
        f"<blockquote>{'▬' * 20}\n" + "\n\n".join(lines) + "</blockquote>"
    )


def build_proxy_info() -> str:
    return (
        "<b>Proxies</b>\n"
        "<blockquote>"
        f"✅ Alive: {proxy_pool.size}\n"
        f"❌ Dead: {proxy_pool.bad_count}\n"
        f"📊 Total: {proxy_pool.total}\n"
        "</blockquote>\n\n"
        "<i>Test all → checks every proxy against api.ipify.org\n"
        "Bad ones get persisted and skipped until you re-enable.</i>"
    )


def build_user_list(only_banned: bool = False, only_unlim: bool = False) -> str:
    if only_banned:
        users = sorted(_bans_cache)
        title = "Banned Users"
        emoji = "🚫"
    elif only_unlim:
        users = sorted(_unlim_cache | OWNER_IDS)
        title = "Unlimited Users"
        emoji = "♾"
    else:
        users = sorted(int(k) for k in _users_cache.keys() if k.isdigit())
        title = "All Users"
        emoji = "👥"
    if not users:
        return f"<b>{title}</b>\n<blockquote>No users.</blockquote>"
    lines = []
    for uid in users[:50]:
        tag = "👑" if is_owner(uid) else ""
        extra = " · ♾" if uid in _unlim_cache else ""
        used = get_daily_count(uid)
        lines.append(f"{emoji} {tag}<code>{uid}</code> · today: {used}{extra}")
    body = "\n".join(lines)
    if len(users) > 50:
        body += f"\n\n… and {len(users) - 50} more"
    return f"<b>{title} ({len(users)})</b>\n<blockquote>{body}</blockquote>"


def build_cookies_info() -> str:
    exists = COOKIES_FILE.exists()
    size = COOKIES_FILE.stat().st_size if exists else 0
    return (
        "<b>Cookies</b>\n"
        "<blockquote>"
        f"Status: {'✅ present' if exists else '❌ missing'}\n"
        f"Size: {human_size(size) if exists else '—'}\n"
        f"Path: <code>{COOKIES_FILE}</code>"
        "</blockquote>\n\n"
        "<i>Enables login-only / age-gated YouTube content.</i>"
    )


def build_ig_info() -> str:
    user = cfg().get("insta_username") or "—"
    return (
        "<b>Instagram Session</b>\n"
        "<blockquote>"
        f"👤 Username: {user}\n"
        "</blockquote>\n\n"
        "<i>Required for Stories. Run once on host:\n"
        f"<code>instaloader --login={user if user != '—' else 'YOUR_ACCOUNT'}</code></i>"
    )


# ─── USER-FACING HELP ─────────────────────────────────────────────────────────
HELP_TEXT = (
    "<b>Downloader Bot</b>\n"
    "<blockquote>"
    "📥 Send a link:\n"
    "• YouTube / Shorts\n"
    "• Instagram Reels / Posts / Stories\n"
    "• 1500+ other sites\n\n"
    "I'll ask for quality, then send the file."
    "</blockquote>\n\n"
    "<b>Commands</b>\n"
    "<blockquote>"
    "<code>/start</code> — show this\n"
    "<code>/status</code> — bot status\n"
    "</blockquote>"
)


# ─── ADMIN CALLBACK HANDLER ───────────────────────────────────────────────────
async def adm_router(update: Update, context: ContextTypes.DEFAULT_TYPE, data: str):
    q = update.callback_query
    uid = q.from_user.id

    if not is_owner(uid):
        await _safe_answer(q, "Admin only.", show_alert=True)
        return

    await _safe_answer(q)
    pending_input.pop(uid, None)

    # main panel
    if data == "adm:panel":
        await _safe_edit(q.message, build_admin_main(), reply_markup=kb_admin_main(), parse_mode=ParseMode.HTML)
        return

    if data == "adm:stats":
        await _safe_edit(q.message, build_stats(), reply_markup=kb_admin_main(), parse_mode=ParseMode.HTML)
        return

    # config
    if data == "adm:cfg":
        await _safe_edit(q.message, "<b>Configuration</b>\n<blockquote>Tap any setting to change it.</blockquote>",
                         reply_markup=kb_cfg(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:cfg:maxc":
        pending_input[uid] = "cfg:maxc"
        await _safe_edit(q.message,
            "<b>Set Concurrency</b>\n<blockquote>Send a number (1–50).\nMax simultaneous downloads.</blockquote>",
            reply_markup=kb_cancel("adm:cfg"), parse_mode=ParseMode.HTML)
        return
    if data == "adm:cfg:cool":
        pending_input[uid] = "cfg:cool"
        await _safe_edit(q.message,
            "<b>Set Cooldown</b>\n<blockquote>Send seconds (0–300).\nPer-user delay between requests.</blockquote>",
            reply_markup=kb_cancel("adm:cfg"), parse_mode=ParseMode.HTML)
        return
    if data == "adm:cfg:dq":
        pending_input[uid] = "cfg:dq"
        await _safe_edit(q.message,
            "<b>Set Default Quality</b>\n<blockquote>Send one of: <code>1080</code>, <code>720</code>, <code>480</code>, <code>360</code>, <code>audio</code></blockquote>",
            reply_markup=kb_cancel("adm:cfg"), parse_mode=ParseMode.HTML)
        return
    if data == "adm:cfg:daily":
        pending_input[uid] = "cfg:daily"
        await _safe_edit(q.message,
            "<b>Set Daily Limit</b>\n<blockquote>Send <code>0</code> for unlimited, or a number (1–100).</blockquote>",
            reply_markup=kb_cancel("adm:cfg"), parse_mode=ParseMode.HTML)
        return
    if data == "adm:cfg:auto":
        set_config("auto_mode", not cfg().get("auto_mode", False))
        await _safe_edit(q.message, "<b>Configuration</b>\n<blockquote>Tap any setting to change it.</blockquote>",
                         reply_markup=kb_cfg(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:cfg:yt":
        set_config("yt_enabled", not cfg().get("yt_enabled", True))
        await _safe_edit(q.message, "<b>Configuration</b>\n<blockquote>Tap any setting to change it.</blockquote>",
                         reply_markup=kb_cfg(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:cfg:ig":
        set_config("ig_enabled", not cfg().get("ig_enabled", True))
        await _safe_edit(q.message, "<b>Configuration</b>\n<blockquote>Tap any setting to change it.</blockquote>",
                         reply_markup=kb_cfg(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:cfg:st":
        set_config("stories_enabled", not cfg().get("stories_enabled", True))
        await _safe_edit(q.message, "<b>Configuration</b>\n<blockquote>Tap any setting to change it.</blockquote>",
                         reply_markup=kb_cfg(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:cfg:gen":
        set_config("generic_enabled", not cfg().get("generic_enabled", True))
        await _safe_edit(q.message, "<b>Configuration</b>\n<blockquote>Tap any setting to change it.</blockquote>",
                         reply_markup=kb_cfg(), parse_mode=ParseMode.HTML)
        return

    # users
    if data == "adm:users":
        await _safe_edit(q.message,
            f"<b>Users</b>\n<blockquote>👥 Total: {len(_users_cache)}\n🚫 Banned: {len(_bans_cache)}\n♾ Unlimited: {len(_unlim_cache)}</blockquote>",
            reply_markup=kb_users_menu(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:u:ban":
        pending_input[uid] = "u:ban"
        await _safe_edit(q.message, "<b>Ban User</b>\n<blockquote>Send the user ID to ban.</blockquote>",
                         reply_markup=kb_cancel("adm:users"), parse_mode=ParseMode.HTML)
        return
    if data == "adm:u:unban":
        pending_input[uid] = "u:unban"
        await _safe_edit(q.message, "<b>Unban User</b>\n<blockquote>Send the user ID to unban.</blockquote>",
                         reply_markup=kb_cancel("adm:users"), parse_mode=ParseMode.HTML)
        return
    if data == "adm:u:unlim":
        pending_input[uid] = "u:unlim"
        await _safe_edit(q.message, "<b>Add Unlimited</b>\n<blockquote>Send the user ID to give unlimited daily quota.</blockquote>",
                         reply_markup=kb_cancel("adm:users"), parse_mode=ParseMode.HTML)
        return
    if data == "adm:u:ununlim":
        pending_input[uid] = "u:ununlim"
        await _safe_edit(q.message, "<b>Remove Unlimited</b>\n<blockquote>Send the user ID.</blockquote>",
                         reply_markup=kb_cancel("adm:users"), parse_mode=ParseMode.HTML)
        return
    if data == "adm:u:reset":
        pending_input[uid] = "u:reset"
        await _safe_edit(q.message, "<b>Reset Daily Quota</b>\n<blockquote>Send the user ID.</blockquote>",
                         reply_markup=kb_cancel("adm:users"), parse_mode=ParseMode.HTML)
        return
    if data == "adm:u:listban":
        await _safe_edit(q.message, build_user_list(only_banned=True), reply_markup=kb_users_menu(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:u:list":
        await _safe_edit(q.message, build_user_list(), reply_markup=kb_users_menu(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:u:listunlim":
        await _safe_edit(q.message, build_user_list(only_unlim=True), reply_markup=kb_users_menu(), parse_mode=ParseMode.HTML)
        return

    # proxies
    if data == "adm:px":
        await _safe_edit(q.message, build_proxy_info(), reply_markup=kb_proxies(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:px:reload":
        proxy_pool.load()
        await _safe_edit(q.message,
            f"<b>Proxies Reloaded</b>\n<blockquote>🌐 {proxy_pool.size} loaded.\n❌ {proxy_pool.bad_count} still disabled.</blockquote>",
            reply_markup=kb_proxies(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:px:test":
        await _safe_edit(q.message,
            f"<b>Testing {proxy_pool.size} proxies…</b>\n<blockquote>🔍 This takes 10–30 seconds.</blockquote>",
            reply_markup=kb_proxies(), parse_mode=ParseMode.HTML)
        good, bad, _ = await test_all_proxies()
        await _safe_edit(q.message,
            f"<b>Test Complete</b>\n"
            f"<blockquote>✅ Working: {good}\n❌ Failed: {bad}\n"
            f"📊 Now active: {proxy_pool.size}</blockquote>",
            reply_markup=kb_proxies(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:px:reset":
        proxy_pool.reset_bad()
        await _safe_edit(q.message,
            f"<b>Re-enabled All</b>\n<blockquote>♻️ {proxy_pool.size} proxies active.</blockquote>",
            reply_markup=kb_proxies(), parse_mode=ParseMode.HTML)
        return

    # queue
    if data == "adm:q":
        await _safe_edit(q.message, build_queue_info(), reply_markup=kb_queue(), parse_mode=ParseMode.HTML)
        return
    if data.startswith("adm:q:kill:"):
        jid = data.split("adm:q:kill:", 1)[1]
        if jid in running_jobs:
            cancel_flags.add(jid)
            await _safe_answer(q, "Kill signal sent.", show_alert=True)
        else:
            await _safe_answer(q, "Job already gone.", show_alert=True)
        await _safe_edit(q.message, build_queue_info(), reply_markup=kb_queue(), parse_mode=ParseMode.HTML)
        return

    # cookies
    if data == "adm:ck":
        await _safe_edit(q.message, build_cookies_info(), reply_markup=kb_cookies(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:ck:status":
        await _safe_edit(q.message, build_cookies_info(), reply_markup=kb_cookies(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:ck:upload":
        pending_input[uid] = "ck:upload"
        await _safe_edit(q.message,
            "<b>Upload Cookies</b>\n<blockquote>Send the cookies.txt file as a document.</blockquote>",
            reply_markup=kb_cancel("adm:ck"), parse_mode=ParseMode.HTML)
        return
    if data == "adm:ck:clear":
        try:
            COOKIES_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        await _safe_edit(q.message, build_cookies_info(), reply_markup=kb_cookies(), parse_mode=ParseMode.HTML)
        return

    # instagram
    if data == "adm:ig":
        await _safe_edit(q.message, build_ig_info(), reply_markup=kb_ig(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:ig:status":
        await _safe_edit(q.message, build_ig_info(), reply_markup=kb_ig(), parse_mode=ParseMode.HTML)
        return
    if data == "adm:ig:set":
        pending_input[uid] = "ig:set"
        await _safe_edit(q.message,
            "<b>Instagram Username</b>\n<blockquote>Send the username (session must already exist on host).</blockquote>",
            reply_markup=kb_cancel("adm:ig"), parse_mode=ParseMode.HTML)
        return
    if data == "adm:ig:clear":
        set_config("insta_username", "")
        await _safe_edit(q.message, build_ig_info(), reply_markup=kb_ig(), parse_mode=ParseMode.HTML)
        return

    # broadcast
    if data == "adm:bc":
        pending_input[uid] = "bc"
        await _safe_edit(q.message,
            "<b>Broadcast</b>\n<blockquote>Send the message text to send to all users.</blockquote>",
            reply_markup=kb_cancel("adm:panel"), parse_mode=ParseMode.HTML)
        return

    # maintenance
    if data == "adm:maint":
        set_config("maintenance", not cfg().get("maintenance", False))
        await _safe_edit(q.message, build_admin_main(), reply_markup=kb_admin_main(), parse_mode=ParseMode.HTML)
        return


# ─── MAIN CALLBACK ROUTER ─────────────────────────────────────────────────────
async def cb_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q:
        return
    data = q.data or ""
    uid = q.from_user.id

    if data.startswith("adm:"):
        await adm_router(update, context, data)
        return

    # download-quality buttons
    if data.startswith("q:"):
        parts = data.split(":")
        if len(parts) < 3:
            await _safe_answer(q)
            return
        jid, choice = parts[1], parts[2]
        job = pending_jobs.get(jid)
        if not job:
            await _safe_answer(q, "Job expired.", show_alert=True)
            return
        if job["user_id"] != uid:
            await _safe_answer(q, "Not your job.", show_alert=True)
            return
        await _safe_answer(q)

        if choice == "cancel":
            pending_jobs.pop(jid, None)
            await _safe_edit(q.message, "<b>Cancelled</b>\n<blockquote>⚪ Nothing downloaded.</blockquote>", parse_mode=ParseMode.HTML)
            return

        pending_jobs.pop(jid, None)

        # quota re-check
        allowed, used, limit = check_quota(uid)
        if not allowed:
            await _safe_edit(q.message,
                f"<b>Daily Limit Reached</b>\n<blockquote>📊 Used: {used}/{limit}\nWait for tomorrow or contact admin.</blockquote>",
                parse_mode=ParseMode.HTML)
            return
        increment_quota(uid)

        await _start_download(
            context.bot, q.message.chat_id, q.message.message_id,
            jid, choice, uid, job["url"], job["kind"],
        )
        return

    # cancel during download
    if data.startswith("c:"):
        jid = data.split(":", 1)[1]
        if jid in running_jobs:
            cancel_flags.add(jid)
            await _safe_answer(q, "Cancel signal sent.", show_alert=True)
        else:
            await _safe_answer(q, "Already finished.", show_alert=True)
        return

    await _safe_answer(q)


# ─── TEXT / DOCUMENT HANDLERS ─────────────────────────────────────────────────
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.text:
        return
    uid = update.effective_user.id
    text = msg.text.strip()
    register_user(uid, update.effective_user.username)

    # maintenance gate
    if cfg().get("maintenance") and not is_owner(uid):
        await msg.reply_text(
            "<b>Maintenance Mode</b>\n<blockquote>🚧 Bot is temporarily unavailable.\nPlease try again later.</blockquote>",
            parse_mode=ParseMode.HTML,
        )
        return

    if is_banned(uid):
        await msg.reply_text(
            f"<b>Banned</b>\n<blockquote>🚫 You are banned.\nContact @{OWNER_USERNAME}</blockquote>",
            parse_mode=ParseMode.HTML,
        )
        return

    # pending admin input
    action = pending_input.get(uid)
    if action and is_owner(uid) and update.effective_chat.type == "private":
        pending_input.pop(uid, None)
        await _handle_admin_input(update, context, action, text)
        return

    # link detection
    url = extract_first_url(text)
    if not url:
        return
    kind = classify_url(url)
    if not kind:
        return

    ok, reason = feature_allowed(kind)
    if not ok:
        await msg.reply_text(
            f"<b>Disabled</b>\n<blockquote>🚫 {reason}.</blockquote>",
            parse_mode=ParseMode.HTML,
        )
        return

    allowed, used, limit = check_quota(uid)
    if not allowed:
        await msg.reply_text(
            f"<b>Daily Limit Reached</b>\n<blockquote>📊 Used: {used}/{limit}\nWait until tomorrow.</blockquote>",
            parse_mode=ParseMode.HTML,
        )
        return

    status = await msg.reply_text(
        "<b>Analyzing…</b>\n<blockquote>🔍 Checking the link.</blockquote>",
        parse_mode=ParseMode.HTML,
    )

    proxy = proxy_pool.next()
    meta: dict = {}
    if kind in ("youtube", "generic"):
        info = await asyncio.to_thread(yt_analyze, url, proxy)
        if info:
            meta = {
                "title": info.get("title", ""),
                "duration": info.get("duration", 0),
                "uploader": info.get("uploader", ""),
            }

    jid = _new_job(uid, url, kind, meta)
    title = meta.get("title") or "Media"
    dur = meta.get("duration") or 0
    dur_str = f"{int(dur)//60}:{int(dur)%60:02d}" if dur else "—"

    text_out = (
        f"<b>{title[:100]}</b>\n"
        "<blockquote>"
        f"🎬 {kind.capitalize()} · ⏱ {dur_str}\n"
        "Pick a quality:"
        "</blockquote>"
    )

    # auto mode → skip picker
    if cfg().get("auto_mode"):
        pending_jobs.pop(jid, None)
        await _safe_edit(status, text_out, parse_mode=ParseMode.HTML)
        increment_quota(uid)
        await _start_download(
            context.bot, msg.chat_id, status.message_id,
            jid, cfg().get("default_quality", "720"), uid, url, kind,
        )
        return

    await _safe_edit(status, text_out, parse_mode=ParseMode.HTML,
                     reply_markup=_quality_keyboard(jid, kind))


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.document:
        return
    uid = update.effective_user.id
    if not is_owner(uid):
        return
    action = pending_input.get(uid)
    if action != "ck:upload":
        return
    pending_input.pop(uid, None)
    try:
        f = await msg.document.get_file()
        await f.download_to_drive(str(COOKIES_FILE))
        await msg.reply_text(
            f"<b>Cookies Saved</b>\n<blockquote>✅ {human_size(COOKIES_FILE.stat().st_size)}</blockquote>",
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        await msg.reply_text(f"❌ Save failed: {e}")


async def _handle_admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE,
                              action: str, text: str):
    msg = update.message
    if action == "cfg:maxc":
        try:
            v = int(text)
            if not (1 <= v <= 50):
                raise ValueError
            set_config("max_concurrent", v)
            await msg.reply_text(f"<b>Set</b>\n<blockquote>⚡ Concurrency: {v}</blockquote>", parse_mode=ParseMode.HTML)
        except ValueError:
            await msg.reply_text("❌ Send a number 1–50.")
        return
    if action == "cfg:cool":
        try:
            v = float(text)
            if not (0 <= v <= 300):
                raise ValueError
            set_config("user_cooldown", v)
            await msg.reply_text(f"<b>Set</b>\n<blockquote>⏱ Cooldown: {v}s</blockquote>", parse_mode=ParseMode.HTML)
        except ValueError:
            await msg.reply_text("❌ Send a number 0–300.")
        return
    if action == "cfg:dq":
        v = text.strip().lower()
        if v not in ("1080", "720", "480", "360", "audio"):
            await msg.reply_text("❌ Use: 1080 / 720 / 480 / 360 / audio")
            return
        set_config("default_quality", v)
        await msg.reply_text(f"<b>Set</b>\n<blockquote>🎬 Quality: {v}</blockquote>", parse_mode=ParseMode.HTML)
        return
    if action == "cfg:daily":
        try:
            v = int(text)
            if v < 0:
                raise ValueError
            set_config("daily_limit", v)
            await msg.reply_text(f"<b>Set</b>\n<blockquote>📊 Daily: {v if v else '∞'}</blockquote>", parse_mode=ParseMode.HTML)
        except ValueError:
            await msg.reply_text("❌ Send a non-negative integer.")
        return
    if action in ("u:ban", "u:unban", "u:unlim", "u:ununlim", "u:reset"):
        try:
            target = int(text.strip())
        except ValueError:
            await msg.reply_text("❌ Send a number.")
            return
        if action == "u:ban":
            set_ban(target, True)
            await msg.reply_text(f"<b>Banned</b>\n<blockquote>🚫 <code>{target}</code></blockquote>", parse_mode=ParseMode.HTML)
        elif action == "u:unban":
            set_ban(target, False)
            await msg.reply_text(f"<b>Unbanned</b>\n<blockquote>✅ <code>{target}</code></blockquote>", parse_mode=ParseMode.HTML)
        elif action == "u:unlim":
            set_unlimited(target, True)
            await msg.reply_text(f"<b>Unlimited</b>\n<blockquote>♾ <code>{target}</code></blockquote>", parse_mode=ParseMode.HTML)
        elif action == "u:ununlim":
            set_unlimited(target, False)
            await msg.reply_text(f"<b>Removed</b>\n<blockquote>🚫 <code>{target}</code></blockquote>", parse_mode=ParseMode.HTML)
        elif action == "u:reset":
            reset_quota(target)
            await msg.reply_text(f"<b>Reset</b>\n<blockquote>🔄 <code>{target}</code></blockquote>", parse_mode=ParseMode.HTML)
        return
    if action == "ig:set":
        v = text.strip().lstrip("@")
        if not v:
            await msg.reply_text("❌ Empty.")
            return
        set_config("insta_username", v)
        await msg.reply_text(f"<b>Set</b>\n<blockquote>👤 {v}</blockquote>", parse_mode=ParseMode.HTML)
        return
    if action == "bc":
        users = set(int(k) for k in _users_cache.keys() if k.isdigit())
        users.update(OWNER_IDS)
        sent = failed = 0
        for u in users:
            try:
                await context.bot.send_message(u, text)
                sent += 1
                await asyncio.sleep(0.05)
            except Exception:
                failed += 1
        await msg.reply_text(
            f"<b>Broadcast Done</b>\n<blockquote>✅ Sent: {sent}\n❌ Failed: {failed}</blockquote>",
            parse_mode=ParseMode.HTML,
        )
        return


# ─── USER COMMANDS ────────────────────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    register_user(uid, update.effective_user.username)

    if cfg().get("maintenance") and not is_owner(uid):
        await update.message.reply_text(
            "<b>Maintenance Mode</b>\n<blockquote>🚧 Bot is under maintenance.</blockquote>",
            parse_mode=ParseMode.HTML,
        )
        return

    if is_banned(uid):
        await update.message.reply_text(
            f"<b>Banned</b>\n<blockquote>🚫 You are banned.\nContact @{OWNER_USERNAME}</blockquote>",
            parse_mode=ParseMode.HTML,
        )
        return

    await update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    c = cfg()
    await update.message.reply_text(
        "<b>Status</b>\n"
        "<blockquote>"
        f"🌐 Proxies alive: {proxy_pool.size}\n"
        f"⚡ Running: {len(running_jobs)}\n"
        f"⏳ Pending: {len(pending_jobs)}\n"
        f"📊 Your daily: {get_daily_count(update.effective_user.id)}"
        f"/{c.get('daily_limit', 0) or '∞'}\n"
        "</blockquote>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    await update.message.reply_text(build_admin_main(), reply_markup=kb_admin_main(), parse_mode=ParseMode.HTML)


async def cmd_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_admin(update, context)


async def cmd_config(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    await update.message.reply_text(
        "<b>Configuration</b>\n<blockquote>Tap any setting to change it.</blockquote>",
        reply_markup=kb_cfg(), parse_mode=ParseMode.HTML,
    )


async def cmd_proxies(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    await update.message.reply_text(build_proxy_info(), reply_markup=kb_proxies(), parse_mode=ParseMode.HTML)


async def cmd_users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    await update.message.reply_text(
        f"<b>Users</b>\n<blockquote>👥 {len(_users_cache)} · 🚫 {len(_bans_cache)} · ♾ {len(_unlim_cache)}</blockquote>",
        reply_markup=kb_users_menu(), parse_mode=ParseMode.HTML,
    )


async def cmd_cookies_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    await update.message.reply_text(build_cookies_info(), reply_markup=kb_cookies(), parse_mode=ParseMode.HTML)


async def cmd_broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    text = " ".join(context.args).strip() if context.args else ""
    if not text and update.message.reply_to_message:
        text = (update.message.reply_to_message.text or update.message.reply_to_message.caption or "").strip()
    if not text:
        await update.message.reply_text("Usage: /broadcast <message>")
        return
    await _handle_admin_input(update, context, "bc", text)


async def cmd_addunlim(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id) or not context.args:
        return
    try:
        uid = int(context.args[0])
        set_unlimited(uid, True)
        await update.message.reply_text(f"♾ <code>{uid}</code> unlimited", parse_mode=ParseMode.HTML)
    except ValueError:
        pass


async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id) or not context.args:
        return
    try:
        uid = int(context.args[0])
        set_ban(uid, True)
        await update.message.reply_text(f"🚫 <code>{uid}</code> banned", parse_mode=ParseMode.HTML)
    except ValueError:
        pass


async def cmd_unban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id) or not context.args:
        return
    try:
        uid = int(context.args[0])
        set_ban(uid, False)
        await update.message.reply_text(f"✅ <code>{uid}</code> unbanned", parse_mode=ParseMode.HTML)
    except ValueError:
        pass


# ─── ERROR HANDLER ────────────────────────────────────────────────────────────
async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if isinstance(err, (Conflict, NetworkError, BadRequest, Forbidden)):
        log.warning("handled: %s", err)
        return
    log_exception("unhandled", err if isinstance(err, BaseException) else Exception(str(err)))


# ─── SHUTDOWN ─────────────────────────────────────────────────────────────────
async def _shutdown(application: Application):
    total = len(running_jobs)
    log.info("shutdown: cancelling %d running job(s)", total)
    for jid in list(running_jobs.keys()):
        cancel_flags.add(jid)
    await asyncio.sleep(1.0)
    log.info("shutdown complete")


# ─── MAIN ─────────────────────────────────────────────────────────────────────
def main():
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .base_url(f"{LOCAL_API_URL}/bot")
        .local_mode(True)
        .read_timeout(120)
        .write_timeout(600)
        .connect_timeout(30)
        .post_shutdown(_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("panel", cmd_panel))
    app.add_handler(CommandHandler("config", cmd_config))
    app.add_handler(CommandHandler("proxies", cmd_proxies))
    app.add_handler(CommandHandler("users", cmd_users_cmd))
    app.add_handler(CommandHandler("cookies", cmd_cookies_cmd))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast_cmd))
    app.add_handler(CommandHandler("addunlim", cmd_addunlim))
    app.add_handler(CommandHandler("ban", cmd_ban))
    app.add_handler(CommandHandler("unban", cmd_unban))

    app.add_handler(CallbackQueryHandler(cb_router))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    app.add_error_handler(on_error)

    log.info("Bot starting… owners=%s proxies=%d local=%s",
             OWNER_IDS, proxy_pool.size, LOCAL_API_URL)
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
