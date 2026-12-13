# SplitVault

**Content-Defined Deduplicating Compression & Split-Store Archive Engine (`.svault`)**

[![Live Demo](https://img.shields.io/badge/Live%20Demo-split--valut--vmur.vercel.app-d4881e?style=flat-square)](https://split-valut-vmur.vercel.app)
[![Frontend](https://img.shields.io/badge/Frontend-React%20%2B%20TypeScript%20%2B%20Vite-1c2026?style=flat-square)](#tech-stack)
[![Engine](https://img.shields.io/badge/Engine-Browser--Native%20%26%20Python%20FastAPI-2e8b68?style=flat-square)](#architecture)

SplitVault is a content-defined deduplicating storage and compression system built around a portable **`.svault`** archive format. Instead of compressing entire files as rigid, monolithic byte streams, SplitVault slices files at content-defined boundaries using **Gear-hash FastCDC**, classifies every chunk by **Shannon entropy**, deduplicates identical blocks via **SHA-256**, and verifies full archive integrity on restoration using **Merkle roots**.

The repository includes both a **100% browser-native web application** (live on Vercel with zero server dependencies) and a **multi-core Python / Docker backend engine** for local or self-hosted deployments.

---

## Why SplitVault?

Traditional archivers (`.zip`, `.7z`, `.rar`) treat files as sequential streams:
1. **No byte-shift deduplication:** Inserting a few bytes near the start of a file shifts all downstream offsets, forcing traditional compressors to re-encode unchanged data.
2. **Blind compression of incompressible media:** Archivers waste CPU cycles attempting to compress already-compressed formats (`.mp4`, `.mkv`, `.jpg`, `.zip`), often inflating file size or stalling throughput.
3. **Server-side privacy & hosting bottlenecks:** Online compression tools typically require uploading user files to remote cloud servers, incurring bandwidth limits, recurring infrastructure costs, and privacy exposure.

SplitVault solves all three by combining **FastCDC variable-size chunking**, **entropy-aware split routing**, and **on-device browser execution**.

---

## Key Features & Uniqueness

* **Byte-Shift Resilient FastCDC Chunking:** Uses a deterministic 256-entry Gear rolling hash (`4 KB` min / `16 KB` avg / `64 KB` max) to cut data on content patterns rather than fixed offsets, preserving chunk reuse across edited files and folder versions.
* **Entropy-Based Split Routing:** Calculates per-chunk Shannon entropy ($H$ in bits/byte). Low-entropy structured data ($H \le 7.2$) is compressed into the **Main Store**, while high-entropy random/media blocks ($H > 7.2$) bypass compression into the **Residual Vault**.
* **Content-Addressed SHA-256 Deduplication:** Stores each unique chunk once by its SHA-256 digest; duplicate blocks across single files or nested folders are referenced by hash pointer.
* **Merkle-Root Integrity Verification:** Computes a SHA-256 Merkle root over every file and directory tree during packing and validates every chunk against that root before restoring files.
* **100% Client-Side Browser Engine:** Runs directly on the visitor's device via Web Crypto, `fflate`, and `IndexedDB`—files never leave the user's machine, and processing scales automatically across the user's local CPU cores.
* **Dual Compression Modes:** Supports **Lossless** (balanced speed and ratio) and **Compact** (maximum compression density) for both single files and recursive folders.

---

## How SplitVault Compares

| Capability | SplitVault (Web & Core Engine) | 7-Zip / WinRAR / ZIP | Restic / BorgBackup |
| :--- | :--- | :--- | :--- |
| **Chunking Strategy** | FastCDC Gear Rolling Hash (byte-shift resilient) | Fixed stream / solid block | Rabin / Buzhash / FastCDC |
| **Pre-Compression Routing** | Shannon entropy screener (`Main Store` vs `Residual`) | Compresses all bytes blindly | Basic incompressible skip heuristics |
| **Integrity Verification** | Per-chunk SHA-256 + Archive/Folder Merkle Root | CRC32 / basic checksums | SHA-256 / BLAKE2 Merkle trees |
| **Execution & Privacy** | Runs 100% on-device in browser (`IndexedDB`) or self-hosted Docker | Local desktop binary only | CLI backup daemon |
| **Hosting Cost** | **$0/month** static deployment (Vercel) | Local install | Requires storage server / object bucket |

---

## Architecture

### 1. Data Processing Pipeline

```text
Input File / Folder
       │
       ▼
[1. FastCDC Chunker] ──► Deterministic Gear rolling hash (4 KB – 64 KB chunks)
       │
       ▼
[2. SHA-256 Hasher]  ──► Content-addressed lookup + Merkle tree leaf digest
       │
       ▼
[3. Entropy Screener] ─┬─ H <= 7.2 bits/byte ──► Compress ──► Main Store
                       └─ H >  7.2 bits/byte ──► Raw Copy ──► Residual Vault
       │
       ▼
[4. .svault Packer]  ──► manifest.zst + main_index.zst + main_pack.zst + residuals.bin
```

### 2. `.svault` Container Structure

Every exported `.svault` file is a self-contained, store-mode ZIP container holding:
* `manifest.zst` — Compressed JSON metadata containing file/directory structure, chunk recipes (`[hash, "m" | "e"]`), and the expected `merkle_root`.
* `main_index.zst` & `main_pack.zst` — Byte-offset lookup table and concatenated payload of deduplicated low-entropy chunks.
* `res_index.zst` & `residuals.bin` — Offset index and raw binary store for high-entropy incompressible chunks.

---

## Tech Stack

### Browser-Native Web App (`frontend/`)
* **Framework:** React 19, TypeScript, Vite
* **Compression & Archiving:** `fflate` (high-speed Deflate/Inflate and ZIP container packing)
* **Cryptography & Integrity:** Web Crypto API (`crypto.subtle.digest` for hardware-accelerated SHA-256)
* **Client Persistence:** Browser `IndexedDB` (`SplitVaultBrowserDB` with `main_chunks`, `residual_chunks`, and `versions` object stores)
* **Hosting & Telemetry:** Vercel Static Hosting + `@vercel/analytics`

### Multi-Core Python & Docker Engine (Root)
* **API & Web Server:** Python 3.11+, FastAPI, Uvicorn
* **JIT & Vectorized Math:** Numba (`@njit` FastCDC inner loop), NumPy (`bincount` Shannon entropy & ASCII screening)
* **Compression & Encryption:** `zstandard` (multi-threaded Zstd packing), `cryptography` (Fernet AES-128 encrypted manifests)
* **Storage & Containers:** SQLite3 (`main_store.db` + `vault.db` with mark-and-sweep garbage collection & `VACUUM`), Docker & Docker Compose

---

## Project Structure

```text
SplitVault_Web/
├── frontend/                   # Browser-native React + TypeScript application
│   ├── src/
│   │   ├── browserEngine.ts    # FastCDC chunker, entropy screener, SHA-256, IndexedDB vault
│   │   ├── App.tsx             # Responsive UI, progress telemetry, vault manager
│   │   └── main.tsx            # React root & Vercel Web Analytics initialization
│   └── package.json
├── engine.py                   # Multi-core Numba + Zstd + Fernet storage engine & CLI
├── app.py                      # FastAPI REST API server for chunked uploads & exports
├── media_pipeline.py           # Media-aware preprocessing & lossless restoration helpers
├── docker-compose.yml          # Containerized backend service configuration
└── Dockerfile                  # Python runtime with FFmpeg & JPEG XL tooling
```

---

## Getting Started

### Option 1: Run the Browser-Native Web App Locally

1. Clone the repository and install frontend dependencies:
   ```bash
   git clone [https://github.com/DETROXxx/SplitValut.git](https://github.com/DETROXxx/SplitValut.git)
   cd SplitValut/frontend
   npm install
   ```
2. Start the local Vite development server:
   ```bash
   npm run dev
   ```
3. Open the printed `http://localhost:5173` URL in your browser. All compression, deduplication, and `.svault` exports run locally in your browser.

### Option 2: Run the Python CLI or Docker Backend

* **Via Docker Compose:**
  ```bash
  docker compose up -d --build
  ```
  The FastAPI server starts on `http://127.0.0.1:8000` with API status available at `/api/status`.

* **Via Python CLI (`engine.py`):**
  ```bash
  python engine.py commit v1.0 path/to/file.csv
  python engine.py list
  python engine.py recompile v1.0 restored_file.csv
  python engine.py delete v1.0 --gc
  ```

---

## Deployment

The `frontend` directory is configured for zero-backend deployment on **Vercel**:
1. Import the GitHub repository into Vercel and set the **Root Directory** to `frontend`.
2. Use the default Vite build command (`npm run build`) and output directory (`dist`).
3. Every push to `main` automatically deploys the updated client-side engine globally over HTTPS.

---

## Roadmap

* [ ] **Web Worker Parallelism:** Offload FastCDC chunking and compression to background Web Workers so multi-hundred-megabyte files process with zero main-thread UI latency.
* [ ] **WebAssembly Zstandard (`zstd-wasm`):** Add native WASM Zstandard compression in the browser for full binary parity with the Python backend.
* [ ] **Streaming File System Access API:** Stream multi-gigabyte files directly from disk without buffering entire payloads in browser RAM.