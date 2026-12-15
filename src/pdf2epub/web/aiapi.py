"""The AI worker's API (/api/ai-worker): how the public site runs the AI book tools.

Translating, fixing OCR errors and modernizing a book take hundreds of requests to an AI provider with the user's
own API key. On the public site they run in the `ai` container (web/aiworker.py), which reaches the internet but
has no access to the data volume and holds no secret except its own token (PDF2EPUB_AI_TOKEN). Like the voice
worker, it calls this API: it claims a waiting job and gets that job's book and its owner's keys for the providers
the job uses, nothing else; it reports progress (the job's heartbeat), saves its paragraph cache here so a stopped
job continues where it was, and uploads the new EPUB. The sandboxed conversion worker then checks the EPUB
("finalize") before the user can download it, so the web app never opens it.

When the providers' usage limits are used up the worker reports a pause with the time they reset: the job waits
until then, or stops with that time suggested (jobs.pause_job).
"""

from __future__ import annotations

import hmac
import time
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from .auth import Auth
from .db import Database
from .jobs import Job, Library, pause_job
from .security import RateLimiter
from .settings import Settings

AI_ACTIONS = ("translate", "ocrfix", "modernize")
MAX_CACHE_BYTES = 64 * 1024 * 1024
MAX_OUTPUT_BYTES = 400 * 1024 * 1024


class ProgressBody(BaseModel):
    done: int = Field(ge=0)
    total: int = Field(ge=0)
    log: list[str] = Field(default_factory=list, max_length=50)


class FinishBody(BaseModel):
    ai: dict[str, Any]
    seconds: float = Field(ge=0)


class PauseBody(BaseModel):
    resume_at: float | None = None
    message: str = Field(max_length=500)


class FailBody(BaseModel):
    message: str = Field(max_length=500)


def router(settings: Settings, db: Database, library: Library, auth: Auth, limiter: RateLimiter,
           keys_for: Callable[[str, list[str]], dict[str, dict[str, Any]]]) -> APIRouter:
    r = APIRouter(prefix="/api/ai-worker")

    def worker(request: Request) -> str:
        token = settings.ai_token
        if not token:
            raise HTTPException(404, "Not found")
        header = request.headers.get("authorization", "")
        given = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not hmac.compare_digest(given.encode(), token.encode()):
            limiter.allow("auth", auth.client(request).ip)
            auth.audit(request, None, "ai.denied", "denied", target=request.url.path)
            raise HTTPException(401, "Bad AI worker token")
        name = request.headers.get("x-ai-worker", "").strip()[:80]
        return f"ai:{name or 'worker'}"

    def claimed(job_id: str, name: str) -> Job:
        job = library.get(job_id)
        if job is None:
            raise HTTPException(404, "No such job")  # deleted by its owner: the worker stops
        if job.pending not in AI_ACTIONS or job.status != "building" or job.worker != name:
            raise HTTPException(409, "This job is not being run by this worker")
        return job

    def cache_path(job: Job):
        return library.dir(job.id) / f"{job.pending}-cache.json"

    @r.post("/claim")
    def claim(request: Request, name: str = Depends(worker)) -> Response:
        row = db.claim_job(name, kinds=("epub",), actions=AI_ACTIONS)
        if row is None:
            return Response(status_code=204)
        job = Job.from_row(row)
        o = job.options or {}
        providers = [p for p in o.get("providers") or [] if isinstance(p, str)]
        keys = keys_for(job.owner_id, providers)
        db.update_job(job.id, stage=job.pending, log=[*job.log, f"{time.strftime('%H:%M:%S')} Started"][-200:])
        auth.audit(request, None, "ai.claim", target=job.id, worker=name, providers=",".join(keys))
        return JSONResponse({
            "id": job.id, "task": job.pending, "attempts": job.attempts, "providers": providers, "keys": keys,
            "notes": o.get("notes", ""), "title": (o.get("title") or "").strip(),
            "authors": [a.strip() for a in (o.get("author") or "").split(",") if a.strip()],
            "has_cache": cache_path(job).is_file(),
        })

    @r.get("/jobs/{job_id}/input")
    def book(job_id: str, name: str = Depends(worker)) -> FileResponse:
        return FileResponse(library.input_path(claimed(job_id, name)), media_type="application/epub+zip")

    @r.get("/jobs/{job_id}/cache")
    def get_cache(job_id: str, name: str = Depends(worker)) -> Response:
        path = cache_path(claimed(job_id, name))
        if not path.is_file():
            return Response(status_code=204)
        return FileResponse(path, media_type="application/json")

    async def receive(request: Request, path, limit: int) -> int:
        size = 0
        tmp = path.with_suffix(path.suffix + ".tmp")
        with open(tmp, "wb") as fh:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    fh.close()
                    tmp.unlink(missing_ok=True)
                    raise HTTPException(413, "Too large")
                fh.write(chunk)
        tmp.replace(path)
        return size

    @r.put("/jobs/{job_id}/cache")
    async def put_cache(job_id: str, request: Request, name: str = Depends(worker)) -> dict:
        job = claimed(job_id, name)
        size = await receive(request, cache_path(job), MAX_CACHE_BYTES)
        db.update_job(job.id, heartbeat=time.time())
        return {"ok": True, "bytes": size}

    @r.post("/jobs/{job_id}/progress")
    def progress(job_id: str, body: ProgressBody, name: str = Depends(worker)) -> dict:
        job = claimed(job_id, name)
        lines = [line[:300] for line in body.log]
        db.update_job(job.id, done=min(body.done, body.total), total=body.total, heartbeat=time.time(),
                      log=[*job.log, *lines][-200:])
        return {"ok": True}

    @r.put("/jobs/{job_id}/output")
    async def output(job_id: str, request: Request, name: str = Depends(worker)) -> dict:
        job = claimed(job_id, name)
        size = await receive(request, library.dir(job.id) / "ai-output.epub", MAX_OUTPUT_BYTES)
        db.update_job(job.id, heartbeat=time.time())
        return {"ok": True, "bytes": size}

    @r.post("/jobs/{job_id}/finish")
    def finish(job_id: str, body: FinishBody, request: Request, name: str = Depends(worker)) -> dict:
        job = claimed(job_id, name)
        out = library.dir(job.id) / "ai-output.epub"
        if not out.is_file():
            raise HTTPException(409, "Upload the book first")
        out.replace(library.epub_path(job))
        # The sandboxed conversion worker checks the new EPUB (EPUBCheck, its contents) and finishes the job.
        report = {"ai": _clean_summary(body.ai), "seconds": round(body.seconds, 1)}
        db.update_job(job.id, status="queued", pending="finalize", worker="", report=report, stage="finalize",
                      log=[*job.log, f"{time.strftime('%H:%M:%S')} Checking the new book"][-200:])
        auth.audit(request, None, "ai.finish", target=job.id, worker=name)
        return {"ok": True}

    @r.post("/jobs/{job_id}/pause")
    def pause(job_id: str, body: PauseBody, request: Request, name: str = Depends(worker)) -> dict:
        job = claimed(job_id, name)
        outcome = pause_job(db, job, body.resume_at, body.message)
        db.update_job(job.id, log=[*job.log, f"{time.strftime('%H:%M:%S')} {body.message[:250]}"][-200:])
        auth.audit(request, None, "ai.pause", target=job.id, worker=name, result=outcome)
        return {"ok": True, "outcome": outcome}

    @r.post("/jobs/{job_id}/fail")
    def fail(job_id: str, body: FailBody, request: Request, name: str = Depends(worker)) -> dict:
        job = claimed(job_id, name)
        db.update_job(job.id, status="failed", pending=None, error=body.message.strip() or "The AI job failed")
        auth.audit(request, None, "ai.fail", "error", target=job.id, worker=name, message=body.message[:200])
        return {"ok": True}

    return r


def _clean_summary(ai: dict[str, Any]) -> dict[str, Any]:
    """The worker's summary of what it changed (bookai.Report), kept to numbers and short strings."""
    def num(v: Any) -> float:
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 10**9 else 0

    def items(v: Any) -> list:
        return [{str(k)[:40]: str(x)[:1000] for k, x in f.items()} if isinstance(f, dict) else str(f)[:1000]
                for f in (v if isinstance(v, list) else [])[:500]]

    out: dict[str, Any] = {k: num(ai.get(k)) for k in
                           ("paragraphs", "pieces", "changed", "kept", "formatting_dropped", "rejected_edits", "seconds")}
    out["task"] = str(ai.get("task", ""))[:20]
    out["flagged"], out["samples"] = items(ai.get("flagged")), items(ai.get("samples"))
    providers = ai.get("providers") if isinstance(ai.get("providers"), dict) else {}
    out["providers"] = {str(k)[:60]: num(v) for k, v in list(providers.items())[:10]}
    return out
