from __future__ import annotations
"""Zero-dependency Python bridge connecting Vivado Tcl to the RTL Guardian FastAPI backend."""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def http_json(url: str, payload: dict | None = None, timeout: int = 30) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json", "User-Agent": "RTL-Guardian-Vivado/2.0"}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def main() -> int:
    parser = argparse.ArgumentParser(description="RTL Guardian Vivado Bridge")
    parser.add_argument("--rtl", required=True)
    parser.add_argument("--tb", default="")
    parser.add_argument("--api", default=os.getenv("RTL_GUARDIAN_API", "http://127.0.0.1:8000"))
    parser.add_argument("--mode", default="auto_pilot", choices=["auto_pilot", "auto_fix"])
    parser.add_argument("--overwrite", action="store_true", help="Replace RTL file in place on PASS")
    args = parser.parse_args()

    api = args.api.rstrip("/")
    rtl_path = Path(args.rtl)
    tb_path = Path(args.tb) if args.tb and Path(args.tb).is_file() else None

    if not rtl_path.is_file():
        print(f"[RTL-Guardian] ERROR: RTL file not found: {rtl_path}")
        return 1

    payload = {
        "mode": args.mode,
        "rtl_name": rtl_path.name,
        "rtl_code": rtl_path.read_text(encoding="utf-8", errors="replace"),
        "tb_name": tb_path.name if tb_path else f"tb_{rtl_path.stem}.v",
        "tb_code": tb_path.read_text(encoding="utf-8", errors="replace") if tb_path else "",
        "max_attempts": 3,
        "model": "auto",
    }

    print(f"[RTL-Guardian] Submitting {rtl_path.name} to {api} ...")
    try:
        start = http_json(f"{api}/v1/jobs", payload)
    except (urllib.error.URLError, TimeoutError) as exc:
        print(f"[RTL-Guardian] ERROR: Cannot reach API ({api}): {exc}")
        return 2

    job_id = start["job_id"]
    printed = 0
    while True:
        time.sleep(1.5)
        job = http_json(f"{api}/v1/jobs/{job_id}")
        lines = job.get("progress") or []
        for line in lines[printed:]:
            print(f"[RTL-Guardian] {line}", flush=True)
        printed = len(lines)
        if job.get("status") != "running":
            break

    if job.get("status") != "done" or not job.get("result"):
        print(f"[RTL-Guardian] FAILED: {job.get('error_text', 'Unknown error')}")
        return 3

    res = job["result"]
    print(f"[RTL-Guardian] Tier: {res.get('tier')} | Model: {res.get('model_used')}")
    print(f"[RTL-Guardian] TB SHA-256: {res.get('tb_sha256')}")

    if res.get("passed"):
        out_rtl = rtl_path if args.overwrite else rtl_path.with_name(f"{rtl_path.stem}_verified{rtl_path.suffix}")
        out_rtl.write_text(res.get("final_rtl", "") + "\n", encoding="utf-8")
        print(f"[RTL-Guardian] PASS! Verified RTL written to: {out_rtl}")
        if res.get("tb_repaired") and res.get("final_tb"):
            out_tb = rtl_path.with_name(f"tb_{rtl_path.stem}_verified.v")
            out_tb.write_text(res["final_tb"] + "\n", encoding="utf-8")
            print(f"[RTL-Guardian] Auto-repaired reference TB written to: {out_tb}")
        return 0

    print("[RTL-Guardian] NOT VERIFIED:")
    print(res.get("message", ""))
    return 4


if __name__ == "__main__":
    sys.exit(main())
