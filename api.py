from __future__ import annotations
"""RTL Guardian FastAPI backend — powers Web UI, Vivado Tcl, and EDA Playground extension."""

import base64
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, Field

from agent import DEFAULT_MODELS, extract_module_name, run_agent, safe_filename

app = FastAPI(title="RTL Guardian API", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

DB_DIR = Path(os.getenv("RTL_GUARDIAN_DATA_DIR", str(Path(tempfile.gettempdir()) / "rtl_guardian_api")))
DB_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DB_DIR / "jobs.db"
DB_LOCK = threading.Lock()


def init_db() -> None:
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL,
                mode TEXT NOT NULL,
                rtl_name TEXT NOT NULL,
                tb_name TEXT NOT NULL,
                fpga_part TEXT NOT NULL,
                progress_json TEXT NOT NULL,
                result_json TEXT,
                artifacts_json TEXT,
                error_text TEXT
            )
            """
        )
        conn.commit()


init_db()


class JobRequest(BaseModel):
    mode: Literal["design_from_spec", "auto_pilot", "auto_fix", "tutor"] = "auto_pilot"
    spec_text: str = ""
    rtl_name: str = "design.v"
    rtl_code: str = ""
    tb_name: str = "tb_design.v"
    tb_code: str = ""
    max_attempts: int = Field(default=3, ge=1, le=5)
    model: str = "auto"
    fpga_part: str = "xc7z020clg400-1"
    gemini_api_key: Optional[str] = None
    groq_api_key: Optional[str] = None


def _create_job(req: JobRequest, rtl_name: str, tb_name: str) -> str:
    job_id = uuid.uuid4().hex[:10]
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, created_at, status, mode, rtl_name, tb_name, fpga_part, progress_json
            ) VALUES (?, ?, 'running', ?, ?, ?, ?, ?)
            """,
            (job_id, now, req.mode, rtl_name, tb_name, req.fpga_part, json.dumps(["Queued job..."])),
        )
        conn.commit()
    return job_id


def _append_progress(job_id: str, message: str) -> None:
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT progress_json FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            return
        lines = json.loads(row[0] or "[]")
        lines.append(message)
        conn.execute("UPDATE jobs SET progress_json = ? WHERE job_id = ?", (json.dumps(lines[-100:]), job_id))
        conn.commit()


def _finish_job(
    job_id: str, status: str, result: Optional[dict] = None,
    artifacts: Optional[dict[str, bytes]] = None, error_text: str = "",
) -> None:
    enc = {k: base64.b64encode(v).decode("ascii") for k, v in (artifacts or {}).items()}
    rtl_name = (result or {}).get("source_rtl_name")
    tb_name = (result or {}).get("source_tb_name")
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        if rtl_name and tb_name:
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, rtl_name = ?, tb_name = ?, result_json = ?,
                    artifacts_json = ?, error_text = ?
                WHERE job_id = ?
                """,
                (status, rtl_name, tb_name, json.dumps(result), json.dumps(enc), error_text, job_id),
            )
        else:
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, result_json = ?, artifacts_json = ?, error_text = ?
                WHERE job_id = ?
                """,
                (
                    status,
                    json.dumps(result) if result is not None else None,
                    json.dumps(enc),
                    error_text,
                    job_id,
                ),
            )
        conn.commit()


def _get_job(job_id: str) -> Optional[dict]:
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        return None
    data = dict(row)
    data["progress"] = json.loads(data.get("progress_json") or "[]")
    data["result"] = json.loads(data["result_json"]) if data.get("result_json") else None
    raw_art = json.loads(data.get("artifacts_json") or "{}")
    data["artifacts"] = {k: base64.b64decode(v) for k, v in raw_art.items()}
    return data


def _execute_pipeline(req: JobRequest, rtl_name: str, tb_name: str, status_cb=None) -> tuple[dict, dict[str, bytes]]:
    with tempfile.TemporaryDirectory(prefix="rtl_guardian_api_") as folder:
        workdir = Path(folder)
        rtl_file = tb_file = None
        if req.mode != "design_from_spec":
            rtl_file = workdir / rtl_name
            rtl_file.write_text(req.rtl_code, encoding="utf-8")
            if req.tb_code.strip():
                tb_file = workdir / tb_name
                tb_file.write_text(req.tb_code, encoding="utf-8")
        result = run_agent(
            rtl_path=rtl_file,
            tb_path=tb_file,
            mode=req.mode,
            max_attempts=req.max_attempts,
            save_artifacts_dir=workdir,
            status_cb=status_cb,
            selected_model=req.model,
            api_key=req.gemini_api_key,
            groq_api_key=req.groq_api_key,
            spec_text=req.spec_text,
        )
        artifacts = {}
        for name in ("wave_before.vcd", "wave_after.vcd"):
            p = workdir / name
            if p.is_file():
                artifacts[name] = p.read_bytes()
        return result, artifacts


def _worker(job_id: str, req: JobRequest, rtl_name: str, tb_name: str) -> None:
    try:
        result, artifacts = _execute_pipeline(
            req, rtl_name, tb_name, status_cb=lambda m: _append_progress(job_id, m)
        )
        _finish_job(job_id, "done", result=result, artifacts=artifacts)
    except Exception as exc:
        _append_progress(job_id, f"Pipeline error: {exc}")
        _finish_job(job_id, "error", error_text=str(exc))


def _make_vivado_tcl(rtl_filename: str, top_module: str, part: str) -> str:
    rtl_filename = safe_filename(rtl_filename, "design_verified.v")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", top_module):
        top_module = "design_top"
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", part):
        part = "xc7z020clg400-1"
    return (
        "# RTL Guardian - Vivado build script\n"
        f"read_verilog ./{rtl_filename}\n"
        f"synth_design -top {top_module} -part {part}\n"
        "opt_design\nplace_design\nroute_design\n"
        f"report_timing_summary -file {top_module}_timing.rpt\n"
        f"report_utilization -file {top_module}_utilization.rpt\n"
        f"write_bitstream -force {top_module}.bit\nexit\n"
    )


@app.get("/health")
def health() -> dict:
    return {
        "ok": True,
        "iverilog": bool(shutil.which("iverilog")),
        "vvp": bool(shutil.which("vvp")),
        "groq_configured": bool(os.getenv("GROQ_API_KEY", "").strip()),
        "gemini_configured": bool(os.getenv("GEMINI_API_KEY", "").strip()),
        "models": DEFAULT_MODELS,
    }


@app.post("/v1/jobs")
def submit_job(req: JobRequest) -> dict:
    rtl_name = safe_filename(req.rtl_name, "design.v")
    tb_name = safe_filename(req.tb_name or f"tb_{Path(rtl_name).stem}.v", "tb_design.v")
    job_id = _create_job(req, rtl_name, tb_name)
    threading.Thread(target=_worker, args=(job_id, req, rtl_name, tb_name), daemon=True).start()
    return {"job_id": job_id, "status": "running"}


@app.post("/v1/verify")
def verify_sync(req: JobRequest) -> dict:
    """Synchronous endpoint for Vivado Tcl hooks and CLI/EDA integrations."""
    rtl_name = safe_filename(req.rtl_name, "design.v")
    tb_name = safe_filename(req.tb_name or f"tb_{Path(rtl_name).stem}.v", "tb_design.v")
    job_id = _create_job(req, rtl_name, tb_name)
    try:
        result, artifacts = _execute_pipeline(
            req, rtl_name, tb_name, status_cb=lambda m: _append_progress(job_id, m)
        )
        _finish_job(job_id, "done", result=result, artifacts=artifacts)
        return {"job_id": job_id, "status": "done", "result": result}
    except Exception as exc:
        _finish_job(job_id, "error", error_text=str(exc))
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/v1/jobs")
def list_jobs(limit: int = 20) -> list[dict]:
    limit = max(1, min(limit, 50))
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT job_id, created_at, status, mode, rtl_name, result_json FROM jobs ORDER BY rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        res = json.loads(item.pop("result_json") or "{}")
        item["passed"] = bool(res.get("passed"))
        item["final_status"] = res.get("final_status", item["status"].upper())
        item["model_used"] = res.get("model_used", "-")
        items.append(item)
    return items


@app.get("/v1/jobs/{job_id}")
def get_job_status(job_id: str) -> dict:
    job = _get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "job_id": job["job_id"],
        "created_at": job["created_at"],
        "status": job["status"],
        "mode": job["mode"],
        "rtl_name": job["rtl_name"],
        "tb_name": job["tb_name"],
        "progress": job["progress"],
        "result": job["result"],
        "artifact_names": list(job["artifacts"].keys()),
        "error_text": job["error_text"] or "",
    }


@app.get("/v1/jobs/{job_id}/bundle.zip")
def download_bundle(job_id: str) -> Response:
    job = _get_job(job_id)
    if not job or not job.get("result"):
        raise HTTPException(status_code=404, detail="Completed job not found")
    res = job["result"]
    rtl_name = res.get("source_rtl_name", "design.v")
    tb_name = res.get("source_tb_name", "tb_design.v")
    fixed_name = f"{Path(rtl_name).stem}_verified.v"
    tb_out_name = f"{Path(tb_name).stem}_verified.v"
    top = extract_module_name(res.get("final_rtl", ""), "design_top")
    tcl = _make_vivado_tcl(fixed_name, top, job.get("fpga_part", "xc7z020clg400-1"))
    report = (
        "RTL Guardian verification report\n"
        f"Tier: {res.get('tier')}\nPassed: {res.get('passed')}\n"
        f"Model: {res.get('model_used')}\nTB SHA-256: {res.get('tb_sha256')}\n\n"
        f"{res.get('message')}\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if res.get("spec_text"):
            zf.writestr("specification.txt", res["spec_text"])
        if res.get("final_rtl"):
            zf.writestr(fixed_name, res["final_rtl"])
        if res.get("final_tb"):
            zf.writestr(tb_out_name, res["final_tb"])
        zf.writestr("build.tcl", tcl)
        zf.writestr("rtl_guardian_report.txt", report)
        for name, data in job["artifacts"].items():
            zf.writestr(name, data)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{Path(rtl_name).stem}_verified.zip"'},
    )
