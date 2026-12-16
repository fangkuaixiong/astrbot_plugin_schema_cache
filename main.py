# -*- coding: utf-8 -*-
"""ToolSchema 参数校验缓存（可开关）v1.1.3

在 jsonschema.validate() 入口做代理，仅缓存已经通过官方 META_SCHEMA
校验的 JSON 原生参数对象。非 JSON 原生类型不参与缓存，避免不同 Python
类型被 JSON 序列化成相同内容后发生错误命中。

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
import json
import math
import os
import time
from collections import OrderedDict, deque

import jsonschema
from astrbot.api import logger
try:
    from astrbot.api.web import json_response
    _WEB_OK = True
except Exception:  # pragma: no cover
    _WEB_OK = False

_PLUGIN_NAME = "astrbot_plugin_schema_cache"
_VERSION = "1.1.3"
_MARK = "_schema_cache_wrapper"

# 共享状态挂在 jsonschema 模块上：插件模块被重新导入（热重载）时，
# 新旧实例拿到的是同一个 dict，缓存、计数和包装器句柄都不会丢。
_SHARED_ATTR = "_astrbot_schema_cache_shared"


def _get_shared_state():
    state = getattr(jsonschema, _SHARED_ATTR, None)
    if isinstance(state, dict):
        return state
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


def _avg_native_seconds():
    samples = _state["native"]
    if not samples:
        return 0.0
    return sum(samples) / len(samples)


def _cfg_get(cfg, key, default=None):
    """兼容 dict-like 的 AstrBotConfig，以及普通对象形式的配置。"""
    if cfg is None:
        return default
    try:
        value = cfg.get(key, default)
    except Exception:
        value = getattr(cfg, key, default)
    return default if value is None else value


def _make_wrapper(orig):
    """创建独立闭包，确保旧包装器被其它插件包住后也能安全旁路。"""
    wrapper_state = {"enabled": True}

    def fast_validate(instance, schema, *args, **kwargs):
        if not wrapper_state["enabled"]:
            return orig(instance, schema, *args, **kwargs)

        # 其它 schema 原样透传。META_SCHEMA 的非缓存调用仍计入原生耗时与失败数，
        # 但不计入 MISS，因为它没有参与缓存键查找。
        if schema is not jsonschema.Draft202012Validator.META_SCHEMA:
            return orig(instance, schema, *args, **kwargs)
        if args or kwargs:
            return _call_native(orig, instance, schema, args, kwargs)

        try:
            key = _build_key(instance)
        except (TypeError, ValueError, OverflowError, RecursionError):
            # 非标准对象、循环引用、超深嵌套或无法安全序列化时，
            # 完整回退原生入口，同时仍统计本次原生耗时和可能的校验失败。
            return _call_native(orig, instance, schema, args, kwargs)

        cache = _state["cache"]
        if key in cache:
            _state["hits"] += 1
            _state["saved"] += _avg_native_seconds()
            cache.move_to_end(key)
            return None

        started = time.perf_counter()
        try:
            result = orig(instance, schema, *args, **kwargs)
        except Exception:
            # 校验失败单独计数：它同样占用了 CPU，但不属于"未命中"，
            # 不应拉低命中率；失败结果也绝不写入缓存。
            _state["failed"] += 1
            _state["native"].append(time.perf_counter() - started)
            raise
        # 只有成功完成的原生校验才记作 MISS；失败次数单独统计，
        # 因此 hit_rate = hits / (hits + misses) 不会被失败调用稀释。
        _state["misses"] += 1
        _state["native"].append(time.perf_counter() - started)
        cache[key] = 1
        while len(cache) > _state["cache_max"]:
            cache.popitem(last=False)
        return result

    fast_validate.__name__ = "_schema_cache_validate_wrapper"
    fast_validate.__doc__ = "可安全停用的 jsonschema.validate 缓存包装器"
    fast_validate.__dict__[_MARK] = True
    # 便于使用 functools.wraps 的第三方包装器暴露调用链，
    # 使热重载能够找到并重新启用已有包装器，而不是把缓存层移到外层。
    fast_validate.__wrapped__ = orig
    # 暴露状态句柄，供"配置关闭时沿 __wrapped__ 链禁用孤儿"使用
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


def _call_native(orig, instance, schema, args, kwargs):
    """执行 META_SCHEMA 原生校验并统计耗时/失败（不代表缓存 MISS）。"""
    started = time.perf_counter()
    try:
        result = orig(instance, schema, *args, **kwargs)
    except Exception:
        _state["failed"] += 1
        _state["native"].append(time.perf_counter() - started)
        raise
    _state["native"].append(time.perf_counter() - started)
    return result


def _apply_patch():
    current = jsonschema.validate
    current_wrapper = _state.get("wrapper")
    wrapper_state = _state.get("wrapper_state")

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


def _self_test():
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
    }
    try:
        # 确保本轮自检从一次 MISS 开始；结束时完整恢复缓存与统计快照，
        # 不留下测试键，也不挤掉真实 LRU 条目或污染平均耗时。
        test_key = _build_key(params)
        cache.pop(test_key, None)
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


def _remove_patch():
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


if _API_OK:

    @register(
        _PLUGIN_NAME,
        "fk",
        "缓存已通过校验的工具参数组合，省掉 AstrBot 每轮重复做 JSON Schema 校验的主线程 CPU 开销。机器越弱、装的插件越多，收益越明显；高配设备通常感觉不到速度变化，但能减少无谓占用，高并发时更稳。插件不改动 AstrBot 核心文件，可在配置里随时开关；如果 AstrBot 更新导致插件失效，会继续跟进适配。有问题欢迎到 GitHub 反馈。",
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
                try:
                    context.register_web_api(
                        f"/{_PLUGIN_NAME}/stats",
                        self.page_stats,
                        ["GET"],
                        "Schema 缓存统计",
                    )
                except Exception as exc:
                    logger.warning("[schema-cache] 注册统计页面接口失败: %s", exc)

        async def page_stats(self):
            """返回缓存实时统计，供独立插件页面展示。"""
            hits = _state["hits"]
            misses = _state["misses"]
            failed = _state["failed"]
            total = hits + misses
            cache = _state["cache"]
            return json_response({
                "applied": bool(_state["applied"]),
                "enabled": bool(_state["enabled"]),
                "hits": hits,
                "misses": misses,
                "failed": failed,
                "total": total,
                "hit_rate": round(hits / total * 100, 2) if total else 0,
                "cache_size": len(cache) if cache is not None else 0,
                "cache_max": _state["cache_max"],
                "avg_native_ms": round(_avg_native_seconds() * 1000, 2),
                "saved_seconds": round(_state["saved"], 1),
                "version": _VERSION,
            })

        async def initialize(self):
            # 从插件配置读取参数（保存后 AstrBot 会热重载插件）
            cfg = getattr(self, "config", None)
            raw_max = _cfg_get(cfg, "cache_max", 2048)
            try:
                if isinstance(raw_max, bool):
                    raise ValueError("cache_max 不能是布尔值")
                _state["cache_max"] = max(64, min(65536, int(raw_max)))
            except (TypeError, ValueError, OverflowError):
                _state["cache_max"] = 2048

            # enabled 总开关：关闭时不接管校验入口，等同于只停缓存不停插件
            enabled = _cfg_get(cfg, "enabled", True)
            if enabled is None:
                enabled = True
            if isinstance(enabled, str):
                enabled = enabled.strip().lower() not in ("false", "0", "off", "no", "")
            logger.info(
                "[schema-cache] 读取配置：enabled=%s，cache_max=%d（配置来源：%s）",
                enabled, _state["cache_max"],
                "插件配置" if cfg is not None else "无（使用默认值）",
            )
            if isinstance(enabled, bool) and not enabled:
                _remove_patch()
                # 崩溃重载后共享状态可能丢失但孤儿 wrapper 仍 enabled：
                # 只要入口带本插件标记，就沿链找到它的 wrapper_state 强制禁用。
                # 只禁用能通过 code object 精确识别的本插件包装器，
                # 不误伤 wraps 复制了属性的第三方函数。
                orphan_state = _find_own_wrapper(jsonschema.validate)
                if orphan_state is not None:
                    orphan_state["enabled"] = False
                logger.info("[schema-cache] 已在配置中关闭缓存，校验入口保持原生")
                return

            # 配置热重载时立即按新上限收缩已有缓存。
            cache = _state.get("cache")
            if cache is not None:
                while len(cache) > _state["cache_max"]:
                    cache.popitem(last=False)

            if _apply_patch():
                # 自检挪出启动关键路径：延迟几秒执行，避免低配机首跑 miss 阻塞启动
                async def _delayed_self_test():
                    await asyncio.sleep(3)
                    _self_test()
                # 持有强引用，避免事件循环只存弱引用时任务被提前 GC
                self._selftest_task = asyncio.create_task(_delayed_self_test())

        async def terminate(self):
            # 卸载时取消尚未执行的自检，避免停 plugin 后仍跑一次自检
            task = getattr(self, "_selftest_task", None)
            if task is not None and not task.done():
                task.cancel()
                self._selftest_task = None
            _remove_patch()