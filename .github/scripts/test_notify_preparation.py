"""Offline status-notice checks. No request reaches Pushover or GitHub."""

import copy
import io
import json
import os
import re
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import notify_preparation as notice
import release_watch as watch


SHA = "a" * 40
ENV = {"GITHUB_REPOSITORY": notice.REPOSITORY, "GITHUB_TOKEN": "fixture-github",
       "PUSHOVER_APP_TOKEN": "fixture-pushover-app", "PUSHOVER_USER_KEY": "fixture-pushover-user"}


def item(kind="diagnostic", conclusion="success", run_id=123, run_attempt=1):
    return notice.subject(kind, run_id, run_attempt, SHA, conclusion)


def run(subject):
    blocked = subject["kind"] == "preparation_blocked"
    return {"id": subject["run_id"], "run_attempt": subject["run_attempt"], "head_sha": subject["head_sha"],
            "name": notice.PREPARATION_WORKFLOW if blocked else notice.DIAGNOSTIC_WORKFLOW,
            "path": notice.PREPARATION_PATH if blocked else notice.DIAGNOSTIC_PATH,
            "repository": {"full_name": notice.REPOSITORY}, "head_repository": {"full_name": notice.REPOSITORY},
            "head_branch": notice.RELEASE_BRANCH if blocked else "codex/candidate/auto-7-5-2-" + "b" * 16,
            "event": "workflow_run" if blocked else "workflow_dispatch",
            "status": "in_progress" if blocked else "completed",
            "conclusion": None if blocked else subject["conclusion"]}


def jobs(subject):
    def job(name, conclusion="success", steps=None):
        return {"name": name, "run_id": subject["run_id"], "run_attempt": subject["run_attempt"],
                "head_sha": subject["head_sha"], "status": "completed", "conclusion": conclusion, "steps": steps or []}
    if subject["kind"] == "preparation_blocked":
        result = [job("plan"), job("claim"), job("agent / Codex port", "failure"), job("finalize", "skipped"),
                  job("record", "skipped"), {**job("blocked-notice"), "status": "in_progress", "conclusion": None}]
    else:
        steps = [{"name": name, "status": "completed", "conclusion": "success"} for name in sorted(notice.REQUIRED_STEPS)]
        result = [job(name, steps=steps if name == notice.NATIVE_JOB else None) for name in sorted(notice.REQUIRED_JOBS)]
        if subject["conclusion"] != "success":
            result[0]["conclusion"] = subject["conclusion"]
    return {"total_count": len(result), "jobs": result}


def state():
    return {"schema": 1, "installed_tag": "v7.5.1", "reviewed": {"source": {"status": "kept"}},
            "outbox": {}, "failures": {}, "preparations": {"schema": 1, "observations": {}},
            "preparation_attempts": {"original": {"status": "claimed", "claim_id": "c" * 32}}}


class EvidenceHttp:
    def __init__(self, subject):
        self.run = run(subject)
        self.jobs = jobs(subject)
        self.calls = []

    def json(self, service, url, headers=None, *args, **kwargs):
        self.calls.append((service, url, args, kwargs))
        if service != "GITHUB" or args or kwargs:
            raise AssertionError("Only evidence GETs are allowed in this fixture")
        return copy.deepcopy(self.jobs if "/jobs?" in url else self.run), {}


class MemoryStore:
    def __init__(self, value=None, failures=None, commit_errors=False):
        self.value = copy.deepcopy(value or state())
        self.failures = dict(failures or {})
        self.commit_errors = commit_errors
        self.save_calls = 0
        self.loads = 0
        self.peer_on_conflict = False

    def load(self):
        self.loads += 1
        return copy.deepcopy(self.value)

    def save(self, value):
        self.save_calls += 1
        if self.save_calls in self.failures:
            if self.peer_on_conflict:
                self.value["preparation_attempts"]["peer"] = {"status": "claimed", "claim_id": "d" * 32}
            if self.commit_errors:
                self.value = copy.deepcopy(value)
            raise self.failures[self.save_calls]
        self.value = copy.deepcopy(value)


@mock.patch.dict(os.environ, ENV)
class NoticeTests(unittest.TestCase):
    def test_success_is_fixed_factual_and_has_no_secret_or_publication_action(self):
        subject = item()
        http, store = EvidenceHttp(subject), MemoryStore()
        extras = {"OPENAI_API_KEY": "fixture-openai-secret", "TDESKTOP_API_HASH": "fixture-telegram-secret",
                  "TDESKTOP_UPDATE_SIGNING_KEY": "fixture-signing-secret"}
        with mock.patch.dict(os.environ, extras), mock.patch.object(watch, "pushover") as send, \
             mock.patch.object(watch, "classify") as model:
            result = notice.notify(http, store, subject)
        model.assert_not_called()
        send.assert_called_once()
        _, title, message, url = send.call_args.args
        self.assertIn("GUI и работа с аккаунтом не проверены", message)
        self.assertIn("публикации нужно твоё подтверждение", message)
        self.assertIn(SHA, message)
        self.assertEqual(url, "https://github.com/mennya/tdesktop-no-stories/actions/runs/123/attempts/1")
        self.assertTrue(title.startswith("Telegram:"))
        for secret in [*ENV.values(), *extras.values()]:
            if secret != notice.REPOSITORY:
                self.assertNotIn(secret, title + message + url)
        self.assertFalse(result["publication_allowed"])
        self.assertFalse(result["installation_performed"])
        self.assertEqual(result["notification"], "accepted")
        self.assertEqual(store.value["installed_tag"], "v7.5.1")
        self.assertEqual(store.value["reviewed"], state()["reviewed"])
        self.assertEqual(store.value["preparation_attempts"], state()["preparation_attempts"])

    def test_duplicate_run_attempt_does_not_send_twice(self):
        subject = item()
        http, store = EvidenceHttp(subject), MemoryStore()
        with mock.patch.object(watch, "pushover") as send:
            notice.notify(http, store, subject)
            result = notice.notify(http, store, subject)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(store.save_calls, 2)
        self.assertEqual(result["notification"], "already_accepted")

    def test_new_attempt_is_a_distinct_meaningful_notice(self):
        store = MemoryStore()
        with mock.patch.object(watch, "pushover") as send:
            for attempt in (1, 2):
                subject = item(run_attempt=attempt)
                notice.notify(EvidenceHttp(subject), store, subject)
        self.assertEqual(send.call_count, 2)

    def test_missing_pushover_credentials_never_write_delivery_intent(self):
        subject = item()
        for name in ("PUSHOVER_APP_TOKEN", "PUSHOVER_USER_KEY"):
            http, store = EvidenceHttp(subject), MemoryStore()
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: ""}), \
                 mock.patch.object(watch, "pushover") as send:
                with self.assertRaisesRegex(watch.WatchError, "MISSING_"):
                    notice.notify(http, store, subject)
            self.assertEqual(store.save_calls, 0)
            self.assertEqual(store.loads, 0)
            self.assertEqual(http.calls, [])
            send.assert_not_called()

    def test_ambiguous_pushover_delivery_is_not_repeated(self):
        subject = item()
        http, store = EvidenceHttp(subject), MemoryStore()
        with mock.patch.object(watch, "pushover", side_effect=watch.WatchError("PUSHOVER_NETWORK", True)) as send:
            with self.assertRaisesRegex(watch.WatchError, "PUSHOVER_NETWORK"):
                notice.notify(http, store, subject)
            self.assertEqual(store.value["outbox"][notice.notification(subject)[0]]["status"], "unknown")
            with self.assertRaisesRegex(watch.WatchError, "OUTCOME_UNKNOWN"):
                notice.notify(http, store, subject)
        self.assertEqual(send.call_count, 1)

    def test_uncertain_initial_store_save_never_sends_or_retries_put(self):
        subject = item()
        store = MemoryStore(failures={1: watch.WatchError("STATE_NETWORK", True)}, commit_errors=True)
        with mock.patch.object(watch, "pushover") as send:
            with self.assertRaisesRegex(watch.WatchError, "STATE_NETWORK"):
                notice.notify(EvidenceHttp(subject), store, subject)
            self.assertEqual(store.save_calls, 1)
            with self.assertRaisesRegex(watch.WatchError, "OUTCOME_UNKNOWN"):
                notice.notify(EvidenceHttp(subject), store, subject)
        send.assert_not_called()
        self.assertEqual(store.save_calls, 1)

    def test_accepted_send_with_uncertain_final_save_is_never_resent(self):
        subject = item()
        store = MemoryStore(failures={2: watch.WatchError("STATE_NETWORK", True)})
        with mock.patch.object(watch, "pushover") as send:
            with self.assertRaisesRegex(watch.WatchError, "STATE_NETWORK"):
                notice.notify(EvidenceHttp(subject), store, subject)
            with self.assertRaisesRegex(watch.WatchError, "OUTCOME_UNKNOWN"):
                notice.notify(EvidenceHttp(subject), store, subject)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(store.save_calls, 2)

    def test_known_first_cas_conflict_reloads_once_and_preserves_peer_claim(self):
        subject = item()
        store = MemoryStore(failures={1: watch.WatchError("STATE_HTTP_409")})
        store.peer_on_conflict = True
        with mock.patch.object(watch, "pushover") as send:
            result = notice.notify(EvidenceHttp(subject), store, subject)
        self.assertEqual(result["notification"], "accepted")
        self.assertEqual(store.loads, 2)
        self.assertEqual(store.save_calls, 3)
        self.assertIn("peer", store.value["preparation_attempts"])
        send.assert_called_once()

    def test_repeated_known_cas_conflict_is_bounded_before_send(self):
        subject = item()
        store = MemoryStore(failures={1: watch.WatchError("STATE_HTTP_409"), 2: watch.WatchError("STATE_HTTP_409")})
        with mock.patch.object(watch, "pushover") as send:
            with self.assertRaisesRegex(watch.WatchError, "STATE_HTTP_409"):
                notice.notify(EvidenceHttp(subject), store, subject)
        self.assertEqual(store.loads, 2)
        self.assertEqual(store.save_calls, 2)
        send.assert_not_called()

    def test_final_cas_conflict_does_not_repeat_accepted_send(self):
        subject = item()
        store = MemoryStore(failures={2: watch.WatchError("STATE_HTTP_409")})
        with mock.patch.object(watch, "pushover") as send:
            with self.assertRaisesRegex(watch.WatchError, "STATE_HTTP_409"):
                notice.notify(EvidenceHttp(subject), store, subject)
        self.assertEqual(store.loads, 1)
        self.assertEqual(send.call_count, 1)

    def test_diagnostic_failure_text_does_not_claim_checks_passed(self):
        for conclusion in ("failure", "cancelled", "timed_out"):
            subject = item(conclusion=conclusion)
            with mock.patch.object(watch, "pushover") as send:
                notice.notify(EvidenceHttp(subject), MemoryStore(), subject)
            message = send.call_args.args[2]
            self.assertIn("Успешная проверка не подтверждена", message)
            self.assertNotIn("прошёл нативные тесты", message)

    def test_blocked_tail_requires_current_run_and_failed_preceding_job(self):
        subject = item("preparation_blocked", "failure")
        env = {"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": SHA,
               "GITHUB_REF": "refs/heads/codex/no-stories", "GITHUB_WORKFLOW": notice.PREPARATION_WORKFLOW}
        http = EvidenceHttp(subject)
        with mock.patch.dict(os.environ, env), mock.patch.object(watch, "pushover") as send:
            result = notice.notify(http, MemoryStore(), subject)
        self.assertEqual(result["notification"], "accepted")
        self.assertIn("остановился", send.call_args.args[2])
        with mock.patch.object(watch, "pushover") as send:
            with self.assertRaisesRegex(watch.WatchError, "CURRENT_PREPARATION_BINDING"):
                notice.notify(http, MemoryStore(), subject)
        send.assert_not_called()
        for job in http.jobs["jobs"]:
            if job["name"] == "agent / Codex port":
                job["conclusion"] = "success"
            if job["name"] == "blocked-notice":
                job.update(status="completed", conclusion="failure")
        with mock.patch.dict(os.environ, env), mock.patch.object(watch, "pushover") as send:
            with self.assertRaisesRegex(watch.WatchError, "FAILED_PRECEDING_JOB"):
                notice.notify(http, MemoryStore(), subject)
        send.assert_not_called()

    def test_failed_plan_reaches_blocked_notice_when_later_jobs_are_skipped(self):
        workflow = Path(__file__).resolve().parents[1] / "workflows" / "prepare-fork-update.yml"
        if not workflow.is_file():
            workflow = Path(__file__).with_name("prepare-fork-update.yml")
        section = workflow.read_text(encoding="utf-8").split("\n  blocked-notice:\n", 1)[1]
        guard = section.split("    if: >-\n", 1)[1].split("\n    runs-on:", 1)[0]
        failure_inputs = set(re.findall(r"needs\.([a-z-]+)\.result\s*==\s*'failure'", guard))
        self.assertIn("plan", failure_inputs)

        subject = item("preparation_blocked", "failure")
        env = {"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": SHA,
               "GITHUB_REF": "refs/heads/codex/no-stories", "GITHUB_WORKFLOW": notice.PREPARATION_WORKFLOW}
        http = EvidenceHttp(subject)
        for job in http.jobs["jobs"]:
            if job["name"] == "plan":
                job["conclusion"] = "failure"
            elif job["name"] != "blocked-notice":
                job["conclusion"] = "skipped"
        with mock.patch.dict(os.environ, env), mock.patch.object(watch, "pushover") as send:
            result = notice.notify(http, MemoryStore(), subject)
        self.assertEqual(result["notification"], "accepted")
        send.assert_called_once()

    def test_manual_diagnostic_without_package_startup_cannot_claim_success(self):
        subject = item()
        http = EvidenceHttp(subject)
        windows = next(job for job in http.jobs["jobs"] if job["name"] == notice.NATIVE_JOB)
        next(step for step in windows["steps"] if step["name"] == "Check candidate package identity and isolated startup")["conclusion"] = "skipped"
        with mock.patch.object(watch, "pushover") as send:
            with self.assertRaisesRegex(watch.WatchError, "PACKAGE_STARTUP_EVIDENCE"):
                notice.notify(http, MemoryStore(), subject)
        send.assert_not_called()

    def test_success_requires_exact_inner_jobs_and_trusted_wrappers(self):
        for name in ("candidate-checks / Windows compiler", "candidate-checks / regression-models",
                     "regression-models", "Windows validation"):
            for operation in ("missing", "skipped", "prefix", "duplicate"):
                subject = item()
                http, store = EvidenceHttp(subject), MemoryStore()
                job = next(job for job in http.jobs["jobs"] if job["name"] == name)
                if operation == "missing":
                    http.jobs["jobs"].remove(job)
                elif operation == "skipped":
                    job["conclusion"] = "skipped"
                elif operation == "prefix":
                    job["name"] = "untrusted / " + name
                else:
                    http.jobs["jobs"].append(copy.deepcopy(job))
                http.jobs["total_count"] = len(http.jobs["jobs"])
                with self.subTest(name=name, operation=operation), mock.patch.object(watch, "pushover") as send:
                    with self.assertRaisesRegex(watch.WatchError, "REQUIRED_DIAGNOSTIC_JOB"):
                        notice.notify(http, store, subject)
                send.assert_not_called()
                self.assertEqual(store.save_calls, 0)

    def test_blocked_notice_accepts_exact_codex_callee_but_no_arbitrary_prefix(self):
        subject = item("preparation_blocked", "failure")
        env = {"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": SHA,
               "GITHUB_REF": "refs/heads/codex/no-stories", "GITHUB_WORKFLOW": notice.PREPARATION_WORKFLOW}
        http = EvidenceHttp(subject)
        with mock.patch.dict(os.environ, env), mock.patch.object(watch, "pushover") as send:
            notice.notify(http, MemoryStore(), subject)
        send.assert_called_once()
        next(job for job in http.jobs["jobs"] if job["name"] == "agent / Codex port")["name"] = "untrusted / Codex port"
        with mock.patch.dict(os.environ, env), mock.patch.object(watch, "pushover") as send:
            with self.assertRaisesRegex(watch.WatchError, "FAILED_PRECEDING_JOB"):
                notice.notify(http, MemoryStore(), subject)
        send.assert_not_called()

    def test_foreign_wrong_or_unfinished_run_is_rejected_before_intent(self):
        mutations = [{"head_sha": "b" * 40}, {"head_branch": "codex/no-stories"}, {"event": "pull_request"},
                     {"repository": {"full_name": "other/repo"}}, {"head_repository": {"full_name": "other/repo"}},
                     {"run_attempt": 2}, {"path": ".github/workflows/publish-fork-update.yml"},
                     {"status": "in_progress"}, {"conclusion": "failure"}]
        for mutation in mutations:
            subject = item()
            http, store = EvidenceHttp(subject), MemoryStore()
            http.run.update(mutation)
            with self.subTest(mutation=mutation), mock.patch.object(watch, "pushover") as send:
                with self.assertRaises(watch.WatchError):
                    notice.notify(http, store, subject)
            self.assertEqual(store.save_calls, 0)
            send.assert_not_called()

    def test_incomplete_or_forged_jobs_do_not_authorize_success_notice(self):
        subject = item()
        for case in ("pagination", "foreign", "missing", "skipped"):
            http, store = EvidenceHttp(subject), MemoryStore()
            if case == "pagination":
                http.jobs["total_count"] = 101
            elif case == "foreign":
                http.jobs["jobs"][0]["head_sha"] = "b" * 40
            elif case == "missing":
                http.jobs["jobs"].pop()
                http.jobs["total_count"] -= 1
            else:
                http.jobs["jobs"][0]["conclusion"] = "skipped"
            with self.subTest(case=case), mock.patch.object(watch, "pushover") as send:
                with self.assertRaises(watch.WatchError):
                    notice.notify(http, store, subject)
            self.assertEqual(store.save_calls, 0)
            send.assert_not_called()

    def test_invalid_run_ref_sha_and_repository_do_not_send(self):
        for run_id, attempt, sha in (("1/../../", 1, SHA), (0, 1, SHA), (True, 1, SHA), (123, 0, SHA),
                                     (123, "1\n2", SHA), (123, 1, "refs/heads/main"), (123, 1, "0" * 40)):
            with self.subTest(run_id=run_id, attempt=attempt, sha=sha), self.assertRaises(watch.WatchError):
                notice.subject("diagnostic", run_id, attempt, sha, "success")
        subject = item()
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "foreign/repo"}), mock.patch.object(watch, "pushover") as send:
            with self.assertRaisesRegex(watch.WatchError, "REPOSITORY_INVALID"):
                notice.notify(EvidenceHttp(subject), MemoryStore(), subject)
        send.assert_not_called()

    def test_error_output_is_sanitized_without_raw_secret_or_log_text(self):
        output = io.StringIO()
        with mock.patch.object(watch, "load_config", side_effect=watch.WatchError("private-secret\nraw log")), redirect_stderr(output):
            code = notice.main(["--kind", "diagnostic", "--run-id", "123", "--run-attempt", "1",
                                "--head-sha", SHA, "--conclusion", "success"])
        self.assertEqual(code, 1)
        self.assertIn("NOTICE_REJECTED", output.getvalue())
        self.assertNotIn("private-secret", output.getvalue())
        self.assertNotIn("raw log", output.getvalue())


if __name__ == "__main__":
    unittest.main()
