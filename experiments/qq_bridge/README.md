# QQ 小群独立测试入口

这是可选的 QQ 小群实验入口，桥接代码、配置、依赖和测试都在本目录。主项目可以独立运行。
LLBot 负责通过 OneBot 11 Universal 反向 WebSocket 收发消息，本机桥接在独立子进程里调用项目的 `run()`。
群友正常聊天，最后有人 **@小号 生成**。普通文字只在本机内存暂存。触发后，mock 仅统计条数，
live 会把窗口内保留的群聊文字经项目脱敏后交给配置的模型服务处理，并可按需查询高德。

## 先启动连通测试

在仓库根目录打开 PowerShell，使用 Python 3.12 或 3.13 创建独立环境。
下面以 Windows 的 Python 启动器为例。如果已有项目虚拟环境，第一条也可用 `.\.venv\Scripts\python.exe` 代替 `py -3.12`。

```powershell
py -3.12 -m venv experiments\qq_bridge\.venv
.\experiments\qq_bridge\.venv\Scripts\python.exe -m pip install -r experiments\qq_bridge\requirements-test.txt
.\experiments\qq_bridge\.venv\Scripts\python.exe -m experiments.qq_bridge --init
.\experiments\qq_bridge\.venv\Scripts\python.exe -m experiments.qq_bridge --mode mock
```

依赖安装并完成初始化后，再次启动只需执行最后一条。所有命令都从仓库根目录运行。
初始化后也可以双击本目录 `start_mock.cmd` 启动连通测试，或 `start_live.cmd` 启动真实规划；
关闭窗口或按 Ctrl+C 即停止服务。同一时间只启动其中一个。
`--init` 生成本目录的 `.env`，不会覆盖已有配置。该文件和独立虚拟环境均不提交。

LLBot 的 OneBot 11 插件中新增或启用一条连接：

| 项目 | 设置 |
|---|---|
| 连接方式 | 反向 WebSocket，Universal（同一连接收事件、调用API） |
| URL | `ws://127.0.0.1:8765/onebot/v11/ws` |
| Access Token | 本目录 `.env` 中 `QQ_BRIDGE_TOKEN` 的值 |
| 消息格式 | 推荐数组；本入口也识别 CQ 字符串中的文字 |
| 自动重连 | 开启即可 |

不要选仅 Event 的连接，否则无法通过同一连接发送回复。桥接不需要向公网开放端口。
`--check` 可以仅检查配置，不启动服务。控制台出现 `OneBot connected` 后，在小群中发送：

```text
群友甲：周六在北京聚会吧
群友乙：我三点后有空，预算一百以内
你：@小号 生成
```

请使用 QQ 的 @ 功能实际选中小号；单纯输入昵称或一段“@小号”的普通文字不算提及。
应收到 `[连通测试]` 回复。这一步不调用模型、不使用地图、不生成真实或虚构地点方案。
群号可留空：首次收到文字的群会被绑定，其他群被忽略；重启后重新绑定。长期使用时建议显式配置，避免被无关的群先绑定（留空时启动日志会给出 WARNING）。
需要指定群时在 `.env` 中填写 `QQ_BRIDGE_GROUPS`，多个群用逗号分隔。
默认参考最近30分钟内保留的文字，缓存上限为100条、合计12000字；单条超过2000字会略过并在生成时提示。
过期和超过容量的较早文字会自动淘汰。可在本目录 `.env` 中设置 `QQ_BRIDGE_WINDOW_MINUTES` 调整时间窗口。
已有配置缺少这个新字段时默认就是30分钟，无需重新生成 Token。

### 预设搜索范围

可以在本目录私有 `.env` 中设置一个常用范围，例如：

```env
QQ_BRIDGE_DEFAULT_AREA=北京市海淀区
```

重启后，群友只说“晚上吃火锅”也能优先按该范围找店；本次明确说“去朝阳区”或“今天在上海”时，
由模型理解并优先采用聊天中的新范围。`@小号 状态` 会显示预设。留空则沿用原来的地点追问方式。
这个预设作为独立配置上下文传给理解和规划节点，不添加假聊天、不增加参与者、不表示手机定位。
它是搜索偏好而非精确地理围栏，门店所在区域以接口地址为依据，不能保证所有返回结果都在区界内。
同一桥接实例配置多个群时共享此预设，各群的聊天记录独立保存于内存。

## 再接项目规划器

停止 mock 服务后执行：

```powershell
.\experiments\qq_bridge\.venv\Scripts\python.exe -m experiments.qq_bridge --mode live
```

模型和高德凭据复用仓库根目录已有 `.env` 的 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`、`AMAP_KEY`。
桥接自己的 `.env` 只放 `QQ_BRIDGE_` 配置；不要把根目录凭据复制进示例或提交到 Git。
真实模式会产生模型和高德接口调用。QQ 桥接独立检查每次调用和每站安排，支持单地点与多地点。

- `ALLOWED` 保留基础七项工具，涵盖地点查询、天气、候选读取、筛选、排序、营业窗口计算和费用试算。
  真实入口用 `LIVE_TOOLS` 生成提示词并检查调用，另外开放 `locate`、`measure`、`route`。
- 禁止使用 fixtures 中的地点和示例路程；不接受模型编造的候选或与接口不一致的价格。
- 营业窗口缺失时返回待确认建议和问题，不声称商家营业已核实。
- 不调用纪要节点，不执行预订、支付或自动加群。

### 多站方案与路线

可用虚构对话测试。群友先说“从学校南门出发，先玩桌游再吃饭”，再补充“第一段步行不超过20分钟，
或者骑车不超过10分钟”，最后实际选中机器人并发送 `@小号 生成`。城市和学校名称需能从聊天或配置中确定。

- `locate` 将指定出发地登记为锚点。预设搜索区域不作为用户当前位置。锚点只能作路线端点或途经点。
- `measure` 批量比较多个起点到同一终点。出发地到首站、相邻不同地点之间需要本轮同方向的高德
  `route` 结果。反向路线、直线距离、批量测距都不能代替这条证据。同一地点连续活动无需另查。
- 有一个锚点时默认从该点出发。多个锚点时第一站的 `attrs.origin_id` 指明出发地。
  同一段查过多种方式时，该站的 `attrs.arrival_mode` 需要选定一种。两项都使用已有的开放属性字段。
- 桥接逐站比对编号、名称、报价和营业时段，核对活动不重叠且转场间隔至少覆盖预计耗时。
  关键资料缺失时返回追问。通过主流程校验后，桥接按实际选择的路线补上出行方式和预计分钟数。
  地图匹配点可能与实际入口有偏差，预计耗时不保证准时到达。自然语言中的出发地、交通方式和时限
  仍由规划模型理解，桥接不能保证模型已经提取和满足所有口头要求。

`needs_input` 的问题会发回群里，大家直接正常回答，然后再次 **@小号 生成** 或 **@小号 继续** 即可。
普通回答本身不触发模型调用，避免大家每说一句就重新生成。
重新规划会读取当前窗口内仍保留的用户文字和上轮问题。机器人问题仅作上下文，不作为参与者或用户证据。
规划节点还会收到脱敏后的用户原话，避免城市等开放信息在现有四类结构化约束中遗漏。

## 会话和边界

| 用法 | 行为 |
|---|---|
| 正常群聊 | 静默暂存本次启动后收到的文字，不调用模型、不回复 |
| `@小号 生成`、`@小号 继续`，或仅 @小号 | 根据触发时保留的聊天快照生成；触发动作本身不算参与者发言 |
| `@小号 开始` | 可选：清除此前记录，从这里开始一段新讨论 |
| `@小号 状态` | 查看缓存窗口、记录条数与生成状态 |
| `@小号 清空` | 取消当前生成，清空后继续收集 |
| `@小号 结束` | 取消当前生成，删除记录并暂停收集；@开始可恢复 |
| `@小号 帮助` | 查看用法 |

不必先发“开始”；服务收到普通聊天就会暂存。想明确划定讨论起点时再用“@开始”。
`@小号 帮我们安排北京的陶艺活动` 这类带具体需求的触发，也会把该需求纳入本次输入。
旧 `/plan` 指令仍兼容，但正常群聊无需使用；显式 `/plan 补充` 保留旧版追问自动接续行为。

仅接收群消息；忽略自己的消息、重复事件、私聊和非文字附件。@其他人或@全体不会触发生成。
每个群单独记录用户，传给模型时使用“成员1”等临时别名，不传消息元数据中的 QQ 号、群号或昵称；
用户主动写入正文的个人信息仍由项目的文本脱敏处理，不保证完整匿名。
不读取服务启动前的群历史，不把聊天记录写进仓库。会话仅在内存中，每次收集、查看状态或生成时淘汰过期文字，
退出进程即清空。时间窗口限制的是可用于生成的文字范围，空闲期间没有后台定时删除任务。
每次生成使用新的子进程，避免项目的全局候选池和缓存跨群混用；超时、清空、结束或连接断开会停止该生成。
生成期间普通聊天会继续缓存，不打断已请求的结果，也不改变那次输入快照。
再次@生成、清空或结束时才会取消旧任务，防止旧结果覆盖新的请求。

## 单独运行测试

```powershell
.\experiments\qq_bridge\.venv\Scripts\python.exe -m pytest experiments\qq_bridge\tests -q
```

测试只使用模拟 OneBot 和模拟模型，不连接 QQ、不调用真实模型。可选依赖未安装时，真实 WebSocket 往返测试跳过；纯逻辑测试仍可运行。
原项目测试仍可单独运行 `python -m pytest tests -q`，不需要启动桥接服务。

## 启动和生成失败排查

启动服务前会验证临时目录可写；系统临时目录不可用时，自动回退到本目录被 Git 忽略的 `.runtime/`，
供 Windows 独立进程的管道等运行设施使用。回退目录也不可写时，直接报启动失败，不先显示就绪。
mock 不调用模型或地图：独立进程失败与 OneBot 发送失败会分别提示。
桥接控制台记录提及、过滤、连接和失败阶段。换测试群时可设置本目录 `.env` 的 `QQ_BRIDGE_GROUPS` 并重启，
避免自动绑定被其他群的普通消息抢先触发。

### 查看决策与耗时

每次 live 规划由独立子进程在本目录的 `.runtime/decisions/` 写一份 JSONL，按本机时间和随机后缀区分。
该目录由 Git 忽略。只记录阶段、动作类型、工具名、出行方式、统计数字和固定错误类别。
不记录群号、账号、聊天、模型原文、地点名称、坐标、完整参数、密钥或异常正文。
mock 和记忆整理不会生成这份规划日志。日志会留在本机，可按需清理已结束的记录。

触发一次生成后，在仓库根目录用 PowerShell 查看最近一次记录。按 Ctrl+C 停止跟踪，不会停止机器人。

```powershell
$latest = Get-ChildItem -LiteralPath .\experiments\qq_bridge\.runtime\decisions -Filter *.jsonl |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($latest) { Get-Content -LiteralPath $latest.FullName -Encoding UTF8 -Wait }
```

| 事件 | 读法 |
|---|---|
| `understand_start/end` | 理解耗时、参与人数、约束和未决项数量 |
| `plan_start/end` | 每轮决策、已被主流程打回的次数、追问数或站数。桥接拦下时记录 `gate` 和 `returned` |
| `tool_start/end` | 工具、成功与否、缓存、耗时、本轮累计不同候选和锚点数。路线的 `travel_min` 是出行分钟数 |
| `express_start/end` | 群回复生成耗时。表达异常时主流程可能使用模板 |
| `run_end` | 规划结果或异常类型、工具调用与缓存次数、累计工具耗时、高德数据源出网次数 |

`ms` 为单阶段毫秒数，`elapsed_ms` 从规划子进程建立日志时起累计。总时长包含各阶段，不能重复相加。
排队和 QQ 回执不在子进程计时内。每条事件即时写入，若超时或取消导致进程终止，可能只有开始事件。
结合桥接控制台区分超时、取消和发送失败。日志目录不可写时规划仍可继续。

协议依据：[OneBot 11 反向 WebSocket](https://github.com/botuniverse/onebot-11/blob/master/communication/ws-reverse.md)、
[WebSocket API 调用](https://github.com/botuniverse/onebot-11/blob/master/communication/ws.md)、
[websockets asyncio server](https://websockets.readthedocs.io/en/stable/reference/asyncio/server.html)。


## 云上部署（可选）

默认只监听 `127.0.0.1`，本机测试不需要任何改动。要把桥放到云上、协议端留在家里时，
有两条路（任选其一）：

### 方式一：反向代理终止 TLS（推荐，桥代码不用改）

桥继续监听 `127.0.0.1:8765`，由 nginx 对外提供 `wss://`；LLBot 的 URL 填 `wss://<域名>/onebot/v11/ws`。

```nginx
server {
    listen 443 ssl;
    server_name bot.example.com;
    ssl_certificate     /etc/letsencrypt/live/bot.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/bot.example.com/privkey.pem;

    location /onebot/v11/ws {
        proxy_pass http://127.0.0.1:8765;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Authorization $http_authorization;
        proxy_set_header X-Self-ID $http_x_self_id;
        proxy_set_header X-Client-Role $http_x_client_role;
    }
}
```

### 方式二：桥内置 TLS

在 `.env` 里同时配置证书和私钥，并把监听地址改成可被访问的地址：

```env
QQ_BRIDGE_HOST=0.0.0.0
QQ_BRIDGE_TLS_CERT=/etc/ssl/bot/cert.pem
QQ_BRIDGE_TLS_KEY=/etc/ssl/bot/key.pem
```

只有证书和私钥同时给出时才允许非回环监听；只配一个会启动失败。


## 全局词表（可选持久化）

`.env` 里设置 `GROUP_AGENT_DB` 指向一个 SQLite 文件（相对路径按本目录解析），
分类器见过的品类/标签会累积进这张表，跨群共享、重启后还在。
不设置就只在内存里，进程退出即失。


长期偏好（桥会把真实 QQ 群号放进 payload 的 `group_id`）：理解层标成
`scope="long_term"` 的 `preference` 约束按群隔离存在 `group_constraints` 表里，
下次运行会加载进同一份本轮约束；`want` 只作参考，不参与校验。
关于成员的事实/特征存在 `person_notes` 表（同样按群），只作参考。`@我 清空` 只清聊天记录，不动长期数据。


长期记忆可以用 `@我 忘掉 <关键词>` 手动删掉（命中本群 `group_constraints` / `person_notes` 里的记录）。
识别证据必须能在本轮聊天原话里找到，`who` 必须在本轮参与者里；不满足会要求理解层重试一次。
记下的长期条目带 `saved_at`，在状态里展示，供规划层判断新旧。


长期记忆多了以后可以 `@我 整理`：worker 会把本群长期偏好和人物事实交给模型合并重复条目，
只保留合并后的版本；失败时原记录不动。
