(function () {
  "use strict";

  const CIPod = window.CIPod;

  const query = new URLSearchParams(window.location.search);
  const initialPodName =
    window.__POD_NAME__ ||
    decodeURIComponent((window.location.pathname || "").split("/").pop() || "");

  const now = CIPod.nowEpoch();
  const parsedStart = Number(query.get("start"));
  const parsedEnd = Number(query.get("end"));
  const hasValidRange =
    Number.isFinite(parsedStart) &&
    Number.isFinite(parsedEnd) &&
    parsedStart > 0 &&
    parsedEnd > parsedStart;

  const state = {
    podName: initialPodName,
    namespace: query.get("namespace") || "",
    uid: query.get("uid") || "",
    clusterId: query.get("cluster") || window.__CLUSTER_ID__ || "",
    start: hasValidRange ? parsedStart : now - 3600,
    end: hasValidRange ? parsedEnd : now,
    requestSeq: 0,
    controller: null,
    cpuChart: null,
    memoryChart: null,
    data: null,
    autoTimer: null,
  };

  const els = {
    podNameHeader: document.getElementById("pod-name-header"),
    podName: document.getElementById("pod-name"),
    podStatus: document.getElementById("pod-status"),
    podDataSource: document.getElementById("pod-data-source"),
    liveRefreshNote: document.getElementById("live-refresh-note"),
    podNamespace: document.getElementById("pod-namespace"),
    podCluster: document.getElementById("pod-cluster"),
    podBuildId: document.getElementById("pod-build-id"),
    podPipeline: document.getElementById("pod-pipeline"),
    heroCpuPct: document.getElementById("hero-cpu-pct"),
    heroMemoryPct: document.getElementById("hero-memory-pct"),
    heroCpuRequest: document.getElementById("hero-cpu-request"),
    heroCpuLimit: document.getElementById("hero-cpu-limit"),
    heroMemoryRequest: document.getElementById("hero-memory-request"),
    heroMemoryLimit: document.getElementById("hero-memory-limit"),
    infoNamespace: document.getElementById("info-namespace"),
    infoPipeline: document.getElementById("info-pipeline"),
    infoCpuLimit: document.getElementById("info-cpu-limit"),
    infoMemoryLimit: document.getElementById("info-memory-limit"),
    infoCreated: document.getElementById("info-created"),
    infoEnded: document.getElementById("info-ended"),
    lifecycleTermination: document.getElementById("lifecycle-termination"),
    lifecycleExitCode: document.getElementById("lifecycle-exit-code"),
    lifecycleRestart: document.getElementById("lifecycle-restart"),
    lifecycleOom: document.getElementById("lifecycle-oom"),
    lifecycleEvicted: document.getElementById("lifecycle-evicted"),
    lifecyclePending: document.getElementById("lifecycle-pending"),
    lifecycleLastReason: document.getElementById("lifecycle-last-reason"),
    lifecycleScheduled: document.getElementById("lifecycle-scheduled"),
    lifecycleMessage: document.getElementById("lifecycle-message"),
    rangeText: document.getElementById("range-text"),
    generatedAt: document.getElementById("generated-at"),
    loadingState: document.getElementById("loading-state"),
    loadingBar: document.getElementById("loading-bar"),
    refreshBtn: document.getElementById("refresh-btn"),
    refreshIcon: document.getElementById("refresh-icon"),
    errorBox: document.getElementById("detail-error"),
    retryBtn: document.getElementById("retry-btn"),
    content: document.getElementById("detail-content"),
    warningBox: document.getElementById("warning-box"),
    warningList: document.getElementById("warning-list"),
    cpuCanvas: document.getElementById("cpu-chart"),
    memoryCanvas: document.getElementById("memory-chart"),
    cpuEmpty: document.getElementById("cpu-empty"),
    memoryEmpty: document.getElementById("memory-empty"),
    cpuPeak: document.getElementById("cpu-peak"),
    memoryPeak: document.getElementById("memory-peak"),
    cpuSubtitle: document.getElementById("cpu-subtitle"),
    memorySubtitle: document.getElementById("memory-subtitle"),
  };

  function setBusy(busy) {
    CIPod.setBusy(els.refreshBtn, busy);
    els.refreshIcon.classList.toggle("animate-spin", busy);
    els.loadingBar.classList.toggle("hidden", !busy);
  }

  function clearAutoRefresh() {
    if (state.autoTimer) {
      window.clearTimeout(state.autoTimer);
      state.autoTimer = null;
    }
    if (els.liveRefreshNote) {
      els.liveRefreshNote.classList.add("hidden");
      els.liveRefreshNote.classList.remove("inline-flex");
    }
  }

  function setLoading(loading) {
    setBusy(loading);
    els.errorBox.classList.add("hidden");
    if (loading) {
      els.loadingState.classList.remove("hidden");
      els.content.classList.add("hidden");
    } else {
      els.loadingState.classList.add("hidden");
    }
  }

  function showError(error, keepContent) {
    clearAutoRefresh();
    setBusy(false);
    els.loadingState.classList.add("hidden");
    if (!keepContent) els.content.classList.add("hidden");
    CIPod.showError(els.errorBox, error);
  }

  function destroyCharts() {
    if (state.cpuChart) {
      state.cpuChart.destroy();
      state.cpuChart = null;
    }
    if (state.memoryChart) {
      state.memoryChart.destroy();
      state.memoryChart = null;
    }
  }

  function setText(element, value) {
    if (element) element.textContent = value;
  }

  function setPeakText(element, prefix, value, pct) {
    if (!element) return;
    const pctText = CIPod.formatPct(pct);
    element.textContent = `${prefix} ${value} · ${pctText}`;
  }

  function setHeroPct(element, pct) {
    if (!element) return;
    const tone = CIPod.percentTone(pct);
    element.textContent = CIPod.formatPct(pct);
    element.className = `mt-1 font-mono text-sm font-semibold ${tone.text}`;
  }

  function setLifecycleValue(element, text, tone) {
    if (!element) return;
    element.textContent = text;
    element.className = `mt-1.5 font-mono text-xs ${tone || "text-slate-200"}`;
  }

  function formatDuration(seconds) {
    const value = Number(seconds);
    if (!Number.isFinite(value) || value < 0) return "未知";
    if (value < 60) return `${Math.round(value)} 秒`;
    const minutes = Math.floor(value / 60);
    const restSeconds = Math.round(value % 60);
    if (minutes < 60) {
      return restSeconds ? `${minutes} 分 ${restSeconds} 秒` : `${minutes} 分`;
    }
    const hours = Math.floor(minutes / 60);
    const restMinutes = minutes % 60;
    return restMinutes ? `${hours} 小时 ${restMinutes} 分` : `${hours} 小时`;
  }

  function renderLifecycle(pod) {
    const reason = pod.termination_reason || "";
    let reasonTone = "text-slate-200";
    if (["OOMKilled", "Evicted", "Error", "ContainerCannotRun"].includes(reason)) {
      reasonTone = "text-rose-300";
    } else if (reason === "CrashLoopBackOff") {
      reasonTone = "text-amber-300";
    } else if (reason === "Completed") {
      reasonTone = "text-emerald-300";
    }
    setLifecycleValue(
      els.lifecycleTermination,
      reason || "未知",
      reason ? reasonTone : "text-slate-500"
    );

    const exitCode = pod.exit_code;
    setLifecycleValue(
      els.lifecycleExitCode,
      exitCode === null || exitCode === undefined ? "未知" : String(exitCode),
      exitCode === null || exitCode === undefined
        ? "text-slate-500"
        : exitCode === 0
          ? "text-emerald-300"
          : "text-rose-300"
    );

    const restartCount = pod.restart_count;
    if (restartCount === null || restartCount === undefined) {
      setLifecycleValue(els.lifecycleRestart, "未知", "text-slate-500");
    } else {
      setLifecycleValue(
        els.lifecycleRestart,
        `${restartCount} 次`,
        restartCount >= 3
          ? "text-rose-300"
          : restartCount > 0
            ? "text-amber-300"
            : "text-slate-200"
      );
    }

    const oomKilled = pod.oom_killed;
    if (oomKilled === null || oomKilled === undefined) {
      setLifecycleValue(els.lifecycleOom, "未知", "text-slate-500");
    } else {
      setLifecycleValue(
        els.lifecycleOom,
        oomKilled ? "是" : "否",
        oomKilled ? "text-rose-300" : "text-slate-200"
      );
    }

    const evicted = pod.evicted;
    if (evicted === null || evicted === undefined) {
      setLifecycleValue(els.lifecycleEvicted, "未知", "text-slate-500");
    } else {
      setLifecycleValue(
        els.lifecycleEvicted,
        evicted ? "是" : "否",
        evicted ? "text-rose-300" : "text-slate-200"
      );
    }

    const pendingSeconds = pod.pending_seconds;
    if (pendingSeconds === null || pendingSeconds === undefined) {
      setLifecycleValue(els.lifecyclePending, "未知", "text-slate-500");
    } else {
      setLifecycleValue(
        els.lifecyclePending,
        formatDuration(pendingSeconds),
        Number(pendingSeconds) >= 300 ? "text-amber-300" : "text-slate-200"
      );
    }

    setText(els.lifecycleLastReason, pod.last_termination_reason || "—");
    setText(
      els.lifecycleScheduled,
      pod.scheduled_at ? CIPod.formatTime(pod.scheduled_at) : "未知"
    );
    const message = pod.termination_message || "";
    setText(els.lifecycleMessage, message || "—");
    if (els.lifecycleMessage) {
      els.lifecycleMessage.title = message;
    }
  }

  function renderInfo(data) {
    const pod = data.pod || {};
    const cpu = data.cpu || {};
    const memory = data.memory || {};
    const range = data.range || {};

    state.podName = pod.pod_name || state.podName;
    state.namespace = pod.namespace || state.namespace;
    state.uid = pod.uid || state.uid;
    state.start = range.start || state.start;
    state.end = range.end || state.end;

    document.title = `${state.podName} · Pod 资源详情`;
    setText(els.podNameHeader, state.podName);
    setText(els.podName, state.podName);
    setText(els.podNamespace, pod.namespace || "—");
    setText(els.infoNamespace, pod.namespace || "—");
    setText(els.podCluster, pod.cluster_name || "—");
    setText(els.podBuildId, pod.build_id || "—");
    if (pod.cluster_id) state.clusterId = String(pod.cluster_id);

    const pipeline = pod.pipeline || "—";
    setText(els.podPipeline, pipeline);
    setText(els.infoPipeline, pipeline);
    els.infoPipeline.title = pipeline;

    const cpuRequest =
      cpu.request !== null && cpu.request !== undefined
        ? cpu.request
        : pod.cpu_request_cores;
    const memoryRequest =
      memory.request !== null && memory.request !== undefined
        ? memory.request
        : pod.memory_request_bytes;
    const cpuLimit = cpu.limit !== null && cpu.limit !== undefined ? cpu.limit : pod.cpu_limit_cores;
    const memoryLimit =
      memory.limit !== null && memory.limit !== undefined
        ? memory.limit
        : pod.memory_limit_bytes;

    setText(els.heroCpuRequest, CIPod.formatCpu(cpuRequest));
    setText(els.heroMemoryRequest, CIPod.formatBytes(memoryRequest));
    setText(els.heroCpuLimit, CIPod.formatCpu(cpuLimit));
    setText(els.heroMemoryLimit, CIPod.formatBytes(memoryLimit));
    setText(els.infoCpuLimit, CIPod.formatCpu(cpuLimit));
    setText(els.infoMemoryLimit, CIPod.formatBytes(memoryLimit));

    setHeroPct(els.heroCpuPct, cpu.peak_pct);
    setHeroPct(els.heroMemoryPct, memory.peak_pct);

    if (els.podStatus) els.podStatus.innerHTML = CIPod.status(pod.status).html;
    if (els.podDataSource) {
      const source = pod.source || "";
      if (source === "prometheus-history") {
        els.podDataSource.innerHTML =
          '<span class="inline-flex items-center gap-1.5 rounded-full border border-emerald-400/20 bg-emerald-400/10 px-2 py-0.5 text-[10px] font-medium text-emerald-300">历史曲线 · Prometheus · Redis 缓存</span>';
      } else if (source === "prometheus-live") {
        els.podDataSource.innerHTML =
          '<span class="inline-flex items-center gap-1.5 rounded-full border border-sky-400/20 bg-sky-400/10 px-2 py-0.5 text-[10px] font-medium text-sky-300">实时 · Prometheus</span>';
      } else {
        els.podDataSource.innerHTML = "";
      }
    }

    setText(els.infoCreated, CIPod.formatTime(pod.created_at));
    if (pod.status === "running") {
      els.infoEnded.innerHTML = CIPod.status("running").html;
    } else {
      setText(els.infoEnded, CIPod.formatTime(pod.ended_at));
    }

    setText(els.rangeText, CIPod.formatRange(range.start, range.end));
    setText(
      els.generatedAt,
      CIPod.formatTime(data.generated_at, { short: true })
    );

    setPeakText(els.cpuPeak, "峰值", CIPod.formatCpu(cpu.peak_cores), cpu.peak_pct);
    setPeakText(
      els.memoryPeak,
      "峰值",
      CIPod.formatBytes(memory.peak_bytes),
      memory.peak_pct
    );

    const cpuParts = [];
    if (cpuRequest !== null && cpuRequest !== undefined) {
      cpuParts.push(`request ${CIPod.formatCpu(cpuRequest)}`);
    }
    if (cpuLimit !== null && cpuLimit !== undefined) {
      cpuParts.push(`limit ${CIPod.formatCpu(cpuLimit)}`);
    }
    setText(
      els.cpuSubtitle,
      cpuParts.length
        ? `${cpuParts.join(" · ")} · 实际使用曲线 vs request/limit 参考线`
        : "未设置 CPU request/limit，仅展示实际使用曲线"
    );
    const memoryParts = [];
    if (memoryRequest !== null && memoryRequest !== undefined) {
      memoryParts.push(`request ${CIPod.formatBytes(memoryRequest)}`);
    }
    if (memoryLimit !== null && memoryLimit !== undefined) {
      memoryParts.push(`limit ${CIPod.formatBytes(memoryLimit)}`);
    }
    setText(
      els.memorySubtitle,
      memoryParts.length
        ? `${memoryParts.join(" · ")} · 实际使用曲线 vs request/limit 参考线`
        : "未设置 Memory request/limit，仅展示实际使用曲线"
    );

    renderLifecycle(pod);
    renderWarnings(data.warnings);
  }

  function renderWarnings(warnings) {
    if (!Array.isArray(warnings) || warnings.length === 0) {
      els.warningBox.classList.add("hidden");
      els.warningList.innerHTML = "";
      return;
    }
    els.warningList.innerHTML = warnings
      .map((warning) => `<li>• ${CIPod.escapeHtml(warning)}</li>`)
      .join("");
    els.warningBox.classList.remove("hidden");
  }

  function updateUrl(data) {
    const pod = data.pod || {};
    const range = data.range || {};
    const params = new URLSearchParams({
      start: String(range.start || state.start),
      end: String(range.end || state.end),
    });
    if (pod.namespace) params.set("namespace", pod.namespace);
    if (pod.uid) params.set("uid", pod.uid);
    if (pod.cluster_id) params.set("cluster", String(pod.cluster_id));
    const path = `/pod/${encodeURIComponent(state.podName)}?${params.toString()}`;
    window.history.replaceState(null, "", path);
  }

  function setEmptyOverlay(element, empty, message) {
    if (!element) return;
    if (empty) {
      const text = element.querySelector("p");
      if (text && message) text.textContent = message;
      element.classList.remove("hidden");
      element.classList.add("flex");
    } else {
      element.classList.add("hidden");
      element.classList.remove("flex");
    }
  }

  function makeGradient(context, color) {
    const gradient = context.createLinearGradient(0, 0, 0, 350);
    gradient.addColorStop(0, color);
    gradient.addColorStop(1, "rgba(2, 6, 23, 0)");
    return gradient;
  }

  function chartOptions(kind, range) {
    const isCpu = kind === "cpu";
    const formatValue = isCpu ? CIPod.formatCpu : CIPod.formatBytes;
    return {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      normalized: true,
      parsing: false,
      interaction: {
        mode: "nearest",
        axis: "x",
        intersect: false,
      },
      layout: { padding: { top: 4, right: 6, bottom: 0, left: 0 } },
      scales: {
        x: {
          type: "time",
          min: Number(range.start) * 1000,
          max: Number(range.end) * 1000,
          time: {
            tooltipFormat: "yyyy-MM-dd HH:mm:ss",
            displayFormats: {
              millisecond: "HH:mm:ss.SSS",
              second: "HH:mm:ss",
              minute: "HH:mm",
              hour: "MM-dd HH:mm",
              day: "MM-dd",
            },
          },
          grid: { color: "rgba(148, 163, 184, 0.08)", drawTicks: false },
          border: { display: false },
          ticks: {
            color: "#64748b",
            font: { size: 10 },
            maxRotation: 0,
            autoSkip: true,
            maxTicksLimit: 8,
            padding: 6,
          },
        },
        y: {
          beginAtZero: true,
          grace: "6%",
          grid: { color: "rgba(148, 163, 184, 0.08)", drawTicks: false },
          border: { display: false },
          ticks: {
            color: "#64748b",
            font: { size: 10 },
            padding: 6,
            callback: (value) => formatValue(value),
          },
        },
      },
      plugins: {
        legend: {
          position: "top",
          align: "end",
          labels: {
            color: "#94a3b8",
            boxWidth: 8,
            boxHeight: 8,
            usePointStyle: true,
            pointStyle: "rectRounded",
            padding: 14,
            font: { size: 10 },
          },
        },
        tooltip: {
          backgroundColor: "rgba(2, 6, 23, 0.95)",
          titleColor: "#e2e8f0",
          bodyColor: "#cbd5e1",
          borderColor: "rgba(148, 163, 184, 0.2)",
          borderWidth: 1,
          padding: 10,
          displayColors: true,
          boxWidth: 8,
          boxHeight: 8,
          callbacks: {
            title: (items) => {
              if (!items || !items.length) return "";
              return CIPod.formatTime(items[0].parsed.x / 1000);
            },
            label: (context) => {
              return `${context.dataset.label}: ${formatValue(context.parsed.y)}`;
            },
          },
        },
      },
    };
  }

  function renderChart(kind, data) {
    const isCpu = kind === "cpu";
    const payload = isCpu ? data.cpu || {} : data.memory || {};
    const points = Array.isArray(payload.usage) ? payload.usage : [];
    const request = payload.request;
    const limit = payload.limit;
    const canvas = isCpu ? els.cpuCanvas : els.memoryCanvas;
    const emptyOverlay = isCpu ? els.cpuEmpty : els.memoryEmpty;
    const existing = isCpu ? state.cpuChart : state.memoryChart;

    if (existing) {
      existing.destroy();
      if (isCpu) state.cpuChart = null;
      else state.memoryChart = null;
    }

    if (!window.Chart) {
      setEmptyOverlay(emptyOverlay, true, "图表库加载失败，请检查本地静态资源是否可访问");
      return;
    }

    if (!points.length) {
      setEmptyOverlay(emptyOverlay, true, undefined);
      return;
    }
    setEmptyOverlay(emptyOverlay, false);

    const range = data.range || {};
    const formatValue = isCpu ? CIPod.formatCpu : CIPod.formatBytes;
    const datasets = [
      {
        label: "实际使用",
        data: points.map((point) => ({ x: Number(point[0]) * 1000, y: Number(point[1]) })),
        borderColor: isCpu ? "#38bdf8" : "#a78bfa",
        backgroundColor: (context) => {
          const { chart } = context;
          return makeGradient(
            chart.ctx,
            isCpu ? "rgba(56, 189, 248, 0.24)" : "rgba(167, 139, 250, 0.22)"
          );
        },
        fill: true,
        borderWidth: 2,
        pointRadius: 0,
        pointHitRadius: 10,
        tension: 0.16,
        spanGaps: true,
      },
    ];

    if (
      request !== null &&
      request !== undefined &&
      Number.isFinite(Number(request))
    ) {
      datasets.push({
        label: "Request",
        data: [
          { x: Number(range.start) * 1000, y: Number(request) },
          { x: Number(range.end) * 1000, y: Number(request) },
        ],
        borderColor: "#34d399",
        backgroundColor: "transparent",
        borderDash: [3, 5],
        borderWidth: 1.2,
        pointRadius: 0,
        pointHitRadius: 0,
        fill: false,
        tension: 0,
      });
    }

    if (limit !== null && limit !== undefined && Number.isFinite(Number(limit))) {
      datasets.push({
        label: "Limit",
        data: [
          { x: Number(range.start) * 1000, y: Number(limit) },
          { x: Number(range.end) * 1000, y: Number(limit) },
        ],
        borderColor: isCpu ? "#fb7185" : "#f59e0b",
        backgroundColor: "transparent",
        borderDash: [6, 6],
        borderWidth: 1.5,
        pointRadius: 0,
        pointHitRadius: 0,
        fill: false,
        tension: 0,
      });
    }

    try {
      const chart = new window.Chart(canvas.getContext("2d"), {
        type: "line",
        data: { datasets },
        options: chartOptions(kind, range),
      });
      if (isCpu) state.cpuChart = chart;
      else state.memoryChart = chart;
    } catch (error) {
      console.error("Chart render failed", error);
      setEmptyOverlay(
        emptyOverlay,
        true,
        "图表渲染失败，请检查 Chart.js 与时间轴适配器是否加载成功"
      );
    }
  }

  function scheduleAutoRefresh(data) {
    clearAutoRefresh();
    const pod = (data && data.pod) || {};
    const seconds = Number(data && data.live_refresh_seconds);
    if (pod.status !== "running" || !Number.isFinite(seconds) || seconds <= 0) {
      return;
    }
    if (els.liveRefreshNote) {
      els.liveRefreshNote.classList.remove("hidden");
      els.liveRefreshNote.classList.add("inline-flex");
    }
    state.autoTimer = window.setTimeout(() => {
      if (document.hidden) {
        scheduleAutoRefresh(state.data);
        return;
      }
      state.end = CIPod.nowEpoch();
      load({ silent: true });
    }, seconds * 1000);
  }

  function render(data) {
    state.data = data;
    renderInfo(data);
    updateUrl(data);

    // Make the chart containers visible before Chart.js measures them.
    els.loadingState.classList.add("hidden");
    els.errorBox.classList.add("hidden");
    els.content.classList.remove("hidden");

    renderChart("cpu", data);
    renderChart("memory", data);
    setBusy(false);
    scheduleAutoRefresh(data);
  }

  async function load(options) {
    const silent = Boolean(options && options.silent);
    const seq = ++state.requestSeq;
    if (state.controller) state.controller.abort();
    state.controller = new AbortController();
    clearAutoRefresh();

    if (silent) {
      setBusy(true);
    } else {
      destroyCharts();
      setLoading(true);
    }

    try {
      const data = await CIPod.apiGet(
        "/api/pod_detail",
        {
          pod_name: state.podName,
          namespace: state.namespace,
          uid: state.uid,
          cluster_id: state.clusterId,
          start: state.start,
          end: state.end,
        },
        state.controller.signal
      );
      if (seq !== state.requestSeq) return;
      render(data);
    } catch (error) {
      if (error && error.name === "AbortError") return;
      if (seq !== state.requestSeq) return;
      showError(error, silent && Boolean(state.data));
    } finally {
      if (seq === state.requestSeq) setBusy(false);
    }
  }

  function manualRefresh() {
    if (state.data && state.data.pod && state.data.pod.status === "running") {
      state.end = CIPod.nowEpoch();
    }
    load();
  }

  function init() {
    if (!state.podName) {
      showError(new Error("URL 中缺少 Pod 名称。"));
      return;
    }
    if (state.end <= state.start) {
      showError(new Error("URL 中的时间范围不合法，请返回首页重新选择。"));
      return;
    }

    setText(els.podNameHeader, state.podName);
    setText(els.rangeText, CIPod.formatRange(state.start, state.end));

    if (window.Chart) {
      window.Chart.defaults.font.family =
        'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace';
      window.Chart.defaults.color = "#94a3b8";
      window.Chart.defaults.borderColor = "rgba(148, 163, 184, 0.12)";
    }

    els.refreshBtn.addEventListener("click", manualRefresh);
    els.retryBtn.addEventListener("click", manualRefresh);
    load();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
