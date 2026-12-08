"""Real Git trees + isolated HTTP fixtures for the one-time App push probe."""
import copy
import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

import auto_publish_operator_probe as probe
from test_auto_publish_policy import History, NOW


class FixtureAPI:
    def __init__(self, source, output):
        self.source, self.output = source, output
        self.refs = {probe.RELEASE_BRANCH: source}
        self.writes, self.scope = [], {"total_count": 1, "repositories": [{"full_name": probe.REPOSITORY}]}
        self.failure, self.commit_mismatch, self.pending = None, False, False
        self.ci = probe.trusted.trusted_module("operator_probe_test_ci", "ci.py")
        self.ci_document = self.ci_archive = None
        self.run = None

    def receipt(self):
        return json.loads(self.output.read_text())

    def get(self, path):
        if path.startswith("installation/repositories"):
            return self.scope
        if "/git/commits/" in path:
            receipt = self.receipt()
            return {"sha": receipt["probe_sha"], "tree": {"sha": receipt["probe_tree"]},
                    "parents": [{"sha": "b" * 40 if self.commit_mismatch else self.source}]}
        if path.endswith("/actions/workflows/no-stories-windows.yml"):
            return {"id": 7, "path": probe.trusted.BUILD_WORKFLOW}
        if "/runs?" in path:
            return {"total_count": 0 if self.pending else 1, "workflow_runs": [] if self.pending else [self.run]}
        if "/jobs?" in path:
            head = self.run["head_sha"]
            jobs = [{"name": name, "head_sha": head, "status": "completed", "conclusion": "success"}
                    for name in ("pipeline", "regression-models", "Windows validation", "candidate-checks / regression-models")]
            jobs.append({"name": "candidate-checks / Windows compiler", "head_sha": head, "status": "completed",
                         "conclusion": "skipped", "runner_id": 0, "runner_name": ""})
            return {"total_count": len(jobs), "jobs": jobs}
        if "/artifacts?" in path:
            return {"total_count": 1, "artifacts": [{"id": 1, "name": "validation-plan", "expired": False,
                    "size_in_bytes": len(self.ci_archive), "digest": "sha256:" + hashlib.sha256(self.ci_archive).hexdigest()}]}
        raise AssertionError("Unexpected read route")

    def ref(self, branch):
        return self.refs.get(branch)

    def write(self, path, payload, method="POST"):
        receipt = self.receipt()
        kind = "delete" if method == "DELETE" else path.rsplit("/", 1)[-1]
        self.writes.append((kind, copy.deepcopy(payload)))
        expected_status = "cleanup_intent" if method == "DELETE" else "ref_intent" if kind == "refs" else "object_intent"
        if receipt["status"] != expected_status:
            raise AssertionError("Write was not preceded by a persisted intent")
        if not receipt["token_scope_verified"]:
            raise AssertionError("Write occurred before token-scope proof")
        if self.failure == kind:
            raise probe.ProbeError("TEST_WRITE_OUTCOME_UNKNOWN", uncertain=True)
        if kind == "blobs":
            data = payload["content"].encode()
            return {"sha": hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()}
        if kind == "trees":
            if payload != {"base_tree": receipt["source_tree"], "tree": [{"path": receipt["document_path"], "mode": "100644", "type": "blob", "sha": receipt["document_blob"]}]}:
                raise AssertionError("Unexpected operative tree mutation")
            return {"sha": receipt["probe_tree"]}
        if kind == "commits":
            if payload["parents"] != [self.source] or payload["tree"] != receipt["probe_tree"]:
                raise AssertionError("Commit not bound to exact source parent/tree")
            return {"sha": receipt["probe_sha"]}
        if kind == "refs":
            if payload["ref"] != "refs/heads/" + receipt["branch"] or receipt["branch"] in self.refs:
                raise AssertionError("Ref creation was not create-only and task-owned")
            self.refs[receipt["branch"]] = payload["sha"]
            if self.failure == "ref_response":
                raise probe.ProbeError("TEST_REF_RESPONSE_LOST", uncertain=True)
            return {"ref": payload["ref"]}
        if method == "DELETE":
            if path != f"repos/{probe.REPOSITORY}/git/refs/heads/" + receipt["branch"] or receipt["ci"] is None:
                raise AssertionError("Attempted unowned cleanup or cleanup without actual admission")
            del self.refs[receipt["branch"]]
            if self.failure == "delete_response":
                raise probe.ProbeError("TEST_DELETE_RESPONSE_LOST", uncertain=True)
            return None
        raise AssertionError("Unexpected write operation")

    def admitted(self, head, branch, source, repo):
        # Exercise the production API.admitted and the unchanged existing
        # require_validation/read_manifest/verify_checkout implementation.
        source_plan = self.ci.source_plan(repo, source, head)
        self.ci_document = {"schema": 1, "repository": probe.REPOSITORY, "run_id": 987, "event": "push", **source_plan}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("validation-plan.json", json.dumps(self.ci_document))
        self.ci_archive = buffer.getvalue()
        self.run = {"id": 987, "run_number": 987, "run_attempt": 1, "workflow_id": 7, "head_sha": head, "head_branch": branch,
                    "event": "push", "path": probe.trusted.BUILD_WORKFLOW, "repository": {"full_name": probe.REPOSITORY},
                    "head_repository": {"full_name": probe.REPOSITORY}, "status": "completed", "conclusion": "success"}
        wrapped = probe.API.__new__(probe.API)
        wrapped.get = self.get
        wrapped.reader = SimpleNamespace(ci=SimpleNamespace(require_validation=lambda sha: self.ci.require_validation(sha, request=self.get,
                                                                                 download=lambda path: self.ci_archive),
                                                            verify_checkout=self.ci.verify_checkout))
        return probe.API.admitted(wrapped, head, branch, source, repo)

    def delete_owned(self, branch, expected_sha, repo):
        if self.failure == "cleanup_changed":
            self.refs[branch] = "e" * 40
        if self.ref(branch) != expected_sha:
            raise probe.ProbeError("TEST_OWNED_REF_LEASE_CHANGED")
        return self.write(f"repos/{probe.REPOSITORY}/git/refs/heads/" + branch, None, method="DELETE")


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.history = History(self.directory.name)
        self.history.git("checkout", "--detach", self.history.base)
        self.output = Path(self.directory.name) / "operator-probe.json"
        self.env = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "Linux",
                    "GITHUB_REPOSITORY": probe.REPOSITORY, "GITHUB_REF": "refs/heads/" + probe.RELEASE_BRANCH,
                    "GITHUB_WORKFLOW_REF": probe.REPOSITORY + "/" + probe.WORKFLOW + "@refs/heads/" + probe.RELEASE_BRANCH,
                    "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ID": "777", "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_SHA": self.history.base, "TELEGRAM_OPERATOR_PROBE": "true", "TELEGRAM_AUTO_PUBLISH_ENABLED": "false"}
        self.api = FixtureAPI(self.history.base, self.output)

    def run_probe(self, **kwargs):
        return probe.run_probe(self.api, self.output, env=self.env, repo=self.history.repo, now=NOW, **kwargs)

    def test_exact_fixed_doc_delta_real_push_admission_and_owned_cleanup(self):
        before = self.history.git("rev-parse", "HEAD^{tree}")
        result = self.run_probe()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["document_path"], "docs/operator-probes/777.md")
        self.assertEqual(result["ci"]["admission"], "success")
        self.assertEqual(self.api.ci_document["change_scope"], "docs")
        self.assertEqual(self.api.ci_document["changed_paths"], 1)
        self.assertIs(self.api.ci_document["native_required"], False)
        self.assertEqual([kind for kind, _ in self.api.writes], ["blobs", "trees", "commits", "refs", "delete"])
        self.assertEqual(self.api.refs, {probe.RELEASE_BRANCH: self.history.base})
        self.assertIs(result["cleanup"]["verified"], True)
        self.assertIs(result["promotion_allowed"], False)
        self.assertIs(result["publication_allowed"], False)
        self.assertEqual(before, self.history.git("rev-parse", "HEAD^{tree}"))

    def test_multirepository_or_unknown_installation_token_never_writes(self):
        self.api.scope = {"total_count": 2, "repositories": [{"full_name": probe.REPOSITORY}, {"full_name": "other/repo"}]}
        with self.assertRaisesRegex(probe.ProbeError, "TOKEN_MUST_EXPOSE_ONLY"):
            self.run_probe()
        self.assertEqual(self.api.writes, [])

    def test_unknown_blob_tree_or_commit_write_aborts_before_any_ref_without_retry(self):
        for failed, expected in (("blobs", ["blobs"]), ("trees", ["blobs", "trees"]), ("commits", ["blobs", "trees", "commits"])):
            with self.subTest(failed=failed):
                self.output.unlink(missing_ok=True)
                self.api.writes = []
                self.api.failure = failed
                with self.assertRaisesRegex(probe.ProbeError, "TEST_WRITE_OUTCOME_UNKNOWN"):
                    self.run_probe()
                self.assertEqual([kind for kind, _ in self.api.writes], expected)
                self.assertEqual(json.loads(self.output.read_text())["status"], "unknown")
                self.assertEqual(self.api.refs, {probe.RELEASE_BRANCH: self.history.base})

    def test_uncertain_ref_and_cleanup_responses_are_reconciled_get_only(self):
        for failed in ("ref_response", "delete_response"):
            with self.subTest(failed=failed):
                self.output.unlink(missing_ok=True)
                self.api.writes = []
                self.api.failure = failed
                self.assertEqual(self.run_probe()["status"], "complete")
                self.assertEqual([kind for kind, _ in self.api.writes].count("refs"), 1)
                self.assertEqual([kind for kind, _ in self.api.writes].count("delete"), 1)

    def test_remote_parent_or_operative_tree_mismatch_stops_before_ref(self):
        self.api.commit_mismatch = True
        with self.assertRaisesRegex(probe.ProbeError, "REMOTE_TREE_OR_PARENT"):
            self.run_probe()
        self.assertEqual([kind for kind, _ in self.api.writes], ["blobs", "trees", "commits"])

    def test_cleanup_changed_ref_is_not_deleted(self):
        self.api.failure = "cleanup_changed"
        with self.assertRaisesRegex(probe.ProbeError, "OWNED_REF_LEASE_CHANGED"):
            self.run_probe()
        self.assertFalse(any(kind == "delete" for kind, _ in self.api.writes))

    def test_real_cleanup_uses_exact_sha_lease_and_same_verified_token_without_arguments(self):
        api = probe.API.__new__(probe.API)
        branch, sha = "codex/candidate/operator-probe-777", "a" * 40
        with mock.patch.object(probe.os, "environ", {"GITHUB_TOKEN": "fixture-one-repo", "GH_TOKEN": "fixture-one-repo", "GITHUB_RUN_ID": "777"}), \
             mock.patch.object(probe.git_tools, "_git", return_value=(0, b"accepted")) as git:
            api.delete_owned(branch, sha, self.history.repo)
        self.assertIn("--force-with-lease=refs/heads/" + branch + ":" + sha, git.call_args.args)
        self.assertEqual(git.call_args.args[-1], ":refs/heads/" + branch)
        self.assertNotIn("fixture-one-repo", str(git.call_args))
        with mock.patch.object(probe.os, "environ", {"GITHUB_TOKEN": "fixture-one-repo", "GH_TOKEN": "different-fixture", "GITHUB_RUN_ID": "777"}), \
             mock.patch.object(probe.git_tools, "_git") as git:
            with self.assertRaisesRegex(probe.ProbeError, "TOKEN_CONTEXT_MISMATCH"):
                api.delete_owned(branch, sha, self.history.repo)
            git.assert_not_called()

    def test_timeout_preserves_owned_ref_and_safe_pending_receipt(self):
        self.api.pending = True
        clock = [0]
        waits = []
        def sleep(seconds):
            waits.append(seconds)
            clock[0] += seconds
        result = self.run_probe(sleep=sleep, monotonic=lambda: clock[0])
        self.assertEqual(result["status"], "pending")
        self.assertTrue(all(0 < wait <= 60 for wait in waits))
        self.assertLessEqual(sum(waits), 15 * 60)
        self.assertEqual(self.api.refs[result["branch"]], result["probe_sha"])
        self.assertFalse(any(kind == "delete" for kind, _ in self.api.writes))

    def test_repeat_invocation_or_attempt_is_rejected_without_writes(self):
        self.run_probe()
        before = len(self.api.writes)
        with self.assertRaisesRegex(probe.ProbeError, "RECEIPT_ALREADY_EXISTS"):
            self.run_probe()
        self.assertEqual(len(self.api.writes), before)
        self.output.unlink()
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        with self.assertRaisesRegex(probe.ProbeError, "FIRST_ATTEMPT"):
            self.run_probe()
        self.assertEqual(len(self.api.writes), before)

    def test_untrusted_context_or_changed_release_ref_has_no_effect(self):
        for field, value in (("GITHUB_EVENT_NAME", "schedule"), ("RUNNER_OS", "Windows"), ("RUNNER_ENVIRONMENT", "self-hosted"),
                             ("GITHUB_REPOSITORY", "other/repo"), ("GITHUB_REF", "refs/heads/codex/candidate/fake"),
                             ("GITHUB_WORKFLOW_REF", "other.yml"), ("TELEGRAM_OPERATOR_PROBE", "false"), ("GITHUB_SHA", "b" * 40),
                             ("TELEGRAM_AUTO_PUBLISH_ENABLED", "true"), ("TELEGRAM_AUTO_PUBLISH_ENABLED", None)):
            with self.subTest(field=field):
                old = self.env[field]
                self.env[field] = value
                with self.assertRaises((probe.ProbeError, probe.policy.PolicyError)):
                    self.run_probe()
                self.env[field] = old
                self.assertEqual(self.api.writes, [])
        value = self.env.pop("TELEGRAM_AUTO_PUBLISH_ENABLED")
        with self.assertRaisesRegex(probe.ProbeError, "FIRST_ATTEMPT_PROBE_CONTEXT"):
            self.run_probe()
        self.env["TELEGRAM_AUTO_PUBLISH_ENABLED"] = value
        self.api.refs[probe.RELEASE_BRANCH] = "b" * 40
        with self.assertRaisesRegex(probe.ProbeError, "SOURCE_OR_OWNED_REF"):
            self.run_probe()
        self.assertEqual(self.api.writes, [])


if __name__ == "__main__":
    unittest.main()
