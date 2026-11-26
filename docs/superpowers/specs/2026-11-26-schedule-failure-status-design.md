# 定时任务失败状态如实化（方案 A）设计文档

日期：2026-11-26
状态：已批准（用户选定方案 A）

## 意图与动因

定时任务到点触发后如果失败，现在是静默且误导的：

- 设备离线等导致入队/执行失败，`last_status` 仍显示 `queued`
- 进程宕机错过触发点（>5 分钟 misfire），`once` 任务消失且不留任何记录
- worker 子进程执行失败，调度状态永远停留在 `queued`

目标：**`last_status` 在所有失败场景下说真话**，失败让人看见、人来决定下一步。不自动重试。

## 目标

1. 入队被拒/异常 → 写真实 `error: <原因>`
2. 漏触发（misfire）与回调异常（EVENT_JOB_ERROR）→ 写 `missed` / `error`
3. worker 终态（completed/failed/cancelled）→ 回写调度状态
4. 全部复用现有 `last_status` 展示链路，无 UI 改动

## 非目标

- 失败自动重试/宕机补跑（方案 B，待后续产品决策）
- 运行历史表与通知（方案 C，独立项目）
- 修改 `misfire_grace_time` / `coalesce` 等触发语义

## 方案选择

- **A（选定）**：原地修正状态真实性。bug 级问题，改动面最小。
- **B 否决（暂缓）**：加自动重试/补跑。"到点跑一次"的产品语义下，静默重跑有风险，需产品决策。
- **C 否决（暂缓）**：运行历史横跨后端三层加前端，规模是独立项目。

## 设计

### 1. 入队结果如实记录（`run_scheduled_task`）

`task_scheduler_service.py` 的回调对 `enqueue_tasks` 包 try/except；检查返回 dict 的
`status`/`enqueued_count`——`rejected` 或异常时写 `error: <原因>`，成功仍写 `queued`。
（注意：调度路径不带 `device_serial`，`rejected` 分支目前实际打不到，属于防御性处理；
设备问题在 worker 层才暴露，由第 3 条覆盖。）

### 2. 漏触发/回调异常留痕（`TaskSchedulerService.start`）

`scheduler.add_listener` 监听 `EVENT_JOB_MISSED` → 写 `missed`；`EVENT_JOB_ERROR` → 写
`error: <异常摘要>`。监听器在 `start()` 注册（scheduler 惰性构建处），须为模块级或
静态可 pickle 的回调——沿用 `run_scheduled_task` 同样的约束意识。

### 3. worker 终态回写（`task_queue_service.py`）

- `enqueue_tasks` 增加 `schedule_id: str | None = None` 参数，存入 queue item dict
  （内存字段，与 `ingress` 同级；schema 零变更）
- `_persist_terminal_session_status` 解析出 `new_status` 后，若所属 item 带
  `schedule_id`，则 `schedule_status_repository.set(schedule_id, now, new_status)`
  （`completed` / `failed` / `cancelled` 直接沿用现有终态词表）

### 4. 状态词表统一

`last_status` 取值扩充为：`queued` / `succeeded|completed` / `failed` / `cancelled` /
`missed` / `error: <原因>`。沿用 `completed`（与 queue 服务词表一致），不新造词。

## 留给实施者的决定

- 监听器回调的具体形态（模块级函数 vs scheduler 实例方法绑定的边界）
- `run_scheduled_task` 中异常摘要的截断长度与清洗（进 SQLite TEXT 列）
- 单测覆盖点：tests/unit/admin_console 现有调度器测试如何注入 misfire/error 事件

## 已接受的边界（终审后补充,2026-11-26）

- **missed/被拒/异常的 once 任务:状态行写入了,但没有任何界面可读。**
  once 任务错过触发点或入队失败后,其 job 已从调度器移除,而
  `schedule_run_status` 的唯一读取方是 `_serialize_job`（要求 job 仍在
  jobstore 中）;此时任务又从未入队,连 tasks/sessions 视图也没有记录。
  状态行留在 DB 里可查询,但仅失败场景产生、增长缓慢。**将其表面化
  （如调度列表展示已终止的 once 记录）超出本方案"无 UI 改动"边界,
  归入方案 C 的运行历史范畴,待产品决策。**
- 同一 cron 调度的重叠运行（任务耗时 > 触发周期）终态回写为
  last-writer-wins,单行 `last_status` 模型的固有语义。
- 入队防抖去重路径（1 秒内同 goal 重复提交）返回的是既有 queue item,
  不会带上新提交的 `schedule_id`;该次触发的终态不回写,`last_status`
  停留在 `queued` 至下次触发。触发面窄（同 goal、同端点、1 秒窗口）。
- 空消息异常（`str(exc)` 为空）产生 `error: ` 前缀但无原因内容。
