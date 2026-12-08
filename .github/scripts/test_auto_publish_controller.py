"""Controller CAS/action histories, authenticated artifact and actual-proof bounds."""
import copy
import hashlib
import io
import json
import tempfile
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


if __name__ == "__main__":
    unittest.main()
