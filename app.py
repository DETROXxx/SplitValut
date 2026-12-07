import os
import hmac
import json
import time
import uuid
import base64
import secrets
import sqlite3
import hashlib
import zipfile
import threading
import zstandard as zstd
from fastapi import (
    FastAPI,
    UploadFile,
    File,
    Form,
    HTTPException,
    BackgroundTasks,
    Depends,
    Request,
    Response,
)
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from engine import SplitVaultEngine

# --- Configuration ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("SPLITVAULT_DATA_DIR", os.path.join(BASE_DIR, "web_vault_data"))
USERS_DIR = os.path.join(DATA_DIR, "users")
UPLOAD_DIR = os.path.join(DATA_DIR, "temp_uploads")
DOWNLOAD_DIR = os.path.join(DATA_DIR, "temp_downloads")
USERS_DB = os.path.join(DATA_DIR, "users.db")
SECRET_FILE = os.path.join(DATA_DIR, ".server_secret")
DIST_DIR = os.path.join(BASE_DIR, "frontend", "dist")

ALLOW_REGISTRATION = os.environ.get("ALLOW_REGISTRATION", "true").lower() == "true"
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "false").lower() == "true"
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "1024"))  # Default: 1 GB per file
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

SESSION_COOKIE = "sv_session"
SESSION_TTL = 60 * 60 * 24 * 7  # 7 days

for d in (DATA_DIR, USERS_DIR, UPLOAD_DIR, DOWNLOAD_DIR):
    os.makedirs(d, exist_ok=True)


def _get_server_secret() -> bytes:
    env_secret = os.environ.get("SPLITVAULT_SECRET_KEY")
    if env_secret:
        return env_secret.encode("utf-8")
    if os.path.exists(SECRET_FILE):
        with open(SECRET_FILE, "rb") as f:
            return f.read()
    secret = secrets.token_bytes(32)
    with open(SECRET_FILE, "wb") as f:
        f.write(secret)
    return secret


SERVER_SECRET = _get_server_secret()

with sqlite3.connect(USERS_DB) as conn:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users ("
        "id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, "
        "password_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at REAL NOT NULL)"
    )

app = FastAPI(title="SplitVault Server")
registry_lock = threading.Lock()
user_engines: dict[str, tuple[SplitVaultEngine, threading.Lock]] = {}
upload_sessions: dict[str, dict] = {}  # upload_id -> {"path": str, "version": str, "user_id": str}
temp_registry: dict[str, tuple[str, str, str]] = {}  # token -> (path, filename, user_id)


# --- Auth Helpers ---
class AuthPayload(BaseModel):
    username: str
    password: str


def _hash_password(password: str, salt_hex: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 200_000)
    return dk.hex()


def _create_session_token(user_id: str, username: str) -> str:
    exp = int(time.time()) + SESSION_TTL
    payload = base64.urlsafe_b64encode(
        json.dumps({"uid": user_id, "u": username, "exp": exp}).encode()
    ).decode()
    sig = hmac.new(SERVER_SECRET, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_session_token(token: str) -> dict | None:
    try:
        payload, sig = token.split(".", 1)
        expected = hmac.new(SERVER_SECRET, payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload.encode()).decode())
        if data.get("exp", 0) < time.time():
            return None
        return data
    except Exception:
        return None


def get_current_user(request: Request) -> dict:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated.")
    data = _verify_session_token(token)
    if not data:
        raise HTTPException(status_code=401, detail="Session expired or invalid.")
    return {"id": data["uid"], "username": data["u"]}


def _get_user_engine(user_id: str) -> tuple[SplitVaultEngine, threading.Lock, str]:
    with registry_lock:
        user_vault_dir = os.path.join(USERS_DIR, user_id)
        if user_id not in user_engines:
            user_engines[user_id] = (SplitVaultEngine(vault_dir=user_vault_dir), threading.Lock())
        eng, lock = user_engines[user_id]
        return eng, lock, os.path.join(user_vault_dir, "web_meta.json")


def _safe_remove(path: str):
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _load_meta(meta_path: str) -> dict:
    if os.path.exists(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def _save_meta(meta_path: str, meta: dict):
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)


# --- Auth Endpoints ---
@app.post("/api/auth/register")
async def register(payload: AuthPayload, response: Response):
    if not ALLOW_REGISTRATION:
        raise HTTPException(status_code=403, detail="Registration is disabled on this server.")
    username = payload.username.strip().lower()
    if len(username) < 3 or len(payload.password) < 6:
        raise HTTPException(status_code=400, detail="Username must be 3+ chars and password 6+ chars.")

    user_id = uuid.uuid4().hex
    salt = secrets.token_hex(16)
    pw_hash = _hash_password(payload.password, salt)

    try:
        with sqlite3.connect(USERS_DB) as conn:
            conn.execute(
                "INSERT INTO users (id, username, password_hash, salt, created_at) VALUES (?, ?, ?, ?, ?)",
                (user_id, username, pw_hash, salt, time.time()),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Username already exists.")

    token = _create_session_token(user_id, username)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=COOKIE_SECURE,
        max_age=SESSION_TTL,
    )
    return {"id": user_id, "username": username}


@app.post("/api/auth/login")
async def login(payload: AuthPayload, response: Response):
    username = payload.username.strip().lower()
    with sqlite3.connect(USERS_DB) as conn:
        row = conn.execute(
            "SELECT id, password_hash, salt FROM users WHERE username = ?", (username,)
        ).fetchone()

    if not row or not hmac.compare_digest(_hash_password(payload.password, row[2]), row[1]):
        raise HTTPException(status_code=401, detail="Invalid username or password.")

    token = _create_session_token(row[0], username)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=COOKIE_SECURE,
        max_age=SESSION_TTL,
    )
    return {"id": row[0], "username": username}


@app.post("/api/auth/logout")
async def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE)
    return {"status": "logged_out"}


@app.get("/api/auth/me")
async def auth_me(user: dict = Depends(get_current_user)):
    return user


# --- Vault Helpers ---
def _export_svault(engine: SplitVaultEngine, version: str, out_svault_path: str) -> int:
    dctx = zstd.ZstdDecompressor()
    cctx = zstd.ZstdCompressor(level=10, threads=engine.workers)

    with sqlite3.connect(engine.vault_db_path) as v_conn:
        row = v_conn.execute(
            "SELECT encrypted_data FROM manifests WHERE version = ?", (version,)
        ).fetchone()
        if not row:
            raise KeyError(f"Version '{version}' not found.")
        manifest = json.loads(dctx.decompress(engine.fernet.decrypt(row[0])).decode("utf-8"))

    if manifest.get("type", "file") != "file":
        raise ValueError("Portable .svault export currently supports single-file versions.")

    needed_main, needed_res = set(), set()
    for h, dest in manifest["recipe"]:
        (needed_res if dest == "e" else needed_main).add(h)

    main_buf, main_index = bytearray(), {}
    if needed_main:
        with sqlite3.connect(engine.main_db_path) as m_conn:
            pack_cache = {}
            for h in needed_main:
                pack_id, offset, length = m_conn.execute(
                    "SELECT pack_id, offset, length FROM chunk_index WHERE chunk_hash = ?", (h,)
                ).fetchone()
                if pack_id not in pack_cache:
                    blob = m_conn.execute(
                        "SELECT data FROM packs WHERE pack_id = ?", (pack_id,)
                    ).fetchone()[0]
                    pack_cache[pack_id] = dctx.decompress(blob)
                chunk = pack_cache[pack_id][offset : offset + length]
                main_index[h] = [len(main_buf), len(chunk)]
                main_buf.extend(chunk)

    res_buf, res_index = bytearray(), {}
    if needed_res:
        with sqlite3.connect(engine.vault_db_path) as v_conn:
            for h in needed_res:
                chunk = v_conn.execute(
                    "SELECT data FROM residuals WHERE chunk_hash = ?", (h,)
                ).fetchone()[0]
                res_index[h] = [len(res_buf), len(chunk)]
                res_buf.extend(chunk)

    with zipfile.ZipFile(out_svault_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(
            "manifest.zst",
            cctx.compress(json.dumps(manifest, separators=(",", ":")).encode("utf-8")),
        )
        if main_index:
            zf.writestr(
                "main_index.zst",
                cctx.compress(json.dumps(main_index, separators=(",", ":")).encode("utf-8")),
            )
            zf.writestr("main_pack.zst", cctx.compress(bytes(main_buf)))
        if res_index:
            zf.writestr(
                "res_index.zst",
                cctx.compress(json.dumps(res_index, separators=(",", ":")).encode("utf-8")),
            )
            zf.writestr("residuals.bin", bytes(res_buf))

    return os.path.getsize(out_svault_path)


def _uncompress_svault(svault_path: str, out_file_path: str) -> dict:
    dctx = zstd.ZstdDecompressor()
    verify_merkle = hashlib.sha256()
    restored_bytes = 0

    with zipfile.ZipFile(svault_path, "r") as zf:
        names = set(zf.namelist())
        if "manifest.zst" not in names:
            raise ValueError("Invalid .svault file: missing manifest.")

        manifest = json.loads(dctx.decompress(zf.read("manifest.zst")).decode("utf-8"))
        main_index = (
            json.loads(dctx.decompress(zf.read("main_index.zst")).decode("utf-8"))
            if "main_index.zst" in names
            else {}
        )
        main_pack = dctx.decompress(zf.read("main_pack.zst")) if "main_pack.zst" in names else b""
        res_index = (
            json.loads(dctx.decompress(zf.read("res_index.zst")).decode("utf-8"))
            if "res_index.zst" in names
            else {}
        )
        res_bin = zf.read("residuals.bin") if "residuals.bin" in names else b""

    with open(out_file_path, "wb", buffering=8 * 1024 * 1024) as out:
        for h, dest in manifest["recipe"]:
            if dest == "e":
                off, ln = res_index[h]
                chunk = res_bin[off : off + ln]
            else:
                off, ln = main_index[h]
                chunk = main_pack[off : off + ln]
            out.write(chunk)
            restored_bytes += len(chunk)
            verify_merkle.update(hashlib.sha256(chunk).digest())

    if verify_merkle.hexdigest() != manifest["merkle_root"]:
        raise ValueError("CRITICAL: Merkle Root mismatch! Archive may be corrupted.")

    return {
        "filename": manifest.get("version", "restored_file"),
        "restored_bytes": restored_bytes,
    }


# --- Protected Vault Endpoints ---
@app.get("/api/status")
async def get_status(user: dict = Depends(get_current_user)):
    engine, lock, meta_path = _get_user_engine(user["id"])
    with lock:
        versions = engine.list_versions()
        meta = _load_meta(meta_path)
        main_bytes = os.path.getsize(engine.main_db_path)
        vault_bytes = os.path.getsize(engine.vault_db_path)

    items = [
        {
            "version": v,
            "original_bytes": meta.get(v, {}).get("original_bytes"),
            "compressed_bytes": meta.get(v, {}).get("compressed_bytes"),
            "time_sec": meta.get(v, {}).get("time_sec"),
        }
        for v in versions
    ]
    return {
        "versions": items,
        "main_store_bytes": main_bytes,
        "private_vault_bytes": vault_bytes,
        "workers": engine.workers,
        "max_upload_mb": MAX_UPLOAD_MB,
    }


@app.post("/api/upload/init")
async def upload_init(
    version: str = Form(...),
    filename: str = Form(...),
    user: dict = Depends(get_current_user),
):
    version = version.strip()
    if not version:
        raise HTTPException(status_code=400, detail="Version tag cannot be empty.")

    upload_id = uuid.uuid4().hex
    temp_path = os.path.join(UPLOAD_DIR, f"{upload_id}_{os.path.basename(filename)}")
    open(temp_path, "wb").close()
    upload_sessions[upload_id] = {"path": temp_path, "version": version, "user_id": user["id"]}
    return {"upload_id": upload_id}


@app.post("/api/upload/chunk")
async def upload_chunk(
    upload_id: str = Form(...),
    chunk: UploadFile = File(...),
    user: dict = Depends(get_current_user),
):
    session = upload_sessions.get(upload_id)
    if not session or session["user_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Upload session not found or unauthorized.")

    temp_path = session["path"]
    current_size = os.path.getsize(temp_path) if os.path.exists(temp_path) else 0
    exceeded = False

    with open(temp_path, "ab") as out:
        while data := await chunk.read(4 * 1024 * 1024):
            current_size += len(data)
            if current_size > MAX_UPLOAD_BYTES:
                exceeded = True
                break
            out.write(data)

    if exceeded:
        upload_sessions.pop(upload_id, None)
        _safe_remove(temp_path)
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds the server limit of {MAX_UPLOAD_MB} MB.",
        )

    return {"status": "ok"}


@app.post("/api/upload/complete")
async def upload_complete(
    upload_id: str = Form(...),
    user: dict = Depends(get_current_user),
):
    session = upload_sessions.pop(upload_id, None)
    if not session or session["user_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Upload session not found or unauthorized.")

    temp_path = session["path"]
    version = session["version"]
    engine, lock, meta_path = _get_user_engine(user["id"])

    try:
        orig_bytes = os.path.getsize(temp_path)

        def _commit_and_measure():
            with lock:
                t0 = time.perf_counter()
                engine.commit(version, temp_path)
                elapsed = time.perf_counter() - t0

                probe_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}.svault")
                try:
                    comp_bytes = _export_svault(engine, version, probe_path)
                finally:
                    _safe_remove(probe_path)

                meta = _load_meta(meta_path)
                meta[version] = {
                    "original_bytes": orig_bytes,
                    "compressed_bytes": comp_bytes,
                    "time_sec": round(elapsed, 2),
                }
                _save_meta(meta_path, meta)
                return meta[version]

        stats = await run_in_threadpool(_commit_and_measure)
        return {"status": "ok", "version": version, **stats}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        _safe_remove(temp_path)


@app.post("/api/upload/abort")
async def upload_abort(
    upload_id: str = Form(...),
    user: dict = Depends(get_current_user),
):
    session = upload_sessions.pop(upload_id, None)
    if session and session["user_id"] == user["id"]:
        _safe_remove(session["path"])
    return {"status": "aborted"}


@app.get("/api/export/{version}")
async def export_compressed(
    version: str,
    background_tasks: BackgroundTasks,
    user: dict = Depends(get_current_user),
):
    engine, lock, _ = _get_user_engine(user["id"])
    out_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}.svault")

    def _export():
        with lock:
            _export_svault(engine, version, out_path)

    try:
        await run_in_threadpool(_export)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Version '{version}' not found.")
    except Exception as e:
        _safe_remove(out_path)
        raise HTTPException(status_code=500, detail=str(e))

    background_tasks.add_task(_safe_remove, out_path)
    return FileResponse(out_path, filename=f"{version}.svault", media_type="application/octet-stream")


@app.get("/api/download/{version}")
async def download_version(
    version: str,
    background_tasks: BackgroundTasks,
    user: dict = Depends(get_current_user),
):
    engine, lock, _ = _get_user_engine(user["id"])
    out_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}_{os.path.basename(version)}")

    def _recompile():
        with lock:
            engine.recompile(version, out_path)

    try:
        await run_in_threadpool(_recompile)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Version '{version}' not found.")
    except Exception as e:
        _safe_remove(out_path)
        raise HTTPException(status_code=500, detail=str(e))

    background_tasks.add_task(_safe_remove, out_path)
    return FileResponse(out_path, filename=version, media_type="application/octet-stream")


@app.post("/api/uncompress")
async def uncompress_svault_upload(
    file: UploadFile = File(...),
    user: dict = Depends(get_current_user),
):
    temp_svault = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}.svault")
    token = uuid.uuid4().hex
    out_path = os.path.join(DOWNLOAD_DIR, f"{token}_restored")

    try:
        received = 0
        exceeded = False
        with open(temp_svault, "wb") as out:
            while chunk := await file.read(4 * 1024 * 1024):
                received += len(chunk)
                if received > MAX_UPLOAD_BYTES:
                    exceeded = True
                    break
                out.write(chunk)

        if exceeded:
            raise HTTPException(
                status_code=413,
                detail=f"Archive exceeds the server limit of {MAX_UPLOAD_MB} MB.",
            )

        comp_bytes = os.path.getsize(temp_svault)

        def _run_uncompress():
            t0 = time.perf_counter()
            info = _uncompress_svault(temp_svault, out_path)
            return info, time.perf_counter() - t0

        info, elapsed = await run_in_threadpool(_run_uncompress)
        temp_registry[token] = (out_path, info["filename"], user["id"])

        return {
            "status": "ok",
            "filename": info["filename"],
            "compressed_bytes": comp_bytes,
            "restored_bytes": info["restored_bytes"],
            "time_sec": round(elapsed, 2),
            "download_url": f"/api/temp-download/{token}",
        }
    except HTTPException:
        _safe_remove(out_path)
        raise
    except Exception as e:
        _safe_remove(out_path)
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        _safe_remove(temp_svault)


@app.get("/api/temp-download/{token}")
async def serve_temp_download(
    token: str,
    background_tasks: BackgroundTasks,
    user: dict = Depends(get_current_user),
):
    entry = temp_registry.get(token)
    if not entry or entry[2] != user["id"] or not os.path.exists(entry[0]):
        raise HTTPException(status_code=404, detail="Download link expired or unauthorized.")
    temp_registry.pop(token, None)
    path, filename, _ = entry
    background_tasks.add_task(_safe_remove, path)
    return FileResponse(path, filename=filename, media_type="application/octet-stream")


@app.delete("/api/version/{version}")
async def delete_version(version: str, user: dict = Depends(get_current_user)):
    engine, lock, meta_path = _get_user_engine(user["id"])

    def _delete():
        with lock:
            engine.delete_version(version, run_gc=True)
            meta = _load_meta(meta_path)
            meta.pop(version, None)
            _save_meta(meta_path, meta)

    try:
        await run_in_threadpool(_delete)
        return {"status": "deleted", "version": version}
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Version '{version}' not found.")


if os.path.isdir(DIST_DIR):
    app.mount("/", StaticFiles(directory=DIST_DIR, html=True), name="frontend")