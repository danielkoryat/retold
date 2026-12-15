"""The public site's AI worker: runs the AI book tools (translate, fix OCR, modernize) with each user's own keys.

    pdf2epub-ai-worker --url http://web:5250        (PDF2EPUB_AI_TOKEN in the environment)

It runs in its own container (deploy/compose.yaml): it reaches the AI providers on the internet, has no access to
the data volume, and its only secret is the token for the site's AI worker API (web/aiapi.py). Each book runs in a
child process that gets the book, its paragraph cache and its owner's keys, but not the token: a book that managed
to take over the code reading it could use only the keys that came with it, never ask the site for another job.

The child reports on stdout, one JSON object a line: {"progress": [done, total]}, {"log": "..."}, and at the end
{"done": {...}}, {"paused": {"resume_at": ..., "message": "..."}} or {"failed": "..."}.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("pdf2epub.aiworker")

HEARTBEAT_SECONDS = 30  # the site requeues a job without a heartbeat for 3 minutes
CACHE_SECONDS = 120  # how often the paragraph cache is saved at the site while a book runs
RETRY_STATUS = {429, 500, 502, 503, 504}
_SECRET_WORDS = ("SECRET", "TOKEN", "PASSWORD", "PASSWD", "API_KEY", "PRIVATE", "CREDENTIAL")


class Gone(Exception):
    """The job was deleted, or is no longer this worker's."""


class Client:
    def __init__(self, url: str, token: str, name: str, transport: httpx.BaseTransport | None = None, tries: int = 5):
        self.http = httpx.Client(base_url=url.rstrip("/") + "/api/ai-worker", transport=transport,
                                 headers={"Authorization": f"Bearer {token}", "X-AI-Worker": name,
                                          "User-Agent": "pdf2epub-ai-worker"},
                                 timeout=httpx.Timeout(300, connect=20))
        self.tries = tries

    def call(self, method: str, path: str, **kw: Any) -> httpx.Response:
        for attempt in range(self.tries):
            try:
                res = self.http.request(method, path, **kw)
            except httpx.TransportError as exc:
                if attempt == self.tries - 1:
                    raise
                log.warning("%s %s: %s; trying again", method, path, exc)
            else:
                if res.status_code in (404, 409):
                    raise Gone(res.text[:200])
                if res.status_code not in RETRY_STATUS:
                    res.raise_for_status()
                    return res
                if attempt == self.tries - 1:
                    res.raise_for_status()
            time.sleep(min(5 * 2**attempt, 60))
        raise AssertionError("unreachable")

    def claim(self) -> dict[str, Any] | None:
        res = self.call("POST", "/claim")
        return None if res.status_code == 204 else res.json()

    def download(self, path: str, to: Path) -> bool:
        res = self.call("GET", path)
        if res.status_code == 204:
            return False
        to.write_bytes(res.content)
        return True

    def upload(self, path: str, src: Path) -> None:
        with open(src, "rb") as fh:
            self.call("PUT", path, content=fh.read(), headers={"Content-Type": "application/octet-stream"})


# ---------------------------------------------------------------------------------------------------------
# The worker: claims jobs and runs each in a child process


def run_job(client: Client, job: dict[str, Any]) -> None:
    job_id = job["id"]
    work = Path(tempfile.mkdtemp(prefix="ai-"))
    child: subprocess.Popen | None = None
    state = {"done": 0, "total": 0, "lines": [], "result": None}
    lock = threading.Lock()
    stop = threading.Event()
    try:
        client.download(f"/jobs/{job_id}/input", work / "input.epub")
        if job.get("has_cache"):
            client.download(f"/jobs/{job_id}/cache", work / "cache.json")
        spec = {k: job.get(k) for k in ("task", "providers", "keys", "notes", "title", "authors")}
        env = {k: v for k, v in os.environ.items() if not any(w in k.upper() for w in _SECRET_WORDS)}
        child = subprocess.Popen([sys.executable, "-m", "pdf2epub.web.aiworker", "--child", str(work)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, text=True, encoding="utf-8")
        assert child.stdin and child.stdout
        child.stdin.write(json.dumps(spec))
        child.stdin.close()

        cache_sent = [0.0]

        def send(final: bool = False) -> None:
            with lock:
                lines, state["lines"] = state["lines"], []
                done, total = state["done"], state["total"]
            client.call("POST", f"/jobs/{job_id}/progress", json={"done": done, "total": total, "log": lines[-50:]})
            cache = work / "cache.json"
            if cache.is_file() and (final or time.monotonic() - cache_sent[0] > CACHE_SECONDS):
                client.upload(f"/jobs/{job_id}/cache", cache)
                cache_sent[0] = time.monotonic()

        def heartbeat() -> None:
            while not stop.wait(HEARTBEAT_SECONDS):
                try:
                    send()
                except Gone:
                    log.info("Job %s was deleted; stopping it", job_id)
                    child.kill()
                    return
                except Exception as exc:  # noqa: BLE001 -- the site is busy: the next beat tries again
                    log.warning("Progress not sent: %s", exc)

        beat = threading.Thread(target=heartbeat, daemon=True)
        beat.start()
        cache_sent[0] = time.monotonic()
        for line in child.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            with lock:
                if "progress" in msg:
                    state["done"], state["total"] = msg["progress"]
                elif "log" in msg:
                    state["lines"].append(f"{time.strftime('%H:%M:%S')} {str(msg['log'])[:280]}")
                else:
                    state["result"] = msg
        child.wait()
        stop.set()
        beat.join(timeout=5)
        send(final=True)
        result = state["result"] or {"failed": "The AI job stopped unexpectedly. Press Try again: finished paragraphs are kept."}
        if "done" in result:
            client.upload(f"/jobs/{job_id}/output", work / "output.epub")
            client.call("POST", f"/jobs/{job_id}/finish", json={"ai": result["done"]["ai"], "seconds": result["done"]["seconds"]})
            log.info("Job %s done", job_id)
        elif "paused" in result:
            client.call("POST", f"/jobs/{job_id}/pause", json=result["paused"])
            log.info("Job %s paused: %s", job_id, result["paused"]["message"])
        else:
            client.call("POST", f"/jobs/{job_id}/fail", json={"message": str(result["failed"])[:500]})
            log.info("Job %s failed: %s", job_id, result["failed"])
    except Gone:
        log.info("Job %s is gone", job_id)
    except Exception:  # noqa: BLE001 -- the site will requeue the job when its heartbeat stops
        log.exception("Job %s: the worker could not finish it", job_id)
    finally:
        stop.set()
        if child and child.poll() is None:
            child.kill()
            child.wait()
        shutil.rmtree(work, ignore_errors=True)


def serve(client: Client, parallel: int, poll: float, once: bool = False) -> None:
    running: list[threading.Thread] = []
    while True:
        running = [t for t in running if t.is_alive()]
        job = None
        if len(running) < parallel:
            try:
                job = client.claim()
            except Exception as exc:  # noqa: BLE001 -- the site is restarting: try again
                log.warning("Cannot reach the site: %s", exc)
        if job:
            log.info("Job %s: %s", job["id"], job["task"])
            t = threading.Thread(target=run_job, args=(client, job), daemon=True)
            t.start()
            running.append(t)
            continue
        if once:
            for t in running:
                t.join()
            return
        time.sleep(poll)


# ---------------------------------------------------------------------------------------------------------
# The child: one book


def _emit(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


class _ToParent(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("pdf2epub") and record.levelno >= logging.INFO:
            _emit({"log": record.getMessage()})


def run_child(work: Path) -> int:
    from ..ai import ProviderChain, ProviderUnavailable, StaticKeys
    from ..bookai import run

    spec = json.loads(sys.stdin.read())
    logging.getLogger().handlers[:] = [_ToParent()]
    logging.getLogger().setLevel(logging.WARNING)
    logging.getLogger("pdf2epub").setLevel(logging.INFO)
    started = time.monotonic()
    try:
        chain = ProviderChain(StaticKeys(spec.get("keys") or {}), list(spec.get("providers") or []), spec["task"])
        log.info("Using %s", ", ".join(f"{c.label} ({c.model})" for c in chain.clients))
        data, report = run(spec["task"], (work / "input.epub").read_bytes(), chain, work / "cache.json",
                           notes=spec.get("notes") or "", title=spec.get("title") or "", authors=spec.get("authors") or [],
                           progress=lambda done, total: _emit({"progress": [done, total]}))
        (work / "output.epub").write_bytes(data)
        _emit({"done": {"ai": report.as_dict(), "seconds": round(time.monotonic() - started, 1)}})
    except ProviderUnavailable as exc:
        if exc.kind in ("quota", "outage"):
            _emit({"paused": {"resume_at": exc.resume_at, "message": str(exc)}})
        elif exc.kind == "key":
            _emit({"failed": f"{exc}. Add or check your key in AI keys, then press Try again: finished paragraphs are kept."})
        else:
            _emit({"failed": f"{exc}. Finished paragraphs are kept: press Try again, or add another provider."})
    except Exception as exc:  # noqa: BLE001 -- every failure ends the job with a message
        logging.getLogger("pdf2epub").exception("The AI job failed")
        _emit({"failed": f"The AI job failed ({type(exc).__name__}). Finished paragraphs are kept: press Try again."})
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="pdf2epub-ai-worker", description="Run the AI book tools for the public site.")
    p.add_argument("--url", default=os.environ.get("PDF2EPUB_AI_URL", "http://web:5250"))
    p.add_argument("--name", default=socket.gethostname())
    p.add_argument("--parallel", type=int, default=3, help="books at a time (they mostly wait for the providers)")
    p.add_argument("--poll", type=float, default=5.0)
    p.add_argument("--once", action="store_true", help="run the waiting jobs, then exit")
    p.add_argument("--child", metavar="DIR", help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.child:
        return run_child(Path(args.child))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # not a line for every poll
    token = os.environ.get("PDF2EPUB_AI_TOKEN", "").strip()
    if not token:
        log.error("PDF2EPUB_AI_TOKEN is not set")
        return 2
    os.environ.pop("PDF2EPUB_AI_TOKEN", None)  # the children never see it
    tmp = Path(tempfile.gettempdir())
    tmp.mkdir(parents=True, exist_ok=True)
    serve(Client(args.url, token, args.name), max(1, args.parallel), args.poll, once=args.once)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
