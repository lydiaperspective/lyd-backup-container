from __future__ import annotations

import fnmatch
import json
import os
import re
import tarfile
import tempfile
import secrets
import shlex
import sqlite3
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

APP_NAME = os.getenv("APP_NAME", "Lyd Backup Container")
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "lyd-backup.sqlite3"
RCLONE_CONFIG = DATA_DIR / "rclone" / "rclone.conf"
LOG_DIR = DATA_DIR / "logs"
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
APP_PASSWORD = os.getenv("APP_PASSWORD", "")
SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_urlsafe(48)
PODMAN_HOST = os.getenv("PODMAN_HOST", "unix:///run/podman/podman.sock")
TZ_NAME = os.getenv("TZ", "UTC")
LOCAL_TZ = ZoneInfo(TZ_NAME)

DATA_DIR.mkdir(parents=True, exist_ok=True)
RCLONE_CONFIG.parent.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title=APP_NAME)
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, https_only=False, same_site="lax")
templates = Jinja2Templates(directory="app/templates")
app.mount("/static", StaticFiles(directory="app/static"), name="static")
scheduler = BackgroundScheduler(timezone=LOCAL_TZ)
scheduler.start()

RUN_LOCKS: dict[int, threading.Lock] = {}
RUN_LOCKS_GUARD = threading.Lock()
ACTIVE: dict[int, dict[str, Any]] = {}
ACTIVE_GUARD = threading.Lock()


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS tasks (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT NOT NULL,
          source TEXT NOT NULL,
          destination TEXT NOT NULL,
          excludes TEXT NOT NULL DEFAULT '',
          schedule_type TEXT NOT NULL DEFAULT 'daily',
          schedule_time TEXT NOT NULL DEFAULT '02:00',
          schedule_day TEXT NOT NULL DEFAULT '0',
          cron_expr TEXT NOT NULL DEFAULT '',
          enabled INTEGER NOT NULL DEFAULT 1,
          podman_targets TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS runs (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          task_id INTEGER,
          task_name TEXT NOT NULL,
          started_at TEXT NOT NULL,
          finished_at TEXT,
          duration_seconds REAL,
          status TEXT NOT NULL,
          progress REAL NOT NULL DEFAULT 0,
          transferred TEXT NOT NULL DEFAULT '',
          total TEXT NOT NULL DEFAULT '',
          backup_size TEXT NOT NULL DEFAULT '',
          failed_files TEXT NOT NULL DEFAULT '',
          log_path TEXT NOT NULL DEFAULT '',
          error TEXT NOT NULL DEFAULT '',
          FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE SET NULL
        );
        CREATE TABLE IF NOT EXISTS connections (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT NOT NULL UNIQUE,
          remote_type TEXT NOT NULL,
          remote_path TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        """)
        task_columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "backup_mode" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN backup_mode TEXT NOT NULL DEFAULT 'copy'")
        if "compress" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN compress INTEGER NOT NULL DEFAULT 0")
    sync_schedules()


def now_iso() -> str:
    return datetime.now(LOCAL_TZ).isoformat(timespec="seconds")


def current_user(request: Request) -> bool:
    return request.session.get("user") == ADMIN_USER


def require_auth(request: Request) -> None:
    if not current_user(request):
        raise HTTPException(status_code=401, detail="Authentication required")


def schedule_for_task(task: sqlite3.Row) -> None:
    job_id = f"task-{task['id']}"
    try:
        scheduler.remove_job(job_id)
    except Exception:
        pass
    if not task["enabled"]:
        return
    try:
        kind = task["schedule_type"]
        hour, minute = [int(x) for x in task["schedule_time"].split(":")]
        if kind == "hourly":
            trigger = CronTrigger(minute=minute, timezone=LOCAL_TZ)
        elif kind == "daily":
            trigger = CronTrigger(hour=hour, minute=minute, timezone=LOCAL_TZ)
        elif kind == "weekly":
            trigger = CronTrigger(day_of_week=task["schedule_day"], hour=hour, minute=minute, timezone=LOCAL_TZ)
        elif kind == "monthly":
            trigger = CronTrigger(day=task["schedule_day"], hour=hour, minute=minute, timezone=LOCAL_TZ)
        elif kind == "cron":
            fields = task["cron_expr"].split()
            if len(fields) != 5:
                return
            trigger = CronTrigger.from_crontab(task["cron_expr"], timezone=LOCAL_TZ)
        else:
            return
        scheduler.add_job(run_task, trigger, id=job_id, args=[task["id"]], replace_existing=True, max_instances=1, coalesce=True)
    except Exception:
        # Invalid schedules remain visible/editable but are not scheduled.
        return


def sync_schedules() -> None:
    with db() as conn:
        rows = conn.execute("SELECT * FROM tasks").fetchall()
    for row in rows:
        schedule_for_task(row)


def run_command(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["RCLONE_CONFIG"] = str(RCLONE_CONFIG)
    if args and args[0] == "podman" and PODMAN_HOST:
        env["CONTAINER_HOST"] = PODMAN_HOST
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env, check=False)


def podman_target_command(target: str, action: str) -> list[str]:
    # Prefixes distinguish a Compose project from a pod or individual container.
    if target.startswith("compose:"):
        project = target.split(":", 1)[1].strip()
        if not project:
            raise RuntimeError("Empty Podman Compose project name.")
        return ["podman", "compose", "-p", project, action]
    if target.startswith("pod:"):
        pod = target.split(":", 1)[1].strip()
        if not pod:
            raise RuntimeError("Empty Podman pod name.")
        return ["podman", "pod", action, pod]
    return ["podman", action, "--time", "30", target] if action == "stop" else ["podman", action, target]


def parse_progress(line: str) -> tuple[float | None, str, str]:
    match = re.search(r"Transferred:\s*([^/]+?)\s*/\s*([^,]+?),\s*([\d.]+)%", line)
    if match:
        try:
            return float(match.group(3)), match.group(1).strip(), match.group(2).strip()
        except ValueError:
            pass
    return None, "", ""


def update_run(run_id: int, **values: Any) -> None:
    if not values:
        return
    columns = ", ".join(f"{key}=?" for key in values)
    with db() as conn:
        conn.execute(f"UPDATE runs SET {columns} WHERE id=?", (*values.values(), run_id))


def run_task(task_id: int) -> None:
    with RUN_LOCKS_GUARD:
        lock = RUN_LOCKS.setdefault(task_id, threading.Lock())
    if not lock.acquire(blocking=False):
        return
    try:
        with db() as conn:
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task:
            return
        started = datetime.now(LOCAL_TZ)
        log_path = LOG_DIR / f"run-{uuid.uuid4().hex}.log"
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO runs(task_id,task_name,started_at,status,log_path) VALUES(?,?,?,?,?)",
                (task_id, task["name"], started.isoformat(timespec="seconds"), "running", str(log_path))
            )
            run_id = cur.lastrowid
        with ACTIVE_GUARD:
            ACTIVE[task_id] = {"run_id": run_id, "progress": 0, "started_at": started.isoformat(), "line": "Preparing backup"}
        targets = [x.strip() for x in task["podman_targets"].split(",") if x.strip()]
        stopped: list[str] = []
        output_lines: list[str] = []
        failed_files: list[str] = []
        final_status = "success"
        error = ""
        transferred = total = ""
        try:
            for target in targets:
                command = podman_target_command(target, "stop")
                result = run_command(command, timeout=300)
                output_lines.append(f"$ {shlex.join(command)}\n{result.stdout}{result.stderr}")
                if result.returncode != 0:
                    raise RuntimeError(f"Could not stop Podman target '{target}': {result.stderr.strip()}")
                stopped.append(target)

            source = task["source"].strip()
            destination = task["destination"].strip()
            if not source or not destination:
                raise RuntimeError("Source and destination are required.")
            if not destination.startswith("/") and ":" not in destination.split("/")[0]:
                raise RuntimeError("Destination must be an absolute container path or an rclone remote such as remote:path.")
            if not Path(source).exists():
                raise RuntimeError(f"Source path does not exist inside the container: {source}")

            backup_mode = task["backup_mode"] if "backup_mode" in task.keys() else "copy"
            if backup_mode == "versioned":
                version_stamp = datetime.now(LOCAL_TZ).strftime("%Y%m%d-%H%M%S-%f")
                destination = destination.rstrip("/") + f"/versions/{version_stamp}"
            excludes = [x.strip() for x in task["excludes"].split(",") if x.strip()]
            compress = bool(task["compress"]) if "compress" in task.keys() else False
            upload_source = source
            upload_destination = destination
            temp_context = tempfile.TemporaryDirectory(prefix="lyd-backup-", dir=str(DATA_DIR)) if compress else None
            try:
                if compress:
                    source_path = Path(source)
                    archive_path = Path(temp_context.name) / f"{source_path.name or 'backup'}.tar.gz"
                    with ACTIVE_GUARD:
                        ACTIVE[task_id].update(progress=0, line="Creating compressed archive")
                    def archive_filter(member: tarfile.TarInfo):
                        relative = member.name
                        if any(fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(Path(relative).name, pattern) for pattern in excludes):
                            return None
                        return member
                    with tarfile.open(archive_path, "w:gz") as archive:
                        archive.add(source, arcname=source_path.name or "backup", filter=archive_filter)
                    upload_source = str(archive_path)
                    upload_destination = destination.rstrip("/") + "/" + archive_path.name
                    cmd = ["rclone", "copyto", upload_source, upload_destination, "--stats", "1s", "--stats-one-line", "--log-level", "INFO", "--config", str(RCLONE_CONFIG)]
                else:
                    cmd = ["rclone", "copy", upload_source, upload_destination, "--stats", "1s", "--stats-one-line", "--log-level", "INFO", "--config", str(RCLONE_CONFIG), "--create-empty-src-dirs"]
                    for pattern in excludes:
                        cmd.extend(["--exclude", pattern])
                output_lines.append("$ " + shlex.join(cmd))
                with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, env={**os.environ, "RCLONE_CONFIG": str(RCLONE_CONFIG)}) as proc:
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        clean = line.rstrip()
                        output_lines.append(clean)
                        pct, done, all_bytes = parse_progress(clean)
                        if done:
                            transferred, total = done, all_bytes
                        if pct is not None or done:
                            update_run(run_id, progress=pct if pct is not None else get_run_progress(run_id), transferred=transferred, total=total)
                        with ACTIVE_GUARD:
                            if task_id in ACTIVE:
                                ACTIVE[task_id].update(
                                    progress=pct if pct is not None else ACTIVE[task_id].get("progress", 0),
                                    transferred=transferred, total=total, line=clean
                                )
                        if "ERROR" in clean.upper() or "FAILED" in clean.upper():
                            failed_files.append(clean[-500:])
                    code = proc.wait()
                if code != 0:
                    final_status = "failed"
                    error = f"rclone exited with code {code}"
                else:
                    update_run(run_id, progress=100)
            finally:
                if temp_context:
                    temp_context.cleanup()
        except Exception as exc:
            final_status = "failed"
            error = str(exc)
            output_lines.append("ERROR: " + error)
        finally:
            for target in reversed(stopped):
                try:
                    command = podman_target_command(target, "start")
                    result = run_command(command, timeout=300)
                    output_lines.append(f"$ {shlex.join(command)}\n{result.stdout}{result.stderr}")
                    if result.returncode != 0:
                        final_status = "failed"
                        error = (error + "; " if error else "") + f"Could not restart '{target}': {result.stderr.strip()}"
                except Exception as exc:
                    final_status = "failed"
                    error = (error + "; " if error else "") + f"Could not restart '{target}': {exc}"
            log_path.write_text("\n".join(output_lines) + "\n", encoding="utf-8")
            finished = datetime.now(LOCAL_TZ)
            duration = (finished - started).total_seconds()
            size = transferred or ""
            update_run(
                run_id, finished_at=finished.isoformat(timespec="seconds"),
                duration_seconds=duration, status=final_status,
                progress=100 if final_status == "success" else get_run_progress(run_id),
                transferred=transferred, total=total, backup_size=size,
                failed_files="\n".join(failed_files), error=error
            )
            with ACTIVE_GUARD:
                ACTIVE.pop(task_id, None)
    finally:
        lock.release()


def get_run_progress(run_id: int) -> float:
    with db() as conn:
        row = conn.execute("SELECT progress FROM runs WHERE id=?", (run_id,)).fetchone()
    return float(row["progress"]) if row else 0


@app.on_event("startup")
def startup() -> None:
    init_db()


@app.on_event("shutdown")
def shutdown() -> None:
    scheduler.shutdown(wait=False)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse("login.html", {"request": request, "app_name": APP_NAME, "error": ""})


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    if not APP_PASSWORD:
        return templates.TemplateResponse("login.html", {"request": request, "app_name": APP_NAME, "error": "Set APP_PASSWORD in the environment before signing in."}, status_code=503)
    if username == ADMIN_USER and password == APP_PASSWORD:
        request.session["user"] = ADMIN_USER
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse("login.html", {"request": request, "app_name": APP_NAME, "error": "Incorrect username or password."}, status_code=401)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    if not current_user(request):
        return RedirectResponse("/login", status_code=303)
    with db() as conn:
        tasks = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
        runs = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 30").fetchall()
        connections = conn.execute("SELECT * FROM connections ORDER BY name").fetchall()
    with ACTIVE_GUARD:
        active = {str(k): dict(v) for k, v in ACTIVE.items()}
    return templates.TemplateResponse("index.html", {
        "request": request, "app_name": APP_NAME, "tasks": tasks, "runs": runs,
        "connections": connections, "active": active, "tz": TZ_NAME
    })


@app.post("/tasks")
def create_task(
    request: Request, name: str = Form(...), source: str = Form(...), destination: str = Form(...),
    backup_mode: str = Form("copy"), compress: str = Form(""), excludes: str = Form(""), schedule_type: str = Form("daily"), schedule_time: str = Form("02:00"),
    schedule_day: str = Form("0"), cron_expr: str = Form(""), podman_targets: str = Form("")
):
    require_auth(request)
    if schedule_type not in {"hourly", "daily", "weekly", "monthly", "cron"}:
        raise HTTPException(400, "Invalid schedule type")
    if backup_mode not in {"copy", "versioned"}:
        raise HTTPException(400, "Invalid backup mode")
    compress_enabled = compress.lower() in {"1", "true", "on", "yes"}
    with db() as conn:
        cur = conn.execute("""INSERT INTO tasks(name,source,destination,backup_mode,compress,excludes,schedule_type,schedule_time,schedule_day,cron_expr,podman_targets,created_at)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
          (name.strip(), source.strip(), destination.strip(), backup_mode, int(compress_enabled), excludes.strip(), schedule_type, schedule_time, schedule_day, cron_expr.strip(), podman_targets.strip(), now_iso()))
        task_id = cur.lastrowid
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    schedule_for_task(task)
    return RedirectResponse("/", status_code=303)


@app.post("/tasks/{task_id}/run")
def run_now(request: Request, task_id: int):
    require_auth(request)
    threading.Thread(target=run_task, args=(task_id,), daemon=True).start()
    return RedirectResponse("/", status_code=303)


@app.post("/tasks/{task_id}/toggle")
def toggle_task(request: Request, task_id: int):
    require_auth(request)
    with db() as conn:
        conn.execute("UPDATE tasks SET enabled=CASE enabled WHEN 1 THEN 0 ELSE 1 END WHERE id=?", (task_id,))
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if task:
        schedule_for_task(task)
    return RedirectResponse("/", status_code=303)


@app.post("/tasks/{task_id}/delete")
def delete_task(request: Request, task_id: int):
    require_auth(request)
    try:
        scheduler.remove_job(f"task-{task_id}")
    except Exception:
        pass
    with db() as conn:
        conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
    return RedirectResponse("/", status_code=303)


@app.post("/connections/rclone")
def add_rclone_connection(
    request: Request, name: str = Form(...), remote_type: str = Form(...),
    remote_path: str = Form(...), config: str = Form("")
):
    require_auth(request)
    name = name.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
        raise HTTPException(400, "Remote name may contain only letters, numbers, underscores and hyphens.")
    if not remote_path.strip():
        remote_path = f"{name}:"
    if config.strip():
        # Append an explicitly supplied rclone INI section; do not accept a mismatched section name.
        section = re.search(r"(?m)^\s*\[([^\]]+)\]\s*$", config)
        if not section or section.group(1) != name:
            raise HTTPException(400, f"rclone config must contain a [{name}] section.")
        with open(RCLONE_CONFIG, "a", encoding="utf-8") as handle:
            handle.write("\n" + config.strip() + "\n")
    with db() as conn:
        conn.execute("INSERT INTO connections(name,remote_type,remote_path,created_at) VALUES(?,?,?,?)",
                     (name, remote_type.strip(), remote_path.strip(), now_iso()))
    try:
        os.chmod(RCLONE_CONFIG, 0o600)
    except OSError:
        pass
    return RedirectResponse("/", status_code=303)


RCLONE_PROVIDER_FIELDS = {
    "drive": {"client_id", "client_secret", "token", "scope"},
    "onedrive": {"client_id", "client_secret", "token", "drive_id", "drive_type"},
    "dropbox": {"client_id", "client_secret", "token"},
    "s3": {"provider", "access_key_id", "secret_access_key", "region", "endpoint"},
    "b2": {"account", "key"},
    "sftp": {"host", "user", "port", "pass", "key_file"},
    "webdav": {"url", "vendor", "user", "pass"},
}
RCLONE_OAUTH_TYPES = {"drive", "onedrive", "dropbox"}


def rclone_call(args: list[str], timeout: int = 45) -> subprocess.CompletedProcess[str]:
    RCLONE_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["rclone", "--config", str(RCLONE_CONFIG), *args],
        capture_output=True, text=True, timeout=timeout, check=False,
        env={**os.environ, "RCLONE_CONFIG": str(RCLONE_CONFIG)}
    )
    try:
        os.chmod(RCLONE_CONFIG, 0o600)
    except OSError:
        pass
    return result


@app.post("/connections/rclone/wizard")
def create_rclone_remote(
    request: Request, name: str = Form(...), remote_type: str = Form(...),
    options: str = Form("{}")
):
    require_auth(request)
    name = name.strip()
    kind = remote_type.strip().lower()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
        raise HTTPException(400, "Remote name may contain only letters, numbers, underscores and hyphens.")
    if kind not in RCLONE_PROVIDER_FIELDS:
        raise HTTPException(400, "Unsupported provider. Choose one of the listed providers.")
    try:
        values = json.loads(options)
    except (TypeError, json.JSONDecodeError):
        raise HTTPException(400, "Invalid provider options.")
    if not isinstance(values, dict) or set(values) - RCLONE_PROVIDER_FIELDS[kind]:
        raise HTTPException(400, "Unsupported provider option.")
    if kind in RCLONE_OAUTH_TYPES and not str(values.get("token", "")).strip():
        raise HTTPException(400, "OAuth token is required. Generate it with rclone authorize on a computer with a browser.")
    required = {
        "s3": ("provider",), "b2": ("account", "key"),
        "sftp": ("host", "user"), "webdav": ("url", "vendor")
    }.get(kind, ())
    missing = [key for key in required if not str(values.get(key, "")).strip()]
    if missing:
        raise HTTPException(400, "Missing required fields: " + ", ".join(missing))
    with db() as conn:
        exists = conn.execute("SELECT 1 FROM connections WHERE name=?", (name,)).fetchone()
    if exists:
        raise HTTPException(409, "A connection with that name already exists.")
    args = ["config", "create", name, kind, "--non-interactive", "--obscure"]
    if kind in RCLONE_OAUTH_TYPES:
        args.append("config_is_local=false")
    for key, value in values.items():
        if value is not None and str(value).strip():
            args.append(f"{key}={str(value).strip()}")
    result = rclone_call(args, timeout=90)
    if result.returncode != 0:
        # Avoid echoing command arguments: they may contain credentials.
        detail = (result.stderr or result.stdout or "rclone could not create this remote").strip()
        raise HTTPException(400, detail[-1200:])
    with db() as conn:
        conn.execute(
            "INSERT INTO connections(name,remote_type,remote_path,created_at) VALUES(?,?,?,?)",
            (name, kind, f"{name}:", now_iso())
        )
    return RedirectResponse("/", status_code=303)


@app.post("/connections/rclone/{name}/test")
def test_rclone_remote(request: Request, name: str):
    require_auth(request)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
        raise HTTPException(400, "Invalid remote name.")
    result = rclone_call(["lsf", f"{name}:", "--max-depth", "1"], timeout=60)
    if result.returncode == 0:
        return JSONResponse({"ok": True, "message": "Connection test succeeded."})
    return JSONResponse({"ok": False, "message": (result.stderr or result.stdout or "Connection test failed.")[-1000:]}, status_code=400)


@app.get("/connections/rclone/{name}/browse")
def browse_rclone_remote(request: Request, name: str, path: str = ""):
    require_auth(request)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
        raise HTTPException(400, "Invalid remote name.")
    if path.startswith("/") or "\\x00" in path or any(part == ".." for part in path.split("/")):
        raise HTTPException(400, "Invalid remote folder path.")
    remote_path = f"{name}:{path.strip('/')}" if path.strip("/") else f"{name}:"
    result = rclone_call(["lsjson", remote_path, "--dirs-only", "--max-depth", "1"], timeout=60)
    if result.returncode != 0:
        return JSONResponse({"ok": False, "message": (result.stderr or result.stdout or "Could not browse remote.")[-1000:]}, status_code=400)
    try:
        entries = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        raise HTTPException(502, "rclone returned an invalid folder listing.")
    folders = [entry.get("Name", "") for entry in entries if entry.get("IsDir") and entry.get("Name")]
    return JSONResponse({"ok": True, "path": path, "folders": folders})


@app.get("/connections/rclone/{name}/suggest")
def suggest_rclone_folders(request: Request, name: str, path: str = "", prefix: str = ""):
    require_auth(request)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
        raise HTTPException(400, "Invalid remote name.")
    if path.startswith("/") or "\x00" in path or any(part == ".." for part in path.split("/")):
        raise HTTPException(400, "Invalid remote folder path.")
    remote_path = f"{name}:{path.strip('/')}" if path.strip("/") else f"{name}:"
    result = rclone_call(["lsjson", remote_path, "--dirs-only", "--max-depth", "1"], timeout=45)
    if result.returncode != 0:
        return JSONResponse({"ok": False, "folders": [], "message": (result.stderr or result.stdout or "Could not list folders.")[-500:]}, status_code=400)
    try:
        entries = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        raise HTTPException(502, "rclone returned an invalid folder listing.")
    folders = sorted(entry.get("Name", "") for entry in entries
                     if entry.get("IsDir") and entry.get("Name", "").lower().startswith(prefix.lower()))
    return JSONResponse({"ok": True, "folders": folders})


@app.post("/connections/path")
def add_path_connection(
    request: Request, name: str = Form(...), remote_type: str = Form(...), remote_path: str = Form(...)
):
    require_auth(request)
    name = name.strip()
    kind = remote_type.strip().lower()
    path = remote_path.strip()
    if kind not in {"local", "nfs", "smb"}:
        raise HTTPException(400, "Connection type must be local, nfs, or smb.")
    if not name or not path.startswith("/"):
        raise HTTPException(400, "Provide a connection name and an absolute path inside the container.")
    if not Path(path).exists():
        raise HTTPException(400, f"Path is not mounted or does not exist inside the container: {path}")
    with db() as conn:
        conn.execute("INSERT INTO connections(name,remote_type,remote_path,created_at) VALUES(?,?,?,?)",
                     (name, kind, path, now_iso()))
    return RedirectResponse("/", status_code=303)


@app.post("/connections/{connection_id}/delete")
def delete_connection(request: Request, connection_id: int):
    require_auth(request)
    with db() as conn:
        row = conn.execute("SELECT name, remote_type FROM connections WHERE id=?", (connection_id,)).fetchone()
        if row:
            if row["remote_type"] in RCLONE_PROVIDER_FIELDS:
                result = rclone_call(["config", "delete", row["name"]], timeout=30)
                if result.returncode != 0:
                    raise HTTPException(400, (result.stderr or "Could not remove rclone remote.")[-1000:])
            conn.execute("DELETE FROM connections WHERE id=?", (connection_id,))
    return RedirectResponse("/", status_code=303)


@app.get("/api/status")
def api_status(request: Request):
    require_auth(request)
    with ACTIVE_GUARD:
        return {"active": ACTIVE}


@app.get("/runs/{run_id}/log")
def run_log(request: Request, run_id: int):
    require_auth(request)
    with db() as conn:
        row = conn.execute("SELECT log_path FROM runs WHERE id=?", (run_id,)).fetchone()
    if not row or not row["log_path"]:
        raise HTTPException(404, "Log not found")
    path = Path(row["log_path"]).resolve()
    if path.parent != LOG_DIR.resolve() or not path.exists():
        raise HTTPException(404, "Log not found")
    return PlainTextResponse(path.read_text(encoding="utf-8", errors="replace"))


@app.get("/health")
def health():
    return {"status": "ok", "app": APP_NAME}
