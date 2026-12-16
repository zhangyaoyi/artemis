# Schedule 失败时创建 GitHub Issue：实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 每次 schedule 失败（启动失败、错过触发、执行失败）时，在配置的 GitHub 仓库里新建一个保持打开的 Issue。

**Architecture:** 新增一个只服务于 schedule 的模块 `schedule_alert_service`，用 `httpx` 调用 GitHub 的 Issue 接口。调度器和任务队列在现有的三处失败点调用它；它把请求放到后台线程执行，不阻塞事件循环。未配置时不做任何事。

**Tech Stack:** Python 3.12、`httpx`（已是项目依赖）、`pytest`、`httpx.MockTransport`。

**Spec:** `docs/superpowers/specs/2026-12-16-schedule-failure-github-issue-design.md`

## Global Constraints

- 只在 `apps/admin_console/services/` 下改动；相对导入被禁止，统一用 `admin_console.services.…` 导入，并按现有文件的写法加 `except ImportError` 回退到 `apps.admin_console.…`。
- 不得新增宽泛的 `except Exception` 或裸 `except`（`make lint` 的质量基线会检查）。只捕获 `httpx.HTTPError` 和 `ValueError`。
- 行宽 100。
- 配置项：`ARTEMIS_GITHUB_TOKEN`、`ARTEMIS_GITHUB_ISSUE_REPO`（`owner/repo`）、`ARTEMIS_GITHUB_ISSUE_LABEL`（默认 `schedule-failure`，设为空字符串表示不打标签）。前两项都设置且仓库格式正确时才启用。
- 请求 GitHub 的超时为 10 秒。
- 任务目标和失败原因各截断到 4000 个字符。
- Issue 标题：`Schedule failed: {schedule 名称} — {YYYY-MM-DD HH:MM:SS}`，时间为本机本地时间。
- 日志中不得出现令牌。
- 邮件、Issue 去重、自动关闭、重试和设置页面不在本次范围内。

## Review Focus

1. 失败原因或任务目标里含有 ``` 或长度超过 4000 个字符：Issue 正文仍然完整成篇 → Task 1 `test_report_truncates_long_text_and_keeps_body_intact`
2. 令牌对目标仓库没有权限（GitHub 返回 404）或触发调用次数限制（403、429）：只记一条警告，日志里没有令牌 → Task 1 `test_report_returns_false_when_github_rejects_issue`
3. 设置了令牌但仓库名格式不对：视为未启用，不发请求 → Task 1 `test_report_treats_malformed_repo_as_disabled`
4. 不是 schedule 发起的任务失败，或 schedule 任务成功完成、被用户手动停止：不创建 Issue → Task 3 `test_report_schedule_execution_failure_skips_other_outcomes`
5. 一次性 schedule 在任务执行期间被删除：执行失败时仍然创建 Issue，并使用入队时记下的名称 → Task 3 `test_report_schedule_execution_failure_does_not_depend_on_status_row`

---

### Task 1: 告警模块 `schedule_alert_service`

**Files:**
- Create: `apps/admin_console/services/schedule_alert_service.py`
- Create: `tests/unit/admin_console/test_schedule_alert_service.py`
- Modify: `.env.example`（末尾追加一小节）

**Interfaces:**
- Produces（后续任务通过模块引用使用，形如 `schedule_alert_service.submit_schedule_failure(...)`）：
  - `STAGE_LAUNCH = "launch"`、`STAGE_MISSED = "missed"`、`STAGE_EXECUTION = "execution"`
  - `is_enabled() -> bool`
  - `report_schedule_failure(*, schedule_name: str, stage: str, reason: str, goal: str | None = None, session_id: str | None = None) -> bool`。同步执行，成功创建返回 `True`，其余情况返回 `False`，任何情况下不抛出异常。
  - `submit_schedule_failure(*, schedule_name: str, stage: str, reason: str, goal: str | None = None, session_id: str | None = None) -> threading.Thread`。启动一个守护线程调用 `report_schedule_failure` 并立即返回该线程。
  - `_build_client() -> httpx.Client`。返回 `httpx.Client(timeout=10.0)`，测试会替换它。

- [ ] **Step 1: 写失败的测试**

新建 `tests/unit/admin_console/test_schedule_alert_service.py`。所有测试共用下面两个辅助函数：

```python
def _configure(monkeypatch, repo="octo/alerts", label=None):
    monkeypatch.setenv("ARTEMIS_GITHUB_TOKEN", "t0k3n")
    monkeypatch.setenv("ARTEMIS_GITHUB_ISSUE_REPO", repo)
    if label is not None:
        monkeypatch.setenv("ARTEMIS_GITHUB_ISSUE_LABEL", label)

def _install_transport(monkeypatch, handler):
    real_client = httpx.Client
    monkeypatch.setattr(
        alert_module,
        "_build_client",
        lambda: real_client(transport=httpx.MockTransport(handler)),
    )

def _failure(**overrides):
    kwargs = dict(schedule_name="Test Preset", stage=STAGE_EXECUTION,
                  reason="device offline", goal="打开设置", session_id="sess-1")
    kwargs.update(overrides)
    return kwargs
```

测试用例：

```python
def test_report_is_noop_when_unconfigured(monkeypatch):
    monkeypatch.delenv("ARTEMIS_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ARTEMIS_GITHUB_ISSUE_REPO", raising=False)
    def handler(request): raise AssertionError("no request expected")
    _install_transport(monkeypatch, handler)
    assert report_schedule_failure(**_failure()) is False

def test_report_creates_issue_with_expected_content(monkeypatch):
    _configure(monkeypatch)
    requests = []
    def handler(request):
        requests.append(request)
        if request.method == "GET":  # label lookup
            return httpx.Response(200, json={"name": "schedule-failure"})
        return httpx.Response(201, json={"number": 7})
    _install_transport(monkeypatch, handler)
    assert report_schedule_failure(**_failure()) is True
    assert [r.method for r in requests] == ["GET", "POST"]
    assert str(requests[0].url).endswith("/repos/octo/alerts/labels/schedule-failure")
    post = requests[1]
    assert str(post.url).endswith("/repos/octo/alerts/issues")
    assert post.headers["authorization"] == "Bearer t0k3n"
    issue = json.loads(post.content)
    assert re.fullmatch(r"Schedule failed: Test Preset — \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", issue["title"])
    assert issue["labels"] == ["schedule-failure"]
    body = issue["body"]
    assert "- Schedule：Test Preset" in body
    assert "- 失败阶段：执行失败" in body
    assert "- 任务编号：sess-1" in body
    assert "打开设置" in body and "device offline" in body

@pytest.mark.parametrize("stage, label", [(STAGE_LAUNCH, "启动失败"), (STAGE_MISSED, "错过触发"), (STAGE_EXECUTION, "执行失败")])
def test_report_renders_stage_label(monkeypatch, stage, label):
    # 安装与上一个测试相同的 handler（GET -> 200，POST -> 201）
    assert report_schedule_failure(**_failure(stage=stage)) is True
    body = json.loads(requests[1].content)["body"]
    assert f"- 失败阶段：{label}" in body

def test_report_creates_missing_label_before_issue(monkeypatch):
    # GET label -> 404；POST labels -> 201；POST issues -> 201
    assert report_schedule_failure(**_failure()) is True
    assert [r.method for r in requests] == ["GET", "POST", "POST"]
    assert json.loads(requests[1].content) == {"name": "schedule-failure", "color": "d73a4a", "description": "Scheduled task failed"}
    assert json.loads(requests[2].content)["labels"] == ["schedule-failure"]

def test_report_creates_issue_without_label_when_label_step_fails(monkeypatch):
    # GET label -> 500；POST labels -> 403；POST issues -> 201
    assert report_schedule_failure(**_failure()) is True
    assert "labels" not in json.loads(requests[2].content)

def test_report_omits_label_when_label_env_is_empty_string(monkeypatch):
    _configure(monkeypatch, label="")
    # 任何请求都记录
    assert report_schedule_failure(**_failure()) is True
    assert [r.method for r in requests] == ["POST"]
    assert "labels" not in json.loads(requests[0].content)

def test_report_omits_goal_when_unknown(monkeypatch):
    # GET -> 200，POST -> 201
    report_schedule_failure(**_failure(goal=None, session_id=None))
    assert "- 任务编号：无" in body
    assert "（未知）" in body

def test_report_truncates_long_text_and_keeps_body_intact(monkeypatch):
    _configure(monkeypatch)
    # GET -> 200，POST -> 201
    reason = "```" * 3000  # 9000 个字符，且含有代码围栏
    report_schedule_failure(**_failure(reason=reason))
    body = json.loads(requests[1].content)["body"]
    assert len(body) < 8500
    assert body.count("\n````\n") == 4  # 两个代码块，各有开、闭围栏

@pytest.mark.parametrize("status", [404, 403, 429, 500])
def test_report_returns_false_when_github_rejects_issue(monkeypatch, caplog):
    _configure(monkeypatch)
    # GET label -> 200；POST issues -> 该状态码，响应体 {"message": "Nope"}
    with caplog.at_level(logging.WARNING):
        assert report_schedule_failure(**_failure()) is False
    assert str(status) in caplog.text
    assert "Nope" in caplog.text
    assert "t0k3n" not in caplog.text

def test_report_survives_network_error(monkeypatch, caplog):
    _configure(monkeypatch)
    def handler(request): raise httpx.ConnectTimeout("slow")
    _install_transport(monkeypatch, handler)
    with caplog.at_level(logging.WARNING):
        assert report_schedule_failure(**_failure()) is False
    assert "slow" in caplog.text and "t0k3n" not in caplog.text

def test_report_treats_malformed_repo_as_disabled(monkeypatch, caplog):
    _configure(monkeypatch, repo="not-a-repo")
    def handler(request): raise AssertionError("no request expected")
    _install_transport(monkeypatch, handler)
    with caplog.at_level(logging.WARNING):
        assert report_schedule_failure(**_failure()) is False
    assert "ARTEMIS_GITHUB_ISSUE_REPO" in caplog.text
    assert is_enabled() is False

def test_submit_runs_report_on_background_thread(monkeypatch):
    seen = []
    monkeypatch.setattr(alert_module, "report_schedule_failure", lambda **kw: seen.append(kw))
    thread = submit_schedule_failure(**_failure())
    thread.join(timeout=2)
    assert thread.daemon is True
    assert seen == [_failure()]
```

- [ ] **Step 2: 运行测试，确认失败**

Run: `uv run pytest tests/unit/admin_console/test_schedule_alert_service.py -q`
Expected: 全部失败，报 `ImportError`（模块不存在）。

- [ ] **Step 3: 实现 `apps/admin_console/services/schedule_alert_service.py`**

- 文件头沿用仓库现有的 Apache 许可声明和英文模块文档字符串。
- 配置在每次调用时用 `os.getenv` 读取。仓库格式用正则 `^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$` 校验；令牌已设置但仓库格式不对时，记一条包含 `ARTEMIS_GITHUB_ISSUE_REPO` 的警告并视为未启用。
- 请求头：`Authorization: Bearer {token}`、`Accept: application/vnd.github+json`、`X-GitHub-Api-Version: 2022-11-28`。
- 标签：先 `GET /repos/{repo}/labels/{label}`。返回 404 时 `POST /repos/{repo}/labels`，请求体为 `{"name": label, "color": "d73a4a", "description": "Scheduled task failed"}`。标签这一步只要出现其他状态码或异常，就放弃标签，继续创建 Issue。
- 创建：`POST /repos/{repo}/issues`，返回 201 为成功。其他状态码记警告，内容包含状态码和响应体里的 `message` 字段（没有或解析失败时只记状态码）。
- 捕获 `httpx.HTTPError` 和 `ValueError`，记警告并返回 `False`。
- `submit_schedule_failure` 启动守护线程后立即返回；线程体内通过模块全局名调用 `report_schedule_failure`，这样测试可以替换它。
- Issue 正文固定为下面的结构（围栏用四个反引号，这样内容里的三个反引号不会截断代码块）：

```
- Schedule：{schedule_name}
- 失败时间：{YYYY-MM-DD HH:MM:SS}
- 失败阶段：{阶段名称}
- 任务编号：{session_id，没有时写「无」}

**任务目标**

````
{goal，没有时写「（未知）」}
````

**失败原因**

````
{reason}
````
```

阶段名称：`launch` → 启动失败，`missed` → 错过触发，`execution` → 执行失败。

- [ ] **Step 4: 运行测试，确认通过**

Run: `uv run pytest tests/unit/admin_console/test_schedule_alert_service.py -q`
Expected: 全部通过。

- [ ] **Step 5: 在 `.env.example` 末尾追加配置说明**

追加下面的内容（全部保持注释状态，不设默认值）：

```
# Scheduled Task Failure Alerts (GitHub Issues)
# Each failed scheduled task creates one open Issue in this repository.
# Task goals and failure reasons are sent to GitHub, so use a PRIVATE repository,
# e.g. one created for this purpose. Leave unset to disable.
# ARTEMIS_GITHUB_TOKEN=
# ARTEMIS_GITHUB_ISSUE_REPO=owner/repo
# ARTEMIS_GITHUB_ISSUE_LABEL=schedule-failure
```

- [ ] **Step 6: 运行 lint 并提交**

Run: `make lint`
Expected: 通过，宽泛异常计数没有超过基线。

```bash
git add apps/admin_console/services/schedule_alert_service.py tests/unit/admin_console/test_schedule_alert_service.py .env.example
git commit -m "feat: add GitHub Issue alert service for schedule failures"
```

---

### Task 2: 调度器接入启动失败、错过触发和 job 异常，并把 schedule 名称传给队列

**Files:**
- Modify: `apps/admin_console/services/task_scheduler_service.py:41-58`（导入）、`:73-91`（`_handle_scheduler_event`）、`:110-139`（`run_scheduled_task`）
- Modify: `apps/admin_console/services/task_queue_service.py:1033-1084`（`_create_queue_item`）、`:1086-1101` 和 `:1139-1157`（`enqueue_tasks`）
- Test: `tests/unit/admin_console/test_task_scheduler_service.py`、`tests/unit/admin_console/test_task_queue_service.py`

**Interfaces:**
- Consumes: Task 1 的 `schedule_alert_service.submit_schedule_failure`、`STAGE_LAUNCH`、`STAGE_MISSED`。
- Produces: `_report_scheduler_event_failure(job_id: str, stage: str, reason: str) -> None`；`task_scheduler_service` 模块里的名字 `schedule_alert_service`（测试通过替换它的 `submit_schedule_failure` 来观察调用）；`enqueue_tasks` 和 `_create_queue_item` 的新关键字参数 `schedule_preset_title: str | None = None`，以及队列项的同名字段。

- [ ] **Step 1: 写失败的测试**

在 `test_task_scheduler_service.py` 末尾追加。共用一个记录调用的辅助函数：

```python
@pytest.fixture
def alert_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(
        scheduler_module.schedule_alert_service,
        "submit_schedule_failure",
        lambda **kwargs: calls.append(kwargs),
    )
    return calls
```

```python
@pytest.mark.asyncio
async def test_run_scheduled_task_reports_deleted_preset_failure(env, alert_calls):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    env.preset_repo.delete("preset-1")
    await scheduler_module.run_scheduled_task("preset-1", created["id"])
    assert alert_calls == [dict(schedule_name="(preset deleted)", stage=STAGE_LAUNCH,
                                reason="preset deleted", goal=None, session_id=None)]

@pytest.mark.asyncio
async def test_run_scheduled_task_reports_rejected_enqueue_with_full_reason(env, alert_calls):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    long_reason = "device not attached " * 20  # 远超状态记录的 200 字符上限
    env.queue.next_response = {"status": "rejected", "error": long_reason}
    await scheduler_module.run_scheduled_task("preset-1", created["id"])
    assert alert_calls == [dict(schedule_name="Test Preset", stage=STAGE_LAUNCH,
                                reason=long_reason, goal="Do the thing", session_id=None)]

@pytest.mark.asyncio
async def test_run_scheduled_task_does_not_alert_when_queued(env, alert_calls):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    await scheduler_module.run_scheduled_task("preset-1", created["id"])
    assert alert_calls == []

def test_handle_scheduler_event_reports_missed(env, alert_calls):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_MISSED, job_id=created["id"]))
    assert alert_calls == [dict(schedule_name="Test Preset", stage=STAGE_MISSED,
                                reason="错过了触发时间（服务器可能当时未运行）", goal=None, session_id=None)]

def test_handle_scheduler_event_reports_error_with_untruncated_reason(env, alert_calls):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    message = "line1\nline2 " + "x" * 300
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_ERROR, job_id=created["id"], exception=RuntimeError(message)))
    call = alert_calls[0]
    assert call["schedule_name"] == "Test Preset" and call["stage"] == STAGE_LAUNCH
    assert "\n" not in call["reason"] and len(call["reason"]) == 312

def test_handle_scheduler_event_reports_unknown_job_name(env, alert_calls):
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_MISSED, job_id="no-such-job"))
    assert alert_calls[0]["schedule_name"] == "(未知 schedule)"

def test_handle_scheduler_event_does_not_alert_without_exception(env, alert_calls):
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_ERROR, job_id="sched_x", exception=None))
    assert alert_calls == []
```

另在 `test_task_queue_service.py` 末尾追加（patch 组装与 `test_enqueue_tasks_propagates_schedule_id`，第 771 行，相同）：

```python
@pytest.mark.asyncio
async def test_enqueue_tasks_propagates_schedule_preset_title():
    res = await task_queue_service.enqueue_tasks(
        ["Scheduled goal"], schedule_id="sched_abc123", schedule_preset_title="Daily check")
    assert res["tasks"][0]["schedule_preset_title"] == "Daily check"
```

`test_task_scheduler_service.py` 顶部从 `apps.admin_console.services.schedule_alert_service` 导入 `STAGE_LAUNCH`、`STAGE_MISSED`。

- [ ] **Step 2: 运行测试，确认失败**

Run: `uv run pytest tests/unit/admin_console/test_task_scheduler_service.py tests/unit/admin_console/test_task_queue_service.py -q`
Expected: 调度器测试在收集阶段报 `AttributeError`（`schedule_alert_service` 不存在）；`test_enqueue_tasks_propagates_schedule_preset_title` 报 `TypeError`（参数不存在）。

- [ ] **Step 3: 实现**

- 在 `task_queue_service.py` 的 `enqueue_tasks` 和 `_create_queue_item` 各加一个关键字参数 `schedule_preset_title: str | None = None`，并把它写入队列项的同名字段。
- 在 `task_scheduler_service.py` 的两段导入里各加上 `schedule_alert_service`。
- 新增顶层函数 `_report_scheduler_event_failure(job_id, stage, reason)`：用 `task_scheduler_service.scheduler.get_job(job_id).args[0]` 取得 preset 编号，再用 `task_preset_repository.get()` 取 `title`；任何一步取不到时名称用 `(未知 schedule)`。然后调用 `schedule_alert_service.submit_schedule_failure(...)`，`goal` 和 `session_id` 传 `None`。
- `_handle_scheduler_event`：在写入状态记录之后调用它。错过触发时阶段为 `STAGE_MISSED`，原因固定为「错过了触发时间（服务器可能当时未运行）」；job 异常时阶段为 `STAGE_LAUNCH`，原因为 `" ".join(str(exception).split())`，不截断。
- `run_scheduled_task`：在两个失败分支写入状态记录之后调用 `schedule_alert_service.submit_schedule_failure(...)`。preset 已删除时名称为 `(preset deleted)`、原因为 `preset deleted`、`goal=None`；入队被拒时名称为 `preset["title"]`、`goal=preset["goal"]`、原因为现有代码算出的 `reason`（不截断）。两处的 `session_id` 都传 `None`。
- 给 `enqueue_tasks` 的调用加上 `schedule_preset_title=preset["title"]`，这样即使 schedule 之后被删除，执行失败时仍然知道名称。

- [ ] **Step 4: 运行测试，确认通过**

Run: `uv run pytest tests/unit/admin_console/test_task_scheduler_service.py tests/unit/admin_console/test_task_queue_service.py -q`
Expected: 全部通过。

- [ ] **Step 5: 提交**

```bash
git add apps/admin_console/services/task_scheduler_service.py apps/admin_console/services/task_queue_service.py tests/unit/admin_console/test_task_scheduler_service.py tests/unit/admin_console/test_task_queue_service.py
git commit -m "feat: report schedule launch, missed and job failures to GitHub"
```

---

### Task 3: 任务队列接入执行失败

**Files:**
- Modify: `apps/admin_console/services/task_queue_service.py:28-58`（导入）、`:839-871` 之后（新增方法）、`:914-921`（调用点）
- Test: `tests/unit/admin_console/test_task_queue_service.py`

**Interfaces:**
- Consumes: Task 1 的 `schedule_alert_service.submit_schedule_failure`、`STAGE_EXECUTION`；Task 2 的队列项字段 `schedule_preset_title`。
- Produces: `TaskQueueService._report_schedule_execution_failure(cls, task_item: dict[str, Any], sess_id: Any, goal: str, new_status: str) -> None`。

- [ ] **Step 1: 写失败的测试**

在 `test_task_queue_service.py` 末尾追加。辅助函数：

```python
@pytest.fixture
def alert_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(
        queue_module.schedule_alert_service, "submit_schedule_failure", lambda **kw: calls.append(kw)
    )
    return calls
```

```python
def test_report_schedule_execution_failure_reads_trace_error(monkeypatch, alert_calls):
    monkeypatch.setattr(queue_module.trace_store, "read_status", lambda _id: {"status": "failed", "error": "device offline"})
    TaskQueueService._report_schedule_execution_failure(
        {"schedule_id": "sched_1", "schedule_preset_title": "Daily check"}, "sess-1", "打开设置", "failed")
    assert alert_calls == [dict(schedule_name="Daily check", stage=STAGE_EXECUTION,
                                reason="device offline", goal="打开设置", session_id="sess-1")]

def test_report_schedule_execution_failure_uses_fallback_reason(monkeypatch, alert_calls):
    monkeypatch.setattr(queue_module.trace_store, "read_status", lambda _id: {"status": "failed", "error": ""})
    TaskQueueService._report_schedule_execution_failure(
        {"schedule_id": "sched_1", "schedule_preset_title": "Daily check"}, "sess-1", "打开设置", "failed")
    assert alert_calls[0]["reason"] == "任务执行失败"

@pytest.mark.parametrize("item, status", [
    ({"schedule_id": "sched_1"}, "completed"),
    ({"schedule_id": "sched_1"}, "cancelled"),
    ({"session_id": "s1"}, "failed"),
])
def test_report_schedule_execution_failure_skips_other_outcomes(item, status, alert_calls):
    TaskQueueService._report_schedule_execution_failure(item, "sess-1", "打开设置", status)
    assert alert_calls == []

def test_report_schedule_execution_failure_does_not_depend_on_status_row(monkeypatch, alert_calls):
    """一次性 schedule 入队后状态行即被删除；执行失败时仍要报告，并用入队时记下的名称。"""
    fake_repo = MagicMock()
    fake_repo.get.return_value = None
    monkeypatch.setattr(queue_module, "schedule_status_repository", fake_repo)
    monkeypatch.setattr(queue_module.trace_store, "read_status", lambda _id: None)
    TaskQueueService._report_schedule_execution_failure(
        {"schedule_id": "sched_gone", "schedule_preset_title": "Daily check"}, "sess-1", "打开设置", "failed")
    fake_repo.get.assert_not_called()  # 不查状态行
    assert alert_calls == [dict(schedule_name="Daily check", stage=STAGE_EXECUTION,
                                reason="任务执行失败", goal="打开设置", session_id="sess-1")]

@pytest.mark.asyncio
async def test_worker_failure_reports_schedule_issue(monkeypatch, alert_calls):
    """端到端：schedule 任务 worker 以非零码退出时，状态写回和 Issue 报告都发生。"""
    # patch 组装与 test_worker_failure_writeback_to_schedule（第 1186 行）相同，
    # 另加 monkeypatch.setattr(queue_module.trace_store, "read_status", lambda _id: None)
    await task_queue_service.enqueue_tasks(
        ["Scheduled failing goal"], schedule_id="sched_lifecycle", schedule_preset_title="Daily check")
    # 轮询最多 2 秒，直到 alert_calls 非空
    call = alert_calls[0]
    assert call["schedule_name"] == "Daily check" and call["stage"] == STAGE_EXECUTION
    assert call["reason"] == "任务执行失败" and call["goal"] == "Scheduled failing goal"
    assert call["session_id"]
    # 结尾取消 worker_task 的清理方式与第 1233-1239 行相同
```

测试文件顶部从 `apps.admin_console.services.schedule_alert_service` 导入 `STAGE_EXECUTION`。

- [ ] **Step 2: 运行测试，确认失败**

Run: `uv run pytest tests/unit/admin_console/test_task_queue_service.py -q -k "execution_failure or reports_schedule_issue"`
Expected: 新测试全部失败，报 `AttributeError`（`schedule_alert_service` 不存在或方法不存在）。

- [ ] **Step 3: 实现**

- 在 `task_queue_service.py` 的两段导入里各加上 `schedule_alert_service`。
- 新增 `_report_schedule_execution_failure`：仅当 `task_item` 有 `schedule_id` 且 `new_status == "failed"` 时调用。名称取 `task_item.get("schedule_preset_title")`，没有时用 `(preset deleted)`。原因取 `trace_store.read_status(str(sess_id))` 返回字典里的 `error`（非空字符串时），否则用「任务执行失败」。`session_id` 传 `str(sess_id)`。
- 在 `_execute_task_item` 中，紧跟 `cls._update_linked_schedule_status(task_item, new_status)` 之后调用 `cls._report_schedule_execution_failure(task_item, sess_id, goal, new_status)`。

- [ ] **Step 4: 运行测试，确认通过**

Run: `uv run pytest tests/unit/admin_console/test_task_queue_service.py tests/unit/admin_console/test_task_scheduler_service.py -q`
Expected: 全部通过，包括 Task 2 的测试。

- [ ] **Step 5: 全量验证并提交**

Run: `make test && make lint`
Expected: 套件通过，lint 通过，宽泛异常计数没有超过基线。

```bash
git add apps/admin_console/services/task_queue_service.py tests/unit/admin_console/test_task_queue_service.py
git commit -m "feat: report scheduled task execution failures to GitHub"
```

---

## 收尾（可选，需要用户提供的真实仓库和令牌）

在本机 `.env` 中设置三项配置后启动 `uv run artemis ui`，创建一个必然失败的一次性 schedule（例如目标设备未连接），确认私有仓库里出现一个带 `schedule-failure` 标签的 Issue。令牌由用户决定是否写入本机 `.env`，不得写进其他任何文件。
