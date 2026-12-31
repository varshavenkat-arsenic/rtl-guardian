import os
import re
import tempfile
from pathlib import Path

import matplotlib.pyplot as plt
import streamlit as st

from agent import run_agent

st.set_page_config(
    page_title="RTL Guardian | Verilog AI Verification Agent",
    page_icon="⚡",
    layout="wide",
)


def sync_api_key(sidebar_key: str) -> None:
    if sidebar_key.strip():
        os.environ["GEMINI_API_KEY"] = sidebar_key.strip()
        return
    if not os.getenv("GEMINI_API_KEY"):
        try:
            if "GEMINI_API_KEY" in st.secrets:
                os.environ["GEMINI_API_KEY"] = st.secrets["GEMINI_API_KEY"]
        except Exception:
            pass


def _to_float(val: str) -> float:
    try:
        return float(int(val))
    except ValueError:
        return 0.0


def extract_top_module(rtl_code: str, fallback_stem: str) -> str:
    match = re.search(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)", rtl_code)
    return match.group(1) if match else fallback_stem


def plot_waveform(traces: dict, title: str, accent_color: str):
    if not traces:
        return None

    signals = [s for s in traces.keys() if s.lower() not in ("clk", "clock")][:6]
    if not signals:
        signals = list(traces.keys())[:6]
    if not signals:
        return None

    all_times = [t for s in signals for t, _ in traces.get(s, [])]
    if not all_times:
        return None
    max_t = max(all_times) + (10000 if max(all_times) >= 5000 else 10)
    scale = 1000.0 if max_t >= 5000 else 1.0
    unit = "ns" if scale == 1000.0 else "ticks"

    fig, axes = plt.subplots(len(signals), 1, figsize=(7, 1.45 * len(signals)), sharex=True)
    if len(signals) == 1:
        axes = [axes]

    fig.patch.set_facecolor("#0e1117")
    fig.suptitle(title, color="#f0f2f6", fontsize=11, fontweight="bold", y=0.99)

    for ax, sig in zip(axes, signals):
        ax.set_facecolor("#161b22")
        events = traces.get(sig, [])
        times = [t / scale for t, _ in events]
        vals = [_to_float(v) for _, v in events]
        if times:
            times.append(max_t / scale)
            vals.append(vals[-1])
        ax.step(times, vals, where="post", color=accent_color, linewidth=2.0)

        ax.set_ylabel(sig, color="#c9d1d9", fontsize=8, rotation=0, labelpad=45, va="center")
        ax.tick_params(colors="#8b949e", labelsize=7)
        ax.grid(True, linestyle=":", alpha=0.25, color="#8b949e")
        for spine in ax.spines.values():
            spine.set_color("#30363d")

    axes[-1].set_xlabel(f"Simulation Time ({unit})", color="#c9d1d9", fontsize=8)
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    return fig


def make_vivado_tcl(rtl_filename: str, top_module: str) -> str:
    return (
        "# Auto-generated Vivado Synthesis & Bitstream Script\n"
        f"read_verilog ./{rtl_filename}\n"
        f"synth_design -top {top_module} -part xc7z020clg400-1\n"
        "opt_design\n"
        "place_design\n"
        "route_design\n"
        f"report_timing_summary -file {top_module}_timing.rpt\n"
        f"report_utilization -file {top_module}_utilization.rpt\n"
        f"write_bitstream -force {top_module}.bit\n"
        "exit\n"
    )


# --- SESSION STATE (Starts Clean) ---
defaults = {
    "rtl_name": "design.v",
    "rtl_code": "",
    "tb_name": "tb_design.v",
    "tb_code": "",
    "last_rtl_file": None,
    "last_tb_file": None,
    "result": None,
    "approved": False,
}
for k, v in defaults.items():
    if k not in st.session_state:
        st.session_state[k] = v

# --- SIDEBAR CONTROLS ---
with st.sidebar:
    st.header("Agent Controls")
    mode_label = st.radio(
        "Verification Mode",
        ["Auto-Fix (Closed-Loop)", "Socratic Tutor (Lab Mentor)"],
        index=0,
    )
    mode = "auto_fix" if mode_label.startswith("Auto-Fix") else "tutor"
    max_attempts = st.slider("Max Repair Attempts", min_value=1, max_value=5, value=3)

    st.divider()
    api_input = st.text_input(
        "Gemini API Key (optional if set in Secrets)",
        type="password",
        placeholder="Paste key only if needed",
    )
    sync_api_key(api_input)
    if os.getenv("GEMINI_API_KEY"):
        st.caption("API Key Status: Connected")
    else:
        st.caption("API Key Status: Not set (Tier 3 Offline Mode active)")

    st.divider()
    st.caption("Tip: Make sure your testbench prints `FAIL` or `ERROR` on mismatches and calls `$dumpfile(\"wave.vcd\")` for waveforms.")

# --- HEADER ---
st.title("⚡ RTL Guardian — Verilog AI Verification Agent")
st.caption("Upload or paste any Verilog RTL + locked testbench for closed-loop Gemini debugging & Icarus Verilog verification.")

left_col, right_col = st.columns([1.0, 1.35], gap="large")

with left_col:
    st.subheader("1. Hardware Design & Locked Testbench")

    b1, b2 = st.columns(2)
    with b1:
        if st.button("Clear Workspace", use_container_width=True):
            st.session_state.rtl_name = "design.v"
            st.session_state.rtl_code = ""
            st.session_state.tb_name = "tb_design.v"
            st.session_state.tb_code = ""
            st.session_state.result = None
            st.session_state.approved = False
            st.rerun()
    with b2:
        run_clicked = st.button("Verify & Run Agent", type="primary", use_container_width=True)

    up_rtl = st.file_uploader("Upload RTL (.v / .sv)", type=["v", "sv"])
    if up_rtl is not None and up_rtl.file_id != st.session_state.last_rtl_file:
        st.session_state.last_rtl_file = up_rtl.file_id
        st.session_state.rtl_name = up_rtl.name
        st.session_state.rtl_code = up_rtl.getvalue().decode("utf-8", errors="ignore")

    up_tb = st.file_uploader("Upload Locked Testbench (_tb.v)", type=["v", "sv"])
    if up_tb is not None and up_tb.file_id != st.session_state.last_tb_file:
        st.session_state.last_tb_file = up_tb.file_id
        st.session_state.tb_name = up_tb.name
        st.session_state.tb_code = up_tb.getvalue().decode("utf-8", errors="ignore")

    t_rtl, t_tb = st.tabs([f"RTL: {st.session_state.rtl_name}", f"Locked TB: {st.session_state.tb_name}"])
    with t_rtl:
        st.session_state.rtl_code = st.text_area(
            "RTL Source",
            value=st.session_state.rtl_code,
            height=340,
            placeholder="Upload a .v file above or paste your Verilog module here...",
            label_visibility="collapsed",
        )
    with t_tb:
        st.session_state.tb_code = st.text_area(
            "Testbench Source",
            value=st.session_state.tb_code,
            height=340,
            placeholder="Upload a testbench file above or paste your Verilog testbench here...",
            label_visibility="collapsed",
        )
if run_clicked:
    if not st.session_state.rtl_code.strip() or not st.session_state.tb_code.strip():
        st.error("Please upload or paste both your RTL design and your testbench before running.")
    else:
        st.session_state.approved = False
        with st.status("Running verification pipeline...", expanded=True) as status_box:
            try:
                with tempfile.TemporaryDirectory(prefix="st_rtl_") as tmpdir:
                    tmp_path = Path(tmpdir)
                    rtl_file = tmp_path / st.session_state.rtl_name
                    tb_file = tmp_path / st.session_state.tb_name
                    rtl_file.write_text(st.session_state.rtl_code, encoding="utf-8")
                    tb_file.write_text(st.session_state.tb_code, encoding="utf-8")

                    res = run_agent(
                        rtl_path=rtl_file,
                        tb_path=tb_file,
                        mode=mode,
                        max_attempts=max_attempts,
                        save_artifacts_dir=tmp_path,
                        status_cb=lambda msg: status_box.write(msg),
                    )
                    st.session_state.result = res
                status_box.update(
                    label=f"Finished: {res['tier']}",
                    state="complete" if res["passed"] else "error",
                    expanded=not res["passed"],
                )
            except Exception as exc:
                status_box.update(label="Pipeline error", state="error", expanded=True)
                st.exception(exc)



with right_col:
    st.subheader("2. Live Agent Execution & Verification Proof")
    res = st.session_state.result

    if res is None:
        st.info("Upload or paste your Verilog RTL and testbench on the left, then click **Verify & Run Agent**.")
    else:
        m1, m2, m3 = st.columns(3)
        m1.metric("Outcome", "PASSED" if res["passed"] else res["mode"].upper())
        m2.metric("Model / Fallback", res["model_used"])
        m3.metric("Attempts", str(res["attempts"]))

        if res["passed"]:
            st.success(f"**{res['tier']}** | Testbench Locked (SHA-256: `{res['tb_sha256']}...`)")
        elif res["mode"] == "tutor":
            st.warning(f"**{res['tier']}** | Testbench Locked (SHA-256: `{res['tb_sha256']}...`)")
        else:
            st.error(f"**{res['tier']}** | Testbench Locked (SHA-256: `{res['tb_sha256']}...`)")

        if res["mode"] == "tutor":
            st.markdown("### Socratic Tutor Feedback (No Code Spoiled)")
            st.markdown(res["message"])
            if res.get("wave_before"):
                fig_b = plot_waveform(res["wave_before"], "Broken Baseline Waveform (wave.vcd)", "#ef4444")
                if fig_b:
                    st.pyplot(fig_b)
                    plt.close(fig_b)
        else:
            tab_wave, tab_logs, tab_diff, tab_export = st.tabs(
                ["Before / After Waveforms", "Agent Thought & Sim Logs", "Verified Diff", "Approve & Export"]
            )

            with tab_wave:
                w1, w2 = st.columns(2)
                with w1:
                    fig_b = plot_waveform(res.get("wave_before", {}), "BEFORE (Buggy Hardware)", "#ef4444")
                    if fig_b:
                        st.pyplot(fig_b)
                        plt.close(fig_b)
                    else:
                        st.caption("No baseline VCD waveform captured.")
                with w2:
                    fig_a = plot_waveform(res.get("wave_after", {}), "AFTER (Verified Fix)", "#22c55e")
                    if fig_a:
                        st.pyplot(fig_a)
                        plt.close(fig_a)
                    else:
                        st.caption("Fix did not pass yet — check the Logs tab.")

            with tab_logs:
                if res.get("logs"):
                    for entry in res["logs"]:
                        with st.expander(f"Attempt {entry.get('attempt', '?')} — {entry.get('model', res['model_used'])}", expanded=True):
                            if entry.get("reasoning"):
                                st.markdown(entry["reasoning"])
                            sim_out = entry.get("post_output") or entry.get("output") or entry.get("status", "")
                            if sim_out:
                                st.code(sim_out, language="text")
                st.markdown("### Summary / Diagnosis")
                st.markdown(res["message"])

            with tab_diff:
                if res.get("diff"):
                    st.code(res["diff"], language="diff")
                else:
                    st.info("No code diff generated.")

            with tab_export:
                if res["passed"]:
                    if st.button("Approve Patch (Human-in-the-Loop)", type="primary"):
                        st.session_state.approved = True
                    if st.session_state.approved:
                        st.success("Patch approved! Use the download buttons below to save your verified files.")

                    fixed_name = f"{Path(st.session_state.rtl_name).stem}_fixed.v"
                    top_mod = extract_top_module(res["final_rtl"], Path(st.session_state.rtl_name).stem)
                    c1, c2 = st.columns(2)
                    with c1:
                        st.download_button(
                            "Download Verified RTL (.v)",
                            data=res["final_rtl"],
                            file_name=fixed_name,
                            mime="text/plain",
                            use_container_width=True,
                        )
                    with c2:
                        st.download_button(
                            "Download Vivado build.tcl",
                            data=make_vivado_tcl(fixed_name, top_mod),
                            file_name="build.tcl",
                            mime="text/plain",
                            use_container_width=True,
                        )
                else:
                    st.warning("Patch export unlocks only after all locked testbench assertions pass.")
