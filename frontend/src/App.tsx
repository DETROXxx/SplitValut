import { useEffect, useState, useRef } from "react";

interface User {
  id: string;
  username: string;
}

interface VersionItem {
  version: string;
  original_bytes: number | null;
  compressed_bytes: number | null;
  time_sec: number | null;
}

interface VaultStatus {
  versions: VersionItem[];
  main_store_bytes: number;
  private_vault_bytes: number;
  workers: number;
  max_upload_mb?: number;
}

interface UncompressResult {
  filename: string;
  compressed_bytes: number;
  restored_bytes: number;
  time_sec: number;
  download_url: string;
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
  const [user, setUser] = useState<User | null>(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [authMode, setAuthMode] = useState<"login" | "register">("login");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [authError, setAuthError] = useState<string | null>(null);

  const [status, setStatus] = useState<VaultStatus | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [version, setVersion] = useState("");
  const [uploading, setUploading] = useState(false);
  const [uploadPct, setUploadPct] = useState<number>(0);
  const [message, setMessage] = useState<{ text: string; isError?: boolean } | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const [svaultFile, setSvaultFile] = useState<File | null>(null);
  const [uncompressing, setUncompressing] = useState(false);
  const [uncompMsg, setUncompMsg] = useState<{ text: string; isError?: boolean } | null>(null);
  const [uncompResult, setUncompResult] = useState<UncompressResult | null>(null);
  const svaultInputRef = useRef<HTMLInputElement | null>(null);

  const refreshStatus = async () => {
    try {
      const res = await fetch("/api/status");
      if (res.status === 401) {
        setUser(null);
        return;
      }
      if (!res.ok) throw new Error("Failed to fetch vault status");
      setStatus(await res.json());
    } catch (err) {
      setMessage({ text: `Connection error: ${(err as Error).message}`, isError: true });
    }
  };

  useEffect(() => {
    fetch("/api/auth/me")
      .then((res) => (res.ok ? res.json() : null))
      .then((u) => {
        setUser(u);
        setAuthChecked(true);
      })
      .catch(() => setAuthChecked(true));
  }, []);

  useEffect(() => {
    if (user) refreshStatus();
  }, [user]);

  const handleAuthSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setAuthError(null);
    const endpoint = authMode === "login" ? "/api/auth/login" : "/api/auth/register";
    const res = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    const data = await res.json();
    if (!res.ok) {
      setAuthError(data.detail || "Authentication failed.");
      return;
    }
    setUser(data);
    setUsername("");
    setPassword("");
  };

  const handleLogout = async () => {
    await fetch("/api/auth/logout", { method: "POST" });
    setUser(null);
    setStatus(null);
    setMessage(null);
  };

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const selected = e.target.files?.[0] ?? null;
    setFile(selected);
    if (selected && !version.trim()) setVersion(selected.name);
  };

  const handleUpload = async () => {
    if (!file || !version.trim()) {
      setMessage({ text: "Select a file and enter a version tag.", isError: true });
      return;
    }

    const CHUNK_SIZE = 16 * 1024 * 1024; // 16 MB per chunk
    setUploading(true);
    setUploadPct(0);
    setMessage({ text: `Starting chunked upload (${formatBytes(file.size)})...` });

    let uploadId: string | null = null;
    try {
      const initFd = new FormData();
      initFd.append("version", version.trim());
      initFd.append("filename", file.name);
      const initRes = await fetch("/api/upload/init", { method: "POST", body: initFd });
      if (!initRes.ok) throw new Error((await initRes.json()).detail || "Failed to start upload");
      uploadId = (await initRes.json()).upload_id;

      let offset = 0;
      while (offset < file.size) {
        const end = Math.min(offset + CHUNK_SIZE, file.size);
        const chunkFd = new FormData();
        chunkFd.append("upload_id", uploadId!);
        chunkFd.append("chunk", file.slice(offset, end), file.name);

        const chunkRes = await fetch("/api/upload/chunk", { method: "POST", body: chunkFd });
        if (!chunkRes.ok) throw new Error((await chunkRes.json()).detail || "Chunk upload failed");

        offset = end;
        setUploadPct(Math.round((offset / file.size) * 100));
      }

      setMessage({ text: "Upload complete. Compressing & Merkle-verifying on server..." });
      const doneFd = new FormData();
      doneFd.append("upload_id", uploadId!);
      const doneRes = await fetch("/api/upload/complete", { method: "POST", body: doneFd });
      const data = await doneRes.json();
      if (!doneRes.ok) throw new Error(data.detail || "Compression failed");

      setMessage({
        text: `Uploaded '${data.version}' | Before: ${formatBytes(data.original_bytes)} → After: ${formatBytes(data.compressed_bytes)} | Time: ${data.time_sec} s`,
      });
      setVersion("");
      setFile(null);
      setUploadPct(0);
      if (fileInputRef.current) fileInputRef.current.value = "";
      refreshStatus();
    } catch (err) {
      if (uploadId) {
        const abortFd = new FormData();
        abortFd.append("upload_id", uploadId);
        fetch("/api/upload/abort", { method: "POST", body: abortFd }).catch(() => {});
      }
      setMessage({ text: `Error: ${(err as Error).message}`, isError: true });
    } finally {
      setUploading(false);
    }
  };

  const handleDelete = async (ver: string) => {
    if (!window.confirm(`Delete '${ver}' and automatically reclaim disk space?`)) return;
    setMessage({ text: `Deleting '${ver}' and reclaiming space...` });
    const res = await fetch(`/api/version/${encodeURIComponent(ver)}`, { method: "DELETE" });
    if (res.ok) {
      setMessage({ text: `Deleted '${ver}' and reclaimed space.` });
      refreshStatus();
    } else {
      setMessage({ text: `Failed to delete '${ver}'.`, isError: true });
    }
  };

  const handleUncompress = async () => {
    if (!svaultFile) {
      setUncompMsg({ text: "Select a .svault compressed file first.", isError: true });
      return;
    }
    setUncompressing(true);
    setUncompResult(null);
    setUncompMsg({ text: "Uncompressing and verifying Merkle Root..." });

    const formData = new FormData();
    formData.append("file", svaultFile);

    try {
      const res = await fetch("/api/uncompress", { method: "POST", body: formData });
      const data: UncompressResult & { detail?: string } = await res.json();
      if (!res.ok) throw new Error(data.detail || "Uncompress failed");

      setUncompResult(data);
      setUncompMsg({
        text: `Restored '${data.filename}' | Compressed: ${formatBytes(data.compressed_bytes)} → Original: ${formatBytes(data.restored_bytes)} | Time: ${data.time_sec} s (Merkle Verified)`,
      });
      setSvaultFile(null);
      if (svaultInputRef.current) svaultInputRef.current.value = "";
      window.location.href = data.download_url;
    } catch (err) {
      setUncompMsg({ text: `Error: ${(err as Error).message}`, isError: true });
    } finally {
      setUncompressing(false);
    }
  };

  if (!authChecked) {
    return <div style={{ ...styles.page, textAlign: "center", paddingTop: "5rem" }}>Loading SplitVault...</div>;
  }

  if (!user) {
    return (
      <div style={{ ...styles.page, maxWidth: 420, paddingTop: "5rem" }}>
        <div style={styles.card}>
          <h2 style={{ marginTop: 0 }}>SplitVault {authMode === "login" ? "Sign In" : "Create Account"}</h2>
          <form onSubmit={handleAuthSubmit} style={{ display: "flex", flexDirection: "column", gap: "0.75rem" }}>
            <input
              type="text"
              placeholder="Username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              required
              style={styles.input}
            />
            <input
              type="password"
              placeholder="Password (6+ chars)"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              style={styles.input}
            />
            <button type="submit" style={styles.primaryBtn}>
              {authMode === "login" ? "Sign In" : "Register"}
            </button>
          </form>
          {authError && <div style={{ color: "#ef4444", marginTop: "0.75rem", fontSize: "0.9rem" }}>{authError}</div>}
          <div style={{ marginTop: "1rem", fontSize: "0.85rem", color: "#94a3b8" }}>
            {authMode === "login" ? "Need an account? " : "Already have an account? "}
            <button
              onClick={() => { setAuthMode(authMode === "login" ? "register" : "login"); setAuthError(null); }}
              style={{ background: "none", border: "none", color: "#38bdf8", cursor: "pointer", padding: 0 }}
            >
              {authMode === "login" ? "Register" : "Sign In"}
            </button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div style={styles.page}>
      <header style={styles.header}>
        <h1 style={{ margin: 0, fontSize: "1.75rem" }}>SplitVault Console</h1>
        <div style={{ display: "flex", gap: "0.75rem", alignItems: "center" }}>
          <span style={{ color: "#94a3b8", fontSize: "0.9rem" }}>{user.username}</span>
          <span style={styles.badge}>
            {status ? `${status.workers} CPU Cores Active` : "Connecting..."}
          </span>
          <button onClick={handleLogout} style={styles.secondaryBtn}>Logout</button>
        </div>
      </header>

      <section style={styles.grid}>
        <div style={styles.card}>
          <div style={styles.label}>Stored Versions</div>
          <div style={styles.stat}>{status?.versions.length ?? 0}</div>
        </div>
        <div style={styles.card}>
          <div style={styles.label}>Main Store (Compressed)</div>
          <div style={styles.stat}>{formatBytes(status?.main_store_bytes ?? 0)}</div>
        </div>
        <div style={styles.card}>
          <div style={styles.label}>Private Vault (Encrypted/Noise)</div>
          <div style={styles.stat}>{formatBytes(status?.private_vault_bytes ?? 0)}</div>
        </div>
      </section>

      <section style={{ ...styles.card, marginBottom: "1.5rem" }}>
        <h3 style={{ marginTop: 0 }}>
          Upload & Compress File {status?.max_upload_mb ? `(Max ${status.max_upload_mb} MB)` : ""}
        </h3>
        <div style={styles.row}>
          <input ref={fileInputRef} type="file" onChange={handleFileChange} style={styles.input} />
          <input
            type="text"
            placeholder="Version tag (e.g., report_v1.pdf)"
            value={version}
            onChange={(e) => setVersion(e.target.value)}
            style={styles.input}
          />
          <button onClick={handleUpload} disabled={uploading} style={styles.primaryBtn}>
            {uploading ? `Uploading ${uploadPct}%` : "Upload"}
          </button>
        </div>
        {uploading && (
          <div style={styles.progressTrack}>
            <div style={{ ...styles.progressFill, width: `${uploadPct}%` }} />
          </div>
        )}
        {message && (
          <div style={{ marginTop: "0.75rem", fontSize: "0.9rem", color: message.isError ? "#ef4444" : "#22c55e" }}>
            {message.text}
          </div>
        )}
      </section>

      <section style={{ ...styles.card, marginBottom: "1.5rem" }}>
        <h3 style={{ marginTop: 0 }}>Uncompress a SplitVault File (.svault)</h3>
        <div style={styles.row}>
          <input
            ref={svaultInputRef}
            type="file"
            accept=".svault"
            onChange={(e) => setSvaultFile(e.target.files?.[0] ?? null)}
            style={styles.input}
          />
          <button onClick={handleUncompress} disabled={uncompressing} style={styles.primaryBtn}>
            {uncompressing ? "Uncompressing..." : "Uncompress & Download"}
          </button>
        </div>
        {uncompMsg && (
          <div style={{ marginTop: "0.75rem", fontSize: "0.9rem", color: uncompMsg.isError ? "#ef4444" : "#22c55e" }}>
            {uncompMsg.text}
          </div>
        )}
        {uncompResult && (
          <div style={{ marginTop: "0.5rem" }}>
            <a href={uncompResult.download_url} style={{ color: "#38bdf8", fontSize: "0.9rem" }}>
              Click here if download did not start automatically ({uncompResult.filename})
            </a>
          </div>
        )}
      </section>

      <section style={styles.card}>
        <h3 style={{ marginTop: 0 }}>Stored Versions</h3>
        <table style={styles.table}>
          <thead>
            <tr>
              <th style={styles.th}>Version</th>
              <th style={styles.th}>Before</th>
              <th style={styles.th}>After (.svault)</th>
              <th style={styles.th}>Time</th>
              <th style={{ ...styles.th, textAlign: "right" }}>Actions</th>
            </tr>
          </thead>
          <tbody>
            {!status || status.versions.length === 0 ? (
              <tr>
                <td colSpan={5} style={{ ...styles.td, color: "#94a3b8" }}>No versions stored yet.</td>
              </tr>
            ) : (
              status.versions.map((item) => (
                <tr key={item.version}>
                  <td style={styles.td}><strong>{item.version}</strong></td>
                  <td style={styles.td}>{formatBytes(item.original_bytes)}</td>
                  <td style={styles.td}>{formatBytes(item.compressed_bytes)}</td>
                  <td style={styles.td}>{item.time_sec !== null ? `${item.time_sec} s` : "—"}</td>
                  <td style={{ ...styles.td, textAlign: "right", whiteSpace: "nowrap" }}>
                    <a
                      href={`/api/export/${encodeURIComponent(item.version)}`}
                      style={{ ...styles.primaryBtn, padding: "0.4rem 0.75rem", fontSize: "0.8rem", textDecoration: "none", marginRight: "0.4rem" }}
                    >
                      Download .svault
                    </a>
                    <a
                      href={`/api/download/${encodeURIComponent(item.version)}`}
                      style={{ ...styles.secondaryBtn, textDecoration: "none", marginRight: "0.4rem" }}
                    >
                      Original
                    </a>
                    <button onClick={() => handleDelete(item.version)} style={styles.dangerBtn}>Delete</button>
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </section>
    </div>
  );
}

const styles: Record<string, React.CSSProperties> = {
  page: { maxWidth: 960, margin: "0 auto", padding: "2rem", color: "#f8fafc", fontFamily: "system-ui, sans-serif" },
  header: { display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "1rem" },
  badge: { background: "#0284c7", padding: "0.3rem 0.7rem", borderRadius: 6, fontSize: "0.85rem", fontWeight: 600 },
  grid: { display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: "1rem", marginBottom: "1.5rem" },
  card: { background: "#1e293b", padding: "1.25rem", borderRadius: 10, border: "1px solid #334155" },
  label: { color: "#94a3b8", fontSize: "0.85rem" },
  stat: { fontSize: "1.5rem", fontWeight: 700, marginTop: "0.25rem" },
  row: { display: "flex", gap: "0.75rem", flexWrap: "wrap", alignItems: "center" },
  input: { flex: 1, background: "#0f172a", color: "#f8fafc", border: "1px solid #475569", padding: "0.6rem", borderRadius: 6 },
  primaryBtn: { background: "#38bdf8", color: "#0f172a", border: "none", padding: "0.65rem 1.2rem", borderRadius: 6, fontWeight: 600, cursor: "pointer" },
  secondaryBtn: { background: "#334155", color: "#f8fafc", border: "none", padding: "0.45rem 0.85rem", borderRadius: 6, fontSize: "0.8rem", cursor: "pointer" },
  dangerBtn: { background: "#ef4444", color: "#fff", border: "none", padding: "0.45rem 0.85rem", borderRadius: 6, fontSize: "0.8rem", cursor: "pointer" },
  progressTrack: { marginTop: "0.75rem", height: 8, background: "#0f172a", borderRadius: 4, overflow: "hidden" },
  progressFill: { height: "100%", background: "#38bdf8", transition: "width 0.15s ease" },
  table: { width: "100%", borderCollapse: "collapse", marginTop: "0.5rem" },
  th: { textAlign: "left", padding: "0.75rem", borderBottom: "1px solid #334155", color: "#94a3b8", fontSize: "0.85rem" },
  td: { padding: "0.75rem", borderBottom: "1px solid #334155" },
};