(function () {
  "use strict";

  const CIPod = window.CIPod;

  const state = {
    mode: "preset",
    hours: 1,
    start: null,
    end: null,
    data: null,
    categories: [],
    categoriesById: new Map(),
    requestSeq: 0,
    controller: null,
    clusterId: "",
    clustersKey: "",
  };

  const els = {
    presetButtons: document.getElementById("preset-buttons"),
    customRange: document.getElementById("custom-range"),
    customStart: document.getElementById("custom-start"),
    customEnd: document.getElementById("custom-end"),
    applyCustom: document.getElementById("apply-custom"),
    refreshBtn: document.getElementById("refresh-btn"),
    refreshIcon: document.getElementById("refresh-icon"),
    loadingBar: document.getElementById("loading-bar"),
    rangeText: document.getElementById("range-text"),
    clusterSelect: document.getElementById("cluster-select"),
    generatedAt: document.getElementById("generated-at"),
    totalCount: document.getElementById("total-count"),
    summaryCategories: document.getElementById("summary-categories"),
    categoryLegend: document.getElementById("category-legend"),
    categoryGroups: document.getElementById("category-groups"),
    errorBox: document.getElementById("error-box"),
    retryBtn: document.getElementById("retry-btn"),
    warningBox: document.getElementById("warning-box"),
    warningList: document.getElementById("warning-list"),
    agentBanner: document.getElementById("agent-offline-banner"),
    agentLastHeartbeat: document.getElementById("agent-last-heartbeat"),

    settingsBtn: document.getElementById("settings-btn"),
    settingsModal: document.getElementById("settings-modal"),
    settingsSave: document.getElementById("settings-save"),
    settingsMessage: document.getElementById("settings-message"),
    retentionDays: document.getElementById("retention-days"),
    retentionLabel: document.getElementById("retention-label"),

    categoriesBtn: document.getElementById("categories-btn"),
    categoriesModal: document.getElementById("categories-modal"),
    categoryList: document.getElementById("category-list"),
    categoryNew: document.getElementById("category-new"),
    categoryForm: document.getElementById("category-form"),
    categoryFormTitle: document.getElementById("category-form-title"),
    categoryId: document.getElementById("category-id"),
    categoryName: document.getElementById("category-name"),
    categoryCpu: document.getElementById("category-cpu"),
    categoryMemory: document.getElementById("category-memory"),
    categoryOperator: document.getElementById("category-operator"),
    categoryLogic: document.getElementById("category-logic"),
    categoryPriority: document.getElementById("category-priority"),
    categoryColor: document.getElementById("category-color"),
    categoryFallback: document.getElementById("category-fallback"),
    categoryMessage: document.getElementById("category-message"),
    categorySave: document.getElementById("category-save"),
    categoryReset: document.getElementById("category-reset"),
  };

  function presetRange(hours) {
    const end = CIPod.nowEpoch();
    return { start: end - hours * 3600, end };
  }

  function setPresetVisual(hours) {
    els.presetButtons.querySelectorAll(".preset-btn").forEach((button) => {
      button.classList.toggle(
        "is-active",
        Number(button.dataset.hours) === Number(hours)
      );
    });
    els.customRange.classList.toggle("is-active", hours === null);
  }

  function syncCustomInputs(start, end) {
    els.customStart.value = CIPod.toDatetimeLocal(start);
    els.customEnd.value = CIPod.toDatetimeLocal(end);
  }

  function setLoading(loading) {
    CIPod.setBusy(els.refreshBtn, loading);
    CIPod.setBusy(els.applyCustom, loading);
    els.refreshIcon.classList.toggle("animate-spin", loading);
    els.loadingBar.classList.toggle("hidden", !loading);
  }

  function hideError() {
    els.errorBox.classList.add("hidden");
  }

  function hideWarnings() {
    els.warningBox.classList.add("hidden");
    els.warningList.innerHTML = "";
  }

  function renderWarnings(warnings) {
    if (!Array.isArray(warnings) || warnings.length === 0) {
      hideWarnings();
      return;
    }
    els.warningList.innerHTML = warnings
      .map((warning) => `<li>• ${CIPod.escapeHtml(warning)}</li>`)
      .join("");
    els.warningBox.classList.remove("hidden");
  }

  function setTableMessage(body, text) {
    if (!body) return;
    body.innerHTML = `<tr><td colspan="10" class="px-4 py-12 text-center text-xs text-slate-500">${CIPod.escapeHtml(
      text
    )}</td></tr>`;
  }

  function showCategoryLoading() {
    if (!els.categoryGroups) return;
    els.categoryGroups.innerHTML =
      '<div class="rounded-2xl border border-white/5 bg-slate-950/50 px-4 py-10 text-center text-xs text-slate-500"><span class="inline-flex items-center gap-2"><span class="h-1.5 w-1.5 animate-pulse rounded-full bg-sky-400"></span>正在加载分类看板…</span></div>';
  }

  function showCategoryEmpty(text) {
    if (!els.categoryGroups) return;
    els.categoryGroups.innerHTML = `<div class="rounded-2xl border border-white/5 bg-slate-950/50 px-4 py-10 text-center text-xs text-slate-500">${CIPod.escapeHtml(
      text
    )}</div>`;
  }

  function detailUrlFor(pod, range) {
    let start = range.start;
    let end = range.end;
    if (pod.status === "finished" && pod.created_at && pod.ended_at) {
      start = pod.created_at;
      end = pod.ended_at;
    } else if (pod.status === "running") {
      start = pod.created_at || range.start;
      end = CIPod.nowEpoch();
    }
    return CIPod.detailUrl(
      pod.pod_name,
      pod.namespace,
      start,
      end,
      pod.uid,
      pod.cluster_id
    );
  }

  function renderRow(pod, range) {
    const detailUrl = detailUrlFor(pod, range);
    const endedCell =
      pod.status === "running"
        ? CIPod.status("running").html
        : `<span class="font-mono text-[11px] text-slate-400" title="${CIPod.escapeHtml(
            CIPod.formatTime(pod.ended_at)
          )}">${CIPod.escapeHtml(
            CIPod.formatTime(pod.ended_at, { short: true })
          )}</span>`;
    const createdTitle = CIPod.formatTime(pod.created_at);
    const dataBadge = CIPod.dataStatusBadge(pod.data_status);

    return `
      <tr class="group border-b border-white/[0.045] transition-colors hover:bg-white/[0.035]">
        <td class="px-3 py-2.5 align-top">
          <a href="${CIPod.escapeHtml(detailUrl)}"
             class="block max-w-[250px] truncate font-mono text-[11px] font-medium text-sky-300 transition hover:text-sky-200 hover:underline"
             title="${CIPod.escapeHtml(pod.pod_name)}">${CIPod.escapeHtml(
      pod.pod_name
    )}</a>
          <div class="mt-0.5 flex max-w-[250px] items-center gap-1.5">
            <span class="truncate text-[10px] text-slate-600" title="${CIPod.escapeHtml(
              pod.namespace
            )}">${CIPod.escapeHtml(pod.namespace)}</span>
            <span class="shrink-0 rounded border border-white/10 bg-white/5 px-1 text-[9px] text-slate-500">${CIPod.escapeHtml(
              pod.cluster_name || "—"
            )}</span>
            ${dataBadge}
          </div>
        </td>
        <td class="px-3 py-2.5 align-top">
          <div class="max-w-[180px] truncate text-[11px] text-slate-300" title="${CIPod.escapeHtml(
            pod.pipeline
          )}">${CIPod.escapeHtml(pod.pipeline || "—")}</div>
          <div class="mt-0.5 max-w-[180px] truncate font-mono text-[9px] text-slate-600" title="Build ID">${CIPod.escapeHtml(
            pod.build_id || "—"
          )}</div>
        </td>
        <td class="px-3 py-2.5 align-top">${CIPod.renderPct(
          pod.cpu_peak_pct
        )}<div class="mt-0.5 font-mono text-[9px] text-slate-600">${CIPod.escapeHtml(
          CIPod.formatCpu(pod.cpu_peak_cores)
        )}</div></td>
        <td class="px-3 py-2.5 align-top">${CIPod.renderPct(
          pod.memory_peak_pct
        )}<div class="mt-0.5 font-mono text-[9px] text-slate-600">${CIPod.escapeHtml(
          CIPod.formatBytes(pod.memory_peak_bytes)
        )}</div></td>
        <td class="px-3 py-2.5 align-top font-mono text-[11px] text-slate-300">${CIPod.escapeHtml(
          CIPod.formatCpu(pod.cpu_request_cores)
        )}</td>
        <td class="px-3 py-2.5 align-top font-mono text-[11px] text-slate-300">${CIPod.escapeHtml(
          CIPod.formatCpu(pod.cpu_limit_cores)
        )}</td>
        <td class="px-3 py-2.5 align-top font-mono text-[11px] text-slate-300">${CIPod.escapeHtml(
          CIPod.formatBytes(pod.memory_request_bytes)
        )}</td>
        <td class="px-3 py-2.5 align-top font-mono text-[11px] text-slate-300">${CIPod.escapeHtml(
          CIPod.formatBytes(pod.memory_limit_bytes)
        )}</td>
        <td class="px-3 py-2.5 align-top">
          <span class="font-mono text-[11px] text-slate-400" title="${CIPod.escapeHtml(
            createdTitle
          )}">${CIPod.escapeHtml(
      CIPod.formatTime(pod.created_at, { short: true })
    )}</span>
        </td>
        <td class="px-3 py-2.5 align-top">${endedCell}</td>
      </tr>`;
  }

  function categoryHeaderMeta(category) {
    if (category.key === "__uncategorized__") return "";
    const fallback = category.is_fallback
      ? '<span class="rounded border border-white/10 bg-white/5 px-1.5 py-0.5 text-[9px] text-slate-400">兜底</span>'
      : "";
    return `${fallback}<span class="text-[9px] text-slate-600">优先级 ${CIPod.escapeHtml(
      category.priority == null ? "—" : category.priority
    )}</span>`;
  }

  function renderCategoryGroup(category, range) {
    const color = /^#[0-9a-fA-F]{6}$/.test(category.color || "")
      ? category.color
      : "#64748b";
    const pods = Array.isArray(category.pods) ? category.pods : [];
    const detailUrl = CIPod.categoryUrl(
      category.key,
      range.start,
      range.end,
      state.clusterId
    );
    const rows = pods.length
      ? pods.map((pod) => renderRow(pod, range)).join("")
      : `<tr><td colspan="10" class="px-4 py-10 text-center text-xs text-slate-500">当前时间窗口没有「${CIPod.escapeHtml(
          category.name
        )}」Pod</td></tr>`;

    return `
      <article class="category-card relative overflow-hidden rounded-2xl border bg-slate-950/60 shadow-2xl shadow-black/10" style="--cat-color:${CIPod.escapeHtml(
        color
      )}">
        <div class="category-topline absolute inset-x-0 top-0 h-px"></div>
        <header class="flex items-start justify-between gap-3 px-4 pb-3 pt-4 sm:px-5">
          <div class="flex items-start gap-3">
            <div class="category-icon mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border">
              <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                <path d="M4 19V9m5 10V5m5 14v-7m5 7V3" stroke-linecap="round"/>
              </svg>
            </div>
            <div>
              <div class="flex flex-wrap items-center gap-2">
                <h2 class="text-sm font-semibold text-white">
                  <a href="${CIPod.escapeHtml(detailUrl)}" class="transition hover:text-sky-200 hover:underline" title="查看分类详情">${CIPod.escapeHtml(
                    category.name
                  )}</a>
                </h2>
                ${categoryHeaderMeta(category)}
                <a href="${CIPod.escapeHtml(detailUrl)}" class="text-[9px] text-sky-400/80 transition hover:text-sky-300">查看详情 →</a>
              </div>
              <p class="category-rule mt-1 text-[11px]">${CIPod.escapeHtml(
                category.rule_text || ""
              )}</p>
            </div>
          </div>
          <span class="category-count rounded-full border px-2.5 py-1 font-mono text-xs font-semibold"><span>${pods.length}</span> Pods</span>
        </header>
        <div class="table-wrap mx-3 mb-3 rounded-xl border border-white/5 sm:mx-4 sm:mb-4">
          <table class="w-full min-w-[1320px] border-collapse text-left text-xs">
            <thead class="text-[10px] uppercase tracking-wider text-slate-500">
              <tr class="border-b border-white/10">
                <th scope="col" class="px-3 py-2.5 font-medium">Pod 名称</th>
                <th scope="col" class="px-3 py-2.5 font-medium">归属流水线</th>
                <th scope="col" class="px-3 py-2.5 font-medium">CPU 峰值</th>
                <th scope="col" class="px-3 py-2.5 font-medium">Memory 峰值</th>
                <th scope="col" class="px-3 py-2.5 font-medium">CPU request</th>
                <th scope="col" class="px-3 py-2.5 font-medium">CPU limit</th>
                <th scope="col" class="px-3 py-2.5 font-medium">Memory request</th>
                <th scope="col" class="px-3 py-2.5 font-medium">Memory limit</th>
                <th scope="col" class="px-3 py-2.5 font-medium">创建时间</th>
                <th scope="col" class="px-3 py-2.5 font-medium">结束时间</th>
              </tr>
            </thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </article>`;
  }

  function renderCategoryLegend(categories) {
    if (!els.categoryLegend) return;
    els.categoryLegend.innerHTML = categories
      .map((category) => {
        const color = /^#[0-9a-fA-F]{6}$/.test(category.color || "")
          ? category.color
          : "#64748b";
        return `<span class="category-legend-item inline-flex items-center gap-1.5" style="--cat-color:${CIPod.escapeHtml(
          color
        )}"><span class="category-dot h-1.5 w-1.5 rounded-full"></span>${CIPod.escapeHtml(
          category.name
        )}<span class="font-mono text-slate-600">${category.count || 0}</span></span>`;
      })
      .join("");
  }

  function renderSummaryCategories(categories) {
    if (!els.summaryCategories) return;
    els.summaryCategories.innerHTML = categories
      .map((category) => {
        const color = /^#[0-9a-fA-F]{6}$/.test(category.color || "")
          ? category.color
          : "#64748b";
        return `<span class="category-legend-item inline-flex items-center gap-1.5" style="--cat-color:${CIPod.escapeHtml(
          color
        )}"><span class="category-dot h-1.5 w-1.5 rounded-full"></span>${CIPod.escapeHtml(
          category.name
        )} <span class="font-mono font-semibold">${category.count || 0}</span></span>`;
      })
      .join("");
  }

  function renderAgentStatus(agent) {
    if (!els.agentBanner) return;
    const online = Boolean(agent && agent.online);
    if (online) {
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

  function renderClusters(clusters) {
    if (!els.clusterSelect) return;
    const list = Array.isArray(clusters) ? clusters : [];
    const key = list
      .map((cluster) => `${cluster.id}:${cluster.name}:${cluster.is_default}`)
      .join("|");
    if (key !== state.clustersKey || !list.length) {
      state.clustersKey = key;
      els.clusterSelect.innerHTML = list.length
        ? list
            .map(
              (cluster) =>
                `<option value="${cluster.id}">${CIPod.escapeHtml(
                  cluster.name
                )}${cluster.is_default ? "（默认）" : ""}</option>`
            )
            .join("")
        : '<option value="">没有可访问的集群</option>';
    }
    const ids = list.map((cluster) => String(cluster.id));
    if (!ids.includes(String(state.clusterId))) {
      const defaultCluster =
        list.find((cluster) => cluster.is_default) || list[0];
      state.clusterId = defaultCluster ? String(defaultCluster.id) : "";
    }
    els.clusterSelect.value = state.clusterId;
  }

  function clusterScopedUrl(path, clusterId) {
    const url = new URL(path, window.location.origin);
    if (clusterId) url.searchParams.set("cluster_id", clusterId);
    return url.pathname + url.search;
  }

  function updateClusterNavLinks() {
    document.querySelectorAll("[data-cluster-nav]").forEach((link) => {
      link.setAttribute(
        "href",
        clusterScopedUrl(link.dataset.clusterNav, state.clusterId)
      );
    });
  }

  function syncClusterUrl() {
    const url = new URL(window.location.href);
    if (state.clusterId) {
      url.searchParams.set("cluster_id", state.clusterId);
    } else {
      url.searchParams.delete("cluster_id");
    }
    window.history.replaceState(
      null,
      "",
      `${url.pathname}${url.search}${url.hash}`
    );
  }

  function render(data) {
    const categories = Array.isArray(data.categories) ? data.categories : [];
    const range = data.range || {};
    state.categories = categories;
    if (data.selected_cluster_id) {
      state.clusterId = String(data.selected_cluster_id);
    }

    els.totalCount.textContent = String((data.counts && data.counts.total) || 0);
    els.rangeText.textContent = CIPod.formatRange(range.start, range.end);
    els.generatedAt.textContent = CIPod.formatTime(data.generated_at, {
      short: true,
    });
    renderWarnings(data.warnings);
    renderAgentStatus(data.agent);
    renderClusters(data.clusters);
    updateClusterNavLinks();
    syncClusterUrl();
    renderCategoryLegend(categories);
    renderSummaryCategories(categories);

    if (!categories.length) {
      showCategoryEmpty("当前没有分类规则，也未出现未分类 Pod。请点击右上角「分类规则」创建。");
      return;
    }
    els.categoryGroups.innerHTML = categories
      .map((category) => renderCategoryGroup(category, range))
      .join("");
  }

  async function load(range) {
    if (!range) return;
    const seq = ++state.requestSeq;
    if (state.controller) state.controller.abort();
    state.controller = new AbortController();

    state.start = range.start;
    state.end = range.end;
    hideError();
    if (!state.data) showCategoryLoading();
    setLoading(true);

    try {
      const data = await CIPod.apiGet(
        "/api/pod_summary",
        {
          start: range.start,
          end: range.end,
          cluster_id: state.clusterId,
        },
        state.controller.signal
      );
      if (seq !== state.requestSeq) return;
      state.data = data;
      render(data);
    } catch (error) {
      if (error && error.name === "AbortError") return;
      if (seq !== state.requestSeq) return;
      CIPod.showError(els.errorBox, error);
      renderWarnings([]);
      if (!state.data) showCategoryEmpty("加载失败，请重试");
    } finally {
      if (seq === state.requestSeq) setLoading(false);
    }
  }

  function reloadCurrentSummary() {
    if (state.start && state.end) {
      load({ start: state.start, end: state.end });
    }
  }

  function applyPreset(hours) {
    state.mode = "preset";
    state.hours = hours;
    setPresetVisual(hours);
    const range = presetRange(hours);
    syncCustomInputs(range.start, range.end);
    load(range);
  }

  function applyCustom() {
    const start = CIPod.fromDatetimeLocal(els.customStart.value);
    const end = CIPod.fromDatetimeLocal(els.customEnd.value);
    if (start === null || end === null) {
      CIPod.showError(
        els.errorBox,
        new Error("请填写完整的自定义开始时间和结束时间。")
      );
      return;
    }
    if (end <= start) {
      CIPod.showError(
        els.errorBox,
        new Error("自定义结束时间必须大于开始时间。")
      );
      return;
    }
    state.mode = "custom";
    setPresetVisual(null);
    load({ start, end });
  }

  function refresh() {
    if (state.mode === "preset") {
      applyPreset(state.hours);
      return;
    }
    applyCustom();
  }

  // ---------------------------------------------------------------------
  // Retention settings
  // ---------------------------------------------------------------------
  function setRetentionLabel(days) {
    if (els.retentionLabel) els.retentionLabel.textContent = String(days);
  }

  function showSettingsMessage(text, tone) {
    if (!els.settingsMessage) return;
    els.settingsMessage.classList.remove(
      "hidden",
      "border-emerald-400/20",
      "bg-emerald-400/10",
      "text-emerald-300",
      "border-rose-400/20",
      "bg-rose-400/10",
      "text-rose-300"
    );
    if (tone === "error") {
      els.settingsMessage.classList.add(
        "border-rose-400/20",
        "bg-rose-400/10",
        "text-rose-300"
      );
    } else {
      els.settingsMessage.classList.add(
        "border-emerald-400/20",
        "bg-emerald-400/10",
        "text-emerald-300"
      );
    }
    els.settingsMessage.textContent = text;
  }

  function openSettings() {
    if (!els.settingsModal) return;
    closeCategories();
    els.settingsModal.classList.remove("hidden");
    els.settingsModal.classList.add("flex");
    document.body.classList.add("overflow-hidden");
    if (els.settingsMessage) els.settingsMessage.classList.add("hidden");
    loadSettings(true);
    window.setTimeout(() => {
      if (els.retentionDays) els.retentionDays.focus();
    }, 30);
  }

  function closeSettings() {
    if (!els.settingsModal) return;
    els.settingsModal.classList.add("hidden");
    els.settingsModal.classList.remove("flex");
    document.body.classList.remove("overflow-hidden");
  }

  async function loadSettings(showErrors) {
    try {
      const data = await CIPod.apiGet("/api/settings");
      setRetentionLabel(data.retention_days);
      if (els.retentionDays) {
        els.retentionDays.value = String(data.retention_days);
        els.retentionDays.min = String(data.min_days || 1);
        els.retentionDays.max = String(data.max_days || 3650);
      }
    } catch (error) {
      if (showErrors) {
        showSettingsMessage(error.message || "读取保留设置失败", "error");
      }
    }
  }

  async function saveSettings() {
    const days = Number(els.retentionDays.value);
    if (!Number.isInteger(days) || days < 1 || days > 3650) {
      showSettingsMessage("保留天数必须是 1~3650 的整数。", "error");
      return;
    }
    CIPod.setBusy(els.settingsSave, true);
    try {
      const payload = await CIPod.apiPost("/api/settings", {
        retention_days: days,
      });
      setRetentionLabel(payload.data.retention_days);
      showSettingsMessage(
        payload.message || "保留时间已更新，后台将在下个清理周期生效。",
        "success"
      );
    } catch (error) {
      showSettingsMessage(error.message || "保存失败", "error");
    } finally {
      CIPod.setBusy(els.settingsSave, false);
    }
  }

  // ---------------------------------------------------------------------
  // Category management
  // ---------------------------------------------------------------------
  function showCategoryMessage(text, tone) {
    if (!els.categoryMessage) return;
    els.categoryMessage.classList.remove(
      "hidden",
      "border-emerald-400/20",
      "bg-emerald-400/10",
      "text-emerald-300",
      "border-rose-400/20",
      "bg-rose-400/10",
      "text-rose-300"
    );
    els.categoryMessage.classList.add(
      tone === "error"
        ? "border-rose-400/20"
        : "border-emerald-400/20"
    );
    els.categoryMessage.classList.add(
      tone === "error" ? "bg-rose-400/10" : "bg-emerald-400/10"
    );
    els.categoryMessage.classList.add(
      tone === "error" ? "text-rose-300" : "text-emerald-300"
    );
    els.categoryMessage.textContent = text;
  }

  function resetCategoryForm() {
    if (!els.categoryForm) return;
    els.categoryForm.reset();
    els.categoryId.value = "";
    els.categoryFormTitle.textContent = "新建分类";
    els.categoryPriority.value = "100";
    els.categoryColor.value = "#38bdf8";
    if (els.categoryMessage) els.categoryMessage.classList.add("hidden");
  }

  function fillCategoryForm(category) {
    els.categoryId.value = String(category.id);
    els.categoryName.value = category.name || "";
    els.categoryCpu.value =
      category.cpu_threshold_pct === null ||
      category.cpu_threshold_pct === undefined
        ? ""
        : String(category.cpu_threshold_pct);
    els.categoryMemory.value =
      category.memory_threshold_pct === null ||
      category.memory_threshold_pct === undefined
        ? ""
        : String(category.memory_threshold_pct);
    els.categoryOperator.value = category.operator || "gte";
    els.categoryLogic.value = category.logic || "any";
    els.categoryPriority.value = String(
      category.priority === null || category.priority === undefined
        ? 100
        : category.priority
    );
    els.categoryColor.value = category.color || "#38bdf8";
    els.categoryFallback.checked = Boolean(category.is_fallback);
    els.categoryFormTitle.textContent = `编辑分类：${category.name}`;
    if (els.categoryMessage) els.categoryMessage.classList.add("hidden");
    els.categoryName.focus();
  }

  function renderCategoryList(categories) {
    state.categories = categories;
    state.categoriesById = new Map(
      categories.map((category) => [String(category.id), category])
    );
    if (!categories.length) {
      els.categoryList.innerHTML =
        '<p class="rounded-lg border border-dashed border-white/10 px-3 py-6 text-center text-xs text-slate-500">还没有分类规则，请在右侧创建。</p>';
      return;
    }
    els.categoryList.innerHTML = categories
      .map((category) => {
        const color = /^#[0-9a-fA-F]{6}$/.test(category.color || "")
          ? category.color
          : "#64748b";
        const fallback = category.is_fallback
          ? '<span class="rounded border border-white/10 bg-white/5 px-1.5 py-0.5 text-[9px] text-slate-400">兜底</span>'
          : "";
        return `<div class="rounded-xl border border-white/5 bg-white/[0.02] p-3" style="--cat-color:${CIPod.escapeHtml(
          color
        )}">
          <div class="flex items-start gap-2.5">
            <span class="category-dot mt-1.5 h-2 w-2 shrink-0 rounded-full"></span>
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-2">
                <p class="truncate text-xs font-medium text-slate-200">${CIPod.escapeHtml(
                  category.name
                )}</p>
                ${fallback}
                <span class="text-[9px] text-slate-600">优先级 ${CIPod.escapeHtml(
                  category.priority
                )}</span>
              </div>
              <p class="category-rule mt-1 text-[10px]">${CIPod.escapeHtml(
                category.rule_text || ""
              )}</p>
            </div>
            <div class="flex shrink-0 gap-1">
              <button type="button" data-category-edit="${category.id}" class="rounded border border-white/10 px-2 py-1 text-[10px] text-slate-400 transition hover:bg-white/5 hover:text-white">编辑</button>
              <button type="button" data-category-delete="${category.id}" class="rounded border border-rose-400/20 px-2 py-1 text-[10px] text-rose-300 transition hover:bg-rose-400/10">删除</button>
            </div>
          </div>
        </div>`;
      })
      .join("");
  }

  async function loadCategoryList(showErrors) {
    try {
      const data = await CIPod.apiGet("/api/categories");
      renderCategoryList(Array.isArray(data.categories) ? data.categories : []);
    } catch (error) {
      if (showErrors) showCategoryMessage(error.message || "读取分类失败", "error");
      els.categoryList.innerHTML =
        '<p class="text-xs text-rose-300">读取分类失败，请稍后重试。</p>';
    }
  }

  function openCategories() {
    if (!els.categoriesModal) return;
    closeSettings();
    els.categoriesModal.classList.remove("hidden");
    els.categoriesModal.classList.add("flex");
    document.body.classList.add("overflow-hidden");
    resetCategoryForm();
    loadCategoryList(true);
  }

  function closeCategories() {
    if (!els.categoriesModal) return;
    els.categoriesModal.classList.add("hidden");
    els.categoriesModal.classList.remove("flex");
    document.body.classList.remove("overflow-hidden");
  }

  function categoryPayload() {
    const cpuRaw = els.categoryCpu.value.trim();
    const memoryRaw = els.categoryMemory.value.trim();
    const name = els.categoryName.value.trim();
    const fallback = els.categoryFallback.checked;
    if (!name) throw new Error("分类名称不能为空。");
    if (!fallback && !cpuRaw && !memoryRaw) {
      throw new Error("普通分类至少填写一个 CPU 或 Memory 阈值。");
    }
    const priorityRaw = els.categoryPriority.value.trim();
    return {
      name,
      cpu_threshold_pct: cpuRaw === "" ? null : Number(cpuRaw),
      memory_threshold_pct: memoryRaw === "" ? null : Number(memoryRaw),
      operator: els.categoryOperator.value,
      logic: els.categoryLogic.value,
      priority: priorityRaw === "" ? 100 : Number(priorityRaw),
      color: els.categoryColor.value,
      is_fallback: fallback,
    };
  }

  async function saveCategory(event) {
    if (event) event.preventDefault();
    let payload;
    try {
      payload = categoryPayload();
    } catch (error) {
      showCategoryMessage(error.message, "error");
      return;
    }
    const categoryId = els.categoryId.value;
    CIPod.setBusy(els.categorySave, true);
    try {
      const response = categoryId
        ? await CIPod.apiPut(`/api/categories/${categoryId}`, payload)
        : await CIPod.apiPost("/api/categories", payload);
      renderCategoryList(
        (response.data && response.data.categories) || state.categories
      );
      resetCategoryForm();
      showCategoryMessage(response.message || "分类已保存。", "success");
      reloadCurrentSummary();
    } catch (error) {
      showCategoryMessage(error.message || "保存分类失败", "error");
    } finally {
      CIPod.setBusy(els.categorySave, false);
    }
  }

  async function deleteCategory(categoryId) {
    const category = state.categoriesById.get(String(categoryId));
    if (!category) return;
    if (
      !window.confirm(
        `确认删除分类「${category.name}」？已有 Pod 会按剩余规则重新分类。`
      )
    ) {
      return;
    }
    try {
      const response = await CIPod.apiDelete(`/api/categories/${categoryId}`);
      renderCategoryList(
        (response.data && response.data.categories) || state.categories
      );
      resetCategoryForm();
      showCategoryMessage(response.message || "分类已删除。", "success");
      reloadCurrentSummary();
    } catch (error) {
      showCategoryMessage(error.message || "删除分类失败", "error");
    }
  }

  function bindEvents() {
    els.presetButtons.addEventListener("click", (event) => {
      const button = event.target.closest("[data-hours]");
      if (!button) return;
      applyPreset(Number(button.dataset.hours));
    });

    els.applyCustom.addEventListener("click", applyCustom);
    els.refreshBtn.addEventListener("click", refresh);
    if (els.clusterSelect) {
      els.clusterSelect.addEventListener("change", () => {
        state.clusterId = els.clusterSelect.value;
        updateClusterNavLinks();
        syncClusterUrl();
        reloadCurrentSummary();
      });
    }
    els.retryBtn.addEventListener("click", refresh);

    [els.customStart, els.customEnd].forEach((input) => {
      input.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          applyCustom();
        }
      });
    });

    if (els.settingsBtn) els.settingsBtn.addEventListener("click", openSettings);
    document.querySelectorAll("[data-settings-close]").forEach((button) => {
      button.addEventListener("click", closeSettings);
    });
    if (els.settingsSave) els.settingsSave.addEventListener("click", saveSettings);
    if (els.retentionDays) {
      els.retentionDays.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          saveSettings();
        }
      });
    }

    if (els.categoriesBtn) {
      els.categoriesBtn.addEventListener("click", openCategories);
    }
    document.querySelectorAll("[data-categories-close]").forEach((button) => {
      button.addEventListener("click", closeCategories);
    });
    if (els.categoryNew) els.categoryNew.addEventListener("click", resetCategoryForm);
    if (els.categoryReset) els.categoryReset.addEventListener("click", resetCategoryForm);
    if (els.categoryForm) els.categoryForm.addEventListener("submit", saveCategory);
    if (els.categoryList) {
      els.categoryList.addEventListener("click", (event) => {
        const editBtn = event.target.closest("[data-category-edit]");
        if (editBtn) {
          const category = state.categoriesById.get(editBtn.dataset.categoryEdit);
          if (category) fillCategoryForm(category);
          return;
        }
        const deleteBtn = event.target.closest("[data-category-delete]");
        if (deleteBtn) {
          deleteCategory(deleteBtn.dataset.categoryDelete);
        }
      });
    }

    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      if (els.categoriesModal && !els.categoriesModal.classList.contains("hidden")) {
        closeCategories();
      } else if (
        els.settingsModal &&
        !els.settingsModal.classList.contains("hidden")
      ) {
        closeSettings();
      }
    });
  }

  function init() {
    bindEvents();
    const initialQuery = new URLSearchParams(window.location.search);
    state.clusterId = initialQuery.get("cluster_id") || "";
    updateClusterNavLinks();
    const initial = presetRange(state.hours);
    syncCustomInputs(initial.start, initial.end);
    setPresetVisual(state.hours);
    els.rangeText.textContent = CIPod.formatRange(initial.start, initial.end);
    loadSettings(false);
    load(initial);
    const query = new URLSearchParams(window.location.search);
    if (query.get("settings") === "open") {
      window.setTimeout(openSettings, 150);
    }
    if (query.get("categories") === "open") {
      window.setTimeout(openCategories, 150);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
