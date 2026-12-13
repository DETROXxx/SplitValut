import { useEffect, useState, useRef } from "react";

interface VersionItem {
  version: string;
  original_bytes: number | null;
  compressed_bytes: number | null;
  time_sec: number | null;
  is_dir?: boolean;
  mode?: "lossless" | "compact";
}

interface VaultStatus {
  versions: VersionItem[];
  main_store_bytes: number;
  private_vault_bytes: number;
  workers: number;
  max_upload_mb?: number;
  visits?: number;
}

interface UncompressResult {
  filename: string;
  compressed_bytes: number;
  restored_bytes: number;
  time_sec: number;
  download_url: string;
}

type UploadVisualState = "idle" | "ready" | "uploading" | "processing" | "done" | "error";

const ENV_API_BASE = (import.meta.env.VITE_API_BASE ?? "").replace(/\/$/, "");
const STORAGE_KEY = "sv_api_base";

function normalizeApiUrl(raw: string): string {
  const trimmed = raw.trim().replace(/\/+$/, "");
  if (!trimmed) return "";
  if (/^https?:\/\//i.test(trimmed)) return trimmed;
  return `https://${trimmed}`;
}

function getInitialApiBase(): string {
  if (typeof window === "undefined") return ENV_API_BASE;
  const params = new URLSearchParams(window.location.search);
  const queryApi = params.get("api");
  if (queryApi) {
    const clean = normalizeApiUrl(queryApi);
    localStorage.setItem(STORAGE_KEY, clean);
    params.delete("api");
    const nextSearch = params.toString();
    const nextUrl = `${window.location.pathname}${nextSearch ? `?${nextSearch}` : ""}${window.location.hash}`;
    window.history.replaceState({}, "", nextUrl);
    return clean;
  }
  const saved = localStorage.getItem(STORAGE_KEY);
  return saved !== null ? saved : ENV_API_BASE;
}

async function parseJsonSafe<T = Record<string, unknown>>(res: Response): Promise<T> {
  const text = await res.text();
  try {
    return JSON.parse(text) as T;
  } catch {
    if (res.status === 404) {
      throw new Error("Backend not connected (404). Click 'Server URL' at the top and paste your Cloudflare Tunnel link.");
    }
    if (res.status === 502 || res.status === 503) {
      throw new Error("Tunnel is online, but your local Docker backend (port 8000) is offline (502).");
    }
    throw new Error(`Unexpected non-JSON response from server (HTTP ${res.status}).`);
  }
}

function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return "—";
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${kb.toFixed(2)} KB`;
  const mb = kb / 1024;
  if (mb < 1024) return `${mb.toFixed(2)} MB`;
  return `${(mb / 1024).toFixed(2)} GB`;
}

export default function App() {
  const [apiBase, setApiBase] = useState<string>(() => getInitialApiBase());
  const [apiInput, setApiInput] = useState<string>(() => getInitialApiBase());
  const [showUrlBar, setShowUrlBar] = useState<boolean>(false);
  const [connected, setConnected] = useState<boolean>(false);

  const [status, setStatus] = useState<VaultStatus | null>(null);
  const [visits, setVisits] = useState<number>(0);
  const [uploadMode, setUploadMode] = useState<"file" | "folder">("file");
  const [compressionMode, setCompressionMode] = useState<"lossless" | "compact">("lossless");
  const [selectedFiles, setSelectedFiles] = useState<File[]>([]);
  const [version, setVersion] = useState("");
  const [uploading, setUploading] = useState(false);
  const [uploadPct, setUploadPct] = useState<number>(0);
  const [visualState, setVisualState] = useState<UploadVisualState>("idle");
  const [uploadSummary, setUploadSummary] = useState<string>("");
  const [stageHovered, setStageHovered] = useState(false);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const svaultInputRef = useRef<HTMLInputElement | null>(null);
  const orbRef = useRef<HTMLDivElement | null>(null);

  const [svaultFile, setSvaultFile] = useState<File | null>(null);
  const [uncompressing, setUncompressing] = useState(false);
  const [uncompError, setUncompError] = useState<string | null>(null);
  const [uncompResult, setUncompResult] = useState<UncompressResult | null>(null);

  const maxUploadMb = status?.max_upload_mb ?? 100;
  const maxUploadBytes = maxUploadMb * 1024 * 1024;
  const selectedTotal = selectedFiles.reduce((a, f) => a + f.size, 0);
  const isOversized = selectedTotal > maxUploadBytes;

  const refreshStatus = async (baseUrl = apiBase) => {
    try {
      const res = await fetch(`${baseUrl}/api/status`);
      if (!res.ok) throw new Error("Failed to fetch vault status");
      const data = await parseJsonSafe<VaultStatus>(res);
      setStatus(data);
      setConnected(true);
      if (typeof data.visits === "number") {
        setVisits(data.visits);
      }
    } catch {
      setConnected(false);
      setStatus(null);
    }
  };

  useEffect(() => {
    let cancelled = false;
    const init = async () => {
      if (!sessionStorage.getItem("sv_visited")) {
        try {
          const vRes = await fetch(`${apiBase}/api/visit`, { method: "POST" });
          if (vRes.ok) {
            const vData = await parseJsonSafe<{ visits?: number }>(vRes);
            sessionStorage.setItem("sv_visited", "1");
            if (!cancelled && typeof vData.visits === "number") {
              setVisits(vData.visits);
            }
          }
        } catch {
          // Will retry when backend connects
        }
      }
      if (!cancelled) {
        await refreshStatus(apiBase);
      }
    };
    init();
    return () => {
      cancelled = true;
    };
  }, [apiBase]);

  useEffect(() => {
    const handleMove = (e: MouseEvent) => {
      if (!orbRef.current) return;
      const x = (e.clientX / window.innerWidth - 0.5) * 44;
      const y = (e.clientY / window.innerHeight - 0.5) * 44;
      orbRef.current.style.transform = `translate3d(${x}px, ${y}px, 0)`;
    };
    window.addEventListener("mousemove", handleMove, { passive: true });
    return () => window.removeEventListener("mousemove", handleMove);
  }, []);

  const handleSaveApiBase = () => {
    const clean = normalizeApiUrl(apiInput);
    setApiInput(clean);
    setApiBase(clean);
    if (clean) {
      localStorage.setItem(STORAGE_KEY, clean);
    } else {
      localStorage.removeItem(STORAGE_KEY);
    }
    setShowUrlBar(false);
    if (visualState === "error" && !isOversized) {
      setVisualState(selectedFiles.length > 0 ? "ready" : "idle");
      setUploadSummary("");
    }
  };

  const switchUploadMode = (mode: "file" | "folder") => {
    setUploadMode(mode);
    setSelectedFiles([]);
    setVersion("");
    setVisualState("idle");
    setUploadSummary("");
    if (fileInputRef.current) fileInputRef.current.value = "";
  };

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(e.target.files ?? []);
    setSelectedFiles(files);
    setUploadSummary("");

    if (files.length === 0) {
      setVisualState("idle");
      return;
    }

    const total = files.reduce((acc, f) => acc + f.size, 0);

    if (!version.trim()) {
      if (uploadMode === "folder") {
        const rel = (files[0] as File & { webkitRelativePath?: string }).webkitRelativePath || "";
        setVersion(rel.split("/")[0] || "folder_backup");
      } else {
        setVersion(files[0].name);
      }
    }

    if (total > maxUploadBytes) {
      setVisualState("error");
      setUploadSummary(
        `Selected size (${formatBytes(total)}) exceeds the ${maxUploadMb} MB limit.`
      );
      return;
    }

    setVisualState("ready");
  };

  const handleUpload = async () => {
    if (!connected && !apiBase && window.location.hostname.endsWith("vercel.app")) {
      setShowUrlBar(true);
      setVisualState("error");
      setUploadSummary("Paste your Cloudflare Tunnel URL in the Server URL bar above first.");
      return;
    }

    if (selectedFiles.length === 0 || !version.trim()) {
      setVisualState("error");
      setUploadSummary(`Select a ${uploadMode} and enter a name.`);
      return;
    }

    const CHUNK_SIZE = 16 * 1024 * 1024;
    const isDir = uploadMode === "folder";
    const totalBytes = selectedFiles.reduce((acc, f) => acc + f.size, 0);

    if (totalBytes > maxUploadBytes) {
      setVisualState("error");
      setUploadSummary(
        `Selected size (${formatBytes(totalBytes)}) exceeds the ${maxUploadMb} MB limit.`
      );
      return;
    }

    setUploading(true);
    setUploadPct(0);
    setVisualState("uploading");
    setUploadSummary("");

    let uploadId: string | null = null;
    try {
      const initFd = new FormData();
      initFd.append("version", version.trim());
      initFd.append("filename", selectedFiles[0].name);
      initFd.append("is_dir", String(isDir));
      initFd.append("mode", compressionMode);
      const initRes = await fetch(`${apiBase}/api/upload/init`, { method: "POST", body: initFd });
      const initData = await parseJsonSafe<{ upload_id?: string; detail?: string }>(initRes);
      if (!initRes.ok || !initData.upload_id) {
        throw new Error(initData.detail || "Upload initialization failed");
      }
      uploadId = initData.upload_id;

      let uploadedBytes = 0;
      for (const f of selectedFiles) {
        const rawRel = (f as File & { webkitRelativePath?: string }).webkitRelativePath || f.name;
        const relPath = isDir ? rawRel.replace(/^[^/]+\//, "") || f.name : f.name;

        let offset = 0;
        do {
          const end = Math.min(offset + CHUNK_SIZE, f.size);
          const chunkFd = new FormData();
          chunkFd.append("upload_id", uploadId);
          chunkFd.append("rel_path", relPath);
          chunkFd.append("chunk", f.slice(offset, end), f.name);

          const chunkRes = await fetch(`${apiBase}/api/upload/chunk`, { method: "POST", body: chunkFd });
          const chunkData = await parseJsonSafe<{ detail?: string }>(chunkRes);
          if (!chunkRes.ok) {
            throw new Error(chunkData.detail || "Chunk upload failed");
          }

          uploadedBytes += end - offset;
          offset = end;
          setUploadPct(totalBytes > 0 ? Math.round((uploadedBytes / totalBytes) * 100) : 100);
        } while (offset < f.size);
      }

      setVisualState("processing");
      const doneFd = new FormData();
      doneFd.append("upload_id", uploadId);
      const doneRes = await fetch(`${apiBase}/api/upload/complete`, { method: "POST", body: doneFd });
      const data = await parseJsonSafe<{
        original_bytes?: number;
        compressed_bytes?: number;
        detail?: string;
      }>(doneRes);
      if (!doneRes.ok) {
        throw new Error(data.detail || "Compression failed");
      }

      setVisualState("done");
      setUploadSummary(
        `${formatBytes(data.original_bytes)} → ${formatBytes(data.compressed_bytes)}`
      );
      setVersion("");
      setSelectedFiles([]);
      setUploadPct(0);
      if (fileInputRef.current) fileInputRef.current.value = "";
      refreshStatus(apiBase);
    } catch (err) {
      if (uploadId) {
        const abortFd = new FormData();
        abortFd.append("upload_id", uploadId);
        fetch(`${apiBase}/api/upload/abort`, { method: "POST", body: abortFd }).catch(() => {});
      }
      setVisualState("error");
      setUploadSummary((err as Error).message);
    } finally {
      setUploading(false);
    }
  };

  const handleDelete = async (ver: string) => {
    if (!window.confirm(`Delete '${ver}'?`)) return;
    try {
      const res = await fetch(`${apiBase}/api/version/${encodeURIComponent(ver)}`, { method: "DELETE" });
      if (res.ok) {
        refreshStatus(apiBase);
      }
    } catch {
      // Ignore delete network error
    }
  };

  const handleSvaultChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0] ?? null;
    if (f && f.size > maxUploadBytes) {
      setSvaultFile(null);
      setUncompError(`Archive (${formatBytes(f.size)}) exceeds the ${maxUploadMb} MB limit.`);
      e.target.value = "";
      return;
    }
    setUncompError(null);
    setSvaultFile(f);
  };

  const handleUncompress = async () => {
    if (!svaultFile) {
      setUncompError("Select a .svault file first.");
      return;
    }
    if (svaultFile.size > maxUploadBytes) {
      setUncompError(`Archive (${formatBytes(svaultFile.size)}) exceeds the ${maxUploadMb} MB limit.`);
      return;
    }
    setUncompressing(true);
    setUncompError(null);
    setUncompResult(null);

    const formData = new FormData();
    formData.append("file", svaultFile);

    try {
      const res = await fetch(`${apiBase}/api/uncompress`, { method: "POST", body: formData });
      const data = await parseJsonSafe<UncompressResult & { detail?: string }>(res);
      if (!res.ok) throw new Error(data.detail || "Restore failed");

      setUncompResult(data);
      setSvaultFile(null);
      if (svaultInputRef.current) svaultInputRef.current.value = "";
      window.location.href = `${apiBase}${data.download_url}`;
    } catch (err) {
      setUncompError((err as Error).message);
    } finally {
      setUncompressing(false);
    }
  };

  const folderInputProps =
    uploadMode === "folder" ? ({ webkitdirectory: "", directory: "", multiple: true } as Record<string, unknown>) : {};

  const isActive = visualState === "uploading" || visualState === "processing";
  const accentColor =
    visualState === "done"
      ? "#2e8b68"
      : visualState === "error"
      ? "#c94a58"
      : visualState === "processing"
      ? "#c87d1a"
      : "#d4881e";

  return (
    <div className="sv-shell">
      <style>{`
        .sv-shell {
          position: relative;
          min-height: 100vh;
          width: 100%;
          overflow-x: hidden;
        }
        .sv-ambient {
          position: fixed;
          inset: 0;
          pointer-events: none;
          z-index: 0;
          overflow: hidden;
          background:
            radial-gradient(circle at 86% 22%, rgba(251, 224, 175, 0.34) 0%, transparent 45%),
            radial-gradient(circle at 14% 84%, rgba(246, 214, 158, 0.2) 0%, transparent 48%),
            #fdfbf7;
        }
        .sv-orb-wrap {
          position: absolute;
          top: 48%;
          right: -80px;
          width: 560px;
          height: 560px;
          margin-top: -280px;
          transition: transform 0.35s cubic-bezier(0.22, 1, 0.36, 1);
          will-change: transform;
        }
        .sv-orb-glow {
          position: absolute;
          inset: 115px;
          border-radius: 50%;
          background: radial-gradient(
            circle,
            rgba(245, 176, 56, 0.48) 0%,
            rgba(249, 204, 114, 0.26) 44%,
            rgba(253, 232, 188, 0.08) 68%,
            transparent 76%
          );
          filter: blur(18px);
          animation: svBreathe 6.5s ease-in-out infinite;
        }
        .sv-orb-glow.is-active {
          animation-duration: 2.2s;
          filter: blur(14px);
        }
        .sv-ring {
          position: absolute;
          border-radius: 50%;
          border: 1px solid rgba(217, 148, 42, 0.16);
        }
        .sv-ring-1 {
          inset: 82px;
          animation: svOrbit 28s linear infinite;
        }
        .sv-ring-2 {
          inset: 26px;
          border-color: rgba(217, 148, 42, 0.11);
          animation: svOrbitRev 42s linear infinite;
        }
        .sv-ring-3 {
          inset: 145px;
          border-color: rgba(217, 148, 42, 0.2);
          animation: svOrbit 19s linear infinite;
        }
        .sv-ring.is-active {
          animation-duration: 8s;
        }
        .sv-orbit-dot {
          position: absolute;
          width: 7px;
          height: 7px;
          border-radius: 50%;
          background: #e59a24;
          box-shadow: 0 0 10px rgba(229, 154, 36, 0.55);
        }
        .sv-dot-a { top: -3.5px; left: 50%; margin-left: -3.5px; }
        .sv-dot-b { bottom: 18%; right: 6%; width: 6px; height: 6px; opacity: 0.75; }
        .sv-dot-c { top: 26%; left: 3%; width: 5px; height: 5px; opacity: 0.65; }

        .sv-page {
          position: relative;
          z-index: 1;
          width: 100%;
          max-width: 940px;
          margin: 0 auto;
          padding: clamp(1rem, 2.5vw, 2rem);
        }
        .sv-header {
          display: flex;
          justify-content: space-between;
          align-items: center;
          flex-wrap: wrap;
          gap: 0.75rem;
          margin-bottom: 1.15rem;
        }
        .sv-title {
          margin: 0;
          font-size: clamp(1.35rem, 2.5vw, 1.7rem);
          font-weight: 650;
          letter-spacing: -0.025em;
          color: #1c2026;
        }
        .sv-pills {
          display: flex;
          align-items: center;
          flex-wrap: wrap;
          gap: 0.5rem;
        }
        .sv-pill {
          display: inline-flex;
          align-items: center;
          gap: 0.42rem;
          background: rgba(255, 255, 255, 0.86);
          backdrop-filter: blur(12px);
          color: #374151;
          border: 1px solid rgba(214, 198, 174, 0.45);
          box-shadow: 0 4px 16px rgba(145, 118, 78, 0.06);
          padding: 0.36rem 0.78rem;
          border-radius: 999px;
          font-size: 0.76rem;
          font-weight: 600;
          letter-spacing: 0.02em;
          white-space: nowrap;
        }
        .sv-pill-btn {
          cursor: pointer;
          transition: border-color 0.15s ease, background 0.15s ease;
        }
        .sv-pill-btn:hover {
          background: #ffffff;
          border-color: #d98e23;
        }
        .sv-pill-warn {
          border-color: rgba(201, 74, 88, 0.45);
          color: #b83b4a;
          background: #fdf2f3;
        }
        .sv-status-dot {
          width: 7px;
          height: 7px;
          border-radius: 50%;
          background: #e59a24;
          box-shadow: 0 0 0 3px rgba(229, 154, 36, 0.2);
        }
        .sv-url-drawer {
          display: flex;
          align-items: center;
          flex-wrap: wrap;
          gap: 0.55rem;
          background: rgba(255, 255, 255, 0.9);
          border: 1px solid rgba(217, 148, 42, 0.42);
          border-radius: 12px;
          padding: 0.65rem 0.85rem;
          margin-bottom: 1.15rem;
          box-shadow: 0 8px 24px rgba(140, 112, 72, 0.07);
        }
        .sv-stats {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
          gap: 0.9rem;
          margin-bottom: 1.25rem;
        }
        .sv-card {
          background: rgba(255, 255, 255, 0.78);
          backdrop-filter: blur(16px);
          -webkit-backdrop-filter: blur(16px);
          border: 1px solid rgba(216, 202, 182, 0.48);
          box-shadow: 0 10px 30px rgba(140, 112, 72, 0.06);
          border-radius: 16px;
          padding: clamp(1rem, 2vw, 1.35rem);
        }
        .sv-section {
          margin-bottom: 1.25rem;
        }
        .sv-stat-label {
          color: #7b818c;
          font-size: 0.76rem;
          font-weight: 600;
          text-transform: uppercase;
          letter-spacing: 0.05em;
        }
        .sv-stat-val {
          font-size: clamp(1.25rem, 2vw, 1.5rem);
          font-weight: 650;
          margin-top: 0.32rem;
          color: #1c2026;
          letter-spacing: -0.02em;
        }
        .sv-card-top {
          display: flex;
          justify-content: space-between;
          align-items: center;
          flex-wrap: wrap;
          gap: 0.65rem;
          margin-bottom: 0.9rem;
        }
        .sv-section-title {
          margin: 0;
          font-size: 1rem;
          font-weight: 650;
          color: #1c2026;
        }
        .sv-muted {
          color: #858b96;
          font-weight: 500;
          font-size: 0.84rem;
        }
        .sv-segmented {
          display: inline-flex;
          background: rgba(244, 239, 230, 0.85);
          border: 1px solid rgba(216, 202, 182, 0.55);
          border-radius: 10px;
          padding: 3px;
          gap: 3px;
        }
        .sv-seg-btn {
          background: transparent;
          color: #6b7280;
          border: none;
          padding: 0.36rem 0.78rem;
          border-radius: 7px;
          font-size: 0.8rem;
          font-weight: 600;
          cursor: pointer;
          transition: background 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
        }
        .sv-seg-btn:hover:not(:disabled) {
          color: #1f242d;
        }
        .sv-seg-active {
          background: #ffffff;
          color: #1f242d;
          box-shadow: 0 2px 6px rgba(120, 96, 60, 0.08);
        }
        .sv-seg-active-amber {
          background: #ffffff;
          color: #b46d0e;
          box-shadow: 0 2px 6px rgba(180, 109, 14, 0.12);
        }
        .sv-mode-bar {
          display: flex;
          align-items: center;
          flex-wrap: wrap;
          gap: 0.65rem;
          margin-bottom: 0.95rem;
        }
        .sv-upload-row {
          display: grid;
          grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr) auto;
          gap: 0.65rem;
          align-items: center;
        }
        .sv-uncomp-row {
          display: grid;
          grid-template-columns: minmax(0, 1fr) auto;
          gap: 0.65rem;
          align-items: center;
        }
        .sv-input {
          width: 100%;
          min-width: 0;
          background: rgba(255, 255, 255, 0.92);
          color: #1f242d;
          border: 1px solid rgba(206, 194, 176, 0.7);
          padding: 0.58rem 0.78rem;
          border-radius: 10px;
          font-size: 0.88rem;
          outline: none;
          transition: border-color 0.15s ease, box-shadow 0.15s ease;
        }
        .sv-input:focus {
          border-color: #d98e23;
          box-shadow: 0 0 0 3px rgba(217, 142, 35, 0.14);
        }
        .sv-input::file-selector-button {
          background: #f5efe4;
          color: #3b4048;
          border: 1px solid rgba(206, 194, 176, 0.75);
          border-radius: 7px;
          padding: 0.28rem 0.68rem;
          margin-right: 0.65rem;
          font-size: 0.8rem;
          font-weight: 500;
          cursor: pointer;
        }
        .sv-btn-primary {
          background: #1f242d;
          color: #fdfbf7;
          border: none;
          padding: 0.62rem 1.2rem;
          border-radius: 10px;
          font-size: 0.86rem;
          font-weight: 600;
          cursor: pointer;
          white-space: nowrap;
          transition: background 0.15s ease, transform 0.15s ease, opacity 0.15s ease;
        }
        .sv-btn-primary:hover:not(:disabled) {
          background: #313846;
        }
        .sv-btn-primary:disabled {
          opacity: 0.42;
          cursor: not-allowed;
        }
        .sv-stage {
          margin-top: 0.95rem;
          background: rgba(253, 250, 244, 0.82);
          border: 1px solid rgba(216, 202, 182, 0.55);
          border-radius: 12px;
          padding: 0.8rem 0.95rem 0.65rem;
          transition: border-color 0.2s ease, background 0.2s ease;
        }
        .sv-stage-row {
          display: flex;
          align-items: center;
          gap: 0.85rem;
          min-width: 0;
        }
        .sv-node {
          width: 36px;
          height: 36px;
          border-radius: 10px;
          border: 1px solid rgba(217, 142, 35, 0.35);
          background: #ffffff;
          box-shadow: 0 3px 10px rgba(160, 120, 60, 0.07);
          display: flex;
          align-items: center;
          justify-content: center;
          flex-shrink: 0;
        }
        .sv-lane {
          position: relative;
          flex: 1;
          min-width: 48px;
          max-width: 240px;
          height: 16px;
          display: flex;
          align-items: center;
          overflow: hidden;
        }
        .sv-lane-line {
          width: 100%;
          height: 1.5px;
          border-radius: 2px;
        }
        .sv-dot {
          position: absolute;
          left: -8px;
          width: 6px;
          height: 6px;
          border-radius: 50%;
        }
        .sv-stage-meta {
          margin-left: auto;
          text-align: right;
          min-width: 0;
        }
        .sv-micro-track {
          margin-top: 0.65rem;
          height: 3px;
          background: rgba(214, 198, 174, 0.38);
          border-radius: 3px;
          overflow: hidden;
        }
        .sv-micro-fill {
          height: 100%;
          border-radius: 3px;
          transition: width 0.2s ease;
        }
        .sv-list {
          display: flex;
          flex-direction: column;
          margin-top: 0.35rem;
        }
        .sv-list-head,
        .sv-list-row {
          display: grid;
          grid-template-columns: minmax(0, 1.5fr) 90px 90px 68px auto;
          align-items: center;
          gap: 0.75rem;
          padding: 0.78rem 0.25rem;
          border-bottom: 1px solid rgba(216, 202, 182, 0.38);
        }
        .sv-list-head {
          color: #7b818c;
          font-size: 0.75rem;
          font-weight: 600;
          text-transform: uppercase;
          letter-spacing: 0.04em;
          padding-top: 0.25rem;
        }
        .sv-list-row:last-child {
          border-bottom: none;
        }
        .sv-name-cell {
          min-width: 0;
          display: flex;
          align-items: center;
          flex-wrap: wrap;
          gap: 0.4rem;
        }
        .sv-name-text {
          font-weight: 600;
          font-size: 0.9rem;
          color: #1f242d;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
          max-width: 100%;
        }
        .sv-tag {
          padding: 0.14rem 0.46rem;
          border-radius: 6px;
          font-size: 0.66rem;
          font-weight: 650;
          letter-spacing: 0.03em;
        }
        .sv-tag-folder {
          background: #fef3dc;
          color: #a66712;
        }
        .sv-tag-compact {
          background: #e6f4ee;
          color: #266f53;
        }
        .sv-metric {
          font-size: 0.85rem;
          color: #4b5563;
          white-space: nowrap;
        }
        .sv-actions {
          display: flex;
          align-items: center;
          justify-content: flex-end;
          gap: 0.4rem;
          flex-wrap: wrap;
        }
        .sv-btn-sm {
          padding: 0.36rem 0.7rem;
          border-radius: 8px;
          font-size: 0.78rem;
          font-weight: 600;
          text-decoration: none;
          cursor: pointer;
          white-space: nowrap;
          border: 1px solid transparent;
          transition: background 0.15s ease, border-color 0.15s ease;
        }
        .sv-btn-accent {
          background: #fef4e0;
          color: #9e610f;
          border-color: rgba(217, 148, 42, 0.32);
        }
        .sv-btn-accent:hover {
          background: #fce9c5;
        }
        .sv-btn-ghost {
          background: #ffffff;
          color: #374151;
          border-color: rgba(206, 194, 176, 0.7);
        }
        .sv-btn-ghost:hover {
          background: #f6f2ea;
        }
        .sv-btn-danger {
          background: #fdf0f1;
          color: #b83b4a;
          border-color: rgba(201, 74, 88, 0.25);
        }
        .sv-btn-danger:hover {
          background: #fae0e3;
        }
        @keyframes svOrbit {
          from { transform: rotate(0deg); }
          to { transform: rotate(360deg); }
        }
        @keyframes svOrbitRev {
          from { transform: rotate(360deg); }
          to { transform: rotate(0deg); }
        }
        @keyframes svBreathe {
          0%, 100% { transform: scale(1); opacity: 0.85; }
          50% { transform: scale(1.09); opacity: 1; }
        }
        @keyframes svSlide {
          0% { left: -8px; opacity: 0; }
          20% { opacity: 0.9; }
          80% { opacity: 0.9; }
          100% { left: calc(100% + 4px); opacity: 0; }
        }
        @keyframes svShimmer {
          0% { background-position: -200% 0; }
          100% { background-position: 200% 0; }
        }
        @media (max-width: 720px) {
          .sv-upload-row,
          .sv-uncomp-row {
            grid-template-columns: 1fr;
          }
          .sv-list-head {
            display: none;
          }
          .sv-list-row {
            grid-template-columns: 1fr;
            gap: 0.5rem;
            padding: 0.9rem 0;
          }
          .sv-metrics-mobile {
            display: flex;
            flex-wrap: wrap;
            gap: 0.85rem;
          }
          .sv-actions {
            justify-content: flex-start;
            margin-top: 0.2rem;
          }
          .sv-orb-wrap {
            width: 380px;
            height: 380px;
            right: -100px;
            margin-top: -190px;
          }
        }
        @media (min-width: 721px) {
          .sv-metrics-mobile {
            display: contents;
          }
        }
        @media (max-width: 480px) {
          .sv-lane {
            display: none;
          }
        }
      `}</style>

      <div className="sv-ambient" aria-hidden="true">
        <div ref={orbRef} className="sv-orb-wrap">
          <div className={`sv-orb-glow ${isActive ? "is-active" : ""}`} />
          <div className={`sv-ring sv-ring-1 ${isActive ? "is-active" : ""}`}>
            <span className="sv-orbit-dot sv-dot-a" />
          </div>
          <div className={`sv-ring sv-ring-2 ${isActive ? "is-active" : ""}`}>
            <span className="sv-orbit-dot sv-dot-b" />
          </div>
          <div className={`sv-ring sv-ring-3 ${isActive ? "is-active" : ""}`}>
            <span className="sv-orbit-dot sv-dot-c" />
          </div>
        </div>
      </div>

      <div className="sv-page">
        <header className="sv-header">
          <h1 className="sv-title">SplitVault</h1>
          <div className="sv-pills">
            <span className="sv-pill">
              <span className="sv-status-dot" />
              {isActive ? "ACTIVE" : "READY"}
            </span>
            <span className="sv-pill">
              Visits · {visits.toLocaleString()}
            </span>
            <button
              type="button"
              onClick={() => setShowUrlBar((v) => !v)}
              className={`sv-pill sv-pill-btn ${!connected ? "sv-pill-warn" : ""}`}
              title="Set or update your Cloudflare Tunnel backend URL"
            >
              {connected && status ? `${status.workers} Cores · Server URL` : "Connecting... (Set URL)"}
            </button>
          </div>
        </header>

        {(showUrlBar || !connected) && (
          <div className="sv-url-drawer">
            <span className="sv-stat-label" style={{ whiteSpace: "nowrap" }}>
              Backend URL
            </span>
            <input
              type="text"
              placeholder="https://your-tunnel-name.trycloudflare.com"
              value={apiInput}
              onChange={(e) => setApiInput(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && handleSaveApiBase()}
              className="sv-input"
              style={{ flex: 1, minWidth: 220 }}
            />
            <button type="button" onClick={handleSaveApiBase} className="sv-btn-primary">
              Connect
            </button>
          </div>
        )}

        <section className="sv-stats">
          <div className="sv-card">
            <div className="sv-stat-label">Stored Items</div>
            <div className="sv-stat-val">{status?.versions.length ?? 0}</div>
          </div>
          <div className="sv-card">
            <div className="sv-stat-label">Main Store</div>
            <div className="sv-stat-val">{formatBytes(status?.main_store_bytes ?? 0)}</div>
          </div>
          <div className="sv-card">
            <div className="sv-stat-label">Private Vault</div>
            <div className="sv-stat-val">{formatBytes(status?.private_vault_bytes ?? 0)}</div>
          </div>
        </section>

        <section className="sv-card sv-section">
          <div className="sv-card-top">
            <h3 className="sv-section-title">
              Upload <span className="sv-muted">· Max {maxUploadMb} MB</span>
            </h3>
            <div className="sv-segmented">
              <button
                onClick={() => switchUploadMode("file")}
                disabled={uploading}
                className={`sv-seg-btn ${uploadMode === "file" ? "sv-seg-active" : ""}`}
              >
                Single File
              </button>
              <button
                onClick={() => switchUploadMode("folder")}
                disabled={uploading}
                className={`sv-seg-btn ${uploadMode === "folder" ? "sv-seg-active" : ""}`}
              >
                Folder
              </button>
            </div>
          </div>

          <div className="sv-mode-bar">
            <span className="sv-stat-label">Mode</span>
            <div className="sv-segmented">
              <button
                onClick={() => setCompressionMode("lossless")}
                disabled={uploading}
                className={`sv-seg-btn ${compressionMode === "lossless" ? "sv-seg-active-amber" : ""}`}
              >
                Lossless
              </button>
              <button
                onClick={() => setCompressionMode("compact")}
                disabled={uploading}
                className={`sv-seg-btn ${compressionMode === "compact" ? "sv-seg-active-amber" : ""}`}
              >
                Compact
              </button>
            </div>
          </div>

          <div className="sv-upload-row">
            <input
              key={uploadMode}
              ref={fileInputRef}
              type="file"
              onChange={handleFileChange}
              className="sv-input"
              {...folderInputProps}
            />
            <input
              type="text"
              placeholder={uploadMode === "folder" ? "Folder name" : "File name"}
              value={version}
              onChange={(e) => setVersion(e.target.value)}
              className="sv-input"
            />
            <button
              onClick={handleUpload}
              disabled={uploading || isOversized}
              className="sv-btn-primary"
            >
              {uploading ? `${uploadPct}%` : "Upload"}
            </button>
          </div>

          <div
            className="sv-stage"
            onMouseEnter={() => setStageHovered(true)}
            onMouseLeave={() => setStageHovered(false)}
            onClick={() => !uploading && fileInputRef.current?.click()}
            style={{
              borderColor:
                stageHovered || isActive || visualState === "error"
                  ? accentColor
                  : "rgba(216, 202, 182, 0.55)",
              cursor: uploading ? "default" : "pointer",
            }}
          >
            <div className="sv-stage-row">
              <div className="sv-node" style={{ borderColor: accentColor }}>
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke={accentColor} strokeWidth="1.8">
                  {uploadMode === "folder" ? (
                    <path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7z" />
                  ) : (
                    <>
                      <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
                      <polyline points="14 2 14 8 20 8" />
                    </>
                  )}
                </svg>
              </div>

              <div className="sv-lane">
                <div className="sv-lane-line" style={{ background: `${accentColor}38` }} />
                {[0, 1, 2].map((i) => (
                  <span
                    key={i}
                    className="sv-dot"
                    style={{
                      background: accentColor,
                      animation: isActive
                        ? `svSlide ${visualState === "processing" ? "1.1s" : "1.6s"} linear infinite`
                        : (stageHovered || visualState === "ready") && visualState !== "error"
                        ? "svSlide 2.8s linear infinite"
                        : "none",
                      animationDelay: `${i * 0.45}s`,
                      opacity:
                        isActive || ((stageHovered || visualState === "ready") && visualState !== "error")
                          ? 0.9
                          : 0,
                    }}
                  />
                ))}
              </div>

              <div className="sv-node" style={{ borderColor: accentColor, borderRadius: "50%" }}>
                {visualState === "done" ? (
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#2e8b68" strokeWidth="2.2">
                    <polyline points="20 6 9 17 4 12" />
                  </svg>
                ) : (
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke={accentColor} strokeWidth="1.8">
                    <rect x="4" y="4" width="16" height="16" rx="3" />
                    <circle cx="12" cy="12" r="2.5" />
                  </svg>
                )}
              </div>

              <div className="sv-stage-meta">
                <div style={{ fontSize: "0.84rem", fontWeight: 650, color: accentColor }}>
                  {visualState === "idle" && "Ready"}
                  {visualState === "ready" &&
                    (uploadMode === "folder"
                      ? `${selectedFiles.length} files · ${formatBytes(selectedTotal)}`
                      : formatBytes(selectedTotal))}
                  {visualState === "uploading" && `Uploading ${uploadPct}%`}
                  {visualState === "processing" && "Finalizing..."}
                  {visualState === "done" && "Saved"}
                  {visualState === "error" && (isOversized ? "Limit Exceeded" : "Upload Failed")}
                </div>
                {uploadSummary && (
                  <div
                    style={{
                      fontSize: "0.76rem",
                      color: visualState === "error" ? "#b83b4a" : "#6b7280",
                      marginTop: 2,
                    }}
                  >
                    {uploadSummary}
                  </div>
                )}
              </div>
            </div>

            <div className="sv-micro-track">
              <div
                className="sv-micro-fill"
                style={{
                  width:
                    visualState === "done" || visualState === "processing"
                      ? "100%"
                      : visualState === "uploading"
                      ? `${uploadPct}%`
                      : "0%",
                  background:
                    visualState === "processing"
                      ? "linear-gradient(90deg, #e59a24, #f5c469, #e59a24)"
                      : accentColor,
                  backgroundSize: visualState === "processing" ? "200% 100%" : "auto",
                  animation: visualState === "processing" ? "svShimmer 1.6s linear infinite" : "none",
                }}
              />
            </div>
          </div>
        </section>

        <section className="sv-card sv-section">
          <div className="sv-card-top" style={{ marginBottom: "0.75rem" }}>
            <h3 className="sv-section-title">Uncompress (.svault)</h3>
          </div>
          <div className="sv-uncomp-row">
            <input
              ref={svaultInputRef}
              type="file"
              onChange={handleSvaultChange}
              className="sv-input"
            />
            <button
              onClick={handleUncompress}
              disabled={uncompressing}
              className="sv-btn-primary"
            >
              {uncompressing ? "Restoring..." : "Restore & Download"}
            </button>
          </div>
          {uncompError && (
            <div style={{ marginTop: "0.65rem", fontSize: "0.84rem", color: "#b83b4a" }}>
              {uncompError}
            </div>
          )}
          {uncompResult && (
            <div style={{ marginTop: "0.6rem" }}>
              <a
                href={`${apiBase}${uncompResult.download_url}`}
                style={{ color: "#b46d0e", fontSize: "0.85rem", fontWeight: 600 }}
              >
                Download {uncompResult.filename} ({formatBytes(uncompResult.restored_bytes)})
              </a>
            </div>
          )}
        </section>

        <section className="sv-card">
          <div className="sv-card-top" style={{ marginBottom: "0.5rem" }}>
            <h3 className="sv-section-title">Stored Versions</h3>
          </div>

          <div className="sv-list">
            <div className="sv-list-head">
              <div>Name</div>
              <div>Before</div>
              <div>After</div>
              <div>Time</div>
              <div style={{ textAlign: "right" }}>Actions</div>
            </div>

            {!status || status.versions.length === 0 ? (
              <div style={{ padding: "1rem 0.25rem", color: "#7b818c", fontSize: "0.88rem" }}>
                No files stored yet.
              </div>
            ) : (
              status.versions.map((item) => (
                <div key={item.version} className="sv-list-row">
                  <div className="sv-name-cell">
                    <span className="sv-name-text" title={item.version}>
                      {item.version}
                    </span>
                    {item.is_dir && <span className="sv-tag sv-tag-folder">FOLDER</span>}
                    {item.mode === "compact" && <span className="sv-tag sv-tag-compact">COMPACT</span>}
                  </div>

                  <div className="sv-metrics-mobile">
                    <div className="sv-metric">{formatBytes(item.original_bytes)}</div>
                    <div className="sv-metric">{formatBytes(item.compressed_bytes)}</div>
                    <div className="sv-metric">
                      {item.time_sec !== null ? `${item.time_sec} s` : "—"}
                    </div>
                  </div>

                  <div className="sv-actions">
                    <a
                      href={`${apiBase}/api/export/${encodeURIComponent(item.version)}`}
                      className="sv-btn-sm sv-btn-accent"
                    >
                      Download .svault
                    </a>
                    <a
                      href={`${apiBase}/api/download/${encodeURIComponent(item.version)}`}
                      className="sv-btn-sm sv-btn-ghost"
                    >
                      {item.is_dir ? "Download (.zip)" : "Download"}
                    </a>
                    <button
                      onClick={() => handleDelete(item.version)}
                      className="sv-btn-sm sv-btn-danger"
                    >
                      Delete
                    </button>
                  </div>
                </div>
              ))
            )}
          </div>
        </section>
      </div>
    </div>
  );
}