import argparse
import difflib
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from google import genai
from google.genai import types

FENCE = chr(96) * 3
FALLBACK_MODELS = [
    os.getenv("GEMINI_MODEL", "gemini-4-hydrogen"),
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
]
KEY_SIGNALS = None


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


def safe_run_simulation(rtl_path: Path, tb_path: Path, workdir: Path) -> Dict:
    """Compile and simulate safely with strict timeouts."""
    sim_out = workdir / "sim.out"
    vcd_path = workdir / "wave.vcd"
    if vcd_path.exists():
        vcd_path.unlink()

    try:
        comp = subprocess.run(
            ["iverilog", "-o", str(sim_out), str(rtl_path), str(tb_path)],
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
        passed = (
            (sim.returncode == 0)
            and ("ALL TESTS PASSED" in sim.stdout)
            and ("FAIL" not in sim.stdout)
        )
        upper_out = output.upper()
        has_failure = ("FAIL" in upper_out) or ("ERROR" in upper_out)
        passed = (sim.returncode == 0) and (not has_failure)

        return {
            "stage": "simulate",
            "output": output,
            "passed": passed,
            "vcd_path": vcd_path if vcd_path.exists() else None,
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
    """Pure-Python VCD parser returning {signal_name: [(time_ns, value), ...]}."""
    if not vcd_path or not vcd_path.exists():
        return {}

    symbol_to_name: Dict[str, str] = {}
    seen_names = set()
    traces: Dict[str, List[Tuple[int, str]]] = {}
    in_header = True
    current_time = 0

    for raw_line in vcd_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if in_header:
            if line.startswith("$var"):
                parts = line.split()
                if len(parts) >= 5:
                    symbol, name = parts[3], parts[4]
                    if name not in seen_names and symbol not in symbol_to_name:
                        if target_signals is None or name in target_signals:
                            symbol_to_name[symbol] = name
                            seen_names.add(name)
                            traces[name] = []
            elif line.startswith("$enddefinitions"):
                in_header = False
            continue

        if line.startswith("#"):
            current_time = int(line[1:])
        elif line[0] in ("b", "B"):
            parts = line[1:].split()
            if len(parts) == 2 and parts[1] in symbol_to_name:
                bits, sym = parts
                val = str(int(bits, 2)) if set(bits) <= {"0", "1"} else bits
                traces[symbol_to_name[sym]].append((current_time, val))
        elif line[0] in ("0", "1", "x", "X", "z", "Z"):
            val, sym = line[0], line[1:]
            if sym in symbol_to_name:
                traces[symbol_to_name[sym]].append((current_time, val))

    return traces


def summarize_vcd(traces: Dict[str, List[Tuple[int, str]]]) -> str:
    if not traces:
        return "No VCD waveform transitions captured."
    lines = []
    for sig, events in traces.items():
        if sig == "clk":
            continue
        formatted = ", ".join(f"{t}ns={v}" for t, v in events[:25])
        lines.append(f"- {sig}: {formatted}")
    return "\n".join(lines)


def call_gemini_resilient(
    client: Optional[genai.Client], prompt: str, temperature: float = 0.2
) -> Tuple[Optional[str], str]:
    """Retry automatically across primary + fallback Gemini models."""
    if client is None:
        return None, "GEMINI_API_KEY is not set in this terminal."
    last_error = "Unknown API error"
    seen = set()
    for model in FALLBACK_MODELS:
        if model in seen:
            continue
        seen.add(model)
        for attempt in range(2):
            try:
                resp = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=temperature),
                )
                if resp.text and resp.text.strip():
                    return resp.text.strip(), model
            except Exception as err:
                last_error = f"{model}: {err}"
                time.sleep(2 * (attempt + 1))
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
) -> Dict:
    """Rugged closed-loop Verilog verification agent running inside an isolated temp sandbox."""
    original_rtl = rtl_path.read_text(encoding="utf-8", errors="ignore") if rtl_path.exists() else ""
    tb_code = tb_path.read_text(encoding="utf-8", errors="ignore") if tb_path.exists() else ""
    tb_hash = sha256_text(tb_code)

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
    try:
        client = genai.Client()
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

        # Baseline simulation
        sim = safe_run_simulation(s_rtl, s_tb, sandbox)
        wave_before = parse_vcd(sim["vcd_path"], KEY_SIGNALS)
        if sim["vcd_path"]:
            shutil.copyfile(sim["vcd_path"], artifacts_dir / "wave_before.vcd")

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
                "message": "All testbench assertions already pass on the baseline design.",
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
            text, info = call_gemini_resilient(client, tutor_prompt, temperature=0.3)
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
            vcd_summary = summarize_vcd(parse_vcd(sim["vcd_path"], KEY_SIGNALS))
            fix_prompt = (
                "You are an expert Verilog RTL verification engineer.\n"
                f"Fix all bugs in `{rtl_path.name}` so every assertion in the locked testbench `{tb_path.name}` passes.\n\n"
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
            resp_text, info = call_gemini_resilient(client, fix_prompt, temperature=0.2)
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

            sim = safe_run_simulation(s_rtl, s_tb, sandbox)
            step_log["post_output"] = sim["output"]
            step_log["passed"] = sim["passed"]
            logs.append(step_log)

            if sim["passed"]:
                wave_after = parse_vcd(sim["vcd_path"], KEY_SIGNALS)
                if sim["vcd_path"]:
                    shutil.copyfile(sim["vcd_path"], artifacts_dir / "wave_after.vcd")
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
        diag_prompt = (
            f"Auto-fix did not pass all assertions within {max_attempts} attempts.\n"
            f"Latest simulator output:\n{sim['output']}\n\n"
            "Provide a crisp 3-bullet engineering diagnosis:\n"
            "1. Exact assertion/timestamp still failing.\n"
            "2. Why previous patches did not resolve it.\n"
            "3. Exact next check a human verification engineer should perform."
        )
        diag_text, diag_info = call_gemini_resilient(client, diag_prompt, temperature=0.2)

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
