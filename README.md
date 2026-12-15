# ToolSchema 校验缓存

> AstrBot 插件 · `astrbot_plugin_schema_cache` · v1.0.3
> 作用：消除低配设备上反复校验 JSON Schema 造成的单核满载，让回复重新变快。（高端设备上没有具体实验，但是回复速度应该会快很多）

---

## 一、解决什么问题

AstrBot 每构造一个 LLM 工具对象（`ToolSchema` / `FunctionTool`），都会对它的参数 schema 做一次完整校验：

```python
jsonschema.validate(self.parameters, jsonschema.Draft202012Validator.META_SCHEMA)
```

`META_SCHEMA` 是一份很大的元 schema，校验时需要递归展开 `$ref` / `allOf` / `dynamicRef`。在 RK3566 芯片上实测**单次构造 113.83 ms**。一次 LLM 请求要构造几十上百个工具，再乘以工具调用的步数，单核就被吃满了，表现为：

- 回一条消息要 20–30 秒
- `top` 里 astrbot 进程长期 100% 单核
- 消息队列堆积，连发时每条都要排队

本插件把「已经校验通过过的组合」缓存下来。命中后单次构造降到 **0.29 ms**，约 390 倍差距。

## 二、原理

### 2.1 不能改 ToolSchema.validate_parameters

这一点容易出错，单独说明。`validate_parameters` 不是普通方法，而是 pydantic 的 `@model_validator(mode="after")`：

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

pydantic v2 在**类创建的那一刻**就把这个函数固化进自己的 core schema。运行期执行 `ToolSchema.validate_parameters = 新函数` 对校验流程**毫无影响**——日志会打印"已接管"，但校验照旧执行。这是 v1.0.0 踩过的坑：实机计数显示 22 次调用全部来自运行时动态创建的子类（`_PermissionGuardedTool`），主路径一次都没命中。

### 2.2 正确入口：代理 jsonschema.validate

pydantic 内部最终调用的是模块级的 `jsonschema.validate()`。插件在这一层做代理，两条路径（pydantic 校验器、显式调用）都被覆盖：

```python
def _fast_validate(instance, schema, *args, **kwargs):
    key = (id(schema), sha1(json.dumps(instance, sort_keys=True)))
    if key in cache:
        return None          # 已通过，直接返回
    result = original(instance, schema, *args, **kwargs)
    cache[key] = 1
    return result
```

设计要点：

- **键 = schema 对象身份 + 参数内容 sha1**。工具参数一改，哈希就变，自然产生新键重新校验，不会误用旧结果。
- 缓存里持有 schema 的强引用，避免对象被回收后 `id` 被复用导致误命中。
- 只缓存**校验通过**的结果；校验失败照旧抛异常，不会被缓存。
- `OrderedDict` + FIFO 淘汰，上限 `_CACHE_MAX = 2048` 条，单条只存一个哈希，内存占用可忽略。
- `terminate()` 时把 `jsonschema.validate` 原样还原，关闭插件后行为与官方完全一致。

## 三、安装

### 方式一：WebUI 上传（推荐）

AstrBot 管理面板 → 插件管理 → 从文件安装 → 选择 `astrbot_plugin_schema_cache-fk-v1.0.3.zip` → 重启。

### 方式二：手动拷贝

把 `astrbot_plugin_schema_cache` 整个目录放到插件目录下：

| 设备 | 插件目录 |
|---|---|
| Amlogic S805 芯片 | `/root/data/plugins/` |
| RK3566 芯片 | `/opt/astrbot/data/plugins/` |

然后 `systemctl restart astrbot`。

> 注意：两种布局的插件目录不同，取决于安装方式。以实际 `cmd_config.json` 所在的数据目录为准。

## 四、生效验证

重启后日志里应出现两行：

```
[schema-cache] 已代理 jsonschema.validate（缓存上限 2048 条），生效=True
[schema-cache] 自检：构造 3 个 ToolSchema 共 84.5 ms（未打补丁约 340 ms）
```

- `生效=True` 是运行时对 `jsonschema.validate is _fast_validate` 的实际判断，不是"赋值成功"的假信号。
- 自检会现场构造 3 个 ToolSchema 并计时：第 1 次是真校验（未命中），第 2、3 次命中缓存。所以正常值在几十毫秒；若显示接近 340 ms 说明缓存没生效。

## 五、启用与关闭

由 `cmd_config.json` 里的 `disabled_plugins` 列表控制：

- **启用**：列表里不含 `"astrbot_plugin_schema_cache"`
- **关闭**：列表加入 `"astrbot_plugin_schema_cache"`

文件位置：Amlogic S805 芯片 `/root/data/cmd_config.json`，RK3566 芯片 `/opt/astrbot/data/cmd_config.json`。

**两个坑**：

1. 该文件带 **UTF-8 BOM**，脚本读写请用 `encoding="utf-8-sig"`，否则 JSON 解析报错。
2. WebUI 里点开关**一次点一下，等状态稳定再点第二次**。连续快速两次重启会打断正在初始化的其它插件（实测曾让 `astrbot_plugin_congling` 初始化 SQLite 时被 `CancelledError` 取消）。

## 六、参数与调优

| 参数 | 位置 | 默认 | 说明 |
|---|---|---|---|
| `_CACHE_MAX` | `main.py` 顶部 | 2048 | 缓存条目上限，超出按 FIFO 淘汰。工具数量上百的机器建议不低于 1024 |

日志级别为 INFO，运行期不打日志，不会污染 journal。关闭插件时会打印累计命中数：

```
[schema-cache] 已卸载补丁，还原原生校验（命中 xxxx / 未命中 xx）
```

## 七、排错

| 现象 | 排查方向 |
|---|---|
| 日志里没有 `[schema-cache]` | 插件没加载：检查目录是否在正确的 plugins 路径、`metadata.yaml` 是否完整、`disabled_plugins` 是否包含它 |
| 日志有"已代理"但 CPU 依旧满载 | 看自检耗时。若接近 340 ms 说明没生效；再确认 `jsonschema.validate` 是否被别的插件在之后覆盖 |
| 启动报 `ModuleNotFoundError: jsonschema` | 用 AstrBot 自己的 venv 运行 `python -m py_compile main.py` 验证依赖；AstrBot 本体依赖它，通常不会缺 |
| 回复仍然慢，但 CPU 不高 | 不是本插件的问题，属于模型接口等待或其它插件同步阻塞（见下节） |
| 关闭插件后行为异常 | `terminate()` 只在 `jsonschema.validate` 仍是本插件的包装时才还原，正常不会破坏别的补丁 |

## 八、实测数据

### 8.1 Amlogic S805 芯片（145）：A/B 对照（同一台、同一时段，删补丁 / 加补丁）

| 组别 | 平均 CPU | 中位 | 峰值 | 累计 | 连续满载段 |
|---|---|---|---|---|---|
| A 无补丁（177 秒窗口） | 61.3% | 97.5% | 139.4% | 105.5 CPU秒 | 34.6s、22.8s、22.8s |
| B 有补丁（162 秒窗口） | 4.6% | 7.1 CPU秒级 | — | — | 无 |

差约 15 倍。

### 8.2 RK3566 芯片（211）：微基准

| 场景 | 单次 ToolSchema 构造 |
|---|---|
| 原生 | 113.83 ms |
| 缓存命中 | 0.29 ms |
| 插件自检（3 次构造） | 46.8 ms |

### 8.3 插件版上线后（145）

- 稳态 CPU 平均 9.3%，仅 1 个样本 ≥80%（约 5 秒短脉冲），无连续满载
- 三条消息延迟 38.3s / 19.2s / 9.1s。第一条那 38 秒与补丁无关，是 `memory_diary` 插件在新会话首条消息上同步生成页边批注耗时 29 秒；第三条无批注时 9.1 秒

## 九、版本历史

| 版本 | 变更 |
|---|---|
| v1.0.0 | 首版。接管 `ToolSchema.validate_parameters` 类属性 —— **实测无效**，pydantic 已固化引用，仅运行时动态子类会走到 |
| v1.0.2 | 改为代理 `jsonschema.validate()`，覆盖 pydantic 内部路径与显式调用路径；增加启动自检与强引用保护、FIFO 淘汰；两台实机验证通过 |
| v1.0.3 | 设备名改为芯片名、版本号与简介更新（功能与 v1.0.2 相同） |

> v1.0.1 未发布，跳过该版本号以便与实机日志里的 v1.0.0 / v1.0.2 对应。

## 十、卸载

关闭插件即可恢复原生行为；要彻底清除：

```bash
rm -rf /root/data/plugins/astrbot_plugin_schema_cache          # Amlogic S805 芯片
rm -rf /opt/astrbot/data/plugins/astrbot_plugin_schema_cache   # RK3566 芯片
systemctl restart astrbot
```

核心文件 `astrbot/core/agent/tool.py` 全程未改动（官方原版 md5 `274e4b94c4433c5b033343bce272716a`），不需要回滚。

## 十一、兼容性

- AstrBot 4.30.x（4.x 均适用，只要校验走 `jsonschema.validate`）
- Python 3.12（RK3566 芯片）、Python 3.13（Amlogic S805 芯片）实测通过
- armv7（Amlogic S805 / 983MB）与 aarch64（RK3566 / 3.8G）实测通过
- 依赖：仅 `jsonschema`，AstrBot 本体已自带

## 十二、作者

fk · 2026-12-15
---

## 维护者

fk（在本机两台设备上部署与调优）

原始实现：doubao（v1.0.2，代理 `jsonschema.validate` 的缓存方案）
