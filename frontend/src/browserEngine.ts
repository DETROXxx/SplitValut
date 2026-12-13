import {
  zipSync,
  unzipSync,
  deflateSync,
  inflateSync,
  strToU8,
  strFromU8,
} from "fflate";

export interface VersionItem {
  version: string;
  original_bytes: number;
  compressed_bytes: number;
  time_sec: number;
  is_dir: boolean;
  mode: "lossless" | "compact";
}

export interface VaultStatus {
  versions: VersionItem[];
  main_store_bytes: number;
  private_vault_bytes: number;
  workers: number;
  max_upload_mb: number;
}

export interface UncompressResult {
  filename: string;
  compressed_bytes: number;
  restored_bytes: number;
  time_sec: number;
  blob: Blob;
}

interface FileRecipeEntry {
  path: string;
  merkle_root: string;
  recipe: [string, "m" | "e"][];
}

interface VaultManifest {
  type: "file" | "dir";
  version: string;
  merkle_root: string;
  recipe?: [string, "m" | "e"][];
  dirs?: string[];
  files?: FileRecipeEntry[];
}

const DB_NAME = "SplitVaultBrowserDB";
const DB_VERSION = 1;

// Deterministic 256-entry Gear hash table (matches Python SplitVault engine)
const GEAR_TABLE = (() => {
  const table = new Uint32Array(256);
  let state = 0x2a8f91c3;
  for (let i = 0; i < 256; i++) {
    state ^= state << 13;
    state ^= state >>> 17;
    state ^= state << 5;
    table[i] = state >>> 0;
  }
  return table;
})();

function toArrayBuffer(u8: Uint8Array): ArrayBuffer {
  const copy = new Uint8Array(u8.byteLength);
  copy.set(u8);
  return copy.buffer;
}

async function sha256Digest(data: Uint8Array): Promise<Uint8Array> {
  const buf = await crypto.subtle.digest("SHA-256", toArrayBuffer(data));
  return new Uint8Array(buf);
}

function bytesToHex(bytes: Uint8Array): string {
  let hex = "";
  for (let i = 0; i < bytes.length; i++) {
    hex += bytes[i].toString(16).padStart(2, "0");
  }
  return hex;
}

async function sha256Hex(data: Uint8Array): Promise<string> {
  return bytesToHex(await sha256Digest(data));
}

function* fastcdcChunks(
  data: Uint8Array,
  minSize = 4096,
  avgSize = 16384,
  maxSize = 65536
): Generator<Uint8Array> {
  const n = data.length;
  if (n === 0) return;

  const mask = (avgSize - 1) >>> 0;
  let start = 0;

  while (start < n) {
    let fp = 0;
    const limit = Math.min(start + maxSize, n);
    let cut = limit;

    for (let i = start; i < limit; i++) {
      fp = (((fp << 1) >>> 0) + GEAR_TABLE[data[i]]) >>> 0;
      const chunkLen = i - start + 1;
      if (chunkLen >= minSize && ((fp & mask) === 0 || chunkLen >= maxSize)) {
        cut = i + 1;
        break;
      }
    }

    yield data.subarray(start, cut);
    start = cut;
  }
}

function calculateEntropy(data: Uint8Array): number {
  const n = data.length;
  if (n === 0) return 0;

  const counts = new Uint32Array(256);
  for (let i = 0; i < n; i++) {
    counts[data[i]]++;
  }

  let entropy = 0;
  for (let i = 0; i < 256; i++) {
    const c = counts[i];
    if (c > 0) {
      const p = c / n;
      entropy -= p * Math.log2(p);
    }
  }
  return entropy;
}

function openVaultDB(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains("main_chunks")) {
        db.createObjectStore("main_chunks");
      }
      if (!db.objectStoreNames.contains("residual_chunks")) {
        db.createObjectStore("residual_chunks");
      }
      if (!db.objectStoreNames.contains("versions")) {
        db.createObjectStore("versions", { keyPath: "meta.version" });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error ?? new Error("Failed to open browser vault DB"));
  });
}

function idbReq<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error("IndexedDB operation failed"));
  });
}

function txDone(tx: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error ?? new Error("IndexedDB transaction failed"));
    tx.onabort = () => reject(tx.error ?? new Error("IndexedDB transaction aborted"));
  });
}

export async function getBrowserVaultStatus(): Promise<VaultStatus> {
  const db = await openVaultDB();
  const tx = db.transaction(["versions", "main_chunks", "residual_chunks"], "readonly");

  const versionRecords = await idbReq(
    tx.objectStore("versions").getAll() as IDBRequest<{ meta: VersionItem }[]>
  );
  const mainValues = await idbReq(
    tx.objectStore("main_chunks").getAll() as IDBRequest<Uint8Array[]>
  );
  const resValues = await idbReq(
    tx.objectStore("residual_chunks").getAll() as IDBRequest<Uint8Array[]>
  );
  await txDone(tx);
  db.close();

  let mainBytes = 0;
  for (const v of mainValues) mainBytes += v.byteLength;

  let resBytes = 0;
  for (const v of resValues) resBytes += v.byteLength;

  return {
    versions: versionRecords.map((r) => r.meta),
    main_store_bytes: mainBytes,
    private_vault_bytes: resBytes,
    workers: typeof navigator !== "undefined" ? navigator.hardwareConcurrency || 4 : 4,
    max_upload_mb: 500,
  };
}

async function processFileChunks(
  bytes: Uint8Array,
  level: 6 | 9,
  mainMap: Map<string, Uint8Array>,
  resMap: Map<string, Uint8Array>
): Promise<{ merkleRoot: string; recipe: [string, "m" | "e"][] }> {
  const recipe: [string, "m" | "e"][] = [];
  const merkleParts: Uint8Array[] = [];

  for (const chunk of fastcdcChunks(bytes)) {
    const digest = await sha256Digest(chunk);
    merkleParts.push(digest);
    const hash = bytesToHex(digest);

    if (mainMap.has(hash)) {
      recipe.push([hash, "m"]);
      continue;
    }
    if (resMap.has(hash)) {
      recipe.push([hash, "e"]);
      continue;
    }

    const entropy = calculateEntropy(chunk);
    if (entropy > 7.2) {
      resMap.set(hash, new Uint8Array(chunk));
      recipe.push([hash, "e"]);
    } else {
      const compressed = deflateSync(chunk, { level });
      mainMap.set(hash, compressed);
      recipe.push([hash, "m"]);
    }
  }

  const combinedMerkle = new Uint8Array(merkleParts.length * 32);
  merkleParts.forEach((d, idx) => combinedMerkle.set(d, idx * 32));
  const merkleRoot = await sha256Hex(combinedMerkle);

  return { merkleRoot, recipe };
}

function buildSvaultBytes(
  manifest: VaultManifest,
  mainMap: Map<string, Uint8Array>,
  resMap: Map<string, Uint8Array>,
  level: 6 | 9
): Uint8Array {
  const recipes =
    manifest.type === "dir" && manifest.files
      ? manifest.files.map((f) => f.recipe)
      : manifest.recipe
      ? [manifest.recipe]
      : [];

  const neededMain = new Set<string>();
  const neededRes = new Set<string>();
  for (const r of recipes) {
    for (const [h, dest] of r) {
      if (dest === "e") neededRes.add(h);
      else neededMain.add(h);
    }
  }

  const mainChunks: Uint8Array[] = [];
  const mainIndex: Record<string, [number, number]> = {};
  let mainOffset = 0;

  for (const h of neededMain) {
    const stored = mainMap.get(h);
    if (!stored) throw new Error(`Missing main chunk ${h}`);
    const raw = inflateSync(stored);
    mainIndex[h] = [mainOffset, raw.byteLength];
    mainChunks.push(raw);
    mainOffset += raw.byteLength;
  }

  const resChunks: Uint8Array[] = [];
  const resIndex: Record<string, [number, number]> = {};
  let resOffset = 0;

  for (const h of neededRes) {
    const raw = resMap.get(h);
    if (!raw) throw new Error(`Missing residual chunk ${h}`);
    resIndex[h] = [resOffset, raw.byteLength];
    resChunks.push(raw);
    resOffset += raw.byteLength;
  }

  const archiveEntries: Record<string, Uint8Array> = {
    "manifest.zst": deflateSync(strToU8(JSON.stringify(manifest)), { level }),
  };

  if (neededMain.size > 0) {
    const mainPack = new Uint8Array(mainOffset);
    let pos = 0;
    for (const c of mainChunks) {
      mainPack.set(c, pos);
      pos += c.byteLength;
    }
    archiveEntries["main_index.zst"] = deflateSync(strToU8(JSON.stringify(mainIndex)), { level });
    archiveEntries["main_pack.zst"] = deflateSync(mainPack, { level });
  }

  if (neededRes.size > 0) {
    const resBin = new Uint8Array(resOffset);
    let pos = 0;
    for (const c of resChunks) {
      resBin.set(c, pos);
      pos += c.byteLength;
    }
    archiveEntries["res_index.zst"] = deflateSync(strToU8(JSON.stringify(resIndex)), { level });
    archiveEntries["residuals.bin"] = resBin;
  }

  return zipSync(archiveEntries, { level: 0 });
}

export async function commitFilesInBrowser(
  files: File[],
  version: string,
  isDir: boolean,
  mode: "lossless" | "compact",
  onProgress: (pct: number) => void
): Promise<VersionItem> {
  const t0 = performance.now();
  const level: 6 | 9 = mode === "compact" ? 9 : 6;

  const db = await openVaultDB();
  const readTx = db.transaction(["main_chunks", "residual_chunks"], "readonly");
  const mainStore = readTx.objectStore("main_chunks");
  const resStore = readTx.objectStore("residual_chunks");

  const mainKeys = (await idbReq(mainStore.getAllKeys())) as string[];
  const mainVals = (await idbReq(mainStore.getAll())) as Uint8Array[];
  const resKeys = (await idbReq(resStore.getAllKeys())) as string[];
  const resVals = (await idbReq(resStore.getAll())) as Uint8Array[];
  await txDone(readTx);

  const mainMap = new Map<string, Uint8Array>();
  mainKeys.forEach((k, i) => mainMap.set(k, mainVals[i]));

  const resMap = new Map<string, Uint8Array>();
  resKeys.forEach((k, i) => resMap.set(k, resVals[i]));

  const existingMainCount = mainMap.size;
  const existingResCount = resMap.size;

  const totalBytes = files.reduce((acc, f) => acc + f.size, 0);
  let processedBytes = 0;
  let manifest: VaultManifest;

  if (!isDir) {
    const file = files[0];
    const bytes = new Uint8Array(await file.arrayBuffer());
    onProgress(40);
    const { merkleRoot, recipe } = await processFileChunks(bytes, level, mainMap, resMap);
    onProgress(85);
    manifest = {
      type: "file",
      version,
      merkle_root: merkleRoot,
      recipe,
    };
  } else {
    const dirSet = new Set<string>();
    const fileEntries: FileRecipeEntry[] = [];
    const folderMerkleParts: string[] = [];

    for (const file of files) {
      const rawRel =
        (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name;
      const relPath = rawRel.replace(/^[^/]+\//, "") || file.name;

      const slashIdx = relPath.lastIndexOf("/");
      if (slashIdx > 0) {
        dirSet.add(relPath.slice(0, slashIdx));
      }

      const bytes = new Uint8Array(await file.arrayBuffer());
      const { merkleRoot, recipe } = await processFileChunks(bytes, level, mainMap, resMap);
      fileEntries.push({
        path: relPath,
        merkle_root: merkleRoot,
        recipe,
      });
      folderMerkleParts.push(`${relPath}:${merkleRoot}\n`);

      processedBytes += file.size;
      onProgress(totalBytes > 0 ? Math.min(90, Math.round((processedBytes / totalBytes) * 90)) : 90);
    }

    const folderMerkleRoot = await sha256Hex(strToU8(folderMerkleParts.join("")));
    manifest = {
      type: "dir",
      version,
      merkle_root: folderMerkleRoot,
      dirs: Array.from(dirSet),
      files: fileEntries,
    };
  }

  const svaultBytes = buildSvaultBytes(manifest, mainMap, resMap, level);
  const elapsedSec = Number(((performance.now() - t0) / 1000).toFixed(2));

  const meta: VersionItem = {
    version,
    original_bytes: totalBytes,
    compressed_bytes: svaultBytes.byteLength,
    time_sec: elapsedSec,
    is_dir: isDir,
    mode,
  };

  const writeTx = db.transaction(["main_chunks", "residual_chunks", "versions"], "readwrite");
  const wMain = writeTx.objectStore("main_chunks");
  const wRes = writeTx.objectStore("residual_chunks");

  let idx = 0;
  for (const [k, v] of mainMap.entries()) {
    if (idx >= existingMainCount) wMain.put(v, k);
    idx++;
  }
  idx = 0;
  for (const [k, v] of resMap.entries()) {
    if (idx >= existingResCount) wRes.put(v, k);
    idx++;
  }

  writeTx.objectStore("versions").put({ meta, manifest });
  await txDone(writeTx);
  db.close();
  onProgress(100);

  return meta;
}

export async function exportSvaultInBrowser(version: string): Promise<{ blob: Blob; filename: string }> {
  const db = await openVaultDB();
  const tx = db.transaction(["versions", "main_chunks", "residual_chunks"], "readonly");

  const record = (await idbReq(tx.objectStore("versions").get(version))) as
    | { meta: VersionItem; manifest: VaultManifest }
    | undefined;
  if (!record) {
    db.close();
    throw new Error(`Version '${version}' not found.`);
  }

  const mainKeys = (await idbReq(tx.objectStore("main_chunks").getAllKeys())) as string[];
  const mainVals = (await idbReq(tx.objectStore("main_chunks").getAll())) as Uint8Array[];
  const resKeys = (await idbReq(tx.objectStore("residual_chunks").getAllKeys())) as string[];
  const resVals = (await idbReq(tx.objectStore("residual_chunks").getAll())) as Uint8Array[];
  await txDone(tx);
  db.close();

  const mainMap = new Map<string, Uint8Array>();
  mainKeys.forEach((k, i) => mainMap.set(k, mainVals[i]));

  const resMap = new Map<string, Uint8Array>();
  resKeys.forEach((k, i) => resMap.set(k, resVals[i]));

  const level: 6 | 9 = record.meta.mode === "compact" ? 9 : 6;
  const svaultBytes = buildSvaultBytes(record.manifest, mainMap, resMap, level);

  return {
    blob: new Blob([toArrayBuffer(svaultBytes)], { type: "application/octet-stream" }),
    filename: `${version}.svault`,
  };
}

export async function downloadRestoredInBrowser(
  version: string
): Promise<{ blob: Blob; filename: string }> {
  const { blob } = await exportSvaultInBrowser(version);
  const file = new File([blob], `${version}.svault`);
  const restored = await uncompressSvaultInBrowser(file);
  return { blob: restored.blob, filename: restored.filename };
}

export async function uncompressSvaultInBrowser(svaultFile: File): Promise<UncompressResult> {
  const t0 = performance.now();
  const rawArchive = new Uint8Array(await svaultFile.arrayBuffer());
  const entries = unzipSync(rawArchive);

  if (!entries["manifest.zst"]) {
    throw new Error("Invalid .svault archive: missing manifest.");
  }

  const manifest = JSON.parse(strFromU8(inflateSync(entries["manifest.zst"]))) as VaultManifest;

  const mainIndex: Record<string, [number, number]> = entries["main_index.zst"]
    ? JSON.parse(strFromU8(inflateSync(entries["main_index.zst"])))
    : {};
  const mainPack = entries["main_pack.zst"] ? inflateSync(entries["main_pack.zst"]) : new Uint8Array(0);

  const resIndex: Record<string, [number, number]> = entries["res_index.zst"]
    ? JSON.parse(strFromU8(inflateSync(entries["res_index.zst"])))
    : {};
  const resBin = entries["residuals.bin"] ?? new Uint8Array(0);

  const readChunk = (h: string, dest: "m" | "e"): Uint8Array => {
    if (dest === "e") {
      const entry = resIndex[h];
      if (!entry) throw new Error(`Corrupted archive: missing residual chunk ${h}`);
      return resBin.subarray(entry[0], entry[0] + entry[1]);
    }
    const entry = mainIndex[h];
    if (!entry) throw new Error(`Corrupted archive: missing main chunk ${h}`);
    return mainPack.subarray(entry[0], entry[0] + entry[1]);
  };

  if (manifest.type === "file" && manifest.recipe) {
    const chunks: Uint8Array[] = [];
    const merkleParts: Uint8Array[] = [];
    let totalLen = 0;

    for (const [h, dest] of manifest.recipe) {
      const chunk = readChunk(h, dest);
      chunks.push(chunk);
      merkleParts.push(await sha256Digest(chunk));
      totalLen += chunk.byteLength;
    }

    const combinedMerkle = new Uint8Array(merkleParts.length * 32);
    merkleParts.forEach((d, idx) => combinedMerkle.set(d, idx * 32));
    const verifiedRoot = await sha256Hex(combinedMerkle);

    if (verifiedRoot !== manifest.merkle_root) {
      throw new Error("Merkle Root mismatch: archive failed integrity check.");
    }

    const outBytes = new Uint8Array(totalLen);
    let offset = 0;
    for (const c of chunks) {
      outBytes.set(c, offset);
      offset += c.byteLength;
    }

    const elapsedSec = Number(((performance.now() - t0) / 1000).toFixed(2));
    return {
      filename: manifest.version || "restored_file",
      compressed_bytes: svaultFile.size,
      restored_bytes: totalLen,
      time_sec: elapsedSec,
      blob: new Blob([toArrayBuffer(outBytes)], { type: "application/octet-stream" }),
    };
  }

  const zipFiles: Record<string, Uint8Array> = {};
  const folderMerkleParts: string[] = [];
  let restoredBytes = 0;

  for (const fEntry of manifest.files ?? []) {
    const chunks: Uint8Array[] = [];
    const merkleParts: Uint8Array[] = [];
    let fileLen = 0;

    for (const [h, dest] of fEntry.recipe) {
      const chunk = readChunk(h, dest);
      chunks.push(chunk);
      merkleParts.push(await sha256Digest(chunk));
      fileLen += chunk.byteLength;
    }

    const combinedMerkle = new Uint8Array(merkleParts.length * 32);
    merkleParts.forEach((d, idx) => combinedMerkle.set(d, idx * 32));
    const fileRoot = await sha256Hex(combinedMerkle);

    if (fileRoot !== fEntry.merkle_root) {
      throw new Error(`Merkle Root mismatch on '${fEntry.path}'!`);
    }

    const fileBytes = new Uint8Array(fileLen);
    let pos = 0;
    for (const c of chunks) {
      fileBytes.set(c, pos);
      pos += c.byteLength;
    }

    zipFiles[fEntry.path] = fileBytes;
    restoredBytes += fileLen;
    folderMerkleParts.push(`${fEntry.path}:${fEntry.merkle_root}\n`);
  }

  const verifiedFolderRoot = await sha256Hex(strToU8(folderMerkleParts.join("")));
  if (verifiedFolderRoot !== manifest.merkle_root) {
    throw new Error("Folder Merkle Root mismatch!");
  }

  const zippedFolder = zipSync(zipFiles, { level: 0 });
  const baseName = manifest.version || "restored_folder";
  const zipFilename = baseName.toLowerCase().endsWith(".zip") ? baseName : `${baseName}.zip`;
  const elapsedSec = Number(((performance.now() - t0) / 1000).toFixed(2));

  return {
    filename: zipFilename,
    compressed_bytes: svaultFile.size,
    restored_bytes: restoredBytes,
    time_sec: elapsedSec,
    blob: new Blob([toArrayBuffer(zippedFolder)], { type: "application/zip" }),
  };
}

export async function deleteVersionInBrowser(version: string): Promise<void> {
  const db = await openVaultDB();
  const readTx = db.transaction(["versions", "main_chunks", "residual_chunks"], "readonly");
  const allVersions = (await idbReq(readTx.objectStore("versions").getAll())) as {
    meta: VersionItem;
    manifest: VaultManifest;
  }[];
  const mainKeys = (await idbReq(readTx.objectStore("main_chunks").getAllKeys())) as string[];
  const resKeys = (await idbReq(readTx.objectStore("residual_chunks").getAllKeys())) as string[];
  await txDone(readTx);

  const remaining = allVersions.filter((v) => v.meta.version !== version);
  const activeMain = new Set<string>();
  const activeRes = new Set<string>();

  for (const item of remaining) {
    const recipes =
      item.manifest.type === "dir" && item.manifest.files
        ? item.manifest.files.map((f) => f.recipe)
        : item.manifest.recipe
        ? [item.manifest.recipe]
        : [];
    for (const r of recipes) {
      for (const [h, dest] of r) {
        if (dest === "e") activeRes.add(h);
        else activeMain.add(h);
      }
    }
  }

  const writeTx = db.transaction(["versions", "main_chunks", "residual_chunks"], "readwrite");
  writeTx.objectStore("versions").delete(version);

  const wMain = writeTx.objectStore("main_chunks");
  for (const k of mainKeys) {
    if (!activeMain.has(k)) wMain.delete(k);
  }

  const wRes = writeTx.objectStore("residual_chunks");
  for (const k of resKeys) {
    if (!activeRes.has(k)) wRes.delete(k);
  }

  await txDone(writeTx);
  db.close();
}