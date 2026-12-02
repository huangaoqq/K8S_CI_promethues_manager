(function () {
  "use strict";

  const CIPod = (window.CIPod = window.CIPod || {});

  CIPod.apiGet = async function (path, params, signal) {
    const url = new URL(path, window.location.origin);
    Object.entries(params || {}).forEach(([key, value]) => {
      if (value !== undefined && value !== null && value !== "") {
        url.searchParams.set(key, String(value));
      }
    });

    let response;
    try {
      response = await fetch(url.toString(), {
        method: "GET",
        headers: { Accept: "application/json" },
        cache: "no-store",
        signal,
      });
    } catch (error) {
      if (error && error.name === "AbortError") throw error;
      const wrapped = new Error("网络请求失败，请检查看板服务是否可访问。");
      wrapped.detail = String(error);
      throw wrapped;
    }

    let payload = null;
    try {
      payload = await response.json();
    } catch (_error) {
      // The backend may return an HTML error page (proxy/500, etc.).
    }

    if (response.status === 401 && !window.location.pathname.startsWith("/login")) {
      window.location.href = `/login/?next=${encodeURIComponent(
        window.location.pathname + window.location.search
      )}`;
    }
    if (
      response.status === 403 &&
      payload &&
      payload.error &&
      payload.error.code === "password_change_required"
    ) {
      window.location.href = "/password/change/";
    }
    if (!response.ok || !payload || payload.success !== true) {
      const message =
        (payload && payload.error && payload.error.message) ||
        `请求失败（HTTP ${response.status}）`;
      const error = new Error(message);
      error.detail =
        (payload && payload.error && payload.error.detail) || null;
      error.status = response.status;
      throw error;
    }
    return payload.data;
  };

  CIPod.getCsrfToken = function () {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") || "" : "";
  };

  CIPod.apiSend = async function (method, path, body, signal) {
    let response;
    try {
      response = await fetch(new URL(path, window.location.origin).toString(), {
        method: method,
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
          "X-CSRFToken": CIPod.getCsrfToken(),
        },
        credentials: "same-origin",
        body: body === undefined ? undefined : JSON.stringify(body || {}),
        signal,
      });
    } catch (error) {
      if (error && error.name === "AbortError") throw error;
      const wrapped = new Error("网络请求失败，请检查看板服务是否可访问。");
      wrapped.detail = String(error);
      throw wrapped;
    }

    let payload = null;
    try {
      payload = await response.json();
    } catch (_error) {
      // Proxy/CSRF errors may return HTML.
    }
    if (response.status === 401 && !window.location.pathname.startsWith("/login")) {
      window.location.href = `/login/?next=${encodeURIComponent(
        window.location.pathname + window.location.search
      )}`;
    }
    if (
      response.status === 403 &&
      payload &&
      payload.error &&
      payload.error.code === "password_change_required"
    ) {
      window.location.href = "/password/change/";
    }
    if (!response.ok || !payload || payload.success !== true) {
      const message =
        (payload && payload.error && payload.error.message) ||
        `请求失败（HTTP ${response.status}）`;
      const error = new Error(message);
      error.detail =
        (payload && payload.error && payload.error.detail) || null;
      error.status = response.status;
      throw error;
    }
    return payload;
  };

  CIPod.apiPost = function (path, body, signal) {
    return CIPod.apiSend("POST", path, body, signal);
  };

  CIPod.apiPut = function (path, body, signal) {
    return CIPod.apiSend("PUT", path, body, signal);
  };

  CIPod.apiDelete = function (path, signal) {
    return CIPod.apiSend("DELETE", path, undefined, signal);
  };

  CIPod.escapeHtml = function (value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (char) => {
      switch (char) {
        case "&":
          return "&amp;";
        case "<":
          return "&lt;";
        case ">":
          return "&gt;";
        case '"':
          return "&quot;";
        case "'":
          return "&#39;";
        default:
          return char;
      }
    });
  };

  CIPod.clamp = function (value, min, max) {
    return Math.min(max, Math.max(min, value));
  };

  CIPod.formatBytes = function (bytes) {
    if (bytes === null || bytes === undefined || bytes === "") return "—";
    let value = Number(bytes);
    if (!Number.isFinite(value)) return "—";
    const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
    let index = 0;
    while (Math.abs(value) >= 1024 && index < units.length - 1) {
      value /= 1024;
      index += 1;
    }
    const digits = index === 0 ? 0 : value >= 100 ? 0 : value >= 10 ? 1 : 2;
    return `${value.toFixed(digits)} ${units[index]}`;
  };

  CIPod.formatCpu = function (cores) {
    if (cores === null || cores === undefined || cores === "") return "—";
    const value = Number(cores);
    if (!Number.isFinite(value)) return "—";
    return `${value.toLocaleString("en-US", { maximumFractionDigits: 3 })} core`;
  };

  CIPod.formatPct = function (pct) {
    if (pct === null || pct === undefined || pct === "") return "N/A";
    const value = Number(pct);
    if (!Number.isFinite(value)) return "N/A";
    return `${value.toFixed(1)}%`;
  };

  let shortTimeFormatter = null;
  let fullTimeFormatter = null;

  function getFormatter(short) {
    if (short) {
      if (!shortTimeFormatter) {
        shortTimeFormatter = new Intl.DateTimeFormat("zh-CN", {
          month: "2-digit",
          day: "2-digit",
          hour: "2-digit",
          minute: "2-digit",
          second: "2-digit",
          hour12: false,
        });
      }
      return shortTimeFormatter;
    }
    if (!fullTimeFormatter) {
      fullTimeFormatter = new Intl.DateTimeFormat("zh-CN", {
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      });
    }
    return fullTimeFormatter;
  }

  CIPod.formatTime = function (epochSeconds, options) {
    if (epochSeconds === null || epochSeconds === undefined || epochSeconds === "") {
      return "—";
    }
    const value = Number(epochSeconds);
    if (!Number.isFinite(value)) return "—";
    const short = Boolean(options && options.short);
    try {
      return getFormatter(short).format(new Date(value * 1000));
    } catch (_error) {
      return "—";
    }
  };

  CIPod.formatRange = function (start, end) {
    return `${CIPod.formatTime(start, { short: true })} — ${CIPod.formatTime(end, {
      short: true,
    })}`;
  };

  CIPod.toDatetimeLocal = function (epochSeconds) {
    const date = new Date(Number(epochSeconds) * 1000);
    if (Number.isNaN(date.getTime())) return "";
    const pad = (number) => String(number).padStart(2, "0");
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(
      date.getDate()
    )}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
  };

  CIPod.fromDatetimeLocal = function (value) {
    if (!value) return null;
    const ms = new Date(value).getTime();
    if (Number.isNaN(ms)) return null;
    return Math.floor(ms / 1000);
  };

  CIPod.nowEpoch = function () {
    return Math.floor(Date.now() / 1000);
  };

  CIPod.percentTone = function (pct) {
    if (pct === null || pct === undefined || pct === "") {
      return {
        text: "text-slate-500",
        bar: "bg-slate-600",
        label: "无 limit",
      };
    }
    const value = Number(pct);
    if (!Number.isFinite(value)) {
      return {
        text: "text-slate-500",
        bar: "bg-slate-600",
        label: "无 limit",
      };
    }
    if (value >= 95) {
      return { text: "text-rose-300", bar: "bg-rose-400", label: "紧张" };
    }
    if (value < 60) {
      return { text: "text-amber-300", bar: "bg-amber-400", label: "低水位" };
    }
    return { text: "text-emerald-300", bar: "bg-emerald-400", label: "正常" };
  };

  CIPod.renderPct = function (pct) {
    if (pct === null || pct === undefined) {
      return '<span class="text-slate-500 font-mono text-xs">N/A</span>';
    }
    const value = Number(pct);
    if (!Number.isFinite(value)) {
      return '<span class="text-slate-500 font-mono text-xs">N/A</span>';
    }
    const tone = CIPod.percentTone(value);
    const width = CIPod.clamp(value, 0, 100);
    return `
      <div class="flex min-w-[92px] items-center gap-2">
        <div class="h-1.5 w-12 shrink-0 overflow-hidden rounded-full bg-white/10">
          <div class="h-full rounded-full ${tone.bar}" style="width:${width}%"></div>
        </div>
        <span class="font-mono text-xs ${tone.text}">${value.toFixed(1)}%</span>
      </div>`;
  };

  CIPod.status = function (status) {
    if (status === "running") {
      return {
        text: "运行中",
        html: '<span class="inline-flex items-center gap-1.5 rounded-full border border-emerald-400/20 bg-emerald-400/10 px-2 py-0.5 text-[10px] font-medium text-emerald-300"><span class="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400"></span>运行中</span>',
      };
    }
    if (status === "finished") {
      return {
        text: "已结束",
        html: '<span class="inline-flex items-center gap-1.5 rounded-full border border-slate-400/15 bg-slate-400/10 px-2 py-0.5 text-[10px] font-medium text-slate-400">已结束</span>',
      };
    }
    return {
      text: "未知",
      html: '<span class="text-slate-500">—</span>',
    };
  };

  CIPod.detailUrl = function (podName, namespace, start, end, uid, clusterId) {
    const query = new URLSearchParams({
      namespace: namespace || "",
      start: String(start),
      end: String(end),
    });
    if (uid) query.set("uid", uid);
    if (clusterId) query.set("cluster", String(clusterId));
    return `/pod/${encodeURIComponent(podName)}?${query.toString()}`;
  };

  CIPod.categoryUrl = function (key, start, end, clusterId) {
    const query = new URLSearchParams({
      start: String(start),
      end: String(end),
    });
    if (clusterId) query.set("cluster_id", String(clusterId));
    return `/category/${encodeURIComponent(key)}?${query.toString()}`;
  };

  CIPod.dataStatusBadge = function (status) {
    if (status === "collecting") {
      return '<span class="inline-flex items-center gap-1 rounded border border-amber-400/20 bg-amber-400/10 px-1.5 py-0.5 text-[9px] font-medium text-amber-300">采集中</span>';
    }
    if (status === "retrying") {
      return '<span class="inline-flex items-center gap-1 rounded border border-orange-400/20 bg-orange-400/10 px-1.5 py-0.5 text-[9px] font-medium text-orange-300">重试中</span>';
    }
    if (status === "error") {
      return '<span class="inline-flex items-center gap-1 rounded border border-rose-400/20 bg-rose-400/10 px-1.5 py-0.5 text-[9px] font-medium text-rose-300">采集失败</span>';
    }
    return "";
  };

  CIPod.showError = function (container, error) {
    if (!container) return;
    const message = error && error.message ? error.message : "请求失败";
    const messageNode = container.querySelector("[data-error-message]");
    if (messageNode) messageNode.textContent = message;

    const detailNode = container.querySelector("[data-error-detail]");
    const detailWrap = container.querySelector("[data-error-detail-wrap]");
    if (detailNode) {
      if (error && error.detail) {
        detailNode.textContent = error.detail;
        if (detailWrap) detailWrap.classList.remove("hidden");
      } else {
        detailNode.textContent = "";
        if (detailWrap) detailWrap.classList.add("hidden");
      }
    }
    container.classList.remove("hidden");
  };

  CIPod.hide = function (element) {
    if (element) element.classList.add("hidden");
  };

  CIPod.show = function (element) {
    if (element) element.classList.remove("hidden");
  };

  CIPod.setBusy = function (element, busy) {
    if (!element) return;
    element.disabled = Boolean(busy);
    element.classList.toggle("opacity-60", Boolean(busy));
    element.classList.toggle("cursor-wait", Boolean(busy));
  };
})();
