"""Measure one backend configuration: preparation time, retrieval quality and memory.

Starts a backend on a spare port with its own data folder and a fresh database (your documents aren't
touched; the downloaded models are shared), prepares the eval document, runs the retrieval eval and samples
the memory (working set / RSS) of the backend process and any child it starts, such as Docling's reader.

    backend/.venv/Scripts/python backend/eval/measure.py --name docling
    backend/.venv/Scripts/python backend/eval/measure.py --name pymupdf-layout --env PARSER=pymupdf
    backend/.venv/Scripts/python backend/eval/measure.py --name pymupdf-plain --env PARSER=pymupdf --env PYMUPDF_LAYOUT=false

Needs the local PostgreSQL (`npm run ai:db`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import psutil

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from folio_ai.config import Settings  # noqa: E402


class Sampler(threading.Thread):
    """Samples the memory of a process and its children; keeps the peak per phase.

    Two measures: the resident set (RSS; the working set on Windows), which is what a container's memory
    limit counts, and private memory (committed on Windows, USS-like elsewhere), which doesn't shrink when a
    busy machine trims working sets. On a machine short of memory the second is the more honest one."""

    def __init__(self, pid: int, every: float = 0.1):
        super().__init__(daemon=True)
        self.proc = psutil.Process(pid)
        self.every = every
        self.phase = "start-up"
        self.peaks: dict[str, int] = {}
        self.private_peaks: dict[str, int] = {}
        # Windows keeps each process's peak working set even after trimming it; summed at the end of a phase.
        self.proc_peak: dict[int, int] = {}
        self.phase_peak_wset: dict[str, int] = {}
        self.last = 0
        self.last_private = 0
        self.stopped = threading.Event()

    def sample(self) -> tuple[int, int]:
        rss = private = 0
        try:
            procs = [self.proc, *self.proc.children(recursive=True)]
        except Exception:  # noqa: BLE001 — e.g. Windows error 1455 when the machine is out of memory
            procs = [self.proc]
        for p in procs:
            try:
                info = p.memory_info()
            except Exception:  # noqa: BLE001
                continue
            rss += info.rss
            private += getattr(info, "private", 0) or getattr(info, "uss", 0) or info.rss
            self.proc_peak[p.pid] = max(self.proc_peak.get(p.pid, 0), getattr(info, "peak_wset", 0) or info.rss)
        return rss, private

    def set_phase(self, phase: str) -> None:
        self.phase_peak_wset[self.phase] = sum(self.proc_peak.values())
        self.phase = phase

    def run(self) -> None:
        while not self.stopped.is_set():
            self.last, self.last_private = self.sample()
            self.peaks[self.phase] = max(self.peaks.get(self.phase, 0), self.last)
            self.private_peaks[self.phase] = max(self.private_peaks.get(self.phase, 0), self.last_private)
            time.sleep(self.every)


def mb(n: int) -> int:
    return round(n / 2**20)


def fresh_database(name: str) -> str:
    import psycopg

    base = Settings(postgres_db="postgres", database_url=None)
    with psycopg.connect(base.db_url.replace("postgresql+psycopg", "postgresql"), autocommit=True, connect_timeout=5) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        conn.execute(f'CREATE DATABASE "{name}"')
    return Settings(postgres_db=name, database_url=None).db_url


def drop_database(name: str) -> None:
    import psycopg

    base = Settings(postgres_db="postgres", database_url=None)
    with psycopg.connect(base.db_url.replace("postgresql+psycopg", "postgresql"), autocommit=True, connect_timeout=5) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def run_eval(base: str, qset: str, only: list[str]) -> str:
    cmd = [sys.executable, str(BACKEND / "eval" / "run.py"), "--base", base, "--set", qset, "--allow-missing"]
    for o in only:
        cmd += ["--only", o]
    out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    if out.returncode != 0:
        raise SystemExit(f"eval failed:\n{out.stdout}\n{out.stderr}")
    return out.stdout


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", required=True, help="a name for this configuration (used for its data folder and database)")
    ap.add_argument("--env", action="append", default=[], help="KEY=VALUE settings for the backend, e.g. PARSER=pymupdf")
    ap.add_argument("--set", default=str(BACKEND / "eval" / "attention.json"))
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--keep", action="store_true", help="keep the data folder and database afterwards")
    ap.add_argument("--rerank", action="store_true", help="also run hybrid + rerank (loads the cross-encoder: ~0.4 GB more)")
    args = ap.parse_args()

    slug = re.sub(r"[^a-z0-9]+", "_", args.name.lower())
    db_name = f"folio_ai_eval_{slug}"
    data_dir = BACKEND / "data" / "eval-runs" / slug
    shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True)
    db_url = fresh_database(db_name)
    qset = json.loads(Path(args.set).read_text(encoding="utf-8"))
    pdf = BACKEND / qset["document"]["file"]

    env = {
        **os.environ,
        "PORT": str(args.port),
        "DATA_DIR": str(data_dir),
        "MODELS_PATH": str(Settings().models_dir),
        "DATABASE_URL": db_url,
        "QDRANT_URL": "",
        "EMBEDDING_PROVIDER": "local",
        "PYTHONIOENCODING": "utf-8",
    }
    for kv in args.env:
        k, _, v = kv.partition("=")
        env[k] = v
    log = (data_dir / "backend.log").open("w", encoding="utf-8")
    backend = subprocess.Popen([sys.executable, "-m", "folio_ai"], cwd=BACKEND, env=env, stdout=log, stderr=subprocess.STDOUT)
    sampler = Sampler(backend.pid)
    sampler.start()
    base = f"http://127.0.0.1:{args.port}/api/ai"
    api = httpx.Client(base_url=base, timeout=60)
    result: dict[str, Any] = {"name": args.name, "env": args.env}
    try:
        t0 = time.monotonic()
        while True:
            if backend.poll() is not None:
                raise SystemExit(f"The backend exited; see {data_dir / 'backend.log'}")
            try:
                health = api.get("/health").json()
                break
            except httpx.HTTPError:
                time.sleep(0.5)
            if time.monotonic() - t0 > 300:
                raise SystemExit("The backend didn't start within 5 minutes.")
        result["startup_s"] = round(time.monotonic() - t0, 1)
        time.sleep(5)
        result["idle_mb"] = mb(sampler.last)
        result["idle_private_mb"] = mb(sampler.last_private)
        result["parser"] = health.get("parser", "docling")
        print(f"[{args.name}] started in {result['startup_s']} s, idle {result['idle_mb']} MB (private {result['idle_private_mb']} MB), parser {result['parser']}", flush=True)

        # Prepare the document.
        sampler.set_phase("prepare")
        data = pdf.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        t0 = time.monotonic()
        api.post("/documents", files={"file": (pdf.name, data, "application/pdf")}, data={"sha256": digest, "title": qset["document"]["title"]}).raise_for_status()
        answerable = None
        while True:
            d = api.get(f"/documents/{digest}").json()
            if d["status"] == "failed":
                raise SystemExit(f"Preparation failed: {d['error']}")
            if d["status"] == "ready" and answerable is None:
                answerable = time.monotonic() - t0
            if d["status"] == "ready" and not d.get("refining"):
                break
            time.sleep(0.25)
        result["answerable_s"] = round(answerable or 0, 1)
        result["ready_s"] = round(time.monotonic() - t0, 1)
        result["passages"] = d["chunkCount"]
        time.sleep(2)
        result["after_prepare_mb"] = mb(sampler.last)
        result["after_prepare_private_mb"] = mb(sampler.last_private)
        print(f"[{args.name}] answerable after {result['answerable_s']} s, ready after {result['ready_s']} s, {d['chunkCount']} passages", flush=True)

        # Retrieval without, then (optionally) with, the reranker, which loads its own model.
        sampler.set_phase("search")
        out = run_eval(base, args.set, ["dense", "bm25", "hybrid"])
        result["eval"] = out.strip()
        if args.rerank:
            sampler.set_phase("rerank")
            out_rr = run_eval(base, args.set, ["hybrid+rerank"])
            result["eval"] += "\n" + "\n".join(line for line in out_rr.splitlines() if line.startswith("| hybrid+rerank"))
        sampler.set_phase("done")
        result["peak_mb"] = {k: mb(v) for k, v in sampler.peaks.items()}
        result["peak_private_mb"] = {k: mb(v) for k, v in sampler.private_peaks.items()}
        result["peak_wset_mb"] = {k: mb(v) for k, v in sampler.phase_peak_wset.items()}
        result["final_mb"] = mb(sampler.last)
        print(result["eval"], flush=True)
        print(
            f"[{args.name}] memory by phase, MB — resident peak {result['peak_mb']}; peak working set so far "
            f"{result['peak_wset_mb']}; private peak {result['peak_private_mb']}",
            flush=True,
        )
    finally:
        sampler.stopped.set()
        try:  # on Windows, ending the backend doesn't end its children (Docling's reader), so collect them first
            children = psutil.Process(backend.pid).children(recursive=True)
        except psutil.Error:
            children = []
        backend.terminate()
        try:
            backend.wait(30)
        except subprocess.TimeoutExpired:
            backend.kill()
        for child in children:
            try:
                child.kill()
            except psutil.Error:
                pass
        log.close()
        if not args.keep:
            drop_database(db_name)
            shutil.rmtree(data_dir, ignore_errors=True)

    out_dir = BACKEND / "eval" / "results"
    out_dir.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = out_dir / f"measure-{slug}-{stamp}.json"
    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"Saved {path.relative_to(BACKEND)}")


if __name__ == "__main__":
    main()
