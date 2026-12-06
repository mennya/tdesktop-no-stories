"""Admission regression fixtures for exact reusable-job API identities."""

import copy
import unittest

import ci
from test_ci_fastpath import FakeApi, HEAD


NATIVE_NAME = "candidate-checks / Windows compiler"
REGRESSION_NAME = "candidate-checks / regression-models"


def reusable_api(scope="native"):
    api = FakeApi(scope)
    next(job for job in api.records if job["name"] == "Windows compiler")["name"] = NATIVE_NAME
    api.records.append({"name": REGRESSION_NAME, "status": "completed",
                        "conclusion": "success", "head_sha": HEAD})
    return api


def require(api):
    return ci.require_validation(HEAD, request=api.request, download=api.download)


class ReusableAdmissionTests(unittest.TestCase):
    def test_exact_reusable_compiler_and_real_inner_regressions_pass(self):
        api = reusable_api()
        result = require(api)
        self.assertEqual(result["head_sha"], HEAD)
        self.assertTrue(result["validation_plan"]["native_required"])

    def test_legacy_checked_native_plan_remains_usable(self):
        self.assertEqual(require(FakeApi("native"))["head_sha"], HEAD)

    def test_exact_skipped_reusable_compiler_preserves_watch_fast_path(self):
        api = reusable_api("watch")
        self.assertFalse(require(api)["validation_plan"]["native_required"])

    def test_native_scope_requires_actual_successful_windows_compiler(self):
        changes = [{"conclusion": "skipped"}, {"conclusion": "failure"}, {"status": "in_progress"},
                   {"head_sha": "f" * 40}, {"labels": ["ubuntu-24.04"]}]
        for change in changes:
            api = reusable_api()
            next(job for job in api.records if job["name"] == NATIVE_NAME).update(change)
            with self.subTest(change=change), self.assertRaises(ci.ValidationError):
                require(api)

    def test_fake_prefix_suffix_or_case_cannot_replace_the_compiler(self):
        for name in ("untrusted / Windows compiler", "candidate-checks-fake / Windows compiler",
                     "candidate-checks / Windows compiler extra", "candidate-checks / windows compiler"):
            api = reusable_api()
            next(job for job in api.records if job["name"] == NATIVE_NAME)["name"] = name
            with self.subTest(name=name), self.assertRaises(ci.ValidationError):
                require(api)

    def test_wrappers_cannot_hide_missing_failed_skipped_or_foreign_inner_regressions(self):
        for change in (None, {"conclusion": "failure"}, {"conclusion": "skipped"}, {"head_sha": "f" * 40}):
            api = reusable_api()
            regression = next(job for job in api.records if job["name"] == REGRESSION_NAME)
            if change is None:
                api.records.remove(regression)
            else:
                regression.update(change)
            with self.subTest(change=change), self.assertRaises(ci.ValidationError):
                require(api)

    def test_duplicate_reusable_job_name_is_ambiguous(self):
        for name in (NATIVE_NAME, REGRESSION_NAME):
            api = reusable_api()
            api.records.append(copy.deepcopy(next(job for job in api.records if job["name"] == name)))
            with self.subTest(name=name), self.assertRaisesRegex(ci.ValidationError, "ambiguous"):
                require(api)

    def test_mixed_legacy_and_reusable_compilers_cannot_be_cherry_picked(self):
        api = reusable_api()
        compiler = copy.deepcopy(next(job for job in api.records if job["name"] == NATIVE_NAME))
        compiler["name"] = "Windows compiler"
        api.records.append(compiler)
        with self.assertRaisesRegex(ci.ValidationError, "ambiguous"):
            require(api)

    def test_reusable_regression_identity_cannot_be_mixed_with_legacy_compiler(self):
        api = FakeApi("native")
        api.records.append({"name": REGRESSION_NAME, "status": "completed",
                            "conclusion": "success", "head_sha": HEAD})
        with self.assertRaisesRegex(ci.ValidationError, "mixes legacy"):
            require(api)

    def test_skipped_compiler_cannot_allocate_a_windows_runner(self):
        api = reusable_api("watch")
        next(job for job in api.records if job["name"] == NATIVE_NAME)["runner_id"] = 42
        with self.assertRaisesRegex(ci.ValidationError, "allocated a runner"):
            require(api)

    def test_manual_reusable_run_remains_diagnostic_not_admission(self):
        api = reusable_api()
        api.run["event"] = "workflow_dispatch"
        with self.assertRaisesRegex(ci.ValidationError, "manual dispatch is diagnostic"):
            require(api)

    def test_source_bound_plan_digest_is_still_required(self):
        api = reusable_api()
        api.artifact["digest"] = "sha256:" + "f" * 64
        with self.assertRaisesRegex(ci.ValidationError, "digest"):
            require(api)

    def test_trusted_wrapper_contexts_remain_required(self):
        for name in ("regression-models", "Windows validation", "pipeline"):
            api = reusable_api()
            next(job for job in api.records if job["name"] == name)["conclusion"] = "skipped"
            with self.subTest(name=name), self.assertRaises(ci.ValidationError):
                require(api)


if __name__ == "__main__":
    unittest.main()
