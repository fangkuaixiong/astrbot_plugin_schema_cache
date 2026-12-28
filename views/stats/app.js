const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;

const $ = (id) => document.getElementById(id);
const fmt = (v) => (Number(v) || 0).toLocaleString();

function humanSeconds(sec) {
  const s = Number(sec) || 0;
  if (s < 60) return s.toFixed(1) + " 秒";
  if (s < 3600) return (s / 60).toFixed(1) + " 分钟";
  return (s / 3600).toFixed(2) + " 小时";
}

function esc(v) {
  return String(v == null ? "" : v).replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

async function ensureBridge() {
  if (!bridge) throw new Error("插件页面桥接尚未就绪，请从 AstrBot WebUI 进入");
  if (typeof bridge.ready === "function") await bridge.ready();
}

async function apiGet(path) {
  await ensureBridge();
  return bridge.apiGet(path);
}

async function apiPost(path, body) {
  await ensureBridge();
  return bridge.apiPost(path, body || {});
}

// ---------------- 缓存统计 ----------------
function render(d) {
  const on = !!d.applied && !!d.enabled;
  const st = $("status");
  st.textContent = on ? "缓存运行中" : (d.enabled ? "未接管校验入口" : "已在配置中关闭");
  st.className = "status" + (on ? "" : " off");

  $("saved").textContent = humanSeconds(d.saved_seconds);
  $("hits").textContent = fmt(d.hits);
  $("misses").textContent = fmt(d.misses);
  $("rate").textContent = (Number(d.hit_rate) || 0) + "%";
  $("bar").style.width = Math.max(0, Math.min(100, Number(d.hit_rate) || 0)) + "%";
  $("size").textContent = fmt(d.cache_size) + " / " + fmt(d.cache_max);
  $("native").textContent = (Number(d.avg_native_ms) || 0) + " ms";
  $("failed").textContent = fmt(d.failed);

  const sf = d.single_flight || {};
  $("pending").textContent = fmt(sf.pending) + " / " + fmt(sf.pending_max);
  $("singleflight").textContent = fmt(sf.timeouts) + " / " + fmt(sf.bypassed);
  $("foot").textContent =
    `版本 ${d.version} · 累计校验 ${fmt(d.total)} 次 · ` +
    `命中率 = 命中 / (命中 + 未命中)，校验失败单独统计 · 数据为运行期实时统计`;

  const m = d.measure || {};
  const panel = $("measure-panel");
  panel.hidden = !m.enabled;
  if (m.enabled) {
    const key = m.key || {};
    const lock = m.lock || {};
    const num = (v) => Number(v) || 0;
    $("measure-note").textContent = `每 ${fmt(m.sample_every || 1)} 次请求采样一次；键计算和锁耗时为采样统计。`;
    $("m-key").textContent = `${fmt(key.count)} 次 / ${num(key.avg_us).toFixed(2)} µs`;
    $("m-key-max").textContent = `${num(key.max_us).toFixed(2)} µs`;
    $("m-lock").textContent = `${num(lock.wait_avg_us).toFixed(2)} / ${num(lock.hold_avg_us).toFixed(2)} µs`;
    $("m-lock-max").textContent = `${num(lock.wait_max_us).toFixed(2)} / ${num(lock.hold_max_us).toFixed(2)} µs`;
    $("m-evict-fallback").textContent = `${fmt(m.evicted)} / ${fmt(m.fallback)}`;
    $("m-once").textContent = fmt(m.once_schema_evicted);
    $("m-tracked").textContent = fmt(m.tracked_schema_count);
    $("m-hot").textContent = `${fmt(m.hot_buckets)} / ${fmt(m.hot_heap)}`;

    const list = $("m-prefixes");
    list.replaceChildren();
    const prefixes = Array.isArray(m.top_prefixes) ? m.top_prefixes : [];
    if (!prefixes.length) {
      const li = document.createElement("li");
      li.textContent = "暂无采样命中数据";
      list.appendChild(li);
    } else {
      for (const item of prefixes) {
        const li = document.createElement("li");
        li.textContent = `${item.prefix || ""} · ${fmt(item.hits)} 次采样命中`;
        list.appendChild(li);
      }
    }
  }
}

let loading = false;

async function loadStats(silent = false) {
  if (loading) return;
  const btn = $("refresh");
  loading = true;
  if (!silent) {
    btn.disabled = true;
    btn.classList.add("is-loading");
  }
  try {
    await ensureBridge();
    const data = await bridge.apiGet("stats");
    render(data);
  } catch (e) {
    $("status").textContent = "读取失败：" + (e && e.message ? e.message : e);
    $("status").className = "status off";
  } finally {
    loading = false;
    btn.disabled = false;
    btn.classList.remove("is-loading");
  }
}

// ---------------- 页面切换 ----------------
let currentView = "stats";

function setView(view, initial = false) {
  const target = view === "settings" ? "settings" : "stats";
  if (!initial && target === currentView) return;
  currentView = target;
  const settingsView = target === "settings";
  document.body.classList.toggle("view-settings", settingsView);
  $("view-stats").hidden = settingsView;
  $("view-settings").hidden = !settingsView;
  $("crumbPage").textContent = settingsView ? "缓存设置" : "缓存统计";
  document.title = "ToolSchema 校验缓存 · " + $("crumbPage").textContent;
  document.querySelectorAll(".tab").forEach((btn) => {
    const active = btn.dataset.view === target;
    btn.classList.toggle("on", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
    btn.tabIndex = active ? 0 : -1;
  });
  if (settingsView) {
    if (!configLoaded && !configLoading) loadSettings();
  } else {
    loadStats();
  }
  if (!initial) window.scrollTo({ top: 0, behavior: "smooth" });
}

// ---------------- 缓存设置 ----------------
const FALLBACK_DEFAULTS = {
  enabled: true,
  cache_max: 2048,
  experimental_single_flight: true,
  experimental_hot_schema_protection: true,
  native_sample_rate: 1,
  self_test_delay: 3,
  measure_enabled: false,
  measure_sample: 1000,
  experimental_enabled: false,
  experimental_performance_sampling: false,
  experimental_adaptive_cache: false,
  experimental_debug_logging: false,
};

const FALLBACK_SCHEMA = {
  enabled: { description: "启用缓存", type: "bool", default: true },
  cache_max: { description: "缓存条目上限", type: "int", default: 2048, minimum: 64, maximum: 65536 },
  experimental_single_flight: { description: "同 Schema 并发去重（稳定功能）", type: "bool", default: true },
  experimental_hot_schema_protection: { description: "高频 Schema 保护（稳定功能）", type: "bool", default: true },
  native_sample_rate: { description: "原生校验耗时采样率", type: "int", default: 1, minimum: 1, maximum: 100000 },
  self_test_delay: { description: "启动自检延迟（秒）", type: "int", default: 3, minimum: 0, maximum: 300 },
  measure_enabled: { description: "启用性能测量诊断", type: "bool", default: false },
  measure_sample: { description: "诊断采样率", type: "int", default: 1000, minimum: 1, maximum: 100000 },
  experimental_enabled: { description: "实验性功能总开关", type: "bool", default: false },
  experimental_performance_sampling: { description: "实验 2：缓存性能采样", type: "bool", default: false },
  experimental_adaptive_cache: { description: "实验 3：动态缓存容量", type: "bool", default: false },
  experimental_debug_logging: { description: "实验 5：缓存诊断日志", type: "bool", default: false },
};

const BOOL_KEYS = new Set(Object.keys(FALLBACK_DEFAULTS).filter((k) => typeof FALLBACK_DEFAULTS[k] === "boolean"));

const FIELD_META = {
  cache_max: { unit: "条" },
  native_sample_rate: { unit: "次 / 样本" },
  self_test_delay: { unit: "秒" },
  measure_sample: { unit: "次 / 样本" },
};

const SETTINGS_GROUPS = [
  {
    id: "core",
    eyebrow: "CORE ENGINE",
    title: "基础运行",
    desc: "缓存总开关与容量上限，决定是否接管校验入口，以及最多保留多少条 Schema。",
    keys: ["enabled", "cache_max"],
  },
  {
    id: "stable",
    eyebrow: "STABLE ENHANCEMENTS",
    title: "稳定增强",
    desc: "已默认开启的两项稳定功能，可按需独立关闭；不依赖实验性功能总开关。",
    keys: ["experimental_single_flight", "experimental_hot_schema_protection"],
  },
  {
    id: "perf",
    eyebrow: "PERFORMANCE & DIAGNOSTICS",
    title: "性能与诊断",
    desc: "控制原生耗时采样、启动自检，以及按需开启的性能测量诊断（与实验功能互斥）。",
    keys: ["native_sample_rate", "self_test_delay", "measure_enabled", "measure_sample"],
  },
  {
    id: "experimental",
    eyebrow: "EXPERIMENTS",
    title: "实验功能",
    desc: "由实验总开关统一管理；关闭总开关时子功能暂停，但会保留各自的开关值。",
    keys: ["experimental_enabled", "experimental_performance_sampling", "experimental_adaptive_cache", "experimental_debug_logging"],
  },
];

const GROUP_ICONS = {
  core: '<svg viewBox="0 0 24 24" aria-hidden="true"><ellipse cx="12" cy="5" rx="7.5" ry="3"/><path d="M4.5 5v7c0 1.7 3.4 3 7.5 3s7.5-1.3 7.5-3V5"/><path d="M4.5 12v7c0 1.7 3.4 3 7.5 3s7.5-1.3 7.5-3v-7"/></svg>',
  stable: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3 9 5-9 5-9-5z"/><path d="m3 12 9 5 9-5M3 16l9 5 9-5"/></svg>',
  perf: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 18a8 8 0 1 1 16 0"/><path d="m12 14 4-4"/><circle cx="12" cy="14" r="1.6"/></svg>',
  experimental: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 3h6M10 3v6l-5 8.5A1.5 1.5 0 0 0 6.3 20h11.4a1.5 1.5 0 0 0 1.3-2.5L14 9V3"/><path d="M8 15h8"/></svg>',
};

let configLoaded = false;
let configLoading = false;
let settingsSchema = {};
let settingsDefaults = { ...FALLBACK_DEFAULTS };
let settingsOriginal = null;
let settingsDirty = false;
let settingsSaving = false;
let settingsCanSave = true;
let settingsBaseState = "loaded";
let settingsCategory = "";
let backConfirmTimer = null;

function currentGroup() {
  return SETTINGS_GROUPS.find((g) => g.id === settingsCategory) || null;
}

function fieldDef(key) {
  return { ...(FALLBACK_SCHEMA[key] || {}), ...(settingsSchema[key] || {}) };
}

function normalizeServerConfig(raw) {
  const src = raw && typeof raw === "object" ? raw : {};
  const cfg = {};
  for (const group of SETTINGS_GROUPS) {
    for (const key of group.keys) {
      let value = src[key];
      if (value === undefined || value === null) {
        value = settingsDefaults[key] !== undefined ? settingsDefaults[key] : FALLBACK_DEFAULTS[key];
      }
      if (BOOL_KEYS.has(key)) {
        if (typeof value === "boolean") cfg[key] = value;
        else if (typeof value === "number") cfg[key] = value !== 0;
        else cfg[key] = !["false", "0", "off", "no", ""].includes(String(value).trim().toLowerCase());
      } else {
        const n = Number(value);
        cfg[key] = Number.isFinite(n) ? n : FALLBACK_DEFAULTS[key];
      }
    }
  }
  return cfg;
}

function collectSettings() {
  const form = $("settingsForm");
  const values = {};
  if (!form) return values;
  form.querySelectorAll("[data-key]").forEach((el) => {
    const key = el.dataset.key;
    if (el.type === "checkbox") {
      values[key] = !!el.checked;
    } else {
      const raw = String(el.value).trim();
      values[key] = raw === "" ? null : Number(raw);
    }
  });
  return values;
}

function renderSettingsHome() {
  settingsCategory = "";
  disarmBack();
  settingsDirty = false;
  $("settingsPlaceholder").hidden = true;
  $("settingsDetail").hidden = true;
  $("settingsSavebar").hidden = true;
  $("settingsHome").hidden = false;
  const form = $("settingsForm");
  if (form) form.innerHTML = "";
  const totalKeys = SETTINGS_GROUPS.reduce((n, g) => n + g.keys.length, 0);
  $("settingsCount").textContent = `${SETTINGS_GROUPS.length} 个配置分区 · ${totalKeys} 项配置`;
  $("settingsCategories").innerHTML = SETTINGS_GROUPS.map((g, index) => `
    <button type="button" class="setting-category" data-setting-cat="${esc(g.id)}">
      <span class="setting-cat-icon" aria-hidden="true">${GROUP_ICONS[g.id] || "✦"}</span>
      <span class="setting-cat-text">
        <b>${esc(g.title)}</b>
        <small>${esc(g.desc)}</small>
        <span class="setting-cat-count">${g.keys.length} 项配置 · ${String(index + 1).padStart(2, "0")}</span>
      </span>
      <span class="setting-cat-arrow" aria-hidden="true">↗</span>
    </button>`).join("");
  updateSettingsState(settingsBaseState || "loaded");
  updateSettingsButtons();
}

function openSettingsCategory(id) {
  const group = SETTINGS_GROUPS.find((g) => g.id === id);
  if (!group) return;
  settingsCategory = id;
  disarmBack();
  $("settingsPlaceholder").hidden = true;
  $("settingsHome").hidden = true;
  $("settingsDetail").hidden = false;
  $("settingsCategoryTitle").textContent = group.title;
  $("settingsCategoryDesc").textContent = group.desc;
  $("settingsCategoryIcon").innerHTML = GROUP_ICONS[group.id] || "✦";
  setSettingsMsg("", "");
  renderSettings(group, settingsOriginal || settingsDefaults);
  $("settingsSavebar").hidden = false;
  refreshDirtyUI();
  if (!settingsCanSave) {
    setSettingsMsg("当前配置对象不支持在页面内保存，请使用 AstrBot 原生插件配置页修改。", "warn");
  }
  window.scrollTo(0, 0);
}

function renderSettings(group, values) {
  const form = $("settingsForm");
  if (!form) return;
  const switches = [];
  const fields = [];
  for (const key of group.keys) {
    const def = fieldDef(key);
    const label = def.description || key;
    const hint = def.hint || "";
    const id = "cfg-" + key;
    const value = values[key];
    if (BOOL_KEYS.has(key)) {
      switches.push(`<label class="switch-row setting-switch" for="${id}" data-row="${esc(key)}">
        <span class="switch-copy"><b>${esc(label)}</b>${hint ? `<span>${esc(hint)}</span>` : ""}</span>
        <span class="switch-control">
          <input id="${id}" type="checkbox" data-key="${esc(key)}" ${value ? "checked" : ""} />
          <span class="switch-track" aria-hidden="true"></span>
        </span>
      </label>`);
    } else {
      const meta = FIELD_META[key] || {};
      const min = def.minimum != null ? def.minimum : "";
      const max = def.maximum != null ? def.maximum : "";
      const sub = [
        min !== "" && max !== "" ? `范围 ${min}–${max}` : "",
        def.default != null ? `默认 ${def.default}` : "",
      ].filter(Boolean).join(" · ");
      fields.push(`<div class="field-box setting-field" data-field="${esc(key)}">
        <div class="field-head"><label for="${id}">${esc(label)}</label>${sub ? `<span class="field-sub">${esc(sub)}</span>` : ""}</div>
        <div class="input-wrap">
          <input id="${id}" type="number" inputmode="numeric" step="1" ${min !== "" ? `min="${esc(min)}"` : ""} ${max !== "" ? `max="${esc(max)}"` : ""} data-key="${esc(key)}" value="${esc(value)}" />
          ${meta.unit ? `<span class="unit">${esc(meta.unit)}</span>` : ""}
        </div>
        ${hint ? `<div class="field-hint">${esc(hint)}</div>` : ""}
      </div>`);
    }
  }
  const switchesHtml = switches.length
    ? `<div class="setting-form-section"><div class="setting-eyebrow">TOGGLES &amp; PERMISSIONS</div><div class="setting-switches">${switches.join("")}</div></div>`
    : "";
  const fieldsHtml = fields.length
    ? `<div class="setting-form-section"><div class="setting-eyebrow">VALUES &amp; STRATEGY</div><div class="setting-fields">${fields.join("")}</div></div>`
    : "";
  form.innerHTML = switchesHtml + fieldsHtml;
  syncSettingsDependencies();
}

function syncSettingsDependencies() {
  const form = $("settingsForm");
  if (!form) return;
  const base = settingsOriginal || settingsDefaults;
  const expInForm = form.querySelector('[data-key="experimental_enabled"]');
  const measureInForm = form.querySelector('[data-key="measure_enabled"]');
  const sample = form.querySelector('[data-key="measure_sample"]');
  const expOn = expInForm ? !!expInForm.checked : !!base.experimental_enabled;
  const measureChecked = measureInForm ? !!measureInForm.checked : !!base.measure_enabled;
  const measureOn = measureChecked && !expOn;

  if (measureInForm) {
    measureInForm.disabled = expOn;
    const row = measureInForm.closest(".switch-row");
    if (row) {
      row.classList.toggle("is-disabled", expOn);
      row.title = expOn ? "实验性功能总开关开启时，性能测量诊断不可用" : "";
    }
  }
  form.querySelectorAll('[data-key="experimental_performance_sampling"], [data-key="experimental_adaptive_cache"], [data-key="experimental_debug_logging"]').forEach((el) => {
    el.disabled = !expOn;
    const row = el.closest(".switch-row");
    if (row) {
      row.classList.toggle("is-disabled", !expOn);
      row.title = !expOn ? "需先开启实验性功能总开关" : "";
    }
  });
  if (sample) {
    const sampleActive = measureOn && !expOn;
    sample.disabled = !sampleActive;
    const box = sample.closest(".field-box");
    if (box) {
      box.classList.toggle("is-disabled", !sampleActive);
      box.title = sampleActive ? "" : "需先开启性能测量诊断";
    }
  }
}

function isFormDirty() {
  const group = currentGroup();
  if (!group || !settingsOriginal) return false;
  const current = collectSettings();
  for (const key of group.keys) {
    if (current[key] !== settingsOriginal[key]) return true;
  }
  return false;
}

function updateSettingsState(state) {
  const el = $("settingsState");
  if (!el) return;
  el.className = "status";
  if (state === "loading") {
    el.textContent = "正在读取配置…";
  } else if (state === "dirty") {
    el.classList.add("dirty");
    el.textContent = "有未保存修改";
  } else if (state === "saving") {
    el.classList.add("dirty");
    el.textContent = "正在保存…";
  } else if (state === "saved") {
    el.textContent = "已保存并生效";
  } else if (state === "error") {
    el.classList.add("off");
    el.textContent = "配置读取失败";
  } else {
    el.textContent = "配置已同步";
  }
}

function updateSettingsButtons() {
  const saveBtn = $("saveSettings");
  const resetBtn = $("resetSettings");
  const badge = $("dirtyBadge");
  if (badge) {
    badge.textContent = settingsDirty ? "有未保存修改" : "已同步";
    badge.classList.toggle("dirty", settingsDirty);
  }
  if (saveBtn) {
    saveBtn.disabled = settingsSaving || !settingsDirty || !settingsCanSave;
    saveBtn.textContent = settingsSaving ? "正在保存…" : "保存本页设置 →";
    saveBtn.classList.toggle("is-loading", settingsSaving);
  }
  if (resetBtn) resetBtn.disabled = settingsSaving || !settingsDirty;
}

function refreshDirtyUI(clearMessage = false) {
  settingsDirty = isFormDirty();
  if (settingsSaving) updateSettingsState("saving");
  else if (settingsDirty) updateSettingsState("dirty");
  else updateSettingsState(settingsBaseState || "loaded");
  updateSettingsButtons();
  if (clearMessage && settingsDirty) setSettingsMsg("", "");
}

function setSettingsMsg(text, type = "") {
  const el = $("settingsMsg");
  if (!el) return;
  el.textContent = text || "";
  el.className = "settings-msg" + (type ? " " + type : "");
}

function disarmBack() {
  clearTimeout(backConfirmTimer);
  backConfirmTimer = null;
  const btn = $("btnSettingsBack");
  if (btn) {
    btn.dataset.armed = "";
    btn.textContent = "← 所有配置";
  }
}

function goSettingsHome() {
  const btn = $("btnSettingsBack");
  if (settingsDirty && settingsSaving) return;
  if (settingsDirty && btn && btn.dataset.armed !== "1") {
    btn.dataset.armed = "1";
    btn.textContent = "← 再点一次放弃未保存修改";
    setSettingsMsg("当前分类有未保存修改，再点一次返回将放弃这些修改。", "warn");
    clearTimeout(backConfirmTimer);
    backConfirmTimer = setTimeout(disarmBack, 3500);
    return;
  }
  renderSettingsHome();
  window.scrollTo(0, 0);
}

function showSettingsError(err) {
  const msg = err && err.message ? err.message : String(err);
  const placeholder = $("settingsPlaceholder");
  placeholder.hidden = false;
  placeholder.innerHTML = `<div><b>读取设置失败</b><p>${esc(msg)}</p><button class="btn-ghost" id="retryConfig" type="button">重新读取</button></div>`;
  $("settingsHome").hidden = true;
  $("settingsDetail").hidden = true;
  $("settingsSavebar").hidden = true;
  updateSettingsState("error");
}

async function loadSettings(force = false) {
  if (configLoading) return;
  if (configLoaded && !force) return;
  configLoading = true;
  updateSettingsState("loading");
  $("settingsHome").hidden = true;
  $("settingsDetail").hidden = true;
  $("settingsSavebar").hidden = true;
  $("settingsPlaceholder").hidden = false;
  $("settingsPlaceholder").innerHTML = '<div class="settings-loading">正在读取配置…</div>';
  try {
    const d = await apiGet("config");
    if (!d || !d.ok) throw new Error((d && d.error) || "读取配置失败");
    settingsSchema = d.schema && typeof d.schema === "object" ? d.schema : {};
    settingsDefaults = { ...FALLBACK_DEFAULTS, ...(d.defaults && typeof d.defaults === "object" ? d.defaults : {}) };
    settingsCanSave = d.can_save !== false;
    settingsOriginal = normalizeServerConfig(d.config || {});
    configLoaded = true;
    configLoading = false;
    settingsBaseState = "loaded";
    renderSettingsHome();
  } catch (e) {
    configLoading = false;
    showSettingsError(e);
  }
}

function validateSettings(body) {
  const group = currentGroup();
  if (!group) return { error: "" };
  for (const key of group.keys) {
    if (!(key in body)) continue;
    if (BOOL_KEYS.has(key)) continue;
    const def = fieldDef(key);
    const label = def.description || key;
    const min = def.minimum != null ? Number(def.minimum) : -Infinity;
    const max = def.maximum != null ? Number(def.maximum) : Infinity;
    const value = body[key];
    if (value === null || !Number.isInteger(value) || value < min || value > max) {
      const range = Number.isFinite(min) && Number.isFinite(max) ? `${min}–${max} 之间的整数` : "整数";
      return { error: `「${label}」需为 ${range}`, key };
    }
  }
  return { error: "" };
}

async function saveSettings() {
  const group = currentGroup();
  if (!group || settingsSaving || !settingsDirty || !settingsCanSave) return;
  const form = $("settingsForm");
  form.querySelectorAll("[aria-invalid]").forEach((el) => el.removeAttribute("aria-invalid"));
  const body = collectSettings();
  const check = validateSettings(body);
  if (check.error) {
    setSettingsMsg(check.error, "error");
    const input = form.querySelector(`[data-key="${check.key}"]`);
    if (input) {
      input.setAttribute("aria-invalid", "true");
      input.focus();
    }
    return;
  }
  settingsSaving = true;
  disarmBack();
  updateSettingsState("saving");
  updateSettingsButtons();
  setSettingsMsg("正在保存并应用新配置…", "");
  try {
    const d = await apiPost("config", body);
    if (!d || !d.ok) throw new Error((d && d.error) || "保存失败");
    settingsOriginal = normalizeServerConfig(d.config || { ...settingsOriginal, ...body });
    settingsBaseState = "saved";
    renderSettings(group, settingsOriginal);
    settingsSaving = false;
    refreshDirtyUI();
    if (d.warning) setSettingsMsg("配置已保存；" + d.warning, "warn");
    else setSettingsMsg("本页设置已保存并立即生效，缓存内容与累计统计已保留。", "ok");
    loadStats(true);
  } catch (e) {
    settingsSaving = false;
    refreshDirtyUI();
    setSettingsMsg("保存失败：" + (e && e.message ? e.message : e), "error");
  }
}

function resetSettings() {
  const group = currentGroup();
  if (!group || !settingsOriginal || settingsSaving) return;
  renderSettings(group, settingsOriginal);
  settingsBaseState = "loaded";
  refreshDirtyUI();
  setSettingsMsg("已还原为上次保存的配置。", "");
}

// ---------------- 事件绑定 ----------------
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => setView(btn.dataset.view));
});

const tabs = Array.from(document.querySelectorAll(".tab"));
tabs.forEach((btn) => {
  btn.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    const index = tabs.indexOf(btn);
    const next = tabs[(index + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length];
    setView(next.dataset.view);
    next.focus();
  });
});

$("refresh").addEventListener("click", () => loadStats());

$("settingsCategories").addEventListener("click", (e) => {
  const btn = e.target && e.target.closest ? e.target.closest("[data-setting-cat]") : null;
  if (btn) openSettingsCategory(btn.dataset.settingCat);
});

$("btnSettingsBack").addEventListener("click", goSettingsHome);

const settingsFormEl = $("settingsForm");
settingsFormEl.addEventListener("input", (e) => {
  if (e.target && e.target.dataset && e.target.dataset.key) {
    disarmBack();
    e.target.removeAttribute("aria-invalid");
    refreshDirtyUI(true);
  }
});
settingsFormEl.addEventListener("change", (e) => {
  const key = e.target && e.target.dataset ? e.target.dataset.key : "";
  if (!key) return;
  disarmBack();
  if (key === "experimental_enabled" && e.target.checked) {
    const measure = settingsFormEl.querySelector('[data-key="measure_enabled"]');
    if (measure) measure.checked = false;
  } else if (key === "measure_enabled" && e.target.checked) {
    const exp = settingsFormEl.querySelector('[data-key="experimental_enabled"]');
    if (exp) exp.checked = false;
  }
  syncSettingsDependencies();
  refreshDirtyUI(true);
});

$("saveSettings").addEventListener("click", saveSettings);
$("resetSettings").addEventListener("click", resetSettings);
$("settingsPlaceholder").addEventListener("click", (e) => {
  if (e.target && e.target.closest && e.target.closest("#retryConfig")) loadSettings(true);
});

setView("stats", true);