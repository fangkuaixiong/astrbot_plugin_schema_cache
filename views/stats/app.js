const bridge = window.AstrBotPluginView;

const $ = (id) => document.getElementById(id);

function render(d) {
  const on = !!d.applied && !!d.enabled;
  const st = $("status");
  st.textContent = on ? "缓存运行中" : (d.enabled ? "未接管校验入口" : "已在配置中关闭");
  st.className = "status" + (on ? "" : " off");
  $("hits").textContent = d.hits.toLocaleString();
  $("misses").textContent = d.misses.toLocaleString();
  $("rate").textContent = d.hit_rate + "%";
  $("bar").style.width = Math.max(0, Math.min(100, d.hit_rate)) + "%";
  $("size").textContent = d.cache_size.toLocaleString() + " / " + d.cache_max.toLocaleString();
  $("foot").textContent = `版本 ${d.version} · 累计校验 ${d.total.toLocaleString()} 次 · 数据为运行期实时统计`;
}

async function load() {
  try {
    const ctx = await bridge.ready();
    const data = await bridge.apiGet("stats");
    render(data);
  } catch (e) {
    $("status").textContent = "读取失败：" + (e && e.message ? e.message : e);
    $("status").className = "status off";
  }
}

$("refresh").addEventListener("click", load);
load();
