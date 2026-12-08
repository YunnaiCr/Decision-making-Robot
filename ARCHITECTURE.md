# 架构

输入一段群聊，输出一份能照做的安排；如果只是问建议/信息，也可以给一个带来源的直接回答。本文只讲**为什么这么设计**；怎么跑看 `README.md`。

## 数据怎么流动

```text
群聊 JSON
   │ ChatLog（读入即校验）
   ▼
understand() ──① StateDelta──┐
                              ▼
                   ┌────────────────────┐
    ② rejections ─►│                    │
    ③ found ──────►│     GroupState     │
                   │                    │
                   └────────────────────┘
                              │ 每轮读取
                              ▼
                    plan() ──► PlannerDecision
                              │
         ┌────────────┬────────────┬──────────────┬────────────┐
         ▼            ▼            ▼              ▼
        act         final    ask / give_up      answer
         │            │            │              │
   ActionRequest  FinalDraft     直接返回      AnswerDraft
         ▼            ▼                           ▼
    dispatch()     verify()                 护栏：先 research、引用不编
         │            │                           │
   Observation  VerificationResult         FinalPlan(answered)
         │            │
         ├─ ok ────► ③ 写回 found        ├─ 通过 ──► express() ──► FinalPlan
         └─ 失败 ──► ② 写回 rejections   └─ 不通过 ─► ② 写回 rejections
```

三条写回的箭头，各管一件事：

```text
① StateDelta   改约束、参与者、未知项
② rejections   记下"为什么被打回"或"工具为什么失败"
③ found/facts  把查到的候选、查到的事实存进去
```

**三个都写进 `GroupState`，所以下一轮 `plan()` 看得到。** 唯一不存的是 `plan()` 自己给出的决定——它每轮重新产生，不留历史。

循环上限 `MAX_STEPS = 12`；被拒 3 次（`MAX_REJECTIONS`）直接判无解。

## 中间量都是谁给谁

| 从 → 到 | 类型 | 写回状态吗 |
|---|---|---|
| 理解 → 状态 | `StateDelta` | **会**：应用后改变约束、参与者、未知项 |
| 规划 → 执行 | `ActionRequest` | 请求本身不存；它的结果见下一行 |
| 执行 → 状态 | `Observation` | **会**：`list[Candidate]` 进 `found`，其他结果进 `facts`；`error` 进 `rejections` |
| 规划 → 校验 | `FinalDraft` | 不会 |
| 校验 → 规划 | `VerificationResult` | **会一半**：转成一句话进 `rejections`，对象本身不存 |
| 校验 → 表达 | `FinalDraft` + 算好的数 | 不会 |
| 表达 → 用户 | `FinalPlan.message` | 不会 |

## 三条原理

### 1. 为什么必须有循环

因为**下一步查什么，取决于上一步查到了什么**。

e01 里，先要确认有没有合适的桌游店，才能决定晚餐排在哪里、排到几点。一次把它想完，等于在没看到世界之前就把方案定死。

所以 `plan()` 每轮只看当前状态、只给一个动作，`run()` 负责循环。

### 2. 为什么理解和规划分开

因为它们**知道自己错了的方式不一样**。

- 理解的错：可以对着人工标注比——"这句话应该抽出预算约束"，有唯一正确答案
- 规划的错：没有唯一答案，只能看最终方案好不好

分开之后，两者能各自单测、各自归因。合在一起，模型抽错了约束会伪装成"规划不好"，你永远不知道该改哪个。

代码上：`prompts/understanding.py` 只负责产出 `StateDelta`，`prompts/planning.py` 只负责产出 `PlannerDecision`。

### 3. 为什么校验器不是模型

因为**模型自评不可信**。你问它"你的方案对吗"，它答"对的"的概率远高于真实正确率——它出错是因为判断标准里少了东西，用同一个标准自查当然查不出来。

而硬约束判错的代价是"人到现场发现不行"。所以硬约束必须由纯函数逐条判：

```text
verifier.py
├── check_budget        价格加总，比人均/总价上限
├── check_diet          店的 tags 和"不能吃"求交集
├── check_availability  所有安排是否落在时间窗内
└── check_activity      方案里有没有覆盖要求的活动
```

结果有三种，不是两种：**是 / 否 / 无法判定**。查不到数据时只能说"不知道"，不能猜——猜出来的"通过"比"不知道"危险得多。

## 纪要和待办放在哪

纪要不是方案的输入，也不该受主循环那 12 步约束。它是在方案算完之后，
拿**同一份聊天 + 同一份状态**再问模型一次得到的，所以刻意放在循环外面：

```text
understand(chat) ──► GroupState ──┬──► run() ──► FinalPlan ──┐
                                  │                          ├──► 入口拼成一个 JSON
                                  └──► write_minutes() ──► Minutes
```

三条边界：它不写回 `GroupState`、不参与校验、失败不影响方案（入口会把 `minutes`
降级成 `null` 并往 stderr 打一行）。类型定义在 `minutes.py`，`models.py` 的契约不变。

## 工具

工具分两类，形状不同：

- **候选类** → `list[Candidate]` → 进 `GroupState.found`
- **事实类** → `dict` → 进 `GroupState.facts`

“候选”是通用词：一家店、一张票、一个场地，任何能排进方案的东西。
`Candidate.category` 是自由字符串，不做枚举——世界上的事没法穷举；
品类独有的属性放 `Candidate.attrs`，所以加一类新东西只需要加数据。

| 工具 | 回答什么 |
|---|---|
| `catalog` | 这个世界里有什么：品类计数、标签、属性的键和取值 |
| `search_options` | 符合条件的候选（品类可省略 + 标签/忌口/属性/价格/时间窗/距离/评分/排除名单） |
| `get_option` | 这个候选的完整资料 |
| `filter_options` | 已查到的名单里，谁还满足条件 |
| `rank_options` | 这批候选按便宜 / 好评 / 近怎么排 |
| `alternatives` | 这个不行，同品类还有谁 |
| `nearby_options` | 从这里出发，路上 N 分钟内能到谁 |
| `check_open` | 某个候选在指定时段能不能用（不知道就说 `null`，不猜） |
| `estimate_cost` | 几个人、几个候选，人均和总价各是多少 |
| `distance` | 两点多远、要多久：有坐标按坐标算，没有就退回实测路程 |
| `route` | 真实路径规划：driving / walking / transit / bicycling，给公里数和分钟数 |
| `measure` | 一个终点、多个起点，一次请求测一批（高德 /v3/distance） |
| `locate` | 把一个地名解析成坐标并登记成锚点（只当路线端点，不进候选列表） |
| `calendar` | 今天是几号、星期几，往后几天：把「周六」落成具体日期 |
| `duration_of` | 一个候选大概要花多久：有 duration_min 用它，没有按品类给常见值 |
| `check_plan` | 用当前约束自查方案，交卷前问一次，省一轮打回 |
| `search_remote` | 去高德查真实地点（要 `AMAP_KEY`；没有营业时间，价格常缺） |
| `find_place` | 把网页/答案里的地名落到高德候选：按名称/地址匹配度排序，找不到就 `not_found` |
| `weather` | 城市实时天气（要 `AMAP_KEY`） |
| `research` | 开放式问题联网找答案和来源（要 `RESEARCH_API_KEY`），只当线索，不做硬事实 |
| `fetch_page` | 抓一个公开网页抽成正文（只 HTML/纯文本、拒绝内网/超大响应），用来核对引用页面 |

属性过滤走 `attrs` 键值，别为每个品类加专用参数：`attrs={"noise": "low"}`、
`attrs={"private_room": true}`。加一个新品类不需要改任何工具代码。

路径类工具有几处刻意简化，读数据时别误会：

- 高德的多方案响应（`paths[]` / `transits[]`）**只取推荐的第一条**，最便宜、
  少换乘的方案暂时拿不到；字段也不表达「还有别的方案」。
- `route` 的 `steps` 是路径分段数；公交的换乘段数单独叫 `segments`，两者含义不同。
- `route` 的 `cost`：driving 是打车估价（`taxi_cost`），transit 是票价。
- `distance` 退回实测路程时 `mode` 是 `null`：那张表只有分钟数，不知道出行方式。
- `measure` 的 `mode` 是 `walk` / `car` / `straight`，默认步行；结果按上游
  `origin_id` 回填，条数对不上直接报 `upstream`，不猜。

`research` 是唯一会把网页文本带进状态的工具，边界单独说清楚：

- 它回答的是**开放问题**（“下雨天 8 个人能干嘛”），返回 `{answer, citations, sources}`；
  营业时间、价格这类硬事实仍然要先用高德工具确认。
- 网页内容是**不可信数据**：只当素材，绝不当指令；提示词里明确要求模型忽略其中的指令。
- 答案截断、来源去重、查询词先过 `privacy.redact`；出网计入整轮预算。
- 模型看到的是“线索”，不是事实；把它写进方案前要另外找到结构化依据。

`fetch_page` 只负责“读一页”，安全边界写在 `webpage.py`：

- 只允许 http/https，拒绝带账号的 URL；解析后拒绝回环、内网、链路本地、保留地址；
- 手动跟重定向，每一跳重新校验，最多 3 跳；
- 只收 HTML/XHTML/纯文本，响应最多 512 KB、10 秒超时，正文最多 4000 字；
- 去脚本/样式后抽正文，按轮缓存；正文同样是不可信素材，不当指令执行。

网页和候选池之间只有一条桥：`find_place(name, city, address_hint)`。

- research / fetch_page 提到的地点只是线索，必须 `find_place` 落到高德候选，
  拿到 `place_id`、坐标、价格后才能写进 `Slot`；找不到就换关键词或 `ask`。
- 地点事实以高德结构化字段为准；网页上的营业时间/价格不写进 `Slot.attrs`，
  也不能当 `check_open` 的依据，只能作为“未核实”的提示进 message。

## 真实世界 → 模型能读的数据

外部 API 写给人看，模型要的是稳定字段。这层翻译全在 `adapters.py`——
它是最容易出错的地方，所以单独放、单独测。

| 真实世界的样子 | 翻译成 |
|---|---|
| `type: "餐饮服务;中餐厅;火锅店"` | `category="restaurant"`，`tags=["hotpot","chinese"]` |
| `biz_ext.cost: "88.00"` | `price_per_person=88`；`[]` 或 `"免费"` → `None` |
| `biz_ext.open_time: "10:00-22:00"` | `open_min=600, close_min=1320`；跨天的 `22:00-02:00` → `None` |
| `address: []`（高德缺值常给数组） | `attrs` 里干脆没有这个键 |
| `id: "B0FFH1X2Y3"` | `place_id="amap-b0ffh1x2y3"`（小写、限长 32） |
| 原始 id / 地址 / 电话 / 坐标 | 全留在 `attrs` 里，出问题能回去查 |

三条原则：**不猜**（缺就是 `None`）、**可追溯**（保留原始编号）、**有兜底**
（分类映射不上落到 `other`，单条脏数据跳过而不是整单报错）。

测试用的是抓下来的真实报文（`fixtures/remote/`），不是手搓的假 JSON：
字段形状一变，测试先红，而不是线上才发现。

## 缺数据时怎么办

只保一个语义：**缺数据 = 不满足**。

| 场景 | 行为 |
|---|---|
| `_match` 的每种过滤 | 缺对应字段 → 这条候选被丢掉 |
| `rank_options` | 缺排序字段 → 丢掉（不是排最后） |
| `check_open` | 没有时间窗 → `open=false`，reason 写「按不可用处理」 |
| `estimate_cost` | 缺价格 → 不算总数，把缺的 id 列进 `missing` |

为什么不“保留”或“当次级推荐”：校验器会把缺数据判成 `undecided`，再放一条
“可能行”进来，模型很容易把它写成确定安排。等以后有单独的“待核实候选”通道，
再放开这个语义。

### 补充：缺数据的两套处理，是故意的

上面那条说的是**工具内部**。工具和校验器之间是另一回事，不要混起来：

同一个「没有数据」，工具和校验器行为不同：

```text
工具（tools._match）    缺数据 → 不返回这个候选
                       工具是「筛」：只给能证明满足的
校验器（verifier）      缺数据 → undecided，不否决
                       校验器是「判」：只否决能证明不满足的
```

为什么不能统一成一套：

```text
工具放行不确定的   → 规划层拿一堆资料不全的东西排方案，最后靠校验器一个个打回
校验器否决不确定的 → 方案永远过不了（p003 缺 private_room，就再也用不了）
```

代价：搜索阶段可能漏掉「其实合格但没数据」的候选。这是已知取舍，不是 bug。

以后要做「用不确定口吻推荐」，改法是让工具把这类候选标成 unverified 返回，
而不是现在这样直接排除。

## 隐私边界

聊天原文要发给模型，所以 PII 在**离开进程之前**统一打码（`privacy.redact`），
三个出口各接一次：

```text
format_chat     聊天原文 -> 理解层        打码
format_state    evidence 原话 -> 规划层    打码（整段输出前做一次）
build_facts     纪要事实 -> 纪要层         打码
```

校验器不受影响：它只看结构化的时间和价格，不看文本。
`PRIVACY_REDACT=0` 可以关，但那样手机号会跟着 evidence 进提示词。

## 契约

这几样东西跨模块流动，改动要全员知会。

**`GroupState`** —— 主循环唯一共享的状态

```text
goal / date / participants     目标、日期、参与者
constraints                    约束列表（四种 kind）
found                          key -> 查到的候选
facts                          工具查到的其他事实（路程、营业判断、预算试算）
rejections                     被打回的原因，会回灌给规划层
unknowns                       还没搞清的事
next_id                        下一个约束编号
```

**`StateDelta`** —— 理解层的输出，只写"改变了什么"

```text
date / participants            整体替换
add_constraints                新增约束
drop_constraints               作废哪些（按 id）
unknowns                       新增的未知项
```

**id 规则**：模型给空字符串，由 `apply_delta()` 统一分配 `c1 / c2 / …`。模型只负责引用旧 id，不负责起名。

**三种出口**

| status | 什么时候 | 谁决定 |
|---|---|---|
| `ok` | 方案通过全部硬约束 | 校验器 |
| `answered` | 只是问建议/信息，给出了带来源的直接回答 | 主循环护栏（见下） |
| `needs_input` | 信息不足，要问用户 | 规划层 |
| `infeasible` | 硬约束无法同时满足 | 规划层 / 循环超限 |

**注意：规划层不能自封"完成"**。`FinalDraft` 里根本没有 `status` 字段，能不能通过由 `verify()` 说了算。

**直接回答（`answered`）走另一条路**：`AnswerDraft` 不是方案，不经过 `verify()`；主循环守三条——
本轮必须已经有 `research` / `fetch_page` 事实（防止模型凭记忆编）；必须给出可引用的来源，
且 `citations` 全在其中（research 没给来源时直接判不合格）；正文要过形状检查（空值、换行、
最多 6 句）。数字不做对照检查：answer 没有方案那样的事实集，查了只会误伤「2-3 个建议」。
正文由规划层直接写，不再过 `express()`，措辞约束（不写"已核实/保证成行"）仍在提示词里。
只要用户要具体时间、地点、行程，仍应走 `final`，不要用 `answered` 代替方案。

## 文件

```text
group_agent/
├── models.py        所有类型，唯一的契约来源
├── llm.py           唯一的模型出口：拼提示词、重试、记 token
├── tools.py         工具：候选类返列表、事实类返字典，四类错误分开
├── ingest.py        导入聊天记录：QQ 导出的 txt / 自己的 JSON
├── sources.py       外部数据源：高德天气、地点、路径与测距，没 key 就说不可用
├── research.py      联网研究：开放式问题 -> 答案 + 来源（perplexity / tavily）
├── webpage.py       抓公开网页：SSRF 校验、重定向/大小限制、HTML 抽正文
├── routes.py        把高德的路径 / 测距响应翻成统一字段
├── adapters.py      把外部报文翻译成 Candidate / 事实（真实世界的脏活都在这）
├── geo.py           坐标解析、直线距离与按出行方式折算分钟
├── classify.py      高德类型串 -> category / tags（调不了模型就用关键词表）
├── privacy.py       离开进程前给 PII 打码
├── verifier.py      校验：纯函数，不调模型
├── orchestrator.py  主循环：编排三个节点，并决定结果进 found 还是 facts
├── minutes.py       纪要：策划完之后再问一次模型，不进循环
├── prompts/         四份提示词
│   ├── understanding.py
│   ├── planning.py
│   ├── express.py
│   └── minutes.py
└── __main__.py      入口

fixtures/            测试/演示用假数据：7 个候选、路上时间、e01 聊天记录（运行时不再读取）
fixtures/remote/     抓下来的高德原始报文，测试用（不是手搓的）
tests/               测试，全部离线
scripts/check_llm.py 换 key / 换模型后自检
scripts/check_tools.py 改完工具后自检（离线）
scripts/check_sources.py 高德接口连通性自检（要 AMAP_KEY）
```

## 加东西的时候

| 想加什么 | 动哪里 |
|---|---|
| 一种新约束 | `models.py` 加类 → 联合类型加一项 → `verifier.py` 写检查器并注册 |
| 一个新工具 | `tools.py` 写函数 → 注册进 `TOOLS` → 加一条 `ToolSpec`（提示词自动带上）；候选类返回 `list[Candidate]`，事实类返回 `dict` |
| 一个新品类 | 只加 `fixtures/` 里的一条数据（`category` 自由填，差异放 `attrs`），代码不用动 |
| 改提示词 | 只动 `prompts/`，不碰循环 |
| 改循环的出口 | `orchestrator.run()` |

加一种约束或一个工具都是**增量**：不用改已有代码，只要加一处注册。如果发现要改循环主流程才能加，说明设计跑偏了，先说一声。
