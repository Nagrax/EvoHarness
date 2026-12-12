<p align="center"><img src="logo.png" alt="Zale" width="96" height="96"></p>

<h1 align="center">Zale</h1>
<p align="center"><strong>把工作交给数字员工，让交付成为下一次工作的经验。</strong></p>
<p align="center">自托管 · 原生 Agent Harness · 组织与个人工作台</p>
<p align="center">
  <a href="https://github.com/Nagrax/Zale/actions/workflows/ci.yml"><img src="https://github.com/Nagrax/Zale/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.11%2B-3776AB" alt="Python 3.11+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="MIT"></a>
</p>
<p align="center">
  <a href="https://47.106.200.90/">在线工作台</a> ·
  <a href="#快速开始">本机运行</a> ·
  <a href="docs/OPERATIONS.md">部署文档</a> ·
  <a href="#开发与接口">开发与接口</a>
</p>

<p align="center"><img src="assets/demo/workspace.gif" width="100%" alt="Zale 工作台：消息、资料库、Wiki 和连接器的真实界面切换"></p>

Zale 将消息、资料、组织任务和常驻 Worker 放在同一个工作台中。为工作指定负责人、岗位权限与验收条件，批准后由 Worker 执行，保留产物、检查结果和用量；验收反馈再形成岗位知识与 SOP 候选，审核采用后供后续工作复用。

Web、CLI 与可选飞书渠道共享任务和交付记录。底层使用仓库内的原生 Agent Harness，支持 OpenAI 兼容接口和 Anthropic 原生接口，可接云端或本机模型服务。

## 看看 Zale 如何工作

### 资料随工作一起积累

在资料库中创建、编辑和整理页面，自动保存内容；文档带版本，遇到并发修改时保留草稿并提示冲突。需要上下文时，将资料引用带入会话，执行记录保留引用回执。

<p align="center"><img src="assets/demo/library.gif" width="100%" alt="在 Zale 资料库新建项目页面，编辑验收清单，自动保存后重新打开"></p>

### 一个工作台，连续的工作上下文

消息、资料库、Wiki 和连接器沿同一导航展开。个人会话支持模型选择、工具调用、MCP、上下文折叠、会话恢复和 Skills 检索。共享工作区使用邀请注册、账号登录及成员资格校验。

### 数字员工有岗位，也有交付责任

组织内的业务单元、岗位、任职、空间、目标和工作计划共同约束任务。批准绑定任务版本；Worker 通过租约领取 Run，在检查点上接续，记录产物与执行证据，支持暂停、接管和独立验收。

<p align="center"><img src="assets/demo/work.gif" width="100%" alt="查看 Zale 组织工作项看板，打开两个任务的目标、验收条件和执行入口"></p>

| 工作环节 | Zale 如何处理 |
| --- | --- |
| 明确工作 | 目标、资料、负责人、业务空间与验收条件放在同一任务中。 |
| 批准执行 | 校验主体、岗位授权、任务版本和执行额度，再派发 Run。 |
| 持续推进 | Worker、任务收件箱、事件与定时器跟进工作；自动触发轮保持只读。 |
| 验收交付 | 产物、检查证据和用量随 Run 保存，验收人决定通过或返工。 |
| 形成经验 | 知识保留来源和版本；反馈生成 SOP 候选，经审核采用后复用。 |

### 经验如何进入下一次执行

Zale 将“发生过什么”和“下一次应如何做”分开保存：会话与执行记录用于续接，知识和 Skills 用于复用。Skills 的读取与采用校验主体、空间、作用域代次及内容身份，避免把其他成员的资料或已撤销的技能带入任务。

对外消息经过 outbox 并保存投递回执；未知投递结果保留待对账状态。执行额度由组织与空间共同约束，预算网关记录模型用量。

## 快速开始

需要 **Python 3.11+** 与 Git；前端无需单独构建。

```sh
git clone https://github.com/Nagrax/Zale.git
cd Zale
python -m venv .venv
```

激活虚拟环境：

| 平台 | 命令 |
| --- | --- |
| Windows PowerShell | `.\.venv\Scripts\Activate.ps1` |
| macOS / Linux | `source .venv/bin/activate` |

在项目根目录安装依赖并初始化合成组织：

```sh
python -m pip install -r requirements.txt
python -m zale --db sqlite:///data/org.db init
python -m zale --db sqlite:///data/org.db serve
```

打开 [本机工作页](http://127.0.0.1:8800/#/work)，设置租户 `local`、本人 `founder`、组织 `org-demo`。初始化生成示例岗位、目标和任务，浏览这些内容无需先接入飞书或模型。

同一份任务也能从 CLI 读取：

```sh
python -m zale --db sqlite:///data/org.db work view --tenant local --owner founder --org org-demo --json
```

本机身份选择用于单用户体验。共享部署通过认证主体与当前成员资格授权，见[部署与运行](docs/OPERATIONS.md)。

## 接上模型，运行 Worker

### 配置模型

将 [`.env.example`](.env.example) 复制为 `.env`，填写实际可用的接口、密钥与模型 ID：

```dotenv
API=https://your-provider.example/v1
APIKEY=your-api-key
MODEL=your-model-id
ZALE_DATABASE_URL=sqlite:///data/org.db
```

可先运行 `python -m agents.main`，确认原生 Agent 能正常回复。本机模式的浏览器设置作用于对应交互请求；邀请制工作区使用服务端模型配置。后台 Worker 使用自己的环境或根 `.env`，需要单独确认配置可读。

### 设置额度

组织和业务空间分别设置累计 token 额度。以下为合成组织的示例：

```sh
python -m zale --db sqlite:///data/org.db budget set --org org-demo --actor founder --tokens 100000
python -m zale --db sqlite:///data/org.db budget set --org org-demo --space space-support --actor founder --tokens 50000
python -m zale --db sqlite:///data/org.db budget view --org org-demo
```

### 启动常驻执行

在另一终端激活同一虚拟环境，从项目根目录运行：

```sh
python -m zale --db sqlite:///data/org.db worker --daemon --profile live
```

在工作页补齐目标、资料和验收条件，准备执行环境后批准启动。查看队列、租约、事件和通知积压：

```sh
python -m zale --db sqlite:///data/org.db worker --health --json
python -m zale work create --help
```

涉及代码执行与测试验收的组织任务需要 Docker 和相应镜像：

```sh
docker build -f ops/Dockerfile.checker -t zale-checker:latest .
```

检查器记录 pytest 收集结果和 JUnit，并核对原有测试、参数化用例与辅助文件。镜像、目录与资源权限见[运行文档](docs/OPERATIONS.md)。

## 架构

```mermaid
flowchart TD
    Entry["Web · CLI · 可选飞书"] --> API["组织与任务 API<br/>主体 · 岗位 · 空间 · 批准"]
    API --> State["共享数据库<br/>Task · Inbox · Run · 预算 · 回执"]
    State --> Worker["常驻 Worker<br/>租约 · 事件 · 定时器"]
    Worker --> Agent["原生 Agent Harness<br/>工具 · MCP · 会话记忆 · Skills"]
    Agent --> Delivery["产物与验收<br/>检查证据 · 人工结论"]
    Delivery --> Learning["岗位知识与 SOP 候选"]
    Learning -->|审核采用| Agent
```

应用服务负责授权与状态迁移，Worker 调度 Run，原生 Agent 运行模型与工具循环。知识、Skills 和验收沿原任务记录接续。

原生本机工具继承最小运行环境，文件访问受宿主权限约束；组织代码任务由 Docker 执行器隔离。个人 OAuth、组织服务身份与任务批准分别校验。

## 自托管与飞书

Web、Worker 和启用的渠道共用数据库与产物目录。多进程部署使用绝对数据库路径，为服务配置独立身份、模型与持久化。

仓库提供 Docker、Compose 及 systemd 模板。按[运行与维护](docs/OPERATIONS.md)配置身份、访问令牌与存储后：

```sh
docker compose build
docker compose run --rm init
docker compose up -d web worker
```

[在线工作台](https://47.106.200.90/)使用邀请注册与登录。登录后进入消息界面，消息历史按账号持久化；此入口使用服务模型进行文本对话，任务执行从工作页进入批准、Worker 和交付流程。

飞书是可选渠道，接入已有渠道服务与授权绑定，见[飞书使用手册](docs/飞书机器人使用手册.md)。单消息导入、个人 OAuth 和渠道通知分别配置。

以下三项各有开关，步骤见[运行与维护](docs/OPERATIONS.md)：

- **连接器**：经 Composio 只读接入 GitHub、Gmail、Notion 等外部服务。密钥保存在服务端凭据库，授权后每次导入按相对路径单独批准，内容作为文档进入资料库。
- **群消息研判**：飞书群里没有 @ 机器人的消息先由模型判断是否在向助手提出请求，寒暄与无关内容不再进入分类、检索和草稿；私聊、@ 机器人和管理指令照常处理。启用前先用留存的历史消息回放核对。
- **话题订阅与 GitHub 渠道**：任务可订阅飞书或 GitHub 话题，后续回复送达对应任务；审核过的补丁由专用代理账号发布为草稿 PR，合并仍由人决定。

## 从 EvoHarness 升级

Zale 是 EvoHarness 的延续，原仓库历史保留。已有 checkout 可更新远程地址，无需重新初始化业务库：

```sh
git remote set-url origin https://github.com/Nagrax/Zale.git
```

新命令使用 `python -m zale`，旧 `python -m evoharness` 入口及 Python 导入保留兼容。配置优先使用 `ZALE_*`；旧 `EVOHARNESS_*` 作为回退，同一项同时配置时以新名称为准，包括显式空值。

新安装使用 `.zale` 保存运行状态；已有 `.evoharness` 且尚无 `.zale` 时继续读取原目录，保留会话、Skills 和凭据库。数据库结构与加密数据无需因改名重建。若要迁移状态目录，先停止全部相关进程，备份后整体移动；不要把凭据库和其密钥分开。systemd 服务迁移步骤见[运维文档](docs/OPERATIONS.md)。

## 开发与接口

| 入口 | 用途 |
| --- | --- |
| `python -m zale work --help` | 创建、批准、派工、验收、接管及读取证据 |
| `GET /api/work/schema` | 工作操作契约，供脚本与 Agent 读取 |
| `GET /api/work/view` · `GET /api/work/evidence` | 任务和执行证据 |
| `POST /api/work/op` | 通过统一授权层提交工作动作 |
| `python -m agents.main` | 原生交互式 Agent |
| `python desktop.pyw` | 复用 Web 的本地桌面窗口 |

```text
agents/              Agent Loop、工具、MCP、会话、记忆与 Skills
zale/                组织、工作、授权、预算、知识与凭据引用
server/ frontend/    Web API 与零构建工作台
feishu-daily-agent/  可选飞书渠道
integration/        渠道桥接
ops/                监督、隔离检查、备份与恢复
eval/ tests/         评测入口与回归
```

开发导航见[开发文档](docs/AGENT-HANDOFF.md)。修复缺陷请附回归测试；提交问题时包含脱敏错误、复现步骤与版本。

产品门禁覆盖核心、飞书和集成套件。前端回归需要 Node.js 22+：

```sh
python -m pip install -r feishu-daily-agent/requirements-dev.txt
python eval/isolation_coverage.py prepare
python eval/digital_employee_gate.py --jobs product --output-dir ../scratch/zale-gate
```

README 中的 GIF 来自隔离本机实例的真实操作，使用合成演示资料。模型效果通过[独立评测](eval/run_benchmark.py)记录输入、模型和预算；真实渠道与部署通过各自的运行证据验收。

## License

[MIT](LICENSE)
