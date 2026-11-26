# 定时任务失败状态如实化（方案 A）实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 定时任务在入队被拒、回调异常、漏触发、worker 终态四种场景下，`schedule_run_status.last_status` 都如实记录，失败不再静默或误标为 `queued`。

**Architecture:** 三处修改、零 schema 变更：(1) `enqueue_tasks` 透传 `schedule_id` 到内存 queue item；(2) `task_scheduler_service` 注册 APScheduler 事件监听器，漏触发/回调异常写状态行；(3) `_execute_task_item` 的两处终态持久化点后回写调度状态（仅当状态行仍存在，避免复活已被清理的 once 任务行）。

**Tech Stack:** Python 3.12 + uv、APScheduler 3.x（AsyncIOScheduler + SQLAlchemyJobStore）、pytest（`tests/unit/admin_console`）。

**Spec:** `docs/superpowers/specs/2026-11-26-schedule-failure-status-design.md`

## Global Constraints

- 绝对导入（ruff `TID` 禁相对导入），行宽 ≤ 100。
- 质量基线：**不新增任何 broad `except Exception`**（`scripts/quality_ratchet.py` 按计数卡基线；静默 broad handler 必须为 0）。本计划通过"不捕获 + 依赖 `EVENT_JOB_ERROR` 监听器"实现异常留痕，这正是对 spec 第 1 节"包 try/except"的唯一有意偏离——结果相同（异常 → error 状态行），但绕开了基线问题。见 Task 3。
- 测试命令统一 `uv run pytest ...`；`--strict-markers`，异步测试沿用所在文件既有的 `@pytest.mark.asyncio` 约定。
- 状态词表：`queued` / `completed` / `failed` / `cancelled` / `missed` / `error: <原因>`。沿用 queue 服务终态词表，不新造词。

## Review Focus

1. 入队返回重复提交响应（`status: "queued"`、`enqueued_count: 0`）不得误判为错误 → Task 3 测试 `test_run_scheduled_task_treats_duplicate_response_as_queued`。
2. 异常文本含换行/超长时须压成单行且 ≤ 200 字符（防止破坏状态行序列化）→ Task 2 测试 `test_handle_scheduler_event_flattens_and_truncates`。
3. once 任务入队被拒时，错误状态行必须留存（不得被 once 清理逻辑删除）→ Task 3 测试 `test_run_scheduled_task_rejected_once_keeps_error_row`。
4. worker 终态回写不得复活已删除的 once 任务状态行 → Task 4 测试 `test_update_linked_schedule_status_skips_missing_row`。
5. worker 以非零退出码结束时调度状态须变为 `failed`（而非停在 `queued`）→ Task 4 测试 `test_worker_failure_writeback_to_schedule`。
6.（附加健壮性）监听器收到未知事件码/缺失 `exception` 属性时须静默忽略，不得抛错 → Task 2 测试 `test_handle_scheduler_event_ignores_other_event_codes`。

---

### Task 1: `enqueue_tasks` 透传 `schedule_id`

**Files:**
- Modify: `apps/admin_console/services/task_queue_service.py:992-1041`（`_create_queue_item` 与 `enqueue_tasks` 签名）与 `:1091-1108`（item 构造调用处）
- Test: `tests/unit/admin_console/test_task_queue_service.py`（参照 `test_enqueue_tasks_unified_ingress`，约 `:743`）

**Interfaces:**
- Produces: `TaskQueueService.enqueue_tasks(..., schedule_id: str | None = None)`（新可选参数，加在 `explorer_mode` 之后）；queue item dict 新增键 `"schedule_id"`（值透传，可为 `None`）。后续 Task 3 以 `schedule_id=schedule_id` 关键字调用；Task 4 以 `task_item.get("schedule_id")` 消费。

- [ ] **Step 1: 写失败测试**

```python
@pytest.mark.asyncio
async def test_enqueue_tasks_propagates_schedule_id():
    with (
        patch.object(TaskQueueService, "ensure_worker_running"),
        patch(
            "apps.admin_console.services.task_queue_service.DeviceExecutionLock.reserve",
            return_value="mock-ticket-sched",
        ),
    ):
        res = await task_queue_service.enqueue_tasks(["Scheduled goal"], schedule_id="sched_abc123")
    assert res["tasks"][0]["schedule_id"] == "sched_abc123"
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/unit/admin_console/test_task_queue_service.py::test_enqueue_tasks_propagates_schedule_id -v`
Expected: FAIL — `enqueue_tasks() got an unexpected keyword argument 'schedule_id'`

- [ ] **Step 3: 实现签名与透传**

`_create_queue_item` 增加 `schedule_id: str | None = None` 形参；item dict 中 `"ingress"` 键旁加 `"schedule_id": schedule_id`。`enqueue_tasks` 增加 `schedule_id: str | None = None` 形参并传入每个 `_create_queue_item(...)` 调用。无其他逻辑变化。

- [ ] **Step 4: 运行确认通过**

Run: `uv run pytest tests/unit/admin_console/test_task_queue_service.py -v`
Expected: 全部 PASS（既有测试不受影响——参数默认 `None`）

- [ ] **Step 5: Commit**

```bash
git add apps/admin_console/services/task_queue_service.py tests/unit/admin_console/test_task_queue_service.py
git commit -m "feat: propagate schedule_id through enqueue_tasks into queue items"
```

---

### Task 2: 调度器事件监听器（missed / error 留痕）

**Files:**
- Modify: `apps/admin_console/services/task_scheduler_service.py`（新增模块级 `_handle_scheduler_event`、`_format_schedule_error`；`start()` 注册监听）
- Test: `tests/unit/admin_console/test_task_scheduler_service.py`

**Interfaces:**
- Produces: 模块级函数 `_handle_scheduler_event(event: Any) -> None`（按 `event.code` 分派：`EVENT_JOB_MISSED` → 写 `"missed"`；`EVENT_JOB_ERROR` → 写 `_format_schedule_error(event.exception)`；其余忽略）；`_format_schedule_error(exc: Any) -> str`（返回 `"error: " + " ".join(str(exc).split())[:200]`）。两者都通过模块全局 `schedule_status_repository` / `datetime.now().isoformat()` 写入，供测试 monkeypatch。`start()` 内 `self.scheduler.add_listener(_handle_scheduler_event, EVENT_JOB_MISSED | EVENT_JOB_ERROR)`。

- [ ] **Step 1: 写失败测试**（追加到 `test_task_scheduler_service.py`，直接向模块函数分派合成事件，不走真实定时器）

```python
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MISSED


def test_handle_scheduler_event_records_missed(env):
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_MISSED, job_id="sched_missed_1")
    )
    status = env.status_repo.get("sched_missed_1")
    assert status is not None and status["last_status"] == "missed"


def test_handle_scheduler_event_records_error(env):
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_ERROR, job_id="sched_err_1", exception=ValueError("boom"))
    )
    assert env.status_repo.get("sched_err_1")["last_status"] == "error: boom"


def test_handle_scheduler_event_flattens_and_truncates(env):
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(
            code=EVENT_JOB_ERROR,
            job_id="sched_err_2",
            exception=RuntimeError("line1\nline2\n" + "x" * 300),
        )
    )
    stored = env.status_repo.get("sched_err_2")["last_status"]
    assert "\n" not in stored
    assert len(stored) <= 207  # "error: " + 200


def test_handle_scheduler_event_ignores_other_event_codes(env):
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_EXECUTED, job_id="sched_ok_1", exception=None)
    )
    assert env.status_repo.get("sched_ok_1") is None
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/unit/admin_console/test_task_scheduler_service.py -k handle_scheduler_event -v`
Expected: FAIL — `AttributeError: module ... has no attribute '_handle_scheduler_event'`

- [ ] **Step 3: 实现监听器**

顶部 `from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MISSED`。实现 Interfaces 块定义的两个函数（`event.job_id` 缺失或非字符串时直接 return，防御性 `getattr`）。`start()` 在 `self.scheduler.start()` 前注册监听器。**不改** `run_scheduled_task`（Task 3 的事）。

- [ ] **Step 4: 运行确认通过**

Run: `uv run pytest tests/unit/admin_console/test_task_scheduler_service.py -v`
Expected: 全部 PASS

- [ ] **Step 5: Commit**

```bash
git add apps/admin_console/services/task_scheduler_service.py tests/unit/admin_console/test_task_scheduler_service.py
git commit -m "feat: record missed/error scheduler events into schedule run status"
```

---

### Task 3: `run_scheduled_task` 如实记录入队结果

**Files:**
- Modify: `apps/admin_console/services/task_scheduler_service.py:60-89`（`run_scheduled_task`）
- Test: `tests/unit/admin_console/test_task_scheduler_service.py`（同时更新 `_FakeTaskQueueService` 及 5 处既有断言）

**Interfaces:**
- Consumes: Task 1 的 `enqueue_tasks(..., schedule_id=...)`。
- Produces: `run_scheduled_task` 行为——成功（返回 dict `status` ∈ `{"queued","started"}`）→ 写 `"queued"` 并执行既有 once 清理；被拒 → 写 `_format_schedule_error(reason)`（`reason = response.get("error") or response.get("status")`）且**跳过** once 清理；**异常不捕获**（透传给 APScheduler → Task 2 监听器写 error 行）。

- [ ] **Step 1: 写失败测试**（新增 3 个测试 + 1 个真实事件环回测试）

```python
# _FakeTaskQueueService.enqueue_tasks 改为完整记录调用:
#   self.calls.append({"goals": goals, "profile": profile, **kwargs})
# 并将现有 5 处 calls 断言（test_run_scheduled_task_enqueues_and_records_status、
# test_job_fires_via_real_scheduler_loop、
# test_run_scheduled_task_cleans_up_status_for_a_removed_once_job、
# test_run_scheduled_task_handles_deleted_preset 等）补上
# "schedule_id": <对应 created id> 键。


@pytest.mark.asyncio
async def test_run_scheduled_task_passes_schedule_id(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    await scheduler_module.run_scheduled_task("preset-1", created["id"])
    assert env.queue.calls[0]["schedule_id"] == created["id"]


# 前置:给 _FakeTaskQueueService 加 self.next_response = None 属性,
# enqueue_tasks 记录调用后,若 next_response 非 None 则返回它(否则返回
# 默认 {"status": "queued"})。


@pytest.mark.asyncio
async def test_run_scheduled_task_records_rejected_enqueue(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    env.queue.next_response = {"status": "rejected", "error": "device not attached"}
    await scheduler_module.run_scheduled_task("preset-1", created["id"])
    status = env.status_repo.get(created["id"])
    assert status["last_status"].startswith("error:")
    assert "device not attached" in status["last_status"]


@pytest.mark.asyncio
async def test_run_scheduled_task_treats_duplicate_response_as_queued(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    env.queue.next_response = {
        "status": "queued",
        "enqueued_count": 0,
        "tasks": [],
        "total_queued": 1,
    }
    await scheduler_module.run_scheduled_task("preset-1", created["id"])
    assert env.status_repo.get(created["id"])["last_status"] == "queued"


@pytest.mark.asyncio
async def test_run_scheduled_task_rejected_once_keeps_error_row(env):
    run_at = (datetime.now() + timedelta(days=1)).isoformat()
    created = env.service.create_schedule("preset-1", "once", run_at=run_at)
    env.service.scheduler.remove_job(created["id"])  # 模拟 once 已触发被自动移除
    env.queue.next_response = {"status": "rejected", "error": "device not attached"}
    await scheduler_module.run_scheduled_task("preset-1", created["id"])
    status = env.status_repo.get(created["id"])
    assert status is not None and status["last_status"].startswith("error:")


@pytest.mark.asyncio
async def test_job_error_event_writes_status_via_real_scheduler_loop(tmp_path, monkeypatch):
    """enqueue 抛异常 → APScheduler 发 EVENT_JOB_ERROR → 监听器写 error 行。

    结构照抄 test_job_fires_via_real_scheduler_loop(自包含、无 env fixture),
    但 fake queue 的 enqueue_tasks raise ValueError("device pool offline"),
    轮询对象改为 status_repo.get(...) 出现 error 行。"""
    # ... fixture 搭建同现有真实环回测试;断言:
    #   row = status_repo.get(created["id"])  # 轮询至非 None
    #   assert row["last_status"] == "error: device pool offline"
    #   assert svc.get_schedule(created["id"]) is None  # once job 已被移除
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/unit/admin_console/test_task_scheduler_service.py -v`
Expected: 新增测试 FAIL（`last_status == "queued"` 而非 `error: ...` / `schedule_id` 未传）

- [ ] **Step 3: 重写 `run_scheduled_task` 主体**

按 Interfaces 块的三分支结构重写（preset-deleted 分支保持不变）：被拒分支 `return` 前写 error 行；成功分支维持现有"写 queued → once 清理"。无 try/except（质量基线约束，异常路径由 Task 2 监听器覆盖——这是对 spec 第 1 节"包 try/except"的有意偏离，结果等价）。

- [ ] **Step 4: 运行确认通过**

Run: `uv run pytest tests/unit/admin_console/test_task_scheduler_service.py -v`
Expected: 全部 PASS（含更新后的 5 处既有断言）

- [ ] **Step 5: Commit**

```bash
git add apps/admin_console/services/task_scheduler_service.py tests/unit/admin_console/test_task_scheduler_service.py
git commit -m "feat: record truthful enqueue outcome in run_scheduled_task"
```

---

### Task 4: worker 终态回写调度状态

**Files:**
- Modify: `apps/admin_console/services/task_queue_service.py`（顶部 import `schedule_status_repository`、`import sqlite3`；`_execute_task_item` 两处终态点 `:875-879` 与 `:891-894`；新增 classmethod `_update_linked_schedule_status`）
- Test: `tests/unit/admin_console/test_task_queue_service.py`（参照 `test_queue_worker_execution_lifecycle`，约 `:216`）

**Interfaces:**
- Consumes: Task 1 的 queue item 键 `"schedule_id"`。
- Produces: `TaskQueueService._update_linked_schedule_status(task_item: dict[str, Any], new_status: str) -> None`——仅当 `task_item.get("schedule_id")` 非空**且** `schedule_status_repository.get(schedule_id)` 非 `None`（once 任务的状态行已被回调清理，不得复活）时执行 `set(schedule_id, datetime.now().isoformat(), new_status)`；内部 `try/except (OSError, sqlite3.Error)` 记 warning 日志（best-effort，不得让 worker 终态流程抛错）。在 `_execute_task_item` 的两个 `_persist_terminal_session_status` 调用后各加一行调用，传入 `task_item` 与返回的 `new_status`。

- [ ] **Step 1: 写失败测试**

```python
def test_update_linked_schedule_status_writes_when_row_exists():
    fake_repo = MagicMock()
    fake_repo.get.return_value = {"job_id": "sched_1", "last_status": "queued"}
    with patch.object(queue_module, "schedule_status_repository", fake_repo):
        TaskQueueService._update_linked_schedule_status({"schedule_id": "sched_1"}, "completed")
    fake_repo.set.assert_called_once()
    args = fake_repo.set.call_args[0]
    assert args[0] == "sched_1" and args[2] == "completed"


def test_update_linked_schedule_status_skips_missing_row():
    fake_repo = MagicMock()
    fake_repo.get.return_value = None
    with patch.object(queue_module, "schedule_status_repository", fake_repo):
        TaskQueueService._update_linked_schedule_status({"schedule_id": "sched_gone"}, "failed")
    fake_repo.set.assert_not_called()


def test_update_linked_schedule_status_ignores_unscheduled_items():
    fake_repo = MagicMock()
    with patch.object(queue_module, "schedule_status_repository", fake_repo):
        TaskQueueService._update_linked_schedule_status({"session_id": "s1"}, "completed")
    fake_repo.get.assert_not_called()


def test_update_linked_schedule_status_survives_repo_error():
    fake_repo = MagicMock()
    fake_repo.get.side_effect = sqlite3.OperationalError("db locked")
    with patch.object(queue_module, "schedule_status_repository", fake_repo):
        TaskQueueService._update_linked_schedule_status(
            {"schedule_id": "sched_1"}, "failed"
        )  # 不抛


@pytest.mark.asyncio
async def test_worker_failure_writeback_to_schedule():
    """照抄 test_queue_worker_execution_lifecycle 的 fake_subprocess_exec 模式,
    但 proc.wait 返回 1 / proc.returncode = 1(失败终态),monkeypatch
    queue_module.schedule_status_repository 为 fake(get 返回既有行),
    enqueue_tasks(..., schedule_id="sched_lifecycle") 后轮询 fake.set 被以
    ("sched_lifecycle", <时间>, "failed") 调用。"""
```

（`queue_module` 为测试文件里 task_queue_service 模块的引用名——按现有 import 风格补 `from apps.admin_console.services import task_queue_service as queue_module`。）

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/unit/admin_console/test_task_queue_service.py -k schedule_status -v`
Expected: FAIL — `AttributeError: type object 'TaskQueueService' has no attribute '_update_linked_schedule_status'`

- [ ] **Step 3: 实现 helper 与两处调用点**

按 Interfaces 块实现。`_execute_task_item` 第一处（`new_status = await cls._persist_terminal_session_status(...)` 之后、`_recover_or_fail_recording` 之前）与第二处（except 分支内 `_persist_terminal_session_status` 成功后）各插入 `cls._update_linked_schedule_status(task_item, new_status)`——第二处注意它在内层 `try` 里，repo 故障已被 helper 内部消化，不影响外层 `(OSError, RuntimeError, ValueError)` 兜底。

- [ ] **Step 4: 运行确认通过（含全套守门）**

Run: `uv run pytest tests/unit/admin_console/test_task_queue_service.py tests/unit/admin_console/test_task_scheduler_service.py -v`
Expected: 全部 PASS

- [ ] **Step 5: 全量守门 + Commit**

Run: `make test && make lint`
Expected: PASS（质量基线无新增 broad except）

```bash
git add apps/admin_console/services/task_queue_service.py tests/unit/admin_console/test_task_queue_service.py
git commit -m "feat: write worker terminal status back to linked schedules"
```

---

## 已接受的边界（不在本计划内）

- once 任务触发后（无论成败）从调度列表消失是现有产品语义；其执行结果在 tasks/sessions 视图可见，方案 A 不改变这一点。
- `stop_tasks` 对"排队中未启动"任务的取消路径（预约取消，不走 `_execute_task_item`）不回写调度状态，`last_status` 停留在 `queued`——运行中任务的取消经 `manual_stop` → `_persist_terminal_session_status` 正常覆盖。
- 入队层异常不重试（方案 B 范畴）。
