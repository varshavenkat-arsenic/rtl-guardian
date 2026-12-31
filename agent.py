import argparse
import concurrent.futures
import difflib
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from google import genai
from google.genai import types

FENCE = chr(96) * 3
FALLBACK_MODELS = [
    os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
    "gemini-helium",
]
KEY_SIGNALS: Optional[List[str]] = None

API_TIMEOUT_MS = 18_000
CALL_TIMEOUT_SEC = 20
MAX_VCD_LINES = 50_000
MAX_VCD_SIGNALS = 12
MAX_EVENTS_PER_SIGNAL = 2_000


def _emit(status_cb: Optional[Callable[[str], None]], msg: str) -> None:
    print(f"[RTL-Guardian] {msg}", flush=True)
    if status_cb:
        status_cb(msg)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def preflight_check(rtl_code: str, tb_code: str) -> List[str]:
    """Validate tools and uploaded Verilog before spending an API call."""
    issues = []
    if not shutil.which("iverilog") or not shutil.which("vvp"):
        issues.append("Icarus Verilog (iverilog / vvp) is missing from PATH.")
    if not rtl_code.strip() or "module " not in rtl_code:
        issues.append("RTL file is empty or missing a Verilog 'module' declaration.")
    if not tb_code.strip() or "module " not in tb_code:
        issues.append("Testbench file is empty or missing a Verilog 'module' declaration.")
    return issues


def _find_vcd(workdir: Path) -> Optional[Path]:
    default_vcd = workdir / "wave.vcd"
    if default_vcd.exists():
        return default_vcd
    vcds = sorted(workdir.glob("*.vcd"), key=lambda p: p.stat().st_mtime, reverse=True)
    return vcds[0] if vcds else None


def _safe_copy(src: Path, dst: Path) -> None:
    if src.resolve() != dst.resolve():
        shutil.copyfile(src, dst)


def safe_run_simulation(rtl_path: Path, tb_path: Path, workdir: Path) -> Dict:
    """Compile and simulate safely with strict timeouts."""
    sim_out = workdir / "sim.out"
    for old_vcd in workdir.glob("*.vcd"):
        old_vcd.unlink(missing_ok=True)

    try:    
        tb_text = tb_path.read_text(encoding="utf-8", errors="ignore")
        sources = [str(rtl_path), str(tb_path)]
        if "$dumpfile" not in tb_text:
            probe_path = workdir / "_vcd_probe.v"
            probe_path.write_text(
                'module __rtl_guardian_vcd_probe;\n'
                '  initial begin\n'
                '    $dumpfile("wave.vcd");\n'
                '    $dumpvars(0);\n'
                '  end\n'
                'endmodule\n',
                encoding="utf-8",
            )
            sources.append(str(probe_path))

        cmd = ["iverilog", "-o", str(sim_out), *sources]
        if rtl_path.suffix.lower() == ".sv" or tb_path.suffix.lower() == ".sv":
            cmd.insert(1, "-g2012")

        comp = subprocess.run(
            cmd,
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=15,
        )

        
      
        if comp.returncode != 0:
            return {
                "stage": "compile",
                "passed": False,
                "output": (comp.stderr or comp.stdout or "Compilation failed.").strip(),
                "vcd_path": None,
            }

        sim = subprocess.run(
            ["vvp", str(sim_out)],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=10,
        )
        output = (sim.stdout + ("\n" + sim.stderr if sim.stderr else "")).strip()
        upper_out = output.upper()
        has_failure = ("FAIL" in upper_out) or ("ERROR" in upper_out)
        passed = (sim.returncode == 0) and (not has_failure)
        return {
            "stage": "simulate",
            "passed": passed,
            "output": output or "(No simulator console output.)",
            "vcd_path": _find_vcd(workdir),
        }
    except subprocess.TimeoutExpired:
        return {
            "stage": "timeout",
            "passed": False,
            "output": "ERROR: Simulation timed out after 10s (likely an infinite loop or missing $finish).",
            "vcd_path": None,
        }
    except FileNotFoundError:
        return {
            "stage": "environment",
            "passed": False,
            "output": "ERROR: 'iverilog' or 'vvp' not found on this machine.",
            "vcd_path": None,
        }


def parse_vcd(
    vcd_path: Optional[Path], target_signals: Optional[List[str]] = None
) -> Dict[str, List[Tuple[int, str]]]:
    """Memory-safe streaming VCD parser returning {signal_name: [(time, value), ...]}."""
    if not vcd_path or not vcd_path.exists():
        return {}

    symbol_to_name: Dict[str, str] = {}
    seen_names = set()
    traces: Dict[str, List[Tuple[int, str]]] = {}
    in_header = True
    current_time = 0

    with vcd_path.open("r", encoding="utf-8", errors="ignore") as f:
        for line_idx, raw_line in enumerate(f):
            if line_idx >= MAX_VCD_LINES:
                break
            line = raw_line.strip()
            if not line:
                continue

            if in_header:
                if line.startswith("$var"):
                    parts = line.split()
                    if len(parts) >= 5:
                        symbol, name = parts[3], parts[4]
                        if name in seen_names or symbol in symbol_to_name:
                            continue
                        if target_signals is not None and name not in target_signals:
                            continue
                        if target_signals is None and len(traces) >= MAX_VCD_SIGNALS:
                            continue
                        symbol_to_name[symbol] = name
                        seen_names.add(name)
                        traces[name] = []
                elif line.startswith("$enddefinitions"):
                    in_header = False
                continue

            if line.startswith("#"):
                try:
                    current_time = int(line[1:])
                except ValueError:
                    pass
            elif line[0] in ("b", "B"):
                parts = line[1:].split()
                if len(parts) == 2 and parts[1] in symbol_to_name:
                    bits, sym = parts
                    sig_events = traces[symbol_to_name[sym]]
                    if len(sig_events) < MAX_EVENTS_PER_SIGNAL:
                        val = str(int(bits, 2)) if set(bits) <= {"0", "1"} else bits
                        sig_events.append((current_time, val))
            elif line[0] in ("0", "1", "x", "X", "z", "Z"):
                val, sym = line[0], line[1:]
                if sym in symbol_to_name:
                    sig_events = traces[symbol_to_name[sym]]
                    if len(sig_events) < MAX_EVENTS_PER_SIGNAL:
                        sig_events.append((current_time, val))

    return traces


def summarize_vcd(traces: Dict[str, List[Tuple[int, str]]]) -> str:
    if not traces:
        return "No VCD waveform transitions captured."
    lines = []
    for sig, events in traces.items():
        if sig.lower() in ("clk", "clock"):
            continue
        formatted = ", ".join(f"{t}={v}" for t, v in events[:25])
        lines.append(f"- {sig}: {formatted}")
    return "\n".join(lines) if lines else "No non-clock VCD transitions captured."


def call_gemini_resilient(
    client: Optional[genai.Client],
    prompt: str,
    temperature: float = 0.2,
    status_cb: Optional[Callable[[str], None]] = None,
) -> Tuple[Optional[str], str]:
    """Enforce a hard 20s wall-clock cap per model so the UI can never hang."""
    if client is None:
        return None, "GEMINI_API_KEY is not set."
    last_error = "Unknown API error"
    for model in dict.fromkeys(FALLBACK_MODELS):
        _emit(status_cb, f"Calling Gemini model `{model}` (20s max)...")
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(
            client.models.generate_content,
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(temperature=temperature),
        )
        try:
            resp = fut.result(timeout=CALL_TIMEOUT_SEC)
            ex.shutdown(wait=False)
            if resp.text and resp.text.strip():
                _emit(status_cb, f"Response received from `{model}`.")
                return resp.text.strip(), model
            last_error = f"{model}: Empty response"
        except concurrent.futures.TimeoutError:
            ex.shutdown(wait=False, cancel_futures=True)
            last_error = f"{model}: Timed out after {CALL_TIMEOUT_SEC}s"
            _emit(status_cb, last_error)
        except Exception as err:
            ex.shutdown(wait=False)
            last_error = f"{model}: {err}"
            _emit(status_cb, f"API error on `{model}`: {err}")
            err_upper = str(err).upper()
            if any(k in err_upper for k in ("API_KEY", "401", "403", "PERMISSION_DENIED")):
                return None, last_error
            time.sleep(0.5)
    return None, last_error


def extract_verilog_robust(response_text: str) -> str:
    pattern = rf"{FENCE}(?:verilog|systemverilog|v)?\s*(.*?){FENCE}"
    fenced = re.search(pattern, response_text, re.DOTALL | re.IGNORECASE)
    if fenced:
        return fenced.group(1).strip()
    raw = re.search(r"(module\b.*?endmodule)", response_text, re.DOTALL)
    return raw.group(1).strip() if raw else ""


def make_diff(old_code: str, new_code: str, filename: str) -> str:
    return "".join(
        difflib.unified_diff(
            old_code.splitlines(keepends=True),
            new_code.splitlines(keepends=True),
            fromfile=f"{filename} (before)",
            tofile=f"{filename} (after)",
        )
    )


def run_agent(
    rtl_path: Path,
    tb_path: Path,
    mode: str = "auto_fix",
    max_attempts: int = 3,
    save_artifacts_dir: Optional[Path] = None,
    status_cb: Optional[Callable[[str], None]] = None,
) -> Dict:
    """Rugged closed-loop Verilog verification agent running inside an isolated temp sandbox."""
    original_rtl = rtl_path.read_text(encoding="utf-8", errors="ignore") if rtl_path.exists() else ""
    tb_code = tb_path.read_text(encoding="utf-8", errors="ignore") if tb_path.exists() else ""
    tb_hash = sha256_text(tb_code)

    _emit(status_cb, "Running pre-flight checks...")
    issues = preflight_check(original_rtl, tb_code)
    if issues:
        return {
            "passed": False,
            "tier": "Pre-Flight Check Failed",
            "mode": mode,
            "attempts": 0,
            "tb_sha256": tb_hash[:12],
            "model_used": "none",
            "logs": [],
            "diff": "",
            "message": "Pre-flight check caught input issues:\n- " + "\n- ".join(issues),
            "final_rtl": original_rtl,
            "wave_before": {},
            "wave_after": {},
        }

    client = None
    client_err = ""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        client_err = "GEMINI_API_KEY is not set."
    else:
        try:
            client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=API_TIMEOUT_MS),
            )
        except Exception as err:
            client_err = str(err)

    artifacts_dir = save_artifacts_dir or rtl_path.parent
    logs: List[Dict] = []

    with tempfile.TemporaryDirectory(prefix="verilog_sandbox_") as tmp:
        sandbox = Path(tmp)
        s_rtl = sandbox / rtl_path.name
        s_tb = sandbox / tb_path.name
        s_rtl.write_text(original_rtl, encoding="utf-8")
        s_tb.write_text(tb_code, encoding="utf-8")

        _emit(status_cb, "Compiling and running baseline iverilog simulation...")
        sim = safe_run_simulation(s_rtl, s_tb, sandbox)
        _emit(
            status_cb,
            f"Baseline done (stage={sim['stage']}, passed={sim['passed']}, vcd={bool(sim['vcd_path'])}).",
        )
        wave_before = parse_vcd(sim["vcd_path"], KEY_SIGNALS)
        _emit(status_cb, f"Parsed {len(wave_before)} signal(s) from baseline VCD.")
        if sim["vcd_path"]:
            _safe_copy(sim["vcd_path"], artifacts_dir / "wave_before.vcd")

        if sim["passed"]:
            return {
                "passed": True,
                "tier": "Tier 1 - Already Passing",
                "mode": mode,
                "attempts": 0,
                "tb_sha256": tb_hash[:12],
                "model_used": "local-simulator",
                "logs": [{"attempt": 0, "stage": "baseline", "output": sim["output"]}],
                "diff": "",
                "message": "All testbench checks already pass on the baseline design.",
                "final_rtl": original_rtl,
                "wave_before": wave_before,
                "wave_after": wave_before,
            }

        # --- SOCRATIC TUTOR MODE ---
        if mode == "tutor":
            vcd_summary = summarize_vcd(wave_before)
            tutor_prompt = (
                "You are a Socratic Digital Design & Verilog tutor.\n"
                "A student's RTL failed verification against a locked testbench.\n"
                "RULES:\n"
                "1. Do NOT write fixed Verilog code or reveal the exact patched lines.\n"
                "2. Cite the exact failing timestamp(s) and signal values from the simulation log and VCD trace.\n"
                "3. Ask 2-3 targeted guiding questions so the student discovers the bugs themselves.\n\n"
                f"RTL ({rtl_path.name}):\n{FENCE}verilog\n{original_rtl}\n{FENCE}\n\n"
                f"Locked Testbench ({tb_path.name}):\n{FENCE}verilog\n{tb_code}\n{FENCE}\n\n"
                f"Simulation Output:\n{sim['output']}\n\n"
                f"VCD Signal Transitions:\n{vcd_summary}\n"
            )
            text, info = call_gemini_resilient(client, tutor_prompt, temperature=0.3, status_cb=status_cb)
            if not text:
                offline_msg = (
                    f"Tier 3 Offline Tutor Report (AI unavailable: {client_err or info}).\n"
                    f"Simulator Stage: {sim['stage']}\n\nSimulator Output:\n{sim['output']}\n\n"
                    f"Captured VCD Signals:\n{vcd_summary}"
                )
                return {
                    "passed": False,
                    "tier": "Tier 3 - Offline Local Diagnostics",
                    "mode": "tutor",
                    "attempts": 1,
                    "tb_sha256": tb_hash[:12],
                    "model_used": "offline-fallback",
                    "logs": [{"attempt": 1, "stage": sim["stage"], "output": sim["output"]}],
                    "diff": "",
                    "message": offline_msg,
                    "final_rtl": original_rtl,
                    "wave_before": wave_before,
                    "wave_after": {},
                }
            return {
                "passed": False,
                "tier": "Socratic Tutor Guidance",
                "mode": "tutor",
                "attempts": 1,
                "tb_sha256": tb_hash[:12],
                "model_used": info,
                "logs": [{"attempt": 1, "stage": "tutor_hint", "output": sim["output"]}],
                "diff": "",
                "message": text,
                "final_rtl": original_rtl,
                "wave_before": wave_before,
                "wave_after": {},
            }

        # --- AUTO-FIX CLOSED-LOOP MODE ---
        current_rtl = original_rtl
        last_model = "none"
        last_api_err = client_err

        for attempt in range(1, max_attempts + 1):
            _emit(status_cb, f"Auto-Fix Attempt {attempt}/{max_attempts}...")
            vcd_summary = summarize_vcd(parse_vcd(sim["vcd_path"], KEY_SIGNALS))
            fix_prompt = (
                "You are an expert Verilog RTL verification engineer.\n"
                f"Fix all bugs in `{rtl_path.name}` so every check in the locked testbench `{tb_path.name}` passes.\n\n"
                "STRICT GUARDRAILS:\n"
                f"- Modify ONLY `{rtl_path.name}`. Never assume `{tb_path.name}` can change.\n"
                "- Use clean Verilog-2001 compatible with Icarus Verilog (`iverilog`).\n"
                "- First give a crisp 2-3 sentence root-cause analysis citing exact failing timestamps/signals.\n"
                f"- Then output the COMPLETE corrected `{rtl_path.name}` inside a single {FENCE}verilog ... {FENCE} block.\n\n"
                f"Current RTL ({rtl_path.name}):\n{FENCE}verilog\n{current_rtl}\n{FENCE}\n\n"
                f"Locked Testbench ({tb_path.name}):\n{FENCE}verilog\n{tb_code}\n{FENCE}\n\n"
                f"Simulator Output:\n{sim['output']}\n\n"
                f"VCD Transitions:\n{vcd_summary}\n"
            )
            resp_text, info = call_gemini_resilient(client, fix_prompt, temperature=0.2, status_cb=status_cb)
            if not resp_text:
                last_api_err = info
                break

            last_model = info
            candidate_rtl = extract_verilog_robust(resp_text)
            reasoning = resp_text.split(FENCE)[0].strip()

            step_log = {
                "attempt": attempt,
                "model": last_model,
                "reasoning": reasoning,
                "pre_output": sim["output"],
            }

            if not candidate_rtl:
                step_log["status"] = "No Verilog module extracted; retrying."
                logs.append(step_log)
                continue

            s_rtl.write_text(candidate_rtl + "\n", encoding="utf-8")
            assert sha256_text(s_tb.read_text(encoding="utf-8")) == tb_hash, "Guardrail violation: testbench changed!"
            current_rtl = candidate_rtl

            _emit(status_cb, f"Re-simulating patched RTL (Attempt {attempt})...")
            sim = safe_run_simulation(s_rtl, s_tb, sandbox)
            step_log["post_output"] = sim["output"]
            step_log["passed"] = sim["passed"]
            logs.append(step_log)

            if sim["passed"]:
                _emit(status_cb, "All testbench checks passed! Parsing final VCD waveform...")
                wave_after = parse_vcd(sim["vcd_path"], KEY_SIGNALS)
                if sim["vcd_path"]:
                    _safe_copy(sim["vcd_path"], artifacts_dir / "wave_after.vcd")
                fixed_copy = artifacts_dir / f"{rtl_path.stem}_fixed{rtl_path.suffix}"
                fixed_copy.write_text(current_rtl + "\n", encoding="utf-8")
                return {
                    "passed": True,
                    "tier": "Tier 1 - Verified Fix",
                    "mode": "auto_fix",
                    "attempts": attempt,
                    "tb_sha256": tb_hash[:12],
                    "model_used": last_model,
                    "logs": logs,
                    "diff": make_diff(original_rtl, current_rtl, rtl_path.name),
                    "message": f"Verified pass in {attempt} attempt(s). Saved patched file to {fixed_copy.name}.",
                    "final_rtl": current_rtl,
                    "wave_before": wave_before,
                    "wave_after": wave_after,
                }

        # --- TIER 2: STRUCTURED AI DIAGNOSIS ---
        if last_api_err and not logs:
            diag_text, diag_info = None, last_api_err
        else:
            diag_prompt = (
                f"Auto-fix did not pass all checks within {max_attempts} attempts.\n"
                f"Latest simulator output:\n{sim['output']}\n\n"
                "Provide a crisp 3-bullet engineering diagnosis:\n"
                "1. Exact assertion/timestamp still failing.\n"
                "2. Why previous patches did not resolve it.\n"
                "3. Exact next check a human verification engineer should perform."
            )
            diag_text, diag_info = call_gemini_resilient(client, diag_prompt, temperature=0.2, status_cb=status_cb)

        if diag_text:
            return {
                "passed": False,
                "tier": "Tier 2 - Guided Engineering Diagnosis",
                "mode": "auto_fix",
                "attempts": len(logs),
                "tb_sha256": tb_hash[:12],
                "model_used": diag_info,
                "logs": logs,
                "diff": make_diff(original_rtl, current_rtl, rtl_path.name),
                "message": diag_text,
                "final_rtl": current_rtl,
                "wave_before": wave_before,
                "wave_after": {},
            }

        # --- TIER 3: OFFLINE LOCAL DIAGNOSTICS ---
        offline_vcd = summarize_vcd(wave_before)
        return {
            "passed": False,
            "tier": "Tier 3 - Offline Local Diagnostics",
            "mode": "auto_fix",
            "attempts": len(logs),
            "tb_sha256": tb_hash[:12],
            "model_used": "offline-fallback",
            "logs": logs,
            "diff": make_diff(original_rtl, current_rtl, rtl_path.name),
            "message": (
                f"AI service unavailable ({last_api_err or diag_info}). Showing local EDA diagnostics:\n\n"
                f"Stage: {sim['stage']}\n{sim['output']}\n\nVCD Transitions:\n{offline_vcd}"
            ),
            "final_rtl": current_rtl,
            "wave_before": wave_before,
            "wave_after": {},
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Rugged Gemini Verilog Verification Agent")
    parser.add_argument("--rtl", default="motor_monitor.v")
    parser.add_argument("--tb", default="tb_motor_monitor.v")
    parser.add_argument("--mode", choices=["auto_fix", "tutor"], default="auto_fix")
    parser.add_argument("--max-attempts", type=int, default=3)
    args = parser.parse_args()

    res = run_agent(
        rtl_path=Path(args.rtl).resolve(),
        tb_path=Path(args.tb).resolve(),
        mode=args.mode,
        max_attempts=args.max_attempts,
    )

    print(f"\n=== {res['tier']} | MODE: {res['mode'].upper()} | PASSED: {res['passed']} ===")
    print(f"Model: {res['model_used']} | Locked TB SHA-256: {res['tb_sha256']}... | Attempts: {res['attempts']}")

    if res["mode"] == "tutor":
        print("\n--- SOCRATIC TUTOR FEEDBACK ---")
        print(res["message"])
    else:
        for entry in res["logs"]:
            print(f"\n[Attempt {entry['attempt']} - {entry.get('model', '')}]")
            print(entry.get("reasoning", ""))
            print(entry.get("post_output", entry.get("status", "")))
        print("\n--- OUTCOME ---")
        print(res["message"])
        if res["diff"]:
            print("\n--- VERIFIED CODE DIFF ---")
            print(res["diff"])

