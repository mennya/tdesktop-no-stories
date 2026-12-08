"""Synthetic release/real Git fixtures; no network, credentials or application."""

import copy
import hashlib
import json
import os
import re
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import update_prepare as prepare


NOW = "2026-12-06T09:00:00Z"
PUBLISHED = "2026-12-04T09:00:00Z"
BASE = "1" * 40
UPSTREAM = "2" * 40
HEAD = "3" * 40


def item(tag="v7.5.2", **changes):
    return {"id": "release:" + tag, "tag": tag,
            "url": prepare.UPSTREAM_RELEASES + tag,
            "text": '{"release_notes":"Fix Windows crashes","changelog":"Fix Windows crashes"}',
            "kind": "release", "complete": True, **changes}


def result(**changes):
    return {"important": True, "category": "stability", "summary_ru": "Исправлен сбой.",
            "reason_ru": "Исправление касается Windows.", **changes}


def queue(*, tag="v7.5.2", published=PUBLISHED, security=False, **changes):
    return prepare.record_observation(prepare.empty_queue(), item(tag, **changes), result(),
                                      published_at=published, observed_at=NOW, security=security)


def observation(**changes):
    return next(iter(queue(**changes)["observations"].values()))


def request(**changes):
    return prepare.bind_request(observation(), upstream_sha=changes.get("upstream_sha", UPSTREAM),
                                base_sha=changes.get("base_sha", BASE))


def control(req=None, *, head=HEAD, paths=None):
    req = req or request()
    return {"schema": 1, "request_id": req["request_id"], "base_sha": req["base_sha"],
            "upstream_sha": req["upstream_sha"], "head_sha": head,
            "changed_paths": paths or ["Telegram/SourceFiles/main.cpp"], "summary_ru": "Изменения перенесены."}


class ReleasePolicyTests(unittest.TestCase):
    def test_numeric_stable_identity(self):
        self.assertEqual(prepare.stable_version("v7.4"), prepare.stable_version("7.4.0"))
        self.assertGreater(prepare.stable_version("v7.10.0"), prepare.stable_version("v7.9.9"))
        for value in ("v7.5.2-beta", "v7.5.2.1", "main", "7", "v-1.2", None, "v9999999.1"):
            with self.subTest(value=value), self.assertRaises(prepare.PolicyError):
                prepare.stable_version(value)

    def test_fingerprint_matches_watch(self):
        source = item()
        expected = hashlib.sha256(json.dumps({"text": source["text"], "url": source["url"]},
                                             sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(prepare.source_fingerprint(source), expected)

    def test_normal_48_hour_boundary(self):
        recorded = queue()
        self.assertEqual(prepare.eligible_observations(recorded, fork_tag="v7.5.1", now="2026-12-06T08:59:59Z"), [])
        self.assertEqual(len(prepare.eligible_observations(recorded, fork_tag="v7.5.1", now=NOW)), 1)

    def test_security_immediate_but_future_date_rejected(self):
        recorded = queue(published=NOW, security=True)
        self.assertEqual(len(prepare.eligible_observations(recorded, fork_tag="v7.5.1", now=NOW)), 1)
        self.assertEqual(prepare.eligible_observations(recorded, fork_tag="v7.5.1", now="2026-12-06T08:59:59Z"), [])

    def test_current_source_base_is_distinct_from_installed(self):
        recorded = queue(tag="v7.4.1")
        self.assertEqual(prepare.eligible_observations(recorded, fork_tag="v7.5.1", now=NOW), [])
        self.assertEqual(len(prepare.eligible_observations(recorded, fork_tag="v7.3.3", now=NOW)), 1)

    def test_incomplete_or_unimportant_never_prepared(self):
        for important, complete in ((False, True), (True, False)):
            recorded = prepare.record_observation(prepare.empty_queue(), item(complete=complete),
                result(important=important), published_at=PUBLISHED, security=True, observed_at=NOW)
            self.assertEqual(prepare.eligible_observations(recorded, fork_tag="v7.5.1", now=NOW), [])

    def test_advisory_is_not_a_release_request(self):
        original = prepare.empty_queue()
        recorded = prepare.record_observation(original, {"kind": "advisory"}, result(), published_at=PUBLISHED)
        self.assertEqual(recorded, original)
        self.assertIsNot(recorded, original)

    def test_state_survives_without_notification_or_model(self):
        recorded = queue(published="2026-12-05T09:00:00Z")
        before = copy.deepcopy(recorded)
        self.assertEqual(prepare.eligible_observations(recorded, fork_tag="v7.5.1", now=NOW), [])
        self.assertEqual(len(prepare.eligible_observations(recorded, fork_tag="v7.5.1", now="2026-12-07T09:00:00Z")), 1)
        self.assertEqual(recorded, before)

    def test_record_is_pure_and_preserves_first_observation_time(self):
        original = queue()
        before = copy.deepcopy(original)
        updated = prepare.record_observation(original, item(), result(), published_at="2026-12-03T08:00:00Z",
                                               observed_at="2026-12-07T09:00:00Z")
        self.assertEqual(original, before)
        current = next(iter(updated["observations"].values()))
        self.assertEqual(current["observed_at"], NOW)
        self.assertEqual(current["published_at"], "2026-12-03T08:00:00Z")

    def test_changed_fingerprint_preserves_old_history(self):
        updated = prepare.record_observation(queue(), item(text="New official notes"), result(),
                                               published_at=PUBLISHED, observed_at=NOW)
        self.assertEqual(len(updated["observations"]), 2)

    def test_queue_and_source_schema_fail_closed(self):
        bad_queue = queue()
        bad_queue["auto_publish"] = True
        with self.assertRaises(prepare.PolicyError):
            prepare.validate_queue(bad_queue)
        for change in ({"id": "advisory:x"}, {"url": "https://example.com/v7.5.2"}, {"complete": 1}):
            with self.subTest(change=change), self.assertRaises(prepare.PolicyError):
                prepare.record_observation(prepare.empty_queue(), item(**change), result(), published_at=PUBLISHED)

    def test_timezone_and_boolean_fields_validated(self):
        with self.assertRaises(prepare.PolicyError):
            queue(published="2026-12-04T09:00:00")
        with self.assertRaises(prepare.PolicyError):
            prepare.eligible_observations(queue(), fork_tag="v7.5.1", now=datetime(2026, 12, 6))
        for value in (True, -1, 721, 1.5):
            with self.subTest(value=value), self.assertRaises(prepare.PolicyError):
                prepare.eligible_observations(queue(), fork_tag="v7.5.1", now=NOW, cooldown_hours=value)

    def test_missing_official_publication_date_is_not_invented(self):
        with self.assertRaises(prepare.PolicyError):
            queue(published=None, security=True)
        corrupted = queue(security=True)
        next(iter(corrupted["observations"].values()))["published_at"] = None
        with self.assertRaises(prepare.PolicyError):
            prepare.eligible_observations(corrupted, fork_tag="v7.5.1", now=NOW)
        self.assertEqual(prepare.normalize_timestamp("2026-12-06T10:00:00+01:00"), NOW)

    def test_queue_capacity_is_explicit_and_does_not_discard_history(self):
        original = queue()
        with mock.patch.object(prepare, "MAX_OBSERVATIONS", 1), self.assertRaises(prepare.PolicyError):
            prepare.record_observation(original, item("v7.5.3"), result(), published_at=PUBLISHED)
        self.assertEqual(len(original["observations"]), 1)

    def test_newest_numeric_release_first(self):
        recorded = queue(tag="v7.9.9")
        recorded = prepare.record_observation(recorded, item("v7.10"), result(), published_at=PUBLISHED, observed_at=NOW)
        self.assertEqual([x["tag"] for x in prepare.eligible_observations(recorded, fork_tag="v7.5.1", now=NOW)], ["v7.10", "v7.9.9"])

    def test_preparation_identity_binds_every_source_and_base(self):
        original = request()
        prepare.validate_request(original)
        for field, value in (("tag", "v7.5.3"), ("fingerprint", "4" * 64),
                             ("base_sha", "5" * 40), ("upstream_sha", "6" * 40)):
            changed = {**original, field: value}
            self.assertNotEqual(prepare.request_identity(changed), original["request_id"])
            with self.subTest(field=field), self.assertRaises(prepare.PolicyError):
                prepare.validate_request(changed)
        for sha in ("main", "0" * 40, "A" * 40, "1" * 39):
            with self.subTest(sha=sha), self.assertRaises(prepare.PolicyError):
                prepare.bind_request(observation(), upstream_sha=sha, base_sha=BASE)


class ControllerPolicyTests(unittest.TestCase):
    def test_allowed_source_paths(self):
        for path in ("Telegram/SourceFiles/main.cpp", "Telegram/Resources/langs/lang.strings", "Telegram/build/version"):
            self.assertEqual(prepare.require_source_path(path), path)

    def test_paths_requiring_owner_review(self):
        paths = (".github/workflows/no-stories-windows.yml", ".GITHUB/scripts/safe.py",
                 "Telegram/build/no-stories/ci.py", "Telegram/build/no-stories/publish_update.py",
                 "Telegram/Resources/no-stories/update/public-key.pem",
                 "Telegram/SourceFiles/core/fork_update.cpp", "Telegram/SourceFiles/updater/main.cpp",
                 "Telegram/SourceFiles/CMakeLists.txt", "Telegram/SourceFiles/AGENTS.md", "AGENTS.md",
                 "Telegram/SourceFiles/.github/probe.cpp", ".gitmodules", "docs/auto-updates.md")
        for path in paths:
            with self.subTest(path=path), self.assertRaises(prepare.PolicyError):
                prepare.require_source_path(path)

    def test_traversal_and_windows_ambiguous_names(self):
        for path in ("../Telegram/SourceFiles/main.cpp", "/Telegram/SourceFiles/main.cpp",
                     "Telegram/SourceFiles/../main.cpp", "Telegram\\SourceFiles\\main.cpp",
                     "C:/Telegram/SourceFiles/main.cpp", "Telegram/SourceFiles/x.cpp:stream",
                     "Telegram/SourceFiles/NUL.cpp", "Telegram/SourceFiles/com1.h",
                     "Telegram/SourceFiles/trailing. ", "Telegram//SourceFiles/main.cpp",
                     "Telegram/SourceFiles/new\nfile.cpp"):
            with self.subTest(path=path), self.assertRaises(prepare.PolicyError):
                prepare.require_source_path(path)

    def test_strict_json_schema_duplicate_keys_and_limits(self):
        for blob in (b'{"schema":1,"schema":1}', b'{"value":NaN}', b'\xff', b'{'):
            with self.subTest(blob=blob), self.assertRaises(prepare.PolicyError):
                prepare.load_json(blob)
        with self.assertRaises(prepare.PolicyError):
            prepare.load_json(b"x" * (prepare.MAX_CONTROL_BYTES + 1))
        bad = control()
        bad["publish"] = True
        with self.assertRaises(prepare.PolicyError):
            prepare.validate_control(bad, request=request(), head_sha=HEAD, changed_paths=bad["changed_paths"])

    def test_control_is_bound_to_trusted_tree(self):
        good = control()
        prepare.validate_control(json.dumps(good).encode(), request=request(), head_sha=HEAD,
                                 changed_paths=good["changed_paths"])
        for field, value in (("head_sha", BASE), ("base_sha", UPSTREAM), ("request_id", "4" * 64),
                             ("changed_paths", ["Telegram/SourceFiles/other.cpp"]), ("schema", True)):
            with self.subTest(field=field), self.assertRaises(prepare.PolicyError):
                prepare.validate_control({**good, field: value}, request=request(), head_sha=HEAD,
                                         changed_paths=good["changed_paths"])

    def test_raw_diff_rejects_truncated_or_forged_records(self):
        path = b"Telegram/SourceFiles/main.cpp"
        good = b":100644 100644 " + BASE.encode() + b" " + HEAD.encode() + b" M\0" + path + b"\0"
        self.assertEqual(prepare.parse_raw_diff(good)[0]["path"], path.decode())
        for bad in (b"", good[:-1], good.replace(b" M\0", b" R100\0"),
                    good.replace(b"100644 100644", b"120000 100644"),
                    good + good, good.replace(path, b".github/workflows/runner.yml")):
            with self.subTest(bad=bad), self.assertRaises(prepare.PolicyError):
                prepare.parse_raw_diff(bad)

    def test_exact_upstream_build_file_allowed_but_adaptation_blocked(self):
        path = "Telegram/build/prepare/prepare.py"
        raw = f":100644 100644 {BASE} {HEAD} M\0{path}\0".encode()
        official = {path: {"mode": "100644", "sha": HEAD}}
        self.assertEqual(prepare.parse_raw_diff(raw, upstream_entries=official)[0]["path"], path)
        for entries in ({}, {path: {"mode": "100644", "sha": UPSTREAM}}):
            with self.subTest(entries=entries), self.assertRaises(prepare.PolicyError):
                prepare.parse_raw_diff(raw, upstream_entries=entries)

    def test_official_entry_never_overrides_hard_protection(self):
        for path in (".github/workflows/no-stories-windows.yml", "AGENTS.md", "Telegram/build/no-stories/ci.py"):
            raw = f":100644 100644 {BASE} {HEAD} M\0{path}\0".encode()
            with self.subTest(path=path), self.assertRaises(prepare.PolicyError):
                prepare.parse_raw_diff(raw, upstream_entries={path: {"mode": "100644", "sha": HEAD}})

    def test_gitlinks_only_existing_paths_exact_upstream(self):
        path = "Telegram/ThirdParty/lib_ui"
        raw = f":160000 160000 {BASE} {HEAD} M\0{path}\0".encode()
        base = {path: {"mode": "160000", "sha": BASE}}
        upstream = {path: {"mode": "160000", "sha": HEAD}}
        self.assertEqual(prepare.parse_raw_diff(raw, upstream_entries=upstream, base_entries=base)[0]["new_sha"], HEAD)
        for prior, official in (({}, upstream), (base, {}), (base, {path: {"mode": "160000", "sha": UPSTREAM}})):
            with self.subTest(prior=prior, official=official), self.assertRaises(prepare.PolicyError):
                prepare.parse_raw_diff(raw, upstream_entries=official, base_entries=prior)
        for raw_change in (f":000000 160000 {'0'*40} {HEAD} A\0{path}\0",
                           f":160000 000000 {BASE} {'0'*40} D\0{path}\0"):
            with self.assertRaises(prepare.PolicyError):
                prepare.parse_raw_diff(raw_change.encode(), upstream_entries=upstream, base_entries=base)

    def test_parse_tree_rejects_object_kind_mismatch(self):
        good = f"160000 commit {BASE}\tTelegram/ThirdParty/lib_ui\0".encode()
        self.assertEqual(prepare.parse_tree(good)["Telegram/ThirdParty/lib_ui"]["sha"], BASE)
        with self.assertRaises(prepare.PolicyError):
            prepare.parse_tree(good.replace(b"commit", b"blob"))


class GitFixtureTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="telegram-prepare-policy-")
        self.repo = Path(self.directory.name)
        self.addCleanup(self.directory.cleanup)
        self.git("init", "-q")
        self.git("config", "user.name", "Synthetic test")
        self.git("config", "user.email", "synthetic@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.write("Telegram/SourceFiles/main.cpp", "int main() { return 0; }\n")
        self.write(".github/workflows/no-stories-windows.yml", "name: trusted\n")
        self.write("Telegram/build/no-stories/ci.py", "# trusted policy\n")
        self.write("Telegram/Resources/no-stories/update/public-key.pem", "synthetic-public-key\n")
        self.base = self.commit("Base")
        self.write("Telegram/SourceFiles/upstream.cpp", "int upstream = 1;\n")
        self.upstream = self.commit("Upstream")
        self.req = request(base_sha=self.base, upstream_sha=self.upstream)

    def git(self, *args, data=None):
        completed = subprocess.run(["git", "-C", str(self.repo), *args], input=data,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15,
                                   check=False, env=dict(os.environ))
        if completed.returncode:
            # These synthetic local commands never authenticate or read remotes.
            # Keep diagnostics short and redact any unexpected URL/userinfo.
            diagnostic = completed.stderr.decode("utf-8", errors="replace")[:1200]
            diagnostic = re.sub(r"https?://\S+", "[URL]", diagnostic)
            raise AssertionError(f"Synthetic Git {args[0]} failed ({completed.returncode}): {diagnostic}")
        return completed.stdout.decode().strip()

    def write(self, path, text):
        destination = self.repo / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding="utf-8", newline="\n")

    def commit(self, title):
        self.git("add", "--all")
        self.git("commit", "-qm", title)
        return self.git("rev-parse", "HEAD")

    def inspect(self, head, paths):
        return prepare.inspect_candidate(self.repo, request=self.req, head_sha=head,
                                         control=control(self.req, head=head, paths=paths))

    def test_actual_safe_git_diff_is_read_only_and_non_publishable(self):
        self.write("Telegram/SourceFiles/main.cpp", "int main() { return 1; }\n")
        head = self.commit("Port")
        paths = ["Telegram/SourceFiles/main.cpp", "Telegram/SourceFiles/upstream.cpp"]
        before = self.git("rev-parse", "HEAD")
        validated = self.inspect(head, paths)
        self.assertEqual(validated["head_sha"], head)
        self.assertFalse(validated["publication_allowed"])
        self.assertFalse(validated["promotion_allowed"])
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_real_upstream_cmake_build_recipe_and_docs_admitted_exactly(self):
        paths = ["Telegram/build/prepare/prepare.py", "CMakeLists.txt", "docs/upstream.md"]
        for path in paths:
            self.write(path, "Official upstream contents\n")
        official = self.commit("Official recipes and docs")
        self.req = request(base_sha=self.base, upstream_sha=official)
        all_paths = paths + ["Telegram/SourceFiles/upstream.cpp"]
        self.assertEqual(self.inspect(official, all_paths)["head_sha"], official)
        self.write("Telegram/build/prepare/prepare.py", "Agent changed build controller\n")
        modified = self.commit("Changed upstream recipe")
        with self.assertRaises(prepare.PolicyError):
            self.inspect(modified, all_paths)

    def test_actual_existing_gitlink_update_requires_official_identity(self):
        path = "Telegram/ThirdParty/lib_ui"
        self.git("update-index", "--add", "--cacheinfo", "160000," + self.base + "," + path)
        self.git("commit", "-qm", "Base gitlink")
        base = self.git("rev-parse", "HEAD")
        self.git("update-index", "--cacheinfo", "160000," + self.upstream + "," + path)
        self.git("commit", "-qm", "Official gitlink update")
        official = self.git("rev-parse", "HEAD")
        self.req = request(base_sha=base, upstream_sha=official)
        self.assertEqual(self.inspect(official, [path])["changed_paths"], [path])
        self.git("update-index", "--cacheinfo", "160000," + base + "," + path)
        self.git("commit", "-qm", "Wrong gitlink update")
        changed = self.git("rev-parse", "HEAD")
        with self.assertRaises(prepare.PolicyError):
            self.inspect(changed, [path])

    def test_upstream_parent_does_not_authorize_rolled_back_version(self):
        self.write("Telegram/build/version", "AppVersion 7005001\nAppVersionStr 7.5.1\n")
        base = self.commit("Fork source version")
        self.write("Telegram/build/version", "AppVersion 7005002\nAppVersionStr 7.5.2\n")
        official = self.commit("New official version")
        self.req = request(base_sha=base, upstream_sha=official)
        self.assertEqual(self.inspect(official, ["Telegram/build/version"])["head_sha"], official)
        self.write("Telegram/build/version", "AppVersion 7005001\nAppVersionStr 7.5.1\n")
        self.write("Telegram/SourceFiles/main.cpp", "int main() { return 1; }\n")
        rollback = self.commit("Roll version back while retaining upstream parent")
        with self.assertRaisesRegex(prepare.PolicyError, "UPSTREAM_VERSION_IDENTITY_MISMATCH"):
            self.inspect(rollback, ["Telegram/SourceFiles/main.cpp"])

    def test_missing_official_version_file_is_rejected(self):
        self.write("Telegram/build/version", "AppVersion 7005002\n")
        official = self.commit("Official version")
        self.req = request(base_sha=self.base, upstream_sha=official)
        self.git("rm", "Telegram/build/version")
        self.git("commit", "-qm", "Delete version")
        head = self.git("rev-parse", "HEAD")
        with self.assertRaisesRegex(prepare.PolicyError, "UPSTREAM_VERSION_IDENTITY_MISMATCH"):
            self.inspect(head, ["Telegram/SourceFiles/upstream.cpp"])

    def test_actual_control_workflow_edit_is_rejected(self):
        self.write(".github/workflows/no-stories-windows.yml", "name: modified\n")
        head = self.commit("Attempt workflow change")
        with self.assertRaises(prepare.PolicyError):
            self.inspect(head, [".github/workflows/no-stories-windows.yml", "Telegram/SourceFiles/upstream.cpp"])

    def test_model_cannot_edit_either_native_feature_fixture(self):
        for path in ("Telegram/SourceFiles/tests/fork_feature_acceptance.cpp",
                     "Telegram/SourceFiles/tests/fork_story_acceptance.cpp",
                     "Telegram/SourceFiles/test/test_scenario.cpp"):
            with self.subTest(path=path), self.assertRaisesRegex(prepare.PolicyError, "UPDATE_TRUST_PATH"):
                prepare._require_non_control_path(path)
        self.assertEqual(prepare._require_non_control_path("Telegram/SourceFiles/ui/widget.cpp"),
                         "Telegram/SourceFiles/ui/widget.cpp")

    def test_actual_admission_and_trust_root_changes_are_rejected(self):
        for path in ("Telegram/build/no-stories/ci.py", "Telegram/Resources/no-stories/update/public-key.pem"):
            with self.subTest(path=path):
                self.write(path, "modified\n")
                head = self.commit("Attempt protected change")
                with self.assertRaises(prepare.PolicyError):
                    self.inspect(head, [path, "Telegram/SourceFiles/upstream.cpp"])

    def test_rename_cannot_launder_protected_path(self):
        self.git("mv", ".github/workflows/no-stories-windows.yml", "Telegram/SourceFiles/renamed.cpp")
        head = self.commit("Rename protected file")
        with self.assertRaises(prepare.PolicyError):
            self.inspect(head, ["Telegram/SourceFiles/renamed.cpp", "Telegram/SourceFiles/upstream.cpp"])

    def test_symlink_entry_rejected_without_creating_windows_symlink(self):
        blob = self.git("hash-object", "-w", "--stdin", data=b"../../../.github/workflows/no-stories-windows.yml")
        self.git("update-index", "--add", "--cacheinfo", "120000," + blob + ",Telegram/SourceFiles/link.cpp")
        self.git("commit", "-qm", "Add symlink")
        head = self.git("rev-parse", "HEAD")
        with self.assertRaises(prepare.PolicyError):
            self.inspect(head, ["Telegram/SourceFiles/link.cpp", "Telegram/SourceFiles/upstream.cpp"])

    def test_upstream_commit_must_be_in_candidate_ancestry(self):
        unrelated = request(base_sha=self.base, upstream_sha=HEAD)
        with self.assertRaises(prepare.PolicyError):
            prepare.inspect_candidate(self.repo, request=unrelated, head_sha=self.upstream,
                                      control=control(unrelated, head=self.upstream))

    def test_explicit_child_environment_preserves_empty_git_config(self):
        # Windows CRT environment restoration may remove an empty native value
        # while Python's os.environ still has it. Do not rely on env=None.
        with mock.patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "codex-fixture.empty", "GIT_CONFIG_VALUE_0": ""}):
            self.assertEqual(self.git("config", "--get", "codex-fixture.empty"), "")
            self.assertEqual(prepare._git(self.repo, "config", "--get", "codex-fixture.empty").strip(), b"")

    def test_patch_size_guard_uses_actual_git_output(self):
        with mock.patch.object(prepare, "MAX_PATCH_BYTES", 16):
            # Explicit limit keeps this a safe, tiny fixture.
            with self.assertRaises(prepare.PolicyError):
                prepare._git(self.repo, "show", "HEAD:Telegram/SourceFiles/main.cpp", limit=16)
        with mock.patch.object(prepare, "MAX_PATCH_BYTES", 16), self.assertRaises(prepare.PolicyError):
            self.inspect(self.upstream, ["Telegram/SourceFiles/upstream.cpp"])


if __name__ == "__main__":
    unittest.main()
