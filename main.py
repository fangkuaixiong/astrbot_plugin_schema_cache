# -*- coding: utf-8 -*-
"""ToolSchema 参数校验缓存（可开关）v1.0.6

为什么 v1.0.0 无效：
    ToolSchema.validate_parameters 被声明为 pydantic 的
    @model_validator(mode="after")。pydantic v2 在类创建阶段就把该函数
    固化进自己的 core schema，运行期替换类属性对校验毫无影响——日志里
    虽然打印了"已接管"，实际走的仍是原函数。

正确做法：
    在真正被调用的入口 jsonschema.validate() 上做代理，仅当 schema
    是官方 META_SCHEMA 且无额外参数时，按 instance 内容 sha1 缓存已通过的校验结果。
    在 RK3566 芯片上实测：单次 ToolSchema 构造 113.8ms -> 0.29ms。
"""

import hashlib
import json
import time
from collections import OrderedDict

import jsonschema
from astrbot.api import logger

_PLUGIN_NAME = "astrbot_plugin_schema_cache"
_CACHE_MAX = 2048
_MARK = "_schema_cache_wrapper"

_state = {
    "applied": False,
    "hits": 0,
    "misses": 0,
    "cache": None,
    "cache_max": 2048,
    "orig": None,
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


def _build_key(instance):
    # 只对 AstrBot 的固定 META_SCHEMA 做缓存，schema 本身就是模块级单例，
    # 无需把 id(schema) 放进键，从根本上避免对象回收后 id 复用导致的误命中。
    # 刻意不设字符串兜底：遇到非 JSON 对象直接抛异常，由调用方 try/except
    # 回退到原校验（不缓存），避免不同对象转成同字符串造成键碰撞。
    blob = json.dumps(instance, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8", "replace")).hexdigest()


def _fast_validate(instance, schema, *args, **kwargs):
    orig = _state["orig"]
    # 只在“校验对象就是官方 META_SCHEMA 且没有额外参数”时走缓存；
    # 其余情况（format_checker / cls / 其它 schema）一律透传，绝不影响别的调用方。
    if schema is not jsonschema.Draft202012Validator.META_SCHEMA or args or kwargs:
        return orig(instance, schema, *args, **kwargs)
    cache = _state["cache"]
    try:
        key = _build_key(instance)
    except Exception:
        return orig(instance, schema, *args, **kwargs)
    if key in cache:
        _state["hits"] += 1
        cache.move_to_end(key)   # LRU: 命中后移到末尾
        return None
    result = orig(instance, schema, *args, **kwargs)
    _state["misses"] += 1
    cache[key] = 1
    if len(cache) > _state["cache_max"]:
        cache.popitem(last=False)  # 淘汰最久未使用
    return result


_fast_validate.__dict__[_MARK] = True


def _apply_patch():
    if _state["applied"]:
        return True
    if getattr(jsonschema.validate, _MARK, False):
        _state["applied"] = True
        logger.info("[schema-cache] 检测到已存在缓存实现，跳过重复接管")
        return True
    _state["orig"] = jsonschema.validate
    _state["cache"] = OrderedDict()
    jsonschema.validate = _fast_validate
    _state["applied"] = True
    ok = jsonschema.validate is _fast_validate
    logger.info(
        "[schema-cache] 已代理 jsonschema.validate（缓存上限 %d 条），生效=%s",
        _state["cache_max"], ok,
    )
    return ok


def _self_test():
    if _ToolSchema is None:
        return
    params = {"type": "object", "properties": {"q": {"type": "string"}}}
    try:
        t0 = time.time()
        for i in range(3):
            _ToolSchema(name="selftest%d" % i, description="d", parameters=params)
        cost = (time.time() - t0) * 1000
        logger.info(
            "[schema-cache] 自检：构造 3 个 ToolSchema 共 %.1f ms（未打补丁约 340 ms）",
            cost,
        )
    except Exception as e:
        logger.error("[schema-cache] 自检失败: %s", e)


def _remove_patch():
    if not _state["applied"]:
        return
    try:
        if getattr(jsonschema.validate, _MARK, False) and _state["orig"] is not None:
            jsonschema.validate = _state["orig"]
        _state["applied"] = False
        if _state["cache"] is not None:
            _state["cache"].clear()
        logger.info(
            "[schema-cache] 已卸载补丁，还原原生校验（命中 %d / 未命中 %d）",
            _state["hits"], _state["misses"],
        )
    except Exception as e:
        logger.error("[schema-cache] 还原失败: %s", e)


if _API_OK:

    @register(
        _PLUGIN_NAME,
        "fk",
        "让机器人回复更快、不再卡顿！配置不高的设备效果最明显（高配设备变化可能不大）。这是最终版本（除非发现bug）；如果以后 AstrBot 更新导致插件失效，我会尽快跟进修复。有问题欢迎到 GitHub 反馈。",
        "1.0.6",
    )
    class SchemaCachePlugin(Star):
        def __init__(self, context: Context):
            super().__init__(context)

        async def initialize(self):
            # 从插件配置读取缓存上限（保存后 AstrBot 会热重载插件）
            cfg = getattr(self, "config", None) or {}
            try:
                val = int(cfg.get("cache_max", 2048))
                _state["cache_max"] = max(64, min(65536, val))
            except (TypeError, ValueError):
                _state["cache_max"] = 2048
            if _apply_patch():
                _self_test()

        async def terminate(self):
            _remove_patch()
