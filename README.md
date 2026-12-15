# ToolSchema 校验缓存

![version](https://img.shields.io/badge/version-v1.0.6-blue)
![AstrBot](https://img.shields.io/badge/AstrBot-4.x-orange)
![Python](https://img.shields.io/badge/Python-3.8%2B-green)
![license](https://img.shields.io/badge/license-MIT-lightgrey)

> **仓库地址**：`https://github.com/fangkuaixiong/astrbot_plugin_schema_cache`

让机器人回复更快、不再卡顿！配置不高的设备效果最明显（高配设备变化可能不大）。这是最终版本（除非有bug）；如果以后 AstrBot 更新导致插件失效，我会尽快跟进修复。有问题欢迎到 GitHub 反馈。

---

## 特性

- **显著提速**：工具 schema 校验从约 113 ms 降到 0.29 ms（约 390 倍），低配设备回复从 20–30 秒降到 5–8 秒
- **零侵入**：不修改 AstrBot 核心文件，官方原版文件保持不变，卸载无需回滚
- **可开关**：在插件管理里随时启用/关闭，关闭后行为与官方完全一致
- **自动还原**：`terminate()` 时把 `jsonschema.validate` 原样还原，不残留补丁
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
        key = sha1(json.dumps(instance, sort_keys=True))
    if key in cache:
        return None          # 已通过，直接返回
    result = original(instance, schema, *args, **kwargs)
    cache[key] = 1
    return result
```

### 缓存设计

- **键 = 参数内容 sha1**。只对官方 `META_SCHEMA` 单例做缓存，不依赖 schema 对象身份，从根本上避免对象回收后 id 复用导致误命中。工具参数一改，哈希就变，自然产生新键重新校验。
- 只在校验对象是官方 `META_SCHEMA`（模块级单例）且无额外参数时走缓存，其余调用一律透传，绝不影响别的插件。
- 只缓存**校验通过**的结果；校验失败照旧抛异常，不会被缓存。
- `OrderedDict` + LRU 淘汰（命中后移到末尾），上限 `_CACHE_MAX = 2048` 条，单条只存一个哈希。
- `terminate()` 时把 `jsonschema.validate` 原样还原，关闭插件后行为与官方完全一致。

## 安装

**方式一：WebUI 从仓库安装（推荐）**

AstrBot 管理面板 → 插件管理 → 安装插件 → 输入本仓库地址 → 重启。

**方式二：WebUI 上传**

AstrBot 管理面板 → 插件管理 → 从文件安装 → 选择 `astrbot_plugin_schema_cache-v1.0.6.zip` → 重启。

**方式三：手动拷贝**

把本仓库的 `main.py`、`metadata.yaml`、`README.md` 放到插件目录下的 `astrbot_plugin_schema_cache/` 文件夹里，然后 `systemctl restart astrbot`。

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
[schema-cache] 自检：构造 3 个 ToolSchema 共 84.5 ms（未打补丁约 340 ms）
```

- `生效=True` 是运行时对 `jsonschema.validate is _fast_validate` 的实际判断，不是「赋值成功」的假信号。
- 自检会现场构造 3 个 ToolSchema 并计时：第 1 次是真校验（未命中），第 2、3 次命中缓存。所以正常值在几十毫秒；若显示接近 340 ms 说明缓存没生效。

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
| `cache_max` | 插件配置页（或 `_conf_schema.json`） | 2048 | 缓存条目上限，超出按 LRU 淘汰。工具数量上百的机器可调到 4096。保存后自动重载生效 |

启动日志会打印当前生效的缓存上限：`已代理 jsonschema.validate（缓存上限 N 条）`。日志级别为 INFO，运行期不打日志，不会污染 journal。关闭插件时会打印累计命中数：

```
[schema-cache] 已卸载补丁，还原原生校验（命中 xxxx / 未命中 xx）
```

## 故障排查

| 现象 | 排查方向 |
| --- | --- |
| 日志里没有 `[schema-cache]` | 插件没加载：检查目录是否在正确的 plugins 路径、`metadata.yaml` 是否完整、`disabled_plugins` 是否包含它 |
| 日志有「已代理」但 CPU 依旧满载 | 看自检耗时。若接近 340 ms 说明没生效；再确认 `jsonschema.validate` 是否被别的插件在之后覆盖 |
| 启动报 `ModuleNotFoundError: jsonschema` | 用 AstrBot 自己的 venv 运行 `python -m py_compile main.py` 验证依赖；AstrBot 本体依赖它，通常不会缺 |
| 回复仍然慢，但 CPU 不高 | 不是本插件的问题，属于模型接口等待或其它插件同步阻塞 |
| 关闭插件后行为异常 | `terminate()` 只在 `jsonschema.validate` 仍是本插件的包装时才还原，正常不会破坏别的补丁 |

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

- AstrBot 4.30.x（4.x 均适用，只要校验走 `jsonschema.validate`）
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
| v1.0.5 | 更新简介，采用官方吉祥物表情作 logo |
| v1.0.6 | 修复缓存 id 复用误命中、额外参数误命中两个 bug；文档 FIFO 更正为 LRU |

## 卸载

关闭插件即可恢复原生行为。要彻底清除：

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
