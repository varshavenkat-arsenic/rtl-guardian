(() => {
  if (document.getElementById("rg-fab")) return;

  let swapped = false;
  let lastResult = null;

  function getEditors() {
    const nodes = [...document.querySelectorAll(".CodeMirror")].filter((el) => el.CodeMirror);
    if (nodes.length < 2) return { tb: nodes[0]?.CodeMirror || null, rtl: nodes[0]?.CodeMirror || null };
    // EDA Playground places Testbench on the left (index 0) and Design on the right (index 1)
    return swapped
      ? { tb: nodes[1].CodeMirror, rtl: nodes[0].CodeMirror }
      : { tb: nodes[0].CodeMirror, rtl: nodes[1].CodeMirror };
  }

  const fab = document.createElement("button");
  fab.id = "rg-fab";
  fab.textContent = "⚡ RTL Guardian";
  document.body.appendChild(fab);

  const drawer = document.createElement("div");
  drawer.id = "rg-drawer";
  drawer.innerHTML = `
    <div class="rg-hdr">
      <strong>⚡ RTL Guardian</strong>
      <button class="rg-btn" id="rg-close" style="flex:0;padding:4px 10px;">✕</button>
    </div>
    <div class="rg-body">
      <label class="rg-lbl" for="rg-api">RTL Guardian API URL</label>
      <input class="rg-inp" id="rg-api" value="[https://rtl-guardian-production.up.railway.app](https://rtl-guardian-production.up.railway.app)" />
      <label class="rg-lbl" for="rg-mode">Mode</label>
      <select class="rg-inp" id="rg-mode">
        <option value="auto_pilot">Auto-Pilot (Fix TB + RTL)</option>
        <option value="auto_fix">Strict (Locked TB Only)</option>
      </select>
      <div class="rg-row">
        <button class="rg-btn primary" id="rg-run">⚡ Verify &amp; Fix Editors</button>
        <button class="rg-btn" id="rg-swap" style="flex:0 0 auto;">Swap Panes</button>
      </div>
      <div id="rg-status"></div>
      <div class="rg-row" id="rg-apply-row" style="display:none;">
        <button class="rg-btn pass" id="rg-apply-rtl">Apply Verified RTL</button>
        <button class="rg-btn" id="rg-apply-tb">Apply Clean TB</button>
      </div>
      <pre class="rg-pre" id="rg-log" style="display:none;"></pre>
      <pre class="rg-pre" id="rg-diff" style="display:none;"></pre>
    </div>
  `;
  document.body.appendChild(drawer);

  const apiInput = drawer.querySelector("#rg-api");
  apiInput.value = localStorage.getItem("rg_eda_api") || "[https://rtl-guardian-production.up.railway.app](https://rtl-guardian-production.up.railway.app)";
  apiInput.addEventListener("change", () => localStorage.setItem("rg_eda_api", apiInput.value.trim()));

  fab.addEventListener("click", () => drawer.classList.toggle("open"));
  drawer.querySelector("#rg-close").addEventListener("click", () => drawer.classList.remove("open"));
  drawer.querySelector("#rg-swap").addEventListener("click", () => {
    swapped = !swapped;
    setBadge("info", swapped ? "Swapped: Left = RTL, Right = Testbench" : "Default: Left = Testbench, Right = RTL");
  });

  function setBadge(kind, text) {
    drawer.querySelector("#rg-status").innerHTML = `<div class="rg-badge ${kind}">${text}</div>`;
  }

  drawer.querySelector("#rg-run").addEventListener("click", async () => {
    const { rtl, tb } = getEditors();
    if (!rtl) {
      setBadge("fail", "Could not detect EDA Playground CodeMirror editors.");
      return;
    }
    const rtlCode = rtl.getValue();
    const tbCode = tb ? tb.getValue() : "";
    if (!rtlCode.trim()) {
      setBadge("fail", "Design editor is empty. Try 'Swap Panes' if your RTL is on the left.");
      return;
    }

    const api = apiInput.value.trim().replace(/\/+$/, "");
    const logEl = drawer.querySelector("#rg-log");
    const diffEl = drawer.querySelector("#rg-diff");
    const applyRow = drawer.querySelector("#rg-apply-row");
    applyRow.style.display = "none";
    diffEl.style.display = "none";
    logEl.style.display = "block";
    logEl.textContent = "Submitting to RTL Guardian…";
    setBadge("info", "Running verification loop…");

    try {
      const startRes = await fetch(`${api}/v1/jobs`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          mode: drawer.querySelector("#rg-mode").value,
          rtl_name: "design.sv",
          rtl_code: rtlCode,
          tb_name: "testbench.sv",
          tb_code: tbCode,
          max_attempts: 3,
          model: "auto",
        }),
      });
      if (!startRes.ok) throw new Error(`HTTP ${startRes.status}`);
      const { job_id } = await startRes.json();

      while (true) {
        await new Promise((r) => setTimeout(r, 1500));
        const pollRes = await fetch(`${api}/v1/jobs/${job_id}`);
        const job = await pollRes.json();
        logEl.textContent = (job.progress || []).join("\n");
        if (job.status !== "running") {
          lastResult = job.result;
          if (job.status === "done" && lastResult) {
            setBadge(
              lastResult.passed ? "pass" : "fail",
              `${lastResult.passed ? "PASS" : lastResult.final_status} · ${lastResult.model_used} (${lastResult.tier})`
            );
            if (lastResult.diff) {
              diffEl.style.display = "block";
              diffEl.textContent = lastResult.diff;
            }
            if (lastResult.final_rtl) applyRow.style.display = "flex";
          } else {
            setBadge("fail", `Error: ${job.error_text || "Job failed"}`);
          }
          break;
        }
      }
    } catch (err) {
      setBadge("fail", `API unreachable (${api}): ${err.message}`);
    }
  });

  drawer.querySelector("#rg-apply-rtl").addEventListener("click", () => {
    const { rtl } = getEditors();
    if (rtl && lastResult?.final_rtl) {
      rtl.setValue(lastResult.final_rtl);
      setBadge("pass", "Verified RTL applied to editor! Click EDA Playground Run to confirm.");
    }
  });

  drawer.querySelector("#rg-apply-tb").addEventListener("click", () => {
    const { tb } = getEditors();
    if (tb && lastResult?.final_tb) {
      tb.setValue(lastResult.final_tb);
      setBadge("pass", "Clean testbench applied to editor!");
    }
  });
})();
