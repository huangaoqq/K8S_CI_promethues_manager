(function () {
  "use strict";

  const CIPod = window.CIPod;
  const link = document.getElementById("capacity-llm-link");
  const modal = document.getElementById("capacity-llm-modal");
  const form = document.getElementById("capacity-llm-form");
  const providerSelect = document.getElementById("capacity-llm-provider");
  const urlInput = document.getElementById("capacity-llm-url");
  const modelInput = document.getElementById("capacity-llm-model");
  const timeoutInput = document.getElementById("capacity-llm-timeout");
  const keyInput = document.getElementById("capacity-llm-key");
  const keyHint = document.getElementById("capacity-llm-key-hint");
  const message = document.getElementById("capacity-llm-message");
  const submitButton = document.getElementById("capacity-llm-submit");
  let submitLabel = submitButton ? submitButton.textContent : "开始分析";
  let providers = {};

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

  function fillProvider(provider) {
    const config = providers[provider] || {};
    if (urlInput) urlInput.value = config.base_url || "";
    if (modelInput) modelInput.value = config.model || "";
    if (timeoutInput) {
      timeoutInput.value =
        config.timeout_seconds === null ||
        config.timeout_seconds === undefined
          ? ""
          : String(config.timeout_seconds);
    }
    if (keyInput) keyInput.value = config.api_key || "";
    if (keyHint) {
      if (config.has_api_key) {
        const source =
          config.api_key_source === "environment" ? "环境变量" : "数据库";
        keyHint.textContent = `已从${source}读取（${config.api_key_hint}），可直接修改后保存。`;
      } else {
        keyHint.textContent = "尚未保存 API Key，请填写后开始分析。";
      }
    }
  }

  function fillSettings(settings) {
    providers = settings.providers || {};
    const active = settings.active_provider || "deepseek";
    if (providerSelect) providerSelect.value = active;
    fillProvider(active);
  }

  function openModal() {
    if (!modal) return;
    modal.classList.remove("hidden");
    modal.classList.add("flex");
    document.body.classList.add("overflow-hidden");
    hideMessage();
    CIPod.apiGet("/api/capacity_llm_settings")
      .then(fillSettings)
      .catch((error) => {
        showMessage(error.message || "读取大模型配置失败。", "error");
      });
  }

  function closeModal() {
    if (!modal) return;
    modal.classList.add("hidden");
    modal.classList.remove("flex");
    document.body.classList.remove("overflow-hidden");
  }

  function clusterIdFromLink() {
    const current = new URLSearchParams(window.location.search);
    if (!link) return current.get("cluster_id") || "";
    try {
      const linkUrl = new URL(
        link.getAttribute("href") || "/capacity",
        window.location.origin
      );
      return (
        linkUrl.searchParams.get("cluster_id") ||
        current.get("cluster_id") ||
        ""
      );
    } catch (_error) {
      return current.get("cluster_id") || "";
    }
  }

  function resultUrl(clusterId) {
    const url = new URL("/capacity", window.location.origin);
    if (clusterId) url.searchParams.set("cluster_id", String(clusterId));
    return url.pathname + url.search;
  }

  async function submit(event) {
    event.preventDefault();
    const provider = providerSelect ? providerSelect.value : "deepseek";
    const baseUrl = urlInput ? urlInput.value.trim() : "";
    const model = modelInput ? modelInput.value.trim() : "";
    const timeoutSeconds = timeoutInput ? Number(timeoutInput.value) : NaN;
    if (!baseUrl) {
      showMessage("请填写大模型 URL。", "error");
      return;
    }
    if (!model) {
      showMessage("请填写模型名。", "error");
      return;
    }
    if (
      !Number.isFinite(timeoutSeconds) ||
      timeoutSeconds < 5 ||
      timeoutSeconds > 300
    ) {
      showMessage("超时时间必须在 5~300 秒之间。", "error");
      return;
    }
    const apiKey = keyInput ? keyInput.value.trim() : "";
    const clusterId = clusterIdFromLink();
    if (submitButton) {
      submitButton.textContent = "分析中…";
      CIPod.setBusy(submitButton, true);
    }
    showMessage("正在读取水位快照并请求大模型，请稍候…", "success");
    try {
      const response = await CIPod.apiPost(
        `/api/capacity_llm_analysis${
          clusterId
            ? `?cluster_id=${encodeURIComponent(clusterId)}`
            : ""
        }`,
        {
          provider,
          base_url: baseUrl,
          model,
          timeout_seconds: timeoutSeconds,
          api_key: apiKey,
        }
      );
      const data = response.data || {};
      closeModal();
      window.location.href = resultUrl(data.cluster_id || clusterId);
    } catch (error) {
      showMessage(error.message || "容量分析失败。", "error");
    } finally {
      if (submitButton) {
        submitButton.textContent = submitLabel;
        CIPod.setBusy(submitButton, false);
      }
    }
  }

  if (link && modal && form) {
    link.addEventListener("click", (event) => {
      event.preventDefault();
      openModal();
    });
    document.querySelectorAll("[data-capacity-llm-close]").forEach((button) => {
      button.addEventListener("click", closeModal);
    });
    form.addEventListener("submit", submit);
    if (providerSelect) {
      providerSelect.addEventListener("change", () => {
        fillProvider(providerSelect.value);
      });
    }
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !modal.classList.contains("hidden")) {
        closeModal();
      }
    });
  }
})();
