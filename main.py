# -*- coding: utf-8 -*-
"""ToolSchema 参数校验缓存（可开关）v1.2.4

在 jsonschema.validate() 入口做代理，仅缓存已经通过官方 META_SCHEMA
校验的 JSON 原生参数对象。非 JSON 原生类型不参与缓存，避免不同 Python
类型被 JSON 序列化成相同内容后发生错误命中。

v1.2.4：
- 设置页改为「设置工作台」分类首页 + 分类详情两级结构：先选配置类别，再集中修改该类选项，每次仅保存当前分类且其余配置保持不变。
- 沿用统计页的 Logo 冰蓝色系，参考「记忆心」设置工作台布局重做分类卡片、详情头部、开关/数值区块和保存栏；移动端恢复为页面内保存栏，不遮挡内容。
- 分类切换时保留已保存配置，未保存修改返回两次确认，避免手机端原生 confirm 无响应；性能测量诊断与实验总开关的互斥联动在分类详情内继续生效。

v1.2.3：
- 统计页面新增「设置」视图，可在 WebUI 内直接修改并保存全部插件配置；保存后立即热生效，缓存内容与统计保留。
- 新增受登录保护的配置读写接口（GET/POST config），按 _conf_schema.json 校验类型与范围；写入使用 AstrBotConfig 官方持久化方法，失败时回滚内存配置。
- 重构配置应用逻辑，初始化与 WebUI 保存共用同一套规范化与运行时更新流程；性能测量诊断与实验总开关保持互斥。
- 修正配置项说明与 README 中稳定功能默认值不一致的旧文案。

v1.2.2：
- 统计页面按插件 Logo 配色与风格重新设计；统计回调兼容带参调用并统一在锁内取快照。
- 修复未显式配置并发去重或高频保护时默认值回落为关闭的问题，与配置默认值保持一致（默认开启）。
- 重新开启性能测量诊断时重置上一轮诊断计数，避免跨轮累计造成误读。

v1.2.0：
- 并发去重与高频保护转为默认开启的正常功能，不再依赖实验总开关；各自开关仍可独立关闭。

v1.1.9：
- 显式 cls=None 或 cls=Draft202012Validator 现在可规范化进入缓存；instance/schema 的纯关键字写法原本就由 Python 参数绑定支持。其他 validator 与额外参数安全旁路。
- 新增原生校验耗时采样率配置，默认 1（保持旧行为），可调大以减少统计写入。
- 新增启动自检延迟配置，默认 3 秒，设为 0 可禁用自动自检；自检恢复采样序号。

v1.1.8-measure：
- 默认关闭的性能测量诊断：键计算耗时、锁等待/持有、缓存效率、一次性 Schema、热门哈希前缀；不改变缓存行为。

v1.1.7：
- 高频保护最小堆采用与频率桶数量挂钩的紧凑阈值，及时清理陈旧项。
- Single-Flight 循环前初始化 pending_full，避免依赖分支赋值。

v1.1.6：
- Single-Flight 等待增加 5 秒超时；等待者超时后仅在 Event 身份仍匹配时原子接管 owner。
- owner 使用 finally 清理 pending 并唤醒等待者；pending 最多登记 1024 个不同缓存键，满载时回退原生校验。
- 高频 Schema 保护改用频率桶与最小频率堆，避免每次淘汰全量扫描；诊断日志移到共享锁外。

v1.1.5：
- 共享 RLock 保护缓存、统计、补丁热重载和自检；原生校验始终在锁外执行。
- 增加实验功能总开关及五项独立开关，全部默认关闭。
- 实验功能：同 Schema 并发去重、性能采样、动态缓存容量、高频项保护、诊断日志。

v1.1.3：
- 首次安装前确认 jsonschema.validate 仍是可识别的原生入口；第三方先行包装时
  保守跳过，避免缓存命中绕过第三方日志、监控或附加逻辑。
- 热重载无法确认旧包装器位置时，禁用已知旧缓存并跳过重装，不重排第三方调用链。
- 不可缓存的 META_SCHEMA 调用也记录原生耗时和校验失败，但不计入缓存 MISS。
- 自检结束后完整恢复缓存、LRU 顺序和统计快照，不污染运行数据。
- 统计页将节省指标明确为按最近原生校验耗时估算的「预计节省校验耗时」。
"""

import asyncio
import hashlib
import heapq
import inspect
import json
import math
import os
import time
import threading
from collections import OrderedDict, deque

import jsonschema
from astrbot.api import logger
try:
    from astrbot.api.web import json_response
    _WEB_OK = True
except Exception:  # pragma: no cover
    _WEB_OK = False
try:
    from astrbot.api.web import request as _web_request
except Exception:  # pragma: no cover
    _web_request = None

_PLUGIN_NAME = "astrbot_plugin_schema_cache"
_VERSION = "1.2.4"
_MARK = "_schema_cache_wrapper"
_SINGLE_FLIGHT_WAIT_TIMEOUT = 5.0
_SINGLE_FLIGHT_PENDING_MAX = 1024

# 共享状态挂在 jsonschema 模块上：插件模块被重新导入（热重载）时，
# 新旧实例拿到的是同一个 dict，缓存、计数和包装器句柄都不会丢。
_SHARED_ATTR = "_astrbot_schema_cache_shared"


def _get_shared_state():
    state = getattr(jsonschema, _SHARED_ATTR, None)
    if not isinstance(state, dict):
        state = {
            "applied": False,
            "enabled": False,
            "hits": 0,
            "misses": 0,
            "failed": 0,
            "saved": 0.0,
            "native": deque(maxlen=64),
            "cache": OrderedDict(),
            "cache_max": 2048,
            "orig": None,
            "wrapper": None,
            "wrapper_state": None,
        }
        try:
            setattr(jsonschema, _SHARED_ATTR, state)
        except Exception:  # pragma: no cover
            pass
    # 兼容热重载前由 v1.1.3 创建的共享状态。setdefault 保证新旧模块
    # 最终引用同一把锁，而不是每个插件实例各自创建锁。
    state.setdefault("lock", threading.RLock())
    state.setdefault("native_sample_rate", 1)
    state.setdefault("native_sample_seq", 0)
    state.setdefault("pending", {})
    state.setdefault("pending_max", _SINGLE_FLIGHT_PENDING_MAX)
    state.setdefault("single_flight_timeouts", 0)
    state.setdefault("single_flight_bypassed", 0)
    state.setdefault("hot_buckets", {})
    state.setdefault("hot_freq_heap", [])
    state.setdefault("hot_freq_set", set())
    state.setdefault("hot_key_freq", {})
    state.setdefault("experimental_enabled", False)
    state.setdefault("experimental_single_flight", True)
    state.setdefault("experimental_performance_sampling", False)
    state.setdefault("experimental_adaptive_cache", False)
    state.setdefault("experimental_hot_schema_protection", True)
    state.setdefault("experimental_debug_logging", False)
    state.setdefault("adaptive_limit", 256)
    state.setdefault("adaptive_hits", 0)
    state.setdefault("adaptive_misses", 0)
    state.setdefault("sample_hits", deque(maxlen=128))
    state.setdefault("sample_misses", deque(maxlen=128))
    # v1.1.8-measure 诊断字段；仅诊断开启时使用，默认不影响热路径。
    state.setdefault("measure_enabled", False)
    state.setdefault("measure_sample", 1000)
    state.setdefault("measure_seq", 0)
    state.setdefault("measure_key", {"count": 0, "sum": 0.0, "max": 0.0})
    state.setdefault("measure_lock", {"wait_count": 0, "wait_sum": 0.0, "wait_max": 0.0,
                                      "hold_count": 0, "hold_sum": 0.0, "hold_max": 0.0})
    state.setdefault("measure_evicted", 0)
    state.setdefault("measure_fallback", 0)
    state.setdefault("measure_once", 0)
    state.setdefault("measure_hits_by_prefix", OrderedDict())
    if not isinstance(state.get("measure_hits_by_prefix"), OrderedDict):
        state["measure_hits_by_prefix"] = OrderedDict(state.get("measure_hits_by_prefix", {}))
    state.setdefault("measure_prefix_max", 512)
    # 仅跟踪诊断开启后新写入缓存的条目；值为诊断开启期间观察到的真实命中数。
    state.setdefault("measure_tracked_hits", {})
    return state


_state = _get_shared_state()

try:
    from astrbot.api.star import Context, Star, register
    _API_OK = True
except Exception as _e:  # pragma: no cover
    _API_OK = False
    logger.error("[schema-cache] 无法导入 astrbot.api.star: %s", _e)

try:
    from astrbot.core.agent.tool import ToolSchema as _ToolSchema
except Exception:  # pragma: no cover
    _ToolSchema = None


def _is_json_native(obj, _active=None, _depth=0):
    """严格检查 JSON 原生类型；循环引用、过深嵌套和自定义类型不缓存。

    只把当前递归路径中的容器 ID 放入 active，因此共享子对象仍可正常处理；
    一旦遇到回环或超过安全深度，就回退给原生 jsonschema 校验。
    """
    if _depth > 256:
        return False

    obj_type = type(obj)
    if obj is None or obj_type in (bool, int, str):
        return True
    if obj_type is float:
        return math.isfinite(obj)
    if obj_type not in (list, dict):
        return False

    if _active is None:
        _active = set()

    obj_id = id(obj)
    if obj_id in _active:
        return False

    _active.add(obj_id)
    try:
        if obj_type is list:
            return all(
                _is_json_native(item, _active, _depth + 1)
                for item in obj
            )
        return all(
            type(key) is str
            and _is_json_native(value, _active, _depth + 1)
            for key, value in obj.items()
        )
    finally:
        _active.remove(obj_id)


def _build_key(instance):
    """为 JSON 原生对象生成稳定、类型安全的缓存键。"""
    if not _is_json_native(instance):
        raise TypeError("instance 不是可安全缓存的 JSON 原生数据")
    blob = json.dumps(
        instance,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _record_native_sample_unlocked(elapsed):
    """按配置频率记录原生校验耗时；调用方必须持有共享锁。"""
    rate = max(1, int(_state.get("native_sample_rate", 1)))
    seq = int(_state.get("native_sample_seq", 0)) + 1
    _state["native_sample_seq"] = seq
    if seq % rate == 0:
        _state["native"].append(elapsed)


def _avg_native_seconds_unlocked():
    """调用方必须已持有 _state["lock"]。"""
    samples = _state["native"]
    if not samples:
        return 0.0
    return sum(samples) / len(samples)


def _avg_native_seconds():
    with _state["lock"]:
        return _avg_native_seconds_unlocked()


def _experimental_on_unlocked(name):
    """调用方必须已持有 _state["lock"]。"""
    return bool(_state.get("experimental_enabled") and _state.get(name))


def _experimental_on(name):
    with _state["lock"]:
        return _experimental_on_unlocked(name)


def _stable_on_unlocked(name):
    """稳定功能：不依赖实验总开关，只受自身开关控制。调用方须持锁。"""
    return bool(_state.get(name))


def _stable_on(name):
    with _state["lock"]:
        return _stable_on_unlocked(name)


def _effective_cache_max():
    with _state["lock"]:
        if _state.get("experimental_enabled") and _state.get("experimental_adaptive_cache"):
            return max(64, min(_state["cache_max"], int(_state.get("adaptive_limit", 256))))
        return _state["cache_max"]


def _rebuild_hot_index_unlocked():
    """按当前 LRU 顺序重建频率桶；只在启用高频保护或索引缺失时调用。"""
    buckets = {}
    freq_heap = []
    freq_set = set()
    key_freq = {}
    cache = _state["cache"]
    for key, raw_freq in cache.items():
        try:
            freq = max(1, int(raw_freq))
        except (TypeError, ValueError, OverflowError):
            freq = 1
            cache[key] = freq
        bucket = buckets.setdefault(freq, OrderedDict())
        bucket[key] = None
        key_freq[key] = freq
        if freq not in freq_set:
            heapq.heappush(freq_heap, freq)
            freq_set.add(freq)
    _state["hot_buckets"] = buckets
    _state["hot_freq_heap"] = freq_heap
    _state["hot_freq_set"] = freq_set
    _state["hot_key_freq"] = key_freq


def _compact_hot_heap_unlocked():
    """惰性删除造成的堆陈旧项过多时重建，限制长期运行的辅助内存。"""
    buckets = _state.get("hot_buckets", {})
    heap = _state.get("hot_freq_heap", [])
    if len(heap) > len(buckets) * 3 + 32:
        fresh = list(buckets)
        heapq.heapify(fresh)
        _state["hot_freq_heap"] = fresh
        _state["hot_freq_set"] = set(fresh)


def _remove_hot_key_unlocked(key):
    """从频率索引中 O(1) 平均移除指定键；堆中的旧频率项惰性清理。"""
    key_freq = _state.get("hot_key_freq")
    buckets = _state.get("hot_buckets")
    if not isinstance(key_freq, dict) or not isinstance(buckets, dict):
        return
    freq = key_freq.pop(key, None)
    if freq is None:
        return
    bucket = buckets.get(freq)
    if bucket is not None:
        bucket.pop(key, None)
        if not bucket:
            buckets.pop(freq, None)
    _compact_hot_heap_unlocked()


def _insert_hot_key_unlocked(cache, key, freq=1):
    """插入/重置缓存项频率，并同步频率索引。"""
    _remove_hot_key_unlocked(key)
    freq = max(1, int(freq))
    cache[key] = freq
    buckets = _state["hot_buckets"]
    bucket = buckets.setdefault(freq, OrderedDict())
    bucket[key] = None
    _state["hot_key_freq"][key] = freq
    freq_set = _state["hot_freq_set"]
    if freq not in freq_set:
        heapq.heappush(_state["hot_freq_heap"], freq)
        freq_set.add(freq)
    _compact_hot_heap_unlocked()


def _record_hot_hit_unlocked(cache, key):
    """O(1) 平均更新频率桶；同频项目按最近命中顺序排列。"""
    buckets = _state.get("hot_buckets")
    if not isinstance(buckets, dict):
        _rebuild_hot_index_unlocked()
        buckets = _state["hot_buckets"]
    old_freq = _state.get("hot_key_freq", {}).get(key)
    if old_freq is None:
        _rebuild_hot_index_unlocked()
        buckets = _state["hot_buckets"]
        old_freq = _state["hot_key_freq"].get(key, 1)
    try:
        old_freq = max(1, int(old_freq))
    except (TypeError, ValueError, OverflowError):
        old_freq = 1
    old_bucket = buckets.get(old_freq)
    if old_bucket is None or key not in old_bucket:
        _rebuild_hot_index_unlocked()
        buckets = _state["hot_buckets"]
        old_bucket = buckets.get(old_freq)
    if old_bucket is not None:
        old_bucket.pop(key, None)
        if not old_bucket:
            buckets.pop(old_freq, None)
    new_freq = min(old_freq + 1, 1000000)
    cache[key] = new_freq
    _state["hot_key_freq"][key] = new_freq
    bucket = buckets.setdefault(new_freq, OrderedDict())
    bucket[key] = None
    freq_set = _state["hot_freq_set"]
    if new_freq not in freq_set:
        heapq.heappush(_state["hot_freq_heap"], new_freq)
        freq_set.add(new_freq)
    _compact_hot_heap_unlocked()


def _evict_one_unlocked(cache):
    """按当前策略淘汰一项；高频保护使用频率堆与桶，避免全量扫描。"""
    if _stable_on_unlocked("experimental_hot_schema_protection"):
        if not isinstance(_state.get("hot_buckets"), dict):
            _rebuild_hot_index_unlocked()
        buckets = _state["hot_buckets"]
        freq_heap = _state["hot_freq_heap"]
        freq_set = _state["hot_freq_set"]
        while freq_heap and freq_heap[0] not in buckets:
            stale = heapq.heappop(freq_heap)
            freq_set.discard(stale)
        if not freq_heap:
            _rebuild_hot_index_unlocked()
            buckets = _state["hot_buckets"]
            freq_heap = _state["hot_freq_heap"]
            freq_set = _state["hot_freq_set"]
            while freq_heap and freq_heap[0] not in buckets:
                stale = heapq.heappop(freq_heap)
                freq_set.discard(stale)
        if freq_heap:
            freq = freq_heap[0]
            bucket = buckets[freq]
            victim, _ = bucket.popitem(last=False)
            cache.pop(victim, None)
            _state["hot_key_freq"].pop(victim, None)
            if _state.get("measure_enabled"):
                _measure_track_evict_unlocked(victim)
            if not bucket:
                buckets.pop(freq, None)
            _compact_hot_heap_unlocked()
            return victim
    victim, _ = cache.popitem(last=False)
    if _state.get("measure_enabled"):
        _measure_track_evict_unlocked(victim)
    _remove_hot_key_unlocked(victim)
    return victim


def _record_adaptive_lookup_unlocked(is_hit):
    """调用方必须已持有 _state["lock"]。每 128 次查找调整有效容量，cache_max 始终是硬上限。"""
    if not (_state.get("experimental_enabled") and _state.get("experimental_adaptive_cache")):
        return
    if is_hit:
        _state["adaptive_hits"] += 1
    else:
        _state["adaptive_misses"] += 1
    total = _state["adaptive_hits"] + _state["adaptive_misses"]
    if total < 128:
        return
    rate = _state["adaptive_hits"] / total
    limit = max(64, min(_state["cache_max"], int(_state.get("adaptive_limit", 256))))
    if rate >= 0.60 and limit < _state["cache_max"]:
        limit = min(_state["cache_max"], limit + max(64, limit // 4))
    elif rate < 0.20 and limit > 64:
        limit = max(64, limit - max(64, limit // 4))
    _state["adaptive_limit"] = limit
    _state["adaptive_hits"] = 0
    _state["adaptive_misses"] = 0
    cache = _state["cache"]
    while len(cache) > limit:
        _evict_one_unlocked(cache)


def _record_adaptive_lookup(is_hit):
    with _state["lock"]:
        return _record_adaptive_lookup_unlocked(is_hit)


def _cfg_get(cfg, key, default=None):
    """兼容 dict-like 的 AstrBotConfig，以及普通对象形式的配置。"""
    if cfg is None:
        return default
    try:
        value = cfg.get(key, default)
    except Exception:
        value = getattr(cfg, key, default)
    return default if value is None else value


_MISSING = object()
_CONFIG_KEYS = (
    "enabled",
    "cache_max",
    "experimental_single_flight",
    "experimental_hot_schema_protection",
    "native_sample_rate",
    "self_test_delay",
    "measure_enabled",
    "measure_sample",
    "experimental_enabled",
    "experimental_performance_sampling",
    "experimental_adaptive_cache",
    "experimental_debug_logging",
)
_CONFIG_BOOL_KEYS = frozenset({
    "enabled",
    "experimental_enabled",
    "experimental_single_flight",
    "experimental_performance_sampling",
    "experimental_adaptive_cache",
    "experimental_hot_schema_protection",
    "experimental_debug_logging",
    "measure_enabled",
})
_CONFIG_INT_RANGES = {
    "cache_max": (64, 65536),
    "native_sample_rate": (1, 100000),
    "self_test_delay": (0, 300),
    "measure_sample": (1, 100000),
}
_CONFIG_DEFAULTS = {
    "enabled": True,
    "cache_max": 2048,
    "experimental_single_flight": True,
    "experimental_hot_schema_protection": True,
    "native_sample_rate": 1,
    "self_test_delay": 3,
    "measure_enabled": False,
    "measure_sample": 1000,
    "experimental_enabled": False,
    "experimental_performance_sampling": False,
    "experimental_adaptive_cache": False,
    "experimental_debug_logging": False,
}


def _load_conf_schema():
    """读取插件自带的配置说明；与 AstrBot 原生配置页共用同一份 schema。"""
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_conf_schema.json")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _cfg_raw_get(cfg, key):
    """读取原始配置值（不补默认值），用于失败时精确回滚。"""
    if cfg is None:
        return _MISSING
    try:
        if key in cfg:
            return cfg[key]
    except Exception:
        pass
    try:
        return getattr(cfg, key)
    except Exception:
        return _MISSING


def _cfg_set(cfg, key, value):
    """写入配置对象；优先使用 dict 接口，兼容属性式配置对象。"""
    try:
        cfg[key] = value
        return
    except Exception:
        setattr(cfg, key, value)


def _coerce_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "off", "no", "")
    return bool(value)


def _coerce_int(value, default, minimum, maximum):
    try:
        if isinstance(value, bool):
            raise ValueError("bool is not an int config value")
        return max(minimum, min(maximum, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _read_config_values(cfg):
    """读取并规范化全部插件配置；读取接口与运行逻辑使用同一套结果。"""
    values = {}
    for key in _CONFIG_KEYS:
        default = _CONFIG_DEFAULTS[key]
        raw = _cfg_get(cfg, key, default)
        if key in _CONFIG_BOOL_KEYS:
            values[key] = _coerce_bool(raw, default)
        else:
            lo, hi = _CONFIG_INT_RANGES[key]
            values[key] = _coerce_int(raw, default, lo, hi)
    return values


def _effective_config(values):
    """把保存值转换为实际运行值：性能测量诊断与实验总开关互斥。"""
    effective = dict(values)
    effective["measure_enabled"] = bool(values.get("measure_enabled") and not values.get("experimental_enabled"))
    return effective


def _validate_config_patch(body):
    """校验 WebUI 提交的配置字段；返回 (patch, error)。"""
    schema = _load_conf_schema()
    patch = {}
    for key in _CONFIG_KEYS:
        if key not in body:
            continue
        raw = body[key]
        label = (schema.get(key) or {}).get("description") or key
        if key in _CONFIG_BOOL_KEYS:
            if isinstance(raw, bool):
                value = raw
            elif isinstance(raw, str):
                text = raw.strip().lower()
                if text in ("true", "1", "yes", "on"):
                    value = True
                elif text in ("false", "0", "no", "off"):
                    value = False
                else:
                    return None, f"「{label}」需为开启或关闭"
            elif isinstance(raw, int) and raw in (0, 1):
                value = bool(raw)
            else:
                return None, f"「{label}」需为开启或关闭"
            patch[key] = value
            continue
        lo, hi = _CONFIG_INT_RANGES[key]
        if isinstance(raw, bool):
            return None, f"「{label}」需为整数"
        if isinstance(raw, float):
            if not raw.is_integer():
                return None, f"「{label}」需为整数"
            number = int(raw)
        elif isinstance(raw, int):
            number = raw
        elif isinstance(raw, str):
            try:
                number = int(raw.strip())
            except (TypeError, ValueError):
                return None, f"「{label}」需为整数"
        else:
            return None, f"「{label}」需为整数"
        if number < lo or number > hi:
            return None, f"「{label}」需在 {lo}–{hi} 之间"
        patch[key] = number
    return patch, None


async def _persist_config(cfg):
    """调用 AstrBotConfig 的官方保存方法；同时兼容同步与异步实现。"""
    if cfg is None:
        return False
    errors = []
    for name in ("save_config", "save"):
        fn = getattr(cfg, name, None)
        if not callable(fn):
            continue
        try:
            result = fn()
            if inspect.isawaitable(result):
                await result
            return True
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    if errors:
        raise RuntimeError("；".join(errors))
    return False


def _measure_active():
    """按请求序号采样；诊断关闭时保留无锁快速旁路。"""
    if not _state.get("measure_enabled"):
        return False
    with _state["lock"]:
        if not _state.get("measure_enabled"):
            return False
        seq = int(_state.get("measure_seq", 0)) + 1
        _state["measure_seq"] = seq
        return seq % max(1, int(_state.get("measure_sample", 1000))) == 0


def _measure_record_key(elapsed):
    # 计时在锁外完成，只在这里短暂锁定更新聚合值。
    with _state["lock"]:
        if not _state.get("measure_enabled"):
            return
        m = _state["measure_key"]
        m["count"] += 1
        m["sum"] += elapsed
        if elapsed > m["max"]:
            m["max"] = elapsed


def _measure_record_lock(wait, hold):
    # 调用点可能已经持有 RLock；重入不会改变缓存临界区语义。
    with _state["lock"]:
        if not _state.get("measure_enabled"):
            return
        m = _state["measure_lock"]
        if wait:
            m["wait_count"] += 1
            m["wait_sum"] += wait
            if wait > m["wait_max"]:
                m["wait_max"] = wait
        if hold:
            m["hold_count"] += 1
            m["hold_sum"] += hold
            if hold > m["hold_max"]:
                m["hold_max"] = hold


def _measure_record_hit(key):
    """记录采样命中前缀；OrderedDict 硬限制内存，计数代表采样命中。"""
    with _state["lock"]:
        if not _state.get("measure_enabled"):
            return
        prefixes = _state["measure_hits_by_prefix"]
        p = key[:12]
        prefixes[p] = prefixes.get(p, 0) + 1
        prefixes.move_to_end(p)
        limit = max(32, int(_state.get("measure_prefix_max", 512)))
        while len(prefixes) > limit:
            prefixes.popitem(last=False)


def _measure_track_insert_unlocked(key):
    """记录诊断开启后新进入缓存的 Schema；调用方必须持有共享锁。"""
    if _state.get("measure_enabled"):
        tracked = _state["measure_tracked_hits"]
        tracked[key] = 0


def _measure_track_hit_unlocked(key):
    """仅对测量期间新建的跟踪项累计真实命中次数。"""
    if _state.get("measure_enabled"):
        tracked = _state["measure_tracked_hits"]
        if key in tracked:
            tracked[key] += 1


def _measure_track_evict_unlocked(key):
    """淘汰计数为真实总量；一次性项仅统计测量期间完整跟踪的条目。"""
    if not _state.get("measure_enabled"):
        return
    _state["measure_evicted"] = _state.get("measure_evicted", 0) + 1
    tracked = _state["measure_tracked_hits"]
    hits = tracked.pop(key, None)
    if hits == 0:
        _state["measure_once"] = _state.get("measure_once", 0) + 1


def _measure_record_fallback():
    with _state["lock"]:
        if _state.get("measure_enabled"):
            _state["measure_fallback"] = _state.get("measure_fallback", 0) + 1


def _make_wrapper(orig):
    """创建独立闭包；共享锁只保护状态，昂贵的原生校验始终在锁外。"""
    wrapper_state = {"enabled": True, "threadsafe": True, "version": _VERSION}

    def fast_validate(instance, schema, cls=None, *args, **kwargs):
        with _state["lock"]:
            wrapper_enabled = wrapper_state["enabled"]
        if not wrapper_enabled:
            return orig(instance, schema, cls, *args, **kwargs)

        if schema is not jsonschema.Draft202012Validator.META_SCHEMA:
            return orig(instance, schema, cls, *args, **kwargs)
        # jsonschema.validate 的 instance/schema 本身支持位置或关键字传参，
        # wrapper 显式绑定二者后，两种写法都进入同一缓存路径。cls=None 与
        # 显式 Draft202012Validator 等价；其他 cls/构造参数可能改变语义，安全旁路。
        cacheable_cls = cls is None or cls is jsonschema.Draft202012Validator
        if not cacheable_cls or args or kwargs:
            if _state.get("measure_enabled"):
                _measure_record_fallback()
            return _call_native(orig, instance, schema, cls, args, kwargs)

        measure_this = _measure_active()
        key_t0 = time.perf_counter() if measure_this else 0.0
        try:
            key = _build_key(instance)
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            if measure_this:
                _measure_record_key(time.perf_counter() - key_t0)
            if _state.get("measure_enabled"):
                _measure_record_fallback()
            if _experimental_on("experimental_debug_logging"):
                logger.debug("[schema-cache] 参数不可缓存，回退原生校验：%s", exc)
            return _call_native(orig, instance, schema, cls, args, kwargs)
        if measure_this:
            _measure_record_key(time.perf_counter() - key_t0)

        single_flight = _stable_on("experimental_single_flight")
        sample = _experimental_on("experimental_performance_sampling")
        wait_event = None
        owner_event = None
        pending_full = False
        while True:
            hit_started = time.perf_counter() if sample else 0.0
            lock_wait_t0 = time.perf_counter() if measure_this else 0.0
            with _state["lock"]:
                if measure_this:
                    _measure_record_lock(time.perf_counter() - lock_wait_t0, 0.0)
                    lock_hold_t0 = time.perf_counter()
                cache = _state["cache"]
                if key in cache:
                    # 已进入共享锁，全部用 unlocked 变体，避免重复加解锁。
                    _state["hits"] += 1
                    if _state.get("measure_enabled"):
                        _measure_track_hit_unlocked(key)
                    _state["saved"] += _avg_native_seconds_unlocked()
                    if _stable_on_unlocked("experimental_hot_schema_protection"):
                        _record_hot_hit_unlocked(cache, key)
                    cache.move_to_end(key)
                    _record_adaptive_lookup_unlocked(True)
                    if sample:
                        _state["sample_hits"].append(time.perf_counter() - hit_started)
                    if measure_this:
                        _measure_record_hit(key)
                        _measure_record_lock(0.0, time.perf_counter() - lock_hold_t0)
                    return None

                pending = _state["pending"]
                if single_flight and key in pending:
                    wait_event = pending[key]
                elif single_flight and len(pending) >= int(_state.get("pending_max", 1024)):
                    # pending 达到软上限时不再登记 owner，直接回退原生校验。
                    wait_event = None
                    _state["misses"] += 1
                    _state["single_flight_bypassed"] += 1
                    _record_adaptive_lookup(False)
                    pending_full = True
                    if measure_this:
                        _measure_record_lock(0.0, time.perf_counter() - lock_hold_t0)
                    break
                else:
                    wait_event = None
                    pending_full = False
                    if single_flight:
                        owner_event = threading.Event()
                        pending[key] = owner_event
                    _state["misses"] += 1
                    _record_adaptive_lookup(False)
                    if measure_this:
                        _measure_record_lock(0.0, time.perf_counter() - lock_hold_t0)
                    break

            # 等待者不持锁；超时后仅当 pending 仍指向自己等待的 Event 时才接管。
            # 多个等待者同时超时也只有一个能替换 owner；旧 owner 的 finally
            # 会因 Event 身份不匹配而保留新 owner 记录，避免误删新任务。
            if wait_event is not None:
                if wait_event.wait(timeout=_SINGLE_FLIGHT_WAIT_TIMEOUT):
                    continue
                with _state["lock"]:
                    if key in _state["cache"]:
                        continue
                    if _state["pending"].get(key) is not wait_event:
                        continue
                    owner_event = threading.Event()
                    _state["pending"][key] = owner_event
                    pending_full = False
                    _state["single_flight_timeouts"] += 1
                    _state["misses"] += 1
                    _record_adaptive_lookup(False)
                break

        if pending_full:
            if _state.get("measure_enabled"):
                _measure_record_fallback()
            return _call_native(orig, instance, schema, cls, args, kwargs, sample=sample)

        started = time.perf_counter()
        try:
            result = orig(instance, schema, cls, *args, **kwargs)
        except BaseException:
            elapsed = time.perf_counter() - started
            with _state["lock"]:
                _state["failed"] += 1
                _record_native_sample_unlocked(elapsed)
                if sample:
                    _state["sample_misses"].append(elapsed)
            if _experimental_on("experimental_debug_logging"):
                logger.debug("[schema-cache] 原生缓存校验失败，异常继续向上抛出")
            raise
        else:
            elapsed = time.perf_counter() - started
            evicted = 0
            try:
                with _state["lock"]:
                    _record_native_sample_unlocked(elapsed)
                    if sample:
                        _state["sample_misses"].append(elapsed)
                    cache = _state["cache"]
                    if _stable_on_unlocked("experimental_hot_schema_protection"):
                        _insert_hot_key_unlocked(cache, key, 1)
                    else:
                        cache[key] = 1
                    if _state.get("measure_enabled"):
                        _measure_track_insert_unlocked(key)
                    cache.move_to_end(key)
                    limit = _effective_cache_max()
                    while len(cache) > limit:
                        _evict_one_unlocked(cache)
                        evicted += 1
            except Exception as cache_exc:
                # 缓存维护失败不能改变已经成功的原生校验结果。
                if _experimental_on("experimental_debug_logging"):
                    logger.debug("[schema-cache] 缓存写入失败，已保留原生校验结果：%s", cache_exc)
            if evicted and _experimental_on("experimental_debug_logging"):
                logger.debug("[schema-cache] 本次缓存淘汰 %d 项", evicted)
            return result
        finally:
            # 无论原生校验、统计或缓存写入如何结束，都唤醒等待者并清理自己的记录。
            if owner_event is not None:
                with _state["lock"]:
                    if _state["pending"].get(key) is owner_event:
                        _state["pending"].pop(key, None)
                    owner_event.set()

    fast_validate.__name__ = "_schema_cache_validate_wrapper"
    fast_validate.__doc__ = "可安全停用的 jsonschema.validate 缓存包装器"
    fast_validate.__dict__[_MARK] = True
    fast_validate.__wrapped__ = orig
    wrapper_state["code"] = fast_validate.__code__
    fast_validate._schema_cache_wrapper_state = wrapper_state
    return fast_validate, wrapper_state


def _get_own_wrapper_state(callable_obj):
    """只识别真正的本插件包装器，不把 wraps 复制的属性误认成包装器。

    functools.wraps 会复制被包装函数的 __dict__，所以不能只看 _MARK。
    本插件包装器状态中保存了创建时的 code object；只有函数自身 code
    与该对象一致，才算真正的包装器。第三方外层包装器即使复制了属性，
    其 code object 也不同。
    """
    state = getattr(callable_obj, "_schema_cache_wrapper_state", None)
    if not isinstance(state, dict):
        return None
    if getattr(callable_obj, "__code__", None) is not state.get("code"):
        return None
    return state


def _find_own_wrapper(callable_obj, target=None, max_depth=64):
    """沿 __wrapped__ 链查找真正的本插件包装器。"""
    current = callable_obj
    seen = set()
    for _ in range(max_depth):
        if current is None or id(current) in seen:
            return None
        seen.add(id(current))
        if target is not None and current is target:
            return _get_own_wrapper_state(current)
        state = _get_own_wrapper_state(current)
        if state is not None:
            return state
        current = getattr(current, "__wrapped__", None)
    return None


def _is_pristine_jsonschema_validate(callable_obj):
    """确认入口仍是 jsonschema 自带的 validate，而非预先安装的第三方包装器。

    缓存命中会跳过被包装函数，因此只有在能够确认底层入口是
    jsonschema.validators.validate 原函数时才允许首次安装。若第三方插件
    已经提前包装/替换入口，保守跳过，避免其日志、监控或附加逻辑被缓存命中绕过。
    """
    validators_module = getattr(jsonschema, "validators", None)
    native = getattr(validators_module, "validate", None)
    if callable_obj is not native:
        return False

    code = getattr(callable_obj, "__code__", None)
    module_file = getattr(validators_module, "__file__", None)
    if code is None or not module_file:
        return False
    if getattr(callable_obj, "__module__", None) != "jsonschema.validators":
        return False
    if code.co_name != "validate":
        return False

    try:
        code_file = os.path.normcase(os.path.realpath(code.co_filename))
        module_file = os.path.normcase(os.path.realpath(module_file))
        # 常规安装中两者均为 validators.py。遇到 zipimport/冻结包等无法
        # 可靠确认来源的环境时宁可不启用缓存，也不冒险覆盖第三方包装器。
        return code_file == module_file
    except (OSError, TypeError, ValueError):
        return False


def _call_native(orig, instance, schema, cls, args, kwargs, sample=False):
    """执行原生校验并同步统计；原生校验本身不持共享锁。"""
    started = time.perf_counter()
    try:
        result = orig(instance, schema, cls, *args, **kwargs)
    except Exception:
        elapsed = time.perf_counter() - started
        with _state["lock"]:
            _state["failed"] += 1
            _record_native_sample_unlocked(elapsed)
            if sample:
                _state["sample_misses"].append(elapsed)
        if _experimental_on("experimental_debug_logging"):
            logger.debug("[schema-cache] 原生校验失败，已按原行为抛出异常")
        raise
    elapsed = time.perf_counter() - started
    with _state["lock"]:
        _record_native_sample_unlocked(elapsed)
        if sample:
            _state["sample_misses"].append(elapsed)
    return result


def _apply_patch_unlocked():
    current = jsonschema.validate
    current_wrapper = _state.get("wrapper")
    wrapper_state = _state.get("wrapper_state")

    # 热重载升级时不能继续复用旧版本闭包，否则新版本的并发修复不会生效。
    # 若旧包装器仍是入口本身，可安全卸下并安装当前版本；若被第三方包在外层，
    # 则只旁路旧闭包并要求完整重启，绝不重排第三方包装链。
    if wrapper_state is not None and wrapper_state.get("version") != _VERSION:
        if current is current_wrapper:
            wrapper_state["enabled"] = False
            if _state.get("orig") is not None:
                jsonschema.validate = _state["orig"]
                current = jsonschema.validate
            _state["wrapper"] = None
            _state["wrapper_state"] = None
            _state["enabled"] = False
            _state["applied"] = False
            current_wrapper = None
            wrapper_state = None
            logger.info("[schema-cache] 已卸下旧版本缓存包装器，准备安装 %s", _VERSION)
        else:
            found_old = _find_own_wrapper(current, current_wrapper)
            if found_old is wrapper_state:
                wrapper_state["enabled"] = False
                _state["enabled"] = False
                _state["applied"] = False
                logger.warning(
                    "[schema-cache] 旧版本缓存包装器仍位于第三方包装链内部，已旁路旧缓存；"
                    "请完整重启 AstrBot 后启用新版本"
                )
                return False
            _state["wrapper"] = None
            _state["wrapper_state"] = None
            current_wrapper = None
            wrapper_state = None

    # v1.1.3 及更早共享状态中的包装器没有并发锁。若它仍是入口本身，
    # 安全卸下后再安装线程安全包装器；若被第三方包在外层，则只旁路旧缓存
    # 并跳过重装，绝不把新缓存层移到第三方包装器外侧。
    if wrapper_state is not None and not wrapper_state.get("threadsafe", False):
        if current is current_wrapper:
            wrapper_state["enabled"] = False
            if _state.get("orig") is not None:
                jsonschema.validate = _state["orig"]
                current = jsonschema.validate
            _state["wrapper"] = None
            _state["wrapper_state"] = None
            _state["enabled"] = False
            _state["applied"] = False
            current_wrapper = None
            wrapper_state = None
            logger.info("[schema-cache] 已安全替换旧版无锁包装器")
        else:
            found_old = _find_own_wrapper(current, current_wrapper)
            if found_old is wrapper_state:
                wrapper_state["enabled"] = False
                _state["enabled"] = False
                _state["applied"] = False
                logger.warning(
                    "[schema-cache] 检测到第三方包装器包裹的旧版无锁缓存层；"
                    "已旁路旧缓存并跳过重装，请完整重启 AstrBot 以恢复安全缓存"
                )
                return False
            # 旧包装器已不在入口调用链，清除陈旧句柄后按当前入口继续判断。
            _state["wrapper"] = None
            _state["wrapper_state"] = None
            current_wrapper = None
            wrapper_state = None

    # 已有包装器：优先在当前调用链中原位重新启用，绝不重建，
    # 也不把缓存层移动到第三方包装器外层。
    if current_wrapper is not None and wrapper_state is not None:
        if current is current_wrapper:
            wrapper_state["enabled"] = True
            _state["enabled"] = True
            _state["applied"] = True
            return True
        found_state = _find_own_wrapper(current, current_wrapper)
        if found_state is wrapper_state:
            wrapper_state["enabled"] = True
            _state["enabled"] = True
            _state["applied"] = True
            logger.info("[schema-cache] 在当前调用链中找到本插件补丁，已原位重新启用")
            return True

        # 若入口已经恢复为 jsonschema 原函数，说明本插件的旧包装器已被
        # 正常移除，可以安全地重新安装。否则入口可能被不暴露 __wrapped__
        # 的第三方包装器包住/替换；保留该包装器并禁用旧缓存闭包，绝不在外层
        # 新装缓存，否则命中时会绕过第三方逻辑。
        if not _is_pristine_jsonschema_validate(current):
            wrapper_state["enabled"] = False
            _state["enabled"] = False
            _state["applied"] = False
            logger.warning(
                "[schema-cache] 当前 jsonschema.validate 已被外部包装或替换，"
                "无法确认本插件包装器位置；已旁路旧缓存并跳过安装，以保护第三方逻辑"
            )
            return False

    # 共享状态不存在但旧版包装器仍在可见调用链中：精确识别后旁路，
    # 本次不重排第三方包装链。升级自 v1.1.1 或更早版本建议完整重启。
    orphan_state = _find_own_wrapper(current)
    if orphan_state is not None:
        orphan_state["enabled"] = False
        _state["enabled"] = False
        _state["applied"] = False
        logger.warning(
            "[schema-cache] 检测到无人认领的遗留包装器；已安全旁路，本次跳过补丁。"
            "从 v1.1.1 或更早版本升级时，请完整重启 AstrBot 后再启用"
        )
        return False

    # 若入口带有 wraps 复制来的标记，但无法按 code object 识别，不能冒险处理。
    if getattr(current, _MARK, False):
        _state["enabled"] = False
        _state["applied"] = False
        logger.warning(
            "[schema-cache] 发现无法安全识别的包装器标记，跳过补丁以保护第三方调用链"
        )
        return False

    # 首次安装必须确认入口是 jsonschema 自带原函数。若第三方插件先于本插件
    # 包装/替换了入口，缓存命中将跳过它的逻辑，因此宁可不启用缓存。
    if not _is_pristine_jsonschema_validate(current):
        if wrapper_state is not None:
            wrapper_state["enabled"] = False
        _state["enabled"] = False
        _state["applied"] = False
        logger.warning(
            "[schema-cache] jsonschema.validate 不是可确认的原生入口（可能已被其它插件包装），"
            "为避免缓存命中绕过第三方逻辑，本次跳过安装"
        )
        return False

    # 第一次安装，或入口已恢复到原生函数：正常安装。
    _state["orig"] = current
    if _state.get("cache") is None:
        _state["cache"] = OrderedDict()
    wrapper, wrapper_state = _make_wrapper(current)
    _state["wrapper"] = wrapper
    _state["wrapper_state"] = wrapper_state
    _state["enabled"] = True
    jsonschema.validate = wrapper
    _state["applied"] = jsonschema.validate is wrapper
    logger.info(
        "[schema-cache] 已代理 jsonschema.validate（缓存上限 %d 条），生效=%s",
        _state["cache_max"], _state["applied"],
    )
    return _state["applied"]


def _apply_patch():
    with _state["lock"]:
        return _apply_patch_unlocked()


def _self_test_unlocked():
    if _ToolSchema is None or not _state["enabled"]:
        return

    params = {
        "type": "object",
        "properties": {"__schema_cache_self_test__": {"type": "string"}},
    }
    test_key = None
    cache = _state["cache"]
    cache_before = cache.copy()
    stats_before = {
        "hits": _state["hits"],
        "misses": _state["misses"],
        "failed": _state["failed"],
        "saved": _state["saved"],
        "native": tuple(_state["native"]),
        "native_sample_seq": _state.get("native_sample_seq", 0),
        "adaptive_hits": _state.get("adaptive_hits", 0),
        "adaptive_misses": _state.get("adaptive_misses", 0),
        "adaptive_limit": _state.get("adaptive_limit", _state["cache_max"]),
        "sample_hits": tuple(_state.get("sample_hits", ())),
        "sample_misses": tuple(_state.get("sample_misses", ())),
        "single_flight_timeouts": _state.get("single_flight_timeouts", 0),
        "single_flight_bypassed": _state.get("single_flight_bypassed", 0),
        "measure_key": dict(_state.get("measure_key", {})),
        "measure_lock": dict(_state.get("measure_lock", {})),
        "measure_evicted": _state.get("measure_evicted", 0),
        "measure_fallback": _state.get("measure_fallback", 0),
        "measure_once": _state.get("measure_once", 0),
        "measure_hits_by_prefix": OrderedDict(_state.get("measure_hits_by_prefix", {})),
        "measure_tracked_hits": dict(_state.get("measure_tracked_hits", {})),
        "measure_seq": _state.get("measure_seq", 0),
    }
    try:
        # 确保本轮自检从一次 MISS 开始；结束时完整恢复缓存与统计快照，
        # 不留下测试键，也不挤掉真实 LRU 条目或污染平均耗时。
        test_key = _build_key(params)
        cache.pop(test_key, None)
        _remove_hot_key_unlocked(test_key)
        hits_before = _state["hits"]
        misses_before = _state["misses"]
        t0 = time.perf_counter()
        for i in range(3):
            _ToolSchema(
                name="schema_cache_selftest_%d" % i,
                description="schema cache self test",
                parameters=params,
            )
        cost_ms = (time.perf_counter() - t0) * 1000
        hit_delta = _state["hits"] - hits_before
        miss_delta = _state["misses"] - misses_before
        if hit_delta >= 2 and miss_delta >= 1:
            logger.info(
                "[schema-cache] 自检通过：3 次构造 %.2f ms，MISS +%d，HIT +%d",
                cost_ms, miss_delta, hit_delta,
            )
        else:
            logger.warning(
                "[schema-cache] 自检未确认缓存命中：3 次构造 %.2f ms，MISS +%d，HIT +%d；"
                "请检查 AstrBot 当前版本的 ToolSchema 校验调用路径",
                cost_ms, miss_delta, hit_delta,
            )
    except Exception as e:
        logger.error("[schema-cache] 自检失败: %s", e)
    finally:
        cache.clear()
        cache.update(cache_before)
        _state["hits"] = stats_before["hits"]
        _state["misses"] = stats_before["misses"]
        _state["failed"] = stats_before["failed"]
        _state["saved"] = stats_before["saved"]
        _state["native"].clear()
        _state["native"].extend(stats_before["native"])
        _state["native_sample_seq"] = stats_before["native_sample_seq"]
        _state["adaptive_hits"] = stats_before["adaptive_hits"]
        _state["adaptive_misses"] = stats_before["adaptive_misses"]
        _state["adaptive_limit"] = stats_before["adaptive_limit"]
        _state["sample_hits"].clear()
        _state["sample_hits"].extend(stats_before["sample_hits"])
        _state["sample_misses"].clear()
        _state["sample_misses"].extend(stats_before["sample_misses"])
        _state["single_flight_timeouts"] = stats_before["single_flight_timeouts"]
        _state["single_flight_bypassed"] = stats_before["single_flight_bypassed"]
        _state["measure_key"] = stats_before["measure_key"]
        _state["measure_lock"] = stats_before["measure_lock"]
        _state["measure_evicted"] = stats_before["measure_evicted"]
        _state["measure_fallback"] = stats_before["measure_fallback"]
        _state["measure_once"] = stats_before["measure_once"]
        _state["measure_hits_by_prefix"] = stats_before["measure_hits_by_prefix"]
        _state["measure_tracked_hits"] = stats_before["measure_tracked_hits"]
        _state["measure_seq"] = stats_before["measure_seq"]
        if _stable_on_unlocked("experimental_hot_schema_protection"):
            _rebuild_hot_index_unlocked()


def _self_test():
    # 同步自检整体持共享 RLock；自检中的包装器调用可重入，真实请求不会被快照恢复覆盖。
    with _state["lock"]:
        return _self_test_unlocked()


def _remove_patch_unlocked():
    if not _state["applied"]:
        return
    try:
        # 先禁用本轮闭包。若外层已有其它插件包装器，不强行覆盖它。
        wrapper_state = _state.get("wrapper_state")
        if wrapper_state is not None:
            wrapper_state["enabled"] = False
        _state["enabled"] = False
        if jsonschema.validate is _state.get("wrapper") and _state["orig"] is not None:
            jsonschema.validate = _state["orig"]
        _state["applied"] = False
        # 缓存内容与校验入口无关，保留下来，重载后可以直接继续命中。
        logger.info(
            "[schema-cache] 已停用补丁（命中 %d / 未命中 %d / 失败 %d）",
            _state["hits"], _state["misses"], _state["failed"],
        )
    except Exception as e:
        logger.error("[schema-cache] 停用补丁失败: %s", e)


def _remove_patch():
    with _state["lock"]:
        return _remove_patch_unlocked()


if _API_OK:

    @register(
        _PLUGIN_NAME,
        "fk",
        "让您的陪伴角色（您最喜爱的虚拟人物）回复消息尽量更加流畅、迅速！",
        _VERSION,
    )
    class SchemaCachePlugin(Star):
        # AstrBot 实例化插件时传的是 cls(context=..., config=plugin_config)；
        # 若构造器只接受 context，框架会吞掉 TypeError 并用无 config 的方式重建，
        # 结果 self.config 恒为 None、配置项永远读不到。这里显式接收 config。
        def __init__(self, context: Context, config=None, **kwargs):
            super().__init__(context)
            if config is not None:
                self.config = config
            self._selftest_task = None
            if _WEB_OK and hasattr(context, "register_web_api"):
                routes = [
                    (f"/{_PLUGIN_NAME}/stats", self.page_stats, ["GET"], "Schema 缓存统计"),
                    (f"/{_PLUGIN_NAME}/config", self.page_get_config, ["GET"], "读取 Schema 缓存配置"),
                    (f"/{_PLUGIN_NAME}/config", self.page_set_config, ["POST"], "保存 Schema 缓存配置"),
                ]
                for route, handler, methods, desc in routes:
                    try:
                        context.register_web_api(route, handler, methods, desc)
                    except Exception as exc:
                        logger.warning("[schema-cache] 注册页面接口 %s 失败: %s", route, exc)

        async def page_stats(self, payload=None):
            """返回缓存实时统计；锁内仅复制快照，JSON 在锁外构造。"""
            with _state["lock"]:
                hits = int(_state["hits"])
                misses = int(_state["misses"])
                failed = int(_state["failed"])
                size = len(_state["cache"])
                applied = bool(_state["applied"])
                enabled = bool(_state["enabled"])
                cache_max = int(_state["cache_max"])
                saved = float(_state["saved"])
                native = tuple(_state["native"])
                native_sample_rate = int(_state.get("native_sample_rate", 1))
                sampling_on = bool(_state.get("experimental_enabled") and _state.get("experimental_performance_sampling"))
                sample_hits = tuple(_state["sample_hits"]) if sampling_on else ()
                sample_misses = tuple(_state["sample_misses"]) if sampling_on else ()
                adaptive_limit = int(_state.get("adaptive_limit", cache_max))
                adaptive_on = bool(_state.get("experimental_enabled") and _state.get("experimental_adaptive_cache"))
                experimental_on = bool(_state.get("experimental_enabled"))
                pending_count = len(_state.get("pending", {}))
                pending_max = int(_state.get("pending_max", _SINGLE_FLIGHT_PENDING_MAX))
                single_flight_timeouts = int(_state.get("single_flight_timeouts", 0))
                single_flight_bypassed = int(_state.get("single_flight_bypassed", 0))
                measure_on = bool(_state.get("measure_enabled"))
                measure_sample = int(_state.get("measure_sample", 1000))
                measure_prefix_limit = int(_state.get("measure_prefix_max", 512))
                key_m = dict(_state.get("measure_key", {})) if measure_on else {}
                lock_m = dict(_state.get("measure_lock", {})) if measure_on else {}
                evicted_m = int(_state.get("measure_evicted", 0)) if measure_on else 0
                fallback_m = int(_state.get("measure_fallback", 0)) if measure_on else 0
                once_m = int(_state.get("measure_once", 0)) if measure_on else 0
                top_m = sorted(_state.get("measure_hits_by_prefix", {}).items(), key=lambda kv: -kv[1])[:10] if measure_on else []
                hot_buckets_n = len(_state.get("hot_buckets", {}))
                hot_heap_n = len(_state.get("hot_freq_heap", []))
            total = hits + misses
            return json_response({
                "applied": applied,
                "enabled": enabled,
                "hits": hits,
                "misses": misses,
                "failed": failed,
                "total": total,
                "hit_rate": round(hits / total * 100, 2) if total else 0,
                "cache_size": size,
                "cache_max": cache_max,
                "effective_cache_max": adaptive_limit if adaptive_on else cache_max,
                "avg_native_ms": round((sum(native) / len(native) * 1000), 2) if native else 0,
                "native_samples": len(native),
                "native_sample_rate": native_sample_rate,
                "saved_seconds": round(saved, 1),
                "experimental_enabled": experimental_on,
                "single_flight": {
                    "pending": pending_count,
                    "pending_max": pending_max,
                    "timeouts": single_flight_timeouts,
                    "bypassed": single_flight_bypassed,
                },
                "sampling": {
                    "enabled": sampling_on,
                    "hit_samples": len(sample_hits),
                    "miss_samples": len(sample_misses),
                    "avg_hit_us": round(sum(sample_hits) / len(sample_hits) * 1000000, 2) if sample_hits else 0,
                    "avg_miss_ms": round(sum(sample_misses) / len(sample_misses) * 1000, 2) if sample_misses else 0,
                },
                "version": _VERSION,
                "measure": {
                    "enabled": measure_on,
                    "sample_every": measure_sample,
                    "key": {
                        "count": key_m.get("count", 0),
                        "avg_us": round(key_m.get("sum", 0.0) / key_m["count"] * 1e6, 2) if key_m.get("count") else 0,
                        "max_us": round(key_m.get("max", 0.0) * 1e6, 2),
                    },
                    "lock": {
                        "wait_avg_us": round(lock_m.get("wait_sum", 0.0) / lock_m["wait_count"] * 1e6, 2) if lock_m.get("wait_count") else 0,
                        "wait_max_us": round(lock_m.get("wait_max", 0.0) * 1e6, 2),
                        "hold_avg_us": round(lock_m.get("hold_sum", 0.0) / lock_m["hold_count"] * 1e6, 2) if lock_m.get("hold_count") else 0,
                        "hold_max_us": round(lock_m.get("hold_max", 0.0) * 1e6, 2),
                    },
                    "evicted": evicted_m,
                    "fallback": fallback_m,
                    "once_schema_evicted": once_m,
                    "once_schema_scope": "测量开启后新写入缓存且全程跟踪的条目；未跟踪的历史缓存项不计入",
                    "prefix_sampled_hits": True,
                    "prefix_limit": measure_prefix_limit,
                    "tracked_schema_count": len(_state.get("measure_tracked_hits", {})) if measure_on else 0,
                    "hot_buckets": hot_buckets_n,
                    "hot_heap": hot_heap_n,
                    "top_prefixes": [{"prefix": p, "hits": n} for p, n in top_m],
                },
            })

        @staticmethod
        def _dashboard_authenticated():
            """配置读写接口只接受已登录 AstrBot WebUI 的请求。"""
            try:
                return _web_request is not None and bool(getattr(_web_request, "username", None))
            except Exception:
                return False

        @staticmethod
        def _config_can_save(cfg):
            return cfg is not None and any(
                callable(getattr(cfg, name, None)) for name in ("save_config", "save")
            )

        @staticmethod
        async def _read_json_payload(payload):
            """兼容 AstrBot 通过请求对象或回调参数传入 JSON。"""
            body = None
            if _web_request is not None:
                try:
                    json_fn = getattr(_web_request, "json", None)
                    if callable(json_fn):
                        result = json_fn(default={})
                        if inspect.isawaitable(result):
                            result = await result
                        if isinstance(result, dict) and result:
                            body = result
                except Exception:
                    pass
                if body is None:
                    try:
                        get_json = getattr(_web_request, "get_json", None)
                        if callable(get_json):
                            result = get_json(silent=True)
                            if inspect.isawaitable(result):
                                result = await result
                            if isinstance(result, dict) and result:
                                body = result
                    except Exception:
                        pass
            if body is None and isinstance(payload, dict):
                body = payload
            if body is None and isinstance(payload, str):
                try:
                    parsed = json.loads(payload)
                    if isinstance(parsed, dict):
                        body = parsed
                except Exception:
                    body = None
            return body if isinstance(body, dict) else {}

        def _cancel_pending_selftest(self):
            task = getattr(self, "_selftest_task", None)
            if task is not None and not task.done():
                task.cancel()
            self._selftest_task = None

        async def page_get_config(self, payload=None):
            """读取插件配置、默认值与对应 schema，供 WebUI 设置页渲染。"""
            try:
                if not self._dashboard_authenticated():
                    return json_response({"ok": False, "error": "需要登录 AstrBot WebUI 后访问"})
                cfg = getattr(self, "config", None)
                return json_response({
                    "ok": True,
                    "config": _read_config_values(cfg),
                    "defaults": dict(_CONFIG_DEFAULTS),
                    "schema": _load_conf_schema(),
                    "can_save": self._config_can_save(cfg),
                    "version": _VERSION,
                })
            except Exception as exc:
                return json_response({"ok": False, "error": str(exc)})

        async def page_set_config(self, payload=None):
            """保存插件配置并立即应用到运行中的缓存状态；不改写宿主配置。"""
            try:
                if not self._dashboard_authenticated():
                    return json_response({"ok": False, "error": "需要登录 AstrBot WebUI 后访问"})
                cfg = getattr(self, "config", None)
                if cfg is None:
                    return json_response({"ok": False, "error": "当前插件没有可写入的配置对象"})
                body = await self._read_json_payload(payload)
                if not body:
                    return json_response({"ok": False, "error": "请求内容必须是非空 JSON 对象"})
                patch, error = _validate_config_patch(body)
                if error:
                    return json_response({"ok": False, "error": error})
                if not patch:
                    return json_response({"ok": False, "error": "没有可保存的配置项"})

                current = _read_config_values(cfg)
                final = dict(current)
                final.update(patch)
                if final.get("experimental_enabled") and final.get("measure_enabled"):
                    measure_requested = patch.get("measure_enabled") is True
                    experimental_requested = patch.get("experimental_enabled") is True
                    if measure_requested and not experimental_requested:
                        patch["experimental_enabled"] = False
                    elif experimental_requested and not measure_requested:
                        patch["measure_enabled"] = False
                    else:
                        return json_response({
                            "ok": False,
                            "error": "「启用性能测量诊断」与「实验性功能总开关」不能同时开启",
                        })

                old_values = {key: _cfg_raw_get(cfg, key) for key in patch}
                try:
                    for key, value in patch.items():
                        _cfg_set(cfg, key, value)
                    persisted = await _persist_config(cfg)
                except Exception as exc:
                    for key, old in old_values.items():
                        try:
                            if old is _MISSING:
                                try:
                                    cfg.pop(key, None)
                                except Exception:
                                    pass
                            else:
                                _cfg_set(cfg, key, old)
                        except Exception:
                            pass
                    return json_response({"ok": False, "error": f"保存配置失败：{exc}"})
                if not persisted:
                    for key, old in old_values.items():
                        try:
                            if old is _MISSING:
                                try:
                                    cfg.pop(key, None)
                                except Exception:
                                    pass
                            else:
                                _cfg_set(cfg, key, old)
                        except Exception:
                            pass
                    return json_response({
                        "ok": False,
                        "error": "当前配置对象不支持持久化保存，请使用 AstrBot 原生插件配置页保存",
                    })

                self._cancel_pending_selftest()
                saved_values = _read_config_values(cfg)
                warning = None
                try:
                    self._apply_runtime_values(_effective_config(saved_values), schedule_selftest=False)
                except Exception as apply_exc:
                    warning = f"配置已保存，但应用到运行时失败：{apply_exc}"
                    logger.error("[schema-cache] 应用 WebUI 保存的配置失败: %s", apply_exc)
                result = {
                    "ok": True,
                    "persisted": True,
                    "config": saved_values,
                    "effective": _effective_config(saved_values),
                    "applied": bool(_state.get("applied")),
                    "enabled": bool(_state.get("enabled")),
                    "version": _VERSION,
                }
                if warning:
                    result["warning"] = warning
                return json_response(result)
            except Exception as exc:
                return json_response({"ok": False, "error": str(exc)})

        def _apply_runtime_values(self, values, schedule_selftest=False):
            """把规范化后的配置应用到共享缓存状态与 jsonschema 校验入口。"""
            enabled = values["enabled"]
            cache_max = values["cache_max"]
            experimental_enabled = values["experimental_enabled"]
            measure_enabled = values["measure_enabled"]
            measure_sample = values["measure_sample"]
            native_sample_rate = values["native_sample_rate"]
            self_test_delay = values["self_test_delay"]
            exp_values = {
                "experimental_single_flight": values["experimental_single_flight"],
                "experimental_performance_sampling": values["experimental_performance_sampling"],
                "experimental_adaptive_cache": values["experimental_adaptive_cache"],
                "experimental_hot_schema_protection": values["experimental_hot_schema_protection"],
                "experimental_debug_logging": values["experimental_debug_logging"],
            }
            with _state["lock"]:
                adaptive_was_enabled = bool(_state.get("experimental_enabled") and _state.get("experimental_adaptive_cache"))
                _state["cache_max"] = cache_max
                _state["experimental_enabled"] = experimental_enabled
                was_measure_enabled = bool(_state.get("measure_enabled"))
                _state["measure_enabled"] = measure_enabled
                _state["measure_sample"] = measure_sample
                if int(_state.get("native_sample_rate", 1)) != native_sample_rate:
                    # 采样频率变化后清空旧样本并重置序号，避免不同采样策略混算。
                    _state["native"].clear()
                    _state["native_sample_seq"] = 0
                _state["native_sample_rate"] = native_sample_rate
                if not measure_enabled:
                    _state["measure_tracked_hits"].clear()
                elif not was_measure_enabled:
                    # 开始新一轮精确跟踪；重置上一轮诊断计数，已有缓存条目不冒充完整跟踪样本。
                    _state["measure_tracked_hits"].clear()
                    _state["measure_seq"] = 0
                    _state["measure_key"] = {"count": 0, "sum": 0.0, "max": 0.0}
                    _state["measure_lock"] = {"wait_count": 0, "wait_sum": 0.0, "wait_max": 0.0,
                                              "hold_count": 0, "hold_sum": 0.0, "hold_max": 0.0}
                    _state["measure_evicted"] = 0
                    _state["measure_fallback"] = 0
                    _state["measure_once"] = 0
                    _state["measure_hits_by_prefix"] = OrderedDict()
                for key, value in exp_values.items():
                    if key in ("experimental_single_flight", "experimental_hot_schema_protection"):
                        _state[key] = bool(value)  # 稳定功能：不受实验总开关约束
                    else:
                        _state[key] = bool(experimental_enabled and value)
                if not _state.get("experimental_adaptive_cache"):
                    _state["adaptive_limit"] = cache_max
                elif not adaptive_was_enabled:
                    _state["adaptive_limit"] = min(256, cache_max)
                else:
                    _state["adaptive_limit"] = max(64, min(cache_max, int(_state.get("adaptive_limit", 256))))
                _state["adaptive_hits"] = 0
                _state["adaptive_misses"] = 0
                cache = _state.get("cache")
                if _state.get("experimental_hot_schema_protection"):
                    _rebuild_hot_index_unlocked()
                else:
                    _state["hot_buckets"] = {}
                    _state["hot_freq_heap"] = []
                    _state["hot_freq_set"] = set()
                    _state["hot_key_freq"] = {}
                limit = _effective_cache_max()
                while cache is not None and len(cache) > limit:
                    _evict_one_unlocked(cache)
                logger.info(
                    "[schema-cache] %s配置：enabled=%s，cache_max=%d，实验总开关=%s，实验功能=%s，诊断=%s(1/%d)",
                    "读取" if schedule_selftest else "应用",
                    enabled, cache_max, experimental_enabled,
                    [key for key, value in exp_values.items() if (key in ("experimental_single_flight","experimental_hot_schema_protection") and value) or (experimental_enabled and value)],
                    measure_enabled, measure_sample,
                )
                if not enabled:
                    _remove_patch()
                    orphan_state = _find_own_wrapper(jsonschema.validate)
                    if orphan_state is not None:
                        orphan_state["enabled"] = False
                    logger.info("[schema-cache] 已在配置中关闭缓存，校验入口保持原生")
                    return False
                applied = _apply_patch()

            if applied and schedule_selftest and self_test_delay > 0:
                async def _delayed_self_test():
                    await asyncio.sleep(self_test_delay)
                    _self_test()
                self._selftest_task = asyncio.create_task(_delayed_self_test())
            elif applied and schedule_selftest:
                logger.info("[schema-cache] 已按配置禁用启动自检")
            return applied

        async def initialize(self):
            # 重复初始化（如插件重载）时先取消上一轮尚未执行的自检，避免重复调度。
            self._cancel_pending_selftest()
            cfg = getattr(self, "config", None)
            self._apply_runtime_values(
                _effective_config(_read_config_values(cfg)),
                schedule_selftest=True,
            )

        async def terminate(self):
            # 卸载时取消尚未执行的自检，避免停 plugin 后仍跑一次自检
            task = getattr(self, "_selftest_task", None)
            if task is not None and not task.done():
                task.cancel()
                self._selftest_task = None
            _remove_patch()
