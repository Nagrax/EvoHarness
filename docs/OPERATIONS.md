# 运行与维护

## 从 EvoHarness 迁移到 Zale

升级前停止 Worker 并等待在途 Run 排空，再停止 Web；按本文备份数据库、产物与凭据密钥。改名不改变数据库表、任务 ID、密文格式、浏览器存储键或账号 cookie，不能重新执行初始化来代替迁移。

新入口是 `python -m zale`，旧 `python -m evoharness` 和旧模块导入继续转发到同一实现。环境变量采用 `ZALE_*`，读取时回退到对应的 `EVOHARNESS_*`。新变量存在时优先，包括空字符串；切换时逐项替换，特别是 hosted 认证、数据库和 Worker 配置，不把两份配置混用。飞书的 `FEISHU_ZALE_ASK_ENABLED` 同样兼容旧名称。

新安装的运行目录为 `.zale`。在同一父目录已有 `.evoharness`、尚无 `.zale` 时沿用旧目录；若两个目录都存在，明确使用 `.zale`，不会自动合并或覆盖资料。需要迁移时，在全部进程停止后整体移动原目录，保留 vault 密钥与密文的相对位置、原权限和会话目录。保留原 checkout 路径可避免按项目路径散列的记忆被识别为另一个项目。

历史 `.zcode` 工作流 ID 与冻结实验协议的来源路径保持原值，它们用于续接旧台账和验证历史证据。品牌改名不会重写冻结协议、既有回执或实验身份。

新 systemd 模板位于 `ops/zale-*.service`，面向新安装使用 `/opt/zale*`、`/etc/zale` 和 `/var/lib/zale*`。已有部署应先复制旧 unit 及 drop-in 到新服务名，保留其 `User`、`Group`、数据库绝对路径、HOME、监听端口和 Docker 附加组，仅更新产品描述、工作目录和 `ExecStart` 的模块名。不要直接套用新模板而把服务指向空库。`daemon-reload` 后先启动新的 Web 核验健康和登录，再启动新的 Worker，确认旧 Worker 已停，避免双消费者。保留旧 unit 为回滚配置，成功后再禁用旧服务；不要同时启用两套。

Compose 的持久化绑定仍为 `./data:/data`。升级 checkout 路径时应继续绑定原有数据目录或先完成一致备份与移动，不能因为新项目目录下的 `data` 为空而误建新库。检查器镜像改为 `zale-checker:latest`，升级时重新构建，或通过 `ZALE_CHECKER_IMAGE` 指定已升级镜像。

仍有旧运维脚本调用服务名时，可将旧 unit 名配置为新 unit 的别名，让两种名称管理同一组进程。别名的 drop-in 也须使用新配置，避免旧覆盖文件把执行入口改回旧命令；原文件保留在独立回滚备份中。

验证包括：数据库 `integrity_check`、旧任务和知识可读、旧会话恢复、旧 SecretRef 可解密且撤销状态有效、匿名根路径进入登录页、登录后的真实应用显示 Zale、Worker 健康与待执行队列正常。回滚时停止新服务、恢复旧代码与服务配置；除非发生了真实的数据迁移，不用旧数据库备份覆盖升级期间的新业务记录。

本版本按单组织、单活服务部署。Web、Worker 使用同一个数据库 URL 与产物目录；飞书按需配置。组织库不能使用启动目录不同而指向另一份 SQLite 文件的相对路径，常驻部署宜传绝对路径。

## 本地

使用根 README 的初始化命令，启动 Web，再运行 `worker --daemon --profile live`。模型配置来自自己的环境或 `.env`。Web 的浏览器模型设置仅作用于对应请求，后台 Worker 需独立可读的模型配置。

组织与执行空间分别通过 `python -m zale budget set --org <组织> --space <空间> --actor <管理员> --tokens <限额>` 设置累计 token 限额；省略 `--space` 设置组织限额。`budget view` 查看预留和结算，调整限额不会清空历史用量。

代码任务的 Worker 在宿主启动，通过 Docker 执行工具与检查器：

```sh
docker build -f ops/Dockerfile.checker -t zale-checker:latest .
```

默认工具镜像为 `python:3.13-slim`，默认检查镜像为 `zale-checker:latest`。可分别通过 `ZALE_TOOL_IMAGE`、`ZALE_CHECKER_IMAGE` 指定有项目依赖的镜像。检查控制器从工作区外只读挂载，记录完整 pytest 收集与 JUnit；shell 容器关闭网络、限制资源，只能写当前任务工作区，不接收宿主凭据或 Docker socket。

## Docker

```sh
docker build -t zale .
docker run --rm -p 8800:7860 --env-file .env -v /your/evo-data:/data -e ZALE_DATABASE_URL=sqlite:////data/org.db -e ZALE_HOSTED_TOKEN=your-own-token zale
```

镜像入口启动 Web；初始化与 Worker 使用相同镜像，通过 `--entrypoint python` 执行根命令。持久化目录需包含数据库与任务产物；代码任务还需配置受限执行环境、所用测试工具与工作目录。根 Compose 的 Worker 可运行无需 shell 的任务；执行环境未接入时，代码任务保留等待状态。宿主 CLI Worker 可使用已配置 Docker 的同一套运行器。

公网或共享部署配置管理令牌和注册主体令牌，在工作台设置访问令牌。岗位授权、任务批准与个人 OAuth 各自校验。浏览器模型 Key 保存在本机，访问令牌仅保存在当前标签页会话。

### Web 数据边界

`GET /api/work/capabilities` 返回当前装配的能力与可信登录身份。hosted 请求需要受信令牌；公开演示只返回只读能力、不返回主体。能力描述不代替各数据接口的目标授权。

| 能力 | 本地单用户 | hosted 管理员 | hosted 成员 | 邀请制工作区 | 公开演示 |
| --- | --- | --- | --- | --- | --- |
| 外部连接器（读） | 无主体不可批准 | 本人 | 本人经 Work API | 仅管理本人连接 | 不开放 |
| 工作接口 | 可用 | 可用 | 按任务授权 | 按成员和任务授权 | 只读清单 |
| 自建文档 | 可用 | 可用（仅本人文档） | 本人、组织、有效空间 | 不开放宿主资料库 | 不开放 |
| 共享聊天、附件、活动、本机技能工具、连接器 | 可用 | 可用 | 不开放共享运行时 | 不开放共享运行时 | 不开放 |

文档写入者来自可信主体；请求中的 `actor` 不能冒充其他人。成员列表必须指定获准组织，已知文档 ID 不产生访问权——**管理员也不例外**：自建文档按 `created_by` 绑定单一主体，读写、列表与 `/api/chat` 的 `document_refs` 都走同一层校验，管理员之间不得互读他人页面。自建文档尚无共享关系契约，因此组织成员资格不会让他人的页面公开。空间停用后拒绝读取、写入并从列表排除。文档 ID 包含组织、空间与主体范围；旧 ID 原地保留，版本与引用不重建。移动与创建子文件夹必须保持同一组织、空间。

共享附件和执行活动沿用聊天的管理员边界，并在此之上按主体隔离：附件元数据记录上传主体与组织，执行活动记录会话归属，读取时要求同一主体（管理员之间同样互斥）；无归属的历史附件/活动记录降级为仅管理员可见。同属共享运行时的会话历史（`/api/history`）与模型/工具驱动仍只有一层管理员边界，没有主体投影，因此管理员之间可互读——这与附件/活动不同，属当前设计边界而非隔离缺陷，成员接入前须先补主体归属。它们没有成员级 Task/Run 投影，不应通过扩大工作区白名单开放。连接器的历史消息数与当前授权状态分别返回；配置存在但未验证时为 `configured_unverified`，不报告已连接。组织统计只包含有明确组织归属的数据。

原生 shell 与 MCP 子进程只默认继承运行所需的环境白名单，不继承宿主模型、渠道等凭据。MCP 配置中的显式 `env` 由部署者授权，应仅交给可信适配器；普通 Agent 不应通过配置获得组织秘密。原生 shell 仍可访问宿主文件系统，此环境收敛不构成容器隔离或完整凭据保险库；组织代码执行继续使用下述 Docker 运行器。

## 同一镜像运行完整产品

准备根 `.env`，填写模型、管理令牌；启用飞书时将飞书配置模板中的应用配置加入同一文件。

```sh
docker compose build
docker compose run --rm init
docker compose up -d web worker
# 按需启用同一产品的飞书渠道：
docker compose --profile feishu up -d
```

所有服务挂载根 `data/`，共同使用 `/data/org.db` 与产物目录。`feishu-daily-agent/docker-compose.yml` 保留旧入口兼容，构建同一根镜像；日常部署使用根 Compose 文件。

## Linux 常驻服务

`ops/zale-{web,worker,feishu}.service` 是使用同一产品代码的 systemd 模板。模板约定专用用户 `zale`、代码链接 `/opt/zale/current`、Python 环境 `/opt/zale-tools/venv`、配置 `/etc/zale/runtime.env` 和数据 `/var/lib/zale`。按目标机路径调整后安装所需服务。

配置文件至少包括以下字段；飞书启用时再加入渠道模板里的应用配置与独立保管的 token 加密密钥：

```dotenv
ZALE_DATABASE_URL=sqlite:////var/lib/zale/org.db
DATABASE_URL=sqlite:////var/lib/zale/org.db
ZALE_ACCEPTANCE_RECEIPTS=strict
API=https://your-provider.example/v1
APIKEY=your-api-key
MODEL=your-model-id
```

配置由 systemd 读取，权限设为 `0600`；代码目录不保存 `.env`。宿主 Worker 的服务用户需要能连接 Docker，容器内任务不挂载 socket。Web 模板只监听回环地址，可通过 SSH 转发访问；对外开放前配置主体令牌与反向代理。

```sh
sudo cp ops/zale-web.service ops/zale-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now zale-web zale-worker
systemctl status zale-web zale-worker
```

飞书另装 `ops/zale-feishu.service`，其 supervisor 使用进程锁和数据库租约拒绝第二个渠道实例。升级时先停止这些服务，完成一致备份与迁移，再切换 `current` 链接。

## 公网登录工作台

公网首页直接进入邀请制登录，登录或注册成功后进入 Linger 布局的消息界面。没有组织的账号也进入主界面；建立组织、邀请成员和配置岗位是显式管理操作。`ZALE_PUBLIC_DEMO=1` 仅用于独立、本机合成数据预览，正式公网入口不连接该服务。

反向代理剥离 `/workspace` 前缀并转给独立 Web 服务，其余路径跳转到对应 `/workspace` 路径。可从 [`ops/workspace.Caddyfile`](../ops/workspace.Caddyfile) 调整域名和回环端口。Caddy 的兜底重定向须保留显式 `*` 匹配器，避免将目标解释为路径匹配器。HTTPS 由反向代理提供，应用逐请求认证；不在登录入口叠加共享 Basic Auth。

### 邀请制组织工作区

邀请制工作区使用独立 Web、Worker、数据库和 Skill 目录，不覆盖旧工作区、飞书影子实例或已有数据。为新服务设置 `ZALE_WORKSPACE_ORIGIN`（完整 HTTPS Origin，不含路径）、`ZALE_DATABASE_URL` 和共享的 `ZALE_SKILLS_ROOT`。两服务使用相同数据库、模型配置和运行用户。先初始化独立数据库并生成一致快照，再启动 Web 与 live Worker。验证启动和登录后，再调整反向代理。

`ops/zale-workspace-web.service` 与 `ops/zale-workspace-worker.service` 提供单独的 Linux 服务模板。使用专用用户 `zale-workspace`；SQLite 库与 Skill 目录应在 `/var/lib/zale-workspace/`，配置保存在仅 root 可读的 `/etc/zale/workspace.env`。部署前验证 `current` 指向已测试发布目录，并保存反向代理原配置用于回滚。

`/workspace` 应重定向到 `/workspace/`；反向代理剥离 `/workspace` 前缀，将整个路径交给新 Web 服务，并限制请求体大小，例如 128 KiB。此路由不再使用 Basic Auth；应用对每个 API 请求验证独立会话，拒绝直接访问共享运行时。不要将新 Web 服务直接绑定公网。旧工作区继续使用独立入口和原认证，不共享 Cookie。

开通管理员账号：在新实例环境内以服务用户运行 `python -m server.workspace_invite`，通过受控渠道交付输出的一次性邀请码。登录后直接进入消息界面。需要协作时从账号管理建立组织、邀请验收成员、添加数字员工，再从工作页创建任务和派工。人类验收后可保留复盘、提炼已有岗位 SOP 的候选修订，采用后仍进入实验分层。

### 账号消息与服务模型

邀请制工作区可显式启用以下配置；沿用服务端 `API / APIKEY / MODEL` 的 OpenAI 兼容配置，不使用客户端模型或密钥：

```dotenv
ZALE_PERSONAL_CHAT_ENABLED=1
ZALE_PERSONAL_CHAT_TOKEN_LIMIT=100000
ZALE_PERSONAL_CHAT_TIMEOUT=600
```

额度为每个邀请账号的累计 token 上限，不是每日补发。默认 `0` 不自动开通额度；正值只在该账号首次消息时初始化缺失的预算，不覆盖已有额度（含显式零）。策略来源与预算记录保存在数据库中。超时是运维可调整的请求保护，不是评测能力或发布合格标准。未知用量、取消或异常按预留额度保守结算，并保留未知用量标记，不报告为真实计量。

`POST /api/access/chat` 只接受 `session_id / message`；历史、会话列表和停止接口位于同一路径下的 `/history /sessions /stop`。这些路径须经过应用 Cookie 会话与同源校验。客户端可携带 `X-Workspace-Subject` 防止同浏览器切换账号后旧页面继续操作；该声明不授予身份。会话数据库及浏览器缓存按账号隔离，不能把旧的共享会话历史直接开放给登录成员。

此入口仅文本对话，返回模型完整响应后通过 SSE 交付；没有原生工具、宿主文件、附件读取、Skills 或共享长期记忆权限。附带材料必须通过已有任务与交付流程处理，不能将文本对话视作 Worker 执行。部署升级会增量创建个人消息与预算策略表，仍先备份并在副本验证迁移。

### 飞书单消息导入

默认未配置。需要在独立组织工作区服务设置 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_CHAT_WHITELIST`，然后由运维在同一实例环境执行 `python -m server.workspace_feishu --org <组织ID> --space <空间ID> --chat <已批准会话ID>`。每个业务空间只能解析到一个有效的该应用会话绑定。组织管理员可在新建任务时输入该会话内的文本消息 ID；服务核对实际会话、保存内容快照摘要和原消息引用，不监听全群、不发送飞书消息、不继承旧群权限。需要群内即时协作、飞书身份登录或自动回执时，须另验这些通道，单消息导入不代表它们可用。

## 升级与恢复

先停止新派工并等待在途操作收敛，保留未知回执，再备份数据库与产物。SQLite 使用备份工具的一致快照；不要直接复制正在写入的数据库。

```sh
python ops/backup.py --help
python ops/supervisor.py --help
```

升级前在副本上验证迁移和二次幂等，核对组织、任务、知识、outbox 与产物引用。恢复同样先在隔离目录演练；保留原库和原产物，确认通过后再切换服务。

`/api/health` 和 `python -m zale --db <URL> worker --health` 用于检查组件、队列与租约。失败由任务事件、运行检查点及测试回执定位。未经授权的动作等待决定；预算耗尽停止新模型调用。


## 任务事件、跟进与通知节奏

`worker --daemon` 在原有单实例租约内先处理到期定时器和任务收件箱，再消费 Run；事件相与模型执行相分开提交。`worker --health` 的 `inbox` 提供待处理数量和最老事件年龄。澄清答复和任务补充通过现有 Work API 持久入队；来源键相同且内容一致时幂等，异内容拒收。授权、预算或容量不足保留事件等待，不消耗失败重试次数；任务暂停时保留跟进，到恢复后再处理。

任务级定时器沿用 `/api/work/op` 的可信主体和对象授权：

- `set_work_timer`：`task_id / note / actor`，一次性跟进用 `due_at` ISO 8601 时间；周期任务用 `kind=schedule` 和 `rule.every_min`，或 `rule.daily=HH:MM / rule.timezone`。
- `list_work_timers`：`task_id / actor`；`cancel_work_timer`：`task_id / timer_id / actor`。仅任务负责人或对应执行主体操作自己的定时器，正文中自报主体不授予权限。
- 每租户每负责人最多 50 个活跃定时器，周期最短 5 分钟；周期错过不补跑。到期只生成收件箱事件，模型只由 Worker 调度。

Run 的 `trigger` 区分 `human / event / timer`。缺字段的旧 Run 保持人工触发语义，未知值拒绝。自动触发 Run 只能读取，不运行命令、不修改业务文件、不写长期记忆，不把观察报告当成原任务验收完成；每次执行仍重验原批准、任务版本和当前任职。模型回复中的 `<timer in="30m">跟进说明</timer>`、`at`、`daily`、`every`、`cancel` 标记由受限适配器解析，任务和负责人由可信 Run 注入。自动轮只允许至少 10 分钟后的一次性跟进。缺少交互终端和确认回调时，危险操作直接拒绝并返回可辨原因。

发件节奏默认作用于无人触发通知；人工明确批准的即时回复和更正保持即时投递。默认时区 `Asia/Shanghai`，23:00–08:00 免打扰、同目标最短间隔 600 秒、同目标每日最多 20 次。部署可通过 `ZALE_OUTBOX_TIMEZONE / QUIET_START / QUIET_END / MIN_GAP_SECONDS / DAILY_CAP` 配置；`ZALE_OUTBOX_SCOPE=all` 可显式扩大到全部首次投递，租户策略也可通过 `outbox_pacing_for(tenant)` 注入。等待不增加 attempts、不判失败；重试和未知结果对账不受节奏限制。合并只针对同租户、同目标、同消息类型、同投递模式与发送身份的待发意图，保留各自回执，不改变原意图键或授权边界。

### 常驻事件与通知的运行边界

常驻 Worker 的每轮事件相扫描临近截止的委派任务，将截止、已准入的飞书消息和工作通知的未知回执写入同一个工作收件箱。飞书消息必须同时满足有效渠道读绑定、来源所有者及唯一任务来源引用；同群不能推定同任务。入队后与每个后续动作边界都会重查来源撤权、消息版本、撤回和渠道绑定。工作事件与渠道原始重放事件共用表，但两个消费者分别按任务绑定筛选，不能互相认领。

未知回执只产生待对账观察，保留原 `delivery_unknown`，不会据此重发或宣称送达。任务通知保存任务、范围、版本、接收人、成员和任职快照，投递前重查当前事实；失效意图先取消，再判断免打扰等节奏。飞书用户入站直接回复使用已批准的渠道自动回复时间窗，仍受目标间隔和日限额约束；显式 `ZALE_OUTBOX_SCOPE=all` 时统一免打扰窗继续适用。

根 Worker 不凭空装配外发渠道。未注入通知投递端口时，`worker --health` 的 `notifications` 返回积压、最老等待时间与未知回执数；有待发通知时状态为 `waiting_channel`，由已配置的共享数据库渠道服务投递。嵌入式装配可以向 `build_worker(..., notification_dispatch=...)` 提供沿用原 outbox 的受限适配器；回调在模型执行事务之外运行。没有渠道不影响任务执行，但通知排队不代表送达。`worker --once` 同样先处理事件和定时器，再至多执行一个 Run；`queue_empty` 仅描述 Run 队列，事件结果另在 `inbox` 返回。

## 文档自动保存与引用消费

文档返回真实 `created_by`。保存绑定文档自身的组织与空间，资料库的筛选范围不会改变其归属。自动保存更新通过 `POST /api/docs` 携带 `expected_revision`，服务端以原子版本比较防止旧草稿覆盖新内容；冲突返回 `doc_revision_mismatch`，已删除页面返回 `doc_not_found`。资料库改名也原子推进同一文档版本，同名重试不改变版本，避免旧编辑页覆盖新名称。前端保留未保存内容，并停止盲目重试。旧客户端省略版本字段时仍沿用既有保存契约。

聊天 `references` 事件的 `data` 保持每类最多 20 条实际处理回执；超额项在同一事件的 `rejected_references` 中逐项返回 `reference_count_limit`，不读取或注入超额正文。畸形项也产生失败回执并保留输入位置。已消费前缀的正文会带 `truncated / source_chars / consumed_chars` 与明确 reason_code，注入材料中同样标记截断。消费回执不包含正文或凭据。

## 模型评测的进程与结果边界

`eval/failure_stability.py` 从原始 GAIA 数据恢复题目和附件，预测记录仅用于选题。缺少原题或附件时拒绝重测。每次重复使用独立 HOME、工作目录和临时文件目录；`ZALE_BENCHMARK_SCRATCH` 指定该次工具提示中的临时目录。有效结果必须匹配题目 ID 与 worker 输出结构；基础设施错误、watchdog 超时和缺失结果不进入能力失败率分母。

Windows worker 先在启动握手处等待，加入专属 [Job Object](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects) 后才运行原评测模块。结果完整落盘后允许自然退出；线程或工具仍在运行时，生产者回收该 Job，等待进程句柄退出并核对 Job 内活动进程归零。外层超时也沿同一路径清理。Job 归属或清理失败属于基础设施故障，不能据此宣布实验成功。POSIX 使用原进程组边界，发送终止信号后等待组内非僵尸成员退出；独立会话不具有 Windows Job 的后代归属保证。

`perTask.runOutcomes` 保留实际退出码、`committedCleanup`、`cleanupVerified`、最终标记、token 计数与基础设施状态。超时未返回的用量不代表实际费用为零。生产者主动清理已落盘结果与 worker 自然异常退出分别记录；watchdog 即使成功清理仍是基础设施失败。每题有效重复数、总体置信度及命令退出码按实际有效结果计算，不用过程退出码替代题目结果。

实验的单次时间预算不构成产品发布时限。来源健康检查分别报告产物结构、生产者可运行性、发布阻断与学习资格；有完整回执且已回收的 worker 仅因实验预算超时，保留为非阻断观察，不伪报有效重复或高置信结论。输出损坏、清理失败及其他基础设施故障仍需处理。低置信或含基础设施失败的批次不得生成稳定失败待修工单。采集与收尾使用同一份时间最新的产物及内容散列，来源变化后拒绝沿用旧判定；待修信号保留观察模型与产物身份，不将一个模型路由的结论推广到其他路由。

## Composio 只读连接器

默认关闭。设置 `ZALE_CONNECTORS_ENABLED=1` 并执行正常数据库迁移后启用。旧名 `EVOHARNESS_CONNECTORS_ENABLED` 仍可用，新名优先。每套环境应设置稳定且不同的 `ZALE_ENVIRONMENT_KEY`。账号标识由服务器在建连时生成并持久化，改环境名不会重写已有记录。连接器沿用服务端 SecretStore，使用账号设置中的 Composio 密钥表单，禁止把项目密钥放进浏览器存储。轮换后需要重新连接。

**内容出境。** Composio 是第三方托管服务，授权及读取内容会经其转发，没有自托管模式。部署方须先确认允许投递的资料范围和上游 OAuth scope。应用只允许指定资源的 GET，未开放任意 URL、请求头、写工具或 trigger。已有飞书渠道独立运行。默认关闭时保留旧版密钥和授权链接接口，不能借此导入。

1. 登录后用 `GET /api/connectors?org=...` 查看目录。未配置为 `not_configured`，密钥已保存但尚未确认连接为 `configured_unverified`，上游账号、用户、工具包和配置匹配后为 `connected`，断开后为 `revoked`。仅按 `available_actions` 调用。
2. `POST /api/connectors/connect` 传 `provider` 和可选的 `org_id`、`auth_config_id`。不指定配置时查找或建立托管配置。打开返回的 `redirect_url`，随后调用 `GET /api/connectors/status?connection_id=...`。仅信服务端对账结果。可选 `ZALE_CONNECTOR_CALLBACK_URL` 应指向受控回跳页，页面可以向同源 opener 发送 `evo.connector.linked` 提示刷新。
3. 已连接账号在管理弹窗填写相对路径和可选查询参数，例如 `/repos/OWNER/REPO/issues?per_page=10`。确认后先授权再导入。工作区账号与未支持此操作的工具包没有此入口。通过 API 使用时，本人确认后 `POST /api/connectors/authorize`。示例请求为 `{"connection_id":"…","revision":2,"resource":"/repos/OWNER/REPO/issues","params":{"per_page":10},"confirm":true}`，版本取自状态响应。再向 `POST /api/connectors/import` 提交同一连接、资源和参数，省略版本与确认字段。每次只取一页，允许的相对路径及参数见 `zale/connectors/source_reader.py`。读取超限、身份不符或未获批准时不会写入文档。工作区账号不能直接签发读取批准或调用导入。
4. 同一批准重复导入复用回执。要获取新版本，重新审批。读超时且结果不明时 `external_imports.import_state` 为 `unknown`，对照 Composio 请求日志及本地 source_ref 后再决定是否重新批准。未知格式保留为降级文档，附件只登记元数据。
5. `POST /api/connectors/revoke` 传 `connection_id` 和 `confirm: true`。断开 Composio 连接并撤销本地读授权。已导入的历史文档保留。若还需撤销第三方 OAuth 凭据，应到对应服务核查。关闭开关停止新路径，保留审计记录。

## Skill 首路由开发评测

使用项目的 OpenAI 兼容模型配置，运行 `python -m eval.skill_routing SPEC.json --output ../scratch/route-eval`。只使用获准交给该模型的请求和能力证据。回放只模拟目录、检索、简介读取，首次调用 skill 或 delegate 就停止，不运行任务，不写入技能。其独立评测提示和工具集合与完整 Worker 有差异。

通过 `zale.knowledge.first_route.freeze_execution(session, binding, evidence)` 获取当前任务可见的索引、绑定和经正文校对的能力摘录。也可输入独立的合成开发集。JSON 最小结构如下，示例内的预期仅适用于该合成目录。

```json
{
  "identity": "example",
  "index": {"skills": [
    {"name": "review", "description": "检查实现和回归"},
    {"name": "guide", "description": "撰写项目使用说明"}
  ]},
  "evidence": {"review": "审查代码变更", "guide": "编写安装和使用文档"},
  "cases": [
    {"id": "a", "request": "依据改动更新安装指南", "expected": "guide"},
    {"id": "b", "request": "找出改动引入的回归", "expected": "review"}
  ],
  "target": "a",
  "guards": ["b"],
  "editable": ["review", "guide"]
}
```

可用 `history` 提供逐题消息历史，子代理行使用 `kind: "agent"`。每题三次，多数决定命中，直接回复、非法参数、平票、耗尽轮次均计未命中。模型或模拟器异常单列，禁止晋级。先跑基线，仅当目标错、保护例正确时开始归因。生成和独立审校限定可编辑竞争入口，简介上限沿用 Worker 的 500 字符。小批通过后复用本轮相同候选、相同环境、相同请求和重复序号的观测。全量没有退化且有修复时仅标记为候选。

输出目录按身份隔离使用，限制访问权限。逐次报告包含观察轨迹、环境指纹、改写前后文本、审校和保护结果。经验记录按身份、目录作用域和竞争入口检索。旧经验只作为线索，不沿用旧分数。开发集结果不代表留出集或任务执行成功率。上线仍须走已有 Skill 发布流程。

## 飞书群消息研判

设置 `FEISHU_ASSESSMENT_ENABLED=1` 启用，`FEISHU_ASSESSMENT_MODE` 取 `observe`（只记录研判结果）或 `auto`（被忽略的消息不再分类、抽取和出草稿）。研判调用真实模型：需要 `FEISHU_ALLOW_LIVE_MODEL=1`，模型取 `FEISHU_ASSESSMENT_MODEL`，留空用 `LLM_MODEL`；该开关同时让分类、任务抽取和兜底回复改用模型，调用失败时各自回到规则，待办只会从任务类消息里提取。只有群聊里没有 @ 机器人的消息会被研判，私聊、@ 机器人和指令（改/纠正/验证等）不经研判。`FEISHU_ASSESSMENT_SCOPE` 写明本部署的服务范围，留空用通用措辞；范围进入提示词和提示词版本。

启用自动模式前，用留存的历史消息回放核对：

```sh
cd feishu-daily-agent && python scripts/replay_assessment.py --db data/agent.db --out ../assessment-replay.json
```

脚本只读打开数据库，对群聊里未 @ 机器人的非指令消息逐条研判，对照人工批准记录汇总接受、忽略和不可用的数量；人工批准过的消息全部被接受且没有不可用时退出码为 0。输出含消息原文，不要提交进仓库。模型配置有问题时脚本直接报出错误类别。

上线后按消息抽查 `reply_decisions` 里的 `assessment_accept`、`assessment_ignore` 和 `assessment_stop`。`assessment_stop` 表示模型不可用或研判结果无法校验，对应消息没有被处理，原因看服务日志里的“模型调用失败”。`python scripts/probe_assessment.py --db FILE --tenant TENANT --chat-id CHAT --start YYYY-MM-DD --labels labels.json` 只读统计 UTC 起算七天内 observe 模式的研判记录：标注文件是消息 ID 到布尔值的 JSON 对象，正确接受为 true，省略则列出待核对 ID；窗口完整、版本一致且误判不超过 10% 时退出码为 0。自动模式仍受原有回复审批和权限约束。

群聊全量接收需在飞书开放平台选择接收群聊中所有消息，发布版本并通过审核。通过 `FEISHU_GROUP_LISTEN_MODES=oc_a=mentions,oc_b=all` 覆盖群策略。群名单同步须单独开启 `FEISHU_POLICY_SYNC_ENABLED`，首次名单用 `python scripts/sync_chat_members.py --chat-id CHAT` 立即同步，否则要等第一个同步间隔；缺失或损坏的名单回退到群级准入。回复超出 100 词时保留正文，编辑缩短后再审批。

## GitHub 代理账号与凭据轮换

使用独立系统账户和专用 GitHub 登录。将 `GH_AGENT_CONFIG_DIR` 指向隔离的 gh 配置目录，`GH_AGENT_NAME` 填写代理登录名，`GH_AGENT_EMAIL` 填写提交邮箱。轮换时先暂停交付，撤销旧凭据，在独立目录重新登录，通过 `python feishu-daily-agent/scripts/gh-agent.py api user --jq .login` 核对代理身份。不可复制操作者的凭据。

`ZALE_WORK_SUBSCRIPTION_ENABLED=1` 启用线程订阅。授权宿主可通过 `python -m zale.channels.github --tenant TENANT --org ORG --space SPACE --repo owner/repo --since 2026-01-01T00:00:00Z` 拉取指定范围的订阅事件。程序按租户、组织、空间和仓库调用 `poll_github`，用 `GithubReader(AgentCLI().api, threads)` 提供显式跟踪的线程。水位仅在事务提交后推进。评论和检查结果只作为资料。

发布默认关闭。设置 `ZALE_GITHUB_REPO=owner/repo` 和 `ZALE_GITHUB_BASE_SHA` 的完整提交哈希。将审核过的 `delivery.patch` 与 `delivery.md` 放在该 Run 工作目录。在独立审批端使用 `delivery_digest(workspace_payload(workdir, repo), base)` 计算摘要，批准目标类型 `github_delivery`、任务 ID、当前修订、所属组织、运行主体、动作 `publish_pr` 和该摘要。仅人工触发的在线委派执行可见此工具。草稿 PR 不自动合并，关闭 PR 也需独立验收。缺少凭据时先修复代理身份，再重新授权续跑。

## 组织服务接口

`zale/contracts.py` 定义 IdentityResolver、SourceReader、WorkService、KnowledgeService、TransportAdapter、CandidateEvaluator。ExecutionAdapter 由 `zale/work/executor.py` 定义。调用方分别提供已认证身份、受限来源、任务合同、可见知识索引、出站身份和冻结评估输入。

## 工作模块索引

| 责任 | 模块 |
|---|---|
| 任务与执行 | `zale/work/__init__.py`、`zale/work/models.py`、`zale/work/service.py`、`zale/work/state.py`、`zale/work/stage.py`、`zale/work/execution.py`、`zale/work/executor.py`、`zale/work/worker.py`、`zale/work/worker_cli.py`、`zale/work/acceptance.py`、`zale/work/checker.py`、`zale/work/integrity.py` |
| 权限与工具 | `zale/work/agent_adapter.py`、`zale/work/agent_instructions.py`、`zale/work/agent_runtime.py`、`zale/work/tool_isolation.py`、`zale/work/github_delivery.py`、`zale/work/composio.py` |
| 事件与调度 | `zale/work/event_sources.py`、`zale/work/inbox.py`、`zale/work/intake_binding.py`、`zale/work/intake_journal.py`、`zale/work/wakeups.py`、`zale/work/timers.py`、`zale/work/scheduling.py`、`zale/work/notifications.py` |
| 协作与资料 | `zale/work/objectives.py`、`zale/work/plans.py`、`zale/work/proposals.py`、`zale/work/handoffs.py`、`zale/work/supplements.py`、`zale/work/doc_import.py`、`zale/work/reference_context.py`、`zale/work/user_docs.py`、`zale/work/user_doc_activity.py` |
