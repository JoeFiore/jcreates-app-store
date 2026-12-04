"""MineDeck server manager: process control, log tailing, tasks,
backups, recycle bin, import, and the daily scheduler."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile
from collections import deque
from datetime import datetime

import psutil

from . import state
from .rcon import Rcon, RconError

JAR_FILE = os.environ.get("JAR_FILE", "server.jar")
JAVA_ARGS = os.environ.get("JAVA_ARGS", "-Xmx6G -Xms1G").split()
RCON_HOST = "127.0.0.1"
RCON_PORT = 25575

_CHAT_RE = re.compile(r"<[^<>\n]{1,32}>")

# Lines that mean a REAL server crash. Everyday ERROR/Exception log
# lines stay red in the log pane but never set the crash banner.
_CRASH_RE = re.compile(
    r"Failed to start the minecraft server"
    r"|Encountered an unexpected exception"
    r"|Fatal errors were encountered"
    r"|crash report saved"
    r"|Uncaught exception in server thread",
    re.IGNORECASE)


def classify(line: str) -> str:
    if "WARN" in line:
        return "warn"
    if "ERROR" in line or "Exception" in line:
        return "error"
    if "joined the game" in line or "left the game" in line:
        return "join"
    if _CHAT_RE.search(line):
        return "chat"
    if "Starting minecraft server version" in line or "Done (" in line:
        return "banner"
    return "info"


def load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def rcon_cmd(cmd: str, timeout: float = 5.0) -> str:
    r = Rcon(RCON_HOST, RCON_PORT, state.get_rcon_password(), timeout=timeout)
    return r.command(cmd)


def run_rcon_safe(cmd: str) -> str:
    try:
        return rcon_cmd(cmd)
    except Exception as e:  # noqa: BLE001 - surface anything to the UI
        return f"RCON error: {e}"


# ---------------------------------------------------------------- tasks --
class Tasks:
    """Long operations with progress, polled by the frontend."""

    def __init__(self):
        self._t: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._n = 0

    def start(self, name: str, fn) -> str:
        with self._lock:
            self._n += 1
            tid = f"task-{self._n}-{int(time.time())}"
            self._t[tid] = {"id": tid, "name": name, "progress": 0,
                            "status": "running", "message": "",
                            "started": state.time_now()}

        def run():
            t = self._t[tid]
            try:
                fn(lambda pct, msg="": self.update(tid, pct, msg))
                self.update(tid, 100)
                t["status"] = "done"
                t["finished"] = state.time_now()
            except Exception as e:  # noqa: BLE001
                t["status"] = "error"
                t["message"] = str(e)
                t["finished"] = state.time_now()

        threading.Thread(target=run, daemon=True).start()
        return tid

    def update(self, tid: str, pct: int, msg: str = "") -> None:
        t = self._t.get(tid)
        if not t:
            return
        t["progress"] = max(t.get("progress", 0), min(int(pct), 100))
        if msg:
            t["message"] = msg

    def all(self) -> list[dict]:
        return list(self._t.values())[-25:]


# ---------------------------------------------------------------- tailer --
class LogTailer:
    """Seeds history from logs/latest.log, then follows it live."""

    def __init__(self):
        self.history: deque = deque(maxlen=2500)
        self.clients: list[asyncio.Queue] = []
        self.loop: asyncio.AbstractEventLoop | None = None
        self.pos = 0
        self.crashed = False
        self.crash_detail = ""

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def seed_from_file(self) -> None:
        path = os.path.join(state.SERVER_DIR, "logs", "latest.log")
        if not os.path.exists(path):
            self.broadcast({"line": "no latest.log yet - the log pane fills "
                                    "in when the server first starts",
                            "cls": "info", "ts": ""})
            return
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
            size = os.path.getsize(path)
        except OSError:
            return
        for ln in lines[-2000:]:
            self.history.append({"line": ln, "cls": classify(ln), "ts": ""})
        self.pos = size

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=3000)
        self.clients.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self.clients:
            self.clients.remove(q)

    def broadcast(self, entry: dict) -> None:
        self.history.append(entry)
        if self.loop is None:
            return
        for q in list(self.clients):
            try:
                self.loop.call_soon_threadsafe(self._put, q, entry)
            except RuntimeError:
                pass

    @staticmethod
    def _put(q: asyncio.Queue, entry: dict) -> None:
        try:
            q.put_nowait(entry)
        except asyncio.QueueFull:
            pass

    def mark_crash(self, detail: str) -> None:
        if not self.crashed:
            self.crashed = True
            self.crash_detail = detail[:400]
            state.note_event("crash", detail)

    def note_version(self, line: str) -> None:
        m = re.search(r"Starting minecraft server version (.+)$", line)
        if m:
            state.merge_state({"version": m.group(1).strip()})

    def follow_forever(self) -> None:
        while True:
            path = os.path.join(state.SERVER_DIR, "logs", "latest.log")
            try:
                if os.path.exists(path):
                    size = os.path.getsize(path)
                    if size < self.pos:
                        self.pos = 0
                        self.broadcast({"line": "- log restarted -",
                                        "cls": "banner", "ts": ""})
                    if size > self.pos:
                        with open(path, "r", encoding="utf-8",
                                  errors="replace") as f:
                            f.seek(self.pos)
                            new = f.read()
                            self.pos = f.tell()
                        for ln in new.splitlines():
                            cls = classify(ln)
                            if _CRASH_RE.search(ln):
                                self.mark_crash(ln)
                            if "Done (" in ln:
                                # server finished booting clean: any stale
                                # crash flag from a previous run clears here
                                self.crashed = False
                                self.crash_detail = ""
                            if "Starting minecraft server version" in ln:
                                self.note_version(ln)
                            self.broadcast({"line": ln, "cls": cls,
                                            "ts": ""})
            except OSError:
                pass
            time.sleep(0.5)


# ------------------------------------------------------------- process ---
class ServerProcess:
    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.started_at: float | None = None
        self._lock = threading.Lock()
        self._stopping = False

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def jar_path(self) -> str:
        return os.path.join(state.SERVER_DIR, JAR_FILE)

    def eula_state(self) -> str:
        p = os.path.join(state.SERVER_DIR, "eula.txt")
        if not os.path.exists(p):
            return "missing"
        try:
            txt = open(p, encoding="utf-8", errors="replace").read().lower()
        except OSError:
            return "missing"
        return "ok" if "eula=true" in txt else "false"

    def accept_eula(self) -> None:
        p = os.path.join(state.SERVER_DIR, "eula.txt")
        lines = []
        if os.path.exists(p):
            with open(p, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        out, found = [], False
        for ln in lines:
            if ln.lower().replace(" ", "").startswith("eula="):
                out.append("eula=true")
                found = True
            else:
                out.append(ln)
        if not found:
            out.append("eula=true")
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")

    def ensure_rcon(self) -> None:
        p = os.path.join(state.SERVER_DIR, "server.properties")
        if not os.path.exists(p):
            return
        pw = state.get_rcon_password()
        want = {"enable-rcon": "true", "rcon.port": str(RCON_PORT),
                "rcon.password": pw, "broadcast-rcon-to-ops": "false"}
        with open(p, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        seen: set[str] = set()
        out: list[str] = []
        for ln in lines:
            key = ln.split("=", 1)[0] if "=" in ln else None
            if key in want:
                if key not in seen:
                    out.append(f"{key}={want[key]}")
                    seen.add(key)
            else:
                out.append(ln)
        for k, v in want.items():
            if k not in seen:
                out.append(f"{k}={v}")
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")

    def _watch_exit(self) -> None:
        proc = self.proc
        if proc is None:
            return
        code = proc.wait()
        if self._stopping:
            self._stopping = False
            return
        tailer.broadcast({"line": f"server process exited unexpectedly "
                                  f"(exit code {code}) - check Logs",
                          "cls": "error", "ts": state.time_now()})
        self.mark_crash(f"process exited with code {code}")
        state.note_event("stop", f"server exited with code {code}")

    def mark_crash(self, detail: str) -> None:
        tailer.mark_crash(detail)

    def start(self) -> None:
        with self._lock:
            if self.is_running():
                return
            if self.eula_state() != "ok":
                raise RuntimeError("the Minecraft EULA has not been "
                                   "accepted yet")
            if not os.path.exists(self.jar_path()):
                raise RuntimeError("no server.jar in the server folder - "
                                   "import a server first")
            self.ensure_rcon()
            self._stopping = False
            out = open(os.path.join(state.DATA_ROOT, "last-start-stdout.log"),
                       "w")
            self.proc = subprocess.Popen(
                ["java", *JAVA_ARGS, "-jar", JAR_FILE, "nogui"],
                cwd=state.SERVER_DIR, stdout=out, stderr=subprocess.STDOUT)
            self.started_at = time.time()
            threading.Thread(target=self._watch_exit, daemon=True).start()
            state.note_event("start", "server started")

    def stop(self, timeout: int = 45) -> None:
        with self._lock:
            if not self.is_running():
                return
            self._stopping = True
            proc = self.proc
            try:
                rcon_cmd("stop", timeout=8)
            except Exception:  # noqa: BLE001
                pass
        if proc is not None:
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
        state.note_event("stop", "server stopped")

    def stats(self) -> dict | None:
        if not self.is_running():
            return None
        try:
            p = psutil.Process(self.proc.pid)  # type: ignore[union-attr]
            mem = p.memory_info().rss
            cpu = p.cpu_percent(interval=None)
        except psutil.Error:
            mem, cpu = 0, 0.0
        return {"pid": self.proc.pid,
                "uptime": int(time.time() - self.started_at)
                if self.started_at else 0,
                "mem_mb": round(mem / 1048576), "cpu_pct": round(cpu, 1)}


# ---------------------------------------------------------------- trash --
def move_to_trash(src: str, kind: str = "delete") -> dict:
    os.makedirs(state.TRASH_DIR, exist_ok=True)
    name = os.path.basename(src.rstrip("/\\")) or "item"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest = os.path.join(state.TRASH_DIR, f"{stamp}-{name}")
    size = dir_size(src) if os.path.isdir(src) else os.path.getsize(src)
    shutil.move(src, dest)
    meta_path = os.path.join(state.TRASH_DIR, "trash.json")
    meta = load_json(meta_path, [])
    entry = {"id": os.path.basename(dest), "name": name, "kind": kind,
             "origin": src, "size": size, "moved_at": state.time_now()}
    meta.append(entry)
    save_json(meta_path, meta)
    return entry


def trash_list() -> list[dict]:
    return load_json(os.path.join(state.TRASH_DIR, "trash.json"), [])


def trash_entry(entry_id: str) -> tuple[dict, str] | None:
    for e in trash_list():
        if e["id"] == entry_id:
            return e, os.path.join(state.TRASH_DIR, entry_id)
    return None


def trash_restore(entry_id: str) -> dict:
    found = trash_entry(entry_id)
    if not found:
        raise RuntimeError("recycle-bin item not found")
    entry, path = found
    origin = entry["origin"]
    os.makedirs(os.path.dirname(origin), exist_ok=True)
    if os.path.exists(origin):
        raise RuntimeError("something already sits at the original spot")
    shutil.move(path, origin)
    meta_path = os.path.join(state.TRASH_DIR, "trash.json")
    meta = [e for e in trash_list() if e["id"] != entry_id]
    save_json(meta_path, meta)
    return entry


def trash_delete(entry_id: str) -> None:
    found = trash_entry(entry_id)
    if not found:
        raise RuntimeError("recycle-bin item not found")
    _entry, path = found
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            os.remove(path)
        except OSError:
            pass
    meta_path = os.path.join(state.TRASH_DIR, "trash.json")
    meta = [e for e in trash_list() if e["id"] != entry_id]
    save_json(meta_path, meta)


def purge_old_trash(days: int) -> int:
    cutoff = time.time() - days * 86400
    removed = 0
    for e in list(trash_list()):
        try:
            moved = datetime.fromisoformat(e["moved_at"]).timestamp()
        except (ValueError, KeyError, TypeError):
            continue
        if moved < cutoff:
            trash_delete(e["id"])
            removed += 1
    return removed


# -------------------------------------------------------------- backups --
def backup_list() -> list[dict]:
    os.makedirs(state.BACKUPS_DIR, exist_ok=True)
    out = []
    for fn in sorted(os.listdir(state.BACKUPS_DIR)):
        if not fn.endswith(".zip"):
            continue
        p = os.path.join(state.BACKUPS_DIR, fn)
        out.append({"name": fn, "size": os.path.getsize(p),
                    "created": datetime.fromtimestamp(
                        os.path.getmtime(p)).isoformat(timespec="seconds")})
    return list(reversed(out))


def create_backup(progress, flush: bool = True) -> dict:
    if flush and process.is_running():
        try:
            rcon_cmd("save-all flush", timeout=20)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.5)
    os.makedirs(state.BACKUPS_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(state.BACKUPS_DIR, f"backup-{stamp}.zip")
    total = max(dir_size(state.SERVER_DIR), 1)
    done = 0
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, files in os.walk(state.SERVER_DIR):
            dirs[:] = [d for d in dirs if d.lower() != "logs"]
            for fn in files:
                fp = os.path.join(root, fn)
                z.write(fp, os.path.relpath(fp, state.SERVER_DIR))
                done += os.path.getsize(fp)
                progress(min(99, done * 100 // total), f"zipping {fn}")
    return backup_list()[0] if backup_list() else {
        "name": os.path.basename(dest), "size": os.path.getsize(dest)}


def restore_backup(progress, name: str) -> None:
    src = os.path.join(state.BACKUPS_DIR, name)
    if not os.path.exists(src):
        raise RuntimeError("backup not found")
    if process.is_running():
        process.stop()
    progress(5, "moving current files to the recycle bin")
    for item in os.listdir(state.SERVER_DIR):
        move_to_trash(os.path.join(state.SERVER_DIR, item),
                      kind="pre-restore")
    progress(20, "unpacking backup")
    with zipfile.ZipFile(src) as z:
        infos = [zi for zi in z.infolist()
                 if not _unsafe_zip_name(zi.filename)]
        total = max(len(infos), 1)
        for i, zi in enumerate(infos):
            z.extract(zi, state.SERVER_DIR)
            if i % 50 == 0:
                progress(20 + 70 * i // total, zi.filename)
    process.ensure_rcon()
    tailer.broadcast({"line": f"backup {name} restored; restart the server "
                              f"to load it", "cls": "banner", "ts": ""})


def delete_backup(name: str) -> dict:
    p = os.path.join(state.BACKUPS_DIR, name)
    if not os.path.exists(p) or os.path.dirname(p) != state.BACKUPS_DIR:
        raise RuntimeError("backup not found")
    return move_to_trash(p, kind="backup")


def prune_backups(keep: int) -> list[str]:
    entries = backup_list()
    pruned = []
    for e in entries[keep:]:
        try:
            os.remove(os.path.join(state.BACKUPS_DIR, e["name"]))
            pruned.append(e["name"])
        except OSError:
            pass
    for name in pruned:
        tailer.broadcast({"line": f"old backup pruned: {name}",
                          "cls": "info", "ts": ""})
    return pruned


def _unsafe_zip_name(name: str) -> bool:
    return name.startswith("/") or ".." in name.replace("\\", "/").split("/")


# ---------------------------------------------------------------- import --
def import_zip(progress, zip_path: str) -> dict:
    if not zipfile.is_zipfile(zip_path):
        raise RuntimeError("that file is not a zip archive")
    progress(3, "moving current server files to the recycle bin")
    for item in os.listdir(state.SERVER_DIR):
        move_to_trash(os.path.join(state.SERVER_DIR, item),
                      kind="pre-import")
    progress(10, "unpacking")
    with zipfile.ZipFile(zip_path) as z:
        infos = [zi for zi in z.infolist()
                 if not zi.filename.endswith("/")
                 and not _unsafe_zip_name(zi.filename)]
        total = max(sum(i.file_size for i in infos), 1)
        done = 0
        staging = zip_path + ".unpacked"
        shutil.rmtree(staging, ignore_errors=True)
        os.makedirs(staging, exist_ok=True)
        for i, zi in enumerate(infos):
            z.extract(zi, staging)
            done += zi.file_size
            if i % 25 == 0:
                progress(10 + 80 * done // total, zi.filename)
    top = os.listdir(staging)
    if len(top) == 1 and os.path.isdir(os.path.join(staging, top[0])):
        src_dir = os.path.join(staging, top[0])
    else:
        src_dir = staging
    for item in os.listdir(src_dir):
        shutil.move(os.path.join(src_dir, item),
                    os.path.join(state.SERVER_DIR, item))
    shutil.rmtree(staging, ignore_errors=True)
    try:
        os.remove(zip_path)
    except OSError:
        pass
    process.ensure_rcon()
    state.note_event("import", f"server imported from {os.path.basename(zip_path)}")
    return {"needs_eula": process.eula_state() != "ok",
            "jar_found": os.path.exists(process.jar_path())}


# ------------------------------------------------------------- scheduler --
def scheduler_loop() -> None:
    while True:
        try:
            s = state.get_settings()
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            st = state.load_state()
            jar = os.path.exists(process.jar_path())
            if (s["backup_enabled"] and jar
                    and now.hour == int(s["backup_hour"])
                    and st.get("last_auto_backup") != today
                    and now.minute < 5):
                state.merge_state({"last_auto_backup": today})
                tailer.broadcast({"line": "daily backup starting",
                                  "cls": "banner", "ts": ""})
                tasks.start("Daily backup",
                            lambda p: create_backup(p, flush=True))
            purge_old_trash(int(s["trash_days"]))
            if jar:
                prune_backups(int(s["retention_days"]))
        except Exception:  # noqa: BLE001
            pass
        time.sleep(60)


process = ServerProcess()
tailer = LogTailer()
tasks = Tasks()
