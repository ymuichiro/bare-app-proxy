"""Disposable application fixture, NOT part of the proxy product.

Trust is established once by the service credential dependency. The application
owns files and decides authorization; it has no JWT or cloud storage dependency.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from collections.abc import Iterator
from html import escape
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

SECRET = os.environ["BACKEND_SERVICE_SECRET"]
HOOK_SECRET = os.environ["HOOK_SERVICE_SECRET"]
DB_PATH = Path(os.getenv("DEMO_DB_PATH", "/data/application.sqlite"))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
DB_BUSY_TIMEOUT_SECONDS = 3
LOGGER = logging.getLogger("uvicorn.error")
app = FastAPI(title="BareAppProxy application fixture", docs_url=None, redoc_url=None)
control = {"authorization": "normal", "completion_fail": False, "active": 0, "peak": 0, "started": 0}


@contextmanager
def database() -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(DB_PATH, timeout=DB_BUSY_TIMEOUT_SECONDS)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


@app.exception_handler(sqlite3.Error)
async def database_error(request: Request, error: sqlite3.Error) -> JSONResponse:
    code = getattr(error, "sqlite_errorcode", sqlite3.SQLITE_ERROR)
    # SQLite's extended codes keep the primary result code in the low byte.
    status = 503 if (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) else 500
    request_id = request.headers.get("x-request-id", "")
    if not re.fullmatch(r"r_[A-Za-z0-9_-]{1,128}", request_id):
        request_id = "-"
    LOGGER.error("fixture_database_error status=%d sqlite_code=%d request_id=%s", status, code, request_id)
    return JSONResponse({"detail": "fixture database unavailable"}, status_code=status)


with database() as db:
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS files (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, filename TEXT NOT NULL,
        declared_size INTEGER NOT NULL, size INTEGER, status TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, file_id TEXT NOT NULL);
    """)


def credential(actual: str | None, expected: str) -> None:
    if actual is None or not hmac.compare_digest(actual, expected):
        raise HTTPException(401, "service authentication required")


def user(
    x_bap_service_token: Annotated[str | None, Header()] = None,
    x_authenticated_user: Annotated[str | None, Header()] = None,
) -> str:
    credential(x_bap_service_token, SECRET)
    if not x_authenticated_user:
        raise HTTPException(401, "identity required")
    return x_authenticated_user


def internal(x_bap_service_token: Annotated[str | None, Header()] = None) -> None:
    credential(x_bap_service_token, HOOK_SECRET)


User = Annotated[str, Depends(user)]


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "fixture": True}


@app.api_route("/fixture-shell/{page:path}", methods=["GET", "HEAD"])
def document_shell(request: Request, principal: User) -> HTMLResponse:
    return HTMLResponse(
        f'<!doctype html><title>Dynamic shell</title>'
        f'<main data-principal="{escape(principal)}" data-query="{escape(request.url.query)}"></main>',
        headers={"Cache-Control": "public, max-age=600"},
    )


@app.api_route("/api/echo", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def echo(request: Request, principal: User) -> dict:
    data = await request.body()  # Small API fixture only; storage never flows here.
    return {
        "principalId": principal,
        "method": request.method,
        "bodyBytes": len(data),
        "bodySha256": hashlib.sha256(data).hexdigest(),
        "query": dict(request.query_params),
        "gatewayCookieForwarded": "__Host-session" in request.cookies,
        "authorizationForwarded": "authorization" in request.headers,
        "storageHeaderForwarded": "x-storage-file-id" in request.headers,
        "requestId": request.headers.get("x-request-id"),
    }


class InitFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str = Field(min_length=1, max_length=180)
    sizeBytes: int = Field(ge=0, le=50 * 1024 * 1024)


@app.post("/api/files/init", status_code=201)
def initialize_file(body: InitFile, principal: User) -> dict:
    file_id = secrets.token_hex(16)
    with database() as db:
        db.execute("INSERT INTO files(id,owner,filename,declared_size,status) VALUES(?,?,?,?,?)",
                   (file_id, principal, body.filename, body.sizeBytes, "pending"))
    return {"fileId": file_id, "uploadUrl": f"/storage/files/{file_id}"}


@app.get("/api/files")
def files(principal: User) -> dict:
    with database() as db:
        rows = db.execute("SELECT id,filename,size,status,created_at FROM files WHERE owner=? ORDER BY created_at DESC,rowid DESC LIMIT 100", (principal,)).fetchall()
    return {"files": [dict(row) for row in rows]}


@app.get("/api/files/{file_id}")
def file_status(file_id: str, principal: User) -> dict:
    with database() as db:
        row = db.execute("SELECT id,filename,size,status FROM files WHERE id=? AND owner=?", (file_id, principal)).fetchone()
    if row is None:
        raise HTTPException(404)
    return dict(row)


@app.post("/internal/storage/authorize", dependencies=[Depends(internal)])
async def authorize(request: Request) -> Response:
    # Fixed, empty-body contract. Authenticated identity is generated by the proxy.
    if await request.body():
        raise HTTPException(400, "authorization hook requires an empty body")
    mode = control["authorization"]
    if mode == "timeout":
        await asyncio.sleep(3)
    elif mode == "deny":
        return Response(status_code=403)
    elif mode == "unavailable":
        return Response(status_code=503)
    elif mode == "unauthorized":
        return Response(status_code=401)
    elif mode == "unexpected_success":
        return Response(status_code=202)
    elif mode == "redirect":
        return Response(status_code=302, headers={"Location": "/health"})
    principal = request.headers.get("x-authenticated-user")
    file_id = request.headers.get("x-storage-file-id")
    operation = request.headers.get("x-storage-operation")
    with database() as db:
        row = db.execute("SELECT owner,status FROM files WHERE id=?", (file_id,)).fetchone()
    if row is None or row["owner"] != principal:
        return Response(status_code=404)
    if operation == "upload" and row["status"] == "pending":
        return Response(status_code=204)
    if operation == "download" and row["status"] == "ready":
        return Response(status_code=204)
    return Response(status_code=403)


class Completed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1]
    type: Literal["storage.upload.completed"]
    eventId: str = Field(min_length=1, max_length=128)
    fileId: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    sizeBytes: int = Field(ge=0)
    observedAt: str = Field(max_length=64)
    requestId: str = Field(max_length=128)


@app.post("/internal/storage/completed", dependencies=[Depends(internal)])
def completed(event: Completed) -> Response:
    if control["completion_fail"]:
        return Response(status_code=503)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status,size FROM files WHERE id=?", (event.fileId,)).fetchone()
        if row is None:
            raise HTTPException(404)
        if row["status"] == "ready" and row["size"] != event.sizeBytes:
            raise HTTPException(409, "conflicting completion")
        recorded = db.execute("SELECT file_id FROM events WHERE id=?", (event.eventId,)).fetchone()
        if recorded is None:
            db.execute("INSERT INTO events(id,file_id) VALUES(?,?)", (event.eventId, event.fileId))
        elif recorded["file_id"] != event.fileId:
            raise HTTPException(409, "completion event belongs to a different file")
        if row["status"] != "ready":
            db.execute("UPDATE files SET status='ready',size=? WHERE id=?", (event.sizeBytes, event.fileId))
    return Response(status_code=204)


@app.get("/api/limited/work")
@app.post("/api/deadline/work")
@app.post("/api/response-wait/work")
async def work(request: Request, principal: User, ms: Annotated[int, Query(ge=0, le=10000)] = 700) -> dict:
    if request.method == "POST":
        await request.body()
    control["active"] += 1
    control["started"] += 1
    control["peak"] = max(control["peak"], control["active"])
    try:
        await asyncio.sleep(ms / 1000)
        return {"waitMs": ms, "active": control["active"], "peak": control["peak"]}
    finally:
        control["active"] -= 1


@app.post("/api/response-wait/delayed-rejection")
async def delayed_rejection(principal: User) -> Response:
    # Model an origin that takes time to decide whether it will accept the body.
    await asyncio.sleep(4.5)
    return Response(status_code=422)


@app.get("/api/deadline/stream")
async def deadline_stream(principal: User, slow: bool = False) -> StreamingResponse:
    async def generate():
        yield b"start\n"
        await asyncio.sleep(0.8 if slow else 0.05)
        yield b"progress\n"
        await asyncio.sleep(3 if slow else 0.05)
        yield b"complete\n"

    return StreamingResponse(generate(), media_type="application/octet-stream")


@app.get("/api/rate/ping")
def rate_ping(principal: User) -> dict:
    return {"pong": True}


@app.get("/api/stream/events")
async def events(principal: User, request: Request) -> StreamingResponse:
    async def generate():
        for n in range(20):
            if await request.is_disconnected():
                return
            yield f"id: {n}\nevent: tick\ndata: {json.dumps({'tick': n})}\n\n"
            await asyncio.sleep(.25)
        yield "event: done\ndata: {}\n\n"
    return StreamingResponse(generate(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})


@app.websocket("/api/ws/echo")
async def websocket_echo(ws: WebSocket) -> None:
    try:
        credential(ws.headers.get("x-bap-service-token"), SECRET)
        if not ws.headers.get("x-authenticated-user"):
            raise HTTPException(401)
    except HTTPException:
        await ws.close(code=1008)
        return
    await ws.accept()
    try:
        while True:
            text = await ws.receive_text()
            if len(text) > 4096:
                await ws.close(code=1009)
                return
            await ws.send_text(text)
    except WebSocketDisconnect:
        pass


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    authorization: Literal[
        "normal", "deny", "timeout", "unavailable", "unauthorized", "unexpected_success", "redirect"
    ] = "normal"
    completion_fail: bool = False


@app.post("/api/demo/control")
def set_control(body: Control, principal: User) -> dict:
    control.update(body.model_dump())
    return dict(control)


@app.get("/api/demo/control")
def get_control(principal: User) -> dict:
    return dict(control)
