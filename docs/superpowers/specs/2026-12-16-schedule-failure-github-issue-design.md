# Schedule 失败时创建 GitHub Issue：设计

## 目的

Scheduled task 失败时，用户目前只能打开 Scheduled Tasks 页面才能发现。这个改动让每次 schedule 失败都在指定的 GitHub 仓库里新建一个 Issue，用户借 GitHub 的通知知道出错了。

Issue 只用于提醒，不用于追踪处理：每次失败都新建一个，并保持打开状态。只有 schedule 会触发，MCP 和页面发起的任务不受影响。

## 现状

schedule 的失败分三类，目前都只写入状态记录，不发任何通知：

| 失败类型 | 位置 | 记录的状态 |
|---|---|---|
| 启动失败（入队被拒、preset 已删除） | `run_scheduled_task`（`task_scheduler_service.py`） | `error: ...` |
| 错过触发、job 抛出异常 | `_handle_scheduler_event`（同文件） | `missed`、`error: ...` |
| 任务已启动但执行失败 | `_execute_task_item`（`task_queue_service.py`） | schedule 状态和 run history 记为 `failed` |

## 目标与非目标

目标：

- 每一次 schedule 失败都对应一个新建的、保持打开的 Issue。
- 未配置令牌或仓库时完全不启用，行为与现在一致。
- 创建 Issue 出错不影响 schedule 和任务队列。

非目标：

- 邮件通知，以及其他任务来源的通知。
- Issue 的去重、自动关闭或定期清理。
- 创建失败后的重试。
- 在设置页面里配置，本期只用环境变量。

## 方案选择

| 方案 | 结论 | 原因 |
|---|---|---|
| 在本机执行 `gh issue create` | 不采用 | 运行 ARTEMIS 的机器必须安装并登录 `gh`，服务器和容器里不一定具备 |
| 通过现有的脚本通道执行命令 | 不采用 | 失败原因会被直接拼进 shell 命令，含特殊字符时容易出错，也不安全 |
| 直接调用 GitHub 的 Issue 接口 | **采用** | 不依赖本机环境，令牌可以限定为只能操作一个仓库的 Issue，与现有 Webhook 通知器的做法一致 |

ARTEMIS 自己的代码仓库是公开的，并且关闭了 Issue 功能，所以目标仓库必须由用户另外指定。建议使用一个私有的专用仓库。

## 设计

### 配置

| 环境变量 | 说明 |
|---|---|
| `ARTEMIS_GITHUB_TOKEN` | GitHub 令牌，需要目标仓库的 Issue 读写权限 |
| `ARTEMIS_GITHUB_ISSUE_REPO` | 目标仓库，格式为 `owner/repo`，例如 `zhangyaoyi/artemis-alerts`（已创建的私有仓库） |
| `ARTEMIS_GITHUB_ISSUE_LABEL` | 可选，Issue 的标签，默认 `schedule-failure` |

两项必填都设置时才启用。

### 新增模块

新增 `apps/admin_console/services/schedule_alert_service.py`，提供一个函数：接收 schedule 名称、失败阶段、失败原因和任务编号，创建 Issue。

- **调用方式**：函数本身是同步的。在异步代码里通过 `asyncio.to_thread` 调用；在调度器的事件监听器里放到后台线程执行，避免等待 GitHub 响应时阻塞调度器和任务队列。
- **出错处理**：只捕获网络请求和响应解析相关的异常，记录一条警告日志，不再向上抛出。日志里不输出令牌。
- **超时**：请求 GitHub 的超时设为 10 秒。

### 接入点

三处失败点在写入状态记录之后调用上述函数：

1. `run_scheduled_task` 的两个失败分支：preset 已删除，入队被拒。
2. `_handle_scheduler_event` 的错过触发和 job 异常。
3. `_execute_task_item` 中任务结束且状态为 `failed`，并且任务带有 `schedule_id`。用户手动停止的任务状态为 `cancelled`，不创建 Issue。

入队被拒只会走第 1 处，因为此时函数正常返回，不会触发第 2 处的 job 异常。

一次性（`once`）schedule 在入队后其状态记录会被删除，执行失败时无法再查到名称。因此入队时要把 preset 的名称随 `schedule_id` 一起记入任务项。

### Issue 的内容

标题：`Schedule failed: <schedule 名称> — <失败时间>`

正文包含：

- schedule 名称
- 失败时间
- 失败阶段：启动失败、错过触发、执行失败
- 任务目标
- 失败原因
- 对应的任务编号

失败原因的来源：

| 失败阶段 | 原因来源 |
|---|---|
| 启动失败、错过触发、job 异常 | 与写入状态记录的原因相同，但不截断到 200 个字符 |
| 执行失败 | 该任务 `status.json` 中的 `error` 字段；没有时写“任务执行失败” |

任务目标和失败原因按原文写入，放在代码块里，长度上限为 4000 个字符。

### 标签

GitHub 在标签不存在时会拒绝创建 Issue。所以创建 Issue 前先确认标签存在，不存在就创建；如果标签处理出错，仍然创建 Issue，只是不带标签。

### 隐私

任务目标和失败原因会发送到 GitHub。它们描述的是用户在手机上的操作，所以目标仓库应当是私有的。这一点写进 `.env.example` 的注释。

## 测试

- 三处失败点各自创建一个 Issue，内容和阶段正确。
- schedule 成功完成、被用户手动停止时不创建 Issue。
- 未配置时不发起任何请求。
- GitHub 返回错误或网络超时时只记录日志，不影响原有流程。
- 标签不存在时先创建标签；标签创建失败时 Issue 仍然创建。

## 涉及的文件

- 新增 `apps/admin_console/services/schedule_alert_service.py`
- 修改 `apps/admin_console/services/task_scheduler_service.py`
- 修改 `apps/admin_console/services/task_queue_service.py`
- 修改 `.env.example`
- 新增测试，并在现有的 `test_task_scheduler_service.py` 和 `test_task_queue_service.py` 中补充用例

## 实现后根据审查补充的约定

- **查不到 schedule 名称时**：Issue 正文额外列出该 schedule 的编号，方便查找。
- **schedule 名称的记录时点**：创建、修改 schedule 时以及调度器启动时，会把 schedule 对应的 preset 名称和任务目标记在内存里。这样一次性 schedule 执行失败后即使 job 已被移除，Issue 仍然能写出名称和任务目标。
- **与手动任务重复时**：如果一秒内已有相同任务目标的手动任务在排队，schedule 发起的这次运行会单独排队，不再合并。否则这次运行失败时无法归属到 schedule，也就不会创建 Issue。
- **未配置时的行为**：未配置令牌和仓库时，不会查询 schedule 信息，也不会读取任务的失败记录。
- **代码块的围栏**：围栏长度会比内容中最长的反引号串多一个，避免内容提前结束代码块。
