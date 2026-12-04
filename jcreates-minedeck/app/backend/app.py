"""MineDeck dashboard API: auth, console over WebSocket, status over SSE,
file manager jailed to the server folder, backups, import, settings."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import shutil
import threading
import time
import urllib.parse
import urllib.request

from fastapi import (Body, Depends, FastAPI, File, Form, HTTPException,
                     Request, UploadFile, WebSocket, WebSocketDisconnect)
from fastapi.responses import (FileResponse, JSONResponse,
                               PlainTextResponse, StreamingResponse)
from fastapi.staticfiles import StaticFiles

from . import state
from .ping import ping
from .manager import (Tasks, backup_list, classify, create_backup,
                      delete_backup, dir_size, import_zip, process, prune_backups,
                      restore_backup, run_rcon_safe, tasks, tailer,
                      trash_delete, trash_entry, trash_list, trash_restore,
                      move_to_trash)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")

DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "changeme")
COOKIE = "md_session"
MCGS_URL = "https://api.mclo.gs/1/log"

app = FastAPI(title="MineDeck")


# ------------------------------------------------------------------ auth --
def _key() -> bytes:
    return hashlib.sha256(
        ("minedeck-session:" + DASHBOARD_PASSWORD).encode()).digest()


def make_token() -> str:
    exp = int(time.time()) + 30 * 86400
    sig = hmac.new(_key(), str(exp).encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def check_token(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    exp_s, sig = token.split(".", 1)
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < time.time():
        return False
    good = hmac.new(_key(), exp_s.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, good)


def require_auth(request: Request) -> None:
    if not check_token(request.cookies.get(COOKIE)):
        raise HTTPException(status_code=401, detail="not signed in")


@app.post("/api/login")
def login(body: dict = Body(...)):
    if str(body.get("password", "")) != DASHBOARD_PASSWORD:
        return JSONResponse({"error": "wrong password"}, status_code=401)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(COOKIE, make_token(), max_age=30 * 86400,
                    httponly=True, samesite="lax")
    return resp


@app.get("/api/session")
def session_state():
    authed = check_token(None)
    return {"authed": authed}


@app.get("/api/session/ok")
def session_ok(_=Depends(require_auth)):
    return {"ok": True}


# ---------------------------------------------------------------- status --
def status_snapshot() -> dict:
    st = state.load_state()
    stats = process.stats()
    players = {"count": None, "list": [], "max": None}
    if process.is_running():
        # Silent Server List Ping: RCON "list" made the server log an
        # "RCON Client started/shutting down" pair on every status poll,
        # which flooded the console. A ping logs nothing.
        d = ping()
        if d:
            pl = d.get("players") or {}
            names = [e.get("name") for e in (pl.get("sample") or [])
                     if e.get("name")]
            players = {"count": pl.get("online"), "max": pl.get("max"),
                       "list": names}
    return {
        "running": process.is_running(),
        "stats": stats,
        "players": players,
        "version": st.get("version"),
        "jar_found": os.path.exists(process.jar_path()),
        "needs_eula": process.eula_state() != "ok",
        "crashed": tailer.crashed,
        "crash_detail": tailer.crash_detail,
        "last_start": st.get("last_start"),
        "last_stop": st.get("last_stop"),
        "last_crash": st.get("last_crash"),
    }


@app.get("/api/status")
def status(_=Depends(require_auth)):
    return status_snapshot()


@app.get("/api/events")
async def events():
    async def gen():
        while True:
            data = json.dumps(status_snapshot())
            yield f"data: {data}\n\n"
            await asyncio.sleep(5)
    return StreamingResponse(gen(), media_type="text/event-stream")


# --------------------------------------------------------------- console --
@app.post("/api/console")
def console(body: dict = Body(...), _=Depends(require_auth)):
    cmd = str(body.get("cmd", ""))[:500].strip()
    if not cmd:
        return {"output": ""}
    tailer.broadcast({"line": f"> {cmd}", "cls": "echo", "ts": state.time_now()})
    out = run_rcon_safe(cmd)
    for ln in (out.splitlines() or ["(no output)"]):
        tailer.broadcast({"line": ln, "cls": "response", "ts": ""})
    return {"output": out}


@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    if not check_token(websocket.cookies.get(COOKIE)):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    if tailer.loop is None:
        # the tailer thread needs the running loop to push lines to
        # connected clients; without this the console only shows backlog
        tailer.attach_loop(asyncio.get_running_loop())
    q = tailer.subscribe()
    pump = None
    try:
        for entry in list(tailer.history)[-400:]:
            await websocket.send_json({"type": "log", **entry})

        async def pump_queue():
            while True:
                entry = await q.get()
                await websocket.send_json({"type": "log", **entry})

        pump = asyncio.create_task(pump_queue())
        while True:
            msg = await websocket.receive_json()
            if msg.get("type") == "cmd":
                cmd = str(msg.get("cmd", ""))[:500].strip()
                if cmd:
                    tailer.broadcast({"line": f"> {cmd}", "cls": "echo",
                                      "ts": state.time_now()})
                    out = await asyncio.get_event_loop().run_in_executor(
                        None, run_rcon_safe, cmd)
                    for ln in (out.splitlines() or ["(no output)"]):
                        tailer.broadcast({"line": ln, "cls": "response",
                                          "ts": ""})
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        if pump:
            pump.cancel()
        tailer.unsubscribe(q)


# ------------------------------------------------------------------ logs --
@app.get("/api/logs")
def logs(lines: int = 3000, _=Depends(require_auth)):
    path = os.path.join(state.SERVER_DIR, "logs", "latest.log")
    if not os.path.exists(path):
        return {"exists": False, "lines": []}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read().splitlines()
    except OSError:
        return {"exists": False, "lines": []}
    return {"exists": True, "lines": content[-lines:]}


def mclogs_upload(text: str) -> dict:
    data = urllib.parse.urlencode({"content": text}).encode()
    req = urllib.request.Request(
        MCGS_URL, data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode())
    if not payload.get("success"):
        raise RuntimeError("mclo.gs rejected the upload")
    return {"url": payload.get("url", "")}


@app.post("/api/logs/mclogs")
def logs_to_mclogs(_=Depends(require_auth)):
    path = os.path.join(state.SERVER_DIR, "logs", "latest.log")
    if not os.path.exists(path):
        raise HTTPException(404, "no latest.log yet")
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except OSError as e:
        raise HTTPException(500, str(e))
    return mclogs_upload(text[-5_000_000:])


@app.post("/api/logs/stdout-mclogs")
def stdout_to_mclogs(_=Depends(require_auth)):
    path = os.path.join(state.DATA_ROOT, "last-start-stdout.log")
    if not os.path.exists(path):
        raise HTTPException(404, "no start log yet")
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except OSError as e:
        raise HTTPException(500, str(e))
    return mclogs_upload(text[-5_000_000:])


# ----------------------------------------------------------------- files --
def safe_path(rel: str) -> str:
    base = os.path.realpath(state.SERVER_DIR)
    p = os.path.realpath(os.path.join(base, rel.lstrip("/")))
    if p != base and not p.startswith(base + os.sep):
        raise HTTPException(400, "path escapes the server folder")
    return p


@app.get("/api/files")
def files_list(path: str = "", _=Depends(require_auth)):
    p = safe_path(path)
    if not os.path.exists(p):
        raise HTTPException(404, "not found")
    entries = []
    for name in sorted(os.listdir(p), key=str.lower):
        full = os.path.join(p, name)
        is_dir = os.path.isdir(full)
        entries.append({"name": name, "dir": is_dir,
                        "size": 0 if is_dir else os.path.getsize(full),
                        "mtime": int(os.path.getmtime(full))})
    return {"path": path, "entries": entries}


@app.get("/api/files/content")
def files_content(path: str, _=Depends(require_auth)):
    p = safe_path(path)
    if os.path.isdir(p) or not os.path.exists(p):
        raise HTTPException(404, "not a file")
    if os.path.getsize(p) > 1_000_000:
        raise HTTPException(400, "file too large to edit in the browser "
                                 "(download it instead)")
    try:
        text = open(p, encoding="utf-8", errors="replace").read()
    except OSError as e:
        raise HTTPException(500, str(e))
    return {"path": path, "content": text}


@app.put("/api/files/content")
def files_write(body: dict = Body(...), _=Depends(require_auth)):
    p = safe_path(str(body.get("path", "")))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(str(body.get("content", "")))
    return {"ok": True}


async def _save_upload(file: UploadFile, dest: str) -> int:
    size = 0
    with open(dest, "wb") as out:
        while True:
            chunk = await file.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            size += len(chunk)
    return size


@app.post("/api/files/upload")
async def files_upload(path: str = Form(""),
                       file: UploadFile = File(...),
                       _=Depends(require_auth)):
    p = safe_path(path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if os.path.isdir(p):
        p = os.path.join(p, os.path.basename(file.filename or "upload.bin"))
    size = await _save_upload(file, p)
    return {"ok": True, "size": size}


@app.get("/api/files/download")
def files_download(path: str, _=Depends(require_auth)):
    p = safe_path(path)
    if not os.path.isfile(p):
        raise HTTPException(404, "not a file")
    return FileResponse(p, filename=os.path.basename(p))


@app.post("/api/files/mkdir")
def files_mkdir(body: dict = Body(...), _=Depends(require_auth)):
    os.makedirs(safe_path(str(body.get("path", ""))), exist_ok=True)
    return {"ok": True}


@app.post("/api/files/rename")
def files_rename(body: dict = Body(...), _=Depends(require_auth)):
    src = safe_path(str(body.get("src", "")))
    dst = safe_path(str(body.get("dst", "")))
    if not os.path.exists(src):
        raise HTTPException(404, "not found")
    if os.path.exists(dst):
        raise HTTPException(400, "target already exists")
    shutil.move(src, dst)
    return {"ok": True}


@app.post("/api/files/delete")
def files_delete(body: dict = Body(...), _=Depends(require_auth)):
    p = safe_path(str(body.get("path", "")))
    if p == os.path.realpath(state.SERVER_DIR):
        raise HTTPException(400, "the server folder itself cannot be deleted")
    if not os.path.exists(p):
        raise HTTPException(404, "not found")
    return move_to_trash(p, kind="delete")


# ----------------------------------------------------------------- trash --
@app.get("/api/trash")
def trash(_=Depends(require_auth)):
    return {"items": trash_list(),
            "days": state.get_settings()["trash_days"]}


@app.post("/api/trash/restore")
def trash_do_restore(body: dict = Body(...), _=Depends(require_auth)):
    return trash_restore(str(body.get("id", "")))


@app.post("/api/trash/delete")
def trash_do_delete(body: dict = Body(...), _=Depends(require_auth)):
    trash_delete(str(body.get("id", "")))
    return {"ok": True}


# ---------------------------------------------------------------- import --
@app.post("/api/import")
async def do_import(file: UploadFile = File(...), _=Depends(require_auth)):
    if not (file.filename or "").lower().endswith(".zip"):
        raise HTTPException(400, "the import needs a .zip of the server")
    tmp = os.path.join(state.DATA_ROOT, "incoming-import.zip")
    await _save_upload(file, tmp)
    tid = tasks.start("Server import", lambda p: import_zip(p, tmp))
    return {"task": tid}


# --------------------------------------------------------------- backups --
@app.get("/api/backups")
def get_backups(_=Depends(require_auth)):
    return {"backups": backup_list()}


@app.post("/api/backups/create")
def make_backup(_=Depends(require_auth)):
    if not os.path.exists(process.jar_path()) and not os.listdir(
            state.SERVER_DIR):
        raise HTTPException(400, "the server folder is empty")
    tid = tasks.start("Backup", lambda p: create_backup(p, flush=True))
    return {"task": tid}


@app.post("/api/backups/restore")
def do_restore(body: dict = Body(...), _=Depends(require_auth)):
    name = str(body.get("name", ""))
    if "/" in name or ".." in name or not name:
        raise HTTPException(400, "bad backup name")
    tid = tasks.start(f"Restore {name}", lambda p: restore_backup(p, name))
    return {"task": tid}


@app.delete("/api/backups/{name}")
def drop_backup(name: str, _=Depends(require_auth)):
    return delete_backup(name)


# --------------------------------------------------------------- control --
@app.post("/api/control")
def control(body: dict = Body(...), _=Depends(require_auth)):
    action = str(body.get("action", ""))
    if action == "start":
        process.start()
        return {"ok": True, "running": True}
    if action == "stop":

        def fn(p):
            process.stop()
        tasks.start("Stop server", fn)
        return {"ok": True}
    if action == "restart":

        def fn(p):
            process.stop()
            time.sleep(2)
            process.start()
        tasks.start("Restart server", fn)
        return {"ok": True}
    if action == "accept-eula":
        process.accept_eula()
        return {"ok": True}
    raise HTTPException(400, "unknown action")


# -------------------------------------------------------------- settings --
@app.get("/api/settings")
def get_settings(_=Depends(require_auth)):
    return state.get_settings()


@app.put("/api/settings")
def put_settings(body: dict = Body(...), _=Depends(require_auth)):
    return state.set_settings(body)


# ----------------------------------------------------------------- tasks --
@app.get("/api/tasks")
def all_tasks(_=Depends(require_auth)):
    return {"tasks": tasks.all()}


@app.get("/api/tasks/{tid}")
def one_task(tid: str, _=Depends(require_auth)):
    for t in tasks.all():
        if t["id"] == tid:
            return t
    raise HTTPException(404, "task not found")


# ---------------------------------------------------------------- static --
@app.get("/api/ping")
def ping():
    return {"ok": True, "app": "MineDeck"}


app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True),
          name="static")


# ------------------------------------------------------------- startup ----
@app.on_event("startup")
def startup() -> None:
    os.makedirs(state.SERVER_DIR, exist_ok=True)
    os.makedirs(state.BACKUPS_DIR, exist_ok=True)
    os.makedirs(state.TRASH_DIR, exist_ok=True)
    tailer.seed_from_file()
    threading.Thread(target=tailer.follow_forever, daemon=True,
                     name="log-tailer").start()
    threading.Thread(target=_scheduler_async_start, daemon=True,
                     name="scheduler").start()


def _scheduler_async_start() -> None:
    from .manager import scheduler_loop
    scheduler_loop()
