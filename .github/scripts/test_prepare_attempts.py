#!/usr/bin/env python3
"""Offline attempt-claim checks, including CAS races and uncertain writes."""

import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import prepare_attempts as claims
import release_watch as watch
import update_prepare as policy


RUN_ID = "123456789"
RUN_ATTEMPT = 1
CONFIG = {"schema": 1, "installed_tag": "v7.3.3", "model": watch.MODEL,
          "state_branch": "codex/release-watch-state", "max_model_calls": 6}


def request(base_sha="a" * 40, fingerprint="d" * 64):
    observation = {"id": "release:v7.5.2", "tag": "v7.5.2", "fingerprint": fingerprint,
                   "published_at": "2026-12-01T10:00:00Z", "observed_at": "2026-12-06T09:00:00Z",
                   "security": False, "complete": True, "important": True, "category": "login",
                   "summary_ru": "Исправление входа.", "reason_ru": "Подходит для подготовки."}
    return policy.bind_request(observation, base_sha=base_sha, upstream_sha="b" * 40)


def state():
    return {"schema": 1, "installed_tag": "v7.3.3", "reviewed": {"old": "fingerprint"},
            "outbox": {"existing": {"status": "unknown"}}, "failures": {},
            "preparations": policy.empty_queue()}


class MemoryStore:
    def __init__(self, value=None, save_effects=(), load_effects=()):
        self.state = copy.deepcopy(value if value is not None else state())
        self.save_effects = list(save_effects)
        self.load_effects = list(load_effects)
        self.saves = []
        self.loads = 0

    def load(self):
        self.loads += 1
        if self.load_effects:
            effect = self.load_effects.pop(0)
            if isinstance(effect, Exception):
                raise effect
            if effect is not None:
                return copy.deepcopy(effect)
        return copy.deepcopy(self.state)

    def save(self, value):
        self.saves.append(copy.deepcopy(value))
        if self.save_effects:
            effect = self.save_effects.pop(0)
            if isinstance(effect, Exception):
                raise effect
            if effect is not None:
                effect(self, value)
                return
        self.state = copy.deepcopy(value)


class ClaimTests(unittest.TestCase):
    def test_claim_is_durable_before_true_and_preserves_every_watch_subtree(self):
        original = state()
        store = MemoryStore(original)
        source = request()
        result = claims.claim(store, source, RUN_ID, RUN_ATTEMPT)
        self.assertTrue(result["claimed"])
        record = store.state[claims.STATE_FIELD][source["request_id"]]
        self.assertEqual(record["claim_id"], result["claim_id"])
        self.assertEqual(record["status"], "claimed")
        for key, value in original.items():
            self.assertEqual(store.state[key], value)
        self.assertEqual(original, state())
        self.assertFalse(result["publication_allowed"])
        self.assertFalse(result["promotion_allowed"])

    def test_repeated_identity_never_writes_or_relaunches_even_same_run_attempt(self):
        store = MemoryStore()
        source = request()
        first = claims.claim(store, source, RUN_ID, RUN_ATTEMPT)
        second = claims.claim(store, source, RUN_ID, RUN_ATTEMPT)
        third = claims.claim(store, source, "987654321", 2)
        self.assertTrue(first["claimed"])
        self.assertFalse(second["claimed"])
        self.assertFalse(third["claimed"])
        self.assertEqual(len(store.saves), 1)
        self.assertEqual(third["run_id"], RUN_ID)
        self.assertIn("/123456789/attempts/1", third["run_url"])

    def test_new_source_or_base_identity_may_claim_separately(self):
        store = MemoryStore()
        sources = [request(), request(base_sha="c" * 40), request(fingerprint="e" * 64)]
        self.assertTrue(all(claims.claim(store, value, RUN_ID, 1)["claimed"] for value in sources))
        self.assertEqual(len(store.state[claims.STATE_FIELD]), 3)

    def test_forged_request_rejected_before_any_state_read(self):
        source = request()
        source["base_sha"] = "c" * 40
        store = MemoryStore()
        with self.assertRaises(policy.PolicyError):
            claims.claim(store, source, RUN_ID, 1)
        self.assertEqual(store.loads, 0)
        self.assertEqual(store.saves, [])

    def test_run_metadata_invalid_before_state_read(self):
        for run_id, attempt in (("0", 1), ("../run", 1), (True, 1), (RUN_ID, True), (RUN_ID, 0), (RUN_ID, 10000)):
            with self.subTest(run_id=run_id, attempt=attempt):
                store = MemoryStore()
                with self.assertRaises(claims.ClaimError):
                    claims.claim(store, request(), run_id, attempt)
                self.assertEqual(store.loads, 0)

    def test_known_cas_conflict_reloads_once_and_preserves_concurrent_watch_write(self):
        def conflict(store, value):
            store.state["reviewed"]["concurrent"] = "new fingerprint"
            store.state["outbox"]["later"] = {"status": "sent"}
            raise watch.WatchError("STATE_HTTP_409")

        store = MemoryStore(save_effects=[conflict])
        result = claims.claim(store, request(), RUN_ID, 1)
        self.assertTrue(result["claimed"])
        self.assertEqual(store.loads, 2)
        self.assertEqual(len(store.saves), 2)
        self.assertEqual(store.state["reviewed"]["concurrent"], "new fingerprint")
        self.assertEqual(store.state["outbox"]["later"], {"status": "sent"})

    def test_cas_conflict_that_other_claim_won_does_not_retry_write(self):
        def another_claim(store, value):
            other = copy.deepcopy(value)
            record = other[claims.STATE_FIELD][request()["request_id"]]
            record.update(claim_id="f" * 32, run_id="987654321")
            store.state = other
            raise watch.WatchError("STATE_HTTP_409")

        store = MemoryStore(save_effects=[another_claim])
        result = claims.claim(store, request(), RUN_ID, 1)
        self.assertFalse(result["claimed"])
        self.assertEqual(result["run_id"], "987654321")
        self.assertEqual(store.loads, 2)
        self.assertEqual(len(store.saves), 1)

    def test_two_cas_rejections_are_bounded_and_fail_closed(self):
        store = MemoryStore(save_effects=[watch.WatchError("STATE_HTTP_409"), watch.WatchError("STATE_HTTP_409")])
        with self.assertRaisesRegex(claims.ClaimError, "PREPARATION_CLAIM_CONFLICT"):
            claims.claim(store, request(), RUN_ID, 1)
        self.assertEqual(store.loads, 2)
        self.assertEqual(len(store.saves), 2)

    def test_known_write_rejection_is_not_retried_or_reconciled(self):
        store = MemoryStore(save_effects=[watch.WatchError("STATE_HTTP_401")])
        with self.assertRaisesRegex(claims.ClaimError, "PREPARATION_CLAIM_WRITE_REJECTED"):
            claims.claim(store, request(), RUN_ID, 1)
        self.assertEqual(store.loads, 1)
        self.assertEqual(len(store.saves), 1)

    def test_uncertain_write_committed_own_nonce_is_read_verified_without_retry(self):
        def committed_but_unknown(store, value):
            store.state = copy.deepcopy(value)
            raise watch.WatchError("STATE_NETWORK", uncertain=True)

        store = MemoryStore(save_effects=[committed_but_unknown])
        result = claims.claim(store, request(), RUN_ID, 1)
        self.assertTrue(result["claimed"])
        self.assertEqual(result["reason"], "claim_verified_after_uncertain_write")
        self.assertEqual(store.loads, 2)
        self.assertEqual(len(store.saves), 1)

    def test_uncertain_other_nonce_in_same_run_is_not_our_permission_to_start(self):
        def another_invocation(store, value):
            store.state = copy.deepcopy(value)
            store.state[claims.STATE_FIELD][request()["request_id"]]["claim_id"] = "f" * 32
            raise watch.WatchError("STATE_HTTP_500", uncertain=True)

        store = MemoryStore(save_effects=[another_invocation])
        result = claims.claim(store, request(), RUN_ID, 1)
        self.assertFalse(result["claimed"])
        self.assertEqual(result["claim_id"], "f" * 32)
        self.assertEqual(len(store.saves), 1)

    def test_uncertain_absent_write_retains_identity_and_never_retries(self):
        store = MemoryStore(save_effects=[watch.WatchError("STATE_NETWORK", uncertain=True)])
        with self.assertRaisesRegex(claims.ClaimError, "PREPARATION_CLAIM_OUTCOME_UNKNOWN") as caught:
            claims.claim(store, request(), RUN_ID, 1)
        self.assertEqual(store.loads, 2)
        self.assertEqual(len(store.saves), 1)
        self.assertEqual(caught.exception.receipt["request_id"], request()["request_id"])
        self.assertEqual(caught.exception.receipt["status"], "unknown")
        self.assertFalse(caught.exception.receipt["claimed"])

    def test_uncertain_write_and_unavailable_read_remains_unknown(self):
        store = MemoryStore(save_effects=[watch.WatchError("STATE_SAVE_UNCONFIRMED", uncertain=True)],
                            load_effects=[None, watch.WatchError("STATE_HTTP_503")])
        with self.assertRaisesRegex(claims.ClaimError, "PREPARATION_CLAIM_OUTCOME_UNKNOWN"):
            claims.claim(store, request(), RUN_ID, 1)
        self.assertEqual(store.loads, 2)
        self.assertEqual(len(store.saves), 1)

    def test_corrupted_existing_record_is_never_overwritten(self):
        store = MemoryStore()
        claims.claim(store, request(), RUN_ID, 1)
        store.state[claims.STATE_FIELD][request()["request_id"]]["request_id"] = "f" * 64
        with self.assertRaises(claims.ClaimError):
            claims.claim(store, request(), RUN_ID, 1)
        self.assertEqual(len(store.saves), 1)

    def test_capacity_is_explicit_and_never_pruned(self):
        store = MemoryStore()
        for index in range(claims.MAX_RECORDS):
            source = request(base_sha=format(index + 1, "040x"))
            claims.claim(store, source, RUN_ID, 1)
        before = copy.deepcopy(store.state)
        with self.assertRaisesRegex(claims.ClaimError, "PREPARATION_ATTEMPT_CAPACITY"):
            claims.claim(store, request(base_sha="c" * 40), RUN_ID, 1)
        self.assertEqual(store.state, before)
        self.assertEqual(len(store.saves), claims.MAX_RECORDS)
        self.assertFalse(claims.claim(store, request(base_sha=format(1, "040x")), RUN_ID, 1)["claimed"])


class CliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="telegram-claim-test-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.request_path = self.root / "request.json"
        self.request_path.write_text(json.dumps(request()), encoding="utf-8")
        self.output = self.root / "receipt.json"
        self.github_output = self.root / "github-output"
        self.env = {"GITHUB_REPOSITORY": claims.REPOSITORY, "GITHUB_TOKEN": "fixture-github",
                    "GITHUB_RUN_ID": RUN_ID, "GITHUB_RUN_ATTEMPT": "1", "GITHUB_OUTPUT": str(self.github_output)}
        self.argv = ["claim", "--request", str(self.request_path), "--run-id", RUN_ID,
                     "--run-attempt", "1", "--output", str(self.output)]

    def test_cli_needs_only_github_token_and_emits_existing_run_on_replay(self):
        store = MemoryStore()
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(watch, "Store", return_value=store):
            with mock.patch.object(watch, "Http"), mock.patch.object(watch, "load_config", return_value=CONFIG):
                with mock.patch.object(watch, "classify") as model, mock.patch.object(watch, "pushover") as notify:
                    with mock.patch("sys.stdout", new_callable=io.StringIO):
                        self.assertEqual(claims.main(self.argv), 0)
                        self.assertEqual(claims.main(self.argv), 0)
        model.assert_not_called()
        notify.assert_not_called()
        self.assertEqual(len(store.saves), 1)
        self.assertFalse(json.loads(self.output.read_text())["claimed"])
        values = self.github_output.read_text()
        self.assertIn("claimed=true\n", values)
        self.assertIn("claimed=false\n", values)
        self.assertIn("claim_run_id=" + RUN_ID + "\n", values)

    def test_cli_run_context_mismatch_fails_before_state_or_model(self):
        with mock.patch.dict(os.environ, dict(self.env, GITHUB_RUN_ID="987654321"), clear=True):
            with mock.patch.object(watch, "Store") as store, mock.patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(claims.main(self.argv), 1)
        store.assert_not_called()
        self.assertEqual(json.loads(self.output.read_text())["error"], "PREPARATION_RUN_CONTEXT_MISMATCH")

    def test_cli_uncertain_write_retains_nonce_receipt_and_grants_no_output(self):
        store = MemoryStore(save_effects=[watch.WatchError("STATE_NETWORK", uncertain=True)])
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(watch, "Store", return_value=store):
            with mock.patch.object(watch, "Http"), mock.patch.object(watch, "load_config", return_value=CONFIG):
                with mock.patch("sys.stderr", new_callable=io.StringIO):
                    self.assertEqual(claims.main(self.argv), 1)
        evidence = json.loads(self.output.read_text())
        self.assertEqual(evidence["status"], "unknown")
        self.assertEqual(evidence["request_id"], request()["request_id"])
        self.assertRegex(evidence["claim_id"], r"^[0-9a-f]{32}$")
        self.assertFalse(self.github_output.exists())
        self.assertEqual(len(store.saves), 1)

    def test_cli_duplicate_json_fields_are_rejected_before_network(self):
        self.request_path.write_text('{"request_id":"a","request_id":"b"}', encoding="utf-8")
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(watch, "Store") as store:
            with mock.patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(claims.main(self.argv), 1)
        store.assert_not_called()


if __name__ == "__main__":
    unittest.main()
