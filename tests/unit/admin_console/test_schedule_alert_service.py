"""Tests for the schedule-failure GitHub Issue alert service."""

import json
import logging
import re

import httpx
import pytest

from apps.admin_console.services import schedule_alert_service as alert_module
from apps.admin_console.services.schedule_alert_service import (
    STAGE_EXECUTION,
    STAGE_LAUNCH,
    STAGE_MISSED,
    is_enabled,
    report_schedule_failure,
    submit_schedule_failure,
)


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


def _recording_transport(monkeypatch, label_status=200, label_create_status=201, issue_status=201):
    """Serves the three GitHub endpoints this module calls and records every request."""
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "GET" and request.url.path.endswith("/labels/schedule-failure"):
            return httpx.Response(label_status)
        if request.method == "POST" and request.url.path.endswith("/labels"):
            return httpx.Response(label_create_status)
        if request.method == "POST" and request.url.path.endswith("/issues"):
            return httpx.Response(issue_status, json={"number": 7, "message": "Nope"})
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    _install_transport(monkeypatch, handler)
    return requests


def _failure(**overrides):
    kwargs = dict(
        schedule_name="Test Preset",
        stage=STAGE_EXECUTION,
        reason="device offline",
        goal="打开设置",
        session_id="sess-1",
    )
    kwargs.update(overrides)
    return kwargs


def test_report_is_noop_when_unconfigured(monkeypatch):
    monkeypatch.delenv("ARTEMIS_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ARTEMIS_GITHUB_ISSUE_REPO", raising=False)

    def handler(request):
        raise AssertionError("no request expected")

    _install_transport(monkeypatch, handler)

    assert report_schedule_failure(**_failure()) is False
    assert is_enabled() is False


def test_report_creates_issue_with_expected_content(monkeypatch):
    _configure(monkeypatch)
    requests = _recording_transport(monkeypatch)

    assert report_schedule_failure(**_failure()) is True
    assert is_enabled() is True
    assert [r.method for r in requests] == ["GET", "POST"]
    assert str(requests[0].url).endswith("/repos/octo/alerts/labels/schedule-failure")
    post = requests[1]
    assert str(post.url).endswith("/repos/octo/alerts/issues")
    assert post.headers["authorization"] == "Bearer t0k3n"
    issue = json.loads(post.content)
    assert re.fullmatch(
        r"Schedule failed: Test Preset — \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", issue["title"]
    )
    assert issue["labels"] == ["schedule-failure"]
    body = issue["body"]
    assert "- Schedule：Test Preset" in body
    assert "- 失败阶段：执行失败" in body
    assert "- 任务编号：sess-1" in body
    assert "打开设置" in body and "device offline" in body


@pytest.mark.parametrize(
    "stage, label",
    [(STAGE_LAUNCH, "启动失败"), (STAGE_MISSED, "错过触发"), (STAGE_EXECUTION, "执行失败")],
)
def test_report_renders_stage_label(monkeypatch, stage, label):
    _configure(monkeypatch)
    requests = _recording_transport(monkeypatch)

    assert report_schedule_failure(**_failure(stage=stage)) is True
    body = json.loads(requests[1].content)["body"]
    assert f"- 失败阶段：{label}" in body


def test_report_creates_missing_label_before_issue(monkeypatch):
    _configure(monkeypatch)
    requests = _recording_transport(monkeypatch, label_status=404)

    assert report_schedule_failure(**_failure()) is True
    assert [r.method for r in requests] == ["GET", "POST", "POST"]
    assert json.loads(requests[1].content) == {
        "name": "schedule-failure",
        "color": "d73a4a",
        "description": "Scheduled task failed",
    }
    assert json.loads(requests[2].content)["labels"] == ["schedule-failure"]


@pytest.mark.parametrize(
    "label_status, label_create_status, methods",
    [(500, 201, ["GET", "POST"]), (404, 403, ["GET", "POST", "POST"])],
)
def test_report_creates_issue_without_label_when_label_step_fails(
    monkeypatch, label_status, label_create_status, methods
):
    _configure(monkeypatch)
    requests = _recording_transport(
        monkeypatch, label_status=label_status, label_create_status=label_create_status
    )

    assert report_schedule_failure(**_failure()) is True
    assert [r.method for r in requests] == methods
    assert "labels" not in json.loads(requests[-1].content)


def test_report_omits_label_when_label_env_is_empty_string(monkeypatch):
    _configure(monkeypatch, label="")
    requests = _recording_transport(monkeypatch)

    assert report_schedule_failure(**_failure()) is True
    assert [r.method for r in requests] == ["POST"]
    assert "labels" not in json.loads(requests[0].content)


def test_report_omits_goal_when_unknown(monkeypatch):
    _configure(monkeypatch)
    requests = _recording_transport(monkeypatch)

    assert report_schedule_failure(**_failure(goal=None, session_id=None)) is True
    body = json.loads(requests[-1].content)["body"]
    assert "- 任务编号：无" in body
    assert "（未知）" in body


def test_report_truncates_long_text_and_keeps_body_intact(monkeypatch):
    _configure(monkeypatch)
    requests = _recording_transport(monkeypatch)
    reason = "```" * 3000  # 9000 chars, and full of code fences

    assert report_schedule_failure(**_failure(reason=reason)) is True
    body = json.loads(requests[1].content)["body"]
    assert len(body) < 8500
    assert body.count("\n````\n") == 4  # two fenced blocks, an opening and a closing fence each


@pytest.mark.parametrize("status", [404, 403, 429, 500])
def test_report_returns_false_when_github_rejects_issue(monkeypatch, caplog, status):
    _configure(monkeypatch)
    _recording_transport(monkeypatch, issue_status=status)

    with caplog.at_level(logging.WARNING):
        assert report_schedule_failure(**_failure()) is False
    assert str(status) in caplog.text
    assert "Nope" in caplog.text
    assert "t0k3n" not in caplog.text


def test_report_survives_network_error(monkeypatch, caplog):
    _configure(monkeypatch)

    def handler(request):
        raise httpx.ConnectTimeout("slow")

    _install_transport(monkeypatch, handler)

    with caplog.at_level(logging.WARNING):
        assert report_schedule_failure(**_failure()) is False
    assert "slow" in caplog.text
    assert "t0k3n" not in caplog.text


def test_report_treats_malformed_repo_as_disabled(monkeypatch, caplog):
    _configure(monkeypatch, repo="not-a-repo")

    def handler(request):
        raise AssertionError("no request expected")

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
