"""بوت الصوتيات — ملف واحد كامل بلغة Python ومكتبة aiogram 3.

طريقة التشغيل:
    pip install aiogram aiohttp aiosqlite python-dotenv
    export BOT_TOKEN="توكن_البوت_من_BotFather"
    python bot.py

النشر على Railway:
    1. ارفع هذا الملف (bot.py) وملف requirements.txt.
    2. من Variables أضف BOT_TOKEN.
    3. Start Command: python bot.py
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from html import escape
from typing import Any
from urllib.parse import quote, urlparse

import aiohttp
import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramNetworkError,
)
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("audio_bot")

# ==================== الإعدادات الثابتة ====================

TELEGRAM_MAX_BYTES = 50 * 1000 * 1000  # 50MB حد آمن لتيليغرام
CHUNK_SIZE = 64 * 1024  # 64KB
SUPPORTED_FORMATS = {"mp3", "wav", "ogg", "oga", "flac", "opus", "m4a", "webm"}
FORMAT_PRIORITY = {
    "mp3": 0,
    "m4a": 1,
    "ogg": 2,
    "oga": 2,
    "opus": 3,
    "flac": 4,
    "wav": 5,
    "webm": 6,
}

PRESET_CATEGORIES: dict[str, str] = {
    "موسيقى هادئة": "calm relaxing ambient music",
    "اصوات طبيعة": "nature sounds rain forest birds",
    "مؤثرات صوتية": "sound effect sfx",
    "موسيقى العاب": "video game music chiptune soundtrack",
    "اصوات مرعبة": "horror scary spooky sound",
}

HISTORY_BUTTON_TEXT = "سجل البحث"
WELCOME_TEXT = "هلا بيك ببوت الصوتيات، اكتب اسم اي صوت او موسيقى تريدها واني ادورلك عليها."
SEARCHING_TEXT = "جاري البحث..."
NO_RESULTS_TEXT = "ما لقيت شي، جرب كلمة ثانية او اكتب بالانكليزي."
ERROR_TEXT = "صار خطأ جرب غير ملف."

HELP_TEXT = (
    "🎧 <b>طريقة استخدام بوت الصوتيات:</b>\n"
    "• اكتب أي كلمة أو اسم صوت أو موسيقى (يفضّل بالانكليزي لنتائج أكثر).\n"
    "• أو اختار من الأزرار الجاهزة بالقائمة بالأسفل.\n"
    "• دوس على أي نتيجة حتى أنزّلها وأرفعها إلك كملف صوتي.\n"
    "• الحد الأقصى لرفع الملف عبر تيليغرام هو 50 ميغا، وإذا أكبر أنطيك رابط المصدر.\n"
    "• تقدر ترجع لآخر عملياتك من زر «سجل البحث»."
)


@dataclass(frozen=True)
class Settings:
    bot_token: str
    jamendo_client_id: str | None = None
    freesound_api_key: str | None = None
    db_path: str = "data/bot.db"
    results_per_page: int = 10
    max_file_bytes: int = TELEGRAM_MAX_BYTES
    request_timeout_sec: int = 15
    download_timeout_sec: int = 120
    max_history_per_user: int = 15
    log_level: str = "INFO"
    user_agent: str = "AudioBotTelegram/1.0 (+https://t.me/; open-audio-search)"


def load_settings() -> Settings:
    token = os.getenv(
        "BOT_TOKEN", "9122183334:AAEV_n-5v0sRb2KdTMUaUAhIVxA82UTlVP0"
    ).strip()
    if not token:
        raise RuntimeError(
            "متغير البيئة BOT_TOKEN غير موجود. أضفه في Railway أو في ملف .env ثم أعد التشغيل."
        )

    max_bytes = TELEGRAM_MAX_BYTES
    raw_mb = os.getenv("MAX_FILE_SIZE_MB", "").strip()
    if raw_mb:
        try:
            mb = float(raw_mb)
            if 1 <= mb <= 50:
                max_bytes = int(mb * 1_000_000)
        except ValueError:
            pass

    return Settings(
        bot_token=token,
        jamendo_client_id=os.getenv("JAMENDO_CLIENT_ID", "").strip() or None,
        freesound_api_key=os.getenv("FREESOUND_API_KEY", "").strip() or None,
        db_path=os.getenv("DB_PATH", "data/bot.db").strip() or "data/bot.db",
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        max_file_bytes=max_bytes,
    )


# ==================== النماذج وأدوات التنسيق ====================


def make_track_id(source: str, download_url: str) -> str:
    return hashlib.sha1(f"{source}|{download_url}".encode("utf-8")).hexdigest()[:12]


def format_size_mb(size_bytes: int | None) -> str:
    if not size_bytes or size_bytes <= 0:
        return "غير معروف"
    mb = size_bytes / (1024 * 1024)
    if mb < 0.1:
        return f"{max(1, round(size_bytes / 1024))} ك.ب"
    return f"{mb:.1f} ميغا"


def format_size_short(size_bytes: int | None) -> str:
    if not size_bytes or size_bytes <= 0:
        return ""
    mb = size_bytes / (1024 * 1024)
    if mb < 0.1:
        return f"{max(1, round(size_bytes / 1024))}KB"
    return f"{mb:.1f}MB"


def format_duration(duration_sec: float | None) -> str:
    if duration_sec is None or duration_sec <= 0:
        return ""
    total = int(round(duration_sec))
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def clean_title(raw: str, max_len: int = 100) -> str:
    title = re.sub(r"\s+", " ", (raw or "").strip())
    if title.lower().startswith("file:"):
        title = title[5:].strip()
    title = re.sub(r"\.(mp3|wav|ogg|oga|flac|opus|m4a|webm)$", "", title, flags=re.IGNORECASE)
    title = title.replace("_", " ").strip(" -–—")
    if not title:
        title = "ملف صوتي"
    if len(title) > max_len:
        title = title[: max_len - 1].rstrip() + "…"
    return title


def sanitize_filename(title: str, audio_format: str) -> str:
    ext = (audio_format or "mp3").lower().strip(".")
    if ext not in SUPPORTED_FORMATS:
        ext = "mp3"
    safe = re.sub(r'[\\/*?:"<>|\r\n\t]+', "_", (title or "audio").strip())
    safe = re.sub(r"\s+", " ", safe).strip(" ._")[:80] or "audio"
    return f"{safe}.{ext}"


def parse_duration(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    text = str(value).strip()
    if not text:
        return None
    if ":" in text:
        parts = text.split(":")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        if len(nums) == 3:
            total = nums[0] * 3600 + nums[1] * 60 + nums[2]
        elif len(nums) == 2:
            total = nums[0] * 60 + nums[1]
        else:
            return None
        return total if total > 0 else None
    try:
        num = float(text)
        return num if num > 0 else None
    except ValueError:
        return None


def parse_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        num = int(float(str(value).strip()))
        return num if num > 0 else None
    except ValueError:
        return None


def extract_format(
    url: str | None = None,
    filetype: str | None = None,
    mime: str | None = None,
) -> str:
    if filetype:
        ext = filetype.lower().strip().lstrip(".")
        if ext == "mpeg":
            return "MP3"
        if ext == "wave":
            return "WAV"
        if ext in SUPPORTED_FORMATS:
            return "OGG" if ext == "oga" else ext.upper()
    if url:
        path = urlparse(url).path.lower()
        if "." in path:
            ext = path.rsplit(".", 1)[-1]
            if ext in SUPPORTED_FORMATS:
                return "OGG" if ext == "oga" else ext.upper()
    if mime:
        m = mime.lower().split(";")[0].strip()
        mime_map = {
            "audio/mpeg": "MP3",
            "audio/mp3": "MP3",
            "audio/wav": "WAV",
            "audio/x-wav": "WAV",
            "audio/wave": "WAV",
            "audio/ogg": "OGG",
            "application/ogg": "OGG",
            "audio/vorbis": "OGG",
            "audio/flac": "FLAC",
            "audio/x-flac": "FLAC",
            "audio/opus": "OPUS",
            "audio/mp4": "M4A",
            "audio/x-m4a": "M4A",
            "audio/aac": "M4A",
            "audio/webm": "WEBM",
        }
        if m in mime_map:
            return mime_map[m]
    return "MP3"


def strip_html(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = re.sub(r"<[^>]+>", "", str(text))
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip() or None


@dataclass(slots=True)
class AudioTrack:
    track_id: str
    title: str
    source: str
    audio_format: str
    download_url: str
    source_url: str
    size_bytes: int | None = None
    duration_sec: float | None = None
    artist: str | None = None
    license_info: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AudioTrack:
        return cls(
            track_id=str(data["track_id"]),
            title=str(data["title"]),
            source=str(data["source"]),
            audio_format=str(data.get("audio_format") or "AUDIO"),
            download_url=str(data["download_url"]),
            source_url=str(data.get("source_url") or data["download_url"]),
            size_bytes=int(data["size_bytes"]) if data.get("size_bytes") is not None else None,
            duration_sec=float(data["duration_sec"]) if data.get("duration_sec") is not None else None,
            artist=str(data["artist"]) if data.get("artist") else None,
            license_info=str(data["license_info"]) if data.get("license_info") else None,
        )

    def button_label(self) -> str:
        fmt = (self.audio_format or "AUDIO").upper()
        parts = [fmt]
        size_part = format_size_short(self.size_bytes)
        if size_part:
            parts.append(size_part)
        dur_part = format_duration(self.duration_sec)
        if dur_part:
            parts.append(dur_part)
        meta = " | ".join(parts)
        avail = max(14, 62 - len(meta) - 5)
        name = self.title if len(self.title) <= avail else self.title[: avail - 1].rstrip() + "…"
        return f"🎵 {name} | {meta}"

    def caption_html(self) -> str:
        lines = [f"<b>{escape(self.title)}</b>"]
        if self.artist:
            lines.append(f"الفنان/المصدر: {escape(self.artist)}")
        details = [f"الصيغة: {escape(self.audio_format.upper())}"]
        if self.size_bytes:
            details.append(f"الحجم: {escape(format_size_mb(self.size_bytes))}")
        dur = format_duration(self.duration_sec)
        if dur:
            details.append(f"المدة: {escape(dur)}")
        lines.append(" • ".join(details))
        src_line = f'المصدر: <a href="{escape(self.source_url, quote=True)}">{escape(self.source)}</a>'
        if self.license_info:
            src_line += f" ({escape(self.license_info)})"
        lines.append(src_line)
        result = "\n".join(lines)
        if len(result) > 1020:
            return f"<b>{escape(self.title[:120])}</b>\n" + "\n".join(lines[1:])
        return result


# ==================== قاعدة بيانات SQLite ====================


@dataclass(slots=True)
class HistoryEntry:
    entry_id: int
    query: str
    created_at: int


@dataclass(slots=True)
class SearchSession:
    session_id: str
    user_id: int
    display_query: str
    search_query: str
    tracks: list[AudioTrack]
    next_provider_page: int
    has_more_remote: bool
    updated_at: int


class BotStorage:
    def __init__(self, db_path: str, max_history_per_user: int = 15) -> None:
        self.db_path = db_path
        self.max_history_per_user = max_history_per_user
        self._db: aiosqlite.Connection | None = None

    async def init(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._db = await aiosqlite.connect(self.db_path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL;")
        await self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS search_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                query TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_history_user_time
                ON search_history(user_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS search_sessions (
                session_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                display_query TEXT NOT NULL,
                search_query TEXT NOT NULL,
                tracks_json TEXT NOT NULL,
                next_provider_page INTEGER NOT NULL,
                has_more_remote INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_sessions_updated
                ON search_sessions(updated_at);

            CREATE TABLE IF NOT EXISTS track_cache (
                track_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_track_cache_updated
                ON track_cache(updated_at);
            """
        )
        await self._db.commit()
        cutoff = int(time.time()) - 7 * 24 * 3600
        await self._db.execute("DELETE FROM search_sessions WHERE updated_at < ?", (cutoff,))
        await self._db.execute("DELETE FROM track_cache WHERE updated_at < ?", (cutoff,))
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("BotStorage not initialized")
        return self._db

    async def add_history(self, user_id: int, query: str) -> None:
        cleaned = query.strip()
        if not cleaned:
            return
        now = int(time.time())
        await self.db.execute(
            "DELETE FROM search_history WHERE user_id = ? AND lower(query) = lower(?)",
            (user_id, cleaned),
        )
        await self.db.execute(
            "INSERT INTO search_history (user_id, query, created_at) VALUES (?, ?, ?)",
            (user_id, cleaned, now),
        )
        await self.db.execute(
            """
            DELETE FROM search_history
            WHERE user_id = ? AND id NOT IN (
                SELECT id FROM search_history
                WHERE user_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
            )
            """,
            (user_id, user_id, self.max_history_per_user),
        )
        await self.db.commit()

    async def get_history(self, user_id: int, limit: int = 10) -> list[HistoryEntry]:
        cur = await self.db.execute(
            "SELECT id, query, created_at FROM search_history WHERE user_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (user_id, limit),
        )
        rows = await cur.fetchall()
        return [HistoryEntry(int(r["id"]), str(r["query"]), int(r["created_at"])) for r in rows]

    async def get_history_entry(self, user_id: int, entry_id: int) -> HistoryEntry | None:
        cur = await self.db.execute(
            "SELECT id, query, created_at FROM search_history WHERE user_id = ? AND id = ?",
            (user_id, entry_id),
        )
        r = await cur.fetchone()
        return HistoryEntry(int(r["id"]), str(r["query"]), int(r["created_at"])) if r else None

    async def clear_history(self, user_id: int) -> None:
        await self.db.execute("DELETE FROM search_history WHERE user_id = ?", (user_id,))
        await self.db.commit()

    async def create_session(
        self,
        user_id: int,
        display_query: str,
        search_query: str,
        tracks: list[AudioTrack],
        next_provider_page: int,
        has_more_remote: bool,
    ) -> SearchSession:
        sess = SearchSession(
            session_id=secrets.token_hex(5),
            user_id=user_id,
            display_query=display_query,
            search_query=search_query,
            tracks=tracks,
            next_provider_page=next_provider_page,
            has_more_remote=has_more_remote,
            updated_at=int(time.time()),
        )
        await self._save_session(sess)
        await self.cache_tracks(tracks)
        return sess

    async def update_session(self, sess: SearchSession) -> None:
        sess.updated_at = int(time.time())
        await self._save_session(sess)
        await self.cache_tracks(sess.tracks)

    async def _save_session(self, sess: SearchSession) -> None:
        payload = json.dumps([t.to_dict() for t in sess.tracks], ensure_ascii=False)
        await self.db.execute(
            """
            INSERT INTO search_sessions
                (session_id, user_id, display_query, search_query, tracks_json,
                 next_provider_page, has_more_remote, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                tracks_json = excluded.tracks_json,
                next_provider_page = excluded.next_provider_page,
                has_more_remote = excluded.has_more_remote,
                updated_at = excluded.updated_at
            """,
            (
                sess.session_id,
                sess.user_id,
                sess.display_query,
                sess.search_query,
                payload,
                sess.next_provider_page,
                1 if sess.has_more_remote else 0,
                sess.updated_at,
            ),
        )
        await self.db.commit()

    async def get_session(self, session_id: str) -> SearchSession | None:
        cur = await self.db.execute(
            "SELECT * FROM search_sessions WHERE session_id = ?", (session_id,)
        )
        r = await cur.fetchone()
        if not r:
            return None
        try:
            tracks = [AudioTrack.from_dict(x) for x in json.loads(r["tracks_json"])]
        except Exception:
            tracks = []
        return SearchSession(
            session_id=str(r["session_id"]),
            user_id=int(r["user_id"]),
            display_query=str(r["display_query"]),
            search_query=str(r["search_query"]),
            tracks=tracks,
            next_provider_page=int(r["next_provider_page"]),
            has_more_remote=bool(r["has_more_remote"]),
            updated_at=int(r["updated_at"]),
        )

    async def cache_tracks(self, tracks: list[AudioTrack]) -> None:
        if not tracks:
            return
        now = int(time.time())
        rows = [(t.track_id, json.dumps(t.to_dict(), ensure_ascii=False), now) for t in tracks]
        await self.db.executemany(
            """
            INSERT INTO track_cache (track_id, payload_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(track_id) DO UPDATE SET
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            rows,
        )
        await self.db.commit()

    async def get_track(self, track_id: str) -> AudioTrack | None:
        cur = await self.db.execute(
            "SELECT payload_json FROM track_cache WHERE track_id = ?", (track_id,)
        )
        r = await cur.fetchone()
        if not r:
            return None
        try:
            return AudioTrack.from_dict(json.loads(r["payload_json"]))
        except Exception:
            return None


# ==================== التنزيل الآمن ====================


class FileTooLargeError(Exception):
    def __init__(self, actual_bytes: int | None = None) -> None:
        super().__init__("File exceeds Telegram upload limit")
        self.actual_bytes = actual_bytes


class FileUnavailableError(Exception):
    pass


class DownloadError(Exception):
    pass


@dataclass(slots=True)
class DownloadedAudio:
    path: str
    filename: str
    size_bytes: int

    def cleanup(self) -> None:
        try:
            if self.path and os.path.exists(self.path):
                os.remove(self.path)
        except OSError:
            pass


def _content_length(headers: Any) -> int | None:
    raw = headers.get("Content-Length")
    if not raw:
        return None
    try:
        v = int(str(raw).strip())
        return v if v > 0 else None
    except ValueError:
        return None


async def probe_file_size(session: aiohttp.ClientSession, url: str, timeout_sec: int = 10) -> int | None:
    try:
        async with session.head(url, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=timeout_sec)) as resp:
            if resp.status in (404, 410):
                raise FileUnavailableError(f"HTTP {resp.status}")
            if 200 <= resp.status < 300:
                return _content_length(resp.headers)
    except FileUnavailableError:
        raise
    except Exception:
        pass
    return None


async def download_audio_file(
    session: aiohttp.ClientSession,
    track: AudioTrack,
    max_bytes: int,
    timeout_sec: int = 120,
) -> DownloadedAudio:
    filename = sanitize_filename(track.title, track.audio_format)
    suffix = os.path.splitext(filename)[1] or ".mp3"
    tmp_path: str | None = None
    timeout = aiohttp.ClientTimeout(total=timeout_sec, sock_read=30)

    try:
        async with session.get(track.download_url, allow_redirects=True, timeout=timeout) as resp:
            if resp.status in (404, 410):
                raise FileUnavailableError(f"HTTP {resp.status}")
            if resp.status >= 400:
                raise DownloadError(f"HTTP {resp.status}")

            ct = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ct or "application/xhtml" in ct:
                raise FileUnavailableError("HTML response")

            cl = _content_length(resp.headers)
            if cl is not None and cl > max_bytes:
                raise FileTooLargeError(actual_bytes=cl)

            fd, tmp_path = tempfile.mkstemp(prefix="audiobot_", suffix=suffix)
            written = 0
            with os.fdopen(fd, "wb") as out:
                async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > max_bytes:
                        raise FileTooLargeError(actual_bytes=cl or written)
                    out.write(chunk)

            if written == 0:
                raise FileUnavailableError("Empty file")

            return DownloadedAudio(path=tmp_path, filename=filename, size_bytes=written)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


# ==================== مصادر البحث المفتوحة ====================


class AudioProvider(ABC):
    name: str

    @abstractmethod
    async def search(
        self, session: aiohttp.ClientSession, query: str, page: int, limit: int
    ) -> tuple[list[AudioTrack], bool]:
        pass


def _pick_best_ia_file(files: list[dict], max_bytes: int) -> dict | None:
    candidates = []
    for f in files:
        if not isinstance(f, dict) or str(f.get("private", "")).lower() == "true":
            continue
        name = str(f.get("name") or "")
        if not name or "." not in name:
            continue
        ext = name.rsplit(".", 1)[-1].lower()
        if ext not in SUPPORTED_FORMATS:
            continue
        size = parse_int(f.get("size")) or 0
        too_large = 1 if size > max_bytes else 0
        prio = FORMAT_PRIORITY.get(ext, 9)
        tie = 0 if str(f.get("source", "")).lower() == "original" else 1
        candidates.append((too_large, prio, tie if too_large == 0 else size, f))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1], x[2]))
    return candidates[0][3]


class InternetArchiveProvider(AudioProvider):
    name = "Internet Archive"

    def __init__(self, timeout_sec: int = 15, max_bytes: int = TELEGRAM_MAX_BYTES) -> None:
        self.timeout_sec = timeout_sec
        self.max_bytes = max_bytes

    async def _fetch_item(
        self, session: aiohttp.ClientSession, sem: asyncio.Semaphore, doc: dict
    ) -> AudioTrack | None:
        identifier = str(doc.get("identifier") or "").strip()
        if not identifier:
            return None
        url = f"https://archive.org/metadata/{quote(identifier, safe='')}"
        async with sem:
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=self.timeout_sec)) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.json(content_type=None)
            except Exception:
                return None

        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, list):
            return None
        chosen = _pick_best_ia_file(files, self.max_bytes)
        if not chosen:
            return None

        filename = str(chosen["name"])
        ext = filename.rsplit(".", 1)[-1].lower()
        fmt = "OGG" if ext == "oga" else ext.upper()
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}

        raw_title = chosen.get("title") or doc.get("title") or meta.get("title") or filename
        if isinstance(raw_title, list):
            raw_title = raw_title[0] if raw_title else filename
        raw_creator = doc.get("creator") or meta.get("creator")
        artist = ", ".join(str(x) for x in raw_creator[:2] if x) if isinstance(raw_creator, list) else (str(raw_creator).strip() if raw_creator else None)

        dl_url = f"https://archive.org/download/{quote(identifier, safe='')}/{quote(filename, safe='/')}"
        src_url = f"https://archive.org/details/{quote(identifier, safe='')}"
        lic = doc.get("licenseurl") or meta.get("licenseurl")
        if isinstance(lic, list):
            lic = lic[0] if lic else None
        lic_info = "CC" if (lic and "creativecommons.org" in str(lic).lower()) else ("Public Domain" if (lic and "publicdomain" in str(lic).lower()) else None)

        return AudioTrack(
            track_id=make_track_id(self.name, dl_url),
            title=clean_title(str(raw_title)),
            source=self.name,
            audio_format=fmt,
            download_url=dl_url,
            source_url=src_url,
            size_bytes=parse_int(chosen.get("size")),
            duration_sec=parse_duration(chosen.get("length")),
            artist=artist or None,
            license_info=lic_info,
        )

    async def search(self, session: aiohttp.ClientSession, query: str, page: int, limit: int) -> tuple[list[AudioTrack], bool]:
        sanitized = re.sub(r'[+\-=&|!(){}\[\]^"~*?:\\/]', " ", query)
        sanitized = re.sub(r"\s+", " ", sanitized).strip()
        if not sanitized:
            return [], False
        terms = " AND ".join(sanitized.split())
        params = [
            ("q", f"(title:({terms})^3 OR ({terms})) AND mediatype:audio AND -collection:removed"),
            ("rows", str(limit)),
            ("page", str(max(1, page))),
            ("output", "json"),
            ("fl[]", "identifier"),
            ("fl[]", "title"),
            ("fl[]", "creator"),
            ("fl[]", "licenseurl"),
        ]
        try:
            async with session.get(
                "https://archive.org/advancedsearch.php",
                params=params,
                timeout=aiohttp.ClientTimeout(total=self.timeout_sec),
            ) as resp:
                if resp.status != 200:
                    return [], False
                payload = await resp.json(content_type=None)
        except Exception as exc:
            logger.warning("Internet Archive error: %s", exc)
            return [], False

        resp_obj = payload.get("response") if isinstance(payload, dict) else None
        if not isinstance(resp_obj, dict):
            return [], False
        docs = resp_obj.get("docs") or []
        num_found = parse_int(resp_obj.get("numFound")) or 0
        has_more = (page * limit) < num_found and len(docs) > 0

        sem = asyncio.Semaphore(4)
        results = await asyncio.gather(*(self._fetch_item(session, sem, d) for d in docs), return_exceptions=True)
        return [r for r in results if isinstance(r, AudioTrack)], has_more


class WikimediaCommonsProvider(AudioProvider):
    name = "Wikimedia Commons"

    def __init__(self, timeout_sec: int = 15) -> None:
        self.timeout_sec = timeout_sec

    async def search(self, session: aiohttp.ClientSession, query: str, page: int, limit: int) -> tuple[list[AudioTrack], bool]:
        cleaned = query.strip()
        if not cleaned:
            return [], False
        params = {
            "action": "query",
            "format": "json",
            "formatversion": "2",
            "generator": "search",
            "gsrnamespace": "6",
            "gsrsearch": f"{cleaned} filetype:audio",
            "gsrlimit": str(min(20, max(limit, limit + 4))),
            "gsroffset": str(max(0, (page - 1) * limit)),
            "prop": "imageinfo",
            "iiprop": "url|size|mime|extmetadata",
            "iiextmetadatafilter": "LicenseShortName|Artist",
        }
        try:
            async with session.get(
                "https://commons.wikimedia.org/w/api.php",
                params=params,
                timeout=aiohttp.ClientTimeout(total=self.timeout_sec),
            ) as resp:
                if resp.status != 200:
                    return [], False
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.warning("Wikimedia error: %s", exc)
            return [], False

        pages = data.get("query", {}).get("pages", []) if isinstance(data, dict) else []
        if not isinstance(pages, list):
            return [], False
        pages.sort(key=lambda p: p.get("index", 999999))

        tracks: list[AudioTrack] = []
        for p in pages:
            infos = p.get("imageinfo") or []
            if not infos:
                continue
            info = infos[0]
            url = str(info.get("url") or "").strip()
            mime = str(info.get("mime") or "")
            if not url or "midi" in mime.lower() or url.lower().endswith((".mid", ".midi")):
                continue
            fmt = extract_format(url=url, mime=mime)
            if fmt.lower() not in SUPPORTED_FORMATS:
                continue
            extmeta = info.get("extmetadata") if isinstance(info.get("extmetadata"), dict) else {}
            artist = strip_html(extmeta.get("Artist", {}).get("value"))
            lic = strip_html(extmeta.get("LicenseShortName", {}).get("value"))
            tracks.append(
                AudioTrack(
                    track_id=make_track_id(self.name, url),
                    title=clean_title(str(p.get("title") or "audio")),
                    source=self.name,
                    audio_format=fmt,
                    download_url=url,
                    source_url=str(info.get("descriptionurl") or url),
                    size_bytes=parse_int(info.get("size")),
                    duration_sec=parse_duration(info.get("duration")),
                    artist=artist[:60] if artist else None,
                    license_info=lic[:30] if lic else None,
                )
            )
            if len(tracks) >= limit:
                break
        return tracks, isinstance(data, dict) and "continue" in data


class OpenverseProvider(AudioProvider):
    name = "Openverse"
    LABELS = {
        "freesound": "Freesound (Openverse)",
        "jamendo": "Jamendo (Openverse)",
        "wikimedia_audio": "Wikimedia (Openverse)",
        "wikimedia": "Wikimedia (Openverse)",
    }

    def __init__(self, timeout_sec: int = 15, exclude_sources: set[str] | None = None) -> None:
        self.timeout_sec = timeout_sec
        self.exclude_sources = exclude_sources or set()

    async def search(self, session: aiohttp.ClientSession, query: str, page: int, limit: int) -> tuple[list[AudioTrack], bool]:
        cleaned = query.strip()
        if not cleaned or page > 12:
            return [], False
        params = {"q": cleaned, "page": str(max(1, page)), "page_size": str(min(20, max(1, limit)))}
        try:
            async with session.get(
                "https://api.openverse.org/v1/audio/",
                params=params,
                timeout=aiohttp.ClientTimeout(total=self.timeout_sec),
            ) as resp:
                if resp.status != 200:
                    return [], False
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.warning("Openverse error: %s", exc)
            return [], False

        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return [], False
        tracks: list[AudioTrack] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            src = str(item.get("source") or "").lower().strip()
            if src in self.exclude_sources:
                continue
            dl_url = str(item.get("url") or "").strip()
            if not dl_url:
                continue
            label = self.LABELS.get(src, f"{src.title()} (Openverse)" if src else self.name)
            dur_ms = parse_int(item.get("duration"))
            lic = str(item.get("license") or "").upper().strip()
            lic_v = str(item.get("license_version") or "").strip()
            tracks.append(
                AudioTrack(
                    track_id=make_track_id(label, dl_url),
                    title=clean_title(str(item.get("title") or "audio")),
                    source=label,
                    audio_format=extract_format(url=dl_url, filetype=str(item.get("filetype") or "") or None),
                    download_url=dl_url,
                    source_url=str(item.get("foreign_landing_url") or dl_url).strip(),
                    size_bytes=parse_int(item.get("filesize")),
                    duration_sec=(dur_ms / 1000.0) if dur_ms else None,
                    artist=str(item.get("creator") or "").strip() or None,
                    license_info=f"CC {lic} {lic_v}".strip() if lic else None,
                )
            )
        page_count = parse_int(data.get("page_count")) or 0
        return tracks, (page < page_count) and (page < 12)


class JamendoProvider(AudioProvider):
    name = "Jamendo"

    def __init__(self, client_id: str, timeout_sec: int = 15) -> None:
        self.client_id = client_id
        self.timeout_sec = timeout_sec

    async def search(self, session: aiohttp.ClientSession, query: str, page: int, limit: int) -> tuple[list[AudioTrack], bool]:
        if not query.strip() or not self.client_id:
            return [], False
        params = {
            "client_id": self.client_id,
            "format": "json",
            "search": query.strip(),
            "limit": str(min(25, max(1, limit))),
            "offset": str(max(0, (page - 1) * limit)),
            "audioformat": "mp32",
            "audiodlformat": "mp32",
            "include": "licenses",
            "type": "single albumtrack",
        }
        try:
            async with session.get(
                "https://api.jamendo.com/v3.0/tracks/",
                params=params,
                timeout=aiohttp.ClientTimeout(total=self.timeout_sec),
            ) as resp:
                if resp.status != 200:
                    return [], False
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.warning("Jamendo error: %s", exc)
            return [], False

        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return [], False
        tracks: list[AudioTrack] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            dl_url = str(item.get("audiodownload") or "") if item.get("audiodownload_allowed") else str(item.get("audio") or "")
            dl_url = dl_url.strip() or str(item.get("audio") or "").strip()
            if not dl_url:
                continue
            tracks.append(
                AudioTrack(
                    track_id=make_track_id(self.name, dl_url),
                    title=clean_title(str(item.get("name") or "track")),
                    source=self.name,
                    audio_format="MP3",
                    download_url=dl_url,
                    source_url=str(item.get("shareurl") or dl_url).strip(),
                    duration_sec=parse_duration(item.get("duration")),
                    artist=str(item.get("artist_name") or "").strip() or None,
                    license_info="Creative Commons",
                )
            )
        count = parse_int((data.get("headers") or {}).get("results_count")) or len(results)
        return tracks, count >= limit


class FreesoundProvider(AudioProvider):
    name = "Freesound"

    def __init__(self, api_key: str, timeout_sec: int = 15) -> None:
        self.api_key = api_key
        self.timeout_sec = timeout_sec

    async def search(self, session: aiohttp.ClientSession, query: str, page: int, limit: int) -> tuple[list[AudioTrack], bool]:
        if not query.strip() or not self.api_key:
            return [], False
        params = {
            "query": query.strip(),
            "page": str(max(1, page)),
            "page_size": str(min(25, max(1, limit))),
            "fields": "id,name,username,duration,previews,url,license",
        }
        try:
            async with session.get(
                "https://freesound.org/apiv2/search/text/",
                params=params,
                headers={"Authorization": f"Token {self.api_key}"},
                timeout=aiohttp.ClientTimeout(total=self.timeout_sec),
            ) as resp:
                if resp.status != 200:
                    return [], False
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.warning("Freesound error: %s", exc)
            return [], False

        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return [], False
        tracks: list[AudioTrack] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            previews = item.get("previews") if isinstance(item.get("previews"), dict) else {}
            dl_url, fmt = "", "MP3"
            if previews.get("preview-hq-mp3"):
                dl_url, fmt = str(previews["preview-hq-mp3"]), "MP3"
            elif previews.get("preview-hq-ogg"):
                dl_url, fmt = str(previews["preview-hq-ogg"]), "OGG"
            elif previews.get("preview-lq-mp3"):
                dl_url, fmt = str(previews["preview-lq-mp3"]), "MP3"
            if not dl_url:
                continue
            tracks.append(
                AudioTrack(
                    track_id=make_track_id(self.name, dl_url),
                    title=clean_title(str(item.get("name") or "sound")),
                    source=self.name,
                    audio_format=fmt,
                    download_url=dl_url,
                    source_url=str(item.get("url") or dl_url).strip(),
                    duration_sec=parse_duration(item.get("duration")),
                    artist=str(item.get("username") or "").strip() or None,
                    license_info="CC",
                )
            )
        return tracks, bool(data.get("next")) if isinstance(data, dict) else False


class AudioSearchAggregator:
    def __init__(self, settings: Settings) -> None:
        self.providers: list[AudioProvider] = [
            InternetArchiveProvider(settings.request_timeout_sec, settings.max_file_bytes),
            WikimediaCommonsProvider(settings.request_timeout_sec),
        ]
        exclude_ov = {"wikimedia", "wikimedia_audio"}
        if settings.jamendo_client_id:
            self.providers.append(JamendoProvider(settings.jamendo_client_id, settings.request_timeout_sec))
            exclude_ov.add("jamendo")
        if settings.freesound_api_key:
            self.providers.append(FreesoundProvider(settings.freesound_api_key, settings.request_timeout_sec))
            exclude_ov.add("freesound")
        self.providers.append(OpenverseProvider(settings.request_timeout_sec, exclude_ov))

    def enabled_names(self) -> list[str]:
        return [p.name for p in self.providers]

    async def fetch_batch(
        self,
        session: aiohttp.ClientSession,
        query: str,
        provider_page: int,
        per_provider: int = 8,
        existing_urls: set[str] | None = None,
        existing_keys: set[str] | None = None,
    ) -> tuple[list[AudioTrack], bool]:
        raw = await asyncio.gather(
            *(p.search(session, query, provider_page, per_provider) for p in self.providers),
            return_exceptions=True,
        )
        lists: list[list[AudioTrack]] = []
        any_more = False
        for p, res in zip(self.providers, raw):
            if isinstance(res, Exception):
                logger.warning("Provider %s failed: %s", p.name, res)
                continue
            tracks, more = res
            any_more = any_more or more
            if tracks:
                lists.append(tracks)

        seen_urls = set(existing_urls or ())
        seen_keys = set(existing_keys or ())
        merged: list[AudioTrack] = []
        max_len = max((len(lst) for lst in lists), default=0)
        for i in range(max_len):
            for lst in lists:
                if i >= len(lst):
                    continue
                t = lst[i]
                u = t.download_url.split("?", 1)[0].rstrip("/").lower()
                k = f"{re.sub(r'[^a-z0-9\u0600-\u06ff]+', '', t.title.lower())}|{t.audio_format.lower()}"
                if u in seen_urls or k in seen_keys:
                    continue
                seen_urls.add(u)
                seen_keys.add(k)
                merged.append(t)
        return merged, any_more


# ==================== لوحات المفاتيح ====================


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    names = list(PRESET_CATEGORIES.keys())
    rows = [[KeyboardButton(text=n) for n in names[i : i + 2]] for i in range(0, len(names), 2)]
    if rows and len(rows[-1]) == 1:
        rows[-1].append(KeyboardButton(text=HISTORY_BUTTON_TEXT))
    else:
        rows.append([KeyboardButton(text=HISTORY_BUTTON_TEXT)])
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        input_field_placeholder="اكتب اسم الصوت او الموسيقى...",
    )


def search_results_keyboard(
    session_id: str, tracks: list[AudioTrack], page: int, has_next: bool
) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=t.button_label(), callback_data=f"tr:{t.track_id}")]
        for t in tracks
    ]
    nav: list[InlineKeyboardButton] = []
    if page > 1:
        nav.append(InlineKeyboardButton(text="◀️ السابق", callback_data=f"pg:{session_id}:{page - 1}"))
    if page > 1 or has_next:
        nav.append(InlineKeyboardButton(text=f"📄 صفحة {page}", callback_data="noop"))
    if has_next:
        label = "صفحة ثانية ▶️" if page == 1 else f"صفحة {page + 1} ▶️"
        nav.append(InlineKeyboardButton(text=label, callback_data=f"pg:{session_id}:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_keyboard(entries: list[HistoryEntry]) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=f"🔎 {e.query[:44] + '…' if len(e.query) > 45 else e.query}",
                callback_data=f"hs:{e.entry_id}",
            )
        ]
        for e in entries
    ]
    if entries:
        rows.append([InlineKeyboardButton(text="🗑 مسح السجل", callback_data="hc:clear")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def safe_source_markup(source_url: str) -> InlineKeyboardMarkup | None:
    if source_url and source_url.startswith(("http://", "https://")):
        return InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔗 فتح رابط المصدر", url=source_url)]]
        )
    return None


# ==================== المعالجات (Handlers) ====================

router = Router(name="audio_bot")
_active_users: set[int] = set()


def _dedupe_sets(tracks: list[AudioTrack]) -> tuple[set[str], set[str]]:
    urls = {t.download_url.split("?", 1)[0].rstrip("/").lower() for t in tracks}
    keys = {f"{re.sub(r'[^a-z0-9\u0600-\u06ff]+', '', t.title.lower())}|{t.audio_format.lower()}" for t in tracks}
    return urls, keys


def _results_header(display_query: str, page: int, count: int) -> str:
    return (
        f"🎧 نتائج البحث عن: <b>{escape(display_query)}</b>\n"
        f"الصفحة {page} • معروض {count} نتيجة — دوس على الملف لتحميله:"
    )


def _too_large_text(title: str, size_bytes: int | None, source_url: str) -> str:
    note = f" ({escape(format_size_mb(size_bytes))})" if size_bytes else " (أكبر من 50 ميغا)"
    return (
        f"⚠️ هذا الملف جبير{note} وما اكدر ارفعه بتيليغرام (الحد الأقصى 50 ميغا).\n\n"
        f"<b>{escape(title)}</b>\n"
        f"تكدر تنزله مباشرة من رابط المصدر:\n{escape(source_url)}"
    )


async def run_search_and_reply(
    message: Message,
    display_query: str,
    search_query: str,
    storage: BotStorage,
    aggregator: AudioSearchAggregator,
    http_session: aiohttp.ClientSession,
    settings: Settings,
    user_id_override: int | None = None,
) -> None:
    user_id = user_id_override if user_id_override is not None else (
        message.from_user.id if message.from_user else message.chat.id
    )
    status_msg = await message.answer(SEARCHING_TEXT)
    try:
        tracks, has_more = await aggregator.fetch_batch(
            http_session, search_query, provider_page=1, per_provider=max(8, settings.results_per_page)
        )
    except Exception as exc:
        logger.exception("Search failed: %s", exc)
        await status_msg.edit_text("صار خطأ أثناء البحث، جرب بعد شوية أو اكتب كلمة ثانية.")
        return

    try:
        await storage.add_history(user_id, display_query)
    except Exception:
        pass

    if not tracks:
        await status_msg.edit_text(NO_RESULTS_TEXT)
        return

    sess = await storage.create_session(user_id, display_query, search_query, tracks, 2, has_more)
    page_tracks = sess.tracks[: settings.results_per_page]
    has_next = len(sess.tracks) > settings.results_per_page or sess.has_more_remote
    await status_msg.edit_text(
        _results_header(display_query, 1, len(page_tracks)),
        reply_markup=search_results_keyboard(sess.session_id, page_tracks, 1, has_next),
    )


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(WELCOME_TEXT, reply_markup=main_menu_keyboard())


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT, reply_markup=main_menu_keyboard())


@router.message(Command("history"))
@router.message(F.text == HISTORY_BUTTON_TEXT)
async def show_history(message: Message, storage: BotStorage) -> None:
    user_id = message.from_user.id if message.from_user else message.chat.id
    entries = await storage.get_history(user_id, limit=10)
    if not entries:
        await message.answer(
            "بعد ما عندك سجل بحث. اكتب اسم اي صوت او اختار من القائمة.",
            reply_markup=main_menu_keyboard(),
        )
        return
    await message.answer(
        "<b>آخر عمليات البحث مالتك:</b>\nدوس على أي عملية حتى أبحث بيها من جديد.",
        reply_markup=history_keyboard(entries),
    )


@router.message(F.text.in_(PRESET_CATEGORIES.keys()))
async def handle_preset(
    message: Message,
    storage: BotStorage,
    aggregator: AudioSearchAggregator,
    http_session: aiohttp.ClientSession,
    settings: Settings,
) -> None:
    label = (message.text or "").strip()
    await run_search_and_reply(
        message, label, PRESET_CATEGORIES[label], storage, aggregator, http_session, settings
    )


@router.callback_query(F.data.startswith("hs:"))
async def replay_history(
    callback: CallbackQuery,
    storage: BotStorage,
    aggregator: AudioSearchAggregator,
    http_session: aiohttp.ClientSession,
    settings: Settings,
) -> None:
    await callback.answer()
    if not callback.message or not callback.data:
        return
    try:
        entry_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        return
    entry = await storage.get_history_entry(callback.from_user.id, entry_id)
    if not entry:
        await callback.message.answer("هذا العنصر مو موجود بالسجل، جرب تكتب كلمة البحث.")
        return
    await run_search_and_reply(
        callback.message,
        entry.query,
        PRESET_CATEGORIES.get(entry.query, entry.query),
        storage,
        aggregator,
        http_session,
        settings,
        user_id_override=callback.from_user.id,
    )


@router.callback_query(F.data == "hc:clear")
async def clear_history(callback: CallbackQuery, storage: BotStorage) -> None:
    await storage.clear_history(callback.from_user.id)
    await callback.answer("انمسح السجل ✅")
    if callback.message:
        try:
            await callback.message.edit_text("تم مسح سجل البحث مالتك.")
        except TelegramBadRequest:
            await callback.message.answer("تم مسح سجل البحث مالتك.")


@router.callback_query(F.data == "noop")
async def noop_cb(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith("pg:"))
async def paginate(
    callback: CallbackQuery,
    storage: BotStorage,
    aggregator: AudioSearchAggregator,
    http_session: aiohttp.ClientSession,
    settings: Settings,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer()
        return
    session_id = parts[1]
    try:
        page = max(1, int(parts[2]))
    except ValueError:
        await callback.answer()
        return

    sess = await storage.get_session(session_id)
    if not sess:
        await callback.answer("انتهت صلاحية النتائج، ابحث من جديد.", show_alert=True)
        return

    await callback.answer("جاري تحميل الصفحة...")
    needed = page * settings.results_per_page
    attempts = 0
    while len(sess.tracks) < needed and sess.has_more_remote and attempts < 2:
        attempts += 1
        urls, keys = _dedupe_sets(sess.tracks)
        new_tracks, more = await aggregator.fetch_batch(
            http_session,
            sess.search_query,
            sess.next_provider_page,
            max(8, settings.results_per_page),
            existing_urls=urls,
            existing_keys=keys,
        )
        sess.next_provider_page += 1
        sess.has_more_remote = more
        if new_tracks:
            sess.tracks.extend(new_tracks)
        else:
            break
    await storage.update_session(sess)

    start = (page - 1) * settings.results_per_page
    end = start + settings.results_per_page
    page_tracks = sess.tracks[start:end]
    if not page_tracks:
        last_page = max(1, (len(sess.tracks) + settings.results_per_page - 1) // settings.results_per_page)
        p_start = (last_page - 1) * settings.results_per_page
        prev_tracks = sess.tracks[p_start : p_start + settings.results_per_page]
        if prev_tracks:
            try:
                await callback.message.edit_text(
                    _results_header(sess.display_query, last_page, len(prev_tracks))
                    + "\n<i>(وصلت لآخر النتائج المتوفرة)</i>",
                    reply_markup=search_results_keyboard(sess.session_id, prev_tracks, last_page, False),
                )
            except TelegramBadRequest:
                pass
        return

    has_next = len(sess.tracks) > end or sess.has_more_remote
    try:
        await callback.message.edit_text(
            _results_header(sess.display_query, page, len(page_tracks)),
            reply_markup=search_results_keyboard(sess.session_id, page_tracks, page, has_next),
        )
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("tr:"))
async def select_track(
    callback: CallbackQuery,
    storage: BotStorage,
    http_session: aiohttp.ClientSession,
    settings: Settings,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    user_id = callback.from_user.id
    if user_id in _active_users:
        await callback.answer("عندك ملف جاري تحميله هسه، انتظر شوية.", show_alert=True)
        return

    track = await storage.get_track(callback.data.split(":", 1)[1].strip())
    if not track:
        await callback.answer("انتهت صلاحية هذا الملف، ابحث من جديد.", show_alert=True)
        return

    await callback.answer()
    _active_users.add(user_id)
    status_msg = None
    downloaded = None

    try:
        known_size = track.size_bytes
        if known_size is None:
            try:
                known_size = await probe_file_size(http_session, track.download_url, timeout_sec=10)
            except FileUnavailableError:
                await callback.message.answer(ERROR_TEXT)
                return

        if known_size is not None and known_size > settings.max_file_bytes:
            await callback.message.answer(
                _too_large_text(track.title, known_size, track.source_url),
                reply_markup=safe_source_markup(track.source_url),
                disable_web_page_preview=True,
            )
            return

        status_msg = await callback.message.answer(
            f"📦 حجم الملف: <b>{escape(format_size_mb(known_size))}</b>\nجاري الرفع..."
        )
        downloaded = await download_audio_file(
            http_session, track, settings.max_file_bytes, settings.download_timeout_sec
        )
        if known_size is None:
            track.size_bytes = downloaded.size_bytes
            try:
                await status_msg.edit_text(
                    f"📦 حجم الملف: <b>{escape(format_size_mb(downloaded.size_bytes))}</b>\nجاري الرفع..."
                )
            except TelegramBadRequest:
                pass
        else:
            track.size_bytes = track.size_bytes or downloaded.size_bytes

        caption = track.caption_html()
        try:
            await callback.message.answer_audio(
                audio=FSInputFile(downloaded.path, filename=downloaded.filename),
                title=track.title[:64],
                performer=(track.artist or track.source)[:64],
                duration=int(round(track.duration_sec)) if track.duration_sec else None,
                caption=caption,
            )
        except TelegramEntityTooLarge:
            await status_msg.edit_text(
                _too_large_text(track.title, downloaded.size_bytes, track.source_url),
                reply_markup=safe_source_markup(track.source_url),
                disable_web_page_preview=True,
            )
            return
        except TelegramBadRequest:
            await callback.message.answer_document(
                document=FSInputFile(downloaded.path, filename=downloaded.filename),
                caption=caption,
            )

        try:
            await status_msg.delete()
        except TelegramBadRequest:
            pass

    except FileTooLargeError as exc:
        text = _too_large_text(track.title, exc.actual_bytes, track.source_url)
        target = status_msg.edit_text if status_msg else callback.message.answer
        await target(text, reply_markup=safe_source_markup(track.source_url), disable_web_page_preview=True)
    except TelegramEntityTooLarge:
        text = _too_large_text(track.title, track.size_bytes, track.source_url)
        target = status_msg.edit_text if status_msg else callback.message.answer
        await target(text, reply_markup=safe_source_markup(track.source_url), disable_web_page_preview=True)
    except (FileUnavailableError, DownloadError, aiohttp.ClientError, TimeoutError, TelegramNetworkError) as exc:
        logger.warning("Download/upload failed for %s: %s", track.download_url, exc)
        if status_msg:
            try:
                await status_msg.edit_text(ERROR_TEXT)
            except TelegramBadRequest:
                await callback.message.answer(ERROR_TEXT)
        else:
            await callback.message.answer(ERROR_TEXT)
    except Exception as exc:
        logger.exception("Unexpected error for track %s: %s", track.track_id, exc)
        if status_msg:
            try:
                await status_msg.edit_text(ERROR_TEXT)
            except TelegramBadRequest:
                await callback.message.answer(ERROR_TEXT)
        else:
            await callback.message.answer(ERROR_TEXT)
    finally:
        _active_users.discard(user_id)
        if downloaded is not None:
            downloaded.cleanup()


@router.message(F.text & ~F.text.startswith("/"))
async def handle_text_search(
    message: Message,
    storage: BotStorage,
    aggregator: AudioSearchAggregator,
    http_session: aiohttp.ClientSession,
    settings: Settings,
) -> None:
    text = (message.text or "").strip()
    if not text or text in PRESET_CATEGORIES or text == HISTORY_BUTTON_TEXT:
        return
    await run_search_and_reply(
        message, text[:120], text[:120], storage, aggregator, http_session, settings
    )


# ==================== نقطة التشغيل الرئيسية ====================


async def on_error(event: ErrorEvent) -> None:
    logger.exception("Unhandled update error: %s", event.exception)
    try:
        if event.update.callback_query and event.update.callback_query.message:
            await event.update.callback_query.message.answer(ERROR_TEXT)
        elif event.update.message:
            await event.update.message.answer(ERROR_TEXT)
    except Exception:
        pass


async def main() -> None:
    settings = load_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        stream=sys.stdout,
    )

    storage = BotStorage(settings.db_path, settings.max_history_per_user)
    await storage.init()

    aggregator = AudioSearchAggregator(settings)
    logger.info("Enabled audio sources: %s", ", ".join(aggregator.enabled_names()))

    http_session = aiohttp.ClientSession(
        headers={"User-Agent": settings.user_agent},
        connector=aiohttp.TCPConnector(limit=30, ttl_dns_cache=300),
    )
    bot = Bot(token=settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.errors.register(on_error)
    dp["settings"] = settings
    dp["storage"] = storage
    dp["aggregator"] = aggregator
    dp["http_session"] = http_session
    dp.include_router(router)

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="بدء استخدام بوت الصوتيات"),
                BotCommand(command="history", description="عرض آخر عمليات البحث"),
                BotCommand(command="help", description="طريقة استخدام البوت"),
            ]
        )
        logger.info("بوت الصوتيات جاهز ويبدأ الاستقبال...")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await http_session.close()
        await storage.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot stopped.")
