<h1 align="center">
  <img src="./logo.png" width="44" height="44" align="absmiddle" alt="">
  ToolSchema 校验缓存
</h1>

<p align="center">
  <img src="./docs/banner.png" width="760" alt="蓝色长发女孩伸手，身旁有一个小机器人">
</p>

<p align="center">
  <strong>让工具校验更轻一点。</strong><br>
  自动缓存已校验的工具参数，减少重复的 JSON Schema 校验开销。
</p>

<p align="center">
  <strong>AstrBot ≥ 4.30</strong>　·　<code>Python</code>　·　<a href="./LICENSE">MIT</a>
</p>

<p align="center">
  <a href="#sc-intro">简介</a> · <a href="#sc-feature">特性</a> · <a href="#sc-start">快速开始</a> · <a href="#sc-config">配置</a> · <a href="#sc-faq">常见问题</a>
</p>

---

<a name="sc-intro"></a>

## 简介

插件会自动缓存 AstrBot 已经完成校验的工具参数，避免每次对话都重复进行 JSON Schema 校验，从而减少不必要的 CPU 开销，让 AstrBot 运行更加轻松。

无论是低配置设备，还是安装了较多插件的 AstrBot，都能减少重复工作。尤其在多人同时聊天时，有助于降低额外的资源占用，让对话体验尽量更加稳定。

插件无需修改 AstrBot 核心文件，并提供可选实验功能，默认关闭，不影响正常使用。

<p align="center">
  <img src="./docs/contact.png" width="760" alt="反馈邮箱 672736246@qq.com">
</p>

> 最新版本 **1.2.4**　·　沿用现有配置和缓存目录，无需手动迁移。 [查看更新日志 →](./CHANGELOG.md)

温馨提示： 如果您的 AstrBot 平时 CPU 占用率本身就比较低（例如只有 10%～20%），或者 CPU 资源主要被其他插件占用，那么安装本插件后，整体性能提升可能不会特别明显。

本插件主要用于减少工具参数重复进行 JSON Schema 校验所产生的 CPU 开销，并不能直接提升模型的生成速度，也不能加快其他插件自身的运行速度。

如果您的 CPU 占用率已经很低，但 AstrBot 回复消息仍然较慢，那么原因可能与您使用的模型、模型思考强度，以及模型服务本身的响应延迟有关。这些因素不属于本插件的优化范围。

如果 AstrBot 后续版本更新导致插件出现兼容性问题，我们也会持续跟进适配。

如有问题或建议，欢迎前往 GitHub 反馈！

---

<a name="sc-feature"></a>

## 特性

- **显著降低 CPU 占用**：在 Amlogic S805（armv7）上实测单次校验平均约 74 ms，RK3566 上约 114 ms，命中缓存后降到 0.1 ms 以内；A/B 采样中无补丁时进程平均 CPU 61%、中位数 97.5%，安装后稳态平均约 5%。实际体感取决于工具数量与使用频率，工具少、机器强时主要表现为减少发热与占用，而非明显提速
- **零侵入**：不修改 AstrBot 核心文件，官方原版文件保持不变，卸载无需回滚
- **可开关**：在插件管理里随时启用/关闭；关闭后本插件缓存逻辑停止工作
- **安全卸载**：若没有其它插件在外层包装校验入口，会恢复原函数；若存在外层包装，则保留对方包装并让本插件旧包装器旁路
- **内存友好**：LRU 缓存上限默认 2048 条，单条只存一个哈希，占用可忽略

## 背景：它解决什么问题

AstrBot 每构造一个 LLM 工具对象（`ToolSchema` / `FunctionTool`），都会对它的参数 schema 做一次完整校验：

```python
jsonschema.validate(self.parameters, jsonschema.Draft202012Validator.META_SCHEMA)
```

`META_SCHEMA` 是一份很大的元 schema，校验时需要递归展开 `$ref` / `allOf` / `dynamicRef`。在 RK3566 芯片上实测**单次构造约 114 ms**，Amlogic S805 芯片（armv7）上平均约 **74 ms**。工具较多时，一次请求要构造多个工具，再乘以工具调用的步数，在低配机器上会明显占用单核，可能表现为：

- 回复起手变慢，弱机器上可能出现十几秒的卡顿
- `top` 里 AstrBot 进程周期性占满一个核（A/B 采样中无补丁时中位数接近 98%）
- 连发消息时处理排队

以上现象主要出现在性能较弱的设备上；高配机器通常不会有明显体感。本插件把「已经校验通过的组合」缓存下来，命中后单次校验降到 **0.1 ms 以内**。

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
- **设计边界**：本插件只优化 AstrBot 对 META_SCHEMA 的工具参数校验——这是每次构造工具都跑、最耗 CPU 的唯一热路径。其它插件用自己的 schema 调用 `jsonschema.validate` 时原样透传、不做缓存，这是刻意的安全取舍：避免影响第三方插件校验行为，也避免外部 registry 引用导致的误缓存。
- 只缓存**校验通过**的结果；校验失败照旧抛异常，不会被缓存。
- `OrderedDict` + LRU 淘汰（命中后移到末尾），默认上限 2048 条，单条只存一个 SHA-256 哈希。
- `terminate()` 时禁用本轮包装器；如果当前入口仍是本插件包装器则恢复原函数。如果其它插件已经在外层包装，本插件不会覆盖它。同一模块状态仍在时，热重载会沿 `__wrapped__` 链识别并原位重新启用本插件包装器：除 `_MARK` 外，还核对包装器自身的 code object，避免把 `functools.wraps` 复制到第三方函数上的属性误认为本插件包装器。若旧包装器被不暴露 `__wrapped__` 的外层包装器遮住，或入口已被其它插件替换，本插件会禁用已知旧缓存并跳过安装，绝不在外层新装缓存，以免缓存命中绕过第三方逻辑。首次安装时也会核对 `jsonschema.validate` 是否为可确认的原生入口；如果其它插件先于本插件包装了入口，则保守跳过。升级自 v1.1.1 或更早版本时建议完整重启 AstrBot，清除旧版本可能残留的闭包后再启用。

## 运行环境

- AstrBot：`4.30.0 <= version < 5.0`（统计视图使用 `views/` 与插件 Web API）。
- Python：以所安装 AstrBot 版本的官方运行环境要求为准；插件代码本身使用 Python 3.8+ 语法，但这不代表旧 Python 可以运行较新版本的 AstrBot。

## 安装

**方式一：WebUI 从仓库安装（推荐）**

AstrBot 管理面板 → 插件管理 → 安装插件 → 输入本仓库地址 → 重启。

**方式二：WebUI 上传**

AstrBot 管理面板 → 插件管理 → 从文件安装 → 选择 `astrbot_plugin_schema_cache-v1.1.7.zip` → 重启。压缩包内已带 `astrbot_plugin_schema_cache/` 顶层目录，安装后插件目录名与本插件名一致。

**方式三：手动拷贝**

将压缩包**完整解压**到插件目录下的 `astrbot_plugin_schema_cache/` 文件夹，确保 `main.py`、`metadata.yaml`、`_conf_schema.json`、`README.md`、`LICENSE`、`logo.png` 以及整个 `views/` 目录都保留，然后 `systemctl restart astrbot`。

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

## 实验功能配置

## 实验性功能（v1.1.7，测量版默认关闭）

实验功能采用两级开关：先打开 `experimental_enabled` 总开关，再单独启用需要的实验项目。总开关关闭时所有实验功能均不生效，子开关原有配置会保留；首次安装时总开关和五个子开关全部关闭。

- **1. 同 Schema 并发去重**：并发请求遇到相同缓存键时合并校验；等待最多 5 秒，超时后等待者可原子接管 owner，避免异常退出留下永久 pending；这意味着极慢的原生校验可能被重复执行一次。owner 退出时通过 `finally` 清理并唤醒等待者。最多登记 1024 个不同待处理键，满载时新键回退原生校验。
- **2. 性能采样**：以有界样本队列记录命中和原生未命中耗时，可从统计接口查看。
- **3. 动态缓存容量**：按每 128 次查找的命中率调整有效容量，`cache_max` 仍是硬上限。
- **4. 高频 Schema 保护**：容量超限时通过频率桶与最小频率堆优先淘汰命中频次低的缓存项；同频时淘汰更早命中的条目。启用后不再是严格 LRU，并会使用额外索引内存。
- **5. 诊断日志**：输出不可缓存回退、校验失败和缓存淘汰等 DEBUG 信息。

实验功能尚需结合实际负载验证收益，建议一次只开启一项并观察 CPU、内存、命中率与响应延迟。Single-Flight 的等待超时为 5 秒，超时等待者可竞争接管 owner（极慢校验可能重复执行）；pending 不同键上限为 1024，达到限制时新键直接回退原生校验，不会阻塞请求。


插件由 `cmd_config.json` 里的 `disabled_plugins` 列表控制：

- **启用**：列表里不含 `"astrbot_plugin_schema_cache"`
- **关闭**：列表加入 `"astrbot_plugin_schema_cache"`

> **两个注意点**
> 1. `cmd_config.json` 带 UTF-8 BOM，脚本读写请用 `encoding="utf-8-sig"`，否则 JSON 解析报错。
> 2. WebUI 里点开关请一次一下、等状态稳定再点第二次。连续快速重启会打断正在初始化的其它插件。

## 统计与设置页面

插件提供一个独立 WebUI 页面，实时展示缓存运行情况：**预计节省校验耗时**、命中数、未命中数、命中率、当前缓存条数/上限、原生校验平均耗时、校验失败数、启用状态。页面内通过「统计 / 设置」切换（手机端为底部导航）。

打开方式：AstrBot WebUI → 插件管理 → 找到本插件 → 插件详情页 → 打开「缓存统计」视图。统计页「刷新」按钮可手动更新数据（统计为运行期实时值，插件热重载后继续累计，不会清零）。

「设置」页把 `_conf_schema.json` 的全部插件配置搬进 WebUI，采用「设置工作台」两级结构：首页用分类卡片列出基础运行、稳定增强、性能与诊断、实验功能四组；点开分类后进入独立详情页，只展示当前分类的开关与数值项，每次只保存当前分类，其余配置保持不变。支持数字范围校验、依赖联动（实验总开关、性能测量诊断互斥）、未保存修改提示；未保存返回会二次点击确认，避免手机端误触丢失。保存需要已登录 AstrBot WebUI；配置写入插件自己的 AstrBotConfig（使用官方保存方法，不改写宿主配置），写入成功后立即热生效并保留缓存内容与累计统计，失败时会回滚内存中的改动。也可继续在 AstrBot 原生插件配置页修改，两处共用同一份配置数据。

其中「预计节省校验耗时」按每次缓存命中时最近 64 次原生校验耗时的滑动平均估算；它不是操作系统采集的精确 CPU 时间。校验失败会同时计入本次缓存查找的 MISS 和独立的失败数；失败结果不会写入缓存。无法缓存的 META_SCHEMA 调用不计入缓存查找次数，但仍会计入原生耗时与失败统计。


## v1.1.9 配置补充

- **原生校验耗时采样率 `native_sample_rate`**：每 N 次原生校验记录一次耗时样本。默认 `1`，保持此前每次记录的行为；设置为 `100` 可降低统计写入频率，但平均原生耗时估算更新会更慢。
- **启动自检延迟 `self_test_delay`**：默认 `3` 秒；设置为 `0` 可禁用自动自检。范围为 0–300 秒。
- `instance` / `schema` 使用关键字传参时，Python 原本就会绑定到 wrapper 的显式参数；v1.1.9 进一步支持显式 `cls=None` 或 `cls=Draft202012Validator` 规范化进入缓存。非默认 validator class 或额外构造参数仍保守回退原生校验，避免改变语义。

## 性能测量（v1.1.8-measure）

测量版新增默认关闭的诊断功能，用于定位性能瓶颈，不改变缓存行为：

- 配置 `measure_enabled: true` 开启，`measure_sample` 控制采样率（1000=千分之一，100=百分之一）
- 诊断与实验功能互斥：实验功能开启时诊断自动关闭
- 统计页新增独立「性能测量诊断」区域：键计算耗时、锁等待/持有耗时、缓存淘汰/原生回退、一次性 Schema 淘汰数、当前跟踪条目数、高频保护索引规模及热门哈希前缀 Top 10。
- 键计算与锁耗时、热门前缀按 `measure_sample` 采样；热门前缀仅保留最近活跃的最多 512 个不同前缀，Top 10 的次数是采样命中次数，不代表真实总命中数。
- 淘汰和回退为诊断开启期间的实际计数。一次性 Schema 只统计诊断开启后新写入缓存、并在测量期间持续跟踪到淘汰的条目；测量开启前已存在的缓存条目不纳入该指标。
- 一次性 Schema 跟踪表最多与当前缓存条目数同阶（受 `cache_max` 限制）；不保存完整 Schema 原文，只保存有界的哈希前缀统计。

## 调优

| 参数 | 位置 | 默认 | 说明 |
| --- | --- | --- | --- |
| `enabled` | WebUI 设置页 / 原生配置页 | true | 总开关。关闭后不再接管校验入口（等同原生校验），无需卸载插件。保存后立即生效，缓存内容与统计保留 |
| `cache_max` | WebUI 设置页 / 原生配置页 | 2048 | 稳定缓存容量上限；实验动态容量开启时仍是硬上限 |
| `native_sample_rate` | WebUI 设置页 / 原生配置页 | 1 | 每 N 次原生校验记录一次耗时样本；默认 1 保持旧行为，修改采样率会重置旧样本 |
| `self_test_delay` | WebUI 设置页 / 原生配置页 | 3 | 启动自检延迟秒数；设置为 0 禁用自动自检 |
| `experimental_enabled` | WebUI 设置页 / 原生配置页 | false | 实验功能总开关。关闭时三项实验子功能（性能采样、动态容量、诊断日志）均不生效，但保留子开关配置；两项稳定功能不受影响 |
| `experimental_single_flight` | WebUI 设置页 / 原生配置页 | true | 稳定功能：合并相同 Schema 的并发缓存未命中校验；等待超时 5 秒，超时后原子接管 owner；pending 上限 1024 个不同键，满载时回退原生校验 |
| `experimental_performance_sampling` | WebUI 设置页 / 原生配置页 | false | 实验功能：采样缓存命中和原生校验耗时，依赖实验总开关 |
| `experimental_adaptive_cache` | WebUI 设置页 / 原生配置页 | false | 实验功能：根据命中率动态调整有效容量，范围 64 至 `cache_max`，依赖实验总开关 |
| `experimental_hot_schema_protection` | WebUI 设置页 / 原生配置页 | true | 稳定功能：使用频率桶和最小堆优先淘汰低频缓存项，不再严格按 LRU；有额外索引内存 |
| `experimental_debug_logging` | WebUI 设置页 / 原生配置页 | false | 实验功能：输出缓存回退、失败和淘汰诊断日志，依赖实验总开关 |
| `measure_enabled` | WebUI 设置页 / 原生配置页 | false | 启用性能测量诊断；与实验性功能总开关互斥，在设置页内会自动联动 |
| `measure_sample` | WebUI 设置页 / 原生配置页 | 1000 | 诊断采样率：每 N 次请求采样一次，1000 表示千分之一 |

启动日志会打印当前生效的缓存上限：`已代理 jsonschema.validate（缓存上限 N 条）`。默认运行期不输出逐次请求日志；只有显式开启实验 5「缓存诊断日志」后，才会输出回退、失败和淘汰等 DEBUG 信息。关闭插件时会打印累计命中数：

```
[schema-cache] 已停用补丁（命中 xxxx / 未命中 xx）
```

## 故障排查

| 现象 | 排查方向 |
| --- | --- |
| 日志里没有 `[schema-cache]` | 插件没加载：检查目录是否在正确的 plugins 路径、`metadata.yaml` 是否完整、`disabled_plugins` 是否包含它 |
| 日志有「已代理」但 CPU 依旧满载 | 看自检耗时。若明显偏高说明没生效；再确认 `jsonschema.validate` 是否被别的插件在之后覆盖 |
| 日志提示「不是可确认的原生入口」并跳过安装 | 有其它插件先于本插件包装了 `jsonschema.validate`。为避免缓存命中绕过对方的日志/监控逻辑，本插件会主动停用缓存；可检查插件加载顺序，或接受该环境下不启用缓存 |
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

## 升级提示

从 v1.1.1 或更早版本升级时，建议完整重启 AstrBot，以清除旧版本可能遗留的包装器闭包。v1.1.6 会在热重载时识别并替换可安全卸下的旧版本包装器；如果旧包装器仍嵌在第三方包装链内部，则会旁路旧缓存并提示完整重启，不会重排第三方调用链。

## 兼容性

- 元数据声明兼容范围：AstrBot `>=4.30.0,<5`。统计页面依赖 `views/` 与插件 Web API；4.30.0 以下版本不在本版支持范围内。
- Python 3.12（RK3566 芯片）、Python 3.13（Amlogic S805 芯片）实测通过；实际 Python 版本应满足所安装 AstrBot 版本的官方要求。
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
| v1.0.5 | 更新简介，采用自制log |
| v1.0.6 | 修复缓存 id 复用误命中、额外参数误命中两个 bug；文档 FIFO 更正为 LRU；cache_max 可配置 |
| v1.0.7 | 尝试增加缓存键类型保真；自检文案去设备相关硬编码 |
| v1.0.8 | 仅缓存严格 JSON 原生类型，修复 tuple/list 与非字符串键碰撞；改用 SHA-256；配置重载立即收缩缓存；自检验证真实 HIT/MISS |
| v1.0.9 | 增加循环引用和深层嵌套保护；通过 `__wrapped__` 链识别已有包装器；无法安全识别第三方包装链时跳过重装，避免改变插件执行顺序 |
| v1.1.0 | 自检 task 强引用与卸载取消；新增 enabled 总开关、WebUI 统计页面；自检延迟执行不阻塞启动 |
| v1.1.1 | 修复第三方 `functools.wraps` 复制标记导致的包装器误识别；不再重排调用链；完善旧模块残留处理、兼容范围与安装说明 |
| v1.1.2 | **修复配置项从未生效**（构造器拒绝 `config`，框架静默回退默认值）；状态挂 `jsonschema` 模块共享命名空间，热重载不再自废缓存；校验失败单独计数；新增"累计节省 CPU 时间"；自检不再留测试键；压缩包补顶层目录与 CHANGELOG |
| v1.1.3 | 首次安装前验证 `jsonschema.validate` 是原生入口；无法确认第三方包装链时禁用旧缓存并跳过安装，避免命中时绕过第三方逻辑；所有 META_SCHEMA 校验失败纳入独立失败统计且不计入 MISS，非缓存调用也记录原生耗时；自检完整恢复缓存、LRU 顺序和统计快照；将节省指标改为估算校验耗时；补充旧版升级需完整重启的说明 |
| v1.1.5 | 共享 RLock 并发安全加固；新增实验总开关与五项独立实验功能，默认关闭；自检原子保护与统计快照；保留稳定模式原缓存键和 LRU 行为 |
| v1.1.6 | Single-Flight 5 秒超时与 owner 原子接管、finally 清理；pending 上限 1024；高频保护改用频率桶与最小堆，限制辅助堆陈旧项；诊断日志移出缓存锁；热重载识别并迁移旧版本包装器 |
| v1.1.7 | 高频保护堆陈旧项清理阈值优化；Single-Flight pending_full 显式初始化 |
| v1.1.8-measure | 测量版：默认关闭的诊断开关与采样率，记录键计算/锁竞争/缓存效率/一次性 Schema/热门前缀；不改变缓存行为 |
| v1.1.9 | 兼容 validate 关键字参数；增加原生校验耗时采样率与启动自检延迟配置 |
| v1.2.0 | 正式稳定版：并发去重与高频保护转为默认开启的正常功能；综合此前全部修复（配置项补全、版本顺序、徽章 404、CHANGELOG 缺项）与诊断能力 |
| v1.2.1 | README 改为与「记忆心」同款布局；加入反馈邮箱横幅图；更换蓝色女孩新图标 |
| v1.2.2 | 统计页面按插件 Logo 的冰蓝/白色配色和「记忆心」布局思路重新设计，适配手机与桌面；修复未显式配置并发去重/高频保护时默认值回落为关闭的问题；统计接口兼容带参回调并统一锁内取快照；重新开启性能诊断时重置上一轮诊断计数；同步修正 README 的 AstrBot 版本说明 |
| v1.2.3 | WebUI 新增「设置」视图，支持修改并保存全部插件配置、保存后立即热生效（保留缓存与统计）；新增登录保护的配置读写接口，校验类型与范围、持久化失败回滚；修复稳定功能默认值与说明文档不一致的问题 |
| v1.2.4 | 设置页改为「设置工作台」分类首页 + 分类详情两级设计（仿「记忆心」设置工作台布局、Logo 蓝色主题），每次只保存当前分类；重做分类卡片、详情开关/数值区块与页面内保存栏，补全手机端与窄屏适配及未保存返回二次确认 |

## 卸载

关闭插件会停用本插件的缓存逻辑；如果没有其它插件在外层包装 `jsonschema.validate`，会直接恢复原函数。若存在外层包装，本插件不会强行覆盖对方。同一模块状态仍在时可原位恢复缓存包装器；v1.1.2 起状态挂在 `jsonschema` 模块上，热重载后会继续复用同一份缓存与统计，正常情况下不再需要额外重启。要彻底清除：

```bash
rm -rf <数据目录>/plugins/astrbot_plugin_schema_cache
systemctl restart astrbot
```

核心文件 `astrbot/core/agent/tool.py` 全程未改动（官方原版 md5 `274e4b94c4433c5b033343bce272716a`），不需要回滚。

## 致谢

- 维护与实机调优：**fk**

## 许可证

MIT License。详见 `LICENSE` 文件。
