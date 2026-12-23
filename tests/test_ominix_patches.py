# -*- coding: utf-8 -*-
"""Tests for OminiX-ai fork patches: YouTube 3-tier cache, per-action cooldown, and HTTP API."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_reach.channels.base import Action, Channel, Param
from agent_reach.channels.youtube import YouTubeChannel, vtt_to_text
from agent_reach.runtime import dispatch
from agent_reach.runtime.result import NOT_FOUND, RATE_LIMITED, ReachError


def test_vtt_to_text_normalizes_nbsp_and_whitespace():
    vtt = (
        "WEBVTT\n\n"
        "00:00:00.000 --> 00:00:02.000\n"
        "This machine&nbsp;&nbsp;weighs a\xa0lot.\n\n"
        "00:00:02.000 --> 00:00:04.000\n"
        "This machine weighs a lot.\n"
    )
    assert vtt_to_text(vtt) == "This machine weighs a lot."


def test_youtube_subtitle_cache_hits_across_url_formats_and_lang_order(monkeypatch, tmp_path):
    from agent_reach.channels import youtube

    monkeypatch.setenv("AGENT_REACH_YT_CACHE", "1")
    monkeypatch.setenv("AGENT_REACH_YT_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_REACH_YT_SUB_INTERVAL", "0")
    monkeypatch.setenv("AGENT_REACH_YT_DIRECT_VTT", "0")

    calls = []

    def fake_run(args, timeout, cwd=None):
        calls.append(args)
        if "-J" in args:
            return json.dumps({
                "id": "JZs1AaulW2s",
                "title": "High-NA EUV",
                "uploader": "42 Index",
                "upload_date": "20250829",
                "duration": 364,
                "webpage_url": "https://www.youtube.com/watch?v=JZs1AaulW2s",
                "subtitles": {"en": [{"ext": "vtt", "url": "https://example.com/en.vtt"}]},
            })
        Path(cwd, "JZs1AaulW2s.en.vtt").write_text(
            "WEBVTT\n\n00:00.000 --> 00:01.000\nblue whale\n", encoding="utf-8"
        )
        return ""

    monkeypatch.setattr(youtube, "_run_ytdlp", fake_run)
    ch = YouTubeChannel()

    first = ch._ytdlp_subtitle(
        target="https://www.youtube.com/watch?v=JZs1AaulW2s",
        lang="en,en-orig,zh-Hans,zh",
        timeout=30,
    )
    assert first[0]["text"] == "blue whale"
    assert first[0]["author"] == "42 Index"
    assert first[0]["published_at"] == "2025-08-29"
    assert len(calls) == 2

    # Different URL formats & different lang ordering must hit disk cache with zero yt-dlp calls.
    second = ch._ytdlp_subtitle(target="https://youtu.be/JZs1AaulW2s", lang="en", timeout=30)
    third = ch._ytdlp_subtitle(target="JZs1AaulW2s", lang="zh-Hans,en", timeout=30)
    assert second[0]["text"] == "blue whale"
    assert third[0]["text"] == "blue whale"
    assert len(calls) == 2


def test_youtube_negative_subtitle_cache_avoids_repeated_misses(monkeypatch, tmp_path):
    from agent_reach.channels import youtube

    monkeypatch.setenv("AGENT_REACH_YT_CACHE", "1")
    monkeypatch.setenv("AGENT_REACH_YT_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_REACH_YT_SUB_INTERVAL", "0")

    calls = []

    def fake_run(args, timeout, cwd=None):
        calls.append(args)
        return json.dumps({"id": "h_zgURwr6nA", "title": "Teaser", "subtitles": {}, "automatic_captions": {}})

    monkeypatch.setattr(youtube, "_run_ytdlp", fake_run)
    ch = YouTubeChannel()

    with pytest.raises(ReachError) as e1:
        ch._ytdlp_subtitle(target="https://www.youtube.com/watch?v=h_zgURwr6nA", lang="en", timeout=30)
    assert e1.value.code == NOT_FOUND
    assert len(calls) == 1

    with pytest.raises(ReachError) as e2:
        ch._ytdlp_subtitle(target="https://youtu.be/h_zgURwr6nA", lang="en", timeout=30)
    assert e2.value.code == NOT_FOUND
    assert len(calls) == 1


def test_youtube_search_and_meta_caches(monkeypatch, tmp_path):
    from agent_reach.channels import youtube

    monkeypatch.setenv("AGENT_REACH_YT_CACHE", "1")
    monkeypatch.setenv("AGENT_REACH_YT_CACHE_DIR", str(tmp_path))

    search_calls = 0

    def fake_run(args, timeout, cwd=None):
        nonlocal search_calls
        search_calls += 1
        if "--flat-playlist" in args:
            return json.dumps({"id": "abc12345678", "title": "ASML Talk", "channel": "Tech"})
        return json.dumps({
            "id": "abc12345678",
            "title": "ASML Talk",
            "webpage_url": "https://www.youtube.com/watch?v=abc12345678",
            "description": "Overview",
        })

    monkeypatch.setattr(youtube, "_run_ytdlp", fake_run)
    ch = YouTubeChannel()

    r1 = ch._ytdlp_search(query="ASML EUV", limit=3, timeout=30)
    r2 = ch._ytdlp_search(query="  asml   euv ", limit=3, timeout=30)
    assert r1 == r2
    assert search_calls == 1

    m1 = ch._ytdlp_read(target="https://www.youtube.com/watch?v=abc12345678", timeout=30)
    m2 = ch._ytdlp_read(target="https://youtu.be/abc12345678", timeout=30)
    assert m1 == m2
    assert search_calls == 2


def test_per_action_cooldown_does_not_block_sibling_action():
    class DualActionChannel(Channel):
        name = "dual_fixture"
        description = "fixture"
        actions = (
            Action("subtitle", "sub", (Param("target", "id"),), (("b", "_sub"),)),
            Action("search", "search", (Param("query", "q"),), (("b", "_search"),)),
        )

        def can_handle(self, url: str) -> bool:
            return False

        def _sub(self, *, target: str, timeout: float):
            raise ReachError(RATE_LIMITED, "HTTP 429 on subtitle")

        def _search(self, *, query: str, timeout: float):
            return [{"title": f"ok:{query}"}]

    ch = DualActionChannel()
    sub_err = dispatch.run_action(ch, "subtitle", {"target": "abc"})
    assert sub_err["error"]["code"] == RATE_LIMITED

    # Sibling `search` action on the same channel must remain unblocked.
    search_ok = dispatch.run_action(ch, "search", {"query": "hello"})
    assert search_ok["ok"] is True
    assert search_ok["items"][0]["title"] == "ok:hello"

    # Re-calling `subtitle` hits the per-action cooldown immediately without invoking backend.
    sub_cd = dispatch.run_action(ch, "subtitle", {"target": "abc"})
    assert sub_cd["error"]["code"] == RATE_LIMITED
    assert sub_cd["meta"]["attempts"] == []


def test_api_server_auth_and_health():
    fastapi = pytest.importorskip("fastapi")
    _ = fastapi
    from fastapi.testclient import TestClient

    from agent_reach.api_server import create_app

    app = create_app(api_key="test-secret", max_concurrency=2)
    client = TestClient(app)

    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"
    assert h.json()["auth_required"] is True

    assert client.get("/v1/channels").status_code == 401
    ok = client.get("/v1/channels", headers={"Authorization": "Bearer test-secret"})
    assert ok.status_code == 200
    names = [c["name"] for c in ok.json()["channels"]]
    assert "youtube" in names
