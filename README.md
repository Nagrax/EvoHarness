<p align="center"><img src="logo.png" alt="EvoHarness" width="96" height="96"></p>

<h1 align="center">EvoHarness</h1>
<p align="center"><strong>自托管的数字员工工作台</strong></p>
<p align="center">
  <a href="https://github.com/Nagrax/EvoHarness/actions/workflows/ci.yml"><img src="https://github.com/Nagrax/EvoHarness/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.11%2B-3776AB" alt="Python 3.11+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="MIT"></a>
</p>
<p align="center">
  <a href="https://47.106.200.90/">登录工作台</a> ·
  <a href="#快速开始">本机体验</a> ·
  <a href="#常驻数字员工">运行 Worker</a> ·
  <a href="#架构">架构</a> ·
  <a href="#部署">部署</a>
</p>

把任务交给有岗位和权限的数字员工：批准执行、跟踪产物、验收交付，再把反馈带回岗位知识和 SOP。EvoHarness 的 Web 工作台、CLI 与可选飞书渠道共用组织、任务和交付记录，底层使用本仓库的原生 Agent Harness。

## 从这里开始

| 你想做什么 | 入口 |
| --- | --- |
| 进入在线工作台 | [登录](https://47.106.200.90/)，邀请注册后进入消息界面 |
| 在自己电脑上体验 | [快速开始](#快速开始)，先浏览任务，再配置模型 |
| 让数字员工持续处理工作 | [常驻数字员工](#常驻数字员工)：模型、额度与 Worker |
| 部署共享工作区 | [运行与维护](docs/OPERATIONS.md)，正式实例使用邀请注册与登录 |
| 接入脚本、Agent 或扩展代码 | [接口与开发](#接口与开发) · [开发导航](docs/AGENT-HANDOFF.md) |

## 工作如何形成交付

一项工作记录目标、负责人、业务空间和验收条件。批准绑定任务版本，Worker 领取 Run 后执行；产物、检查结果与用量保留在交付记录中。验收人决定通过或返工，反馈可为已加载的岗位 SOP 形成候选修订，审核采用后再供后续任务复用。

| 能力 | 当前实现 |
| --- | --- |
| 组织与任务 | 业务单元、岗位、任职、空间、目标与工作计划；任务支持批准、派工、暂停、接管和验收。 |
| 常驻执行 | Worker 通过租约领 Run，保存检查点和产物；任务收件箱与定时器驱动后续跟进，自动触发轮保持只读。 |
| 资料库与 Wiki | 文档编辑、自动保存、版本冲突保护和材料引用回执；组织、知识、日报等视图按当前范围读取。 |
| 记忆与岗位 SOP | 会话续接和长期记忆；知识保留来源、版本及冲突，Skills 与候选采用受主体、空间和内容身份约束。 |
| 授权、预算与通知 | 组织执行校验主体、批准和额度；对外消息经过 outbox，记录投递回执，未知结果保留待对账状态。 |
| 原生 Agent | 工具调用、MCP、上下文折叠与 Skills 检索；支持 OpenAI 兼容接口和 Anthropic 原生接口。 |

## 快速开始

需要 Python 3.11+ 与 Git。工作台无需单独构建前端。

```sh
git clone https://github.com/Nagrax/EvoHarness.git
cd EvoHarness
python -m venv .venv
```

激活虚拟环境：Windows PowerShell 使用 `.\.venv\Scripts\Activate.ps1`，macOS/Linux 使用 `source .venv/bin/activate`。然后从项目根目录运行：

```sh
python -m pip install -r requirements.txt
python -m evoharness --db sqlite:///data/org.db init
python -m evoharness --db sqlite:///data/org.db serve
```

打开 [本机工作页](http://127.0.0.1:8800/#/work)，设置本机工作身份：租户 `local`、本人 `founder`，组织 ID 使用 `org-demo`。初始化生成合成组织、岗位、目标和示例任务，浏览这些内容无需先接入飞书。

同一份数据也能从 CLI 读取：

```sh
python -m evoharness --db sqlite:///data/org.db work view --tenant local --owner founder --org org-demo --json
```

本机身份选择用于单用户体验。共享部署通过认证主体与当前成员资格授权；正式工作区的注册登录见[部署说明](docs/OPERATIONS.md)。

## 常驻数字员工

### 1. 配置模型

将 [`.env.example`](.env.example) 复制为 `.env`，填写实际可用的地址、Key 与模型 ID。兼容接口可以来自云服务，也可以来自本机模型服务。

```dotenv
API=https://your-provider.example/v1
APIKEY=your-api-key
MODEL=your-model-id
EVOHARNESS_DATABASE_URL=sqlite:///data/org.db
```

Web 与后台 Worker 需要各自可读的服务配置。本机模式的浏览器模型设置作用于对应交互请求；邀请制工作区使用运维配置的模型，不接收浏览器传入的密钥或模型地址。后台 Worker 使用自己的环境或根 `.env`。也可用 `python -m agents.main` 打开原生交互式 Agent，先确认模型能够正常回复。

### 2. 设置执行额度

组织和业务空间分别设置累计 token 额度。以下是演示组织的配置示例：

```sh
python -m evoharness --db sqlite:///data/org.db budget set --org org-demo --actor founder --tokens 100000
python -m evoharness --db sqlite:///data/org.db budget set --org org-demo --space space-support --actor founder --tokens 50000
python -m evoharness --db sqlite:///data/org.db budget view --org org-demo
```

### 3. 启动 Worker

在另一终端激活同一虚拟环境，从项目根目录运行：

```sh
python -m evoharness --db sqlite:///data/org.db worker --daemon --profile live
```

在工作页补齐目标、资料和验收条件，准备好任务所需的执行环境后批准启动。任务详情保留执行与验收记录；队列、租约、事件和通知积压可通过健康命令查看：

```sh
python -m evoharness --db sqlite:///data/org.db worker --health --json
python -m evoharness work create --help
```

有代码执行与测试验收的任务需要 Docker 及相应镜像。默认检查镜像的构建命令是：

```sh
docker build -f ops/Dockerfile.checker -t evoharness-checker:latest .
```

检查器记录 pytest 收集与 JUnit，并核对原有测试、参数化用例和辅助文件。工作目录、镜像与资源权限见[运行说明](docs/OPERATIONS.md)。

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

工作台集中查看执行状态，应用服务负责授权与状态迁移，Worker 调度 Run，原生 Agent 负责模型与工具循环。知识、Skills 和交付都沿原任务记录接续。

原生本机工具继承最小运行环境，文件访问仍受宿主权限约束。组织代码任务通过 Docker 执行器提供隔离；个人 OAuth、组织服务身份与任务批准分别校验。

## 部署

Web、Worker 与启用的渠道使用同一数据库和产物目录。多进程部署使用绝对数据库路径，并为服务独立配置模型、认证主体及持久化。

仓库提供根 Docker 镜像、Compose 文件和 systemd 模板。按[运行与维护](docs/OPERATIONS.md)配置服务身份、访问令牌和存储后，可使用：

```sh
docker compose build
docker compose run --rm init
docker compose up -d web worker
```

公网[工作台](https://47.106.200.90/)使用邀请注册与登录，登录后直接进入消息界面，无组织账号也可进入。消息历史按账号持久化；此入口使用服务模型进行文本对话，不读取宿主文件或调用原生工具。任务执行仍从工作页进入批准、Worker 和交付流程。自托管时按运维文档设置反向代理、备份、升级与恢复流程。

飞书按需启用，使用已有的渠道服务与授权绑定；接入步骤见[飞书使用手册](docs/飞书机器人使用手册.md)。新邀请制工作区的单消息导入、个人 OAuth 与渠道通知分别配置和验证。

## 接口与开发

| 入口 | 用途 |
| --- | --- |
| `python -m evoharness work --help` | 创建、批准、派工、验收、接管及读取证据 |
| `GET /api/work/schema` | 工作操作契约，供脚本与 Agent 读取 |
| `GET /api/work/view`、`GET /api/work/evidence` | 查看任务与执行证据 |
| `POST /api/work/op` | 在同一授权层提交工作动作 |
| `python -m agents.main` | 原生交互式 Agent |
| `python desktop.pyw` | 复用 Web 的本地桌面窗口 |

```text
agents/              Agent Loop、工具、MCP、会话、记忆与 Skills
evoharness/          组织、工作、授权、预算、知识与凭据引用
server/ frontend/    Web API 与零构建工作台
feishu-daily-agent/  可选飞书渠道
integration/        渠道桥接
ops/                监督、隔离检查、备份与恢复
eval/ tests/         评测入口与回归
```

开发入口见[开发导航](docs/AGENT-HANDOFF.md)。修复缺陷请附回归测试；问题报告请包含脱敏错误、复现步骤和版本。

产品门禁覆盖核心、飞书与集成回归，前端相关测试需要 Node.js 22+。安装开发依赖并准备隔离运行环境后执行：

```sh
python -m pip install -r feishu-daily-agent/requirements-dev.txt
python eval/isolation_coverage.py prepare
python eval/digital_employee_gate.py --jobs product --output-dir ../scratch/evo-gate
```

模型效果由[独立评测](eval/run_benchmark.py)记录输入、模型与预算。实验预算超时保留为观测，学习消费另行校验置信度和来源；真实渠道与部署验收使用各自的运行证据。

[MIT License](LICENSE)
