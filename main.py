# -*- coding: utf-8 -*-
"""ToolSchema 参数校验缓存（可开关）v1.0.2

为什么 v1.0.0 无效：
    ToolSchema.validate_parameters 被声明为 pydantic 的
    @model_validator(mode="after")。pydantic v2 在类创建阶段就把该函数
    固化进自己的 core schema，运行期替换类属性对校验毫无影响——日志里
    虽然打印了"已接管"，实际走的仍是原函数。

正确做法：
    在真正被调用的入口 jsonschema.validate() 上做代理，按
    (schema 对象身份, instance 内容 sha1) 缓存"已通过"的校验结果。
    实测 211（RK3566）：单次 ToolSchema 构造 113.8ms -> 0.29ms。
"""

import hashlib
import json
import logging
import time
from collections import OrderedDict

import jsonschema

logger = logging.getLogger("astrbot")

_PLUGIN_NAME = "astrbot_plugin_schema_cache"
_CACHE_MAX = 2048
_MARK = "_schema_cache_wrapper"

_state = {
    "applied": False,
    "hits": 0,
    "misses": 0,
    "cache": None,
    "schema_refs": None,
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


def _build_key(instance, schema):
    sid = id(schema)
    refs = _state["schema_refs"]
    if sid not in refs:
        # 持有强引用，防止 schema 被回收后 id 被别的对象复用
        refs[sid] = schema
        if len(refs) > 64:
            refs.pop(next(iter(refs)))
    blob = json.dumps(instance, sort_keys=True, ensure_ascii=False, default=str)
    return (sid, hashlib.sha1(blob.encode("utf-8", "replace")).hexdigest())


def _fast_validate(instance, schema, *args, **kwargs):
    cache = _state["cache"]
    try:
        key = _build_key(instance, schema)
    except Exception:
        return _state["orig"](instance, schema, *args, **kwargs)
    if key in cache:
        _state["hits"] += 1
        cache.move_to_end(key)
        return None
    result = _state["orig"](instance, schema, *args, **kwargs)
    _state["misses"] += 1
    cache[key] = 1
    if len(cache) > _CACHE_MAX:
        cache.popitem(last=False)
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
    _state["schema_refs"] = {}
    jsonschema.validate = _fast_validate
    _state["applied"] = True
    ok = jsonschema.validate is _fast_validate
    logger.info(
        "[schema-cache] 已代理 jsonschema.validate（缓存上限 %d 条），生效=%s",
        _CACHE_MAX, ok,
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
        "缓存 JSON Schema 校验结果，消除低配机器上反复校验 META_SCHEMA 的 CPU 尖峰。可在插件管理中随时启用/关闭，关闭即恢复原生行为。（注：高端设备上没有实验，安装此插件可能无明显变化）",
        "1.0.3",
    )
    class SchemaCachePlugin(Star):
        def __init__(self, context: Context):
            super().__init__(context)

        async def initialize(self):
            if _apply_patch():
                _self_test()

        async def terminate(self):
            _remove_patch()
