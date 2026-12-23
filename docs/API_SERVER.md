# Agent Reach HTTP API Server (OminiX-ai Fork)

This fork extends upstream `Panniantong/Agent-Reach` with:

1. **Authenticated HTTP API server (`agent-reach-api` / `agent_reach/api_server.py`)**:
   - `GET /health` (unauthenticated health & channel list)
   - `GET /v1/channels` (channel & action schema discovery)
   - `GET /v1/doctor` (runtime diagnostics)
   - `POST /v1/search` (`{"channel":"youtube","query":"...","limit":5}`)
   - `POST /v1/read` (`{"url":"https://www.youtube.com/watch?v=..."}`)
   - `POST /v1/action` (`{"channel":"youtube","action":"subtitle","params":{"target":"...","lang":"en,en-orig,zh-Hans,zh"}}`)
   - Bearer / `X-API-Key` authentication via `--key-file`, `--api-key`, or `--no-auth`, plus `--max-concurrency` semaphore.
2. **Production YouTube subtitle reliability & 3-tier disk caching (`agent_reach/channels/youtube.py`)**:
   - Upgraded `yt-dlp` pin (`2026.12.12`) with `deno` / `node` JS runtime support.
   - Fast direct `curl_cffi` VTT fetch (`AGENT_REACH_YT_DIRECT_VTT=1`, enabled automatically by `agent-reach-api`) with Chrome impersonation, `Referer`/`Origin` headers, `2.5s` polite spacing (`AGENT_REACH_YT_SUB_INTERVAL`), and 1x `4s` backoff retry on transient HTTP 429.
   - 3-tier disk cache under `~/.agent-reach/cache/yt_subs/` (`AGENT_REACH_YT_CACHE_DIR`):
     - `subs/<video_id>.json`: 24h subtitle cache with cross-URL (`watch?v=` / `youtu.be/` / raw ID) and cross-language-order lookup, plus 1h negative cache for captionless videos;
     - `meta/<video_id>.json`: 24h video metadata cache;
     - `search/<hash>.json`: 10m normalized YouTube search cache.
   - Normalized `&nbsp;` / `\xa0` whitespace in `vtt_to_text`.
3. **Per-action rate-limit cooldown isolation (`agent_reach/runtime/dispatch.py`)**:
   - Default cooldown reduced from `3600s` (1 hour) to `30s` (overridable via `AGENT_REACH_RATE_LIMIT_SECONDS`).
   - Cooldowns are scoped per `channel:action` (e.g., a transient `youtube:subtitle` 429 no longer locks out `youtube:search`).

## Quick Start

```bash
python3 -m venv /opt/agent-reach/venv
/opt/agent-reach/venv/bin/pip install -e ".[api]"

# Optional but recommended for YouTube JS challenges: install deno into the venv bin
curl -fsSL https://github.com/denoland/deno/releases/latest/download/deno-aarch64-apple-darwin.zip -o /tmp/deno.zip
unzip -qo /tmp/deno.zip -d /opt/agent-reach/venv/bin/ && rm -f /tmp/deno.zip

# Run authenticated HTTP API server on port 8024
/opt/agent-reach/venv/bin/agent-reach-api \
  --host 0.0.0.0 --port 8024 \
  --key-file /path/to/api-key
```

See [`deploy/com.agent-reach.api.plist.example`](../deploy/com.agent-reach.api.plist.example) (macOS `launchd`) and [`deploy/agent-reach-api.service.example`](../deploy/agent-reach-api.service.example) (Linux `systemd`).

## Octos `web-tools` Integration

```bash
octos mcp env web-tools \
  AGENT_REACH_URL="http://<host>:8024" \
  AGENT_REACH_API_KEY="<your-token>"
```
