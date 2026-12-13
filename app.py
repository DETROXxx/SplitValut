# import os
# import hmac
# import json
# import time
# import uuid
# import base64
# import secrets
# import sqlite3
# import hashlib
# import zipfile
# import threading
# import zstandard as zstd
# from fastapi import (
#     FastAPI,
#     UploadFile,
#     File,
#     Form,
#     HTTPException,
#     BackgroundTasks,
#     Depends,
#     Request,
#     Response,
# )
# from fastapi.responses import FileResponse
# from fastapi.staticfiles import StaticFiles
# from fastapi.concurrency import run_in_threadpool
# from pydantic import BaseModel

# from engine import SplitVaultEngine

# # --- Configuration ---
# BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# DATA_DIR = os.environ.get("SPLITVAULT_DATA_DIR", os.path.join(BASE_DIR, "web_vault_data"))
# USERS_DIR = os.path.join(DATA_DIR, "users")
# UPLOAD_DIR = os.path.join(DATA_DIR, "temp_uploads")
# DOWNLOAD_DIR = os.path.join(DATA_DIR, "temp_downloads")
# USERS_DB = os.path.join(DATA_DIR, "users.db")
# SECRET_FILE = os.path.join(DATA_DIR, ".server_secret")
# DIST_DIR = os.path.join(BASE_DIR, "frontend", "dist")

# ALLOW_REGISTRATION = os.environ.get("ALLOW_REGISTRATION", "true").lower() == "true"
# COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "false").lower() == "true"
# MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "1024"))  # Default: 1 GB per file
# MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

# SESSION_COOKIE = "sv_session"
# SESSION_TTL = 60 * 60 * 24 * 7  # 7 days

# for d in (DATA_DIR, USERS_DIR, UPLOAD_DIR, DOWNLOAD_DIR):
#     os.makedirs(d, exist_ok=True)


# def _get_server_secret() -> bytes:
#     env_secret = os.environ.get("SPLITVAULT_SECRET_KEY")
#     if env_secret:
#         return env_secret.encode("utf-8")
#     if os.path.exists(SECRET_FILE):
#         with open(SECRET_FILE, "rb") as f:
#             return f.read()
#     secret = secrets.token_bytes(32)
#     with open(SECRET_FILE, "wb") as f:
#         f.write(secret)
#     return secret


# SERVER_SECRET = _get_server_secret()

# with sqlite3.connect(USERS_DB) as conn:
#     conn.execute(
#         "CREATE TABLE IF NOT EXISTS users ("
#         "id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, "
#         "password_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at REAL NOT NULL)"
#     )

# app = FastAPI(title="SplitVault Server")
# registry_lock = threading.Lock()
# user_engines: dict[str, tuple[SplitVaultEngine, threading.Lock]] = {}
# upload_sessions: dict[str, dict] = {}  # upload_id -> {"path": str, "version": str, "user_id": str}
# temp_registry: dict[str, tuple[str, str, str]] = {}  # token -> (path, filename, user_id)


# # --- Auth Helpers ---
# class AuthPayload(BaseModel):
#     username: str
#     password: str


# def _hash_password(password: str, salt_hex: str) -> str:
#     dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 200_000)
#     return dk.hex()


# def _create_session_token(user_id: str, username: str) -> str:
#     exp = int(time.time()) + SESSION_TTL
#     payload = base64.urlsafe_b64encode(
#         json.dumps({"uid": user_id, "u": username, "exp": exp}).encode()
#     ).decode()
#     sig = hmac.new(SERVER_SECRET, payload.encode(), hashlib.sha256).hexdigest()
#     return f"{payload}.{sig}"


# def _verify_session_token(token: str) -> dict | None:
#     try:
#         payload, sig = token.split(".", 1)
#         expected = hmac.new(SERVER_SECRET, payload.encode(), hashlib.sha256).hexdigest()
#         if not hmac.compare_digest(sig, expected):
#             return None
#         data = json.loads(base64.urlsafe_b64decode(payload.encode()).decode())
#         if data.get("exp", 0) < time.time():
#             return None
#         return data
#     except Exception:
#         return None


# def get_current_user(request: Request) -> dict:
#     token = request.cookies.get(SESSION_COOKIE)
#     if not token:
#         raise HTTPException(status_code=401, detail="Not authenticated.")
#     data = _verify_session_token(token)
#     if not data:
#         raise HTTPException(status_code=401, detail="Session expired or invalid.")
#     return {"id": data["uid"], "username": data["u"]}


# def _get_user_engine(user_id: str) -> tuple[SplitVaultEngine, threading.Lock, str]:
#     with registry_lock:
#         user_vault_dir = os.path.join(USERS_DIR, user_id)
#         if user_id not in user_engines:
#             user_engines[user_id] = (SplitVaultEngine(vault_dir=user_vault_dir), threading.Lock())
#         eng, lock = user_engines[user_id]
#         return eng, lock, os.path.join(user_vault_dir, "web_meta.json")


# def _safe_remove(path: str):
#     if os.path.exists(path):
#         try:
#             os.remove(path)
#         except OSError:
#             pass


# def _load_meta(meta_path: str) -> dict:
#     if os.path.exists(meta_path):
#         try:
#             with open(meta_path, "r", encoding="utf-8") as f:
#                 return json.load(f)
#         except Exception:
#             return {}
#     return {}


# def _save_meta(meta_path: str, meta: dict):
#     with open(meta_path, "w", encoding="utf-8") as f:
#         json.dump(meta, f, indent=2)


# # --- Auth Endpoints ---
# @app.post("/api/auth/register")
# async def register(payload: AuthPayload, response: Response):
#     if not ALLOW_REGISTRATION:
#         raise HTTPException(status_code=403, detail="Registration is disabled on this server.")
#     username = payload.username.strip().lower()
#     if len(username) < 3 or len(payload.password) < 6:
#         raise HTTPException(status_code=400, detail="Username must be 3+ chars and password 6+ chars.")

#     user_id = uuid.uuid4().hex
#     salt = secrets.token_hex(16)
#     pw_hash = _hash_password(payload.password, salt)

#     try:
#         with sqlite3.connect(USERS_DB) as conn:
#             conn.execute(
#                 "INSERT INTO users (id, username, password_hash, salt, created_at) VALUES (?, ?, ?, ?, ?)",
#                 (user_id, username, pw_hash, salt, time.time()),
#             )
#     except sqlite3.IntegrityError:
#         raise HTTPException(status_code=409, detail="Username already exists.")

#     token = _create_session_token(user_id, username)
#     response.set_cookie(
#         SESSION_COOKIE,
#         token,
#         httponly=True,
#         samesite="lax",
#         secure=COOKIE_SECURE,
#         max_age=SESSION_TTL,
#     )
#     return {"id": user_id, "username": username}


# @app.post("/api/auth/login")
# async def login(payload: AuthPayload, response: Response):
#     username = payload.username.strip().lower()
#     with sqlite3.connect(USERS_DB) as conn:
#         row = conn.execute(
#             "SELECT id, password_hash, salt FROM users WHERE username = ?", (username,)
#         ).fetchone()

#     if not row or not hmac.compare_digest(_hash_password(payload.password, row[2]), row[1]):
#         raise HTTPException(status_code=401, detail="Invalid username or password.")

#     token = _create_session_token(row[0], username)
#     response.set_cookie(
#         SESSION_COOKIE,
#         token,
#         httponly=True,
#         samesite="lax",
#         secure=COOKIE_SECURE,
#         max_age=SESSION_TTL,
#     )
#     return {"id": row[0], "username": username}


# @app.post("/api/auth/logout")
# async def logout(response: Response):
#     response.delete_cookie(SESSION_COOKIE)
#     return {"status": "logged_out"}


# @app.get("/api/auth/me")
# async def auth_me(user: dict = Depends(get_current_user)):
#     return user


# # --- Vault Helpers ---
# def _export_svault(engine: SplitVaultEngine, version: str, out_svault_path: str) -> int:
#     dctx = zstd.ZstdDecompressor()
#     cctx = zstd.ZstdCompressor(level=10, threads=engine.workers)

#     with sqlite3.connect(engine.vault_db_path) as v_conn:
#         row = v_conn.execute(
#             "SELECT encrypted_data FROM manifests WHERE version = ?", (version,)
#         ).fetchone()
#         if not row:
#             raise KeyError(f"Version '{version}' not found.")
#         manifest = json.loads(dctx.decompress(engine.fernet.decrypt(row[0])).decode("utf-8"))

#     if manifest.get("type", "file") != "file":
#         raise ValueError("Portable .svault export currently supports single-file versions.")

#     needed_main, needed_res = set(), set()
#     for h, dest in manifest["recipe"]:
#         (needed_res if dest == "e" else needed_main).add(h)

#     main_buf, main_index = bytearray(), {}
#     if needed_main:
#         with sqlite3.connect(engine.main_db_path) as m_conn:
#             pack_cache = {}
#             for h in needed_main:
#                 pack_id, offset, length = m_conn.execute(
#                     "SELECT pack_id, offset, length FROM chunk_index WHERE chunk_hash = ?", (h,)
#                 ).fetchone()
#                 if pack_id not in pack_cache:
#                     blob = m_conn.execute(
#                         "SELECT data FROM packs WHERE pack_id = ?", (pack_id,)
#                     ).fetchone()[0]
#                     pack_cache[pack_id] = dctx.decompress(blob)
#                 chunk = pack_cache[pack_id][offset : offset + length]
#                 main_index[h] = [len(main_buf), len(chunk)]
#                 main_buf.extend(chunk)

#     res_buf, res_index = bytearray(), {}
#     if needed_res:
#         with sqlite3.connect(engine.vault_db_path) as v_conn:
#             for h in needed_res:
#                 chunk = v_conn.execute(
#                     "SELECT data FROM residuals WHERE chunk_hash = ?", (h,)
#                 ).fetchone()[0]
#                 res_index[h] = [len(res_buf), len(chunk)]
#                 res_buf.extend(chunk)

#     with zipfile.ZipFile(out_svault_path, "w", compression=zipfile.ZIP_STORED) as zf:
#         zf.writestr(
#             "manifest.zst",
#             cctx.compress(json.dumps(manifest, separators=(",", ":")).encode("utf-8")),
#         )
#         if main_index:
#             zf.writestr(
#                 "main_index.zst",
#                 cctx.compress(json.dumps(main_index, separators=(",", ":")).encode("utf-8")),
#             )
#             zf.writestr("main_pack.zst", cctx.compress(bytes(main_buf)))
#         if res_index:
#             zf.writestr(
#                 "res_index.zst",
#                 cctx.compress(json.dumps(res_index, separators=(",", ":")).encode("utf-8")),
#             )
#             zf.writestr("residuals.bin", bytes(res_buf))

#     return os.path.getsize(out_svault_path)


# def _uncompress_svault(svault_path: str, out_file_path: str) -> dict:
#     dctx = zstd.ZstdDecompressor()
#     verify_merkle = hashlib.sha256()
#     restored_bytes = 0

#     with zipfile.ZipFile(svault_path, "r") as zf:
#         names = set(zf.namelist())
#         if "manifest.zst" not in names:
#             raise ValueError("Invalid .svault file: missing manifest.")

#         manifest = json.loads(dctx.decompress(zf.read("manifest.zst")).decode("utf-8"))
#         main_index = (
#             json.loads(dctx.decompress(zf.read("main_index.zst")).decode("utf-8"))
#             if "main_index.zst" in names
#             else {}
#         )
#         main_pack = dctx.decompress(zf.read("main_pack.zst")) if "main_pack.zst" in names else b""
#         res_index = (
#             json.loads(dctx.decompress(zf.read("res_index.zst")).decode("utf-8"))
#             if "res_index.zst" in names
#             else {}
#         )
#         res_bin = zf.read("residuals.bin") if "residuals.bin" in names else b""

#     with open(out_file_path, "wb", buffering=8 * 1024 * 1024) as out:
#         for h, dest in manifest["recipe"]:
#             if dest == "e":
#                 off, ln = res_index[h]
#                 chunk = res_bin[off : off + ln]
#             else:
#                 off, ln = main_index[h]
#                 chunk = main_pack[off : off + ln]
#             out.write(chunk)
#             restored_bytes += len(chunk)
#             verify_merkle.update(hashlib.sha256(chunk).digest())

#     if verify_merkle.hexdigest() != manifest["merkle_root"]:
#         raise ValueError("CRITICAL: Merkle Root mismatch! Archive may be corrupted.")

#     return {
#         "filename": manifest.get("version", "restored_file"),
#         "restored_bytes": restored_bytes,
#     }


# # --- Protected Vault Endpoints ---
# @app.get("/api/status")
# async def get_status(user: dict = Depends(get_current_user)):
#     engine, lock, meta_path = _get_user_engine(user["id"])
#     with lock:
#         versions = engine.list_versions()
#         meta = _load_meta(meta_path)
#         main_bytes = os.path.getsize(engine.main_db_path)
#         vault_bytes = os.path.getsize(engine.vault_db_path)

#     items = [
#         {
#             "version": v,
#             "original_bytes": meta.get(v, {}).get("original_bytes"),
#             "compressed_bytes": meta.get(v, {}).get("compressed_bytes"),
#             "time_sec": meta.get(v, {}).get("time_sec"),
#         }
#         for v in versions
#     ]
#     return {
#         "versions": items,
#         "main_store_bytes": main_bytes,
#         "private_vault_bytes": vault_bytes,
#         "workers": engine.workers,
#         "max_upload_mb": MAX_UPLOAD_MB,
#     }


# @app.post("/api/upload/init")
# async def upload_init(
#     version: str = Form(...),
#     filename: str = Form(...),
#     user: dict = Depends(get_current_user),
# ):
#     version = version.strip()
#     if not version:
#         raise HTTPException(status_code=400, detail="Version tag cannot be empty.")

#     upload_id = uuid.uuid4().hex
#     temp_path = os.path.join(UPLOAD_DIR, f"{upload_id}_{os.path.basename(filename)}")
#     open(temp_path, "wb").close()
#     upload_sessions[upload_id] = {"path": temp_path, "version": version, "user_id": user["id"]}
#     return {"upload_id": upload_id}


# @app.post("/api/upload/chunk")
# async def upload_chunk(
#     upload_id: str = Form(...),
#     chunk: UploadFile = File(...),
#     user: dict = Depends(get_current_user),
# ):
#     session = upload_sessions.get(upload_id)
#     if not session or session["user_id"] != user["id"]:
#         raise HTTPException(status_code=404, detail="Upload session not found or unauthorized.")

#     temp_path = session["path"]
#     current_size = os.path.getsize(temp_path) if os.path.exists(temp_path) else 0
#     exceeded = False

#     with open(temp_path, "ab") as out:
#         while data := await chunk.read(4 * 1024 * 1024):
#             current_size += len(data)
#             if current_size > MAX_UPLOAD_BYTES:
#                 exceeded = True
#                 break
#             out.write(data)

#     if exceeded:
#         upload_sessions.pop(upload_id, None)
#         _safe_remove(temp_path)
#         raise HTTPException(
#             status_code=413,
#             detail=f"File exceeds the server limit of {MAX_UPLOAD_MB} MB.",
#         )

#     return {"status": "ok"}


# @app.post("/api/upload/complete")
# async def upload_complete(
#     upload_id: str = Form(...),
#     user: dict = Depends(get_current_user),
# ):
#     session = upload_sessions.pop(upload_id, None)
#     if not session or session["user_id"] != user["id"]:
#         raise HTTPException(status_code=404, detail="Upload session not found or unauthorized.")

#     temp_path = session["path"]
#     version = session["version"]
#     engine, lock, meta_path = _get_user_engine(user["id"])

#     try:
#         orig_bytes = os.path.getsize(temp_path)

#         def _commit_and_measure():
#             with lock:
#                 t0 = time.perf_counter()
#                 engine.commit(version, temp_path)
#                 elapsed = time.perf_counter() - t0

#                 probe_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}.svault")
#                 try:
#                     comp_bytes = _export_svault(engine, version, probe_path)
#                 finally:
#                     _safe_remove(probe_path)

#                 meta = _load_meta(meta_path)
#                 meta[version] = {
#                     "original_bytes": orig_bytes,
#                     "compressed_bytes": comp_bytes,
#                     "time_sec": round(elapsed, 2),
#                 }
#                 _save_meta(meta_path, meta)
#                 return meta[version]

#         stats = await run_in_threadpool(_commit_and_measure)
#         return {"status": "ok", "version": version, **stats}
#     except Exception as e:
#         raise HTTPException(status_code=500, detail=str(e))
#     finally:
#         _safe_remove(temp_path)


# @app.post("/api/upload/abort")
# async def upload_abort(
#     upload_id: str = Form(...),
#     user: dict = Depends(get_current_user),
# ):
#     session = upload_sessions.pop(upload_id, None)
#     if session and session["user_id"] == user["id"]:
#         _safe_remove(session["path"])
#     return {"status": "aborted"}


# @app.get("/api/export/{version}")
# async def export_compressed(
#     version: str,
#     background_tasks: BackgroundTasks,
#     user: dict = Depends(get_current_user),
# ):
#     engine, lock, _ = _get_user_engine(user["id"])
#     out_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}.svault")

#     def _export():
#         with lock:
#             _export_svault(engine, version, out_path)

#     try:
#         await run_in_threadpool(_export)
#     except KeyError:
#         raise HTTPException(status_code=404, detail=f"Version '{version}' not found.")
#     except Exception as e:
#         _safe_remove(out_path)
#         raise HTTPException(status_code=500, detail=str(e))

#     background_tasks.add_task(_safe_remove, out_path)
#     return FileResponse(out_path, filename=f"{version}.svault", media_type="application/octet-stream")


# @app.get("/api/download/{version}")
# async def download_version(
#     version: str,
#     background_tasks: BackgroundTasks,
#     user: dict = Depends(get_current_user),
# ):
#     engine, lock, _ = _get_user_engine(user["id"])
#     out_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}_{os.path.basename(version)}")

#     def _recompile():
#         with lock:
#             engine.recompile(version, out_path)

#     try:
#         await run_in_threadpool(_recompile)
#     except KeyError:
#         raise HTTPException(status_code=404, detail=f"Version '{version}' not found.")
#     except Exception as e:
#         _safe_remove(out_path)
#         raise HTTPException(status_code=500, detail=str(e))

#     background_tasks.add_task(_safe_remove, out_path)
#     return FileResponse(out_path, filename=version, media_type="application/octet-stream")


# @app.post("/api/uncompress")
# async def uncompress_svault_upload(
#     file: UploadFile = File(...),
#     user: dict = Depends(get_current_user),
# ):
#     temp_svault = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}.svault")
#     token = uuid.uuid4().hex
#     out_path = os.path.join(DOWNLOAD_DIR, f"{token}_restored")

#     try:
#         received = 0
#         exceeded = False
#         with open(temp_svault, "wb") as out:
#             while chunk := await file.read(4 * 1024 * 1024):
#                 received += len(chunk)
#                 if received > MAX_UPLOAD_BYTES:
#                     exceeded = True
#                     break
#                 out.write(chunk)

#         if exceeded:
#             raise HTTPException(
#                 status_code=413,
#                 detail=f"Archive exceeds the server limit of {MAX_UPLOAD_MB} MB.",
#             )

#         comp_bytes = os.path.getsize(temp_svault)

#         def _run_uncompress():
#             t0 = time.perf_counter()
#             info = _uncompress_svault(temp_svault, out_path)
#             return info, time.perf_counter() - t0

#         info, elapsed = await run_in_threadpool(_run_uncompress)
#         temp_registry[token] = (out_path, info["filename"], user["id"])

#         return {
#             "status": "ok",
#             "filename": info["filename"],
#             "compressed_bytes": comp_bytes,
#             "restored_bytes": info["restored_bytes"],
#             "time_sec": round(elapsed, 2),
#             "download_url": f"/api/temp-download/{token}",
#         }
#     except HTTPException:
#         _safe_remove(out_path)
#         raise
#     except Exception as e:
#         _safe_remove(out_path)
#         raise HTTPException(status_code=400, detail=str(e))
#     finally:
#         _safe_remove(temp_svault)


# @app.get("/api/temp-download/{token}")
# async def serve_temp_download(
#     token: str,
#     background_tasks: BackgroundTasks,
#     user: dict = Depends(get_current_user),
# ):
#     entry = temp_registry.get(token)
#     if not entry or entry[2] != user["id"] or not os.path.exists(entry[0]):
#         raise HTTPException(status_code=404, detail="Download link expired or unauthorized.")
#     temp_registry.pop(token, None)
#     path, filename, _ = entry
#     background_tasks.add_task(_safe_remove, path)
#     return FileResponse(path, filename=filename, media_type="application/octet-stream")


# @app.delete("/api/version/{version}")
# async def delete_version(version: str, user: dict = Depends(get_current_user)):
#     engine, lock, meta_path = _get_user_engine(user["id"])

#     def _delete():
#         with lock:
#             engine.delete_version(version, run_gc=True)
#             meta = _load_meta(meta_path)
#             meta.pop(version, None)
#             _save_meta(meta_path, meta)

#     try:
#         await run_in_threadpool(_delete)
#         return {"status": "deleted", "version": version}
#     except KeyError:
#         raise HTTPException(status_code=404, detail=f"Version '{version}' not found.")


# if os.path.isdir(DIST_DIR):
#     app.mount("/", StaticFiles(directory=DIST_DIR, html=True), name="frontend")


# import os
# import hmac
# import json
# import time
# import uuid
# import base64
# import shutil
# import secrets
# import sqlite3
# import hashlib
# import zipfile
# import threading
# import zstandard as zstd
# from fastapi import (
#     FastAPI,
#     UploadFile,
#     File,
#     Form,
#     HTTPException,
#     BackgroundTasks,
#     Depends,
#     Request,
#     Response,
# )
# from fastapi.responses import FileResponse
# from fastapi.staticfiles import StaticFiles
# from fastapi.concurrency import run_in_threadpool
# from pydantic import BaseModel

# from engine import SplitVaultEngine

# # --- Configuration ---
# BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# DATA_DIR = os.environ.get("SPLITVAULT_DATA_DIR", os.path.join(BASE_DIR, "web_vault_data"))
# USERS_DIR = os.path.join(DATA_DIR, "users")
# UPLOAD_DIR = os.path.join(DATA_DIR, "temp_uploads")
# DOWNLOAD_DIR = os.path.join(DATA_DIR, "temp_downloads")
# USERS_DB = os.path.join(DATA_DIR, "users.db")
# SECRET_FILE = os.path.join(DATA_DIR, ".server_secret")
# DIST_DIR = os.path.join(BASE_DIR, "frontend", "dist")

# ALLOW_REGISTRATION = os.environ.get("ALLOW_REGISTRATION", "true").lower() == "true"
# COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "false").lower() == "true"
# MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "1024"))
# MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

# SESSION_COOKIE = "sv_session"
# SESSION_TTL = 60 * 60 * 24 * 7  # 7 days

# for d in (DATA_DIR, USERS_DIR, UPLOAD_DIR, DOWNLOAD_DIR):
#     os.makedirs(d, exist_ok=True)


# def _get_server_secret() -> bytes:
#     env_secret = os.environ.get("SPLITVAULT_SECRET_KEY")
#     if env_secret:
#         return env_secret.encode("utf-8")
#     if os.path.exists(SECRET_FILE):
#         with open(SECRET_FILE, "rb") as f:
#             return f.read()
#     secret = secrets.token_bytes(32)
#     with open(SECRET_FILE, "wb") as f:
#         f.write(secret)
#     return secret


# SERVER_SECRET = _get_server_secret()

# with sqlite3.connect(USERS_DB) as conn:
#     conn.execute(
#         "CREATE TABLE IF NOT EXISTS users ("
#         "id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, "
#         "password_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at REAL NOT NULL)"
#     )

# app = FastAPI(title="SplitVault Server")
# registry_lock = threading.Lock()
# user_engines: dict[str, tuple[SplitVaultEngine, threading.Lock]] = {}
# upload_sessions: dict[str, dict] = {}
# temp_registry: dict[str, tuple[str, str, str]] = {}


# # --- Auth Helpers ---
# class AuthPayload(BaseModel):
#     username: str
#     password: str


# def _hash_password(password: str, salt_hex: str) -> str:
#     dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 200_000)
#     return dk.hex()


# def _create_session_token(user_id: str, username: str) -> str:
#     exp = int(time.time()) + SESSION_TTL
#     payload = base64.urlsafe_b64encode(
#         json.dumps({"uid": user_id, "u": username, "exp": exp}).encode()
#     ).decode()
#     sig = hmac.new(SERVER_SECRET, payload.encode(), hashlib.sha256).hexdigest()
#     return f"{payload}.{sig}"


# def _verify_session_token(token: str) -> dict | None:
#     try:
#         payload, sig = token.split(".", 1)
#         expected = hmac.new(SERVER_SECRET, payload.encode(), hashlib.sha256).hexdigest()
#         if not hmac.compare_digest(sig, expected):
#             return None
#         data = json.loads(base64.urlsafe_b64decode(payload.encode()).decode())
#         if data.get("exp", 0) < time.time():
#             return None
#         return data
#     except Exception:
#         return None


# def get_current_user(request: Request) -> dict:
#     token = request.cookies.get(SESSION_COOKIE)
#     if not token:
#         raise HTTPException(status_code=401, detail="Not authenticated.")
#     data = _verify_session_token(token)
#     if not data:
#         raise HTTPException(status_code=401, detail="Session expired or invalid.")
#     return {"id": data["uid"], "username": data["u"]}


# def _get_user_engine(user_id: str) -> tuple[SplitVaultEngine, threading.Lock, str]:
#     with registry_lock:
#         user_vault_dir = os.path.join(USERS_DIR, user_id)
#         if user_id not in user_engines:
#             user_engines[user_id] = (SplitVaultEngine(vault_dir=user_vault_dir), threading.Lock())
#         eng, lock = user_engines[user_id]
#         return eng, lock, os.path.join(user_vault_dir, "web_meta.json")


# def _safe_remove(path: str):
#     if not os.path.exists(path):
#         return
#     try:
#         if os.path.isdir(path):
#             shutil.rmtree(path, ignore_errors=True)
#         else:
#             os.remove(path)
#     except OSError:
#         pass


# def _safe_join(base_dir: str, rel_path: str) -> str:
#     clean = rel_path.replace("\\", "/").lstrip("/")
#     parts = [p for p in clean.split("/") if p not in ("", ".")]
#     if not parts or any(p == ".." for p in parts):
#         raise ValueError(f"Unsafe relative path: {rel_path}")
#     base_abs = os.path.abspath(base_dir)
#     target = os.path.abspath(os.path.join(base_abs, *parts))
#     if not target.startswith(base_abs + os.sep):
#         raise ValueError(f"Path escapes staging directory: {rel_path}")
#     return target


# def _dir_size(path: str) -> int:
#     total = 0
#     for root, _, files in os.walk(path):
#         for f in files:
#             total += os.path.getsize(os.path.join(root, f))
#     return total


# def _load_meta(meta_path: str) -> dict:
#     if os.path.exists(meta_path):
#         try:
#             with open(meta_path, "r", encoding="utf-8") as f:
#                 return json.load(f)
#         except Exception:
#             return {}
#     return {}


# def _save_meta(meta_path: str, meta: dict):
#     with open(meta_path, "w", encoding="utf-8") as f:
#         json.dump(meta, f, indent=2)


# # --- Auth Endpoints ---
# @app.post("/api/auth/register")
# async def register(payload: AuthPayload, response: Response):
#     if not ALLOW_REGISTRATION:
#         raise HTTPException(status_code=403, detail="Registration is disabled on this server.")
#     username = payload.username.strip().lower()
#     if len(username) < 3 or len(payload.password) < 6:
#         raise HTTPException(status_code=400, detail="Username must be 3+ chars and password 6+ chars.")

#     user_id = uuid.uuid4().hex
#     salt = secrets.token_hex(16)
#     pw_hash = _hash_password(payload.password, salt)

#     try:
#         with sqlite3.connect(USERS_DB) as conn:
#             conn.execute(
#                 "INSERT INTO users (id, username, password_hash, salt, created_at) VALUES (?, ?, ?, ?, ?)",
#                 (user_id, username, pw_hash, salt, time.time()),
#             )
#     except sqlite3.IntegrityError:
#         raise HTTPException(status_code=409, detail="Username already exists.")

#     token = _create_session_token(user_id, username)
#     response.set_cookie(
#         SESSION_COOKIE, token, httponly=True, samesite="lax", secure=COOKIE_SECURE, max_age=SESSION_TTL
#     )
#     return {"id": user_id, "username": username}


# @app.post("/api/auth/login")
# async def login(payload: AuthPayload, response: Response):
#     username = payload.username.strip().lower()
#     with sqlite3.connect(USERS_DB) as conn:
#         row = conn.execute(
#             "SELECT id, password_hash, salt FROM users WHERE username = ?", (username,)
#         ).fetchone()

#     if not row or not hmac.compare_digest(_hash_password(payload.password, row[2]), row[1]):
#         raise HTTPException(status_code=401, detail="Invalid username or password.")

#     token = _create_session_token(row[0], username)
#     response.set_cookie(
#         SESSION_COOKIE, token, httponly=True, samesite="lax", secure=COOKIE_SECURE, max_age=SESSION_TTL
#     )
#     return {"id": row[0], "username": username}


# @app.post("/api/auth/logout")
# async def logout(response: Response):
#     response.delete_cookie(SESSION_COOKIE)
#     return {"status": "logged_out"}


# @app.get("/api/auth/me")
# async def auth_me(user: dict = Depends(get_current_user)):
#     return user


# # --- Vault Helpers ---
# def _export_svault(engine: SplitVaultEngine, version: str, out_svault_path: str) -> int:
#     """Exports either a single-file or folder version as a portable .svault archive."""
#     dctx = zstd.ZstdDecompressor()
#     cctx = zstd.ZstdCompressor(level=10, threads=engine.workers)

#     with sqlite3.connect(engine.vault_db_path) as v_conn:
#         row = v_conn.execute(
#             "SELECT encrypted_data FROM manifests WHERE version = ?", (version,)
#         ).fetchone()
#         if not row:
#             raise KeyError(f"Version '{version}' not found.")
#         manifest = json.loads(dctx.decompress(engine.fernet.decrypt(row[0])).decode("utf-8"))

#     recipes = (
#         [f["recipe"] for f in manifest["files"]]
#         if manifest.get("type") == "dir"
#         else [manifest["recipe"]]
#     )

#     needed_main, needed_res = set(), set()
#     for recipe in recipes:
#         for h, dest in recipe:
#             (needed_res if dest == "e" else needed_main).add(h)

#     main_buf, main_index = bytearray(), {}
#     if needed_main:
#         with sqlite3.connect(engine.main_db_path) as m_conn:
#             pack_cache = {}
#             for h in needed_main:
#                 pack_id, offset, length = m_conn.execute(
#                     "SELECT pack_id, offset, length FROM chunk_index WHERE chunk_hash = ?", (h,)
#                 ).fetchone()
#                 if pack_id not in pack_cache:
#                     blob = m_conn.execute(
#                         "SELECT data FROM packs WHERE pack_id = ?", (pack_id,)
#                     ).fetchone()[0]
#                     pack_cache[pack_id] = dctx.decompress(blob)
#                 chunk = pack_cache[pack_id][offset : offset + length]
#                 main_index[h] = [len(main_buf), len(chunk)]
#                 main_buf.extend(chunk)

#     res_buf, res_index = bytearray(), {}
#     if needed_res:
#         with sqlite3.connect(engine.vault_db_path) as v_conn:
#             for h in needed_res:
#                 chunk = v_conn.execute(
#                     "SELECT data FROM residuals WHERE chunk_hash = ?", (h,)
#                 ).fetchone()[0]
#                 res_index[h] = [len(res_buf), len(chunk)]
#                 res_buf.extend(chunk)

#     with zipfile.ZipFile(out_svault_path, "w", compression=zipfile.ZIP_STORED) as zf:
#         zf.writestr(
#             "manifest.zst",
#             cctx.compress(json.dumps(manifest, separators=(",", ":")).encode("utf-8")),
#         )
#         if main_index:
#             zf.writestr(
#                 "main_index.zst",
#                 cctx.compress(json.dumps(main_index, separators=(",", ":")).encode("utf-8")),
#             )
#             zf.writestr("main_pack.zst", cctx.compress(bytes(main_buf)))
#         if res_index:
#             zf.writestr(
#                 "res_index.zst",
#                 cctx.compress(json.dumps(res_index, separators=(",", ":")).encode("utf-8")),
#             )
#             zf.writestr("residuals.bin", bytes(res_buf))

#     return os.path.getsize(out_svault_path)


# def _uncompress_svault(svault_path: str, out_file_path: str) -> dict:
#     """Restores a .svault archive (single file or folder-as-zip) with Merkle verification."""
#     dctx = zstd.ZstdDecompressor()

#     with zipfile.ZipFile(svault_path, "r") as zf:
#         names = set(zf.namelist())
#         if "manifest.zst" not in names:
#             raise ValueError("Invalid .svault file: missing manifest.")

#         manifest = json.loads(dctx.decompress(zf.read("manifest.zst")).decode("utf-8"))
#         main_index = (
#             json.loads(dctx.decompress(zf.read("main_index.zst")).decode("utf-8"))
#             if "main_index.zst" in names
#             else {}
#         )
#         main_pack = dctx.decompress(zf.read("main_pack.zst")) if "main_pack.zst" in names else b""
#         res_index = (
#             json.loads(dctx.decompress(zf.read("res_index.zst")).decode("utf-8"))
#             if "res_index.zst" in names
#             else {}
#         )
#         res_bin = zf.read("residuals.bin") if "residuals.bin" in names else b""

#     def read_chunk(h: str, dest: str) -> bytes:
#         if dest == "e":
#             off, ln = res_index[h]
#             return res_bin[off : off + ln]
#         off, ln = main_index[h]
#         return main_pack[off : off + ln]

#     m_type = manifest.get("type", "file")
#     restored_bytes = 0

#     if m_type == "file":
#         verify_merkle = hashlib.sha256()
#         with open(out_file_path, "wb", buffering=8 * 1024 * 1024) as out:
#             for h, dest in manifest["recipe"]:
#                 chunk = read_chunk(h, dest)
#                 out.write(chunk)
#                 restored_bytes += len(chunk)
#                 verify_merkle.update(hashlib.sha256(chunk).digest())

#         if verify_merkle.hexdigest() != manifest["merkle_root"]:
#             raise ValueError("CRITICAL: Merkle Root mismatch! Archive may be corrupted.")

#         return {
#             "filename": manifest.get("version", "restored_file"),
#             "restored_bytes": restored_bytes,
#         }

#     # Folder archive: verify each file + folder Merkle root, stream into downloadable .zip
#     folder_merkle = hashlib.sha256()
#     with zipfile.ZipFile(out_file_path, "w", compression=zipfile.ZIP_STORED) as out_zip:
#         for rel_dir in manifest.get("dirs", []):
#             out_zip.writestr(rel_dir.rstrip("/") + "/", b"")

#         for f_entry in manifest["files"]:
#             rel_path = f_entry["path"]
#             file_merkle = hashlib.sha256()
#             buf = bytearray()
#             for h, dest in f_entry["recipe"]:
#                 chunk = read_chunk(h, dest)
#                 buf.extend(chunk)
#                 restored_bytes += len(chunk)
#                 file_merkle.update(hashlib.sha256(chunk).digest())

#             if file_merkle.hexdigest() != f_entry["merkle_root"]:
#                 raise ValueError(f"CRITICAL: Merkle Root mismatch on '{rel_path}'!")
#             out_zip.writestr(rel_path, bytes(buf))
#             folder_merkle.update(f"{rel_path}:{f_entry['merkle_root']}\n".encode("utf-8"))

#     if folder_merkle.hexdigest() != manifest["merkle_root"]:
#         raise ValueError("CRITICAL: Folder Merkle Root mismatch!")

#     base_name = manifest.get("version", "restored_folder")
#     if not base_name.lower().endswith(".zip"):
#         base_name = f"{base_name}.zip"
#     return {
#         "filename": base_name,
#         "restored_bytes": restored_bytes,
#     }


# # --- Protected Vault Endpoints ---
# @app.get("/api/status")
# async def get_status(user: dict = Depends(get_current_user)):
#     engine, lock, meta_path = _get_user_engine(user["id"])
#     with lock:
#         versions = engine.list_versions()
#         meta = _load_meta(meta_path)
#         main_bytes = os.path.getsize(engine.main_db_path)
#         vault_bytes = os.path.getsize(engine.vault_db_path)

#     items = [
#         {
#             "version": v,
#             "original_bytes": meta.get(v, {}).get("original_bytes"),
#             "compressed_bytes": meta.get(v, {}).get("compressed_bytes"),
#             "time_sec": meta.get(v, {}).get("time_sec"),
#             "is_dir": meta.get(v, {}).get("is_dir", False),
#         }
#         for v in versions
#     ]
#     return {
#         "versions": items,
#         "main_store_bytes": main_bytes,
#         "private_vault_bytes": vault_bytes,
#         "workers": engine.workers,
#         "max_upload_mb": MAX_UPLOAD_MB,
#     }


# @app.post("/api/upload/init")
# async def upload_init(
#     version: str = Form(...),
#     filename: str = Form(""),
#     is_dir: bool = Form(False),
#     user: dict = Depends(get_current_user),
# ):
#     version = version.strip()
#     if not version:
#         raise HTTPException(status_code=400, detail="Version tag cannot be empty.")

#     upload_id = uuid.uuid4().hex
#     if is_dir:
#         temp_path = os.path.join(UPLOAD_DIR, f"{upload_id}_dir")
#         os.makedirs(temp_path, exist_ok=True)
#     else:
#         temp_path = os.path.join(UPLOAD_DIR, f"{upload_id}_{os.path.basename(filename or version)}")
#         open(temp_path, "wb").close()

#     upload_sessions[upload_id] = {
#         "path": temp_path,
#         "version": version,
#         "user_id": user["id"],
#         "is_dir": is_dir,
#         "total_bytes": 0,
#     }
#     return {"upload_id": upload_id}


# @app.post("/api/upload/chunk")
# async def upload_chunk(
#     upload_id: str = Form(...),
#     rel_path: str = Form(""),
#     chunk: UploadFile = File(...),
#     user: dict = Depends(get_current_user),
# ):
#     session = upload_sessions.get(upload_id)
#     if not session or session["user_id"] != user["id"]:
#         raise HTTPException(status_code=404, detail="Upload session not found or unauthorized.")

#     if session["is_dir"]:
#         try:
#             target_path = _safe_join(session["path"], rel_path or chunk.filename or "file")
#         except ValueError as e:
#             raise HTTPException(status_code=400, detail=str(e))
#         os.makedirs(os.path.dirname(target_path), exist_ok=True)
#     else:
#         target_path = session["path"]

#     exceeded = False
#     with open(target_path, "ab") as out:
#         while data := await chunk.read(4 * 1024 * 1024):
#             session["total_bytes"] += len(data)
#             if session["total_bytes"] > MAX_UPLOAD_BYTES:
#                 exceeded = True
#                 break
#             out.write(data)

#     if exceeded:
#         upload_sessions.pop(upload_id, None)
#         _safe_remove(session["path"])
#         raise HTTPException(
#             status_code=413,
#             detail=f"Upload exceeds the server limit of {MAX_UPLOAD_MB} MB.",
#         )

#     return {"status": "ok"}


# @app.post("/api/upload/complete")
# async def upload_complete(
#     upload_id: str = Form(...),
#     user: dict = Depends(get_current_user),
# ):
#     session = upload_sessions.pop(upload_id, None)
#     if not session or session["user_id"] != user["id"]:
#         raise HTTPException(status_code=404, detail="Upload session not found or unauthorized.")

#     temp_path = session["path"]
#     version = session["version"]
#     is_dir = session["is_dir"]
#     engine, lock, meta_path = _get_user_engine(user["id"])

#     try:
#         orig_bytes = _dir_size(temp_path) if is_dir else os.path.getsize(temp_path)

#         def _commit_and_measure():
#             with lock:
#                 t0 = time.perf_counter()
#                 engine.commit(version, temp_path)
#                 elapsed = time.perf_counter() - t0

#                 probe_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}.svault")
#                 try:
#                     comp_bytes = _export_svault(engine, version, probe_path)
#                 finally:
#                     _safe_remove(probe_path)

#                 meta = _load_meta(meta_path)
#                 meta[version] = {
#                     "original_bytes": orig_bytes,
#                     "compressed_bytes": comp_bytes,
#                     "time_sec": round(elapsed, 2),
#                     "is_dir": is_dir,
#                 }
#                 _save_meta(meta_path, meta)
#                 return meta[version]

#         stats = await run_in_threadpool(_commit_and_measure)
#         return {"status": "ok", "version": version, **stats}
#     except Exception as e:
#         raise HTTPException(status_code=500, detail=str(e))
#     finally:
#         _safe_remove(temp_path)


# @app.post("/api/upload/abort")
# async def upload_abort(
#     upload_id: str = Form(...),
#     user: dict = Depends(get_current_user),
# ):
#     session = upload_sessions.pop(upload_id, None)
#     if session and session["user_id"] == user["id"]:
#         _safe_remove(session["path"])
#     return {"status": "aborted"}


# @app.get("/api/export/{version}")
# async def export_compressed(
#     version: str,
#     background_tasks: BackgroundTasks,
#     user: dict = Depends(get_current_user),
# ):
#     engine, lock, _ = _get_user_engine(user["id"])
#     out_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}.svault")

#     def _export():
#         with lock:
#             _export_svault(engine, version, out_path)

#     try:
#         await run_in_threadpool(_export)
#     except KeyError:
#         raise HTTPException(status_code=404, detail=f"Version '{version}' not found.")
#     except Exception as e:
#         _safe_remove(out_path)
#         raise HTTPException(status_code=500, detail=str(e))

#     background_tasks.add_task(_safe_remove, out_path)
#     return FileResponse(out_path, filename=f"{version}.svault", media_type="application/octet-stream")


# @app.get("/api/download/{version}")
# async def download_version(
#     version: str,
#     background_tasks: BackgroundTasks,
#     user: dict = Depends(get_current_user),
# ):
#     engine, lock, _ = _get_user_engine(user["id"])
#     base_name = os.path.basename(version) or "restored"
#     out_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}_{base_name}")

#     def _recompile():
#         with lock:
#             engine.recompile(version, out_path)
#             if os.path.isdir(out_path):
#                 zip_path = f"{out_path}.zip"
#                 with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
#                     for root, dirs, files in os.walk(out_path):
#                         for d in dirs:
#                             full_d = os.path.join(root, d)
#                             rel_d = os.path.relpath(full_d, out_path).replace("\\", "/") + "/"
#                             zf.writestr(rel_d, b"")
#                         for f in files:
#                             full_f = os.path.join(root, f)
#                             rel_f = os.path.relpath(full_f, out_path).replace("\\", "/")
#                             zf.write(full_f, rel_f)
#                 _safe_remove(out_path)
#                 return zip_path, f"{version}.zip"
#             return out_path, version

#     try:
#         serve_path, download_name = await run_in_threadpool(_recompile)
#     except KeyError:
#         raise HTTPException(status_code=404, detail=f"Version '{version}' not found.")
#     except Exception as e:
#         _safe_remove(out_path)
#         _safe_remove(f"{out_path}.zip")
#         raise HTTPException(status_code=500, detail=str(e))

#     background_tasks.add_task(_safe_remove, serve_path)
#     return FileResponse(serve_path, filename=download_name, media_type="application/octet-stream")


# @app.post("/api/uncompress")
# async def uncompress_svault_upload(
#     file: UploadFile = File(...),
#     user: dict = Depends(get_current_user),
# ):
#     temp_svault = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}.svault")
#     token = uuid.uuid4().hex
#     out_path = os.path.join(DOWNLOAD_DIR, f"{token}_restored")

#     try:
#         received = 0
#         exceeded = False
#         with open(temp_svault, "wb") as out:
#             while chunk := await file.read(4 * 1024 * 1024):
#                 received += len(chunk)
#                 if received > MAX_UPLOAD_BYTES:
#                     exceeded = True
#                     break
#                 out.write(chunk)

#         if exceeded:
#             raise HTTPException(
#                 status_code=413,
#                 detail=f"Archive exceeds the server limit of {MAX_UPLOAD_MB} MB.",
#             )

#         comp_bytes = os.path.getsize(temp_svault)

#         def _run_uncompress():
#             t0 = time.perf_counter()
#             info = _uncompress_svault(temp_svault, out_path)
#             return info, time.perf_counter() - t0

#         info, elapsed = await run_in_threadpool(_run_uncompress)
#         temp_registry[token] = (out_path, info["filename"], user["id"])

#         return {
#             "status": "ok",
#             "filename": info["filename"],
#             "compressed_bytes": comp_bytes,
#             "restored_bytes": info["restored_bytes"],
#             "time_sec": round(elapsed, 2),
#             "download_url": f"/api/temp-download/{token}",
#         }
#     except HTTPException:
#         _safe_remove(out_path)
#         raise
#     except Exception as e:
#         _safe_remove(out_path)
#         raise HTTPException(status_code=400, detail=str(e))
#     finally:
#         _safe_remove(temp_svault)


# @app.get("/api/temp-download/{token}")
# async def serve_temp_download(
#     token: str,
#     background_tasks: BackgroundTasks,
#     user: dict = Depends(get_current_user),
# ):
#     entry = temp_registry.get(token)
#     if not entry or entry[2] != user["id"] or not os.path.exists(entry[0]):
#         raise HTTPException(status_code=404, detail="Download link expired or unauthorized.")
#     temp_registry.pop(token, None)
#     path, filename, _ = entry
#     background_tasks.add_task(_safe_remove, path)
#     return FileResponse(path, filename=filename, media_type="application/octet-stream")


# @app.delete("/api/version/{version}")
# async def delete_version(version: str, user: dict = Depends(get_current_user)):
#     engine, lock, meta_path = _get_user_engine(user["id"])

#     def _delete():
#         with lock:
#             engine.delete_version(version, run_gc=True)
#             meta = _load_meta(meta_path)
#             meta.pop(version, None)
#             _save_meta(meta_path, meta)

#     try:
#         await run_in_threadpool(_delete)
#         return {"status": "deleted", "version": version}
#     except KeyError:
#         raise HTTPException(status_code=404, detail=f"Version '{version}' not found.")


# if os.path.isdir(DIST_DIR):
#     app.mount("/", StaticFiles(directory=DIST_DIR, html=True), name="frontend")



import os
import json
import time
import uuid
import shutil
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
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.concurrency import run_in_threadpool

from engine import SplitVaultEngine
from media_pipeline import (
    preprocess_target,
    restore_lossless_file,
    restore_lossless_bytes,
)

# --- Configuration ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("SPLITVAULT_DATA_DIR", os.path.join(BASE_DIR, "web_vault_data"))
VAULT_DIR = os.path.join(DATA_DIR, "vault")
UPLOAD_DIR = os.path.join(DATA_DIR, "temp_uploads")
DOWNLOAD_DIR = os.path.join(DATA_DIR, "temp_downloads")
META_PATH = os.path.join(VAULT_DIR, "web_meta.json")
STATS_PATH = os.path.join(DATA_DIR, "site_stats.json")
DIST_DIR = os.path.join(BASE_DIR, "frontend", "dist")

MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "100"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

app = FastAPI(title="SplitVault Server")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

for d in (DATA_DIR, VAULT_DIR, UPLOAD_DIR, DOWNLOAD_DIR):
    os.makedirs(d, exist_ok=True)

app = FastAPI(title="SplitVault Server")
engine = SplitVaultEngine(vault_dir=VAULT_DIR)
db_lock = threading.Lock()
upload_sessions: dict[str, dict] = {}
temp_registry: dict[str, tuple[str, str]] = {}  # token -> (path, filename)


# --- Helpers ---
def _safe_remove(path: str):
    if not os.path.exists(path):
        return
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            os.remove(path)
    except OSError:
        pass


def _safe_join(base_dir: str, rel_path: str) -> str:
    clean = rel_path.replace("\\", "/").lstrip("/")
    parts = [p for p in clean.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"Unsafe relative path: {rel_path}")
    base_abs = os.path.abspath(base_dir)
    target = os.path.abspath(os.path.join(base_abs, *parts))
    if not target.startswith(base_abs + os.sep):
        raise ValueError(f"Path escapes staging directory: {rel_path}")
    return target


def _dir_size(path: str) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            total += os.path.getsize(os.path.join(root, f))
    return total


def _apply_ext(filename: str, new_ext: str | None) -> str:
    if not new_ext:
        return filename
    stem, _ = os.path.splitext(filename)
    return f"{stem}{new_ext}"


def _load_meta() -> dict:
    if os.path.exists(META_PATH):
        try:
            with open(META_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def _save_meta(meta: dict):
    with open(META_PATH, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)

def _load_visits() -> int:
    if os.path.exists(STATS_PATH):
        try:
            with open(STATS_PATH, "r", encoding="utf-8") as f:
                return int(json.load(f).get("visits", 0))
        except Exception:
            return 0
    return 0


def _increment_visits() -> int:
    count = _load_visits() + 1
    with open(STATS_PATH, "w", encoding="utf-8") as f:
        json.dump({"visits": count}, f)
    return count

# --- Vault Helpers ---
def _export_svault(
    version: str,
    out_svault_path: str,
    transforms: dict[str, str] | None = None,
    download_ext: str | None = None,
) -> int:
    dctx = zstd.ZstdDecompressor()
    cctx = zstd.ZstdCompressor(level=10, threads=engine.workers)

    with sqlite3.connect(engine.vault_db_path) as v_conn:
        row = v_conn.execute(
            "SELECT encrypted_data FROM manifests WHERE version = ?", (version,)
        ).fetchone()
        if not row:
            raise KeyError(f"Version '{version}' not found.")
        manifest = json.loads(dctx.decompress(engine.fernet.decrypt(row[0])).decode("utf-8"))

    recipes = (
        [f["recipe"] for f in manifest["files"]]
        if manifest.get("type") == "dir"
        else [manifest["recipe"]]
    )

    needed_main, needed_res = set(), set()
    for recipe in recipes:
        for h, dest in recipe:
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

    extra_meta = {}
    if transforms:
        extra_meta["transforms"] = transforms
    if download_ext:
        extra_meta["download_ext"] = download_ext

    with zipfile.ZipFile(out_svault_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(
            "manifest.zst",
            cctx.compress(json.dumps(manifest, separators=(",", ":")).encode("utf-8")),
        )
        if extra_meta:
            zf.writestr("media_meta.json", json.dumps(extra_meta, separators=(",", ":")).encode("utf-8"))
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

    with zipfile.ZipFile(svault_path, "r") as zf:
        names = set(zf.namelist())
        if "manifest.zst" not in names:
            raise ValueError("Invalid .svault file: missing manifest.")

        manifest = json.loads(dctx.decompress(zf.read("manifest.zst")).decode("utf-8"))
        media_meta = json.loads(zf.read("media_meta.json").decode("utf-8")) if "media_meta.json" in names else {}
        transforms: dict[str, str] = media_meta.get("transforms", {})
        download_ext: str | None = media_meta.get("download_ext")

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

    def read_chunk(h: str, dest: str) -> bytes:
        if dest == "e":
            off, ln = res_index[h]
            return res_bin[off : off + ln]
        off, ln = main_index[h]
        return main_pack[off : off + ln]

    m_type = manifest.get("type", "file")
    restored_bytes = 0

    if m_type == "file":
        verify_merkle = hashlib.sha256()
        with open(out_file_path, "wb", buffering=8 * 1024 * 1024) as out:
            for h, dest in manifest["recipe"]:
                chunk = read_chunk(h, dest)
                out.write(chunk)
                verify_merkle.update(hashlib.sha256(chunk).digest())

        if verify_merkle.hexdigest() != manifest["merkle_root"]:
            raise ValueError("CRITICAL: Merkle Root mismatch! Archive may be corrupted.")

        if "." in transforms:
            restore_lossless_file(out_file_path, transforms["."])

        restored_bytes = os.path.getsize(out_file_path)
        fname = _apply_ext(manifest.get("version", "restored_file"), download_ext)
        return {"filename": fname, "restored_bytes": restored_bytes}

    folder_merkle = hashlib.sha256()
    with zipfile.ZipFile(out_file_path, "w", compression=zipfile.ZIP_STORED) as out_zip:
        for rel_dir in manifest.get("dirs", []):
            out_zip.writestr(rel_dir.rstrip("/") + "/", b"")

        for f_entry in manifest["files"]:
            rel_path = f_entry["path"]
            file_merkle = hashlib.sha256()
            buf = bytearray()
            for h, dest in f_entry["recipe"]:
                chunk = read_chunk(h, dest)
                buf.extend(chunk)
                file_merkle.update(hashlib.sha256(chunk).digest())

            if file_merkle.hexdigest() != f_entry["merkle_root"]:
                raise ValueError(f"CRITICAL: Merkle Root mismatch on '{rel_path}'!")

            raw_bytes = bytes(buf)
            if rel_path in transforms:
                raw_bytes = restore_lossless_bytes(raw_bytes, transforms[rel_path], DOWNLOAD_DIR, uuid.uuid4().hex)

            restored_bytes += len(raw_bytes)
            out_zip.writestr(rel_path, raw_bytes)
            folder_merkle.update(f"{rel_path}:{f_entry['merkle_root']}\n".encode("utf-8"))

    if folder_merkle.hexdigest() != manifest["merkle_root"]:
        raise ValueError("CRITICAL: Folder Merkle Root mismatch!")

    base_name = manifest.get("version", "restored_folder")
    if not base_name.lower().endswith(".zip"):
        base_name = f"{base_name}.zip"
    return {"filename": base_name, "restored_bytes": restored_bytes}


# --- Vault Endpoints ---
@app.post("/api/visit")
async def record_visit():
    with db_lock:
        visits = _increment_visits()
    return {"visits": visits}


@app.get("/api/status")
async def get_status():
    with db_lock:
        versions = engine.list_versions()
        meta = _load_meta()
        visits = _load_visits()
        main_bytes = os.path.getsize(engine.main_db_path)
        vault_bytes = os.path.getsize(engine.vault_db_path)

    items = [
        {
            "version": v,
            "original_bytes": meta.get(v, {}).get("original_bytes"),
            "compressed_bytes": meta.get(v, {}).get("compressed_bytes"),
            "time_sec": meta.get(v, {}).get("time_sec"),
            "is_dir": meta.get(v, {}).get("is_dir", False),
            "mode": meta.get(v, {}).get("mode", "lossless"),
        }
        for v in versions
    ]
    return {
        "versions": items,
        "main_store_bytes": main_bytes,
        "private_vault_bytes": vault_bytes,
        "workers": engine.workers,
        "max_upload_mb": MAX_UPLOAD_MB,
        "visits": visits,
    }

@app.get("/api/status")
async def get_status():
    with db_lock:
        versions = engine.list_versions()
        meta = _load_meta()
        main_bytes = os.path.getsize(engine.main_db_path)
        vault_bytes = os.path.getsize(engine.vault_db_path)

    items = [
        {
            "version": v,
            "original_bytes": meta.get(v, {}).get("original_bytes"),
            "compressed_bytes": meta.get(v, {}).get("compressed_bytes"),
            "time_sec": meta.get(v, {}).get("time_sec"),
            "is_dir": meta.get(v, {}).get("is_dir", False),
            "mode": meta.get(v, {}).get("mode", "lossless"),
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
    filename: str = Form(""),
    is_dir: bool = Form(False),
    mode: str = Form("lossless"),
):
    version = version.strip()
    if not version:
        raise HTTPException(status_code=400, detail="Version tag cannot be empty.")
    mode = "compact" if mode == "compact" else "lossless"

    upload_id = uuid.uuid4().hex
    if is_dir:
        temp_path = os.path.join(UPLOAD_DIR, f"{upload_id}_dir")
        os.makedirs(temp_path, exist_ok=True)
    else:
        temp_path = os.path.join(UPLOAD_DIR, f"{upload_id}_{os.path.basename(filename or version)}")
        open(temp_path, "wb").close()

    upload_sessions[upload_id] = {
        "path": temp_path,
        "version": version,
        "is_dir": is_dir,
        "mode": mode,
        "total_bytes": 0,
    }
    return {"upload_id": upload_id}


@app.post("/api/upload/chunk")
async def upload_chunk(
    upload_id: str = Form(...),
    rel_path: str = Form(""),
    chunk: UploadFile = File(...),
):
    session = upload_sessions.get(upload_id)
    if not session:
        raise HTTPException(status_code=404, detail="Upload session not found.")

    if session["is_dir"]:
        try:
            target_path = _safe_join(session["path"], rel_path or chunk.filename or "file")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
    else:
        target_path = session["path"]

    exceeded = False
    with open(target_path, "ab") as out:
        while data := await chunk.read(4 * 1024 * 1024):
            session["total_bytes"] += len(data)
            if session["total_bytes"] > MAX_UPLOAD_BYTES:
                exceeded = True
                break
            out.write(data)

    if exceeded:
        upload_sessions.pop(upload_id, None)
        _safe_remove(session["path"])
        raise HTTPException(
            status_code=413,
            detail=f"Upload exceeds the server limit of {MAX_UPLOAD_MB} MB.",
        )

    return {"status": "ok"}


@app.post("/api/upload/complete")
async def upload_complete(upload_id: str = Form(...)):
    session = upload_sessions.pop(upload_id, None)
    if not session:
        raise HTTPException(status_code=404, detail="Upload session not found.")

    temp_path = session["path"]
    version = session["version"]
    is_dir = session["is_dir"]
    mode = session["mode"]

    processed_path = temp_path
    try:
        orig_bytes = _dir_size(temp_path) if is_dir else os.path.getsize(temp_path)

        def _commit_and_measure():
            nonlocal processed_path
            t0 = time.perf_counter()
            processed_path, transforms, new_ext = preprocess_target(temp_path, is_dir, mode)

            with db_lock:
                engine.commit(version, processed_path)
                elapsed = time.perf_counter() - t0

                probe_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}.svault")
                try:
                    comp_bytes = _export_svault(version, probe_path, transforms, new_ext)
                finally:
                    _safe_remove(probe_path)

                meta = _load_meta()
                meta[version] = {
                    "original_bytes": orig_bytes,
                    "compressed_bytes": comp_bytes,
                    "time_sec": round(elapsed, 2),
                    "is_dir": is_dir,
                    "mode": mode,
                    "transforms": transforms,
                    "download_ext": new_ext,
                }
                _save_meta(meta)
                return meta[version]

        stats = await run_in_threadpool(_commit_and_measure)
        return {"status": "ok", "version": version, **stats}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        _safe_remove(temp_path)
        if processed_path != temp_path:
            _safe_remove(processed_path)


@app.post("/api/upload/abort")
async def upload_abort(upload_id: str = Form(...)):
    session = upload_sessions.pop(upload_id, None)
    if session:
        _safe_remove(session["path"])
    return {"status": "aborted"}


@app.get("/api/export/{version}")
async def export_compressed(version: str, background_tasks: BackgroundTasks):
    out_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}.svault")

    def _export():
        with db_lock:
            m = _load_meta().get(version, {})
            _export_svault(version, out_path, m.get("transforms"), m.get("download_ext"))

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
async def download_version(version: str, background_tasks: BackgroundTasks):
    base_name = os.path.basename(version) or "restored"
    out_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}_{base_name}")

    def _recompile():
        with db_lock:
            m = _load_meta().get(version, {})
            transforms: dict[str, str] = m.get("transforms", {})
            download_ext: str | None = m.get("download_ext")

            engine.recompile(version, out_path)
            if os.path.isdir(out_path):
                for rel_path, tag in transforms.items():
                    target = os.path.join(out_path, *rel_path.split("/"))
                    if os.path.exists(target):
                        restore_lossless_file(target, tag)

                zip_path = f"{out_path}.zip"
                with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
                    for root, dirs, files in os.walk(out_path):
                        for d in dirs:
                            full_d = os.path.join(root, d)
                            rel_d = os.path.relpath(full_d, out_path).replace("\\", "/") + "/"
                            zf.writestr(rel_d, b"")
                        for f in files:
                            full_f = os.path.join(root, f)
                            rel_f = os.path.relpath(full_f, out_path).replace("\\", "/")
                            zf.write(full_f, rel_f)
                _safe_remove(out_path)
                return zip_path, f"{version}.zip"

            if "." in transforms:
                restore_lossless_file(out_path, transforms["."])
            return out_path, _apply_ext(version, download_ext)

    try:
        serve_path, download_name = await run_in_threadpool(_recompile)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Version '{version}' not found.")
    except Exception as e:
        _safe_remove(out_path)
        _safe_remove(f"{out_path}.zip")
        raise HTTPException(status_code=500, detail=str(e))

    background_tasks.add_task(_safe_remove, serve_path)
    return FileResponse(serve_path, filename=download_name, media_type="application/octet-stream")


@app.post("/api/uncompress")
async def uncompress_svault_upload(file: UploadFile = File(...)):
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
        temp_registry[token] = (out_path, info["filename"])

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
async def serve_temp_download(token: str, background_tasks: BackgroundTasks):
    entry = temp_registry.pop(token, None)
    if not entry or not os.path.exists(entry[0]):
        raise HTTPException(status_code=404, detail="Download link expired or not found.")
    path, filename = entry
    background_tasks.add_task(_safe_remove, path)
    return FileResponse(path, filename=filename, media_type="application/octet-stream")


@app.delete("/api/version/{version}")
async def delete_version(version: str):
    def _delete():
        with db_lock:
            engine.delete_version(version, run_gc=True)
            meta = _load_meta()
            meta.pop(version, None)
            _save_meta(meta)

    try:
        await run_in_threadpool(_delete)
        return {"status": "deleted", "version": version}
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Version '{version}' not found.")


if os.path.isdir(DIST_DIR):
    app.mount("/", StaticFiles(directory=DIST_DIR, html=True), name="frontend")