"""
Backend render queue server for Unity+Blender workers.
- Android app submits render jobs (JSON) -> queued
- Unity worker fetches next job (FIFO), renders via Blender, uploads result image
- Server marks job finished and serves result URL; Android can poll status

Tech stack: FastAPI + SQLite (SQLAlchemy) + Static file hosting for results
Secure worker endpoints with an optional API key via env var WORKER_API_KEY.
Optionally protect client job creation with ANDROID_API_KEY.

Run locally:
  pip install -r requirements.txt
  uvicorn backendrender:app --host 0.0.0.0 --port 8080

Env (optional):
  DATA_DIR=./data
  LEASE_SECONDS=1800
  WORKER_API_KEY=supersecret_worker
  ANDROID_API_KEY=supersecret_client
  BASE_URL=https://api.example.com            # used in result URLs; falls back to request base URL

Swagger UI: http://localhost:8080/docs
"""
from __future__ import annotations
from typing import Any, List, Optional

import json
import os
import shutil
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Depends, HTTPException, Request, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi import Response
from pydantic import BaseModel, Field

from sqlalchemy import (
    Column,
    String,
    DateTime,
    Text,
    create_engine,
    select,
    update,
)
from sqlalchemy.orm import declarative_base, sessionmaker, Session

# =========================
# Config & constants
# =========================
DATA_DIR = os.environ.get("DATA_DIR", "data")
RESULTS_DIR = os.path.join(DATA_DIR, "results")
DB_PATH = os.path.join(DATA_DIR, "backendrender.db")
LEASE_SECONDS = int(os.environ.get("LEASE_SECONDS", "1800"))  # 30 minutes
BASE_URL_ENV = os.environ.get("BASE_URL")  # optional override for absolute links

# Optional API keys (if set, are enforced)
ANDROID_API_KEY = os.environ.get("ANDROID_API_KEY")
WORKER_API_KEY = os.environ.get("WORKER_API_KEY")

os.makedirs(RESULTS_DIR, exist_ok=True)

# =========================
# Database setup (SQLite)
# =========================
engine = create_engine(
    f"sqlite:///{DB_PATH}", echo=False, connect_args={"check_same_thread": False}
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()

class Job(Base):
    __tablename__ = "jobs"

    id = Column(String, primary_key=True, index=True)
    user_id = Column(String, nullable=True)
    project_json = Column(Text, nullable=False)  # raw JSON string from Android
    status = Column(String, default="queued", index=True)  # queued | in_progress | finished | failed

    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    assigned_worker_id = Column(String, nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)

    result_path = Column(String, nullable=True)
    result_url = Column(String, nullable=True)
    fail_reason = Column(String, nullable=True)

Base.metadata.create_all(engine)

# =========================
# Pydantic models
# =========================
class CreateJobPayload(BaseModel):
    project: dict[str, Any] = Field(..., description="Project data as JSON")
    user_id: Optional[str] = Field(None, description="Optional app-side user identifier")

class CreateJobResponse(BaseModel):
    job_id: str
    status: str = "queued"

class NextJobResponse(BaseModel):
    job_id: str
    project: dict[str, Any]
    lease_seconds: int

class JobStatusResponse(BaseModel):
    job_id: str
    status: str
    result_url: Optional[str] = None
    fail_reason: Optional[str] = None

class FailPayload(BaseModel):
    reason: str

class HeartbeatPayload(BaseModel):
    extend_seconds: int = Field(LEASE_SECONDS, ge=30, le=24*3600)

class QueuedJob(BaseModel):
    job_id: str
    user_id: Optional[str]
    status: str
    created_at: datetime
    assigned_worker_id: Optional[str] = None
    lease_expires_at: Optional[datetime] = None
    project: dict[str, Any]

class JobLite(BaseModel):
    job_id: str
    status: str
    user_id: Optional[str]
    created_at: datetime
    result_url: Optional[str] = None
    fail_reason: Optional[str] = None

# =========================
# App & middleware
# =========================
app = FastAPI(title="Backend Render Queue", version="1.0.0")

# CORS: allow your app domains here
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # tighten in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Serve results and any other static files under /files
app.mount("/files", StaticFiles(directory=DATA_DIR), name="files")

# =========================
# Helpers
# =========================

def get_db() -> Session:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def require_android_key(request: Request):
    if ANDROID_API_KEY:
        key = request.headers.get("X-API-Key")
        if key != ANDROID_API_KEY:
            raise HTTPException(status_code=401, detail="Invalid client API key")


def require_worker_key(request: Request):
    if WORKER_API_KEY:
        key = request.headers.get("X-API-Key")
        if key != WORKER_API_KEY:
            raise HTTPException(status_code=401, detail="Invalid worker API key")


def make_absolute_url(request: Request, path: str) -> str:
    base = BASE_URL_ENV.rstrip("/") if BASE_URL_ENV else str(request.base_url).rstrip("/")
    if not path.startswith("/"):
        path = "/" + path
    return base + path

# =========================
# Endpoints: Client (Android)
# =========================
@app.post("/api/v1/jobs", response_model=CreateJobResponse)
async def create_job(payload: CreateJobPayload, request: Request, db: Session = Depends(get_db)):
    """Android app posts a new render request; server enqueues it (FIFO by created_at)."""
    require_android_key(request)

    job_id = uuid.uuid4().hex
    job = Job(
        id=job_id,
        user_id=payload.user_id,
        project_json=json.dumps(payload.project, separators=(",", ":")),
        status="queued",
        created_at=now_utc(),
        updated_at=now_utc(),
    )
    db.add(job)
    db.commit()

    return CreateJobResponse(job_id=job_id)


@app.get("/api/v1/jobs/{job_id}/status", response_model=JobStatusResponse)
async def get_job_status(job_id: str, request: Request, db: Session = Depends(get_db)):
    """Android app polls for status; returns queued/in_progress/finished/failed + result_url when done."""
    job: Job | None = db.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    return JobStatusResponse(
        job_id=job.id,
        status=job.status,
        result_url=job.result_url,
        fail_reason=job.fail_reason,
    )

# =========================
# Endpoints: Worker (Unity)
# =========================
@app.get("/api/v1/jobs/next", response_model=Optional[NextJobResponse])
async def fetch_next_job(request: Request, worker_id: str, db: Session = Depends(get_db)):
    """
    Unity worker fetches the next job in FIFO order.
    - Assigns the job to this worker and sets a lease.
    - Returns 204 if no work.
    """
    require_worker_key(request)
    lease_until = now_utc() + timedelta(seconds=LEASE_SECONDS)

    # Attempt to atomically claim the oldest queued job.
    # Use a small loop to avoid rare races when multiple workers hit simultaneously.
    for _ in range(3):
        # 1) candidate queued job
        q = db.execute(
            select(Job).where(Job.status == "queued").order_by(Job.created_at.asc()).limit(1)
        ).scalar_one_or_none()

        candidate: Optional[Job] = q

        # if none queued, try expired in_progress
        if candidate is None:
            q = db.execute(
                select(Job)
                .where(Job.status == "in_progress", Job.lease_expires_at != None, Job.lease_expires_at < now_utc())
                .order_by(Job.created_at.asc())
                .limit(1)
            ).scalar_one_or_none()
            candidate = q

        if candidate is None:
            return JSONResponse(status_code=200, content={"job_id": None})
            # return Response(status_code=204)

        # try to update conditionally (ensures no one else claimed it between select & update)
        expected_status = candidate.status
        rows = db.execute(
            update(Job)
            .where(Job.id == candidate.id, Job.status == expected_status)
            .values(
                status="in_progress",
                assigned_worker_id=worker_id,
                lease_expires_at=lease_until,
                updated_at=now_utc(),
            )
        )
        db.commit()

        if rows.rowcount == 1:
            # success
            project = json.loads(candidate.project_json)
            return NextJobResponse(job_id=candidate.id, project=project, lease_seconds=LEASE_SECONDS)
        # else: race -> retry loop

    # If we got here, we failed to claim due to contention
    return JSONResponse(status_code=409, content={"detail": "Contention; try again"})


@app.post("/api/v1/jobs/{job_id}/heartbeat")
async def heartbeat(job_id: str, payload: HeartbeatPayload, request: Request, db: Session = Depends(get_db)):
    """Worker extends the lease on a job it's processing."""
    require_worker_key(request)
    job: Job | None = db.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status != "in_progress":
        raise HTTPException(status_code=400, detail=f"Job not in progress (status={job.status})")

    job.lease_expires_at = now_utc() + timedelta(seconds=payload.extend_seconds)
    job.updated_at = now_utc()
    db.commit()
    return {"ok": True, "lease_expires_at": job.lease_expires_at}


@app.post("/api/v1/jobs/{job_id}/result")
async def upload_result(
    job_id: str,
    request: Request,
    file: UploadFile = File(..., description="Rendered image file (png/jpg)"),
    db: Session = Depends(get_db),
):
    """
    Worker uploads the final rendered image. Marks job finished and returns public URL.
    """
    require_worker_key(request)

    job: Job | None = db.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    # Save file to results dir
    ext = os.path.splitext(file.filename or "")[1].lower() or ".png"
    if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
        ext = ".png"
    dest_rel = f"results/{job_id}{ext}"
    dest_abs = os.path.join(DATA_DIR, dest_rel)

    with open(dest_abs, "wb") as out:
        shutil.copyfileobj(file.file, out)

    public_url = make_absolute_url(request, f"/files/{dest_rel}")

    job.status = "finished"
    job.result_path = dest_abs
    job.result_url = public_url
    job.updated_at = now_utc()
    job.lease_expires_at = None
    db.commit()

    return {"ok": True, "result_url": public_url}


@app.post("/api/v1/jobs/{job_id}/fail")
async def mark_failed(job_id: str, payload: FailPayload, request: Request, db: Session = Depends(get_db)):
    """Worker marks a job as failed with a reason (e.g., Blender error)."""
    require_worker_key(request)
    job: Job | None = db.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    job.status = "failed"
    job.fail_reason = payload.reason
    job.updated_at = now_utc()
    db.commit()
    return {"ok": True}

# =========================
# Misc endpoints
# =========================
@app.get("/api/v1/jobs/{job_id}")
async def get_job(job_id: str, db: Session = Depends(get_db)):
    job: Job | None = db.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "id": job.id,
        "status": job.status,
        "user_id": job.user_id,
        "assigned_worker_id": job.assigned_worker_id,
        "lease_expires_at": job.lease_expires_at,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "result_url": job.result_url,
        "fail_reason": job.fail_reason,
    }


@app.get("/api/v1/health")
async def health():
    return {"ok": True, "time": now_utc().isoformat()}

@app.get("/api/v1/jobs/queued", response_model=List[QueuedJob])
async def list_queued_jobs(
    request: Request,
    limit: int = 100,
    offset: int = 0,
    user_id: Optional[str] = None,
    db: Session = Depends(get_db),
):
    require_worker_key(request)  # or relax for debugging
    q = select(Job).where(Job.status == "queued")
    if user_id: q = q.where(Job.user_id == user_id)
    q = q.order_by(Job.created_at.asc()).offset(offset).limit(limit)
    rows = db.execute(q).scalars().all()
    return [
        QueuedJob(
            job_id=j.id,
            user_id=j.user_id,
            status=j.status,
            created_at=j.created_at,
            assigned_worker_id=j.assigned_worker_id,
            lease_expires_at=j.lease_expires_at,
            project=json.loads(j.project_json),
        ) for j in rows
    ]

@app.get("/api/v1/jobs", response_model=List[JobLite])
async def list_jobs(
    request: Request,
    status: Optional[str] = None,
    user_id: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
):
    require_worker_key(request)  # or protect differently
    q = select(Job)
    if status: q = q.where(Job.status == status)
    if user_id: q = q.where(Job.user_id == user_id)
    q = q.order_by(Job.created_at.desc()).offset(offset).limit(limit)
    rows = db.execute(q).scalars().all()
    return [
        JobLite(
            job_id=j.id,
            status=j.status,
            user_id=j.user_id,
            created_at=j.created_at,
            result_url=j.result_url,
            fail_reason=j.fail_reason,
        ) for j in rows
    ]

# =========================
# Example requirements.txt (put in a separate file in your repo)
# =========================
# fastapi==0.115.*
# uvicorn[standard]==0.30.*
# sqlalchemy==2.*
# pydantic==2.*
# python-multipart==0.0.*

# --- Deletions (single & bulk) ---

@app.delete("/api/v1/jobs/{job_id}")
async def delete_job(
    job_id: str,
    request: Request,
    force: bool = False,
    db: Session = Depends(get_db),
):
    """
    Delete a single job by ID.
    - Requires worker key (treat as admin).
    - If the job is in_progress, refuse unless force=true.
    - Also removes any saved result file.
    """
    require_worker_key(request)

    job: Job | None = db.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status == "in_progress" and not force:
        raise HTTPException(status_code=409, detail="Job is in progress; pass force=true to delete")

    # Best-effort delete of result file
    if job.result_path and os.path.isfile(job.result_path):
        try:
            os.remove(job.result_path)
        except Exception:
            pass  # ignore filesystem errors during cleanup

    db.delete(job)
    db.commit()
    return {"ok": True, "deleted": job_id}


@app.delete("/api/v1/jobs")
async def delete_jobs(
    request: Request,
    status: Optional[str] = None,
    user_id: Optional[str] = None,
    older_than_seconds: Optional[int] = None,
    include_in_progress: bool = False,
    limit: int = 10_000,
    db: Session = Depends(get_db),
):
    """
    Bulk delete jobs with optional filters.
    Query params:
      - status: filter by job status (queued|in_progress|finished|failed)
      - user_id: delete only jobs for a particular user
      - older_than_seconds: only delete jobs older than N seconds
      - include_in_progress: allow deletion of in-progress jobs
      - limit: safety cap on how many to delete in one call (default 10k)

    Returns counts and list of deleted job_ids (truncated if very large).
    """
    require_worker_key(request)

    q = select(Job)
    if status:
        q = q.where(Job.status == status)
    if user_id:
        q = q.where(Job.user_id == user_id)
    if older_than_seconds is not None:
        cutoff = now_utc() - timedelta(seconds=int(older_than_seconds))
        q = q.where(Job.created_at < cutoff)

    q = q.order_by(Job.created_at.asc()).limit(limit)
    rows: list[Job] = db.execute(q).scalars().all()

    deleted_ids: list[str] = []
    skipped_in_progress = 0

    for j in rows:
        if j.status == "in_progress" and not include_in_progress:
            skipped_in_progress += 1
            continue

        # remove file if present
        if j.result_path and os.path.isfile(j.result_path):
            try:
                os.remove(j.result_path)
            except Exception:
                pass

        deleted_ids.append(j.id)
        db.delete(j)

    db.commit()
    return {
        "ok": True,
        "deleted_count": len(deleted_ids),
        "skipped_in_progress": skipped_in_progress,
        "deleted_job_ids": deleted_ids[:500],  # avoid overlong responses
    }


if __name__ == "__main__":
    # For local dev convenience: python backendrender.py
    import uvicorn
    uvicorn.run("backendrender:app", host="0.0.0.0", port=8080, reload=True)
