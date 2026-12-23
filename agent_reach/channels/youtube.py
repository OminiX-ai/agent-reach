# -*- coding: utf-8 -*-
"""YouTube — video info, search, subtitles (yt-dlp) and Whisper transcription."""

import hashlib
import html
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from agent_reach.runtime.result import (
    BAD_INPUT,
    NOT_FOUND,
    PLATFORM_BLOCKED,
    RATE_LIMITED,
    TIMEOUT,
    ReachError,
    make_item,
)
from agent_reach.runtime.run import CommandFailed, run_cmd
from agent_reach.utils.paths import private_temporary_directory

from .base import Action, Channel, Param

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_VTT_TIME_RE = re.compile(
    r"^(?:\d{2,}:)?\d{2}:\d{2}\.\d{3}[ \t]+-->[ \t]+"
    r"(?:\d{2,}:)?\d{2}:\d{2}\.\d{3}(?:[ \t]|$)"
)
_TAG_RE = re.compile(r"<[^>]+>")
_DEFAULT_LANGS = "zh-Hans,zh,en,en-orig"
_RAW_KEYS = ("id", "duration", "view_count", "like_count", "channel_id", "tags", "categories")
_YT_LOCK = threading.Lock()
_YT_LAST_SUB_TS = 0.0
_YT_CACHE_TTL = int(os.environ.get("AGENT_REACH_YT_CACHE_TTL", "86400"))
_YT_NEG_CACHE_TTL = int(os.environ.get("AGENT_REACH_YT_NEG_CACHE_TTL", "3600"))
_YT_SEARCH_CACHE_TTL = int(os.environ.get("AGENT_REACH_YT_SEARCH_CACHE_TTL", "600"))


def _cache_enabled() -> bool:
    flag = os.environ.get("AGENT_REACH_YT_CACHE")
    if flag is not None:
        return flag.strip().lower() not in {"0", "false", "off", "no"}
    return "PYTEST_CURRENT_TEST" not in os.environ


def _cache_dir() -> Path:
    custom = os.environ.get("AGENT_REACH_YT_CACHE_DIR", "").strip()
    if custom:
        return Path(custom)
    return Path.home() / ".agent-reach" / "cache" / "yt_subs"


def _sub_interval() -> float:
    raw = os.environ.get("AGENT_REACH_YT_SUB_INTERVAL")
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    if "PYTEST_CURRENT_TEST" in os.environ:
        return 0.0
    return 2.5


def _direct_vtt_enabled() -> bool:
    return os.environ.get("AGENT_REACH_YT_DIRECT_VTT", "0").strip().lower() in {
        "1", "true", "on", "yes",
    }


def ytdlp_tls_args() -> list:
    """yt-dlp trusts its bundled certifi and ignores SSL_CERT_FILE; behind a TLS-inspecting
    proxy (corporate, school) every request then fails CERTIFICATE_VERIFY_FAILED."""
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return ["--compat-options", "no-certifi"]
    return []


def _ytdlp_argv(*args: str) -> list:
    """Run the yt-dlp installed with Agent Reach (one of its dependencies)."""
    runtime = []
    if shutil.which("deno") is None and shutil.which("node"):
        runtime = ["--js-runtimes", "node"]
    return [sys.executable, "-m", "yt_dlp", "--no-warnings", *ytdlp_tls_args(), *runtime, *args]


def _video_url(target: str) -> str:
    from agent_reach.utils.url import host_matches

    t = str(target).strip()
    if _VIDEO_ID_RE.match(t):
        return f"https://www.youtube.com/watch?v={t}"
    candidate = t if "://" in t else f"https://{t}"
    if host_matches(candidate, "youtube.com", "youtu.be"):
        return candidate
    raise ReachError(BAD_INPUT, "target must be a YouTube link or 11-character video id")


def _run_ytdlp(args: list, timeout: float, cwd=None) -> str:
    try:
        return run_cmd(_ytdlp_argv(*args), timeout=timeout, cwd=cwd, label="yt-dlp")
    except CommandFailed as exc:
        err = exc.stderr.lower()
        if any(s in err for s in ("video unavailable", "private video", "has been removed", "does not exist")):
            raise ReachError(NOT_FOUND, exc.message) from None
        if "sign in to confirm" in err or "not a bot" in err:
            raise ReachError(
                PLATFORM_BLOCKED,
                exc.message,
                hint="YouTube returned a verification challenge. Stop this request; this does not establish that the public video requires login.",
            ) from None
        if "429" in err or "too many requests" in err:
            raise ReachError(RATE_LIMITED, exc.message) from None
        raise


def _is_machine_translated(formats: list) -> bool:
    return any("tlang=" in str(f.get("url", "")) for f in formats or [])


def _compile_lang_patterns(wanted: list[str]) -> list[tuple[bool, re.Pattern[str] | None]]:
    """Validate and compile yt-dlp `--sub-langs` entries into (exclude, regex | None for `all`)."""
    compiled: list[tuple[bool, re.Pattern[str] | None]] = []
    for entry in wanted:
        exclude = entry.startswith("-")
        pattern = entry.removeprefix("-")
        if pattern == "all":
            compiled.append((exclude, None))
            continue
        try:
            compiled.append((exclude, re.compile(pattern, re.I)))
        except re.error:
            raise ReachError(BAD_INPUT, f"lang is not a valid pattern: {entry}") from None
    return compiled


def _match_langs(
    patterns: list[tuple[bool, re.Pattern[str] | None]],
    available: list[str],
    *,
    match_orig: bool = False,
) -> list[str]:
    """Codes in `available` chosen by compiled `patterns`, in order, like yt-dlp `--sub-langs`.
    When `match_orig` is true, each pattern matches both `code` and `code` without a trailing `-orig`."""
    picked: list[str] = []
    for exclude, regex in patterns:
        if regex is None:
            codes = list(available)
        elif match_orig:
            exact = [c for c in available if regex.fullmatch(c)]
            orig = [
                c for c in available
                if c not in exact and c.lower().endswith("-orig") and regex.fullmatch(c[:-5])
            ]
            codes = exact + orig
        else:
            codes = [c for c in available if regex.fullmatch(c)]
        if exclude:
            picked = [c for c in picked if c not in codes]
        else:
            picked += [c for c in codes if c not in picked]
    return picked


def _pick_subtitle_track(
    info: dict,
    wanted: list[str],
    *,
    compiled: list[tuple[bool, re.Pattern[str] | None]] | None = None,
):
    """Return (code, automatic) for the one track to download, or None.

    1. subtitles written by a person, in the wanted order;
    2. YouTube's captions of the spoken language, in the wanted order (`en` also finds `en-orig`);
    3. with the default languages only: whatever language the video is spoken in;
    4. machine translations, which YouTube answers with HTTP 429 much sooner.
    """
    patterns = _compile_lang_patterns(wanted) if compiled is None else compiled
    manual = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat" and v}
    auto = {k: v for k, v in (info.get("automatic_captions") or {}).items() if v}
    spoken = [c for c in auto if not _is_machine_translated(auto[c])]

    for code in _match_langs(patterns, list(manual)):
        return code, False
    for code in _match_langs(patterns, spoken, match_orig=True):
        return code, True
    if ",".join(wanted) == _DEFAULT_LANGS:
        for code in sorted(spoken, key=lambda c: not c.endswith("-orig")):
            human = code.removesuffix("-orig")
            return (human, False) if human in manual else (code, True)
    for code in _match_langs(patterns, list(auto)):
        return code, True
    return None


def _iso_date(yyyymmdd) -> str:
    s = str(yyyymmdd or "")
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 and s.isdigit() else ""


def vtt_to_text(vtt: str) -> str:
    """Plain text from WebVTT: drop headers, timings, tags; collapse auto-caption repeats."""
    out: list[str] = []
    in_cue = False
    block_start = True
    metadata = False
    for line in vtt.splitlines():
        s = line.strip()
        if not s:
            in_cue, block_start, metadata = False, True, False
            continue
        if block_start:
            block_start = False
            metadata = s in {"NOTE", "STYLE", "REGION"} or s.startswith(("NOTE ", "NOTE\t"))
        if metadata:
            continue
        if _VTT_TIME_RE.match(s):
            in_cue = True
            continue
        if not in_cue:
            # Headers and optional cue identifiers precede the timing line.
            continue
        s = " ".join(html.unescape(_TAG_RE.sub("", s)).replace("\xa0", " ").split())
        if s and (not out or out[-1] != s):
            out.append(s)
    return "\n".join(out)


class YouTubeChannel(Channel):
    name = "youtube"
    description = "YouTube 视频和字幕"

    level = "default"
    #: transcribe re-encodes and chunks audio
    prereqs = ("ffmpeg",)
    actions = (
        Action(
            "read",
            "Video title, channel, date and description",
            (Param("target", "video link or id"),),
            (("yt-dlp", "_ytdlp_read"),),
            live_test={"target": "https://www.youtube.com/watch?v=jNQXAC9IVRw"},
        ),
        Action(
            "search",
            "Search videos",
            (
                Param("query", "what to search for"),
                Param("limit", "max results", required=False, type=int, default=5),
            ),
            (("yt-dlp", "_ytdlp_search"),),
            live_test={"query": "python tutorial", "limit": 2},
        ),
        Action(
            "subtitle",
            "Full subtitle text of a video (manual or auto captions)",
            (
                Param("target", "video link or id"),
                Param("lang", "preferred languages, comma separated; by default falls back to the spoken language", required=False, default=_DEFAULT_LANGS),
            ),
            (("yt-dlp", "_ytdlp_subtitle"),),
            live_test={"target": "https://www.youtube.com/watch?v=jNQXAC9IVRw"},
        ),
        Action(
            "transcribe",
            "Speech-to-text of a video's audio (uses Groq/OpenAI Whisper quota)",
            (Param("target", "video link or id"),),
            (("whisper", "_whisper_transcribe"),),
            timeout=1800,
        ),
    )

    def can_handle(self, url: str) -> bool:
        from agent_reach.utils.url import host_matches

        return host_matches(url, "youtube.com", "youtu.be")

    # ── unified entry backends (with disk cache + polite throttling) ──

    @staticmethod
    def _extract_video_id(url: str) -> str:
        u = urlparse(url)
        if u.hostname == "youtu.be":
            seg = u.path.strip("/").split("/")[0]
            if seg:
                return seg
        qs = parse_qs(u.query)
        if qs.get("v"):
            return qs["v"][0]
        parts = [p for p in u.path.strip("/").split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "live", "embed"):
            return parts[1]
        return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _cache_read(bucket: str, key: str, ttl: int) -> dict | None:
        if not _cache_enabled():
            return None
        path = _cache_dir() / bucket / f"{key}.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - float(data.get("cached_at", 0)) <= ttl:
                return data
        except Exception:
            return None
        return None

    @staticmethod
    def _cache_write(bucket: str, key: str, payload: dict) -> None:
        if not _cache_enabled():
            return
        try:
            d = _cache_dir() / bucket
            d.mkdir(parents=True, exist_ok=True)
            path = d / f"{key}.json"
            tmp = path.with_suffix(".tmp")
            out = dict(payload)
            out["cached_at"] = time.time()
            tmp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except Exception:
            pass

    @staticmethod
    def _pick_vtt_url(entries: list) -> str | None:
        for ext in ("vtt", "srv3", "ttml"):
            for e in entries:
                if isinstance(e, dict) and e.get("ext") == ext and e.get("url"):
                    return str(e["url"])
        for e in entries:
            if isinstance(e, dict) and e.get("url"):
                return str(e["url"])
        return None

    def _lookup_cached_subtitle(
        self,
        vid: str,
        wanted: list[str],
        compiled: list[tuple[bool, re.Pattern[str] | None]],
    ) -> tuple[str, list | None]:
        """Return (status, items) where status is 'hit', 'not_found', or 'miss'."""
        rec = self._cache_read("subs", vid, _YT_CACHE_TTL)
        if not rec:
            return ("miss", None)
        if rec.get("not_found"):
            if time.time() - float(rec.get("cached_at", 0)) <= _YT_NEG_CACHE_TTL:
                return ("not_found", None)
            return ("miss", None)
        tracks = rec.get("tracks") or {}
        if not tracks:
            return ("miss", None)
        matched = _match_langs(compiled, list(tracks.keys()), match_orig=True)
        if matched:
            return ("hit", [tracks[matched[0]]])
        default_code = rec.get("default_code")
        if default_code in tracks and (",".join(wanted) == _DEFAULT_LANGS or rec.get("only_lang")):
            return ("hit", [tracks[default_code]])
        return ("miss", None)

    def _store_cached_subtitle(self, vid: str, code: str, item: dict, only_lang: bool) -> None:
        rec = self._cache_read("subs", vid, _YT_CACHE_TTL) or {}
        tracks = dict(rec.get("tracks") or {})
        tracks[code] = item
        self._cache_write(
            "subs",
            vid,
            {
                "tracks": tracks,
                "default_code": rec.get("default_code") or code,
                "only_lang": bool(only_lang),
                "not_found": False,
            },
        )

    def _ytdlp_read(self, *, target: str, timeout: float) -> list:
        url = _video_url(target)
        vid = self._extract_video_id(url)
        cached = self._cache_read("meta", vid, _YT_CACHE_TTL)
        if cached and cached.get("item"):
            return [cached["item"]]
        out = _run_ytdlp(["--dump-json", "--skip-download", "--no-playlist", url], timeout)
        info = json.loads(out.splitlines()[-1])
        item = make_item(
            title=info.get("title"),
            url=info.get("webpage_url"),
            author=info.get("uploader") or info.get("channel"),
            published_at=_iso_date(info.get("upload_date")),
            text=info.get("description"),
            raw={k: info.get(k) for k in _RAW_KEYS},
        )
        self._cache_write("meta", vid, {"item": item})
        return [item]

    def _ytdlp_search(self, *, query: str, limit: int, timeout: float) -> list:
        qnorm = " ".join(query.strip().lower().split())
        skey = hashlib.sha256(f"{limit}:{qnorm}".encode("utf-8")).hexdigest()[:24]
        cached = self._cache_read("search", skey, _YT_SEARCH_CACHE_TTL)
        if cached and isinstance(cached.get("items"), list):
            return cached["items"]
        out = _run_ytdlp(["--flat-playlist", "--dump-json", f"ytsearch{limit}:{query}"], timeout)
        items = []
        for line in out.splitlines():
            if not line.strip():
                continue
            info = json.loads(line)
            vid = info.get("id")
            items.append(
                make_item(
                    title=info.get("title"),
                    url=info.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else None),
                    author=info.get("channel") or info.get("uploader"),
                    text=info.get("description"),
                    raw={k: info.get(k) for k in _RAW_KEYS},
                )
            )
        if items:
            self._cache_write("search", skey, {"items": items})
        return items

    def _fetch_vtt_direct(self, vtt_url: str, timeout: float, code: str) -> str:
        from curl_cffi import requests as cf_requests

        headers = {
            "Referer": "https://www.youtube.com/",
            "Origin": "https://www.youtube.com",
            "Accept-Language": "en-US,en;q=0.9",
        }
        resp = cf_requests.get(vtt_url, headers=headers, impersonate="chrome", timeout=min(25.0, timeout))
        if resp.status_code == 429 and timeout > 6.0:
            time.sleep(4.0)
            resp = cf_requests.get(vtt_url, headers=headers, impersonate="chrome", timeout=min(25.0, timeout - 4.0))
        if resp.status_code == 429:
            raise ReachError(RATE_LIMITED, f"caption HTTP 429 for {code}")
        if resp.status_code >= 400:
            raise ReachError(NOT_FOUND, f"caption HTTP {resp.status_code} for {code}")
        return resp.text

    def _ytdlp_subtitle(self, *, target: str, lang: str, timeout: float) -> list:
        global _YT_LAST_SUB_TS
        url = _video_url(target)
        wanted = [x.strip() for x in lang.split(",") if x.strip()]
        compiled = _compile_lang_patterns(wanted)
        vid = self._extract_video_id(url)

        status, cached_items = self._lookup_cached_subtitle(vid, wanted, compiled)
        if status == "hit" and cached_items:
            return cached_items
        if status == "not_found":
            raise ReachError(NOT_FOUND, f"no subtitles in {', '.join(wanted)} for this video (cached)")

        interval = _sub_interval()
        with _YT_LOCK:
            status, cached_items = self._lookup_cached_subtitle(vid, wanted, compiled)
            if status == "hit" and cached_items:
                return cached_items
            if status == "not_found":
                raise ReachError(NOT_FOUND, f"no subtitles in {', '.join(wanted)} for this video (cached)")

            if interval > 0:
                wait = interval - (time.monotonic() - _YT_LAST_SUB_TS)
                if wait > 0:
                    time.sleep(wait)

            deadline = time.monotonic() + timeout  # one budget for metadata + subtitle fetch
            info = json.loads(_run_ytdlp(["-J", "--no-playlist", url], timeout))
            choice = _pick_subtitle_track(info, wanted, compiled=compiled)
            if choice is None:
                _YT_LAST_SUB_TS = time.monotonic()
                if not info.get("subtitles") and not info.get("automatic_captions"):
                    self._cache_write("subs", vid, {"not_found": True})
                raise ReachError(NOT_FOUND, f"no subtitles in {', '.join(wanted)} for this video")
            code, automatic = choice
            left = deadline - time.monotonic()
            if left <= 0:
                _YT_LAST_SUB_TS = time.monotonic()
                raise ReachError(TIMEOUT, f"finding the subtitle track used the whole {timeout:.0f}s")

            vtt_raw: str | None = None
            if _direct_vtt_enabled():
                pool = (info.get("automatic_captions") if automatic else info.get("subtitles")) or {}
                vtt_url = self._pick_vtt_url(pool.get(code) or [])
                if vtt_url:
                    vtt_raw = self._fetch_vtt_direct(vtt_url, left, code)

            if vtt_raw is None:
                with private_temporary_directory(prefix="agent-reach-subs-") as tmp:
                    info_path = os.path.join(tmp, "info.json")
                    with open(info_path, "w", encoding="utf-8") as fh:
                        json.dump(info, fh)
                    _run_ytdlp(
                        [
                            "--load-info-json", info_path,
                            "--skip-download", "--no-simulate",
                            "--write-auto-subs" if automatic else "--write-subs",
                            "--sub-langs", re.escape(code), "--sub-format", "vtt",
                            "-o", "%(id)s.%(ext)s",
                        ],
                        left,
                        cwd=tmp,
                    )
                    files = [f for f in os.listdir(tmp) if f.endswith(".vtt")]
                    if not files:
                        _YT_LAST_SUB_TS = time.monotonic()
                        raise ReachError(NOT_FOUND, f"no subtitles in {', '.join(wanted)} for this video")
                    with open(os.path.join(tmp, files[0]), encoding="utf-8", errors="replace") as fh:
                        vtt_raw = fh.read()

            _YT_LAST_SUB_TS = time.monotonic()
            text = vtt_to_text(vtt_raw)
            if not text.strip():
                raise ReachError(NOT_FOUND, f"empty subtitle track {code} for this video")

            raw_meta: dict = {"lang": code}
            if info.get("duration") is not None:
                raw_meta["duration"] = info.get("duration")
            if info.get("id") is not None and (info.get("uploader") or info.get("channel") or info.get("duration") is not None):
                raw_meta["id"] = info.get("id")
                raw_meta["is_auto"] = automatic

            item = make_item(
                title=info.get("title"),
                url=info.get("webpage_url") or url,
                author=info.get("uploader") or info.get("channel"),
                published_at=_iso_date(info.get("upload_date")),
                text=text,
                raw=raw_meta,
            )
            manual_count = len([c for c in (info.get("subtitles") or {}) if c != "live_chat"])
            self._store_cached_subtitle(vid, code, item, only_lang=(manual_count <= 1))
            return [item]

    def _whisper_transcribe(self, *, target: str, timeout: float) -> list:
        from agent_reach.transcribe import NoProviderConfigured, TranscribeError
        from agent_reach.transcribe import transcribe as _transcribe

        url = _video_url(target)
        try:
            text = _transcribe(url)
        except NoProviderConfigured:
            raise ReachError(
                "NEED_SETUP", "no Whisper API key configured",
                hint="Ask the user for a free key from https://console.groq.com, then run `agent-reach configure groq-key`.",
            ) from None
        except TranscribeError as exc:
            raise ReachError("UPSTREAM_BROKEN", str(exc)[:300]) from None
        return [make_item(url=url, text=text)]
