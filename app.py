import os
import json
import time
import uuid
import sqlite3
import hashlib
import zipfile
import threading
import zstandard as zstd
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, BackgroundTasks
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.concurrency import run_in_threadpool

from engine import SplitVaultEngine

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VAULT_DIR = os.path.join(BASE_DIR, "web_vault_data")
UPLOAD_DIR = os.path.join(BASE_DIR, "temp_uploads")
DOWNLOAD_DIR = os.path.join(BASE_DIR, "temp_downloads")
DIST_DIR = os.path.join(BASE_DIR, "frontend", "dist")
META_PATH = os.path.join(VAULT_DIR, "web_meta.json")

os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

app = FastAPI(title="SplitVault Web")
engine = SplitVaultEngine(vault_dir=VAULT_DIR)
db_lock = threading.Lock()
temp_registry: dict[str, tuple[str, str]] = {}


def _safe_remove(path: str):
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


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


def _export_svault(version: str, out_svault_path: str) -> int:
    """Exports a single version as a portable, self-contained .svault archive."""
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

    needed_main = set()
    needed_res = set()
    for h, dest in manifest["recipe"]:
        (needed_res if dest == "e" else needed_main).add(h)

    main_buf = bytearray()
    main_index = {}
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

    res_buf = bytearray()
    res_index = {}
    if needed_res:
        with sqlite3.connect(engine.vault_db_path) as v_conn:
            for h in needed_res:
                chunk = v_conn.execute(
                    "SELECT data FROM residuals WHERE chunk_hash = ?", (h,)
                ).fetchone()[0]
                res_index[h] = [len(res_buf), len(chunk)]
                res_buf.extend(chunk)

    with zipfile.ZipFile(out_svault_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("manifest.zst", cctx.compress(json.dumps(manifest, separators=(",", ":")).encode("utf-8")))
        if main_index:
            zf.writestr("main_index.zst", cctx.compress(json.dumps(main_index, separators=(",", ":")).encode("utf-8")))
            zf.writestr("main_pack.zst", cctx.compress(bytes(main_buf)))
        if res_index:
            zf.writestr("res_index.zst", cctx.compress(json.dumps(res_index, separators=(",", ":")).encode("utf-8")))
            zf.writestr("residuals.bin", bytes(res_buf))

    return os.path.getsize(out_svault_path)


def _uncompress_svault(svault_path: str, out_file_path: str) -> dict:
    """Decompresses a .svault archive and verifies its SHA-256 Merkle Root."""
    dctx = zstd.ZstdDecompressor()
    verify_merkle = hashlib.sha256()
    restored_bytes = 0

    with zipfile.ZipFile(svault_path, "r") as zf:
        names = set(zf.namelist())
        if "manifest.zst" not in names:
            raise ValueError("Invalid .svault file: missing manifest.")

        manifest = json.loads(dctx.decompress(zf.read("manifest.zst")).decode("utf-8"))
        main_index = json.loads(dctx.decompress(zf.read("main_index.zst")).decode("utf-8")) if "main_index.zst" in names else {}
        main_pack = dctx.decompress(zf.read("main_pack.zst")) if "main_pack.zst" in names else b""
        res_index = json.loads(dctx.decompress(zf.read("res_index.zst")).decode("utf-8")) if "res_index.zst" in names else {}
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


@app.get("/api/status")
async def get_status():
    with db_lock:
        versions = engine.list_versions()
        meta = _load_meta()
        main_bytes = os.path.getsize(engine.main_db_path)
        vault_bytes = os.path.getsize(engine.vault_db_path)

    items = []
    for v in versions:
        m = meta.get(v, {})
        orig_bytes = m.get("original_bytes")
        if orig_bytes is None and m.get("original_mb") is not None:
            orig_bytes = int(m["original_mb"] * 1024 * 1024)

        comp_bytes = m.get("compressed_bytes")
        if comp_bytes is None and m.get("compressed_mb") is not None:
            comp_bytes = int(m["compressed_mb"] * 1024 * 1024)

        items.append({
            "version": v,
            "original_bytes": orig_bytes,
            "compressed_bytes": comp_bytes,
            "time_sec": m.get("time_sec"),
        })

    return {
        "versions": items,
        "main_store_bytes": main_bytes,
        "private_vault_bytes": vault_bytes,
        "workers": engine.workers,
    }


@app.post("/api/upload")
async def upload_file(version: str = Form(...), file: UploadFile = File(...)):
    version = version.strip()
    if not version:
        raise HTTPException(status_code=400, detail="Version tag cannot be empty.")

    temp_name = f"{uuid.uuid4().hex}_{os.path.basename(file.filename)}"
    temp_path = os.path.join(UPLOAD_DIR, temp_name)

    try:
        with open(temp_path, "wb") as out:
            while chunk := await file.read(4 * 1024 * 1024):
                out.write(chunk)

        orig_bytes = os.path.getsize(temp_path)

        def _commit_and_measure():
            with db_lock:
                t0 = time.perf_counter()
                engine.commit(version, temp_path)
                elapsed = time.perf_counter() - t0

                probe_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}.svault")
                try:
                    comp_bytes = _export_svault(version, probe_path)
                finally:
                    _safe_remove(probe_path)

                meta = _load_meta()
                meta[version] = {
                    "original_bytes": orig_bytes,
                    "compressed_bytes": comp_bytes,
                    "time_sec": round(elapsed, 2),
                }
                _save_meta(meta)
                return meta[version]

        stats = await run_in_threadpool(_commit_and_measure)
        return {"status": "ok", "version": version, **stats}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        _safe_remove(temp_path)


@app.get("/api/export/{version}")
async def export_compressed(version: str, background_tasks: BackgroundTasks):
    out_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}.svault")

    def _export():
        with db_lock:
            _export_svault(version, out_path)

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
    out_path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}_{os.path.basename(version)}")

    def _recompile():
        with db_lock:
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
async def uncompress_svault_upload(file: UploadFile = File(...)):
    temp_svault = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}.svault")
    token = uuid.uuid4().hex
    out_path = os.path.join(DOWNLOAD_DIR, f"{token}_restored")

    try:
        with open(temp_svault, "wb") as out:
            while chunk := await file.read(4 * 1024 * 1024):
                out.write(chunk)

        comp_bytes = os.path.getsize(temp_svault)

        def _run_uncompress():
            t0 = time.perf_counter()
            info = _uncompress_svault(temp_svault, out_path)
            elapsed = time.perf_counter() - t0
            return info, elapsed

        info, elapsed = await run_in_threadpool(_run_uncompress)
        filename = info["filename"]
        temp_registry[token] = (out_path, filename)

        return {
            "status": "ok",
            "filename": filename,
            "compressed_bytes": comp_bytes,
            "restored_bytes": info["restored_bytes"],
            "time_sec": round(elapsed, 2),
            "download_url": f"/api/temp-download/{token}",
        }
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
    """Deletes a version and automatically runs Garbage Collection + VACUUM."""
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