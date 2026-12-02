(function () {
  "use strict";

  const CIPod = window.CIPod;

  const state = {
    startDate: localDateString(new Date()),
    endDate: localDateString(new Date()),
    data: null,
    dayChart: null,
    rangeMaxChart: null,
    rangeAvgChart: null,
    requestSeq: 0,
    controller: null,
    clusterId: "",
  };

  const els = {
    startDate: document.getElementById("watermark-start-date"),
    endDate: document.getElementById("watermark-end-date"),
    clusterSelect: document.getElementById("cluster-select"),
    loadBtn: document.getElementById("load-btn"),
    loadIcon: document.getElementById("load-icon"),
    loadingBar: document.getElementById("loading-bar"),
    loadingState: document.getElementById("loading-state"),
    content: document.getElementById("watermark-content"),
    rangeText: document.getElementById("range-text"),
    generatedAt: document.getElementById("generated-at"),
    warningBox: document.getElementById("warning-box"),
    warningList: document.getElementById("warning-list"),
    agentBanner: document.getElementById("agent-offline-banner"),
    agentLastHeartbeat: document.getElementById("agent-last-heartbeat"),
    errorBox: document.getElementById("error-box"),
    retryBtn: document.getElementById("retry-btn"),
    cpuPeak: document.getElementById("stat-cpu-peak"),
    cpuAvg: document.getElementById("stat-cpu-avg"),
    memoryPeak: document.getElementById("stat-memory-peak"),
    memoryAvg: document.getElementById("stat-memory-avg"),
    count: document.getElementById("stat-count"),
    alertState: document.getElementById("stat-alert-state"),
    metricStyle: document.getElementById("metric-style"),
    daySection: document.getElementById("day-chart-section"),
    rangeSection: document.getElementById("range-chart-section"),
    dayCanvas: document.getElementById("watermark-chart-day"),
    rangeMaxCanvas: document.getElementById("watermark-chart-range-max"),
    rangeAvgCanvas: document.getElementById("watermark-chart-range-avg"),
    dayEmpty: document.getElementById("chart-empty-day"),
    rangeMaxEmpty: document.getElementById("chart-empty-range-max"),
    rangeAvgEmpty: document.getElementById("chart-empty-range-avg"),

    settingsForm: document.getElementById("watermark-settings-form"),
    sampleInterval: document.getElementById("sample-interval-minutes"),
    chartCpuThreshold: document.getElementById("chart-cpu-threshold"),
    chartMemoryThreshold: document.getElementById("chart-memory-threshold"),
    settingsSave: document.getElementById("watermark-settings-save"),
    settingsMessage: document.getElementById("watermark-settings-message"),
  };

  function localDateString(date) {
    const pad = (value) => String(value).padStart(2, "0");
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(
      date.getDate()
    )}`;
  }

  function setBusy(busy) {
    CIPod.setBusy(els.loadBtn, busy);
    els.loadIcon.classList.toggle("animate-spin", busy);
    els.loadingBar.classList.toggle("hidden", !busy);
  }

  function setLoading(loading) {
    setBusy(loading);
    if (loading) {
      els.loadingState.classList.remove("hidden");
      els.content.classList.add("hidden");
      els.errorBox.classList.add("hidden");
    } else {
      els.loadingState.classList.add("hidden");
    }
  }

  function hideError() {
    els.errorBox.classList.add("hidden");
  }

  function showError(error) {
    setBusy(false);
    els.loadingState.classList.add("hidden");
    els.content.classList.add("hidden");
    CIPod.showError(els.errorBox, error);
  }

  function showWarnings(warnings) {
    if (!Array.isArray(warnings) || !warnings.length) {
      els.warningBox.classList.add("hidden");
      els.warningList.innerHTML = "";
      return;
    }
    els.warningList.innerHTML = warnings
      .map((warning) => `<li>${CIPod.escapeHtml(warning)}</li>`)
      .join("");
    els.warningBox.classList.remove("hidden");
  }

  function statPct(value) {
    return value === null || value === undefined
      ? "—"
      : CIPod.formatPct(value);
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
    const gradient = context.createLinearGradient(0, 0, 0, 430);
    gradient.addColorStop(0, color);
    gradient.addColorStop(1, "rgba(2, 6, 23, 0)");
    return gradient;
  }

  function chartOptions(range, mode) {
    const isRange = mode === "range";
    return {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      normalized: true,
      parsing: false,
      interaction: { mode: "nearest", axis: "x", intersect: false },
      layout: { padding: { top: 4, right: 8, bottom: 0, left: 0 } },
      scales: {
        x: {
          type: "time",
          min: Number(range.start) * 1000,
          max: Number(range.end) * 1000,
          time: {
            tooltipFormat: isRange ? "yyyy-MM-dd" : "yyyy-MM-dd HH:mm:ss",
            displayFormats: isRange
              ? { day: "MM-dd", month: "yyyy-MM" }
              : { minute: "HH:mm", hour: "HH:mm", day: "MM-dd" },
          },
          grid: { color: "rgba(148, 163, 184, 0.08)", drawTicks: false },
          border: { display: false },
          ticks: {
            color: "#64748b",
            font: { size: 10 },
            maxRotation: 0,
            autoSkip: true,
            maxTicksLimit: isRange ? 12 : 8,
            padding: 6,
          },
        },
        y: {
          beginAtZero: true,
          suggestedMax: 100,
          grace: "8%",
          grid: { color: "rgba(148, 163, 184, 0.08)", drawTicks: false },
          border: { display: false },
          ticks: {
            color: "#64748b",
            font: { size: 10 },
            padding: 6,
            callback: (value) => `${Number(value).toFixed(0)}%`,
          },
          title: {
            display: true,
            text: "requests / allocatable",
            color: "#475569",
            font: { size: 9 },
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
            padding: 12,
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
          callbacks: {
            title: (items) =>
              items && items.length
                ? isRange
                  ? CIPod.formatTime(items[0].parsed.x / 1000).slice(0, 10)
                  : CIPod.formatTime(items[0].parsed.x / 1000)
                : "",
            label: (context) =>
              `${context.dataset.label}: ${Number(context.parsed.y).toFixed(2)}%`,
          },
        },
      },
    };
  }

  function aboveThreshold(ctx, threshold) {
    if (threshold === null || threshold === undefined) return false;
    const limit = Number(threshold);
    if (!Number.isFinite(limit)) return false;
    return [ctx.p0, ctx.p1].some(
      (point) =>
        point &&
        point.parsed &&
        Number(point.parsed.y) > limit
    );
  }

  function seriesDataset(label, points, color, fillColor, threshold, tension) {
    return {
      label,
      data: points.map((point) => ({
        x: Number(point[0]) * 1000,
        y: Number(point[1]),
      })),
      borderColor: color,
      backgroundColor: (context) =>
        makeGradient(context.chart.ctx, fillColor),
      fill: true,
      borderWidth: 2,
      pointRadius: points.length === 1 ? 3 : 0,
      pointHitRadius: 8,
      tension,
      spanGaps: true,
      segment: {
        borderColor: (ctx) =>
          aboveThreshold(ctx, threshold) ? "#ef4444" : color,
        borderWidth: (ctx) =>
          aboveThreshold(ctx, threshold) ? 4 : 2,
      },
    };
  }

  function thresholdDataset(label, value, range, color, dash) {
    return {
      label,
      data: [
        { x: Number(range.start) * 1000, y: Number(value) },
        { x: Number(range.end) * 1000, y: Number(value) },
      ],
      borderColor: color,
      backgroundColor: "transparent",
      borderDash: dash,
      borderWidth: 1.2,
      pointRadius: 0,
      pointHitRadius: 0,
      fill: false,
      tension: 0,
    };
  }

  function makeDatasets(series, thresholds, range, mode) {
    const cpu = (series && series.cpu) || [];
    const memory = (series && series.memory) || [];
    const datasets = [];
    const tension = mode === "range" ? 0.12 : 0.18;
    if (cpu.length) {
      datasets.push(
        seriesDataset(
          "CPU",
          cpu,
          "#38bdf8",
          "rgba(56, 189, 248, 0.20)",
          thresholds && thresholds.cpu,
          tension
        )
      );
    }
    if (memory.length) {
      datasets.push(
        seriesDataset(
          "Memory",
          memory,
          "#a78bfa",
          "rgba(167, 139, 250, 0.18)",
          thresholds && thresholds.memory,
          tension
        )
      );
    }
    if (thresholds && thresholds.cpu !== null && thresholds.cpu !== undefined) {
      datasets.push(
        thresholdDataset(
          `CPU 阈值 ${Number(thresholds.cpu).toFixed(1)}%`,
          thresholds.cpu,
          range,
          "#fb7185",
          [6, 6]
        )
      );
    }
    if (
      thresholds &&
      thresholds.memory !== null &&
      thresholds.memory !== undefined
    ) {
      datasets.push(
        thresholdDataset(
          `Memory 阈值 ${Number(thresholds.memory).toFixed(1)}%`,
          thresholds.memory,
          range,
          "#f59e0b",
          [3, 5]
        )
      );
    }
    return datasets;
  }

  function destroyCharts() {
    if (state.dayChart) {
      state.dayChart.destroy();
      state.dayChart = null;
    }
    if (state.rangeMaxChart) {
      state.rangeMaxChart.destroy();
      state.rangeMaxChart = null;
    }
    if (state.rangeAvgChart) {
      state.rangeAvgChart.destroy();
      state.rangeAvgChart = null;
    }
  }

  function renderOneChart(canvas, empty, series, thresholds, range, mode, emptyMessage) {
    const hasData =
      ((series && series.cpu) || []).length ||
      ((series && series.memory) || []).length;
    if (!hasData) {
      setEmptyOverlay(empty, true, emptyMessage);
      return null;
    }
    if (!window.Chart) {
      setEmptyOverlay(empty, true, "图表库加载失败，请检查本地 Chart.js 资源");
      return null;
    }
    setEmptyOverlay(empty, false);
    try {
      return new window.Chart(canvas.getContext("2d"), {
        type: "line",
        data: {
          datasets: makeDatasets(series, thresholds, range, mode),
        },
        options: chartOptions(range, mode),
      });
    } catch (error) {
      console.error("watermark chart failed", error);
      setEmptyOverlay(empty, true, "图表渲染失败，请检查 Chart.js 与时间轴适配器");
      return null;
    }
  }

  function setAlertState(data) {
    const alert = data.alert || {};
    let text = "未启用";
    let tone = "text-slate-400";
    if (alert.enabled) {
      if (alert.last_state === "alarm") {
        text = "告警中";
        tone = "text-rose-300";
      } else if (alert.last_error) {
        text = "发送异常";
        tone = "text-orange-300";
      } else {
        text = "正常";
        tone = "text-emerald-300";
      }
    }
    els.alertState.textContent = text;
    els.alertState.className = `mt-1.5 text-sm font-medium ${tone}`;
  }

  function renderAgentStatus(agent) {
    if (!els.agentBanner) return;
    if (agent && agent.online) {
      els.agentBanner.classList.add("hidden");
      return;
    }
    els.agentBanner.classList.remove("hidden");
    if (els.agentLastHeartbeat) {
      els.agentLastHeartbeat.textContent = agent && agent.last_heartbeat_at
        ? `${CIPod.formatTime(agent.last_heartbeat_at)}（${(agent.age_seconds === null || agent.age_seconds === undefined ? "—" : agent.age_seconds)} 秒前）`
        : "尚未收到";
    }
  }

  function renderStats(data) {
    const thresholds = data.thresholds || {};
    if (data.mode === "range") {
      const dailyMax = (data.summary && data.summary.daily_max) || {};
      const dailyAvg = (data.summary && data.summary.daily_avg) || {};
      els.cpuPeak.textContent = statPct(dailyMax.cpu && dailyMax.cpu.peak);
      els.cpuAvg.textContent = statPct(dailyAvg.cpu && dailyAvg.cpu.avg);
      els.memoryPeak.textContent = statPct(
        dailyMax.memory && dailyMax.memory.peak
      );
      els.memoryAvg.textContent = statPct(
        dailyAvg.memory && dailyAvg.memory.avg
      );
      const daysWithData = (data.days || []).filter(
        (row) => row.data_source !== "none"
      ).length;
      els.count.textContent = `${daysWithData} / ${(data.days || []).length} 天`;
    } else {
      const summary = data.summary || {};
      els.cpuPeak.textContent = statPct(summary.cpu && summary.cpu.peak);
      els.cpuAvg.textContent = statPct(summary.cpu && summary.cpu.avg);
      els.memoryPeak.textContent = statPct(
        summary.memory && summary.memory.peak
      );
      els.memoryAvg.textContent = statPct(summary.memory && summary.memory.avg);
      els.count.textContent = `${data.sample_count || 0} 点`;
    }
    if (els.sampleInterval) {
      const seconds = Number(data.sample_interval_seconds);
      els.sampleInterval.value = Number.isFinite(seconds)
        ? String(Math.max(1, Math.round(seconds / 60)))
        : "10";
    }
    if (els.chartCpuThreshold) {
      els.chartCpuThreshold.value =
        thresholds.cpu === null || thresholds.cpu === undefined
          ? ""
          : String(thresholds.cpu);
    }
    if (els.chartMemoryThreshold) {
      els.chartMemoryThreshold.value =
        thresholds.memory === null || thresholds.memory === undefined
          ? ""
          : String(thresholds.memory);
    }
    setAlertState(data);
  }

  function render(data) {
    state.data = data;
    const range = data.range || {};
    if (els.startDate) {
      els.startDate.value = data.start_date || state.startDate;
    }
    if (els.endDate) {
      els.endDate.value = data.end_date || state.endDate;
    }
    els.rangeText.textContent = CIPod.formatRange(range.start, range.end);
    els.generatedAt.textContent = CIPod.formatTime(data.generated_at, {
      short: true,
    });
    renderStats(data);
    showWarnings(data.warnings);
    renderAgentStatus(data.agent);
    if (els.metricStyle) {
      const labels = {
        recording: "Recording Rule",
        "recording+raw": "Recording Rule + KSM 兜底",
        legacy: "KSM 旧版指标格式",
        new: "KSM 新版指标格式",
      };
      const sourceText =
        data.mode === "range"
          ? "数据库周期采样 · 日 Max / Avg"
          : "数据库周期采样";
      const styleText = labels[data.metric_style] || data.metric_style || "";
      els.metricStyle.textContent = [sourceText, styleText]
        .filter(Boolean)
        .join(" · ");
    }
    els.loadingState.classList.add("hidden");
    els.errorBox.classList.add("hidden");
    els.content.classList.remove("hidden");
    destroyCharts();

    const isRange = data.mode === "range";
    if (els.daySection) {
      els.daySection.classList.toggle("hidden", isRange);
    }
    if (els.rangeSection) {
      els.rangeSection.classList.toggle("hidden", !isRange);
      els.rangeSection.classList.toggle("grid", isRange);
    }
    if (isRange) {
      state.rangeMaxChart = renderOneChart(
        els.rangeMaxCanvas,
        els.rangeMaxEmpty,
        data.series_max,
        data.thresholds,
        range,
        "range",
        "所选范围没有日 Max 数据"
      );
      state.rangeAvgChart = renderOneChart(
        els.rangeAvgCanvas,
        els.rangeAvgEmpty,
        data.series_avg,
        data.thresholds,
        range,
        "range",
        "所选范围没有日 Avg 数据"
      );
    } else {
      state.dayChart = renderOneChart(
        els.dayCanvas,
        els.dayEmpty,
        data.series,
        data.thresholds,
        range,
        "day",
        "该日期没有周期采样数据"
      );
    }
    setBusy(false);
  }

  async function load() {
    const seq = ++state.requestSeq;
    if (state.controller) state.controller.abort();
    state.controller = new AbortController();
    state.startDate = els.startDate.value || state.startDate;
    state.endDate = els.endDate.value || state.endDate;
    if (state.endDate < state.startDate) {
      showError(new Error("结束日期不能早于开始日期。"));
      return;
    }
    hideError();
    setLoading(true);
    try {
      const data = await CIPod.apiGet(
        "/api/cluster_watermark",
        {
          start_date: state.startDate,
          end_date: state.endDate,
          cluster_id: state.clusterId,
        },
        state.controller.signal
      );
      if (seq !== state.requestSeq) return;
      render(data);
    } catch (error) {
      if (error && error.name === "AbortError") return;
      if (seq !== state.requestSeq) return;
      showError(error);
    } finally {
      if (seq === state.requestSeq) setBusy(false);
    }
  }

  function showSettingsMessage(text, tone) {
    if (!els.settingsMessage) return;
    els.settingsMessage.textContent = text || "";
    els.settingsMessage.className =
      tone === "error"
        ? "text-[11px] text-rose-300"
        : tone === "success"
          ? "text-[11px] text-emerald-300"
          : "text-[11px] text-slate-500";
  }

  async function saveWatermarkSettings(event) {
    event.preventDefault();
    const minutes = Number(els.sampleInterval.value);
    if (!Number.isFinite(minutes) || minutes < 1 || minutes > 1440) {
      showSettingsMessage("采样周期必须在 1~1440 分钟之间。", "error");
      return;
    }
    const cpuRaw = els.chartCpuThreshold.value.trim();
    const memoryRaw = els.chartMemoryThreshold.value.trim();
    CIPod.setBusy(els.settingsSave, true);
    showSettingsMessage("保存中…");
    try {
      await CIPod.apiPost(
        `/api/watermark_sample_settings?cluster_id=${encodeURIComponent(
          state.clusterId
        )}`,
        {
          interval_seconds: Math.round(minutes * 60),
          cpu_threshold_pct: cpuRaw === "" ? null : Number(cpuRaw),
          memory_threshold_pct: memoryRaw === "" ? null : Number(memoryRaw),
        }
      );
      showSettingsMessage("设置已保存，Agent 下一轮检查生效。", "success");
      await load();
    } catch (error) {
      showSettingsMessage(error.message || "保存设置失败。", "error");
    } finally {
      CIPod.setBusy(els.settingsSave, false);
    }
  }

  function init() {
    const today = localDateString(new Date());
    if (els.startDate) {
      els.startDate.value = state.startDate;
      els.startDate.max = today;
    }
    if (els.endDate) {
      els.endDate.value = state.endDate;
      els.endDate.max = today;
    }
    const clusterInput = document.getElementById("cluster-id");
    if (clusterInput && clusterInput.value) {
      state.clusterId = clusterInput.value;
    }
    if (window.Chart) {
      window.Chart.defaults.font.family =
        'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace';
      window.Chart.defaults.color = "#94a3b8";
      window.Chart.defaults.borderColor = "rgba(148, 163, 184, 0.12)";
    }
    els.loadBtn.addEventListener("click", load);
    els.retryBtn.addEventListener("click", load);
    if (els.startDate) {
      els.startDate.addEventListener("change", load);
    }
    if (els.endDate) {
      els.endDate.addEventListener("change", load);
    }
    if (els.settingsForm) {
      els.settingsForm.addEventListener("submit", saveWatermarkSettings);
    }
    load();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
