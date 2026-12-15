# ToolSchema 校验缓存

![version](https://img.shields.io/badge/version-v1.0.9-blue)
![AstrBot](https://img.shields.io/badge/AstrBot-4.x-orange)
![Python](https://img.shields.io/badge/Python-3.8%2B-green)
![license](https://img.shields.io/badge/license-MIT-lightgrey)

> **仓库地址**：`https://github.com/fangkuaixiong/astrbot_plugin_schema_cache`

让机器人回复更快、不再卡顿！配置不高的设备效果最明显（高配设备变化可能不大）。插件会尽量保持轻量；如果 AstrBot 更新导致插件失效，会再跟进适配。有问题欢迎到 GitHub 反馈。

---

## 特性

- **显著提速**：工具 schema 校验从约 113 ms 降到 0.29 ms（约 390 倍），低配设备回复从 20–30 秒降到 5–8 秒
- **零侵入**：不修改 AstrBot 核心文件，官方原版文件保持不变，卸载无需回滚
- **可开关**：在插件管理里随时启用/关闭；关闭后本插件缓存逻辑停止工作
- **安全卸载**：若没有其它插件在外层包装校验入口，会恢复原函数；若存在外层包装，则保留对方包装并让本插件旧包装器旁路
- **内存友好**：LRU 缓存上限默认 2048 条，单条只存一个哈希，占用可忽略

## 背景：它解决什么问题

AstrBot 每构造一个 LLM 工具对象（`ToolSchema` / `FunctionTool`），都会对它的参数 schema 做一次完整校验：

```python
jsonschema.validate(self.parameters, jsonschema.Draft202012Validator.META_SCHEMA)
```

`META_SCHEMA` 是一份很大的元 schema，校验时需要递归展开 `$ref` / `allOf` / `dynamicRef`。在 RK3566 芯片上实测**单次构造 113.83 ms**。一次 LLM 请求要构造几十上百个工具，再乘以工具调用的步数，单核就被吃满了，表现为：

- 回一条消息要 20–30 秒
- `top` 里 AstrBot 进程长期 100% 单核
- 消息队列堆积，连发时每条都要排队

本插件把「已经校验通过的组合」缓存下来，命中后单次构造降到 **0.29 ms**。

## 工作原理

### 为什么不能替换 `validate_parameters`

`validate_parameters` 不是普通方法，而是 pydantic 的 `@model_validator(mode="after")`：

```python
@dataclass
class ToolSchema:
    name: str
    description: str
    parameters: ParametersType

    @model_validator(mode="after")
    def validate_parameters(self) -> "ToolSchema":
        jsonschema.validate(self.parameters, jsonschema.Draft202012Validator.META_SCHEMA)
        return self
```

pydantic v2 在**类创建的那一刻**就把这个函数固化进自己的 core schema。运行期执行 `ToolSchema.validate_parameters = 新函数` 对校验流程**毫无影响**——日志会打印「已接管」，但校验照旧执行。这是 v1.0.0 踩过的坑：实机计数显示 22 次调用全部来自运行时动态创建的子类（`_PermissionGuardedTool`），主路径一次都没命中。

### 正确入口：代理 `jsonschema.validate`

pydantic 内部最终调用的是模块级的 `jsonschema.validate()`。插件在这一层做代理，两条路径（pydantic 校验器、显式调用）都被覆盖：

```python
def _fast_validate(instance, schema, *args, **kwargs):
    if schema is META_SCHEMA and not args and not kwargs:
        if not is_strict_json_native(instance):
            return original(instance, schema, *args, **kwargs)
        key = sha256(canonical_json(instance))
        if key in cache:
            return None      # 已通过，直接返回
    result = original(instance, schema, *args, **kwargs)
    if cacheable:
        cache[key] = 1
    return result
```

以上为逻辑示意；实际实现还包含参数透传、LRU 淘汰和可安全停用的包装器闭包。

### 缓存设计

- **键 = 参数内容 SHA-256**。只接受精确的 JSON 原生类型（`dict`、`list`、`str`、`int`、`float`、`bool`、`None`），字典键必须是字符串；元组、自定义对象、非有限浮点数等不参与缓存，直接走原生校验，避免 Python 对象被 JSON 序列化时发生类型碰撞。
- 只在校验对象是官方 `META_SCHEMA`（模块级单例）且无额外参数时走缓存，其余调用一律透传，绝不影响别的插件。
- 只缓存**校验通过**的结果；校验失败照旧抛异常，不会被缓存。
- `OrderedDict` + LRU 淘汰（命中后移到末尾），默认上限 2048 条，单条只存一个 SHA-256 哈希。
- `terminate()` 时禁用本轮包装器；如果当前入口仍是本插件包装器则恢复原函数。如果其它插件已经在外层包装，本插件不会覆盖它。热重载时会尝试沿 `__wrapped__` 链重新启用原包装器；若第三方包装器不暴露调用链，则为避免改变执行顺序，本插件会跳过重新安装缓存并输出警告。

## 安装

**方式一：WebUI 从仓库安装（推荐）**

AstrBot 管理面板 → 插件管理 → 安装插件 → 输入本仓库地址 → 重启。

**方式二：WebUI 上传**

AstrBot 管理面板 → 插件管理 → 从文件安装 → 选择 `astrbot_plugin_schema_cache-v1.0.9.zip` → 重启。

**方式三：手动拷贝**

把压缩包中的 `main.py`、`metadata.yaml`、`_conf_schema.json`、`README.md`、`LICENSE` 和 `logo.png` 一并放到插件目录下的 `astrbot_plugin_schema_cache/` 文件夹里，然后 `systemctl restart astrbot`。

| 环境 | 插件目录 |
| --- | --- |
| 常规安装 | `<数据目录>/plugins/` |
| Amlogic S805 芯片设备 | `/root/data/plugins/` |
| RK3566 芯片设备 | `/opt/astrbot/data/plugins/` |

> 插件目录取决于 AstrBot 的数据目录布局，以实际 `cmd_config.json` 所在目录为准。

## 验证安装

重启后日志里应出现两行：

```
[schema-cache] 已代理 jsonschema.validate（缓存上限 2048 条），生效=True
[schema-cache] 自检通过：3 次构造 xx ms，MISS +1，HIT +2
```

- `生效=True` 表示插件已将 `jsonschema.validate` 指向本轮包装器。
- 自检会构造 3 个参数相同的 ToolSchema，并检查统计值是否至少出现一次 MISS、两次 HIT；如果当前 AstrBot 版本的调用路径不符合预期，会输出警告，而不是仅凭耗时推断缓存生效。
- 自检耗时受设备、依赖版本和运行负载影响，不设统一的毫秒数门槛。

## 配置

插件由 `cmd_config.json` 里的 `disabled_plugins` 列表控制：

- **启用**：列表里不含 `"astrbot_plugin_schema_cache"`
- **关闭**：列表加入 `"astrbot_plugin_schema_cache"`

> **两个注意点**
> 1. `cmd_config.json` 带 UTF-8 BOM，脚本读写请用 `encoding="utf-8-sig"`，否则 JSON 解析报错。
> 2. WebUI 里点开关请一次一下、等状态稳定再点第二次。连续快速重启会打断正在初始化的其它插件。

## 调优

| 参数 | 位置 | 默认 | 说明 |
| --- | --- | --- | --- |
| `cache_max` | 插件配置页（或 `_conf_schema.json`） | 2048 | 缓存条目上限，超出按 LRU 淘汰。工具数量上百的机器可调到 4096。保存并触发插件重载后生效；重载时会立即按新上限收缩已有缓存 |

启动日志会打印当前生效的缓存上限：`已代理 jsonschema.validate（缓存上限 N 条）`。日志级别为 INFO，运行期不打日志，不会污染 journal。关闭插件时会打印累计命中数：

```
[schema-cache] 已停用补丁（命中 xxxx / 未命中 xx）
```

## 故障排查

| 现象 | 排查方向 |
| --- | --- |
| 日志里没有 `[schema-cache]` | 插件没加载：检查目录是否在正确的 plugins 路径、`metadata.yaml` 是否完整、`disabled_plugins` 是否包含它 |
| 日志有「已代理」但 CPU 依旧满载 | 看自检耗时。若明显偏高说明没生效；再确认 `jsonschema.validate` 是否被别的插件在之后覆盖 |
| 启动报 `ModuleNotFoundError: jsonschema` | 用 AstrBot 自己的 venv 运行 `python -m py_compile main.py` 验证依赖；AstrBot 本体依赖它，通常不会缺 |
| 回复仍然慢，但 CPU 不高 | 不是本插件的问题，属于模型接口等待或其它插件同步阻塞 |
| 关闭插件后仍看到其它插件的包装函数 | 若其它插件在本插件外层包装了校验入口，本插件会关闭自身缓存并让旧包装器旁路，不会强行覆盖外层插件的函数 |

## 实测数据

**Amlogic S805 芯片：A/B 对照**（同一台、同一时段，删补丁 / 加补丁）

| 组别 | 平均 CPU | 中位 | 峰值 | 累计 | 连续满载段 |
| --- | --- | --- | --- | --- | --- |
| A 无补丁（177 秒窗口） | 61.3% | 97.5% | 139.4% | 105.5 CPU 秒 | 34.6s、22.8s、22.8s |
| B 有补丁（162 秒窗口） | 4.6% | 7.1 CPU 秒级 | — | — | 无 |

差约 15 倍。

**RK3566 芯片：微基准**

| 场景 | 单次 ToolSchema 构造 |
| --- | --- |
| 原生 | 113.83 ms |
| 缓存命中 | 0.29 ms |
| 插件自检（3 次构造） | 46.8 ms |

**插件版上线后（Amlogic S805）**

- 稳态 CPU 平均 9.3%，仅 1 个样本 ≥80%（约 5 秒短脉冲），无连续满载。
- 三条消息延迟 38.3s / 19.2s / 9.1s。第一条那 38 秒与本插件无关，是 `memory_diary` 插件在新会话首条消息上同步生成页边批注耗时 29 秒；第三条无批注时 9.1 秒。

## 兼容性

- 元数据声明兼容范围：AstrBot `>=4.16,<5`；目前文档记录的实测版本为 4.30.x。其它版本仍需确认校验是否经过 `jsonschema.validate`。
- Python 3.12（RK3566 芯片）、Python 3.13（Amlogic S805 芯片）实测通过
- 架构：armv7（Amlogic S805 / 983MB）与 aarch64（RK3566 / 3.8G）实测通过
- 依赖：仅 `jsonschema`，AstrBot 本体已自带

## 版本历史

| 版本 | 变更 |
| --- | --- |
| v1.0.0 | 首版。尝试接管 `ToolSchema.validate_parameters` 类属性 —— **实测无效**，pydantic 已固化引用，仅运行时动态子类会走到 |
| v1.0.1 | 未发布 |
| v1.0.2 | 改为代理 `jsonschema.validate()`，覆盖 pydantic 内部路径与显式调用路径；增加启动自检、强引用保护与 FIFO 淘汰；两台实机验证通过 |
| v1.0.3 | 文档规范化：设备名改为芯片名、版本号与简介更新（功能与 v1.0.2 相同） |
| v1.0.4 | 补全发布元数据（分类、标签、平台、版本范围），规范 logger 用法 |
| v1.0.5 | 更新简介，更新 logo |
| v1.0.6 | 修复缓存 id 复用误命中、额外参数误命中两个 bug；文档 FIFO 更正为 LRU；cache_max 可配置 |
| v1.0.7 | 尝试增加缓存键类型保真；自检文案去设备相关硬编码 |
| v1.0.8 | 仅缓存严格 JSON 原生类型，修复 tuple/list 与非字符串键碰撞；改用 SHA-256；配置重载立即收缩缓存；自检验证真实 HIT/MISS |
| v1.0.9 | 增加循环引用和深层嵌套保护；通过 `__wrapped__` 链识别已有包装器；无法安全识别第三方包装链时跳过重装，避免改变插件执行顺序 |

## 卸载

关闭插件会停用本插件的缓存逻辑；如果没有其它插件在外层包装 `jsonschema.validate`，会直接恢复原函数。若存在外层包装，本插件不会强行覆盖对方；若包装器保留 `__wrapped__` 链，可在热重载时重新启用原缓存层；若无法识别调用链，则安全跳过缓存安装。要彻底清除：

```bash
rm -rf <数据目录>/plugins/astrbot_plugin_schema_cache
systemctl restart astrbot
```

核心文件 `astrbot/core/agent/tool.py` 全程未改动（官方原版 md5 `274e4b94c4433c5b033343bce272716a`），不需要回滚。

## 致谢

- 原始实现（v1.0.2 代理 `jsonschema.validate` 的缓存方案）
- 本版本维护与实机调优：**fk**

## 许可证

MIT License。详见 `LICENSE` 文件。
