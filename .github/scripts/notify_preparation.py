#!/usr/bin/env python3
"""Send fixed owner notices using the existing Watch outbox and Pushover route.

No release text, model output, command output or logs become notification text.
Run evidence is read only from exact attempts in the fixed fork repository.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

import release_watch as watch


REPOSITORY = "mennya/tdesktop-no-stories"
PREPARATION_WORKFLOW = "Prepare fork update"
PREPARATION_PATH = ".github/workflows/prepare-fork-update.yml"
DIAGNOSTIC_WORKFLOW = "No Stories Windows x64"
DIAGNOSTIC_PATH = ".github/workflows/no-stories-windows.yml"
RELEASE_BRANCH = "codex/no-stories"
KINDS = ("preparation_blocked", "diagnostic")
CONCLUSIONS = ("success", "failure", "cancelled", "timed_out")
FAILED = {"failure", "cancelled", "timed_out"}
PRECEDING_JOBS = {"plan", "claim", "agent", "agent / Codex port", "finalize", "record"}
NATIVE_JOB = "candidate-checks / Windows compiler"
REQUIRED_JOBS = {"pipeline", "regression-models", "Windows validation",
                 "candidate-checks / regression-models", NATIVE_JOB}
REQUIRED_STEPS = {
    "Run focused shipping updater tests", "Compile shipping helpers and updater application boundaries",
    "Build Windows x64 Release", "Package isolated portable and installer",
    "Check candidate package identity and isolated startup",
    "Retain verification packages and startup evidence",
}
LABELS = {"success": "успешно", "failure": "ошибка", "cancelled": "отменено", "timed_out": "истекло время"}


def _reject(code):
    raise watch.WatchError("PREPARATION_NOTICE_" + code)


def _positive(value, label, maximum):
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", value) or int(value) > maximum:
        _reject(label + "_INVALID")
    return int(value)


def subject(kind, run_id, run_attempt, head_sha, conclusion):
    if kind not in KINDS or conclusion not in CONCLUSIONS:
        _reject("SUBJECT_INVALID")
    if kind == "preparation_blocked" and conclusion == "success":
        _reject("BLOCKED_SUCCESS_INVALID")
    run_id = _positive(run_id, "RUN_ID", 2**63 - 1)
    run_attempt = _positive(run_attempt, "RUN_ATTEMPT", 1000)
    if not isinstance(head_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", head_sha) or head_sha == "0" * 40:
        _reject("HEAD_SHA_INVALID")
    return {"kind": kind, "run_id": run_id, "run_attempt": run_attempt,
            "head_sha": head_sha, "conclusion": conclusion}


def run_url(item):
    return ("https://github.com/" + REPOSITORY + "/actions/runs/" + str(item["run_id"])
            + "/attempts/" + str(item["run_attempt"]))


def notification(item):
    item = subject(**item)
    sha, conclusion = item["head_sha"], item["conclusion"]
    if item["kind"] == "preparation_blocked":
        title = "Telegram: подготовка требует внимания"
        message = ("Запуск подготовки для SHA " + sha + " остановился: " + LABELS[conclusion]
                   + ". Проверка кандидата этим запуском не подтверждена. Подробности по ссылке. "
                   "Публикация требует твоего подтверждения.")
    elif conclusion == "success":
        title = "Telegram: кандидат проверен"
        message = ("Кандидат SHA " + sha + " прошёл нативные тесты, сборку пакетов и изолированную проверку запуска. "
                   "GUI и работа с аккаунтом не проверены. Для публикации нужно твоё подтверждение.")
    else:
        title = "Telegram: проверка кандидата остановилась"
        message = ("Проверка кандидата SHA " + sha + " завершилась с результатом: " + LABELS[conclusion]
                   + ". Причину смотри в точном запуске GitHub Actions по ссылке. "
                   "Успешная проверка не подтверждена; публикация требует твоего подтверждения.")
    key = "preparation-status:" + item["kind"] + ":" + str(item["run_id"]) + ":" + str(item["run_attempt"])
    return key, title, message, run_url(item)


def _current_preparation(item):
    return (item["kind"] == "preparation_blocked"
            and os.environ.get("GITHUB_RUN_ID") == str(item["run_id"])
            and os.environ.get("GITHUB_RUN_ATTEMPT") == str(item["run_attempt"])
            and os.environ.get("GITHUB_SHA") == item["head_sha"]
            and os.environ.get("GITHUB_REF") == "refs/heads/" + RELEASE_BRANCH
            and os.environ.get("GITHUB_WORKFLOW") == PREPARATION_WORKFLOW)


def verify_evidence(http, item):
    """Authenticate narrow run/job metadata; never fetch or print logs."""
    item = subject(**item)
    base = watch.GITHUB + "/repos/" + REPOSITORY + "/actions/runs/" + str(item["run_id"])
    endpoint = base + "/attempts/" + str(item["run_attempt"])
    run, _ = http.json("GITHUB", endpoint, watch.gh_headers())
    expected_name, expected_path = ((PREPARATION_WORKFLOW, PREPARATION_PATH) if item["kind"] == "preparation_blocked"
                                    else (DIAGNOSTIC_WORKFLOW, DIAGNOSTIC_PATH))
    if (not isinstance(run, dict) or type(run.get("id")) is not int or run["id"] != item["run_id"]
            or type(run.get("run_attempt")) is not int or run["run_attempt"] != item["run_attempt"]
            or run.get("head_sha") != item["head_sha"] or run.get("name") != expected_name
            or run.get("path") != expected_path
            or not isinstance(run.get("repository"), dict) or run["repository"].get("full_name") != REPOSITORY
            or not isinstance(run.get("head_repository"), dict) or run["head_repository"].get("full_name") != REPOSITORY):
        _reject("RUN_IDENTITY_INVALID")
    branch = run.get("head_branch")
    active_tail = item["kind"] == "preparation_blocked" and _current_preparation(item)
    if item["kind"] == "preparation_blocked":
        if (branch != RELEASE_BRANCH or run.get("event") not in ("workflow_run", "workflow_dispatch")
                or not active_tail):
            _reject("CURRENT_PREPARATION_BINDING_REQUIRED")
        if run.get("status") not in ("in_progress", "completed"):
            _reject("PREPARATION_RUN_NOT_ACTIVE")
        if run.get("status") == "completed" and run.get("conclusion") != item["conclusion"]:
            _reject("RUN_CONCLUSION_MISMATCH")
    else:
        if (not isinstance(branch, str) or not re.fullmatch(r"codex/candidate/auto-[0-9]{1,6}(?:-[0-9]{1,6}){1,2}-[0-9a-f]{16}", branch)
                or run.get("event") != "workflow_dispatch" or run.get("status") != "completed"
                or run.get("conclusion") != item["conclusion"]):
            _reject("DIAGNOSTIC_RUN_IDENTITY_INVALID")
    response, _ = http.json("GITHUB", endpoint + "/jobs?per_page=100", watch.gh_headers())
    if (not isinstance(response, dict) or type(response.get("total_count")) is not int
            or not isinstance(response.get("jobs"), list)
            or not 1 <= response["total_count"] <= 100 or response["total_count"] != len(response["jobs"])):
        _reject("JOB_EVIDENCE_INCOMPLETE")
    jobs = response["jobs"]
    for job in jobs:
        if (not isinstance(job, dict) or type(job.get("run_id")) is not int or job["run_id"] != item["run_id"]
                or job.get("head_sha") != item["head_sha"]
                or type(job.get("run_attempt", item["run_attempt"])) is not int
                or job.get("run_attempt", item["run_attempt"]) != item["run_attempt"]):
            _reject("JOB_IDENTITY_INVALID")
    if item["kind"] == "preparation_blocked":
        failures = [job for job in jobs if job.get("name") in PRECEDING_JOBS
                    and job.get("status") == "completed" and job.get("conclusion") in FAILED]
        if not failures:
            _reject("FAILED_PRECEDING_JOB_REQUIRED")
    elif item["conclusion"] == "success":
        for name in REQUIRED_JOBS:
            matches = [job for job in jobs if job.get("name") == name]
            if len(matches) != 1 or matches[0].get("status") != "completed" or matches[0].get("conclusion") != "success":
                _reject("REQUIRED_DIAGNOSTIC_JOB_DID_NOT_PASS")
        windows = next(job for job in jobs if job.get("name") == NATIVE_JOB)
        steps = windows.get("steps")
        if not isinstance(steps, list):
            _reject("PACKAGE_STARTUP_EVIDENCE_REQUIRED")
        for name in REQUIRED_STEPS:
            matches = [step for step in steps if isinstance(step, dict) and step.get("name") == name]
            if len(matches) != 1 or matches[0].get("status") != "completed" or matches[0].get("conclusion") != "success":
                _reject("PACKAGE_STARTUP_EVIDENCE_REQUIRED")
    return item


class _SaveTracker:
    def __init__(self, store):
        self.store = store
        self.confirmed = 0

    def save(self, state):
        self.store.save(state)
        self.confirmed += 1


def notify(http, store, item):
    # Validate presence before deliver can persist a sending intent.
    for name in ("PUSHOVER_APP_TOKEN", "PUSHOVER_USER_KEY", "GITHUB_TOKEN"):
        watch.required(name)
    if watch.repository() != REPOSITORY:
        _reject("REPOSITORY_INVALID")
    item = verify_evidence(http, item)
    key, title, message, url = notification(item)
    state = store.load()
    for attempt in range(2):
        tracker = _SaveTracker(store)
        try:
            accepted = watch.deliver(http, tracker, state, key, title, message, url)
            return {"schema": 1, "kind": item["kind"], "run_id": item["run_id"],
                    "run_attempt": item["run_attempt"], "head_sha": item["head_sha"],
                    "notification": "accepted" if accepted else "already_accepted",
                    "publication_allowed": False, "installation_performed": False}
        except watch.WatchError as error:
            # A known first CAS rejection precedes the Pushover call. Reload the
            # WHOLE state once; retain all claim/source/outbox fields from peers.
            if attempt == 0 and error.code == "STATE_HTTP_409" and not error.uncertain and tracker.confirmed == 0:
                state = store.load()
                continue
            # Never repeat an uncertain PUT or POST. Persisted sending/unknown
            # entries retain the existing Watch manual-reconciliation boundary.
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=KINDS, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-attempt", required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--conclusion", choices=CONCLUSIONS, required=True)
    parser.add_argument("--config", default=".github/release-watch-config.json")
    args = parser.parse_args(argv)
    try:
        item = subject(args.kind, args.run_id, args.run_attempt, args.head_sha, args.conclusion)
        for name in ("GITHUB_REPOSITORY", "GITHUB_TOKEN", "PUSHOVER_APP_TOKEN", "PUSHOVER_USER_KEY"):
            watch.required(name)
        if watch.repository() != REPOSITORY:
            _reject("REPOSITORY_INVALID")
        config = watch.load_config(args.config)
        http = watch.Http()
        result = notify(http, watch.Store(http, config), item)
        print("Telegram preparation notice: " + json.dumps(result, sort_keys=True))
        return 0
    except watch.WatchError as error:
        code = error.code if re.fullmatch(r"[A-Z0-9_]+", error.code) else "NOTICE_REJECTED"
        print("::error::Telegram preparation notice: " + code, file=sys.stderr)
        return 1
    except Exception:
        print("::error::Telegram preparation notice: INTERNAL_ERROR", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
