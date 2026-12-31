from __future__ import annotations
"""RTL Guardian Streamlit interface. Run with: streamlit run app.py"""

import os
import re
import tempfile
from pathlib import Path

import matplotlib.pyplot as plt
import streamlit as st

from agent import DEFAULT_MODELS, run_agent


st.set_page_config(
    page_title="RTL Guardian | Verilog AI Verification Agent",
    page_icon="⚡",
    layout="wide",
)

MODE_OPTIONS = [
    "Auto-Fix RTL (Locked TB)",
    "Audit & Fix Testbench (Step 1)",
    "Socratic Tutor (Lab Mentor)",
]


def safe_filename(name: str, fallback: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]", "_", Path(str(name or fallback)).name)
    return clean if clean not in {"", ".", ".."} else fallback


def escape_markdown_dollars(text: str) -> str:
    return (text or "").replace("$", r"\$")


def sync_api_key(sidebar_key: str) -> None:
    if sidebar_key.strip():
        os.environ["GEMINI_API_KEY"] = sidebar_key.strip()
    elif not os.getenv("GEMINI_API_KEY"):
        try:
            value = st.secrets.get("GEMINI_API_KEY", "")
            if value:
                os.environ["GEMINI_API_KEY"] = str(value).strip()
        except Exception:
            pass


def extract_top_module(code: str, fallback: str) -> str:
    match = re.search(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)", code)
    return match.group(1) if match else fallback


def plot_waveform(traces: dict, title: str):
    if not traces:
        return None
    signals = [s for s in traces if s.lower() not in {"clk", "clock"}][:6]
    if not signals:
        signals = list(traces)[:6]
    if not any(traces.get(s) for s in signals):
        return None

    fig, axes = plt.subplots(
        len(signals), 1, figsize=(8, max(2, 1.5 * len(signals))),
        sharex=True, squeeze=False,
    )
    axes = axes[:, 0]
    fig.suptitle(title, fontsize=11, fontweight="bold")
    end_time = max(t for sig in signals for t, _ in traces.get(sig, []))
    end_time += max(1, end_time // 20)
    levels = {"0": 0, "1": 1, "x": 2, "z": 3}

    for ax, signal in zip(axes, signals):
        events = traces.get(signal, [])
        times = [t for t, _ in events]
        raw_vals = [str(v).lower() for _, v in events]
        is_single_bit = all(v in levels for v in raw_vals)

        if is_single_bit:
            values = [levels[v] for v in raw_vals]
            ax.set_yticks([0, 1, 2, 3], ["0", "1", "x", "z"])
        else:
            values = []
            for v in raw_vals:
                try:
                    values.append(float(int(v)))
                except ValueError:
                    values.append(float("nan"))

        if times:
            times.append(end_time)
            values.append(values[-1])
            ax.step(times, values, where="post", linewidth=1.7)
        ax.set_ylabel(signal, rotation=0, labelpad=38, va="center", fontsize=8)
        ax.grid(True, linestyle=":", alpha=0.35)
    axes[-1].set_xlabel("VCD time units (see testbench `timescale`)")
    fig.tight_layout()
    return fig


def make_vivado_tcl(rtl_filename: str, top_module: str, part: str) -> str:
    rtl_filename = safe_filename(rtl_filename, "design_fixed.v")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", top_module):
        raise ValueError("Invalid top module name.")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", part):
        raise ValueError("Invalid FPGA part identifier.")
    return (
        "# RTL Guardian - Vivado build script\n"
        f"read_verilog ./{rtl_filename}\n"
        f"synth_design -top {top_module} -part {part}\n"
        "opt_design\nplace_design\nroute_design\n"
        f"report_timing_summary -file {top_module}_timing.rpt\n"
        f"report_utilization -file {top_module}_utilization.rpt\n"
        f"write_bitstream -force {top_module}.bit\nexit\n"
    )


DEFAULTS = {
    "rtl_name": "design.v",
    "rtl_code": "",
    "tb_name": "tb_design.v",
    "tb_code": "",
    "last_rtl_file": None,
    "last_tb_file": None,
    "result": None,
    "approved": False,
    "uploader_nonce": 0,
    "tb_locked_banner": False,
}
for key, value in DEFAULTS.items():
    if key not in st.session_state:
        st.session_state[key] = value
if "mode_radio" not in st.session_state:
    st.session_state.mode_radio = MODE_OPTIONS[0]

# Apply human-approved testbench BEFORE any keyed widgets are created
if st.session_state.get("pending_tb_code") is not None:
    st.session_state.tb_code = st.session_state.pop("pending_tb_code")
    st.session_state.mode_radio = MODE_OPTIONS[0]
    st.session_state.tb_locked_banner = True
    st.session_state.result = None


with st.sidebar:
    st.header("Agent controls")
    mode_label = st.radio(
        "Verification mode",
        MODE_OPTIONS,
        key="mode_radio",
    )
    if mode_label.startswith("Auto-Fix"):
        mode = "auto_fix"
    elif mode_label.startswith("Audit"):
        mode = "tb_audit"
    else:
        mode = "tutor"

    max_attempts = st.slider(
        "Maximum repair attempts", 1, 5, 3, disabled=(mode != "auto_fix")
    )

    model_option = st.selectbox(
        "Gemini model",
        ["Auto (fallback chain)", *DEFAULT_MODELS],
        index=0,
        help="Automatically switches to the next Gemini model if one hits quota or is unavailable.",
    )
    selected_model = "auto" if model_option.startswith("Auto") else model_option

    st.divider()
    api_key_input = st.text_input(
        "Gemini API key (optional if in Secrets)",
        type="password",
        placeholder="Paste key for this session",
    )
    sync_api_key(api_key_input)
    st.caption(
        "Gemini: Connected" if os.getenv("GEMINI_API_KEY")
        else "Gemini: not configured — local simulation diagnostics remain available"
    )
    st.divider()
    fpga_part = st.text_input("Vivado FPGA part", value="xc7z020clg400-1")
    st.caption(
        "Workflow: Use **Audit & Fix Testbench** first if your testbench has bugs, "
        "click **Apply & Lock**, then run **Auto-Fix RTL**."
    )


st.title("⚡ RTL Guardian")
st.caption(
    "AI-assisted Verilog debugging with Icarus Verilog simulation, "
    "human-approved testbench auditing, SHA-256 testbench lock, and waveform inspection."
)

left, right = st.columns([1.0, 1.35], gap="large")

with left:
    st.subheader("1. RTL and reference testbench")
    if st.session_state.get("tb_locked_banner"):
        st.success(
            "Clean testbench applied & locked! Click **Verify & run agent** to repair the RTL."
        )

    clear_col, run_col = st.columns(2)
    with clear_col:
        clear_clicked = st.button("Clear workspace", use_container_width=True)
    with run_col:
        run_label = (
            "Audit & fix testbench" if mode == "tb_audit" else "Verify & run agent"
        )
        run_clicked = st.button(
            run_label, type="primary", use_container_width=True
        )

    if clear_clicked:
        next_nonce = st.session_state.get("uploader_nonce", 0) + 1
        for key, value in DEFAULTS.items():
            st.session_state[key] = value
        st.session_state.uploader_nonce = next_nonce
        st.rerun()

    rtl_upload = st.file_uploader(
        "Upload RTL (.v / .sv)",
        type=["v", "sv"],
        key=f"rtl_upload_{st.session_state.uploader_nonce}",
    )
    if rtl_upload and rtl_upload.file_id != st.session_state.last_rtl_file:
        st.session_state.last_rtl_file = rtl_upload.file_id
        st.session_state.rtl_name = safe_filename(rtl_upload.name, "design.v")
        st.session_state.rtl_code = rtl_upload.getvalue().decode("utf-8", errors="replace")

    tb_upload = st.file_uploader(
        "Upload reference testbench (.v / .sv)",
        type=["v", "sv"],
        key=f"tb_upload_{st.session_state.uploader_nonce}",
    )
    if tb_upload and tb_upload.file_id != st.session_state.last_tb_file:
        st.session_state.last_tb_file = tb_upload.file_id
        st.session_state.tb_name = safe_filename(tb_upload.name, "tb_design.v")
        st.session_state.tb_code = tb_upload.getvalue().decode("utf-8", errors="replace")

    rtl_tab, tb_tab = st.tabs(
        [f"RTL: {st.session_state.rtl_name}", f"Reference TB: {st.session_state.tb_name}"]
    )
    with rtl_tab:
        st.text_area(
            "RTL source code",
            height=330,
            key="rtl_code",
            placeholder="Paste or upload your Verilog module...",
            label_visibility="collapsed",
        )
    with tb_tab:
        st.text_area(
            "Reference testbench code",
            height=330,
            key="tb_code",
            placeholder="Paste or upload your testbench...",
            label_visibility="collapsed",
        )
        st.caption(
            "During Auto-Fix RTL, the reference testbench is SHA-256 locked and never modified."
        )


if run_clicked:
    rtl_code, tb_code = st.session_state.rtl_code, st.session_state.tb_code
    if not rtl_code.strip() or not tb_code.strip():
        st.error("Provide both RTL and a reference testbench before running.")
    else:
        st.session_state.approved = False
        st.session_state.tb_locked_banner = False
        rtl_name = safe_filename(st.session_state.rtl_name, "design.v")
        tb_name = safe_filename(st.session_state.tb_name, "tb_design.v")
        with st.status("Running RTL Guardian...", expanded=True) as status:
            try:
                with tempfile.TemporaryDirectory(prefix="rtl_guardian_ui_") as folder:
                    workdir = Path(folder)
                    rtl_file, tb_file = workdir / rtl_name, workdir / tb_name
                    rtl_file.write_text(rtl_code, encoding="utf-8")
                    tb_file.write_text(tb_code, encoding="utf-8")
                    result = run_agent(
                        rtl_path=rtl_file,
                        tb_path=tb_file,
                        mode=mode,
                        max_attempts=max_attempts,
                        save_artifacts_dir=workdir,
                        status_cb=status.write,
                        selected_model=selected_model,
                    )
                    artifacts = {}
                    for name in ("wave_before.vcd", "wave_after.vcd"):
                        artifact_path = workdir / name
                        if artifact_path.is_file():
                            artifacts[name] = artifact_path.read_bytes()
                    result["artifact_data"] = artifacts
                    result["source_rtl_name"] = rtl_name
                    result["source_tb_name"] = tb_name
                    st.session_state.result = result
                ok = result["passed"] or (
                    result.get("mode") == "tb_audit" and result.get("tb_compile_ok")
                )
                status.update(
                    label=f"Finished: {result['tier']}",
                    state="complete" if ok else "error",
                    expanded=not ok,
                )
            except Exception as exc:
                status.update(label="Pipeline error", state="error", expanded=True)
                st.exception(exc)


with right:
    st.subheader("2. Verification result")
    result = st.session_state.result
    if result is None:
        st.info("Add RTL and a reference testbench, then run the agent.")
    elif result.get("mode") == "tb_audit":
        m1, m2, m3 = st.columns(3)
        m1.metric("TB check", result.get("final_status", "TB READY"))
        m2.metric("AI model", result.get("model_used", "none"))
        m3.metric("Issues found", str(len(result.get("tb_warnings", []))))

        if result.get("tb_compile_ok"):
            st.success(result["tier"])
        else:
            st.error(result["tier"])

        if result.get("tb_warnings"):
            st.warning(
                "Static testbench warnings:\n- "
                + "\n- ".join(escape_markdown_dollars(w) for w in result["tb_warnings"])
            )

        proposed_tb = result.get("proposed_tb", "")
        if proposed_tb:
            btn_col, dl_col = st.columns(2)
            with btn_col:
                if st.button(
                    "Apply & Lock as Reference TB",
                    type="primary",
                    use_container_width=True,
                ):
                    st.session_state.pending_tb_code = proposed_tb
                    st.rerun()
            with dl_col:
                tb_fixed_name = f"{Path(result.get('source_tb_name', 'tb_design.v')).stem}_clean.v"
                st.download_button(
                    "Download clean testbench",
                    data=proposed_tb,
                    file_name=tb_fixed_name,
                    mime="text/plain",
                    use_container_width=True,
                )

        st.markdown("### Audit report")
        st.markdown(escape_markdown_dollars(result.get("message", "")))

        tb_code_tab, tb_diff_tab, tb_comp_tab = st.tabs(
            ["Proposed testbench", "Testbench diff", "Compile check"]
        )
        with tb_code_tab:
            if proposed_tb:
                st.code(proposed_tb, language="verilog")
            else:
                st.info("No repaired testbench code was returned.")
        with tb_diff_tab:
            if result.get("diff"):
                st.code(result["diff"], language="diff")
            else:
                st.info("No testbench diff available.")
        with tb_comp_tab:
            st.code(result.get("tb_compile_output", ""), language="text")
            if result.get("proposed_tb_warnings"):
                st.warning(
                    "Remaining warnings on proposed TB:\n- "
                    + "\n- ".join(escape_markdown_dollars(w) for w in result["proposed_tb_warnings"])
                )
    else:
        m1, m2, m3 = st.columns(3)
        m1.metric("Result", "PASS" if result["passed"] else result.get("final_status", "NOT VERIFIED"))
        m2.metric("AI model", result.get("model_used", "none"))
        m3.metric("Repair attempts", str(result.get("attempts", 0)))

        if result["passed"]:
            st.success(result["tier"])
        else:
            st.warning(f"{result['tier']} — no verified repair was established.")

        st.caption(f"Reference testbench SHA-256: `{result.get('tb_sha256', '')}`")
        st.markdown("### Agent report")
        st.markdown(escape_markdown_dollars(result.get("message", "")))

        if result.get("mode") == "tutor":
            fig = plot_waveform(result.get("wave_before", {}), "Baseline waveform")
            if fig:
                st.pyplot(fig)
                plt.close(fig)
        else:
            wave_tab, logs_tab, diff_tab, export_tab = st.tabs(
                ["Waveforms", "Simulation logs", "RTL diff", "Approve & export"]
            )
            with wave_tab:
                col_a, col_b = st.columns(2)
                with col_a:
                    fig = plot_waveform(result.get("wave_before", {}), "Before repair")
                    if fig:
                        st.pyplot(fig)
                        plt.close(fig)
                    else:
                        st.info("No baseline waveform captured.")
                with col_b:
                    fig = plot_waveform(result.get("wave_after", {}), "After repair")
                    if fig:
                        st.pyplot(fig)
                        plt.close(fig)
                    else:
                        st.info("No final waveform captured.")
                for name, data in result.get("artifact_data", {}).items():
                    st.download_button(
                        f"Download {name}", data=data,
                        file_name=name, mime="text/plain",
                    )

            with logs_tab:
                for entry in result.get("logs", []):
                    heading = (
                        f"Attempt {entry.get('attempt', '?')} — "
                        f"{entry.get('model', entry.get('stage', 'local'))}"
                    )
                    with st.expander(heading, expanded=True):
                        if entry.get("reasoning"):
                            st.markdown(escape_markdown_dollars(entry["reasoning"]))
                        if entry.get("verification_status"):
                            st.write(f"Verification: **{entry['verification_status']}**")
                        output = entry.get("post_output") or entry.get("output") or entry.get("status")
                        if output:
                            st.code(output, language="text")

            with diff_tab:
                if result.get("diff"):
                    st.code(result["diff"], language="diff")
                else:
                    st.info("No RTL changes generated.")

            with export_tab:
                if not result["passed"]:
                    st.warning(
                        "Export is locked because the candidate has not passed "
                        "the reference testbench's explicit PASS marker."
                    )
                else:
                    if st.button("Approve patch (human review)", type="primary"):
                        st.session_state.approved = True
                    if st.session_state.approved:
                        st.success("Patch approved for download.")

                    rtl_name = result.get("source_rtl_name", "design.v")
                    fixed_name = f"{Path(rtl_name).stem}_fixed.v"
                    top = extract_top_module(result["final_rtl"], "design_top")
                    try:
                        tcl = make_vivado_tcl(fixed_name, top, fpga_part)
                    except ValueError as exc:
                        st.error(str(exc))
                        tcl = ""

                    st.download_button(
                        "Download verified RTL",
                        data=result["final_rtl"],
                        file_name=fixed_name,
                        mime="text/plain",
                        disabled=not st.session_state.approved,
                    )
                    if tcl:
                        st.download_button(
                            "Download Vivado build.tcl",
                            data=tcl,
                            file_name="build.tcl",
                            mime="text/plain",
                            disabled=not st.session_state.approved,
                        )
                    report = (
                        "RTL Guardian verification report\n"
                        f"Tier: {result['tier']}\n"
                        f"Passed: {result['passed']}\n"
                        f"Baseline status: {result.get('baseline_status')}\n"
                        f"Final status: {result.get('final_status')}\n"
                        f"Reference TB SHA-256: {result.get('tb_sha256')}\n"
                        f"Model: {result.get('model_used')}\n"
                        f"Attempts: {result.get('attempts')}\n\n"
                        f"{result.get('message')}\n"
                    )
                    st.download_button(
                        "Download verification report",
                        data=report,
                        file_name="rtl_guardian_report.txt",
                        mime="text/plain",
                        disabled=not st.session_state.approved,
                    )
