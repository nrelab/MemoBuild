#!/usr/bin/env python3
"""Benchmark MemoBuild vs Docker BuildKit.

Designs portable fixture workloads (POSIX sh + awk/dd/gzip/tar only, so the
same Dockerfile runs under `memobuild build` on the host and under
`docker buildx build` inside a Linux container), then measures:

  * wall-clock build time
  * peak RSS of the builder client process (via /usr/bin/time -l)
  * output image size (OCI export dir vs `docker image inspect .Size`)

Scenarios per fixture:
  cold         - empty MemoBuild cache (MEMOBUILD_CACHE_DIR) / buildx --no-cache
  warm         - identical rebuild, repeated --warm-iters times
  incremental  - mutate a late-stage input file, repeated --inc-iters times
  bust         - change an early RUN instruction, full rebuild expected

Usage:
  python3 run_benchmarks.py [--memobuild-bin PATH] [--warm-iters N]
                            [--inc-iters N] [--fixtures a,b] [--out DIR]

Results are written to results/benchmark-<timestamp>.{json,md}.
"""

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
WORK_ROOT = HERE / ".work"
RESULTS_DIR = HERE / "results"

# Portable CPU work: ~iter iterations of integer arithmetic. POSIX awk only.
def cpu_loop(seed, iters, out):
    return (
        f"awk 'BEGIN{{s={seed};for(i=0;i<{iters};i++)"
        f'{{s=(s*1103515245+12345)%2147483647}} print s > "{out}"}}\''
    )

FIXTURES = {
    "cpu-pipeline": {
        "description": "Multi-stage compute pipeline: 3 CPU-bound RUN steps, "
                       "then archive + manifest. Simulates compile/test stages.",
        "dockerfile": """\
FROM alpine:3.20
COPY src ./src
RUN mkdir -p out && echo BUST_TOKEN > out/seed.txt
RUN {loop_a}
RUN {loop_b}
RUN {loop_c}
RUN cat src/*.txt out/compile-*.txt | gzip -9 -f > out/bundle.tar.gz && wc -c out/bundle.tar.gz > out/manifest.txt
RUN cat src/late.txt > out/late.txt && cat out/late.txt >> out/manifest.txt
""",
        "loop_iter": 4000000,
        "data": {
            "src/app.txt": "fn main() { println!(\"hello\"); }\n",
            "src/lib.txt": "pub fn add(a: i32, b: i32) -> i32 { a + b }\n",
            "src/late.txt": "late-stage input v1\n",
        },
        "late_file": "src/late.txt",
    },
    "io-pipeline": {
        "description": "I/O + compression pipeline: two 20 MiB random blobs, "
                       "gzip -9 each, merge. Simulates artifact packaging.",
        "dockerfile": """\
FROM alpine:3.20
COPY inputs ./inputs
RUN dd if=/dev/urandom of=blob-a.bin bs=1048576 count=20 2>/dev/null && gzip -9 -f -c blob-a.bin > blob-a.tar.gz && rm -f blob-a.bin
RUN dd if=/dev/urandom of=blob-b.bin bs=1048576 count=20 2>/dev/null && gzip -9 -f -c blob-b.bin > blob-b.tar.gz && cat inputs/late.bin >> blob-b.tar.gz && rm -f blob-b.bin
RUN mkdir -p out && cat blob-*.tar.gz | gzip -9 -f > out/bundle.tar.gz && wc -c out/bundle.tar.gz > out/manifest.txt && rm -f blob-*.tar.gz
""",
        "data": {
            "inputs/late.bin": b"LATE_INPUT_V1\n",
        },
        "binary": True,
        "late_file": "inputs/late.bin",
    },
    "many-files": {
        "description": "300 small source files COPY'd then aggregated. "
                       "Exercises context hashing / cache-key computation.",
        "dockerfile": """\
FROM alpine:3.20
COPY data ./data
COPY inputs ./inputs
RUN mkdir -p out && echo BUST_TOKEN > out/seed.txt
RUN tar -cf out/data.tar data && gzip -9 -f out/data.tar
RUN cat data/f*.txt | wc -l > out/lines.txt
RUN cat inputs/late.txt > out/late.txt && wc -c out/late.txt >> out/lines.txt
""",
        "data": {},  # generated below
        "late_file": "inputs/late.txt",
    },
}


def sh(cmd, cwd=None, env=None, capture=True, check=False):
    """Run a command; returns (rc, stdout, stderr, elapsed, max_rss_kb)."""
    # /usr/bin/time -l gives wall time and "maximum resident set size" on macOS.
    full = ["/usr/bin/time", "-l"] + cmd if sys.platform == "darwin" else cmd
    start = time.monotonic()
    p = subprocess.run(
        full, cwd=cwd, env=env, stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE, text=capture,
    )
    elapsed = time.monotonic() - start
    rss = 0
    if capture and p.stderr:
        m = re.search(r"(\d+)\s+maximum resident set size", p.stderr)
        if m:
            rss = int(m.group(1)) // 1024  # bytes -> KiB
        # strip time(1) trailer lines from stderr for logs
        p.stderr = re.sub(r"^\s*\d+\.\d+ real\s+.*$", "", p.stderr, flags=re.M)
    if check and p.returncode != 0:
        raise RuntimeError(f"command failed ({p.returncode}): {' '.join(cmd)}\n{p.stderr}")
    return p.returncode, p.stdout or "", p.stderr or "", elapsed, rss


def docker_image_size(tag):
    rc, out, _, _, _ = sh(
        ["docker", "image", "inspect", tag, "--format", "{{.Size}}"]
    )
    return int(out.strip()) if rc == 0 and out.strip().isdigit() else None


def dir_size_bytes(path: Path):
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            total += p.stat().st_size
    return total


def materialize_fixture(name, spec, dest: Path):
    """Create a fresh build context for a fixture."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)

    data = dict(spec.get("data", {}))
    if name == "many-files":
        data["inputs/late.txt"] = "late.txt v1\n"
        for i in range(300):
            data[f"data/f{i:03d}.txt"] = (
                f"// source file {i}\n" + "x" * (i % 97) + "\n"
            )

    for rel, content in data.items():
        p = dest / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if spec.get("binary") and isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(str(content))

    df = spec["dockerfile"]
    if "{loop_a}" in df:
        it = spec["loop_iter"]
        df = df.format(
            loop_a=cpu_loop(1, it, "out/compile-a.txt"),
            loop_b=cpu_loop(2, it, "out/compile-b.txt"),
            loop_c=cpu_loop(3, it, "out/compile-c.txt"),
        )
    (dest / "Dockerfile").write_text(df + "\n")


def memobuild_env(workdir: Path, cache_dir: Path):
    env = dict(os.environ)
    env["MEMOBUILD_CACHE_DIR"] = str(cache_dir)
    env["HOME"] = str(workdir / ".home")  # isolate other $HOME state too
    return env


def run_memobuild(binary, workdir, cache_dir, log_path):
    env = memobuild_env(workdir, cache_dir)
    cmd = [binary, "build", "."]
    rc, out, err, elapsed, rss = sh(cmd, cwd=workdir, env=env)
    log_path.write_text(f"$ {' '.join(cmd)}\n[rc={rc}]\n{out}\n{err}")
    outdir = workdir / ".memobuild-output" / "memobuild-demo-latest"
    size = dir_size_bytes(outdir) if outdir.exists() else None
    return {
        "rc": rc, "wall_s": round(elapsed, 3), "max_rss_kb": rss,
        "output_bytes": size, "log": str(log_path),
    }


def run_buildx(workdir, tag, no_cache, log_path):
    cmd = ["docker", "buildx", "build", "--load", "-t", tag]
    if no_cache:
        cmd.append("--no-cache")
    cmd.append(".")
    rc, out, err, elapsed, rss = sh(cmd, cwd=workdir)
    log_path.write_text(f"$ {' '.join(cmd)}\n[rc={rc}]\n{out}\n{err}")
    size = docker_image_size(tag)
    return {
        "rc": rc, "wall_s": round(elapsed, 3), "max_rss_kb": rss,
        "output_bytes": size, "log": str(log_path),
    }


def mutate_late_file(workdir, rel, round_no):
    p = workdir / rel
    if rel.endswith(".bin"):
        with p.open("ab") as f:
            f.write(f"MUTATION_{round_no}\n".encode())
    else:
        with p.open("a") as f:
            f.write(f"mutation round {round_no}\n")


def bust_dockerfile(workdir, round_no):
    df = workdir / "Dockerfile"
    text = df.read_text()
    text = re.sub(r"BUST_TOKEN", f"BUST_TOKEN_R{round_no}", text, count=1)
    df.write_text(text)


def summarize(runs):
    walls = [r["wall_s"] for r in runs if r["rc"] == 0]
    return {
        "n": len(runs),
        "ok": sum(1 for r in runs if r["rc"] == 0),
        "wall_s_min": round(min(walls), 3) if walls else None,
        "wall_s_median": round(statistics.median(walls), 3) if walls else None,
        "wall_s_max": round(max(walls), 3) if walls else None,
        "max_rss_kb_max": max((r["max_rss_kb"] for r in runs), default=0) or None,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--memobuild-bin", default=str(REPO_ROOT / "target/release/memobuild"))
    ap.add_argument("--warm-iters", type=int, default=3)
    ap.add_argument("--inc-iters", type=int, default=3)
    ap.add_argument("--fixtures", default=",".join(FIXTURES))
    ap.add_argument("--out", default=str(RESULTS_DIR))
    ap.add_argument("--keep-going", action="store_true")
    args = ap.parse_args()

    if not Path(args.memobuild_bin).exists():
        sys.exit(f"memobuild binary not found: {args.memobuild_bin} "
                 "(build with: cargo build --release --bin memobuild)")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    json_path = out_dir / f"benchmark-{stamp}.json"
    md_path = out_dir / f"benchmark-{stamp}.md"

    results = {"meta": {
        "timestamp": stamp,
        "memobuild_bin": args.memobuild_bin,
        "memobuild_version": sh([args.memobuild_bin, "--version"], capture=True)[1].strip(),
        "docker_version": sh(["docker", "version", "--format", "{{.Server.Version}}"], capture=True)[1].strip(),
        "platform": subprocess.run(["uname", "-srm"], capture_output=True, text=True).stdout.strip(),
        "warm_iters": args.warm_iters,
        "inc_iters": args.inc_iters,
    }, "fixtures": {}}

    fixture_names = [f.strip() for f in args.fixtures.split(",") if f.strip()]
    for fname in fixture_names:
        spec = FIXTURES[fname]
        workdir = WORK_ROOT / fname
        cache_dir = WORK_ROOT / f"{fname}.cache"
        logs = WORK_ROOT / f"{fname}.logs"
        logs.mkdir(parents=True, exist_ok=True)
        materialize_fixture(fname, spec, workdir)

        # fresh caches for the cold scenario
        shutil.rmtree(cache_dir, ignore_errors=True)
        shutil.rmtree(workdir / ".memobuild-output", ignore_errors=True)

        tag = f"memobuild-bench/{fname}"
        sh(["docker", "rmi", "-f", tag], capture=True)  # ignore failure

        fx = {"description": spec["description"], "scenarios": {}}
        print(f"\n=== {fname}: {spec['description']}")

        def record(scenario, builder, fn, *a, **kw):
            r = fn(*a, **kw)
            fx["scenarios"].setdefault(scenario, {}).setdefault(builder, []).append(r)
            status = "ok" if r["rc"] == 0 else f"FAIL rc={r['rc']}"
            print(f"  {scenario:11s} {builder:9s} {r['wall_s']:8.3f}s  "
                  f"rss={r['max_rss_kb']/1024:7.1f}MB  out={r['output_bytes']}  {status}")
            if r["rc"] != 0 and not args.keep_going:
                raise RuntimeError(f"{fname}/{scenario}/{builder} failed; see {r['log']}")
            return r

        # --- cold ---
        record("cold", "memobuild", run_memobuild,
               args.memobuild_bin, workdir, cache_dir, logs / "cold-memobuild.log")
        record("cold", "buildx", run_buildx, workdir, f"{tag}:cold", True,
               logs / "cold-buildx.log")

        # --- warm ---
        for i in range(args.warm_iters):
            record("warm", "memobuild", run_memobuild,
                   args.memobuild_bin, workdir, cache_dir, logs / f"warm-memobuild-{i}.log")
            record("warm", "buildx", run_buildx, workdir, f"{tag}:warm",
                   False, logs / f"warm-buildx-{i}.log")

        # --- incremental: mutate late input, rebuild, repeat ---
        late = workdir / spec["late_file"]
        for i in range(args.inc_iters):
            mutate_late_file(workdir, spec["late_file"], i)
            record("incremental", "memobuild", run_memobuild,
                   args.memobuild_bin, workdir, cache_dir, logs / f"inc-memobuild-{i}.log")
            record("incremental", "buildx", run_buildx, workdir, f"{tag}:inc",
                   False, logs / f"inc-buildx-{i}.log")

        # --- bust: change an early RUN instruction ---
        bust_dockerfile(workdir, 1)
        record("bust", "memobuild", run_memobuild,
               args.memobuild_bin, workdir, cache_dir, logs / "bust-memobuild.log")
        record("bust", "buildx", run_buildx, workdir, f"{tag}:bust",
               False, logs / "bust-buildx.log")

        # summarize
        for scen, builders in fx["scenarios"].items():
            for b, runs in builders.items():
                builders[b] = {"runs": runs, "summary": summarize(runs)}
        results["fixtures"][fname] = fx

    json_path.write_text(json.dumps(results, indent=2))
    write_markdown(results, md_path)
    print(f"\nWrote {json_path}\nWrote {md_path}")


def write_markdown(results, path):
    meta = results["meta"]
    lines = [
        "# MemoBuild vs Docker BuildKit — benchmark results",
        "",
        f"- Date: {meta['timestamp']}",
        f"- Platform: {meta['platform']}",
        f"- MemoBuild: {meta['memobuild_version'] or meta['memobuild_bin']}",
        f"- Docker Engine: {meta['docker_version']}",
        f"- Warm iterations: {meta['warm_iters']}, incremental iterations: {meta['inc_iters']}",
        "",
        "Wall time is end-to-end CLI time. `max RSS` is the peak resident set",
        "size of the builder *client* process (`/usr/bin/time -l`); BuildKit",
        "executes steps inside the Docker daemon/VM, so its RSS reflects only",
        "the `docker buildx` client.",
        "",
    ]
    for fname, fx in results["fixtures"].items():
        lines += [f"## {fname}", "", fx["description"], ""]
        lines += [
            "| scenario | builder | n | wall min/med/max (s) | peak RSS (MB) | output bytes |",
            "|---|---|---|---|---|---|",
        ]
        for scen in ("cold", "warm", "incremental", "bust"):
            for b in ("memobuild", "buildx"):
                cell = fx["scenarios"].get(scen, {}).get(b)
                if not cell:
                    continue
                s = cell["summary"]
                rss_mb = f"{s['max_rss_kb_max']/1024:.1f}" if s["max_rss_kb_max"] else "-"
                outb = next((r["output_bytes"] for r in cell["runs"]
                             if r["output_bytes"] is not None), None)
                lines.append(
                    f"| {scen} | {b} | {s['n']} | "
                    f"{s['wall_s_min']} / {s['wall_s_median']} / {s['wall_s_max']} | "
                    f"{rss_mb} | {outb if outb is not None else '-'} |"
                )
        lines.append("")
    path.write_text("\n".join(lines))


if __name__ == "__main__":
    main()
