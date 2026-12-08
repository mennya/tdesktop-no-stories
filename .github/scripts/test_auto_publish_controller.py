"""Controller CAS/action histories, authenticated artifact and actual-proof bounds."""
import copy
import hashlib
import io
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

import auto_publish_controller as controller
import auto_publish_policy as policy
import release_watch as watch
from test_auto_publish_policy import History, NOW


class Store:
    def __init__(self):
        self.state = {"schema": 1, "installed_tag": "v7.5.1", "reviewed": {"keep": 1}, "outbox": {}, "failures": {}}
        self.writes, self.failure = 0, None

    def load(self):
        return copy.deepcopy(self.state)

    def save(self, state):
        self.writes += 1
        failure, self.failure = self.failure, None
        if failure == "conflict":
            self.state["reviewed"]["concurrent"] = 2
            raise watch.WatchError("STATE_HTTP_409")
        if failure != "uncertain_absent":
            self.state = copy.deepcopy(state)
        if failure in ("uncertain_saved", "uncertain_absent"):
            raise watch.WatchError("STATE_NETWORK", True)


class Backend:
    def __init__(self, history, source):
        self.history, self.source = history, source
        self.calls, self.observation, self.error = [], None, None
        self.fixture_steps = []

    def prepare(self, run, attempt, now):
        return self.history.request, self.source, {"run_id": run, "run_attempt": attempt}

    def collect(self, record, anchor, now):
        phase = "admit" if record["status"] == "candidate_pending" else "stage" if record["status"] == "production_pending" else "activate"
        evidence = self.history.evidence(self.source, phase)
        return {"source": self.source, "evidence": evidence, "stage_run": 99001, "stage_attempt": 1,
                "stage_proof": {"feed_sha256": "b" * 64}, "production_identity": evidence["production_identity"]}

    def fixture_plan(self, record, facts):
        return {"fixture": "pinned"}, self.fixture_steps.pop(0) if self.fixture_steps else None

    def execute(self, action, record):
        self.calls.append((action, record["intent"]["id"]))
        if self.error:
            raise self.error
        return {"action": action, "effect": "accepted"}

    def reconcile(self, record):
        return self.observation

    apply_observation = staticmethod(controller.GitHubBackend.apply_observation)


class StateMachineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.history = History(cls.directory.name)
        cls.source = cls.history.source()

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def setUp(self):
        self.store = Store()
        self.backend = Backend(self.history, self.source)
        self.agent = controller.Controller(self.store, self.backend, self.history.config, clock=lambda: policy._time(NOW), controller_run="100")

    def test_plan_never_writes_or_dispatches(self):
        result = self.agent.plan(watch_run=1, watch_attempt=1)
        self.assertEqual(result["action"], "create_candidate")
        self.assertEqual(self.store.writes, 0)
        self.assertEqual(self.backend.calls, [])

    def test_intent_precedes_each_external_action(self):
        original = self.backend.execute
        def verify(action, record):
            saved = self.store.state[controller.STATE_FIELD]["records"][record["request_id"]]
            self.assertEqual(saved["intent"], record["intent"])
            self.assertEqual(saved["intent"]["status"], "pending")
            return original(action, record)
        self.backend.execute = verify
        self.agent.advance(watch_run=1, watch_attempt=1)
        self.assertEqual(len(self.backend.calls), 1)
        self.assertEqual(self.store.state["reviewed"], {"keep": 1})

    def test_known_cas_conflict_preserves_concurrent_watch_fields(self):
        self.store.failure = "conflict"
        self.agent.advance(watch_run=1, watch_attempt=1)
        self.assertEqual(self.store.state["reviewed"], {"keep": 1, "concurrent": 2})
        self.assertEqual(len(self.backend.calls), 1)

    def test_uncertain_intent_committed_is_read_reconciled_without_repeat(self):
        self.store.failure = "uncertain_saved"
        self.agent.advance(watch_run=1, watch_attempt=1)
        self.assertEqual(self.store.writes, 2)
        self.assertEqual(len(self.backend.calls), 1)

    def test_uncertain_intent_not_visible_never_executes(self):
        self.store.failure = "uncertain_absent"
        with self.assertRaisesRegex(controller.ControllerError, "AUTO_LEDGER_WRITE_OUTCOME_UNKNOWN"):
            self.agent.advance(watch_run=1, watch_attempt=1)
        self.assertEqual(self.store.writes, 1)
        self.assertEqual(self.backend.calls, [])

    def test_lost_external_response_never_retries_write(self):
        self.backend.error = controller.ControllerError("NETWORK", uncertain=True)
        with self.assertRaisesRegex(controller.ControllerError, "EXTERNAL_ACTION_OUTCOME_UNKNOWN"):
            self.agent.advance(watch_run=1, watch_attempt=1)
        with self.assertRaisesRegex(controller.ControllerError, "EXTERNAL_ACTION_OUTCOME_UNKNOWN"):
            self.agent.advance(watch_run=1, watch_attempt=1)
        self.assertEqual(len(self.backend.calls), 1)
        record = next(iter(self.store.state[controller.STATE_FIELD]["records"].values()))
        self.assertEqual(record["status"], "unknown")

    def test_unknown_record_racing_new_claim_freezes_lane_before_cas_write(self):
        proposed = self.agent.plan(watch_run=1, watch_attempt=1)["record"]
        unknown = copy.deepcopy(proposed)
        unknown["request"]["source_fingerprint"] = "c" * 64
        unknown["request_id"] = policy.request_id(unknown["request"], self.history.config)
        unknown["branch"] = controller.candidate_branch(unknown["request"], self.history.config)
        unknown["status"] = "unknown"
        unknown["intent"] = {"id": "d" * 32, "action": "create_candidate", "status": "unknown", "created_at": NOW, "controller_run": "1"}
        self.store.state[controller.STATE_FIELD] = {"schema": 1, "policy_sha256": policy.policy_digest(self.history.config),
                                                   "records": {unknown["request_id"]: unknown}, "published_anchor": None}
        with self.assertRaisesRegex(controller.ControllerError, "MULTIPLE_ACTIVE_RELEASES"):
            controller._cas(self.store, self.history.config, proposed["request_id"], None, proposed)
        self.assertEqual(self.store.writes, 0)
        self.assertEqual(self.backend.calls, [])

    def test_late_readonly_confirmation_can_resolve_unknown_without_repeating(self):
        self.backend.error = controller.ControllerError("NETWORK", uncertain=True)
        with self.assertRaises(controller.ControllerError):
            self.agent.advance(watch_run=1, watch_attempt=1)
        self.backend.observation = {"action": "create_candidate", "effect": "accepted"}
        result = self.agent.advance()
        self.assertEqual(result["status"], "reconciled")
        self.assertEqual(len(self.backend.calls), 1)

    def test_full_lifecycle_retains_fixture_before_activation_and_updates_only_published(self):
        self.backend.fixture_steps = ["retain_fixture_release", "retain_fixture_asset", None]
        with mock.patch.object(policy, "activation_window_allowed", return_value=True):
            actions = []
            for index in range(6):
                result = self.agent.advance(watch_run=1, watch_attempt=1)
                actions.append(result["action"])
            self.assertEqual(actions, ["create_candidate", "promote", "stage", "retain_fixture_release", "retain_fixture_asset", "activate"])
            self.assertIsNone(self.store.state[controller.STATE_FIELD]["published_anchor"])
            self.backend.observation = {"action": "activate", "effect": "published", "published_anchor": {"source_sha": self.history.request["head_sha"]}}
            result = self.agent.advance()
        self.assertEqual(result["state"], "published")
        self.assertEqual(self.store.state[controller.STATE_FIELD]["published_anchor"]["source_sha"], self.history.request["head_sha"])
        self.assertEqual(self.history.config["initial_installed_anchor"]["fork_build"], 40011)

    def test_daytime_ready_release_has_no_activation_action(self):
        with mock.patch.object(policy, "activation_window_allowed", return_value=False):
            for index in range(3):
                self.agent.advance(watch_run=1, watch_attempt=1)
            result = self.agent.advance()
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(len(self.backend.calls), 3)

    def test_deferral_is_retried_only_after_confirmed_no_mutation_result(self):
        with mock.patch.object(policy, "activation_window_allowed", return_value=True):
            for index in range(4):
                self.agent.advance(watch_run=1, watch_attempt=1)
            first = self.backend.calls[-1][1]
            self.backend.observation = {"action": "activate", "effect": "deferred"}
            self.agent.advance()
            self.backend.observation = None
            self.agent.advance()
        self.assertEqual(self.backend.calls[-1][0], "activate")
        self.assertNotEqual(first, self.backend.calls[-1][1])

    def test_waiting_run_does_not_repeat_dispatch(self):
        with mock.patch.object(policy, "activation_window_allowed", return_value=True):
            for index in range(4):
                self.agent.advance(watch_run=1, watch_attempt=1)
            self.backend.observation = {"waiting": True}
            result = self.agent.advance()
        self.assertEqual(result["status"], "waiting")
        self.assertEqual(len(self.backend.calls), 4)

    def test_bad_feature_proof_prevents_promotion(self):
        self.agent.advance(watch_run=1, watch_attempt=1)
        original = self.backend.collect
        def missing(*args):
            result = original(*args)
            result["evidence"]["checks"].pop("fork_features")
            return result
        self.backend.collect = missing
        with self.assertRaises(policy.PolicyError):
            self.agent.advance()
        self.assertEqual(len(self.backend.calls), 1)


class ProofTests(unittest.TestCase):
    def test_manual_baseline_export_is_readonly_and_needs_no_auto_activation(self):
        store, config = Store(), policy.load_policy()
        head = "a" * 40
        env = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "GITHUB_REPOSITORY": controller.REPOSITORY,
               "GITHUB_REF": "refs/heads/" + controller.RELEASE_BRANCH, "GITHUB_WORKFLOW_REF": controller.REPOSITORY + "/" + controller.PUBLISH_WORKFLOW + "@refs/heads/" + controller.RELEASE_BRANCH,
               "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ID": "999", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": head}
        run = {"id": 999, "run_number": 1, "run_attempt": 1, "head_sha": head, "head_branch": controller.RELEASE_BRANCH,
               "path": controller.PUBLISH_WORKFLOW, "event": "workflow_dispatch", "status": "in_progress", "conclusion": None,
               "repository": {"full_name": controller.REPOSITORY}, "head_repository": {"full_name": controller.REPOSITORY}}
        calls = []
        backend = SimpleNamespace(api=lambda path: calls.append(path) or run, ref=lambda branch: head,
                                  runtime_baseline=lambda anchor: {"schema": 1, "anchors": [{"id": "fixture"}]})
        with mock.patch.object(policy, "ZoneInfo", side_effect=policy.ZoneInfoNotFoundError("missing")):
            value = controller.export_baseline(store, backend, config, env=env)
        self.assertEqual(value, {"schema": 1, "anchors": [{"id": "fixture"}]})
        self.assertEqual(calls, [f"repos/{controller.REPOSITORY}/actions/runs/999/attempts/1"])
        self.assertEqual(store.writes, 0)
        self.assertNotIn("publication_allowed", value)

    def test_manual_baseline_rejects_partial_ids_and_untrusted_context(self):
        store, config = Store(), policy.load_policy()
        head = "a" * 40
        env = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "GITHUB_REPOSITORY": controller.REPOSITORY,
               "GITHUB_REF": "refs/heads/" + controller.RELEASE_BRANCH, "GITHUB_WORKFLOW_REF": controller.REPOSITORY + "/" + controller.PUBLISH_WORKFLOW + "@refs/heads/" + controller.RELEASE_BRANCH,
               "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ID": "999", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": head}
        backend = SimpleNamespace(api=lambda path: self.fail("Untrusted context reached API"))
        for request_id, intent_id in (("e" * 64, None), (None, "f" * 32), ("", "")):
            with self.subTest(request_id=request_id, intent_id=intent_id), self.assertRaisesRegex(controller.ControllerError, "PARTIAL_AUTOMATIC_IDENTITY"):
                controller.export_baseline(store, backend, config, request_id=request_id, intent_id=intent_id, env=env)
        for field, value in (("GITHUB_ACTIONS", "false"), ("RUNNER_ENVIRONMENT", "self-hosted"), ("GITHUB_REPOSITORY", "other/repo"),
                             ("GITHUB_REF", "refs/heads/codex/candidate/fake"), ("GITHUB_WORKFLOW_REF", "other.yml"),
                             ("GITHUB_EVENT_NAME", "push"), ("GITHUB_RUN_ID", "0"), ("GITHUB_RUN_ATTEMPT", "0")):
            with self.subTest(field=field), self.assertRaisesRegex(controller.ControllerError, "TRUSTED_MANUAL_PUBLISHER_CONTEXT"):
                controller.export_baseline(store, backend, config, env=dict(env, **{field: value}))
        self.assertEqual(store.writes, 0)

    def test_manual_baseline_checks_live_run_attempt_status_and_protected_head(self):
        store, config = Store(), policy.load_policy()
        head = "a" * 40
        env = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "GITHUB_REPOSITORY": controller.REPOSITORY,
               "GITHUB_REF": "refs/heads/" + controller.RELEASE_BRANCH, "GITHUB_WORKFLOW_REF": controller.REPOSITORY + "/" + controller.PUBLISH_WORKFLOW + "@refs/heads/" + controller.RELEASE_BRANCH,
               "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ID": "999", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": head}
        run = {"id": 999, "run_number": 1, "run_attempt": 1, "head_sha": head, "head_branch": controller.RELEASE_BRANCH,
               "path": controller.PUBLISH_WORKFLOW, "event": "workflow_dispatch", "status": "in_progress", "conclusion": None,
               "repository": {"full_name": controller.REPOSITORY}, "head_repository": {"full_name": controller.REPOSITORY}}
        for field, value in (("id", 1000), ("run_attempt", 2), ("status", "completed"), ("head_sha", "b" * 40),
                             ("path", controller.BUILD_WORKFLOW), ("event", "push")):
            changed = dict(run, **{field: value})
            if field == "status":
                changed["conclusion"] = "success"
            backend = SimpleNamespace(api=lambda path: changed, ref=lambda branch: head)
            with self.subTest(field=field), self.assertRaises(controller.ControllerError):
                controller.export_baseline(store, backend, config, env=env)
        backend = SimpleNamespace(api=lambda path: run, ref=lambda branch: "b" * 40)
        with self.assertRaisesRegex(controller.ControllerError, "CURRENT_MANUAL_PUBLISHER_HEAD_CHANGED"):
            controller.export_baseline(store, backend, config, env=env)

    def test_publisher_baseline_context_does_not_require_windows_iana_database(self):
        with tempfile.TemporaryDirectory() as temporary:
            history = History(temporary)
            store, backend = Store(), Backend(history, history.source())
            agent = controller.Controller(store, backend, history.config, clock=lambda: policy._time(NOW))
            with mock.patch.object(policy, "activation_window_allowed", return_value=True):
                for _ in range(4):
                    agent.advance(watch_run=1, watch_attempt=1)
            record = next(iter(store.state[controller.STATE_FIELD]["records"].values()))
            context = {"GITHUB_REPOSITORY": controller.REPOSITORY, "GITHUB_REF": "refs/heads/" + controller.RELEASE_BRANCH,
                       "GITHUB_WORKFLOW_REF": controller.REPOSITORY + "/" + controller.PUBLISH_WORKFLOW + "@refs/heads/" + controller.RELEASE_BRANCH,
                       "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ID": "999",
                       "TELEGRAM_AUTO_PUBLISH_ENABLED": "true", "TELEGRAM_AUTO_PUBLISH_POLICY_SHA256": policy.policy_digest(history.config)}
            transport = SimpleNamespace(publisher_run=lambda record, mode: {"id": 999}, ref=lambda branch: history.request["head_sha"])
            with mock.patch.object(policy, "ZoneInfo", side_effect=policy.ZoneInfoNotFoundError("missing")):
                found = controller.publisher_record(store, transport, history.config, request_id=record["request_id"],
                                                    intent_id=record["intent"]["id"], phase="activate", env=context)
            self.assertEqual(found["request_id"], record["request_id"])
            self.assertNotIn("publication_allowed", found)

    def test_retained_chain_keeps_intermediate_clients_and_bounds_capacity(self):
        def anchor(n):
            return {"id": f"v7.5.{n}-b{40000+n}", "version": f"7.5.{n}", "fork_build": 40000 + n,
                    "source_commit": f"{n:040x}"}
        records = [{"status": "published", "request": {"head_sha": anchor(n)["source_commit"], "tag": "v" + anchor(n)["version"]},
                    "verifier_fixture": anchor(n)} for n in range(2, 4)]
        result = controller.retained_anchors([anchor(1)], records)
        self.assertEqual([a["id"] for a in result], [anchor(n)["id"] for n in range(1, 4)])
        for n in range(4, 34):
            records.append({"status": "published", "request": {"head_sha": anchor(n)["source_commit"], "tag": "v" + anchor(n)["version"]},
                            "verifier_fixture": anchor(n)})
        with self.assertRaisesRegex(controller.ControllerError, "CAPACITY_REQUIRES_MAINTENANCE"):
            controller.retained_anchors([anchor(1)], records)

    def test_notification_fallback_deduplicates_across_half_hour_runs(self):
        store, keys = Store(), []
        def deliver(http, store, state, key, title, message, url):
            keys.append(key)
            return True
        with mock.patch.object(watch, "deliver", side_effect=deliver):
            for run in ("1", "2"):
                controller.notify_failure(None, store, code="PROOF_MISSING", run_id=run,
                                          source_sha="a" * 40, policy_sha256="b" * 64)
        self.assertEqual(keys[0], keys[1])

    def test_isolated_commit_ignores_local_external_merge_driver(self):
        with tempfile.TemporaryDirectory() as temporary:
            history = History(temporary)
            history.official_change("Telegram/SourceFiles/ui/quiet.cpp", "int quiet = 9;\n")
            sentinel = Path(temporary) / "DRIVER_EXECUTED"
            history.git("config", "merge.fixture-driver.driver", "touch " + sentinel.as_posix())
            backend = controller.GitHubBackend.__new__(controller.GitHubBackend)
            backend.repo = history.repo
            with self.assertRaisesRegex(controller.ControllerError, "CLEAN_MERGE_REQUIRED"):
                backend.clean_commit(history.base, history.upstream, "v7.5.2", "2026-12-01T00:00:00Z", "a" * 64)
            self.assertFalse(sentinel.exists())

    def test_isolated_commit_is_deterministic_and_matches_policy_merge_tree(self):
        with tempfile.TemporaryDirectory() as temporary:
            history = History(temporary)
            backend = controller.GitHubBackend.__new__(controller.GitHubBackend)
            backend.repo = history.repo
            shas = [backend.clean_commit(history.base, history.upstream, "v7.5.2", "2026-12-01T00:00:00Z", "a" * 64) for _ in range(2)]
            self.assertEqual(shas[0], shas[1])
            history.request["head_sha"] = shas[0]
            self.assertEqual(history.source()["merge_tree"], history.git("rev-parse", shas[0] + "^{tree}"))


class BackendIntegrationTests(unittest.TestCase):
    """Use the real backend and real Git/CI admission/artifact validators.

    Only remote HTTP/ZIP transport and the fact of hosted native execution are
    fixture inputs. The separate hosted run remains required for GUI behavior.
    """
    def test_two_publications_keep_installed_and_intermediate_verifier_chain(self):
        import auto_publish_evidence
        import test_auto_publish_evidence as fixtures
        with tempfile.TemporaryDirectory() as temporary:
            history = History(temporary)
            config = history.config
            store = Store()
            real = controller.GitHubBackend(history.repo, config)
            ci = real.ci
            original_root = controller.ROOT
            original_git = controller.preparation._git
            remote = {controller.RELEASE_BRANCH: history.base}
            release_fixtures = {}
            all_runs, artifacts, raw_artifacts, jobs = {}, {}, {}, {}
            state = {"round": 1, "counter": 51, "source": None, "stage": None, "published": None}
            seed = {"id": "v7.5.1-b40011", "version": "7.5.1", "fork_build": 40011,
                    "source_commit": history.base, "source_run": 40, "native_checks": 16,
                    "artifact": {"id": 40, "name": "fork-update-verifier-40", "bytes": 100, "sha256": "a" * 64},
                    "fixture": {"release_tag": "autopublish-compatibility-seed", "asset_name": "seed.zip"},
                    "files": [{"name": "test_fork_update.exe", "bytes": 1000, "sha256": config["initial_installed_anchor"]["verifier_sha256"]}]}
            baseline = {"schema": 1, "repository": controller.REPOSITORY, "contract": "native-feed-envelope-extraction-v1",
                        "installed_anchor": seed["id"], "published_anchor": seed["id"], "anchors": [seed]}
            (history.repo / ".github/installed-update-baseline.json").write_text(json.dumps(baseline), encoding="utf-8")
            (history.repo / ".github/release-watch-config.json").write_bytes((original_root / ".github/release-watch-config.json").read_bytes())
            state["published"] = {"source_sha": history.base, "tag": "v7.5.1", "fork_build": 40011, "manifest_sha256": "b" * 64}

            def register(run, name, filename, value):
                raw = io.BytesIO()
                with zipfile.ZipFile(raw, "w") as archive:
                    archive.writestr(filename, json.dumps(value).encode())
                data = raw.getvalue()
                metadata = {"id": len(raw_artifacts) + 1, "name": name, "expired": False, "size_in_bytes": len(data),
                            "digest": "sha256:" + hashlib.sha256(data).hexdigest(), "workflow_run": {"head_sha": run["head_sha"]}}
                artifacts.setdefault(run["id"], []).append(metadata)
                raw_artifacts[metadata["id"]] = data
                return metadata

            def run(number, head, branch, path, event="push", title=None):
                value = {"id": number, "run_number": number, "run_attempt": 1, "head_sha": head, "head_branch": branch,
                         "path": path, "event": event, "repository": {"full_name": controller.REPOSITORY},
                         "head_repository": {"full_name": controller.REPOSITORY}, "status": "completed", "conclusion": "success",
                         "workflow_id": 7, "display_title": title or "fixture"}
                all_runs[number] = value
                return value

            def job(name, head, steps=()):
                return {"name": name, "status": "completed", "conclusion": "success", "head_sha": head, "labels": ["windows-2022"],
                        "steps": [{"name": step, "status": "completed", "conclusion": "success"} for step in steps]}

            def artifact(run, name, filename):
                metadata = real.artifact_meta(run, name)
                return controller.small_json_archive(raw_artifacts[metadata["id"]], metadata, filename)

            def api(path):
                if path.endswith("/actions/workflows/no-stories-windows.yml"):
                    return {"id": 7, "path": controller.BUILD_WORKFLOW}
                if "/jobs" in path:
                    number = int(path.split("/actions/runs/")[1].split("/")[0])
                    return {"total_count": len(jobs[number]), "jobs": jobs[number]}
                if "/artifacts?" in path:
                    number = int(path.split("/actions/runs/")[1].split("/")[0])
                    values = artifacts.get(number, [])
                    return {"total_count": len(values), "artifacts": values}
                if "/runs?" in path or "/actions/runs?" in path:
                    head = path.split("head_sha=")[1].split("&")[0] if "head_sha=" in path else None
                    values = [r for r in all_runs.values() if head is None or r["head_sha"] == head]
                    return {"total_count": len(values), "workflow_runs": values}
                if "/actions/runs/" in path:
                    number = int(path.split("/actions/runs/")[1].split("/")[0])
                    return all_runs[number]
                if "/releases/tags/" in path:
                    return {"published_at": "2026-12-01T00:00:00Z"}
                raise AssertionError("Unexpected fixture API route: " + path)

            def download(path):
                number = int(path.split("/actions/artifacts/")[1].split("/")[0])
                return raw_artifacts[number]

            real.api, real.artifact = api, artifact
            real.ref = lambda branch: remote.get(branch)
            real.ensure = lambda *a, **k: None  # All real fixture Git objects already exist.
            real.official = lambda req: {"repository": config["upstream_repository"], "tag": req["tag"], "sha": req["upstream_sha"],
                                         "published_at": req["published_at"], "fingerprint": req["source_fingerprint"],
                                         "draft": False, "prerelease": False, "complete": True}
            def published(expected=None):
                if expected is not None:
                    self.assertEqual(expected, state["published"])
                return copy.deepcopy(state["published"])
            real.published = published
            real.ci = SimpleNamespace(require_validation=lambda head: ci.require_validation(head, request=api, download=download),
                                      verify_checkout=ci.verify_checkout)
            real.publisher.find_release = lambda tag: release_fixtures.get(tag)
            real.compatibility.fixture_asset = lambda anchor: {"id": 1, "digest": "sha256:" + anchor["artifact"]["sha256"]}
            real.verifier_bytes = lambda run, metadata: raw_artifacts[metadata["id"]]

            def candidate_ready(head, branch):
                number = 100 + state["round"] * 10
                candidate = run(number, head, branch, controller.BUILD_WORKFLOW)
                native_steps = {"Build Windows x64 Release", "Package isolated portable and installer",
                                "Check candidate package identity and isolated startup", "Retain verification packages and startup evidence",
                                "Exercise actual fork features in an offline synthetic profile", "Retain actual fork feature evidence"}
                jobs[number] = [job(n, head, native_steps if n == "candidate-checks / Windows compiler" else ())
                                for n in ("pipeline", "regression-models", "Windows validation", "candidate-checks / regression-models", "candidate-checks / Windows compiler")]
                plan = {"schema": 1, "repository": controller.REPOSITORY, **ci.source_plan(history.repo, state["base"], head),
                        "run_id": number, "event": "push"}
                register(candidate, "validation-plan", "validation-plan.json", plan)
                suffix = f"{number}-1"
                startup = {"schema": 1, "status": "passed", "expected_commit": head, "scope": "isolated-startup-smoke",
                           "checks": {name: True for name in ("archive_checksum", "safe_paths", "no_account_data", "manifest_identity",
                                                               "executables_hashes", "executables_amd64", "portable_marker", "archive_crc")},
                           "launch": {"performed": True, "requested": True, "survived_seconds": 10,
                                      "owned_process_stopped": True, "task_directory_removed": True},
                           "package": {"commit": head, "build_kind": "verification", "platform": "windows-x64", "version": state["tag"][1:], "sha256": "c" * 64}}
                register(candidate, "no-stories-candidate-startup-" + suffix, "verification-startup.json", startup)
                register(candidate, "no-stories-candidate-verification-" + suffix, "package-fixture.json", {"fixture": True})
                features = {"schema": 1, "kind": "telegram-fork-feature-acceptance", "status": "passed", "repository": controller.REPOSITORY,
                            "source_commit": head, "producer": {"run_id": number, "run_attempt": 1, "workflow_sha": head},
                            "executable_sha256": "d" * 64, "isolated_profile": True, "network_denial_verified": True,
                            "cases": {n: "passed" for n in controller.GUI_CASES}, "negative_controls": {n: "detected" for n in controller.GUI_NEGATIVE_CONTROLS}}
                register(candidate, "fork-feature-acceptance-" + suffix, "fork-feature-acceptance.json", features)

            def production_ready(head):
                number = state["counter"]
                production = run(number, head, controller.RELEASE_BRANCH, controller.BUILD_WORKFLOW)
                jobs[number] = [job("Windows production", head, {"Build Windows x64 Release", "Authenticate production packages and emit source receipt", "Retain small production receipt"}),
                                job("regression-models", head), job("Windows validation", head)]
                folder = Path(temporary) / f"production-{number}"
                folder.mkdir()
                with mock.patch.object(fixtures, "COMMIT", head):
                    fixtures.package(folder, number * 1000 + 10, version=state["tag"][1:])
                    fixtures.package(folder, number * 1000 + 11, version=state["tag"][1:])
                verifier = Path(temporary) / f"verifier-{number}.exe"
                verifier.write_bytes(fixtures.pe(number * 1000 + 11))
                env = dict(fixtures.ENV, GITHUB_RUN_ID=str(number), GITHUB_RUN_NUMBER=str(number), GITHUB_SHA=head)
                report = auto_publish_evidence.validate_production(folder, head, env=env, verifier=verifier)
                register(production, f"auto-production-{number}-1", "auto-production.json", report)
                register(production, report["packages_artifact_name"], "package-fixture.json", {"fixture": True})
                zipped = io.BytesIO()
                with zipfile.ZipFile(zipped, "w") as archive:
                    archive.writestr("test_fork_update.exe", verifier.read_bytes())
                raw = zipped.getvalue()
                metadata = {"id": len(raw_artifacts) + 1, "name": report["verifier_artifact_name"], "expired": False,
                            "size_in_bytes": len(raw), "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "workflow_run": {"head_sha": head}}
                artifacts[number].append(metadata)
                raw_artifacts[metadata["id"]] = raw

            def git(repo, *args, **kwargs):
                if args and args[0] == "push":
                    head, target = args[-1].split(":refs/heads/")
                    remote[target] = head
                    state["source"] = head
                    if target == controller.RELEASE_BRANCH:
                        production_ready(head)
                    else:
                        candidate_ready(head, target)
                    return 0, b"accepted\n"
                return original_git(repo, *args, **kwargs)

            class Transport:
                def json(transport, service, url, headers, payload, method):
                    self.assertEqual(headers.get("Authorization"), "Bearer fixture-app-token")
                    release_fixtures[payload["tag_name"]] = {"id": len(release_fixtures) + 1, **payload, "assets": []}
                    return release_fixtures[payload["tag_name"]], {}
                def request(transport, service, url, headers=None, data=None, method="GET", limit=None):
                    if "uploads.github.com" in url:
                        self.assertEqual(headers.get("Authorization"), "Bearer fixture-app-token")
                        release_id = int(url.split("/releases/")[1].split("/")[0])
                        selected = next(r for r in release_fixtures.values() if r["id"] == release_id)
                        selected["assets"].append({"name": url.split("?name=")[1], "id": 1, "size": len(data), "state": "uploaded", "digest": "sha256:" + hashlib.sha256(data).hexdigest()})
                        return b"{}", {}
                    self.assertEqual(url, f"https://api.github.com/repos/{controller.REPOSITORY}/actions/workflows/publish-fork-update.yml/dispatches")
                    self.assertEqual(method, "POST")
                    self.assertEqual(headers.get("Authorization"), "Bearer fixture-dispatch-token")
                    self.assertNotIn("fixture-app-token", json.dumps(headers))
                    self.assertEqual(json.loads(data)["ref"], controller.RELEASE_BRANCH)
                    inputs = json.loads(data)["inputs"]
                    number = 200 + len([r for r in all_runs.values() if r["path"] == controller.PUBLISH_WORKFLOW])
                    title = f"Auto fork update {inputs['auto_request_id']} {inputs['auto_intent_id']} {inputs['mode']}"
                    publication = run(number, state["source"], controller.RELEASE_BRANCH, controller.PUBLISH_WORKFLOW, "workflow_dispatch", title)
                    jobs[number] = [job(name, state["source"]) for name in ("sign", "verify-windows", "publish")]
                    if inputs["mode"] == "stage":
                        runtime = real.runtime_baseline(store.state[controller.STATE_FIELD]["published_anchor"])
                        pins = [{"anchor": a["id"], "source_commit": a["source_commit"], "verifier_sha256": next(f["sha256"] for f in a["files"] if f["name"] == "test_fork_update.exe"),
                                 "native_checks": 16, "status": "passed"} for a in runtime["anchors"]]
                        report = {"schema": 1, "kind": "telegram-auto-publication-stage", "repository": controller.REPOSITORY,
                                  "auto_request_id": inputs["auto_request_id"], "auto_intent_id": inputs["auto_intent_id"], "source_run": int(inputs["source_run"]),
                                  "source_commit": state["source"], "producer": {"run_id": number, "run_attempt": 1, "workflow_sha": state["source"]},
                                  "policy_sha256": policy.policy_digest(config), "fork_build": int(inputs["fork_build"]),
                                  "signed_release_sha256": "e" * 64, "feed_sha256": "f" * 64,
                                  "signature_native": {"status": "passed", "checks": 16},
                                  "installed_client": {"status": "passed", "baseline_sha256": hashlib.sha256(real.baseline_bytes(runtime)).hexdigest(), "anchors": pins}}
                        register(publication, "auto-publication-stage-1", "auto-stage.json", report)
                    else:
                        result = {"schema": 1, "kind": "telegram-auto-publication-result", "repository": controller.REPOSITORY,
                                  "source_commit": state["source"], "auto_request_id": inputs["auto_request_id"], "auto_intent_id": inputs["auto_intent_id"],
                                  "producer": {"run_id": number, "run_attempt": 1, "workflow_sha": state["source"]}, "policy_sha256": policy.policy_digest(config),
                                  "signed_release_sha256": "e" * 64, "status": "published", "mutated": True}
                        register(publication, "auto-publication-result-1", "auto-publication-result.json", result)
                        state["published"] = {"source_sha": state["source"], "tag": state["tag"], "fork_build": int(inputs["fork_build"]), "manifest_sha256": "f" * 64}
                    return b"", {}

            real.http = Transport()
            resolver = lambda tag, published_at: state["old"] if tag == state["old_tag"] else state["new"]
            agent = controller.Controller(store, real, config, clock=lambda: policy._time(NOW), controller_run="500")
            fixture_environment = controller.preparation._git_env()
            fixture_environment.update(GITHUB_TOKEN="fixture-app-token", GH_TOKEN="fixture-app-token",
                                       TELEGRAM_PUBLICATION_DISPATCH_TOKEN="fixture-dispatch-token")
            with mock.patch.object(controller, "ROOT", history.repo), mock.patch.object(watch, "Store", return_value=store), \
                 mock.patch.object(controller.os, "environ", fixture_environment), \
                 mock.patch.object(watch, "gh_headers", return_value={"Authorization": "Bearer fixture-app-token"}), \
                 mock.patch.object(controller.preparation, "_git", side_effect=git), \
                 mock.patch.object(controller.preparation, "resolve_upstream", side_effect=resolver), \
                 mock.patch.object(policy, "activation_window_allowed", return_value=True):
                for round_number in (1, 2):
                    state.update(round=round_number, counter=50 + round_number, base=remote[controller.RELEASE_BRANCH],
                                 old=history.old if round_number == 1 else history.upstream,
                                 old_tag="v7.5.1" if round_number == 1 else "v7.5.2", tag=f"v7.5.{round_number+1}")
                    if round_number == 2:
                        history.git("checkout", "--detach", history.upstream)
                        history.write("Telegram/build/version", __import__("test_auto_publish_policy").version("v7.5.3"))
                        history.write("Telegram/SourceFiles/ui/widget.cpp", "int upstream = 3;\n")
                        history.git("add", "--", "Telegram/build/version", "Telegram/SourceFiles/ui/widget.cpp")
                        history.git("commit", "-qm", "Official next patch")
                        history.upstream = history.git("rev-parse", "HEAD")
                    state["new"] = history.upstream
                    watch_run = run(300 + round_number, state["base"], controller.RELEASE_BRANCH, controller.WATCH_WORKFLOW, "schedule")
                    observation = {"id": "release:" + state["tag"], "tag": state["tag"], "fingerprint": "a" * 64,
                                   "published_at": "2026-12-06T03:00:00Z", "observed_at": NOW, "security": False, "complete": True,
                                   "important": True, "category": "stability", "summary_ru": "fixture", "reason_ru": "fixture"}
                    manifest = {"schema": 1, "kind": "telegram-fork-preparation", "repository": controller.REPOSITORY,
                                "base_sha": state["base"], "fork_tag": state["old_tag"], "generated_at": NOW, "source_status": "ok", "observations": [observation]}
                    register(watch_run, "preparation-manifest-1", "preparation-manifest.json", manifest)
                    actions = []
                    for _ in range(7):
                        result = agent.advance(watch_run=watch_run["id"], watch_attempt=1)
                        actions.append(result["action"])
                    self.assertEqual(actions[:6], ["create_candidate", "promote", "stage", "retain_fixture_release", "retain_fixture_asset", "activate"])
                    self.assertEqual(result["state"], "published")
                    runtime = real.runtime_baseline(store.state[controller.STATE_FIELD]["published_anchor"])
                    self.assertEqual(len(runtime["anchors"]), round_number + 1)
                    self.assertEqual(runtime["installed_anchor"], "v7.5.1-b40011")
                    self.assertEqual(runtime["published_anchor"], f"{state['tag']}-b{state['counter']*1000+11}")

    def test_digest_verified_before_json_and_extra_entries_rejected(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("proof.json", '{"schema":1}')
        raw = buffer.getvalue()
        metadata = {"expired": False, "digest": "sha256:" + hashlib.sha256(raw).hexdigest()}
        result, _ = controller.small_json_archive(raw, metadata, "proof.json")
        self.assertEqual(result, {"schema": 1})
        with self.assertRaisesRegex(controller.ControllerError, "DIGEST"):
            controller.small_json_archive(raw + b"tampered", metadata, "proof.json")
        with self.assertRaisesRegex(controller.ControllerError, "INVENTORY"):
            controller.small_json_archive(raw, metadata, "other.json")

    def test_skip_is_not_an_executed_step_even_when_job_green(self):
        job = {"name": "job", "status": "completed", "conclusion": "success", "head_sha": "a" * 40,
               "steps": [{"name": "required", "status": "completed", "conclusion": "skipped"}]}
        with self.assertRaisesRegex(controller.ControllerError, "STEP_NOT_EXECUTED"):
            controller.require_jobs([job], "a" * 40, {"job": {"required"}})

    def test_unknown_or_missing_feature_cases_cannot_pass(self):
        report = {"schema": 1, "kind": "telegram-fork-feature-acceptance", "status": "passed", "source_commit": "a" * 40,
                  "repository": controller.REPOSITORY, "isolated_profile": True, "network_denial_verified": True,
                  "producer": {"run_id": 1, "run_attempt": 1, "workflow_sha": "a" * 40}, "executable_sha256": "b" * 64,
                  "cases": {name: "passed" for name in controller.GUI_CASES},
                  "negative_controls": {name: "detected" for name in controller.GUI_NEGATIVE_CONTROLS}}
        run = {"id": 1, "run_attempt": 1, "head_sha": "a" * 40}
        controller.validate_features(report, {"head_sha": "a" * 40}, run)
        report["negative_controls"].pop("unmuted_attention")
        with self.assertRaisesRegex(controller.ControllerError, "NEGATIVE_CONTROLS"):
            controller.validate_features(report, {"head_sha": "a" * 40}, run)


class DispatchCredentialTests(unittest.TestCase):
    def setUp(self):
        self.backend = controller.GitHubBackend.__new__(controller.GitHubBackend)
        self.backend.http = mock.Mock()
        self.record = {"request": {"head_sha": "a" * 40}, "request_id": "b" * 64,
                       "intent": {"id": "c" * 32, "action": "stage", "status": "pending"},
                       "evidence": {"production_identity": {"run_id": 51001, "fork_build": 51011}},
                       "stage_run": 99001, "stage_attempt": 1}
        self.environment = {"GITHUB_TOKEN": "fixture-app-token", "GH_TOKEN": "fixture-app-token",
                            "TELEGRAM_PUBLICATION_DISPATCH_TOKEN": "fixture-dispatch-token"}

    def test_fixed_dispatch_uses_only_distinct_workflow_token_and_never_records_it(self):
        for action, mode in (("stage", "stage"), ("activate", "activate-existing")):
            self.backend.http.reset_mock()
            self.record["intent"]["action"] = action
            before = copy.deepcopy(self.record)
            with mock.patch.object(controller.os, "environ", self.environment), \
                 mock.patch.object(watch, "gh_headers", side_effect=AssertionError("Dispatch must not request App headers")):
                result = self.backend.execute(action, self.record)
            args = self.backend.http.request.call_args.args
            self.assertEqual(args[0], "AUTO_DISPATCH")
            self.assertEqual(args[1], f"https://api.github.com/repos/{controller.REPOSITORY}/actions/workflows/publish-fork-update.yml/dispatches")
            self.assertEqual(args[2]["Authorization"], "Bearer fixture-dispatch-token")
            self.assertNotIn("fixture-app-token", json.dumps(args[2]))
            payload = json.loads(args[3])
            self.assertEqual(payload["ref"], controller.RELEASE_BRANCH)
            self.assertEqual(payload["inputs"]["mode"], mode)
            self.assertEqual(payload["inputs"]["auto_request_id"], self.record["request_id"])
            self.assertEqual(payload["inputs"]["auto_intent_id"], self.record["intent"]["id"])
            self.assertEqual(args[4], "POST")
            self.assertEqual(self.record, before)
            self.assertNotIn("fixture-dispatch-token", json.dumps(self.record) + json.dumps(result))

    def test_missing_same_or_malformed_dispatch_token_blocks_post_without_app_fallback(self):
        for value in (None, "fixture-app-token", "", "bad\nheader"):
            self.backend.http.reset_mock()
            environment = dict(self.environment)
            if value is None:
                environment.pop("TELEGRAM_PUBLICATION_DISPATCH_TOKEN")
            else:
                environment["TELEGRAM_PUBLICATION_DISPATCH_TOKEN"] = value
            with self.subTest(value=value), mock.patch.object(controller.os, "environ", environment):
                with self.assertRaises(controller.ControllerError):
                    self.backend.execute("stage", self.record)
            self.backend.http.request.assert_not_called()
            self.backend.http.json.assert_not_called()

    def test_dispatch_requires_matching_pending_ledger_intent(self):
        for field, value in (("action", "activate"), ("status", "confirmed")):
            record = copy.deepcopy(self.record)
            record["intent"][field] = value
            with self.subTest(field=field), mock.patch.object(controller.os, "environ", self.environment):
                with self.assertRaisesRegex(controller.ControllerError, "PUBLICATION_DISPATCH_INTENT_REQUIRED"):
                    self.backend.execute("stage", record)
            self.backend.http.request.assert_not_called()

    def test_other_api_calls_continue_to_use_installation_token(self):
        self.backend.http.json.return_value = ({"ok": True}, {})
        with mock.patch.object(controller.os, "environ", self.environment):
            self.assertEqual(self.backend.api(f"repos/{controller.REPOSITORY}/actions/runs/1"), {"ok": True})
        self.assertEqual(self.backend.http.json.call_args.args[2]["Authorization"], "Bearer fixture-app-token")
        self.assertNotIn("fixture-dispatch-token", str(self.backend.http.json.call_args))


if __name__ == "__main__":
    unittest.main()
