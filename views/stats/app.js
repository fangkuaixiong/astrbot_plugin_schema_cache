const bridge = window.AstrBotPluginView;

const $ = (id) => document.getElementById(id);
const fmt = (v) => (Number(v) || 0).toLocaleString();

function humanSeconds(sec) {
  const s = Number(sec) || 0;
  if (s < 60) return s.toFixed(1) + " 秒";
  if (s < 3600) return (s / 60).toFixed(1) + " 分钟";
  return (s / 3600).toFixed(2) + " 小时";
}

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

async function load() {
  if (loading) return;
  const btn = $("refresh");
  loading = true;
  btn.disabled = true;
  btn.classList.add("is-loading");
  try {
    await bridge.ready();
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

$("refresh").addEventListener("click", load);
load();