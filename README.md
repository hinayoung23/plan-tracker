# Plan Tracker

<a id="chinese"></a>
<a id="english"></a>

**简体中文** · [English](https://github.com/hinayoung23/plan-tracker/blob/main/README.en.md)

Plan Tracker 是一个长期计划管理 MCP 服务，也可作为 OpenClaw 插件使用。你可以在对话中创建学习、项目或健身计划，将目标拆成里程碑，记录投入时间和进度，并在常用聊天渠道接收提醒。

[安装](#install) · [快速上手](#quick-start) · [通知与提醒](#notifications) · [运行架构](#architecture) · [工具与开发](#reference) · [版本发布](https://github.com/hinayoung23/plan-tracker/releases)

<a id="install"></a>

## 安装 OpenClaw 插件

先完成 OpenClaw 的初始化，再任选以下一种方式安装插件。[OpenClaw 入门](https://docs.openclaw.ai/start/getting-started)

### 从 GitHub 下载

```bash
release_url=https://github.com/hinayoung23/plan-tracker/releases/download/v2.15.0
curl -fLO "$release_url/plan-tracker-2.15.0.tgz"
openclaw plugins install ./plan-tracker-2.15.0.tgz
```

### 从 ClawHub 安装

```bash
openclaw plugins install clawhub:plan-tracker
```

<a id="quick-start"></a>

## 快速上手

### 初始化 Python 服务

插件提供技能和通知投递命令。两种插件安装方式共用独立的 Python 服务，由它提供计划工具、数据存储和提醒调度。需要 **Python 3.12 或更新版本**，以下命令适用于 Bash 或 Zsh。

从 GitHub Releases 下载对应版本的服务源码包，解压到长期保留的位置。配置脚本会准备依赖、注册 MCP 服务并启动提醒 daemon。下面以 v2.15.0 为例。

```bash
release_url=https://github.com/hinayoung23/plan-tracker/releases/download/v2.15.0
curl -fLO "$release_url/plan_tracker-2.15.0.tar.gz"
tar -xzf plan_tracker-2.15.0.tar.gz
cd plan_tracker-2.15.0
python3 -m venv .venv
bash scripts/setup.sh
source .venv/bin/activate

openclaw gateway restart
python -m plan_tracker.cli daemon status
```

其他 MCP 客户端可将该虚拟环境中的 Python 设为 stdio 命令，参数数组为 `["-m", "plan_tracker.server"]`。

### 在对话中使用

注册完成后，可以在 OpenClaw 对话中提出这些请求。

- 「帮我创建一个 8 周的 Rust 学习计划，每周投入 5 小时，拆成 4 个里程碑。」
- 「打卡。第一个里程碑完成了 40%，今天学了 2 小时。」
- 「查看计划进展和下一个到期的里程碑，告诉我现在是否落后。」

也可以用 `python -m plan_tracker.cli plan list` 查看计划列表。需要将提醒送到聊天渠道时，继续配置 [Webhook 推送](#notifications)。

<a id="notifications"></a>

## 通知与提醒

### Webhook 推送到 OpenClaw

macOS 可以用 `webhook-setup` 安装并启动本地接收器。先确保 OpenClaw 已配置可用的聊天渠道，再在本机创建 `delivery.json`。以下是 QQ 私聊示例，将 `<id>` 替换为你的接收目标。`agentId` 默认是 `main`，可按需指定其他 Agent。

```json
{
  "channel": "qqbot",
  "to": "qqbot:c2c:<id>",
  "agentId": "main"
}
```

```bash
chmod 600 delivery.json
python -m plan_tracker.cli webhook-setup --delivery-config ./delivery.json
openclaw plan-tracker-deliver --help
```

默认聊天路由保存在私有的 `notification-routes.json` 中。已有的 `webhook_delivery.json` 可作兼容输入。接收器默认监听 `127.0.0.1:9876`，只接受签名的空唤醒请求。待发通知由接收器从本地队列领取。其他平台可运行 `python -m plan_tracker.cli notification worker`。

使用 `notification route-set --route NAME --config PATH` 保存其他聊天路由。使用 `notification route-assign --plan PLAN NAME` 将已批准的路由分配给计划。一个计划可以分配多个路由。启用 Webhook 且有可用聊天路由时，MCP 默认作后备。用本地 CLI 设置 `--mirror-to-mcp true` 可以同时保留 MCP 通知。

### 队列与邮件

自定义投递程序可以通过 MCP 的 `notification_fetch` 和 `notification_ack` 消费队列。使用 CLI 时先拉取通知，实际发送成功后再用对应的 ID 确认。

```bash
python -m plan_tracker.cli notification fetch
python -m plan_tracker.cli notification ack NOTIFICATION_ID
```

`notification_fetch` 默认返回最多 100 条记录。结果含 `next_cursor` 时，MCP 可传回 `cursor`，CLI 可使用 `--cursor` 继续读取。`notification_claim` 与 `notification_settle` 支持独占领取。自动化应在实际投递成功后确认队列记录。

配置邮件时，在权限为 `0600` 的私有 JSON 文件中保存 `api_key_id`、`api_secret`、`recipient`，然后在本机运行以下命令。投递进程使用独立的私有凭据存储。旧计划中的邮件凭据会在 daemon 启动时迁移。

```bash
python -m plan_tracker.cli notification email-setup --plan rust-learning --config ./mail.json
```

macOS 可用 `webhook-setup` 管理邮件与聊天共用的投递进程。失败通知可用 `notification retry --id ID` 重新排队。通过本地 CLI 指定已批准的 `--route` 可为这条通知改投。邮件服务响应丢失时，诊断会显示 `email_delivery_unknown`，由本地操作员确认实际送达情况后决定是否重试。

### 提醒规则

| 提醒 | 默认行为 |
| --- | --- |
| 早晨进度提醒 | 本地时间 08:30，提示当前里程碑 |
| 晚间完成确认 | 本地时间 21:30 排队，首次收到投递确认后默认有 10 分钟回复时间 |
| 里程碑提醒 | 检查逾期、临近到期和进度停滞的里程碑，默认提前 3 天提示 |
| 每周回顾 | 默认周一 09:00 汇总计划进度 |

晚间确认支持「完成」「部分完成」「未完成」。可以按通知里的日期或确认编号回复，跨午夜的窗口仍对应原来的日期。超时后的手动补确认会修正原记录，并在次日提醒中归档展示。

默认在晚间提醒的计划投递时刻之后、确认窗口截止之前打卡，可自动确认当天的晚间提醒。可把 `--checkin-confirmation` 设为 `same_day` 让白天打卡也计入，或设为 `off` 关闭自动确认。用 `--paused-until YYYY-MM-DD` 暂停到指定日期（含当天）、用 `--resume` 恢复。用 `--quiet-start HH:MM --quiet-end HH:MM` 设置静默时段。晚间提醒投递确认后才开始计算超时。

服务恢复时，会将已超时的历史记录合并补检，并汇总停机或休眠期间错过的日常提醒。可用 `--missed-summary-enabled false` 关闭错过提醒汇总。

配置其他时间时，将下例中的 `rust-learning` 换成你的计划标识。

```bash
python -m plan_tracker.cli reminder configure --plan rust-learning \
  --daily-checkin-time 08:30 --daily-review-time 21:30 \
  --confirmation-timeout-minutes 10
```

<a id="architecture"></a>

## 运行架构

| 组件 | 职责 |
| --- | --- |
| MCP 服务 | 提供计划、里程碑、打卡、分析和提醒配置工具 |
| 提醒 daemon | 独占排程，将提醒判定和待投递记录在同一个事务提交 |
| 投递进程 | 从 SQLite 领取各自路由的任务，在兼容的本地 OpenClaw 环境中复用 Gateway 连接，按记录独立确认或重试 |
| 本地数据 | 计划和打卡保存在 JSON，每日状态按计划存入私有的 `runtime.sqlite3`，通知队列也使用该数据库 |

在 macOS 上，daemon 由 `com.plan-tracker.daemon` LaunchAgent 托管。其他平台可以手动启动 daemon，MCP 服务运行时也会检查并尝试拉起它。使用 `python -m plan_tracker.cli daemon --help` 查看启动、停止和状态命令。

按上述步骤配置时，默认使用解压目录中的 `data/`。可用 `PLAN_TRACKER_DATA_DIR` 指定其他目录，MCP 服务、daemon、接收器和 CLI 应使用同一路径。排查提醒生成和实际投递时，分别查看该目录的 `daemon.log` 和 `webhook-stderr.log`。

升级时，将 `PLAN_TRACKER_DATA_DIR` 指向现有数据目录，再用新版的 `scripts/setup.sh` 和 `webhook-setup` 配置服务。请让旧的 daemon 和投递进程退出后，再让新版本接管同一个目录。迁移会保留旧 JSON 快照，来源未绑定的旧待发通知导入 MCP 队列供检查。

用 `python -m plan_tracker.cli diagnose` 查看配置中的插件路径和版本、投递进程上报的插件入口、最近心跳、下次提醒、最老待发记录和最近失败原因。OpenClaw 从临时目录加载插件时，运行入口会显示该目录中的实际文件。

<a id="reference"></a>

## 工具与开发

| 用途 | MCP 工具 |
| --- | --- |
| 管理计划和查看进度 | `plan_create`、`plan_get`、`plan_list`、`plan_update`、`plan_delete`、`plan_analysis` |
| 安排里程碑 | `milestone_add`、`milestone_update`、`milestone_current`、`milestone_upcoming` |
| 记录和修正打卡 | `checkin_add`、`checkin_history`、`checkin_update`、`checkin_undo` |
| 查看或确认当天完成情况 | `daily_status`、`daily_confirm` |
| 设置提醒 | `reminder_configure`、`reminder_toggle`、`reminder_check_now` |
| 消费 MCP 通知 | `notification_claim`、`notification_settle`、`notification_fetch`、`notification_ack` |

同一次打卡重试时请复用 `request_id`。通过打卡历史查找记录 ID 后再修订或撤销。计划分析和周报提供近 7 天投入工时，以及按各里程碑预估工时加权的进度。

计划包含目标、截止日期和周投入目标。里程碑记录状态、进度和预估工时，打卡记录进度、投入、笔记、阻碍和心情。完整字段和对话流程见 [Plan Tracker 技能文档](skill/SKILL.md)。

### 本地构建

```bash
git clone https://github.com/hinayoung23/plan-tracker.git
cd plan-tracker
python3 scripts/build_openclaw_runtime.py
```

构建命令会将 JS 入口、技能、清单、文档和许可证输出到 `dist/openclaw-runtime/<内容哈希>/`。

在 macOS 上，准备好 Python 服务环境并安装 Node.js 后，可运行 `./check.sh` 完成发布前检查。问题和建议可提交到 [GitHub Issues](https://github.com/hinayoung23/plan-tracker/issues)。

## 许可证

[MIT](LICENSE)
