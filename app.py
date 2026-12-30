import json
import os
import tempfile
from pathlib import Path

import matplotlib.pyplot as plt
import streamlit as st

from agent import run_agent

st.set_page_config(
    page_title="RTL Guardian | Rugged Verilog AI Agent",
    page_icon="⚡",
    layout="wide",
)

BACKUP_FILE = Path("demo_backup.json")

DEFAULT_RTL = """module motor_monitor #(
    parameter [7:0] CURR_LIMIT = 8'd180,
    parameter [7:0] TEMP_LIMIT = 8'd95
)(
    input  wire       clk,
    input  wire       rst_n,
    input  wire       clear_fault,
    input  wire [7:0] current_adc,
    input  wire [7:0] temp_adc,
    output reg        motor_enable,
    output reg        fault_trip,
    output reg  [1:0] fault_code
);
    localparam NORMAL        = 1'b0;
    localparam FAULT_LATCHED = 1'b1;
    reg state;

    // INTENTIONAL BUG 1: Strict '>' misses exact threshold limits (180 and 95)
    wire over_curr = (current_adc > CURR_LIMIT);
    wire over_temp = (temp_adc > TEMP_LIMIT);
    wire any_fault = over_curr | over_temp;

    always @(posedge clk) begin
        if (!rst_n) begin
            state        <= NORMAL;
            motor_enable <= 1'b1;
            fault_trip   <= 1'b0;
            fault_code   <= 2'b00;
        end else begin
            case (state)
                NORMAL: begin
                    if (any_fault) begin
                        state        <= FAULT_LATCHED;
                        motor_enable <= 1'b0;
                        fault_trip   <= 1'b1;
                        fault_code   <= {over_temp, over_curr};
                    end else begin
                        motor_enable <= 1'b1;
                        fault_trip   <= 1'b0;
                        fault_code   <= 2'b00;
                    end
                end
                FAULT_LATCHED: begin
                    // INTENTIONAL BUG 2: Auto-restarts without operator clear_fault
                    if (!any_fault) begin
                        state        <= NORMAL;
                        motor_enable <= 1'b1;
                        fault_trip   <= 1'b0;
                        fault_code   <= 2'b00;
                    end else begin
                        motor_enable <= 1'b0;
                        fault_trip   <= 1'b1;
                        fault_code   <= fault_code | {over_temp, over_curr};
                    end
                end
            endcase
        end
    end
endmodule
"""

DEFAULT_TB = """`timescale 1ns/1ps
module tb_motor_monitor;
    reg clk, rst_n, clear_fault;
    reg [7:0] current_adc, temp_adc;
    wire motor_enable, fault_trip;
    wire [1:0] fault_code;
    integer errors;

    motor_monitor dut (
        .clk(clk), .rst_n(rst_n), .clear_fault(clear_fault),
        .current_adc(current_adc), .temp_adc(temp_adc),
        .motor_enable(motor_enable), .fault_trip(fault_trip), .fault_code(fault_code)
    );

    initial clk = 1'b0;
    always #5 clk = ~clk;

    task check;
        input [255:0] label;
        input exp_en, exp_trip;
        input [1:0] exp_code;
        begin
            #1;
            if (motor_enable !== exp_en || fault_trip !== exp_trip || fault_code !== exp_code) begin
                $display("FAIL @%0t ns [%0s]: got en=%b trip=%b code=%b | expected en=%b trip=%b code=%b",
                         $time, label, motor_enable, fault_trip, fault_code, exp_en, exp_trip, exp_code);
                errors = errors + 1;
            end else begin
                $display("PASS @%0t ns [%0s]: en=%b trip=%b code=%b",
                         $time, label, motor_enable, fault_trip, fault_code);
            end
        end
    endtask

    initial begin
        $dumpfile("wave.vcd");
        $dumpvars(0, tb_motor_monitor);
        errors = 0; rst_n = 0; clear_fault = 0; current_adc = 100; temp_adc = 50;

        repeat (2) @(posedge clk);
        @(negedge clk) rst_n = 1;
        @(posedge clk); check("NORMAL_RUN", 1'b1, 1'b0, 2'b00);

        @(negedge clk) current_adc = 180;
        @(posedge clk); check("EXACT_OC_TRIP", 1'b0, 1'b1, 2'b01);

        @(negedge clk) current_adc = 210;
        @(posedge clk);
        @(negedge clk) current_adc = 90;
        repeat (2) @(posedge clk); check("LATCH_HOLD_NO_CLEAR", 1'b0, 1'b1, 2'b01);

        @(negedge clk) clear_fault = 1;
        @(posedge clk); check("SAFE_MANUAL_CLEAR", 1'b1, 1'b0, 2'b00);
        @(negedge clk) clear_fault = 0;

        @(negedge clk) temp_adc = 95;
        @(posedge clk); check("EXACT_OT_TRIP", 1'b0, 1'b1, 2'b10);

        @(negedge clk) clear_fault = 1;
        @(posedge clk); check("BLOCK_CLEAR_WHILE_HOT", 1'b0, 1'b1, 2'b10);

        #10;
        if (errors == 0) $display("ALL TESTS PASSED");
        else $display("SIMULATION FAILED with %0d error(s)", errors);
        $finish;
    end
endmodule
"""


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


def plot_waveform(traces: dict, title: str, accent_color: str):
    if not traces:
        return None

    preferred = ["current_adc", "temp_adc", "clear_fault", "motor_enable", "fault_trip"]
    signals = [s for s in preferred if s in traces]
    if not signals:
        signals = [s for s in traces.keys() if s != "clk"][:5]
    if not signals:
        return None

    all_times = [t for s in signals for t, _ in traces.get(s, [])]
    if not all_times:
        return None
    max_t = max(all_times) + (10000 if max(all_times) >= 5000 else 10)
    scale = 1000.0 if max_t >= 5000 else 1.0
    unit = "ns" if scale == 1000.0 else "ticks"

    fig, axes = plt.subplots(len(signals), 1, figsize=(7, 1.55 * len(signals)), sharex=True)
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

        if sig == "current_adc":
            ax.axhline(180, color="#f59e0b", linestyle="--", linewidth=1, alpha=0.8)
        elif sig == "temp_adc":
            ax.axhline(95, color="#f59e0b", linestyle="--", linewidth=1, alpha=0.8)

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
        "# Auto-generated Vivado Synthesis & Bitstream Script (PYNQ-Z2 / xc7z020clg400-1)\n"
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


def load_local_or_default(filename: str, fallback: str) -> str:
    p = Path(filename)
    return p.read_text(encoding="utf-8", errors="ignore") if p.exists() else fallback


# --- SESSION STATE ---
if "rtl_name" not in st.session_state:
    st.session_state.rtl_name = "motor_monitor.v"
    st.session_state.rtl_code = load_local_or_default("motor_monitor.v", DEFAULT_RTL)
if "tb_name" not in st.session_state:
    st.session_state.tb_name = "tb_motor_monitor.v"
    st.session_state.tb_code = load_local_or_default("tb_motor_monitor.v", DEFAULT_TB)
if "result" not in st.session_state:
    st.session_state.result = None
if "approved" not in st.session_state:
    st.session_state.approved = False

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
        "Gemini API Key (optional if set in terminal/secrets)",
        type="password",
        placeholder="Paste key only if needed",
    )
    sync_api_key(api_input)
    if os.getenv("GEMINI_API_KEY"):
        st.caption("API Key Status: Connected")
    else:
        st.caption("API Key Status: Not set (Tier 3 Offline Mode active)")

    st.divider()
    use_backup = st.checkbox(
        "Stage Wi-Fi Fallback (Replay last verified run)",
        value=False,
        help="Automatically enabled once you complete one live passing run.",
    )

# --- HEADER ---
st.title("⚡ RTL Guardian — Rugged Verilog Verification Agent")
st.caption("Closed-Loop Gemini Reasoning + Icarus Verilog Simulation + SHA-256 Read-Only Testbench Guardrail")

left_col, right_col = st.columns([1.0, 1.35], gap="large")

with left_col:
    st.subheader("1. Hardware Design & Locked Testbench")

    b1, b2 = st.columns(2)
    with b1:
        if st.button("Load Motor Fault Demo", use_container_width=True):
            st.session_state.rtl_name = "motor_monitor.v"
            st.session_state.rtl_code = load_local_or_default("motor_monitor.v", DEFAULT_RTL)
            st.session_state.tb_name = "tb_motor_monitor.v"
            st.session_state.tb_code = load_local_or_default("tb_motor_monitor.v", DEFAULT_TB)
            st.session_state.result = None
            st.session_state.approved = False
            st.toast("Loaded Induction Motor Fault-Trip Demo")
    with b2:
        run_clicked = st.button("Verify & Run Agent", type="primary", use_container_width=True)

    up_rtl = st.file_uploader("Upload RTL (.v)", type=["v", "sv"])
    if up_rtl is not None:
        st.session_state.rtl_name = up_rtl.name
        st.session_state.rtl_code = up_rtl.getvalue().decode("utf-8", errors="ignore")

    up_tb = st.file_uploader("Upload Locked Testbench (_tb.v)", type=["v", "sv"])
    if up_tb is not None:
        st.session_state.tb_name = up_tb.name
        st.session_state.tb_code = up_tb.getvalue().decode("utf-8", errors="ignore")

    t_rtl, t_tb = st.tabs([f"RTL: {st.session_state.rtl_name}", f"Locked TB: {st.session_state.tb_name}"])
    with t_rtl:
        st.session_state.rtl_code = st.text_area(
            "RTL Source", value=st.session_state.rtl_code, height=340, label_visibility="collapsed"
        )
    with t_tb:
        st.code(st.session_state.tb_code, language="verilog")

if run_clicked:
    st.session_state.approved = False
    if use_backup and BACKUP_FILE.exists():
        st.session_state.result = json.loads(BACKUP_FILE.read_text(encoding="utf-8"))
        st.toast("Loaded verified offline backup run")
    else:
        with st.spinner("Running sandboxed iverilog simulation & Gemini verification loop..."):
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
                    save_artifacts_dir=Path.cwd(),
                )
                st.session_state.result = res
                if res.get("passed") and res.get("mode") == "auto_fix":
                    BACKUP_FILE.write_text(json.dumps(res), encoding="utf-8")

with right_col:
    st.subheader("2. Live Agent Execution & Verification Proof")
    res = st.session_state.result

    if res is None:
        st.info("Click **Load Motor Fault Demo** and **Verify & Run Agent** to watch the closed-loop verification run live.")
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
                        st.caption("No baseline waveform captured.")
                with w2:
                    fig_a = plot_waveform(res.get("wave_after", {}), "AFTER (Verified Fix)", "#22c55e")
                    if fig_a:
                        st.pyplot(fig_a)
                        plt.close(fig_a)
                    else:
                        st.caption("Fix did not pass yet — showing diagnosis in Logs tab.")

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
                        out_file = Path(f"{Path(st.session_state.rtl_name).stem}_approved.v")
                        out_file.write_text(res["final_rtl"] + "\n", encoding="utf-8")
                        st.session_state.approved = True
                    if st.session_state.approved:
                        st.success("Patch approved by engineer and saved locally!")

                    fixed_name = f"{Path(st.session_state.rtl_name).stem}_fixed.v"
                    top_mod = Path(st.session_state.rtl_name).stem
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
