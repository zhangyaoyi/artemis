# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""GitHub Issue alerts for scheduled-task failures.

Every failed schedule (launch failure, missed fire, or a task that ran and
failed) opens one new issue in the configured repository. The issues are a
notification channel, not a tracker: nothing here closes, deduplicates or
retries them.

Alerts are disabled unless both ``ARTEMIS_GITHUB_TOKEN`` and
``ARTEMIS_GITHUB_ISSUE_REPO`` are set. Task goals and failure reasons are sent
to GitHub, so the repository should be private. Nothing in this module ever
raises into its caller: the scheduler and the task queue must keep working when
GitHub is unreachable, unauthorised or slow.
"""

import logging
import os
import re
import threading
import urllib.parse
from datetime import datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)

STAGE_LAUNCH = "launch"
STAGE_MISSED = "missed"
STAGE_EXECUTION = "execution"

_STAGE_LABELS = {
    STAGE_LAUNCH: "启动失败",
    STAGE_MISSED: "错过触发",
    STAGE_EXECUTION: "执行失败",
}
_DEFAULT_LABEL = "schedule-failure"
_LABEL_COLOR = "d73a4a"
_API_BASE = "https://api.github.com"
_REQUEST_TIMEOUT_SECONDS = 10.0
_MAX_TEXT_CHARS = 4000
# Validated one segment at a time: a whole-path pattern would accept `owner/..`,
# which the HTTP client would then normalise into a different URL.
_REPO_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
_BACKTICK_RUN = re.compile(r"`+")


def _configured_repo() -> str | None:
    """Returns the target ``owner/repo``, or None when alerts are disabled."""
    token = os.getenv("ARTEMIS_GITHUB_TOKEN", "").strip()
    repo = os.getenv("ARTEMIS_GITHUB_ISSUE_REPO", "").strip()
    if not token or not repo:
        return None
    owner, _, name = repo.partition("/")
    segments_valid = all(
        _REPO_SEGMENT_PATTERN.match(segment) and segment not in (".", "..")
        for segment in (owner, name)
    )
    if not segments_valid:
        logger.warning(
            "Schedule alerts are disabled: ARTEMIS_GITHUB_ISSUE_REPO=%r is not `owner/repo`.",
            repo,
        )
        return None
    return repo


def is_enabled() -> bool:
    """Whether schedule-failure alerts are configured."""
    return _configured_repo() is not None


def _build_client() -> httpx.Client:
    return httpx.Client(timeout=_REQUEST_TIMEOUT_SECONDS)


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {os.getenv('ARTEMIS_GITHUB_TOKEN', '').strip()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _redact(text: object) -> str:
    """Drops the token from any text bound for the logs."""
    token = os.getenv("ARTEMIS_GITHUB_TOKEN", "").strip()
    rendered = str(text)
    return rendered.replace(token, "***") if token else rendered


def _github_message(response: httpx.Response) -> str:
    """The `message` field of a GitHub error response, with the token removed if echoed."""
    try:
        data = response.json()
    except ValueError:
        data = None
    message = data.get("message") if isinstance(data, dict) else None
    return _redact(message)[:200] if message else "(no message)"


def _ensure_label(client: httpx.Client, repo: str, headers: dict[str, str]) -> str | None:
    """Returns the label to attach, creating it if the repository lacks it.

    GitHub refuses an issue that names a label it does not know, so a missing
    label is created first. If anything about the label step goes wrong the
    label is dropped rather than the alert.
    """
    label = os.getenv("ARTEMIS_GITHUB_ISSUE_LABEL", _DEFAULT_LABEL).strip()
    if not label:
        return None
    try:
        quoted = urllib.parse.quote(label, safe="")
        response = client.get(f"{_API_BASE}/repos/{repo}/labels/{quoted}", headers=headers)
        if response.status_code == 404:
            response = client.post(
                f"{_API_BASE}/repos/{repo}/labels",
                json={"name": label, "color": _LABEL_COLOR, "description": "Scheduled task failed"},
                headers=headers,
            )
        if response.status_code not in (200, 201):
            return None
        return label
    except (httpx.HTTPError, ValueError):
        return None


def _code_block(text: str) -> str:
    """Fenced Markdown that no line of `text` can close early."""
    fence = "`" * max(4, max((len(run) for run in _BACKTICK_RUN.findall(text)), default=0) + 1)
    return f"{fence}\n{text}\n{fence}\n"


def _build_issue_title(schedule_name: str, now: datetime) -> str:
    return f"Schedule failed: {schedule_name} — {now:%Y-%m-%d %H:%M:%S}"


def _build_issue_body(
    schedule_name: str,
    stage: str,
    reason: str,
    goal: str | None,
    session_id: str | None,
    now: datetime,
    schedule_id: str | None = None,
) -> str:
    lines = [f"- Schedule：{schedule_name}"]
    if schedule_id:
        # Only shown when the schedule's name could not be found.
        lines.append(f"- Schedule 编号：{schedule_id}")
    lines += [
        f"- 失败时间：{now:%Y-%m-%d %H:%M:%S}",
        f"- 失败阶段：{_STAGE_LABELS.get(stage, stage)}",
        f"- 任务编号：{session_id or '无'}",
        "",
        "**任务目标**",
        "",
        _code_block((goal or "（未知）")[:_MAX_TEXT_CHARS]),
        "",
        "**失败原因**",
        "",
        _code_block(reason[:_MAX_TEXT_CHARS]),
    ]
    return "\n".join(lines)


def report_schedule_failure(
    *,
    schedule_name: str,
    stage: str,
    reason: str,
    goal: str | None = None,
    session_id: str | None = None,
    schedule_id: str | None = None,
) -> bool:
    """Opens one issue for a failed schedule. Returns True only if it was created.

    Synchronous and blocking for up to the request timeout; event loops should
    go through `submit_schedule_failure` instead. Never raises.
    """
    repo = _configured_repo()
    if repo is None:
        return False
    try:
        now = datetime.now()
        headers = _headers()
        with _build_client() as client:
            label = _ensure_label(client, repo, headers)
            payload: dict[str, Any] = {
                "title": _build_issue_title(schedule_name, now),
                "body": _build_issue_body(
                    schedule_name, stage, reason, goal, session_id, now, schedule_id
                ),
            }
            if label:
                payload["labels"] = [label]
            response = client.post(
                f"{_API_BASE}/repos/{repo}/issues", json=payload, headers=headers
            )
        if response.status_code == 201:
            return True
        logger.warning(
            "Schedule alert: GitHub did not create the issue in %s (HTTP %s): %s",
            repo,
            response.status_code,
            _github_message(response),
        )
        return False
    except (httpx.HTTPError, ValueError) as exc:
        # Transport errors can quote the rejected request, headers included.
        logger.warning("Schedule alert: could not create the issue in %s: %s", repo, _redact(exc))
        return False


def submit_schedule_failure(
    *,
    schedule_name: str,
    stage: str,
    reason: str,
    goal: str | None = None,
    session_id: str | None = None,
    schedule_id: str | None = None,
) -> threading.Thread | None:
    """Reports a failure on a daemon thread and returns immediately.

    Callers run on the scheduler's or the queue's event loop; they must not
    wait for GitHub. The thread is a daemon so a slow request cannot hold up
    interpreter shutdown. Returns None when alerts are disabled or the thread
    could not be started; it never raises.
    """
    if not is_enabled():
        return None
    thread = threading.Thread(
        target=report_schedule_failure,
        kwargs={
            "schedule_name": schedule_name,
            "stage": stage,
            "reason": reason,
            "goal": goal,
            "session_id": session_id,
            "schedule_id": schedule_id,
        },
        daemon=True,
        name="schedule-alert",
    )
    try:
        thread.start()
    except (OSError, RuntimeError) as exc:
        logger.warning("Schedule alert: could not start the alert thread: %s", exc)
        return None
    return thread
