(function () {
  "use strict";

  const CIPod = window.CIPod;
  const link = document.getElementById("pipeline-spec-link");
  const modal = document.getElementById("pipeline-spec-modal");
  const form = document.getElementById("pipeline-spec-form");
  const message = document.getElementById("pipeline-spec-message");
  const save = document.getElementById("pipeline-spec-save");

  const fields = {
    cpu_max_pct: document.getElementById("pipeline-cpu-max"),
    cpu_min_pct: document.getElementById("pipeline-cpu-min"),
    cpu_suggested_pct: document.getElementById("pipeline-cpu-suggested"),
    memory_max_pct: document.getElementById("pipeline-memory-max"),
    memory_min_pct: document.getElementById("pipeline-memory-min"),
    memory_suggested_pct: document.getElementById("pipeline-memory-suggested"),
  };

  function showMessage(text, tone) {
    if (!message) return;
    message.textContent = text || "";
    message.classList.remove(
      "hidden",
      "border-rose-400/20",
      "bg-rose-400/10",
      "text-rose-300",
      "border-emerald-400/20",
      "bg-emerald-400/10",
      "text-emerald-300"
    );
    message.classList.add(
      tone === "error" ? "border-rose-400/20" : "border-emerald-400/20",
      tone === "error" ? "bg-rose-400/10" : "bg-emerald-400/10",
      tone === "error" ? "text-rose-300" : "text-emerald-300"
    );
  }

  function hideMessage() {
    if (message) message.classList.add("hidden");
  }

  function fillRule(rule) {
    if (!rule) return;
    Object.entries(fields).forEach(([key, input]) => {
      if (!input) return;
      const value = rule[key];
      input.value =
        value === null || value === undefined ? "" : String(value);
    });
  }

  function readRule() {
    const rule = {};
    for (const [key, input] of Object.entries(fields)) {
      if (!input || String(input.value).trim() === "") {
        throw new Error("请填写完整的优化规则。");
      }
      const value = Number(input.value);
      if (!Number.isFinite(value)) {
        throw new Error("请填写完整的优化规则。");
      }
      if (value < 0 || value > 1000) {
        throw new Error("规则值必须在 0~1000 之间。");
      }
      rule[key] = value;
    }
    if (rule.cpu_max_pct <= rule.cpu_min_pct) {
      throw new Error("CPU 最大安全阈值必须大于最小安全阈值。");
    }
    if (rule.memory_max_pct <= rule.memory_min_pct) {
      throw new Error("Memory 最大安全阈值必须大于最小安全阈值。");
    }
    if (rule.cpu_suggested_pct <= 0 || rule.memory_suggested_pct <= 0) {
      throw new Error("建议值必须大于 0。");
    }
    return rule;
  }

  function openModal() {
    if (!modal) return;
    modal.classList.remove("hidden");
    modal.classList.add("flex");
    document.body.classList.add("overflow-hidden");
    hideMessage();
    CIPod.apiGet("/api/pipeline_optimization_rule")
      .then(fillRule)
      .catch((error) => {
        showMessage(error.message || "读取上一次优化规则失败。", "error");
      });
  }

  function closeModal() {
    if (!modal) return;
    modal.classList.add("hidden");
    modal.classList.remove("flex");
    document.body.classList.remove("overflow-hidden");
  }

  function resultUrl() {
    const url = new URL(
      (link && link.getAttribute("href")) || "/pipeline-specs",
      window.location.origin
    );
    const current = new URLSearchParams(window.location.search);
    ["cluster_id", "start", "end"].forEach((key) => {
      const value = url.searchParams.get(key) || current.get(key);
      if (value) url.searchParams.set(key, value);
    });
    return url.pathname + url.search;
  }

  async function submit(event) {
    event.preventDefault();
    let rule;
    try {
      rule = readRule();
    } catch (error) {
      showMessage(error.message, "error");
      return;
    }
    CIPod.setBusy(save, true);
    try {
      await CIPod.apiPost("/api/pipeline_optimization_rule", rule);
      closeModal();
      window.location.href = resultUrl();
    } catch (error) {
      showMessage(error.message || "保存优化规则失败。", "error");
    } finally {
      CIPod.setBusy(save, false);
    }
  }

  if (link && modal && form) {
    link.addEventListener("click", (event) => {
      event.preventDefault();
      openModal();
    });
    document.querySelectorAll("[data-pipeline-spec-close]").forEach((button) => {
      button.addEventListener("click", closeModal);
    });
    form.addEventListener("submit", submit);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !modal.classList.contains("hidden")) {
        closeModal();
      }
    });
  }
})();
