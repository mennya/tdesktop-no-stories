#!/usr/bin/env python3
"""Offline controller checks: synthetic Git histories and mocked remote calls."""

import copy
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import prepare_candidate as controller
import update_prepare as policy


NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
PUBLISHED = "2026-12-01T10:00:00Z"


def observation():
    return {"id": "release:v7.5.2", "tag": "v7.5.2", "fingerprint": "d" * 64,
            "published_at": PUBLISHED, "observed_at": "2026-12-06T09:00:00Z",
            "security": False, "complete": True, "important": True, "category": "stability",
            "summary_ru": "Исправление существенного сбоя.", "reason_ru": "Подходит для подготовки."}


def manifest(base="a" * 40):
    return {"schema": 1, "kind": "telegram-fork-preparation", "repository": controller.REPOSITORY,
            "base_sha": base, "fork_tag": "v7.5.1", "generated_at": "2026-12-06T09:00:00Z",
            "source_status": "ok", "observations": [observation()]}


def version(tag):
    return "AppVersionStrSmall " + tag + "\nBetaChannel 0\nAlphaVersion 0\n"


class Fixture:
    def __init__(self, parent, *, gitlinks=False):
        self.repo = Path(parent) / "agent"
        self.repo.mkdir()
        self.git("init", "--initial-branch=fork")
        self.git("config", "user.name", "Offline fixture")
        self.git("config", "user.email", "fixture@localhost")
        self.git("config", "core.autocrlf", "false")
        self.write("Telegram/build/version", version("7.5.1"))
        self.write("Telegram/SourceFiles/main.cpp", "int upstream = 1;\n")
        self.write(".github/workflows/native.yml", "trusted: true\n")
        self.write("AGENTS.md", "Trusted base instructions.\n")
        self.write(".gitmodules", "# Existing trusted submodules.\n")
        self.write("Telegram/Resources/no-stories/update/public-key.pem", "fixture public key\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Common source")
        common = self.git("rev-parse", "HEAD").decode().strip()
        initial_link = common
        if gitlinks:
            self.git("update-index", "--add", "--cacheinfo", "160000," + common + ",Telegram/ThirdParty/fixture")
            self.git("commit", "-qm", "Existing submodule")
            common = self.git("rev-parse", "HEAD").decode().strip()
        self.write("Telegram/SourceFiles/fork.cpp", "int personal = 1;\n")
        self.git("add", ".")
        if gitlinks:
            self.git("update-index", "--add", "--cacheinfo", "160000," + initial_link + ",Telegram/ThirdParty/fixture")
        self.git("commit", "-qm", "Personal fork")
        self.base = self.git("rev-parse", "HEAD").decode().strip()
        self.git("checkout", "-qb", "official", common)
        self.write("Telegram/build/version", version("7.5.2"))
        self.write("Telegram/SourceFiles/main.cpp", "int upstream = 2;\n")
        self.write("docs/upstream.md", "Official release documentation.\n")
        self.write(".github/workflows/untrusted.yml", "untrusted: true\n")
        self.write("AGENTS.md", "Untrusted incoming instructions.\n")
        self.write("Telegram/Resources/no-stories/update/public-key.pem", "changed upstream key\n")
        self.git("add", ".")
        if gitlinks:
            self.git("update-index", "--add", "--cacheinfo", "160000," + common + ",Telegram/ThirdParty/fixture")
        self.git("commit", "-qm", "Official stable release")
        self.upstream = self.git("rev-parse", "HEAD").decode().strip()
        self.git("checkout", "--detach", self.base)
        self.request = policy.bind_request(observation(), base_sha=self.base, upstream_sha=self.upstream)

    def git(self, *args, data=None, repo=None):
        result = subprocess.run(["git", "-C", str(repo or self.repo), *args], input=data,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ), check=False)
        if result.returncode:
            raise AssertionError("Synthetic Git fixture operation failed: " + args[0] + ": "
                                 + result.stderr.decode("utf-8", errors="replace")[:500])
        return result.stdout

    def write(self, name, content):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")

    def prepare(self, output):
        with mock.patch.object(controller, "_fetch_upstream"):
            controller.start(self.repo, self.request)
        self.write("Telegram/SourceFiles/fork.cpp", "int personal = 2;\n")
        result = controller.finish(self.repo, self.request, output)
        return ((Path(output) / "candidate.patch").read_bytes(),
                json.loads((Path(output) / "report.json").read_text(encoding="utf-8")), result)

    def fresh(self, parent):
        fresh = Path(parent) / "controller"
        fresh.mkdir()
        self.git("init", "--initial-branch=controller", repo=fresh)
        self.git("config", "core.autocrlf", "false", repo=fresh)
        shutil.copytree(self.repo / ".git/objects", fresh / ".git/objects", dirs_exist_ok=True)
        self.git("checkout", "--detach", self.base, repo=fresh)
        return fresh


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="telegram-preparation-test-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def test_plan_binds_exact_source_and_base(self):
        with mock.patch.object(controller, "current_base", return_value="a" * 40), \
             mock.patch.object(controller, "resolve_upstream", return_value="b" * 40), \
             mock.patch.object(controller, "planned_candidate", return_value=None):
            request = controller.plan(manifest(), self.root, now=NOW)
        self.assertEqual(request["base_sha"], "a" * 40)
        self.assertEqual(request["upstream_sha"], "b" * 40)
        self.assertEqual(policy.request_identity(request), request["request_id"])
        self.assertTrue((self.root / "request.json").is_file())
        self.assertRegex(controller.candidate_branch(request), r"^codex/candidate/auto-7-5-2-[a-f0-9]{16}$")

    def test_existing_request_is_deduplicated_before_agent_work(self):
        with mock.patch.object(controller, "current_base", return_value="a" * 40), \
             mock.patch.object(controller, "resolve_upstream", return_value="b" * 40), \
             mock.patch.object(controller, "planned_candidate", return_value="c" * 40):
            self.assertIsNone(controller.plan(manifest(), self.root, now=NOW))
        self.assertFalse((self.root / "request.json").exists())
        result = json.loads((self.root / "plan.json").read_text())
        self.assertEqual(result["reason"], "candidate_already_present")

    def test_plan_empty_or_cooldown_does_not_read_remote(self):
        for observations in ([], [{**observation(), "published_at": "2026-12-06T10:00:00Z"}]):
            data = manifest()
            data["observations"] = observations
            with mock.patch.object(controller, "current_base") as remote:
                self.assertIsNone(controller.plan(data, self.root, now=NOW))
                remote.assert_not_called()

    def test_failed_or_empty_plan_removes_old_request(self):
        (self.root / "request.json").write_text("obsolete", encoding="utf-8")
        data = manifest()
        data["observations"] = []
        controller.plan(data, self.root, now=NOW)
        self.assertFalse((self.root / "request.json").exists())
        (self.root / "request.json").write_text("obsolete", encoding="utf-8")
        with self.assertRaises(controller.PreparationError):
            controller.plan({**manifest(), "source_status": "partial"}, self.root, now=NOW)
        self.assertFalse((self.root / "request.json").exists())

    def test_plan_rejects_bad_source_stale_manifest_and_moved_base(self):
        cases = [{**manifest(), "source_status": "partial"},
                 {**manifest(), "generated_at": "2026-12-01T10:00:00Z"},
                 {**manifest(), "generated_at": "2026-12-07T10:00:00Z"},
                 {**manifest(), "schema": True}, {**manifest(), "unexpected": True}]
        for case in cases:
            with self.subTest(case=case), self.assertRaises((controller.PreparationError, policy.PolicyError)):
                controller.plan(case, self.root, now=NOW)
        with mock.patch.object(controller, "current_base", return_value="c" * 40):
            with self.assertRaisesRegex(controller.PreparationError, "RELEASE_BASE_MOVED"):
                controller.plan(manifest(), self.root, now=NOW)

    def test_resolve_annotated_tag_and_require_stable_release(self):
        release = {"tag_name": "v7.5.2", "draft": False, "prerelease": False,
                   "published_at": PUBLISHED, "html_url": policy.UPSTREAM_RELEASES + "v7.5.2"}
        reference = {"ref": "refs/tags/v7.5.2", "object": {"type": "tag", "sha": "a" * 40}}
        tagged = {"sha": "a" * 40, "object": {"type": "commit", "sha": "b" * 40}}
        with mock.patch.object(controller, "_api", side_effect=[release, reference, tagged]):
            self.assertEqual(controller.resolve_upstream("v7.5.2", PUBLISHED), "b" * 40)
        for field in ("draft", "prerelease"):
            with mock.patch.object(controller, "_api", return_value={**release, field: True}):
                with self.assertRaisesRegex(controller.PreparationError, "OFFICIAL_STABLE"):
                    controller.resolve_upstream("v7.5.2", PUBLISHED)

    def test_tag_cycle_rejected(self):
        release = {"tag_name": "v7.5.2", "draft": False, "prerelease": False,
                   "published_at": PUBLISHED, "html_url": policy.UPSTREAM_RELEASES + "v7.5.2"}
        obj = {"type": "tag", "sha": "a" * 40}
        with mock.patch.object(controller, "_api", side_effect=[release, {"ref": "refs/tags/v7.5.2", "object": obj},
                                                              {"sha": "a" * 40, "object": obj}]):
            with self.assertRaisesRegex(controller.PreparationError, "TAG_CHAIN"):
                controller.resolve_upstream("v7.5.2", PUBLISHED)

    def test_start_restores_all_controls_before_agent(self):
        fixture = Fixture(self.root)
        with mock.patch.object(controller, "_fetch_upstream"):
            result = controller.start(fixture.repo, fixture.request)
        self.assertFalse(result["merge_conflicts"])
        self.assertEqual((fixture.repo / "AGENTS.md").read_text(), "Trusted base instructions.\n")
        self.assertFalse((fixture.repo / ".github/workflows/untrusted.yml").exists())
        self.assertEqual((fixture.repo / "Telegram/Resources/no-stories/update/public-key.pem").read_text(), "fixture public key\n")
        self.assertEqual(fixture.git("rev-parse", "HEAD").decode().strip(), fixture.base)

    def test_start_does_not_require_runner_global_committer_configuration(self):
        fixture = Fixture(self.root)
        fixture.git("config", "--unset", "user.name")
        fixture.git("config", "--unset", "user.email")
        with mock.patch.object(controller, "_fetch_upstream"):
            self.assertFalse(controller.start(fixture.repo, fixture.request)["merge_conflicts"])

    def test_finish_and_record_reconstruct_same_commit_without_source_checkout(self):
        fixture = Fixture(self.root)
        patch, report, checked = fixture.prepare(self.root / "agent-output")
        fresh = fixture.fresh(self.root)
        original = (fresh / "Telegram/SourceFiles/main.cpp").read_bytes()
        original_git = controller._git
        mutations = []

        def fake_git(repo, *args, **kwargs):
            if args[0] == "push":
                mutations.append(args)
                return 0, b""
            return original_git(repo, *args, **kwargs)

        with mock.patch.object(controller, "current_base", return_value=fixture.base), \
             mock.patch.object(controller, "resolve_upstream", return_value=fixture.upstream), \
             mock.patch.object(controller, "_fetch_upstream"), \
             mock.patch.object(controller, "_remote_candidate", return_value=None), \
             mock.patch.object(controller, "_git", side_effect=fake_git), \
             mock.patch.object(controller, "_gh", return_value=b"") as dispatch:
            result = controller.record(fresh, fixture.request, patch, report, self.root / "record-output")
        self.assertEqual(result["candidate_sha"], checked["head_sha"])
        self.assertFalse(result["publication_allowed"])
        self.assertFalse(result["promotion_allowed"])
        self.assertFalse(result["admission_granted"])
        self.assertEqual((fresh / "Telegram/SourceFiles/main.cpp").read_bytes(), original)
        self.assertEqual(len(mutations), 1)
        self.assertIn("--force-with-lease=refs/heads/" + result["candidate_branch"] + ":", mutations[0])
        argv = dispatch.call_args.args[0]
        self.assertEqual(argv, ["workflow", "run", "no-stories-windows.yml", "--repo", controller.REPOSITORY,
                               "--ref", result["candidate_branch"], "-f", "build_kind=verification",
                               "-f", "verification_packages=true"])
        parents = fixture.git("show", "-s", "--format=%P", result["candidate_sha"], repo=fresh).decode().split()
        self.assertEqual(parents, [fixture.base, fixture.upstream])

    def _record_fixture(self):
        fixture = Fixture(self.root)
        patch, report, _ = fixture.prepare(self.root / "agent-output")
        fresh = fixture.fresh(self.root)
        stack = mock.patch.multiple(controller, current_base=mock.Mock(return_value=fixture.base),
                                    resolve_upstream=mock.Mock(return_value=fixture.upstream),
                                    _fetch_upstream=mock.Mock())
        return fixture, fresh, patch, report, stack

    def test_existing_identical_branch_never_dispatches_again(self):
        fixture, fresh, patch, report, stack = self._record_fixture()
        with stack, mock.patch.object(controller, "_remote_candidate", return_value=report["head_sha"]), \
             mock.patch.object(controller, "_gh") as remote:
            result = controller.record(fresh, fixture.request, patch, report, self.root / "output")
        self.assertEqual(result["diagnostic_dispatch"], "already-recorded")
        remote.assert_not_called()

    def test_existing_different_branch_is_not_overwritten(self):
        fixture, fresh, patch, report, stack = self._record_fixture()
        with stack, mock.patch.object(controller, "_remote_candidate", return_value="e" * 40), \
             mock.patch.object(controller, "_gh") as remote:
            with self.assertRaisesRegex(controller.PreparationError, "BRANCH_EXISTS"):
                controller.record(fresh, fixture.request, patch, report, self.root / "output")
        remote.assert_not_called()

    def test_uncertain_dispatch_is_retained_and_never_retried(self):
        fixture, fresh, patch, report, stack = self._record_fixture()
        original_git = controller._git

        def fake_git(repo, *args, **kwargs):
            return (0, b"") if args[0] == "push" else original_git(repo, *args, **kwargs)

        with stack, mock.patch.object(controller, "_remote_candidate", return_value=None), \
             mock.patch.object(controller, "_git", side_effect=fake_git), \
             mock.patch.object(controller, "_gh", side_effect=controller.PreparationError("REMOTE_MUTATION_OUTCOME_UNKNOWN")) as dispatch:
            with self.assertRaisesRegex(controller.PreparationError, "DISPATCH_OUTCOME_UNKNOWN"):
                controller.record(fresh, fixture.request, patch, report, self.root / "output")
        self.assertEqual(dispatch.call_count, 1)
        result = json.loads((self.root / "output/result.json").read_text())
        self.assertEqual(result["diagnostic_dispatch"], "unknown")
        self.assertEqual(result["candidate_sha"], report["head_sha"])

    def test_forged_agent_report_fails_before_remote_write(self):
        fixture, fresh, patch, report, stack = self._record_fixture()
        report["head_sha"] = "e" * 40
        with stack, mock.patch.object(controller, "_remote_candidate") as remote:
            with self.assertRaisesRegex(policy.PolicyError, "CONTROL_IDENTITY"):
                controller.record(fresh, fixture.request, patch, report, self.root / "output")
        remote.assert_not_called()

    def test_protected_agent_edit_is_rejected(self):
        fixture = Fixture(self.root)
        with mock.patch.object(controller, "_fetch_upstream"):
            controller.start(fixture.repo, fixture.request)
        fixture.write(".github/workflows/native.yml", "weakened: true\n")
        with self.assertRaises(policy.PolicyError):
            controller.finish(fixture.repo, fixture.request, self.root / "output")
        self.assertFalse((self.root / "output/candidate.patch").exists())

    def test_unresolved_native_conflict_is_rejected(self):
        fixture = Fixture(self.root)
        with mock.patch.object(controller, "_fetch_upstream"):
            controller.start(fixture.repo, fixture.request)
        # Build explicit conflict stages without network or a running agent.
        blob = fixture.git("rev-parse", fixture.base + ":Telegram/SourceFiles/main.cpp").decode().strip()
        record = ("100644 " + blob + " 1\tTelegram/SourceFiles/main.cpp\n"
                  "100644 " + blob + " 2\tTelegram/SourceFiles/main.cpp\n"
                  "100644 " + blob + " 3\tTelegram/SourceFiles/main.cpp\n")
        fixture.git("update-index", "--index-info", data=record.encode())
        with self.assertRaisesRegex(controller.PreparationError, "UNRESOLVED_NATIVE_CONFLICTS"):
            controller.finish(fixture.repo, fixture.request, self.root / "output")

    def test_unknown_adapted_build_change_requires_owner(self):
        fixture = Fixture(self.root)
        with mock.patch.object(controller, "_fetch_upstream"):
            controller.start(fixture.repo, fixture.request)
        fixture.write("docs/upstream.md", "Agent changed official documentation.\n")
        with self.assertRaises(policy.PolicyError):
            controller.finish(fixture.repo, fixture.request, self.root / "output")

    def test_agent_cannot_restore_old_version_under_new_upstream_identity(self):
        fixture = Fixture(self.root)
        with mock.patch.object(controller, "_fetch_upstream"):
            controller.start(fixture.repo, fixture.request)
        fixture.write("Telegram/build/version", version("7.5.1"))
        with self.assertRaisesRegex(controller.PreparationError, "FINAL_VERSION_MUST_MATCH_OFFICIAL_SOURCE"):
            controller.finish(fixture.repo, fixture.request, self.root / "output")

    def test_git_children_do_not_inherit_agent_or_controller_secrets(self):
        completed = subprocess.CompletedProcess([], 0, b"", b"")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "offline-openai-sentinel", "GH_TOKEN": "offline-github-sentinel"}), \
             mock.patch.object(subprocess, "run", return_value=completed) as execute:
            controller._git(self.root, "status", "--porcelain")
            env = execute.call_args.kwargs["env"]
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("GH_TOKEN", env)
            controller._git(self.root, "ls-remote", controller.REPOSITORY_URL, authenticated=True)
            env = execute.call_args.kwargs["env"]
            self.assertEqual(env["GH_TOKEN"], "offline-github-sentinel")
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("offline-github-sentinel", " ".join(execute.call_args.args[0]))

    def test_remote_errors_never_expose_raw_output(self):
        failure = subprocess.CompletedProcess([], 1, b"private-token-sentinel", b"private-token-sentinel")
        with mock.patch.object(subprocess, "run", return_value=failure):
            with self.assertRaisesRegex(controller.PreparationError, "GITHUB_READ_FAILED") as error:
                controller._gh(["api", "example"])
        self.assertNotIn("private-token-sentinel", str(error.exception))


class DeltaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="telegram-delta-test-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def prepared(self, *, gitlinks=False):
        fixture = Fixture(self.root, gitlinks=gitlinks)
        with mock.patch.object(controller, "_fetch_upstream"):
            controller.start(fixture.repo, fixture.request)
        return fixture

    def export(self, fixture):
        destination = fixture.repo / controller.DELTA_DIRECTORY
        controller.export_delta(fixture.repo, fixture.request, destination)
        return destination / "delta.zip"

    def rewrite(self, delta, *, mutate=None, extra=None, compression=zipfile.ZIP_STORED):
        with zipfile.ZipFile(delta) as source:
            files = {name: source.read(name) for name in source.namelist()}
        manifest_data = json.loads(files["manifest.json"])
        if mutate:
            mutate(manifest_data)
        files["manifest.json"] = json.dumps(manifest_data).encode()
        files.update(extra or {})
        target = self.root / "changed-delta.zip"
        with zipfile.ZipFile(target, "w", compression=compression) as output:
            for name, data in files.items():
                output.writestr(name, data)
        return target

    def test_export_is_readonly_for_git_and_finalize_handles_new_binary_and_deleted_files(self):
        fixture = self.prepared()
        fixture.write("Telegram/SourceFiles/new.cpp", "int new_source = 1;\n")
        fixture.write("Telegram/Resources/new.bin", b"\x00\xff\x01" * 100)
        (fixture.repo / "Telegram/SourceFiles/fork.cpp").unlink()
        before = (fixture.repo / ".git/index").read_bytes()
        objects = {str(path.relative_to(fixture.repo / ".git/objects")) for path in (fixture.repo / ".git/objects").rglob("*")}
        delta = self.export(fixture)
        self.assertEqual((fixture.repo / ".git/index").read_bytes(), before)
        self.assertEqual({str(path.relative_to(fixture.repo / ".git/objects")) for path in (fixture.repo / ".git/objects").rglob("*")}, objects)
        self.assertEqual(fixture.git("ls-files", "Telegram/SourceFiles/new.cpp"), b"")
        fresh = fixture.fresh(self.root)
        original = (fresh / "Telegram/SourceFiles/main.cpp").read_bytes()
        with mock.patch.object(controller, "_fetch_upstream"):
            result = controller.finalize(fresh, fixture.request, delta, self.root / "canonical")
        report = json.loads((self.root / "canonical/report.json").read_text(encoding="utf-8"))
        head = report["head_sha"]
        self.assertEqual(fixture.git("show", head + ":Telegram/Resources/new.bin", repo=fresh), b"\x00\xff\x01" * 100)
        self.assertIn("Telegram/SourceFiles/new.cpp", report["changed_paths"])
        self.assertIn("Telegram/SourceFiles/fork.cpp", report["changed_paths"])
        self.assertFalse(any(controller.DELTA_DIRECTORY in path for path in report["changed_paths"]))
        self.assertEqual((fresh / "Telegram/SourceFiles/main.cpp").read_bytes(), original)
        self.assertFalse(result["publication_allowed"])
        self.assertTrue((self.root / "canonical/candidate.patch").read_bytes())

    def test_export_output_must_be_inside_reserved_workspace_directory(self):
        fixture = self.prepared()
        for path in (self.root / "sibling-output", fixture.repo / "other-output"):
            with self.subTest(path=path), self.assertRaisesRegex(controller.PreparationError, "OUTPUT_MUST_BE_INSIDE"):
                controller.export_delta(fixture.repo, fixture.request, path)

    def test_archive_traversal_and_compression_bombs_are_rejected_without_fetch(self):
        fixture = self.prepared()
        delta = self.export(fixture)
        traversal = self.rewrite(delta, extra={"../escape": b"bad"})
        with self.assertRaisesRegex(controller.PreparationError, "ARCHIVE_ENTRY_INVALID"):
            controller._read_delta(traversal, fixture.request)
        bomb = self.rewrite(delta, compression=zipfile.ZIP_DEFLATED)
        with self.assertRaisesRegex(controller.PreparationError, "ARCHIVE_ENTRY_INVALID"):
            controller._read_delta(bomb, fixture.request)

    def test_delta_controls_traversal_and_hash_mismatches_are_rejected(self):
        fixture = self.prepared()
        delta = self.export(fixture)
        for path in (".github/workflows/evil.yml", "../escape", "Telegram/SourceFiles/../../escape", ".git/config"):
            changed = self.rewrite(delta, mutate=lambda manifest, path=path: manifest["changes"][0].update(path=path))
            with self.subTest(path=path), self.assertRaises((controller.PreparationError, policy.PolicyError)):
                controller._read_delta(changed, fixture.request)
        changed = self.rewrite(delta, mutate=lambda manifest: next(item for item in manifest["changes"] if item["operation"] == "write").update(sha256="0" * 64))
        with self.assertRaisesRegex(controller.PreparationError, "DIGEST_INVALID"):
            controller._read_delta(changed, fixture.request)

    def test_delta_rejects_symlink_archive_entry(self):
        fixture = self.prepared()
        delta = self.export(fixture)
        with zipfile.ZipFile(delta) as source:
            files = {name: source.read(name) for name in source.namelist()}
        target = self.root / "symlink-delta.zip"
        with zipfile.ZipFile(target, "w") as archive:
            for name, data in files.items():
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = (0o120777 if name.startswith("files/") else 0o100600) << 16
                archive.writestr(info, data)
        with self.assertRaisesRegex(controller.PreparationError, "ARCHIVE_ENTRY_INVALID"):
            controller._read_delta(target, fixture.request)

    def test_resolved_worktree_can_export_without_resolving_readonly_index(self):
        fixture = self.prepared()
        blob = fixture.git("rev-parse", fixture.base + ":Telegram/SourceFiles/main.cpp").decode().strip()
        stages = "".join("100644 " + blob + " " + str(stage) + "\tTelegram/SourceFiles/main.cpp\n" for stage in (1, 2, 3))
        fixture.git("update-index", "--index-info", data=stages.encode())
        fixture.write("Telegram/SourceFiles/main.cpp", "int manually_resolved = 3;\n")
        before = (fixture.repo / ".git/index").read_bytes()
        delta = self.export(fixture)
        self.assertEqual((fixture.repo / ".git/index").read_bytes(), before)
        fresh = fixture.fresh(self.root)
        with mock.patch.object(controller, "_fetch_upstream"):
            result = controller.finalize(fresh, fixture.request, delta, self.root / "canonical")
        self.assertIn("Telegram/SourceFiles/main.cpp", result["changed_paths"])

    def test_unresolved_conflict_markers_are_rejected(self):
        fixture = self.prepared()
        fixture.write("Telegram/SourceFiles/main.cpp", "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> official\n")
        with self.assertRaisesRegex(controller.PreparationError, "UNRESOLVED_CONFLICT_MARKERS"):
            self.export(fixture)

    def test_exact_official_existing_gitlink_update_survives_delta(self):
        fixture = self.prepared(gitlinks=True)
        delta = self.export(fixture)
        changes = controller._read_delta(delta, fixture.request)
        modules = [change for change, _ in changes if change["operation"] == "gitlink"]
        self.assertEqual(len(modules), 1)
        fresh = fixture.fresh(self.root)
        with mock.patch.object(controller, "_fetch_upstream"):
            result = controller.finalize(fresh, fixture.request, delta, self.root / "canonical")
        self.assertIn("Telegram/ThirdParty/fixture", result["changed_paths"])

    def test_finalization_rejects_rolled_back_version(self):
        fixture = self.prepared()
        fixture.write("Telegram/build/version", version("7.5.1"))
        delta = self.export(fixture)
        fresh = fixture.fresh(self.root)
        with mock.patch.object(controller, "_fetch_upstream"):
            with self.assertRaisesRegex(controller.PreparationError, "FINAL_VERSION_MUST_MATCH_OFFICIAL_SOURCE"):
                controller.finalize(fresh, fixture.request, delta, self.root / "canonical")


if __name__ == "__main__":
    unittest.main()
