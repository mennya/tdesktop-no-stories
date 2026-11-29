"""Exercise fast admission against real Git changes and untrusted API responses."""

from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import ci


BASE = "1" * 40
HEAD = "2" * 40


def run_record():
    return {
        "id": 42, "workflow_id": 17, "path": ci.WORKFLOW_PATH,
        "head_sha": HEAD, "head_branch": ci.CANDIDATE_PREFIX + "fixture",
        "head_repository": {"full_name": ci.REPOSITORY},
        "event": "push", "status": "completed", "conclusion": "success",
    }


def manifest(scope="watch"):
    return {
        "schema": 1, "repository": ci.REPOSITORY, "head_commit": HEAD,
        "base_commit": BASE, "run_id": 42, "event": "push",
        "change_scope": scope, "native_required": scope == "native",
        "changed_paths": 1, "diff_sha256": "a" * 64,
    }


def archive_bytes(value, filename=ci.PLAN_FILE, extra=False):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(filename, json.dumps(value))
        if extra:
            archive.writestr("unexpected.txt", "extra")
    return stream.getvalue()


class FakeApi:
    def __init__(self, scope="watch"):
        self.run = run_record()
        self.plan = manifest(scope)
        self.data = archive_bytes(self.plan)
        self.artifact = {
            "id": 70, "name": ci.PLAN_ARTIFACT, "expired": False,
            "size_in_bytes": len(self.data),
            "digest": "sha256:" + hashlib.sha256(self.data).hexdigest(),
            "archive_download_url": "https://outside.invalid/not-used",
        }
        self.records = [
            {"name": name, "status": "completed", "conclusion": "success", "head_sha": HEAD}
            for name in ci.CHECKS | {"pipeline"}
        ] + [{
            "name": ci.NATIVE_CHECK, "status": "completed", "head_sha": HEAD,
            "conclusion": "success" if scope == "native" else "skipped",
            "labels": ["windows-2022"] if scope == "native" else [],
        }]
        self.artifacts = [self.artifact]
        self.downloads = []

    def request(self, endpoint):
        if "/runs?" in endpoint:
            return {"workflow_runs": [self.run]}
        if "/jobs?" in endpoint:
            return {"total_count": len(self.records), "jobs": self.records}
        if "/artifacts?" in endpoint:
            return {"total_count": len(self.artifacts), "artifacts": self.artifacts}
        if endpoint.endswith("/" + ci.WORKFLOW):
            return {"id": 17, "path": ci.WORKFLOW_PATH}
        raise AssertionError(endpoint)

    def download(self, endpoint):
        self.downloads.append(endpoint)
        return self.data


def git(root, *args):
    return subprocess.check_output(
        ["git", "-C", str(root), *args], text=True, encoding="utf-8", stderr=subprocess.DEVNULL,
    ).strip()


@contextmanager
def repository():
    with tempfile.TemporaryDirectory(prefix="telegram-ci-scope-") as directory:
        root = Path(directory) / "repo"
        root.mkdir()
        git(root, "init", "-q")
        git(root, "config", "user.name", "Fixture")
        git(root, "config", "user.email", "fixture@localhost")
        for name in ("README.md", "file.cpp", ".github/scripts/release_watch.py"):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("baseline\n", encoding="utf-8")
        git(root, "add", ".")
        git(root, "commit", "-qm", "Baseline")
        base = git(root, "rev-parse", "HEAD")
        git(root, "update-ref", "refs/remotes/origin/" + ci.RELEASE_BRANCH, base)
        git(root, "checkout", "-qb", ci.CANDIDATE_PREFIX + "fixture")
        yield root, base, Path(directory)


def change(root, name):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("changed\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Candidate")
    return git(root, "rev-parse", "HEAD")


def environment(root, base, head, directory, event="push", release=False):
    ref = ci.RELEASE_BRANCH if release else ci.CANDIDATE_PREFIX + "fixture"
    selected = ci.source_plan(root, base, head)
    windows = selected["native_required"] or event == "workflow_dispatch"
    return {
        "GITHUB_REPOSITORY": ci.REPOSITORY, "GITHUB_SHA": head,
        "GITHUB_EVENT_NAME": event, "GITHUB_REF": "refs/heads/" + ref,
        "GITHUB_RUN_ID": "99", "GITHUB_OUTPUT": str(directory / "outputs"),
        "PUSH_BASE": base, "BASE_COMMIT": base,
        "CHANGE_SCOPE": selected["change_scope"],
        "NATIVE_REQUIRED": str(selected["native_required"]).lower(),
        "WINDOWS_REQUIRED": str(windows).lower(), "DIFF_SHA256": selected["diff_sha256"],
        "CHANGED_PATHS": str(selected["changed_paths"]),
        "PIPELINE_RESULT": "success", "REGRESSION_RESULT": "success",
        "WINDOWS_RESULT": "success" if windows else "skipped",
    }


class SourceClassificationTests(unittest.TestCase):
    def test_watch_and_markdown_changes_avoid_windows(self):
        paths = sorted(ci.WATCH_FILES | {"README.md", "docs/release-watch.md", "docs/nested/guide.md"})
        for path in paths:
            with self.subTest(path=path), repository() as (root, base, _directory):
                head = change(root, path)
                selected = ci.source_plan(root, base, head)
                self.assertFalse(selected["native_required"])
                self.assertEqual(selected["change_scope"], "watch" if path in ci.WATCH_FILES else "docs")

    def test_shipping_controls_unknown_and_non_markdown_paths_require_windows(self):
        paths = [
            "Telegram/SourceFiles/core/application.cpp", "Telegram/SourceFiles/core/application.h",
            "Telegram/SourceFiles/core/feature.mm", "Telegram/build/no-stories/ci.py",
            "Telegram/build/no-stories/test_ci_fastpath.py", "Telegram/build/no-stories/publish_update.py",
            ".github/workflows/no-stories-windows.yml", ".github/workflows/other.yml",
            ".gitmodules", "CMakeLists.txt", "cmake/build.cmake", "CMakePresets.json",
            "docs/tool.cmake", "docs/tool.py", "docs/tool.cpp", "unknown.txt", "README.md.bak",
        ]
        for path in paths:
            with self.subTest(path=path), repository() as (root, base, _directory):
                selected = ci.source_plan(root, base, change(root, path))
                self.assertTrue(selected["native_required"])

    def test_native_rename_into_documentation_checks_the_deleted_path(self):
        with repository() as (root, base, _directory):
            (root / "docs").mkdir()
            git(root, "mv", "file.cpp", "docs/copied.md")
            git(root, "commit", "-qm", "Rename")
            selected = ci.source_plan(root, base, git(root, "rev-parse", "HEAD"))
            self.assertEqual(selected["changed_paths"], 2)
            self.assertTrue(selected["native_required"])

    @unittest.skipUnless(hasattr(os, "symlink"), "symbolic links unavailable")
    def test_watch_symlink_cannot_use_the_fast_path(self):
        with repository() as (root, base, _directory):
            path = root / ".github/scripts/release_watch.py"
            path.unlink()
            path.symlink_to("../../file.cpp")
            git(root, "add", ".")
            git(root, "commit", "-qm", "Replace type")
            self.assertTrue(ci.source_plan(root, base, git(root, "rev-parse", "HEAD"))["native_required"])

    def test_empty_commit_is_conservative(self):
        with repository() as (root, base, _directory):
            git(root, "commit", "--allow-empty", "-qm", "Empty")
            self.assertTrue(ci.source_plan(root, base, git(root, "rev-parse", "HEAD"))["native_required"])

    def test_every_commit_since_release_base_is_included(self):
        with repository() as (root, base, _directory):
            change(root, "file.cpp")
            head = change(root, "README.md")
            self.assertTrue(ci.source_plan(root, base, head)["native_required"])

    def test_unsafe_or_incomplete_raw_paths_are_refused(self):
        header = ":100644 100644 " + BASE + " " + HEAD + " M\0"
        for path in ("../README.md", "/README.md", "docs\\guide.md", "docs/a\nb.md"):
            with self.subTest(path=path), self.assertRaises(ci.ValidationError):
                ci.changed_entries(header + path + "\0")
        with self.assertRaises(ci.ValidationError):
            ci.changed_entries(header + "README.md")


class ArtifactAdmissionTests(unittest.TestCase):
    def test_fast_path_requires_real_checks_and_a_source_bound_artifact(self):
        fake = FakeApi()
        result = ci.require_validation(HEAD, fake.request, fake.download)
        self.assertEqual(result["validation_plan"], fake.plan)
        self.assertEqual(fake.downloads, ["repos/" + ci.REPOSITORY + "/actions/artifacts/70/zip"])

    def test_native_scope_requires_real_successful_windows_job(self):
        for result, labels, passes in (
            ("success", ["windows-2022"], True),
            ("skipped", [], False), ("failure", ["windows-2022"], False),
            ("success", ["ubuntu-24.04"], False),
        ):
            with self.subTest(result=result, labels=labels):
                fake = FakeApi("native")
                fake.records[-1].update(conclusion=result, labels=labels)
                if passes:
                    ci.require_validation(HEAD, fake.request, fake.download)
                else:
                    with self.assertRaises(ci.ValidationError):
                        ci.require_validation(HEAD, fake.request, fake.download)

    def test_skipped_job_preserves_unevaluated_name_in_live_github_api(self):
        fake = FakeApi()
        fake.records[-1].update(
            name="Windows ${{ (((needs.pipeline.outputs.pipeline == 'production') && 'production') || 'compiler') }}",
            runner_id=None, runner_name=None, labels=["windows-2022"],
        )
        ci.require_validation(HEAD, fake.request, fake.download)

    def test_unevaluated_name_does_not_replace_native_compilation(self):
        fake = FakeApi("native")
        fake.records[-1]["name"] = ci.SKIPPED_NATIVE_CHECK
        with self.assertRaises(ci.ValidationError):
            ci.require_validation(HEAD, fake.request, fake.download)

    def test_skipped_job_identity_cannot_be_ambiguous_or_arbitrary(self):
        for variant in ("ambiguous", "arbitrary", "runner_id", "runner_name"):
            fake = FakeApi()
            if variant == "ambiguous":
                fake.records.append({**fake.records[-1], "name": ci.SKIPPED_NATIVE_CHECK})
            elif variant == "arbitrary":
                fake.records[-1]["name"] = "Windows another job"
            else:
                fake.records[-1][variant] = 3 if variant == "runner_id" else "allocated"
            with self.subTest(variant=variant), self.assertRaises(ci.ValidationError):
                ci.require_validation(HEAD, fake.request, fake.download)

    def test_fast_scope_cannot_hide_missing_or_foreign_native_job(self):
        for change_record in ("missing", "foreign", "queued"):
            fake = FakeApi()
            if change_record == "missing":
                fake.records.pop()
            elif change_record == "foreign":
                fake.records[-1]["head_sha"] = BASE
            else:
                fake.records[-1]["status"] = "queued"
            with self.subTest(change=change_record), self.assertRaises(ci.ValidationError):
                ci.require_validation(HEAD, fake.request, fake.download)

    def test_expired_missing_ambiguous_or_oversized_plan_is_refused(self):
        for change_metadata in ("missing", "duplicate", "expired", "oversized", "bad_id", "digest", "missing_digest"):
            fake = FakeApi()
            if change_metadata == "missing":
                fake.artifacts.clear()
            elif change_metadata == "duplicate":
                fake.artifacts.append(dict(fake.artifact))
            elif change_metadata == "expired":
                fake.artifact["expired"] = True
            elif change_metadata == "oversized":
                fake.artifact["size_in_bytes"] = ci.MAX_PLAN_ARCHIVE + 1
            elif change_metadata == "bad_id":
                fake.artifact["id"] = "../outside"
            elif change_metadata == "digest":
                fake.artifact["digest"] = "sha256:" + "0" * 64
            else:
                fake.artifact.pop("digest")
            with self.subTest(change=change_metadata), self.assertRaises(ci.ValidationError):
                ci.require_validation(HEAD, fake.request, fake.download)

    def test_foreign_or_inconsistent_manifest_is_refused(self):
        for changes in (
            {"head_commit": BASE}, {"repository": "other/fork"}, {"run_id": 43},
            {"event": "workflow_dispatch"}, {"base_commit": "HEAD"},
            {"native_required": True}, {"change_scope": "unknown"}, {"changed_paths": -1},
            {"diff_sha256": "x" * 64}, {"diff_sha256": None}, {"schema": 2}, {"schema": True},
            {"run_id": "42"}, {"base_commit": True},
        ):
            with self.subTest(changes=changes), self.assertRaises(ci.ValidationError):
                ci.validate_manifest({**manifest(), **changes}, run_record(), HEAD)

    def test_archive_members_are_read_as_data_without_extraction(self):
        for data in (
            archive_bytes(manifest(), "../validation-plan.json"),
            archive_bytes(manifest(), extra=True),
            b"not a zip", b"x" * (ci.MAX_PLAN_ARCHIVE + 1),
        ):
            with self.subTest(size=len(data)), self.assertRaises(ci.ValidationError):
                ci.read_manifest(data)

    def test_duplicate_json_fields_are_refused(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr(ci.PLAN_FILE, '{"schema": 1, "schema": 2}')
        with self.assertRaises(ci.ValidationError):
            ci.read_manifest(stream.getvalue())

    def test_manual_validation_is_diagnostic_not_publication_admission(self):
        fake = FakeApi()
        fake.run["event"] = "workflow_dispatch"
        with self.assertRaisesRegex(ci.ValidationError, "push-triggered"):
            ci.require_validation(HEAD, fake.request, fake.download)
        self.assertEqual(fake.downloads, [])


class RuntimeGateTests(unittest.TestCase):
    def test_monitor_candidate_emits_exact_plan_and_passes_real_gate(self):
        with repository() as (root, base, directory):
            head = change(root, ".github/scripts/release_watch.py")
            env = environment(root, base, head, directory)
            with patch.dict(os.environ, env, clear=True):
                saved = directory / ci.PLAN_FILE
                record = ci.plan(root, saved)
                ci.gate(root)
            self.assertEqual(json.loads(saved.read_text()), record)
            self.assertEqual(record["base_commit"], base)
            self.assertEqual(record["head_commit"], head)
            self.assertIn("windows_required=false", (directory / "outputs").read_text())

    def test_native_path_cannot_pass_with_skipped_compiler(self):
        with repository() as (root, base, directory):
            head = change(root, "file.cpp")
            env = environment(root, base, head, directory)
            with patch.dict(os.environ, {**env, "WINDOWS_RESULT": "skipped"}, clear=True):
                with self.assertRaises(ci.ValidationError):
                    ci.gate(root)
            with patch.dict(os.environ, env, clear=True):
                ci.gate(root)

    def test_failed_source_checks_or_forged_plan_cannot_pass(self):
        with repository() as (root, base, directory):
            head = change(root, "README.md")
            env = environment(root, base, head, directory)
            for changed in (
                {"PIPELINE_RESULT": "failure"}, {"REGRESSION_RESULT": "cancelled"},
                {"WINDOWS_RESULT": "success"}, {"CHANGE_SCOPE": "watch"},
                {"DIFF_SHA256": "0" * 64}, {"CHANGED_PATHS": "0"},
                {"NATIVE_REQUIRED": "true"}, {"WINDOWS_REQUIRED": "true"},
            ):
                with self.subTest(changed=changed), patch.dict(os.environ, {**env, **changed}, clear=True):
                    with self.assertRaises(ci.ValidationError):
                        ci.gate(root)

    def test_manual_dispatch_explicitly_keeps_windows_validation(self):
        with repository() as (root, base, directory):
            head = change(root, "README.md")
            env = environment(root, base, head, directory, event="workflow_dispatch")
            with patch.dict(os.environ, env, clear=True):
                ci.plan(root)
                ci.gate(root)
            self.assertIn("windows_required=true", (directory / "outputs").read_text())

    def test_production_inherits_verified_diff_and_suppresses_monitor_build(self):
        with repository() as (root, base, directory):
            head = change(root, ".github/scripts/release_watch.py")
            selected = ci.source_plan(root, base, head)
            run = {"id": 42, "validation_plan": selected}
            env = environment(root, base, head, directory, release=True)
            with patch.dict(os.environ, env, clear=True), patch.object(ci, "require_validation", return_value=run):
                ci.plan(root)
                ci.gate(root)
            self.assertIn("windows_required=false", (directory / "outputs").read_text())
            with patch.dict(os.environ, {**env, "PUSH_BASE": "3" * 40}, clear=True), patch.object(ci, "require_validation", return_value=run):
                with self.assertRaises(ci.ValidationError):
                    ci.plan(root)

    def test_publication_rechecks_base_scope_and_actual_diff(self):
        with repository() as (root, base, _directory):
            head = change(root, "file.cpp")
            selected = ci.source_plan(root, base, head)
            for changed in (
                {"change_scope": "watch", "native_required": False},
                {"diff_sha256": "0" * 64}, {"changed_paths": 100},
            ):
                with self.subTest(changed=changed), self.assertRaises(ci.ValidationError):
                    ci.verify_checkout(root, {**selected, **changed}, base)
            with self.assertRaisesRegex(ci.ValidationError, "baseline changed"):
                ci.verify_checkout(root, selected, "3" * 40)


if __name__ == "__main__":
    unittest.main()
