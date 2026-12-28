# MemoBuild vs Docker BuildKit benchmarks

Benchmark harness for [issue #16](https://github.com/nrelab/MemoBuild/issues/16):
compares MemoBuild's build performance, resource usage, and output against
Docker BuildKit.

## Requirements

- Rust toolchain: `cargo build --release --bin memobuild`
- Docker Desktop (or any engine with the `docker` driver + buildx)
- macOS or Linux (`/usr/bin/time -l` is used for peak RSS on macOS;
  on Linux `/usr/bin/time -v` is *not* currently parsed, so RSS shows as `-`)

## Usage

```bash
cd scripts/bench/buildkit
python3 run_benchmarks.py                 # all fixtures, default iterations
python3 run_benchmarks.py --fixtures cpu-pipeline --warm-iters 5
python3 run_benchmarks.py --memobuild-bin /path/to/memobuild
```

Each run writes `results/benchmark-<timestamp>.json` and `.md`.
Fixture workdirs and per-run logs live under `.work/` (gitignored).

## Fixtures

All fixtures use only POSIX `sh`, `awk`, `dd`, `gzip`, `tar`, and coreutils
that exist both on the host (MemoBuild `local` sandbox runs `RUN` via
`sh -c` in the build context) and inside `alpine:3.20` (BuildKit).

| fixture        | shape                                                        |
|----------------|--------------------------------------------------------------|
| cpu-pipeline   | 3 CPU-bound `awk` stages + archive/manifest steps            |
| io-pipeline    | two 20 MiB `/dev/urandom` blobs, `gzip -9`, merge             |
| many-files     | 300 small files COPY'd, tarred, aggregated                   |

## Scenarios

- **cold** — empty `MEMOBUILD_CACHE_DIR` / `docker buildx build --no-cache`
- **warm** — identical rebuild, repeated `--warm-iters` times
- **incremental** — append to a late-stage input file, repeated `--inc-iters`
  times (each round mutates again so every run is a true incremental)
- **bust** — change an early `RUN` instruction (`BUST_TOKEN` → `BUST_TOKEN_R*`)

## Metrics

- **wall time**: end-to-end CLI elapsed time
- **peak RSS**: `maximum resident set size` of the builder client process.
  Caveat: BuildKit executes steps inside the Docker daemon/VM, so its RSS is
  client-only; MemoBuild `local` executes `sh -c` children whose RSS is *not*
  fully captured by `time -l` either. Treat RSS as directional.
- **output bytes**: size of `.memobuild-output/` export vs `docker image
  inspect .Size`. Note these are not equivalent artifacts — see
  `docs/BENCHMARKS_BUILDKIT.md` for the output-parity analysis.
