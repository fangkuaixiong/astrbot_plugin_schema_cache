# -*- coding: utf-8 -*-
"""ToolSchema 参数校验缓存（可开关）v1.0.9

在 jsonschema.validate() 入口做代理，仅缓存已经通过官方 META_SCHEMA
校验的 JSON 原生参数对象。非 JSON 原生类型不参与缓存，避免不同 Python
类型被 JSON 序列化成相同内容后发生错误命中。
"""

import hashlib
import json
import math
import time
from collections import OrderedDict

import jsonschema
from astrbot.api import logger

_PLUGIN_NAME = "astrbot_plugin_schema_cache"
_MARK = "_schema_cache_wrapper"

_state = {
    "applied": False,
    "enabled": False,
    "hits": 0,
    "misses": 0,
    "cache": None,
    "cache_max": 2048,
    "orig": None,
    "wrapper": None,
    "wrapper_state": None,
}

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

def _make_wrapper(orig):
    """创建独立闭包，确保旧包装器被其它插件包住后也能安全旁路。"""
    wrapper_state = {"enabled": True}

    def fast_validate(instance, schema, *args, **kwargs):
        if not wrapper_state["enabled"]:
            return orig(instance, schema, *args, **kwargs)

        # 只缓存官方 META_SCHEMA 单例且无额外参数的调用，其余原样透传。
        if schema is not jsonschema.Draft202012Validator.META_SCHEMA or args or kwargs:
            return orig(instance, schema, *args, **kwargs)

        try:
            key = _build_key(instance)
        except (TypeError, ValueError, OverflowError, RecursionError):
            # 非标准对象、循环引用、超深嵌套或无法安全序列化时，
            # 完整回退原生入口，避免缓存层改变原有异常/校验语义。
            return orig(instance, schema, *args, **kwargs)

        cache = _state["cache"]
        if key in cache:
            _state["hits"] += 1
            cache.move_to_end(key)
            return None

        # miss 统计包含校验失败；只有校验成功才写入缓存。
        _state["misses"] += 1
        result = orig(instance, schema, *args, **kwargs)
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
    return fast_validate, wrapper_state

def _find_own_wrapper(callable_obj, target, max_depth=32):
    """沿 __wrapped__ 链查找本插件包装器；不执行任何第三方代码。"""
    current = callable_obj
    seen = set()
    for _ in range(max_depth):
        if current is target:
            return True
        obj_id = id(current)
        if obj_id in seen:
            return False
        seen.add(obj_id)
        current = getattr(current, "__wrapped__", None)
        if current is None:
            return False
    return False


def _apply_patch():
    current = jsonschema.validate
    current_wrapper = _state.get("wrapper")
    wrapper_state = _state.get("wrapper_state")
    previous_orig = _state.get("orig")

    if current is current_wrapper and wrapper_state is not None:
        wrapper_state["enabled"] = True
        _state["enabled"] = True
        _state["applied"] = True
        logger.info("[schema-cache] 检测到本插件补丁已存在，重新启用")
        return True

    # 如果第三方使用 functools.wraps 保留了 __wrapped__ 链，直接重新启用
    # 链中的旧包装器，避免把缓存层移动到第三方包装器外面。
    if current_wrapper is not None and wrapper_state is not None:
        if _find_own_wrapper(current, current_wrapper):
            wrapper_state["enabled"] = True
            _state["enabled"] = True
            _state["applied"] = True
            logger.info("[schema-cache] 在第三方包装链中找到本插件补丁，已重新启用")
            return True

        # 上次卸载后若有不暴露 __wrapped__ 的第三方包装器替换入口，
        # 无法安全地把缓存层插回其内部。此时宁可不启用缓存，也不覆盖
        # 或改变第三方包装器的执行顺序。
        if previous_orig is not None and current is not previous_orig:
            _state["enabled"] = False
            _state["applied"] = False
            logger.warning(
                "[schema-cache] 检测到无法检查内部调用链的第三方包装器，"
                "为避免改变插件执行顺序，本次跳过缓存补丁"
            )
            return False

    # 首次安装，或上次卸载后入口已恢复为原函数：安全创建新包装器。
    _state["orig"] = current
    _state["cache"] = _state["cache"] or OrderedDict()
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
    try:
        # 清除本测试专用键，确保测试序列从一次 MISS 开始。
        test_key = _build_key(params)
        _state["cache"].pop(test_key, None)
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
        if _state["cache"] is not None:
            _state["cache"].clear()
        logger.info(
            "[schema-cache] 已停用补丁（命中 %d / 未命中 %d）",
            _state["hits"], _state["misses"],
        )
    except Exception as e:
        logger.error("[schema-cache] 停用补丁失败: %s", e)

if _API_OK:

    @register(
        _PLUGIN_NAME,
        "fk",
        "让机器人回复更快、不再卡顿！配置不高的设备效果最明显（高配设备变化可能不大）。插件保持轻量设计；如果 AstrBot 更新导致插件失效，会继续跟进适配。有问题欢迎到 GitHub 反馈。",
        "1.0.9",
    )
    class SchemaCachePlugin(Star):
        def __init__(self, context: Context):
            super().__init__(context)

        async def initialize(self):
            # 从插件配置读取缓存上限（保存后 AstrBot 会热重载插件）
            cfg = getattr(self, "config", None) or {}
            try:
                raw_val = cfg.get("cache_max", 2048)
                if isinstance(raw_val, bool):
                    raise ValueError("cache_max 不能是布尔值")
                val = int(raw_val)
                _state["cache_max"] = max(64, min(65536, val))
            except (TypeError, ValueError, OverflowError):
                _state["cache_max"] = 2048

            # 配置热重载时立即按新上限收缩已有缓存。
            cache = _state.get("cache")
            if cache is not None:
                while len(cache) > _state["cache_max"]:
                    cache.popitem(last=False)

            if _apply_patch():
                _self_test()

        async def terminate(self):
            _remove_patch()
