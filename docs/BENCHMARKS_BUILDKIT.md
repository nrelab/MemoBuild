# MemoBuild vs Docker BuildKit — Benchmark Report

Results for [issue #16](https://github.com/nrelab/MemoBuild/issues/16).
Harness: [`scripts/bench/buildkit/`](../scripts/bench/buildkit/README.md)
(`run_benchmarks.py`). Raw data: `scripts/bench/buildkit/results/benchmark-*.json`
(gitignored; regenerate with the harness).

## Environment

- macOS (Darwin 22.6.0), Apple Silicon host
- MemoBuild `0.2.0` (`target/release/memobuild`), `local` sandbox
- Docker Desktop 4.26.1, BuildKit via `docker buildx build --load`
- Base image `alpine:3.20` (pre-pulled)

### Methodology and caveats

- Fixture `RUN` commands use only POSIX `sh`/`awk`/`dd`/`gzip`/`tar` so the
  same Dockerfile executes on the host (MemoBuild `local` sandbox runs
  `sh -c` in the build context) and inside the BuildKit container.
- Wall time is end-to-end CLI time. Peak RSS is the client process only
  (`/usr/bin/time -l`); BuildKit executes steps inside the Docker daemon/VM,
  and MemoBuild's `sh -c` children are only partially accounted — treat RSS
  as directional.
- Scenarios: **cold** (empty `MEMOBUILD_CACHE_DIR` / `--no-cache`),
  **warm** (identical rebuild ×3), **incremental** (mutate a late-stage input
  ×3), **bust** (change an early `RUN` instruction).
- Cold samples were repeated manually; the suite's single cold sample for
  `cpu-pipeline` (13.2s / 108.2s) was a VM-contention outlier — repeat samples
  were 1.9s / 18.9s. Warm/incremental medians are over 3 runs.

## Results

### cpu-pipeline (3 CPU-bound stages + archive)

| scenario    | builder   | wall (s)            | peak RSS | output |
|-------------|-----------|---------------------|----------|--------|
| cold        | memobuild | 1.9 (repeat; 13.2*) | ~12 MB   | ~7 KB  |
| cold        | buildx    | 18.9 (repeat; 108*) | ~28 MB   | 3.6 MB |
| warm        | memobuild | 0.10                | ~12 MB   | ~11–20 KB |
| warm        | buildx    | 0.84                | ~27 MB   | 3.6 MB |
| incremental | memobuild | 0.10                | ~12 MB   | ~20–33 KB |
| incremental | buildx    | 3.3 / 6.9 / 8.8     | ~28 MB   | 3.6 MB |
| bust        | memobuild | 0.21                | ~12 MB   | ~37 KB |
| bust        | buildx    | 3.8                 | ~27 MB   | 3.6 MB |

### io-pipeline (2×20 MiB random blobs, gzip -9)

| scenario    | builder   | wall (s)        | peak RSS | output   |
|-------------|-----------|-----------------|----------|----------|
| cold        | memobuild | 2.4 (repeat)    | ~12 MB   | ~5 KB    |
| cold        | buildx    | 10.6            | ~28 MB   | 87.6 MB  |
| warm        | memobuild | 0.09            | ~12 MB   | ~8–14 KB |
| warm        | buildx    | 0.70            | ~27 MB   | 87.6 MB  |
| incremental | memobuild | 0.09            | ~12 MB   | ~17–23 KB |
| incremental | buildx    | 8.6 / 9.2 / 9.2 | ~28 MB   | 87.6 MB |
| bust        | memobuild | 0.09            | ~12 MB   | ~26 KB   |
| bust        | buildx    | 0.89            | ~27 MB   | 87.6 MB |

### many-files (300 small files COPY'd + aggregated)

| scenario    | builder   | wall (s)        | peak RSS | output   |
|-------------|-----------|-----------------|----------|----------|
| cold        | memobuild | 0.21 (repeat)   | ~12 MB   | ~6 KB    |
| cold        | buildx    | 2.3             | ~28 MB   | 3.6 MB   |
| warm        | memobuild | 0.10            | ~12 MB   | ~10–17 KB |
| warm        | buildx    | 0.69            | ~28 MB   | 3.6 MB   |
| incremental | memobuild | 0.11            | ~12 MB   | ~21–28 KB |
| incremental | buildx    | 2.0 / 2.2 / 2.3 | ~28 MB   | 3.6 MB   |
| bust        | memobuild | 0.12            | ~12 MB   | ~32 KB   |
| bust        | buildx    | 2.0             | ~28 MB   | 3.6 MB   |

`*` = outlier under Docker Desktop VM contention; see methodology.

## Findings

### 1. MemoBuild's incremental/bust numbers are false cache hits — a correctness bug, not a win

Node hashes are `blake3(node.content)` — the instruction text only
(`core::compute_composite_hashes`). File contents, `COPY` sources, and the
environment fingerprint (`_env_fp`, unused) never enter the key.
`core::detect_changes` marks every node dirty unconditionally and
`propagate_dirty` is effectively dead code.

Verified end-to-end: after 3 incremental mutations of `src/late.txt`,
MemoBuild reported success in ~0.1s while `out/late.txt` still contained
`late-stage input v1` — the stale artifact. BuildKit correctly rebuilt from
the changed `COPY` layer onward (2–9s of real work).

Likewise, the **bust** scenario changed an early `RUN` instruction; MemoBuild
re-executed only that node (~0.1–0.2s) while every downstream node hit the
cache on its unchanged instruction text — producing an "image" whose layers
don't reflect the new instruction's outputs.

### 2. Output parity is metadata-only in `local` mode

`export::export_image` writes one OCI layer per graph node containing a
marker file (`memobuild/node-N.txt` with name/hash/env) — ~200 B/layer.
Observed exports: 5–37 KB total, vs real BuildKit images of 3.6 MB
(cpu/many-files) and 87.6 MB (io-pipeline). The export also **accumulates**:
`.memobuild-output/` is never cleaned, so blob count and size grow every run
(6 KB → 37 KB across the suite). MemoBuild's exported artifact cannot be
loaded or run; it is a provenance envelope, not an image.

### 3. No execution isolation in the `local` sandbox

`LocalSandbox` runs `sh -c <cmd>` with `cwd = context dir`. Consequences
observed during benchmarking:

- Re-executed nodes see outputs from previous runs (`gzip: out/data.tar.gz
  already exists` failed a warm re-execution until fixtures were made
  idempotent). BuildKit steps always run in a fresh rootfs.
- `RUN` commands can read/write the user's source tree directly — a
  `rm -rf` in a Dockerfile would delete the context. There is no
  `--sandbox` guardrail equivalent to a container boundary.

### 4. Warm-path overhead is already low, but pays for it in export

A fully-cached MemoBuild run costs ~0.09–0.1s vs BuildKit ~0.65–0.96s —
MemoBuild wins warm builds ~7×, largely because it skips execution entirely
and its "export" is trivial marker tars. However ~0.09s still includes
Dockerfile parse, DAG build, AI analysis, hashing, SBOM generation, SLSA
attestation signing, and OCI export of *all* nodes every run — all repeated
work that produces identical bytes.

### 5. Cold builds: MemoBuild faster on this hardware, with caveats

Cold MemoBuild (1.9–3.1s) beat cold BuildKit (2.3–18.9s) on all fixtures —
expected, since MemoBuild executes `awk`/`gzip` natively on the host while
BuildKit runs them in the Docker Desktop Linux VM (busybox `awk` measured
~5.7s per 4M-iteration stage vs <1s on host; partly VM CPU contention, but
real). This is not an apples-to-apples execution comparison: MemoBuild
`local` performs no containerization, no image pull, and no layer export.
A fair cold-build comparison requires the `containerd` sandbox (Linux-only).

### 6. Resource usage

Client RSS: MemoBuild ~12 MB vs `docker buildx` ~27–29 MB. BuildKit's real
memory cost lives in `com.docker.build` / the VM and was not measured;
MemoBuild's `sh -c` children RSS is only partially captured. No strong
conclusion can be drawn from client RSS alone.

## Bugs fixed in this PR

- `sbom.rs`: `compute_file_hash` called `fs::read` on COPY sources;
  `COPY <dir>` crashed every build with `Is a directory (os error 21)`
  during SBOM generation. Directories are now hashed deterministically
  (sorted `relpath + NUL + file-sha256` manifest).

## Proposed optimizations (priority order)

1. **Content-aware cache keys (correctness + perf).** Extend
   `compute_composite_hashes` to mix in: `COPY`/`ADD` source tree digests
   (the `ArtifactManifest::from_dir` machinery already exists), parent node
   artifact hashes (transitive invalidation), and the `EnvFingerprint`.
   This turns the current false-hit behavior into true incremental builds —
   the difference between ~0.1s *wrong* answers and correct partial rebuilds.
2. **Implement `detect_changes`/`propagate_dirty` for real.** Compare
   computed hashes against the previous build's index (persist last-seen
   hashes in `cli-state.json` or the cache index) instead of marking
   everything dirty; skip `put_artifact`/export for unchanged subgraphs.
3. **Idempotent, isolated execution.** Run `local` sandbox commands in a
   per-node temporary workspace (or require `--sandbox containerd` for
   Dockerfile-faithful builds), and clean `.memobuild-output` before export
   or write to a temp dir + rename.
4. **Skip redundant export work on full cache hits.** If zero nodes
   executed, reuse the previous OCI export (content-addressed) instead of
   re-tarring every layer, re-generating the SBOM, and re-signing the
   attestation.
5. **Parser completeness.** Add line-continuation (`\`) support and
   `COPY` multi-source/`--from` handling; today continuation lines are
   silently parsed as `Instruction::Other` and dropped, producing
   `sh: syntax error: unexpected end of file` at execution time.
6. **Benchmark CI.** Wire `scripts/bench/buildkit/run_benchmarks.py` into a
   scheduled GitHub Action (Linux runner + Docker) so regressions in cache
   hit rate and warm-build latency are tracked over time.

## Reproducing

```bash
cargo build --release --bin memobuild
cd scripts/bench/buildkit
python3 run_benchmarks.py            # ~15 min, all fixtures
python3 run_benchmarks.py --fixtures cpu-pipeline --warm-iters 5
```
