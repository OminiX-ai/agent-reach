#!/usr/bin/env python3
"""Authenticated HTTP API server wrapping Agent Reach channels."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import os
from pathlib import Path
from typing import Any, Dict, Optional

import anyio
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from agent_reach import __version__ as AGENT_REACH_VERSION
from agent_reach.channels import get_all_channels, get_channel
from agent_reach.runtime.dispatch import run_action
from agent_reach.runtime.manage import doctor as run_doctor


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    channel: str = Field(default="web", min_length=1, max_length=64)
    limit: int = Field(default=5, ge=1, le=20)
    backend: Optional[str] = Field(default=None, max_length=64)
    timeout: float = Field(default=30.0, ge=1.0, le=120.0)


class ReadRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=4096)
    channel: Optional[str] = Field(default=None, max_length=64)
    backend: Optional[str] = Field(default=None, max_length=64)
    timeout: float = Field(default=30.0, ge=1.0, le=120.0)


class ActionRequest(BaseModel):
    channel: str = Field(..., min_length=1, max_length=64)
    action: str = Field(..., min_length=1, max_length=64)
    params: Dict[str, Any] = Field(default_factory=dict)
    backend: Optional[str] = Field(default=None, max_length=64)
    timeout: float = Field(default=30.0, ge=1.0, le=120.0)


def _status_for_envelope(payload: dict) -> int:
    if payload.get("ok"):
        return status.HTTP_200_OK
    code = (payload.get("error") or {}).get("code", "")
    if code == "BAD_INPUT":
        return status.HTTP_400_BAD_REQUEST
    if code == "NOT_FOUND":
        return status.HTTP_404_NOT_FOUND
    if code == "RATE_LIMITED":
        return status.HTTP_429_TOO_MANY_REQUESTS
    if code == "TIMEOUT":
        return status.HTTP_504_GATEWAY_TIMEOUT
    if code in ("NEED_LOGIN", "PLATFORM_BLOCKED", "BUSY"):
        return status.HTTP_503_SERVICE_UNAVAILABLE
    return status.HTTP_502_BAD_GATEWAY


def _resolve_read_channel(url: str, requested: Optional[str]):
    if requested:
        ch = get_channel(requested.strip().lower())
        if ch is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"unknown channel: {requested}",
            )
        return ch
    for ch in get_all_channels():
        if ch.name != "web" and ch.can_handle(url):
            return ch
    ch = get_channel("web")
    if ch is None:
        raise HTTPException(status_code=500, detail="web channel unavailable")
    return ch


def create_app(api_key: Optional[str], max_concurrency: int = 8) -> FastAPI:
    app = FastAPI(title="Agent Reach API", version=AGENT_REACH_VERSION)
    sem = asyncio.Semaphore(max(1, max_concurrency))

    async def verify_auth(
        authorization: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
    ) -> None:
        if api_key is None:
            return
        token = None
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        elif x_api_key:
            token = x_api_key.strip()
        if not token or not hmac.compare_digest(token, api_key):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid or missing API key",
            )

    @app.get("/health")
    async def health() -> dict:
        return {
            "status": "ok",
            "service": "agent-reach-api",
            "version": AGENT_REACH_VERSION,
            "auth_required": api_key is not None,
            "channels": [ch.name for ch in get_all_channels()],
        }

    @app.get("/v1/channels", dependencies=[Depends(verify_auth)])
    async def list_channels() -> dict:
        out = []
        for ch in get_all_channels():
            out.append(
                {
                    "name": ch.name,
                    "level": getattr(ch, "level", "optional"),
                    "description": ch.description,
                    "actions": [
                        {
                            "name": a.name,
                            "description": a.help,
                            "params": [
                                {
                                    "name": p.name,
                                    "required": p.required,
                                    "default": p.default,
                                    "description": p.help,
                                }
                                for p in a.params
                            ],
                        }
                        for a in ch.actions
                    ],
                }
            )
        return {"ok": True, "channels": out}

    @app.get("/v1/doctor", dependencies=[Depends(verify_auth)])
    async def doctor_status() -> dict:
        async with sem:
            data = await anyio.to_thread.run_sync(run_doctor)
        return {"ok": True, "result": data}

    @app.post("/v1/search", dependencies=[Depends(verify_auth)])
    async def search(req: SearchRequest) -> JSONResponse:
        ch = get_channel(req.channel.strip().lower())
        if ch is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"unknown channel: {req.channel}",
            )
        params = {"query": req.query.strip(), "limit": req.limit}
        async with sem:
            payload = await anyio.to_thread.run_sync(
                lambda: run_action(
                    ch,
                    "search",
                    params,
                    timeout=req.timeout,
                    only_backend=req.backend,
                )
            )
        return JSONResponse(status_code=_status_for_envelope(payload), content=payload)

    @app.post("/v1/read", dependencies=[Depends(verify_auth)])
    async def read(req: ReadRequest) -> JSONResponse:
        ch = _resolve_read_channel(req.url.strip(), req.channel)
        params = {"target": req.url.strip()}
        async with sem:
            payload = await anyio.to_thread.run_sync(
                lambda: run_action(
                    ch,
                    "read",
                    params,
                    timeout=req.timeout,
                    only_backend=req.backend,
                )
            )
        return JSONResponse(status_code=_status_for_envelope(payload), content=payload)

    @app.post("/v1/action", dependencies=[Depends(verify_auth)])
    async def action(req: ActionRequest) -> JSONResponse:
        ch = get_channel(req.channel.strip().lower())
        if ch is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"unknown channel: {req.channel}",
            )
        async with sem:
            payload = await anyio.to_thread.run_sync(
                lambda: run_action(
                    ch,
                    req.action.strip(),
                    dict(req.params),
                    timeout=req.timeout,
                    only_backend=req.backend,
                )
            )
        return JSONResponse(status_code=_status_for_envelope(payload), content=payload)

    return app


def _load_key(key_file: Optional[str], raw_key: Optional[str], no_auth: bool) -> Optional[str]:
    if no_auth:
        return None
    if raw_key and raw_key.strip():
        return raw_key.strip()
    if key_file:
        text = Path(key_file).read_text(encoding="utf-8").strip()
        if not text:
            raise SystemExit(f"error: key file {key_file} is empty")
        return text
    raise SystemExit("error: provide --key-file, --api-key, or --no-auth")


def main() -> None:
    # Default to fast direct curl_cffi VTT fetch when running as a shared API server.
    os.environ.setdefault("AGENT_REACH_YT_DIRECT_VTT", "1")

    parser = argparse.ArgumentParser(description="Agent Reach HTTP API Server")
    parser.add_argument("--host", default=os.environ.get("AGENT_REACH_HOST", "0.0.0.0"))
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("AGENT_REACH_PORT", "8024"))
    )
    parser.add_argument(
        "--key-file", default=os.environ.get("AGENT_REACH_API_KEY_FILE")
    )
    parser.add_argument("--api-key", default=os.environ.get("AGENT_REACH_API_KEY"))
    parser.add_argument("--no-auth", action="store_true")
    parser.add_argument(
        "--max-concurrency",
        type=int,
        default=int(os.environ.get("AGENT_REACH_MAX_CONCURRENCY", "8")),
    )
    args = parser.parse_args()

    api_key = _load_key(args.key_file, args.api_key, args.no_auth)
    app = create_app(api_key=api_key, max_concurrency=args.max_concurrency)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
