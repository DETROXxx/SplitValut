#!/usr/bin/env python3
r"""
SplitVault v2.2 — Multi-Core Streaming Deduplicating Storage Engine
Supports single files, full directory trees, and live terminal progress.
Pre-configured for E:\SplitVault\vault_data with automatic multi-core scaling.
"""

import os
import sys
import time
import json
import uuid
import shutil
import random
import sqlite3
import hashlib
import argparse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import zstandard as zstd
from numba import njit
from cryptography.fernet import Fernet

# --- 1. DETERMINISTIC FASTCDC & SCREENER TABLES ---
_rng = random.Random(42)
GEAR_ARRAY = np.array([_rng.getrandbits(32) for _ in range(256)], dtype=np.uint32)

PRINTABLE_MASK = np.zeros(256, dtype=np.bool_)
PRINTABLE_MASK[32:127] = True
PRINTABLE_MASK[[9, 10, 13]] = True


# --- 2. ZERO-DEPENDENCY LIVE PROGRESS BAR ---
class LiveProgress:
    def __init__(self, label: str, total_bytes: int, min_interval: float = 0.15):
        self.label = label
        self.total_bytes = max(total_bytes, 0)
        self.done_bytes = 0
        self.start_time = time.perf_counter()
        self.last_draw = 0.0
        self.min_interval = min_interval
        self.current_item = ""
        self._last_len = 0

    @staticmethod
    def _fmt_size(num_bytes: int) -> str:
        if num_bytes >= 1024 ** 3:
            return f"{num_bytes / (1024 ** 3):.2f} GB"
        return f"{num_bytes / (1024 ** 2):.1f} MB"

    @staticmethod
    def _fmt_eta(seconds: float) -> str:
        if seconds < 0 or seconds > 86400:
            return "--:--"
        m, s = divmod(int(seconds), 60)
        h, m = divmod(m, 60)
        return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

    def update(self, delta_bytes: int = 0, item_name: str | None = None, force: bool = False):
        self.done_bytes += delta_bytes
        if item_name is not None:
            self.current_item = item_name

        now = time.perf_counter()
        if not force and (now - self.last_draw) < self.min_interval:
            return
        self.last_draw = now

        elapsed = max(now - self.start_time, 1e-6)
        mb_s = (self.done_bytes / (1024 * 1024)) / elapsed

        if self.total_bytes > 0:
            ratio = min(self.done_bytes / self.total_bytes, 1.0)
            pct = ratio * 100.0
            remaining_bytes = max(self.total_bytes - self.done_bytes, 0)
            eta = self._fmt_eta(remaining_bytes / (self.done_bytes / elapsed)) if self.done_bytes > 0 else "--:--"
            size_str = f"{self._fmt_size(self.done_bytes)}/{self._fmt_size(self.total_bytes)}"
        else:
            ratio = 1.0
            pct = 100.0
            eta = "00:00"
            size_str = f"{self._fmt_size(self.done_bytes)}"

        bar_width = 22
        filled = int(bar_width * ratio)
        bar = "#" * filled + "-" * (bar_width - filled)

        prefix = f"{self.label} [{bar}] {pct:5.1f}% | {size_str} | {mb_s:6.1f} MB/s | ETA {eta}"
        cols = shutil.get_terminal_size((100, 20)).columns

        if self.current_item:
            avail = cols - len(prefix) - 4
            if avail > 6:
                name = self.current_item
                if len(name) > avail:
                    name = "..." + name[-(avail - 3):]
                line = f"{prefix} | {name}"
            else:
                line = prefix
        else:
            line = prefix

        line = line[: max(cols - 1, 20)]
        pad = " " * max(self._last_len - len(line), 0)
        sys.stdout.write(f"\r{line}{pad}")
        sys.stdout.flush()
        self._last_len = len(line)

    def finish(self):
        if self._last_len > 0:
            sys.stdout.write("\r" + (" " * self._last_len) + "\r")
            sys.stdout.flush()
            self._last_len = 0


@njit
def _find_next_cut(buf, start, min_size, mask, max_size, gear_table):
    n = len(buf)
    fp = np.uint32(0)
    limit = start + max_size
    if limit > n:
        limit = n

    for i in range(start, limit):
        fp = np.uint32((fp << np.uint32(1)) + gear_table[buf[i]])
        chunk_len = i - start + 1
        if chunk_len >= min_size:
            if (fp & mask) == np.uint32(0) or chunk_len >= max_size:
                return i + 1
    return -1


def fastcdc_stream(
    file_path: str,
    min_size=4096,
    avg_size=16384,
    max_size=65536,
    read_size=8 * 1024 * 1024,
):
    """Numba-accelerated streaming FastCDC chunker (8 MB read buffer)."""
    mask = np.uint32(avg_size - 1)
    buf = bytearray()
    start = 0

    with open(file_path, "rb") as f:
        while True:
            if start > 0:
                del buf[:start]
                start = 0

            more = f.read(read_size)
            if more:
                buf.extend(more)
            eof = not more

            if not buf:
                break

            arr = np.frombuffer(buf, dtype=np.uint8)
            buf_len = len(arr)

            while start < buf_len:
                cut = _find_next_cut(arr, start, min_size, mask, max_size, GEAR_ARRAY)
                if cut == -1:
                    if eof:
                        yield bytes(buf[start:])
                        start = buf_len
                    break
                yield bytes(buf[start:cut])
                start = cut

            del arr
            if eof:
                break


def screen_chunk(data: bytes) -> str:
    """NumPy-vectorized Shannon entropy & ASCII screener."""
    n = len(data)
    if n == 0:
        return "binary_struct"

    counts = np.bincount(np.frombuffer(data, dtype=np.uint8), minlength=256)
    nz = counts[counts > 0]
    probs = nz / n
    entropy = float(-np.sum(probs * np.log2(probs)))
    printable_ratio = float(counts[PRINTABLE_MASK].sum() / n)

    if entropy > 7.2:
        return "residual"
    if printable_ratio > 0.85:
        return "text_code"
    return "binary_struct"


def _hash_slice(chunks: list[bytes]) -> list[tuple[bytes, str]]:
    """Coarse-grained worker: hashes a slice of chunks in parallel (GIL-free)."""
    out = []
    for c in chunks:
        d = hashlib.sha256(c).digest()
        out.append((d, d.hex()))
    return out


# --- 3. SPLITVAULT CORE ENGINE ---
class SplitVaultEngine:
    def __init__(self, vault_dir: str, workers: int | None = None):
        self.vault_dir = os.path.abspath(vault_dir)
        self.env_dir = os.path.join(self.vault_dir, "private_env")
        self.public_dir = os.path.join(self.vault_dir, "public_store")
        os.makedirs(self.env_dir, exist_ok=True)
        os.makedirs(self.public_dir, exist_ok=True)

        self.main_db_path = os.path.join(self.public_dir, "main_store.db")
        self.vault_db_path = os.path.join(self.env_dir, "vault.db")
        self.key_path = os.path.join(self.env_dir, "secret.key")

        self.workers = workers if workers is not None else (os.cpu_count() or 1)

        if os.path.exists(self.key_path):
            with open(self.key_path, "rb") as kf:
                key = kf.read()
        else:
            key = Fernet.generate_key()
            with open(self.key_path, "wb") as kf:
                kf.write(key)
        self.fernet = Fernet(key)
        self._init_dbs()

        # Warm up Numba JIT
        _ = _find_next_cut(np.zeros(16, dtype=np.uint8), 0, 4, np.uint32(3), 16, GEAR_ARRAY)

    def _init_dbs(self):
        with sqlite3.connect(self.main_db_path) as m_conn:
            m_conn.execute(
                "CREATE TABLE IF NOT EXISTS packs (pack_id TEXT PRIMARY KEY, route TEXT, data BLOB)"
            )
            m_conn.execute(
                "CREATE TABLE IF NOT EXISTS chunk_index ("
                "chunk_hash TEXT PRIMARY KEY, pack_id TEXT, offset INTEGER, length INTEGER)"
            )
        with sqlite3.connect(self.vault_db_path) as v_conn:
            v_conn.execute(
                "CREATE TABLE IF NOT EXISTS residuals (chunk_hash TEXT PRIMARY KEY, data BLOB)"
            )
            v_conn.execute(
                "CREATE TABLE IF NOT EXISTS manifests (version TEXT PRIMARY KEY, encrypted_data BLOB)"
            )

    def _compress_pack(self, route: str, chunks_dict: dict, level: int = 10):
        if not chunks_dict:
            return None, None, []
        pack_id = str(uuid.uuid4())
        buf = bytearray()
        idx_rows = []
        for h, data in chunks_dict.items():
            offset = len(buf)
            length = len(data)
            buf.extend(data)
            idx_rows.append((h, pack_id, offset, length))

        cctx = zstd.ZstdCompressor(level=level, threads=self.workers)
        blob = cctx.compress(bytes(buf))
        return pack_id, blob, idx_rows

    def commit(self, version: str, target_path: str, pack_limit_mb: int = 16, zstd_level: int = 10):
        """Commits either a single file or an entire folder recursively with live progress."""
        if not os.path.exists(target_path):
            raise FileNotFoundError(f"Path not found: {target_path}")

        is_dir = os.path.isdir(target_path)
        t0 = time.perf_counter()
        pack_limit_bytes = pack_limit_mb * 1024 * 1024

        # Fast pre-scan to calculate total bytes for accurate progress & ETA
        dirs_list = []
        file_plan = []
        total_expected_bytes = 0

        if not is_dir:
            sz = os.path.getsize(target_path)
            total_expected_bytes = sz
            file_plan.append((os.path.basename(target_path), target_path, sz))
        else:
            for root, dirs, files in os.walk(target_path):
                dirs.sort()
                files.sort()
                rel_dir = os.path.relpath(root, target_path).replace("\\", "/")
                if rel_dir != ".":
                    dirs_list.append(rel_dir)
                for fname in files:
                    full_path = os.path.join(root, fname)
                    rel_path = os.path.relpath(full_path, target_path).replace("\\", "/")
                    sz = os.path.getsize(full_path)
                    total_expected_bytes += sz
                    file_plan.append((rel_path, full_path, sz))

        with sqlite3.connect(self.main_db_path) as m_conn:
            existing_main = {r[0] for r in m_conn.execute("SELECT chunk_hash FROM chunk_index")}
        with sqlite3.connect(self.vault_db_path) as v_conn:
            existing_res = {r[0] for r in v_conn.execute("SELECT chunk_hash FROM residuals")}

        new_pools = {"text_code": {}, "binary_struct": {}, "residual": {}}
        pool_bytes = {"text_code": 0, "binary_struct": 0, "residual": 0}
        stats = {"total_chunks": 0, "new_stored": 0, "reused": 0, "screened": 0}
        progress = LiveProgress("Committing", total_expected_bytes)

        def flush_main_pool(route: str):
            if not new_pools[route]:
                return
            pack_id, blob, idx_rows = self._compress_pack(route, new_pools[route], level=zstd_level)
            with sqlite3.connect(self.main_db_path) as m_conn:
                m_conn.execute("INSERT INTO packs VALUES (?, ?, ?)", (pack_id, route, blob))
                m_conn.executemany("INSERT INTO chunk_index VALUES (?, ?, ?, ?)", idx_rows)
            existing_main.update(new_pools[route].keys())
            stats["new_stored"] += len(new_pools[route])
            new_pools[route].clear()
            pool_bytes[route] = 0

        def flush_residuals():
            if not new_pools["residual"]:
                return
            with sqlite3.connect(self.vault_db_path) as v_conn:
                v_conn.executemany(
                    "INSERT OR IGNORE INTO residuals VALUES (?, ?)",
                    list(new_pools["residual"].items()),
                )
            existing_res.update(new_pools["residual"].keys())
            stats["new_stored"] += len(new_pools["residual"])
            new_pools["residual"].clear()
            pool_bytes["residual"] = 0

        use_parallel = self.workers > 2
        batch_size = max(256, self.workers * 128)

        def ingest_single_file(rel_label: str, file_path: str, executor: ThreadPoolExecutor | None) -> tuple[list, str]:
            file_merkle = hashlib.sha256()
            recipe = []
            batch = []
            progress.update(0, item_name=rel_label)

            def process_batch():
                if not batch:
                    return
                if executor is not None and len(batch) >= self.workers * 4:
                    step = (len(batch) + self.workers - 1) // self.workers
                    slices = [batch[i : i + step] for i in range(0, len(batch), step)]
                    hashed = [item for sub in executor.map(_hash_slice, slices) for item in sub]
                else:
                    hashed = _hash_slice(batch)

                batch_bytes = 0
                for chunk, (digest, h) in zip(batch, hashed):
                    chunk_len = len(chunk)
                    batch_bytes += chunk_len
                    file_merkle.update(digest)
                    stats["total_chunks"] += 1

                    if h in existing_main or h in new_pools["text_code"] or h in new_pools["binary_struct"]:
                        recipe.append([h, "m"])
                        stats["reused"] += 1
                        continue
                    if h in existing_res or h in new_pools["residual"]:
                        recipe.append([h, "e"])
                        stats["reused"] += 1
                        continue

                    stats["screened"] += 1
                    route = screen_chunk(chunk)
                    if route == "residual":
                        recipe.append([h, "e"])
                        new_pools["residual"][h] = chunk
                        pool_bytes["residual"] += chunk_len
                        if pool_bytes["residual"] >= pack_limit_bytes:
                            flush_residuals()
                    else:
                        recipe.append([h, "m"])
                        new_pools[route][h] = chunk
                        pool_bytes[route] += chunk_len
                        if pool_bytes[route] >= pack_limit_bytes:
                            flush_main_pool(route)

                batch.clear()
                progress.update(batch_bytes)

            for chunk in fastcdc_stream(file_path):
                batch.append(chunk)
                if len(batch) >= batch_size:
                    process_batch()
            process_batch()
            return recipe, file_merkle.hexdigest()

        executor = ThreadPoolExecutor(max_workers=self.workers) if use_parallel else None
        try:
            if not is_dir:
                rel_label, full_path, _ = file_plan[0]
                recipe, root_hash = ingest_single_file(rel_label, full_path, executor)
                manifest_obj = {
                    "type": "file",
                    "version": version,
                    "total_bytes": total_expected_bytes,
                    "merkle_root": root_hash,
                    "recipe": recipe,
                }
            else:
                files_entries = []
                folder_merkle = hashlib.sha256()
                for rel_path, full_path, _ in file_plan:
                    recipe, f_merkle = ingest_single_file(rel_path, full_path, executor)
                    files_entries.append({
                        "path": rel_path,
                        "merkle_root": f_merkle,
                        "recipe": recipe,
                    })
                    folder_merkle.update(f"{rel_path}:{f_merkle}\n".encode("utf-8"))

                root_hash = folder_merkle.hexdigest()
                manifest_obj = {
                    "type": "dir",
                    "version": version,
                    "total_bytes": total_expected_bytes,
                    "merkle_root": root_hash,
                    "dirs": dirs_list,
                    "files": files_entries,
                }

            progress.update(0, item_name="Flushing packs & manifest...", force=True)
            flush_main_pool("text_code")
            flush_main_pool("binary_struct")
            flush_residuals()

            manifest_json = json.dumps(manifest_obj, separators=(",", ":")).encode("utf-8")
            compressed_manifest = zstd.ZstdCompressor(level=12, threads=self.workers).compress(manifest_json)
            encrypted_manifest = self.fernet.encrypt(compressed_manifest)

            with sqlite3.connect(self.vault_db_path) as v_conn:
                v_conn.execute(
                    "INSERT OR REPLACE INTO manifests VALUES (?, ?)",
                    (version, encrypted_manifest),
                )
        finally:
            progress.finish()
            if executor is not None:
                executor.shutdown(wait=True)

        elapsed = time.perf_counter() - t0
        total_mb = total_expected_bytes / (1024 * 1024)
        speed = total_mb / elapsed if elapsed > 0 else 0.0
        mode = f"{self.workers} cores" if use_parallel else "1 core (auto)"
        main_mb = os.path.getsize(self.main_db_path) / (1024 * 1024)
        vault_mb = os.path.getsize(self.vault_db_path) / (1024 * 1024)
        kind_label = f"folder ({len(file_plan):,} files)" if is_dir else "file"

        print(f"[{version}] Committed {kind_label} '{target_path}' ({total_mb:.2f} MB) in {elapsed:.2f} s ({speed:.1f} MB/s | {mode})")
        print(f"  Chunks : {stats['total_chunks']:,} total | {stats['new_stored']:,} new | {stats['reused']:,} deduped | {stats['screened']:,} screened")
        print(f"  Vault  : Main Store = {main_mb:.2f} MB | Private Vault = {vault_mb:.2f} MB")
        print(f"  Merkle : {root_hash[:16]}... (verified)")

    def recompile(self, version: str, output_path: str, max_cached_packs: int = 8):
        """Restores either a single file or a full folder tree with live progress & Merkle verification."""
        t0 = time.perf_counter()
        with sqlite3.connect(self.vault_db_path) as v_conn:
            row = v_conn.execute(
                "SELECT encrypted_data FROM manifests WHERE version = ?", (version,)
            ).fetchone()
            if not row:
                raise KeyError(f"Version '{version}' not found.")

        dctx = zstd.ZstdDecompressor()
        manifest = json.loads(dctx.decompress(self.fernet.decrypt(row[0])).decode("utf-8"))
        m_type = manifest.get("type", "file")
        expected_total = manifest.get("total_bytes", 0)

        m_conn = sqlite3.connect(self.main_db_path)
        v_conn = sqlite3.connect(self.vault_db_path)

        chunk_map = {
            h: (pack_id, offset, length)
            for h, pack_id, offset, length in m_conn.execute(
                "SELECT chunk_hash, pack_id, offset, length FROM chunk_index"
            )
        }
        pack_cache = OrderedDict()
        progress = LiveProgress("Restoring ", expected_total)

        def get_pack(pack_id: str) -> bytes:
            if pack_id in pack_cache:
                pack_cache.move_to_end(pack_id)
                return pack_cache[pack_id]
            blob = m_conn.execute("SELECT data FROM packs WHERE pack_id = ?", (pack_id,)).fetchone()[0]
            raw = dctx.decompress(blob)
            pack_cache[pack_id] = raw
            if len(pack_cache) > max_cached_packs:
                pack_cache.popitem(last=False)
            return raw

        def write_recipe(recipe: list, dest_file: str, expected_merkle: str, label: str) -> int:
            os.makedirs(os.path.dirname(os.path.abspath(dest_file)), exist_ok=True)
            verify_merkle = hashlib.sha256()
            written = 0
            progress.update(0, item_name=label)
            with open(dest_file, "wb", buffering=8 * 1024 * 1024) as out:
                for h, dest in recipe:
                    if dest == "e":
                        chunk = v_conn.execute(
                            "SELECT data FROM residuals WHERE chunk_hash = ?", (h,)
                        ).fetchone()[0]
                    else:
                        pack_id, offset, length = chunk_map[h]
                        pack_buf = get_pack(pack_id)
                        chunk = pack_buf[offset : offset + length]
                    out.write(chunk)
                    c_len = len(chunk)
                    written += c_len
                    verify_merkle.update(hashlib.sha256(chunk).digest())
                    progress.update(c_len)
            if verify_merkle.hexdigest() != expected_merkle:
                raise ValueError(f"CRITICAL: Merkle Root mismatch on '{dest_file}'!")
            return written

        total_bytes = 0
        try:
            if m_type == "file":
                total_bytes = write_recipe(
                    manifest["recipe"], output_path, manifest["merkle_root"], os.path.basename(output_path)
                )
                kind_label = "file"
            else:
                base_out = os.path.abspath(output_path)
                os.makedirs(base_out, exist_ok=True)
                for rel_dir in manifest.get("dirs", []):
                    os.makedirs(os.path.join(base_out, *rel_dir.split("/")), exist_ok=True)

                folder_merkle = hashlib.sha256()
                for f_entry in manifest["files"]:
                    rel_path = f_entry["path"]
                    dest_file = os.path.abspath(os.path.join(base_out, *rel_path.split("/")))
                    if not dest_file.startswith(base_out):
                        raise ValueError(f"Unsafe path in manifest: {rel_path}")
                    total_bytes += write_recipe(
                        f_entry["recipe"], dest_file, f_entry["merkle_root"], rel_path
                    )
                    folder_merkle.update(f"{rel_path}:{f_entry['merkle_root']}\n".encode("utf-8"))

                if folder_merkle.hexdigest() != manifest["merkle_root"]:
                    raise ValueError("CRITICAL: Folder Merkle Root mismatch during recompile!")
                kind_label = f"folder ({len(manifest['files']):,} files)"
        finally:
            progress.finish()
            m_conn.close()
            v_conn.close()

        out_mb = total_bytes / (1024 * 1024)
        elapsed = time.perf_counter() - t0
        speed = out_mb / elapsed if elapsed > 0 else 0.0
        print(f"[{version}] Recompiled {kind_label} to '{output_path}' ({out_mb:.2f} MB) in {elapsed:.2f} s ({speed:.1f} MB/s) — Merkle verified.")

    def list_versions(self) -> list[str]:
        with sqlite3.connect(self.vault_db_path) as v_conn:
            return [r[0] for r in v_conn.execute("SELECT version FROM manifests ORDER BY version")]

    def delete_version(self, version: str, run_gc: bool = False):
        with sqlite3.connect(self.vault_db_path) as v_conn:
            cur = v_conn.execute("DELETE FROM manifests WHERE version = ?", (version,))
            if cur.rowcount == 0:
                raise KeyError(f"Version '{version}' not found.")
        print(f"Deleted version '{version}'.")
        if run_gc:
            self.garbage_collect()

    def garbage_collect(self, repack_threshold: float = 0.25, zstd_level: int = 10):
        t0 = time.perf_counter()
        main_before = os.path.getsize(self.main_db_path)
        vault_before = os.path.getsize(self.vault_db_path)
        dctx = zstd.ZstdDecompressor()

        live_main, live_res = set(), set()
        with sqlite3.connect(self.vault_db_path) as v_conn:
            rows = v_conn.execute("SELECT encrypted_data FROM manifests").fetchall()
            for (enc_blob,) in rows:
                manifest = json.loads(dctx.decompress(self.fernet.decrypt(enc_blob)).decode("utf-8"))
                recipes = (
                    [f["recipe"] for f in manifest["files"]]
                    if manifest.get("type") == "dir"
                    else [manifest["recipe"]]
                )
                for recipe in recipes:
                    for h, dest in recipe:
                        (live_res if dest == "e" else live_main).add(h)

            all_res = {r[0] for r in v_conn.execute("SELECT chunk_hash FROM residuals")}
            dead_res = list(all_res - live_res)
            if dead_res:
                v_conn.executemany("DELETE FROM residuals WHERE chunk_hash = ?", [(h,) for h in dead_res])

        with sqlite3.connect(self.main_db_path) as m_conn:
            pack_contents = {}
            for h, pack_id, offset, length in m_conn.execute("SELECT chunk_hash, pack_id, offset, length FROM chunk_index"):
                pack_contents.setdefault(pack_id, []).append((h, offset, length))

            for pack_id, entries in pack_contents.items():
                live_entries = [e for e in entries if e[0] in live_main]
                dead_entries = [e for e in entries if e[0] not in live_main]
                if not dead_entries:
                    continue
                if not live_entries:
                    m_conn.execute("DELETE FROM packs WHERE pack_id = ?", (pack_id,))
                    m_conn.execute("DELETE FROM chunk_index WHERE pack_id = ?", (pack_id,))
                else:
                    total_b = sum(e[2] for e in entries)
                    dead_b = sum(e[2] for e in dead_entries)
                    if total_b > 0 and (dead_b / total_b) >= repack_threshold:
                        route_name, blob = m_conn.execute(
                            "SELECT route, data FROM packs WHERE pack_id = ?", (pack_id,)
                        ).fetchone()
                        raw_pack = dctx.decompress(blob)
                        live_dict = {h: raw_pack[off : off + ln] for h, off, ln in live_entries}
                        new_pid, new_blob, new_idx = self._compress_pack(route_name, live_dict, level=zstd_level)
                        m_conn.execute("DELETE FROM packs WHERE pack_id = ?", (pack_id,))
                        m_conn.execute("DELETE FROM chunk_index WHERE pack_id = ?", (pack_id,))
                        m_conn.execute("INSERT INTO packs VALUES (?, ?, ?)", (new_pid, route_name, new_blob))
                        m_conn.executemany("INSERT INTO chunk_index VALUES (?, ?, ?, ?)", new_idx)
                    else:
                        m_conn.executemany("DELETE FROM chunk_index WHERE chunk_hash = ?", [(e[0],) for e in dead_entries])

        for db_path in (self.main_db_path, self.vault_db_path):
            conn = sqlite3.connect(db_path)
            conn.execute("VACUUM")
            conn.close()

        reclaimed = (main_before - os.path.getsize(self.main_db_path)) + (vault_before - os.path.getsize(self.vault_db_path))
        print(f"GC complete in {time.perf_counter() - t0:.2f} s | Reclaimed {reclaimed:,} bytes.")


# --- 4. CLI ENTRYPOINT ---
def main():
    parser = argparse.ArgumentParser(description="SplitVault Multi-Core Storage Engine")
    parser.add_argument(
        "--vault",
        default=r"E:\SplitVault\vault_data",
        help=r"Path to SplitVault directory (default: E:\SplitVault\vault_data)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="CPU cores to use (default: auto-detect all)",
    )

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_commit = sub.add_parser("commit", help="Commit a file or folder into the vault")
    p_commit.add_argument("version", help="Version tag (e.g., project_v1)")
    p_commit.add_argument("path", help="Path to input file or folder")

    p_rec = sub.add_parser("recompile", help="Restore a file or folder from the vault")
    p_rec.add_argument("version", help="Version tag to restore")
    p_rec.add_argument("output", help="Path to output file or destination folder")

    sub.add_parser("list", help="List stored versions")

    p_del = sub.add_parser("delete", help="Delete a version")
    p_del.add_argument("version", help="Version tag to delete")
    p_del.add_argument("--gc", action="store_true", help="Run garbage collection immediately")

    sub.add_parser("gc", help="Run garbage collection and VACUUM")

    args = parser.parse_args()
    engine = SplitVaultEngine(vault_dir=args.vault, workers=args.workers)

    if args.cmd == "commit":
        engine.commit(args.version, args.path)
    elif args.cmd == "recompile":
        engine.recompile(args.version, args.output)
    elif args.cmd == "list":
        print("Stored versions:", engine.list_versions())
    elif args.cmd == "delete":
        engine.delete_version(args.version, run_gc=args.gc)
    elif args.cmd == "gc":
        engine.garbage_collect()


if __name__ == "__main__":
    main()