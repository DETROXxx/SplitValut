import os
import shutil
import subprocess
from PIL import Image

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff"}
JPEG_EXTS = {".jpg", ".jpeg"}
AUDIO_EXTS = {".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}


def _safe_remove(path: str):
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _run_cmd(cmd: list[str], timeout: int = 180) -> bool:
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _replace_if_smaller(orig_path: str, cand_path: str) -> bool:
    if os.path.exists(cand_path) and 0 < os.path.getsize(cand_path) < os.path.getsize(orig_path):
        return True
    _safe_remove(cand_path)
    return False


def _swap_ext(path: str, new_ext: str) -> str:
    stem, _ = os.path.splitext(path)
    return f"{stem}{new_ext}"


# --- Lossless Bit-Exact Transforms ---
def compress_lossless_file(file_path: str) -> tuple[str, str | None]:
    """
    Applies bit-exact format compression in place if smaller.
    Returns (file_path, transform_tag) where transform_tag is 'jxl', 'flac', or None.
    """
    ext = os.path.splitext(file_path)[1].lower()
    cand_path = f"{file_path}.sv_tmp"

    if ext in JPEG_EXTS and shutil.which("cjxl"):
        if _run_cmd(["cjxl", file_path, cand_path, "--lossless_jpeg=1", "--effort=7"]):
            if _replace_if_smaller(file_path, cand_path):
                os.replace(cand_path, file_path)
                return file_path, "jxl"
        _safe_remove(cand_path)

    elif ext == ".wav" and shutil.which("flac"):
        if _run_cmd(["flac", "--best", "--keep-foreign-metadata", "-f", "-s", file_path, "-o", cand_path]):
            if _replace_if_smaller(file_path, cand_path):
                os.replace(cand_path, file_path)
                return file_path, "flac"
        _safe_remove(cand_path)

    return file_path, None


def restore_lossless_file(file_path: str, transform_tag: str) -> bool:
    """Restores a bit-exact lossless transform back to the original file bytes in place."""
    if not transform_tag:
        return True

    if transform_tag == "jxl" and shutil.which("djxl"):
        out_path = f"{file_path}.sv_dec.jpg"
        ok = _run_cmd(["djxl", file_path, out_path])
    elif transform_tag == "flac" and shutil.which("flac"):
        out_path = f"{file_path}.sv_dec.wav"
        ok = _run_cmd(["flac", "-d", "--keep-foreign-metadata", "-f", "-s", file_path, "-o", out_path])
    else:
        return False

    if ok and os.path.exists(out_path):
        os.replace(out_path, file_path)
        return True

    _safe_remove(out_path)
    return False


def restore_lossless_bytes(data: bytes, transform_tag: str, work_dir: str, tmp_id: str) -> bytes:
    """Helper for .svault uncompress: decodes in-memory bytes via temp file."""
    if not transform_tag:
        return data
    tmp_path = os.path.join(work_dir, f"{tmp_id}.bin")
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)
        if restore_lossless_file(tmp_path, transform_tag):
            with open(tmp_path, "rb") as f:
                return f.read()
        return data
    finally:
        _safe_remove(tmp_path)


# --- Compact Media Optimization (Visually / Audibly Identical) ---
def optimize_compact_file(file_path: str) -> tuple[str, str | None]:
    """
    Optimizes images -> WebP, audio -> Opus, video -> fast H.264 MP4 if smaller.
    Returns (new_file_path, new_ext_if_changed).
    """
    ext = os.path.splitext(file_path)[1].lower()

    if ext in IMAGE_EXTS:
        cand_path = f"{file_path}.sv_opt.webp"
        try:
            with Image.open(file_path) as img:
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
                img.save(cand_path, format="WEBP", quality=82, method=6)
            if _replace_if_smaller(file_path, cand_path):
                new_path = _swap_ext(file_path, ".webp")
                _safe_remove(file_path)
                os.replace(cand_path, new_path)
                return new_path, ".webp"
        except Exception:
            _safe_remove(cand_path)
        return file_path, None

    if ext in AUDIO_EXTS and shutil.which("ffmpeg"):
        cand_path = f"{file_path}.sv_opt.opus"
        cmd = ["ffmpeg", "-y", "-i", file_path, "-vn", "-c:a", "libopus", "-b:a", "128k", cand_path]
        if _run_cmd(cmd, timeout=180) and _replace_if_smaller(file_path, cand_path):
            new_path = _swap_ext(file_path, ".opus")
            _safe_remove(file_path)
            os.replace(cand_path, new_path)
            return new_path, ".opus"
        _safe_remove(cand_path)
        return file_path, None

    if ext in VIDEO_EXTS and shutil.which("ffmpeg"):
        cand_path = f"{file_path}.sv_opt.mp4"
        cmd = [
            "ffmpeg", "-y", "-i", file_path,
            "-c:v", "libx264", "-crf", "28", "-preset", "veryfast",
            "-vf", "scale='min(1280,iw)':-2",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", cand_path,
        ]
        if _run_cmd(cmd, timeout=180) and _replace_if_smaller(file_path, cand_path):
            new_path = _swap_ext(file_path, ".mp4")
            _safe_remove(file_path)
            os.replace(cand_path, new_path)
            return new_path, ".mp4"
        _safe_remove(cand_path)
        return file_path, None

    return file_path, None


# --- Unified Entrypoint for Single Files & Folders ---
def preprocess_target(target_path: str, is_dir: bool, mode: str) -> tuple[str, dict[str, str], str | None]:
    """
    Runs either 'lossless' or 'compact' preprocessing before engine.commit().
    Returns (final_target_path, transforms_map, new_single_ext).
    """
    transforms: dict[str, str] = {}
    new_single_ext: str | None = None

    if not is_dir:
        if mode == "compact":
            new_path, new_ext = optimize_compact_file(target_path)
            return new_path, transforms, new_ext
        _, tag = compress_lossless_file(target_path)
        if tag:
            transforms["."] = tag
        return target_path, transforms, None

    # Recursive folder processing
    for root, _, files in os.walk(target_path):
        for fname in list(files):
            full_path = os.path.join(root, fname)
            if mode == "compact":
                optimize_compact_file(full_path)
            else:
                _, tag = compress_lossless_file(full_path)
                if tag:
                    rel_path = os.path.relpath(full_path, target_path).replace("\\", "/")
                    transforms[rel_path] = tag

    return target_path, transforms, new_single_ext