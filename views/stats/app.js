const bridge = window.AstrBotPluginView;

const $ = (id) => document.getElementById(id);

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

  $("saved").innerHTML = humanSeconds(d.saved_seconds) +
    "<small>≈ 按最近原生校验耗时估算</small>";
  $("hits").textContent = (d.hits || 0).toLocaleString();
  $("misses").textContent = (d.misses || 0).toLocaleString();
  $("rate").textContent = (d.hit_rate || 0) + "%";
  $("bar").style.width = Math.max(0, Math.min(100, d.hit_rate || 0)) + "%";
  $("size").textContent = (d.cache_size || 0).toLocaleString() + " / " +
    (d.cache_max || 0).toLocaleString();
  $("native").textContent = (d.avg_native_ms || 0) + " ms";
  $("failed").textContent = (d.failed || 0).toLocaleString();
  const sf = d.single_flight || {};
  $("pending").textContent = (sf.pending || 0).toLocaleString() + " / " +
    (sf.pending_max || 0).toLocaleString();
  $("singleflight").textContent = (sf.timeouts || 0).toLocaleString() + " / " +
    (sf.bypassed || 0).toLocaleString();
  $("foot").textContent =
    `版本 ${d.version} · 累计校验 ${(d.total || 0).toLocaleString()} 次 · ` +
    `命中率 = 命中 / (命中 + 未命中)，校验失败单独统计 · 数据为运行期实时统计`;
}

async function load() {
  try {
    await bridge.ready();
    const data = await bridge.apiGet("stats");
    render(data);
  } catch (e) {
    $("status").textContent = "读取失败：" + (e && e.message ? e.message : e);
    $("status").className = "status off";
  }
}

$("refresh").addEventListener("click", load);
load();