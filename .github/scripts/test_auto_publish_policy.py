#!/usr/bin/env python3
"""Offline real-Git histories and fail-closed release/admission contracts."""

import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import auto_publish_policy as policy


NOW = "2026-12-08T03:00:00Z"  # 04:00 in the Netherlands.
PUBLISHED = "2026-12-06T03:00:00Z"


def version(tag):
    a, b, c = map(int, tag.removeprefix("v").split("."))
    return (f"AppVersion {a * 1000000 + b * 1000 + c}\nAppVersionStrMajor {a}.{b}\n"
            f"AppVersionStrSmall {a}.{b}.{c}\nAppVersionStr {a}.{b}.{c}\nBetaChannel 0\n"
            f"AlphaVersion 0\nAppVersionOriginal {a}.{b}.{c}\n")


class History:
    def __init__(self, parent):
        self.repo = Path(parent) / "fixture"
        self.repo.mkdir()
        self.git("init", "--initial-branch=official")
        self.git("config", "user.name", "Offline fixture")
        self.git("config", "user.email", "fixture@localhost")
        self.git("config", "core.autocrlf", "false")
        self.write("Telegram/build/version", version("v7.5.1"))
        self.write("Telegram/SourceFiles/ui/widget.cpp", "int upstream = 1;\n")
        self.write("Telegram/SourceFiles/ui/quiet.cpp", "int quiet = 0;\n")
        self.write(".github/workflows/build.yml", "trusted: true\n")
        self.write("AGENTS.md", "Existing owner instructions.\n")
        self.write(".gitattributes", "*.cpp merge=fixture-driver\n")
        self.old = self.commit("Official 7.5.1")
        self.git("checkout", "-qb", "fork")
        self.write("Telegram/SourceFiles/ui/quiet.cpp", "int quiet = 1;\n")
        self.write("Telegram/SourceFiles/ui/fork.cpp", "int personal = 1;\n")
        self.base = self.commit("Preserve quiet features")
        self.git("checkout", "official")
        self.write("Telegram/build/version", version("v7.5.2"))
        self.write("Telegram/SourceFiles/ui/widget.cpp", "int upstream = 2;\n")
        self.upstream = self.commit("Official 7.5.2")
        self.config = policy.load_policy()
        # A separate, trusted fixture policy models the adopted immutable anchor;
        # no mock is used for Git inspection, ancestry or merge decisions.
        self.config["initial_upstream_sha"] = self.old
        self.config["initial_installed_anchor"]["source_sha"] = self.base
        self.request = {"schema": 1, "repository": self.config["repository"], "channel": self.config["channel"],
                        "base_sha": self.base, "head_sha": "f" * 40, "baseline_upstream_sha": self.old,
                        "baseline_tag": "v7.5.1", "upstream_sha": self.upstream, "tag": "v7.5.2",
                        "source_fingerprint": "a" * 64, "published_at": PUBLISHED}
        self.candidate()

    def git(self, *args, data=None, allowed=(0,)):
        env = dict(os.environ)
        for key in tuple(env):
            if key.upper().startswith("GIT_"):
                env.pop(key)
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
        result = subprocess.run(["git", "-C", str(self.repo), *args], input=data, capture_output=True,
                                env=env, timeout=30, check=False)
        if result.returncode not in allowed:
            raise AssertionError("Fixture Git failed: " + args[0] + ": " + result.stderr.decode(errors="replace")[:300])
        return result.stdout.decode("utf-8").strip()

    def write(self, name, content):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def official_change(self, path, text):
        self.git("checkout", "--detach", self.upstream)
        self.write(path, text)
        self.upstream = self.commit("Official patch change")
        self.request["upstream_sha"] = self.upstream
        self.candidate()

    def candidate(self, *, extra=None, parents=None):
        raw = self.git("merge-tree", "--write-tree", self.base, self.upstream, allowed=(0, 1))
        tree = raw.splitlines()[0]
        if extra:
            # Model repair represented as an extra tree delta, preserving both
            # original merge parents. This must not pass even if CI is green.
            self.git("checkout", "--detach", self.upstream)
            self.git("read-tree", tree)
            for name, text in extra.items():
                self.write(name, text)
                self.git("add", "--", name)
            tree = self.git("write-tree")
        parents = parents if parents is not None else (self.base, self.upstream)
        args = ["commit-tree", tree]
        for parent in parents:
            args.extend(("-p", parent))
        self.request["head_sha"] = self.git(*args, data=b"Exact candidate\n")
        return self.request["head_sha"]

    def source(self):
        return policy.inspect_source(self.repo, self.request, policy=self.config, now=NOW)

    def evidence(self, source, phase="activate"):
        installed = copy.deepcopy(self.config["initial_installed_anchor"])
        evidence = {"schema": 1, "request_id": source["request_id"], "policy_sha256": source["policy_sha256"],
                    "collected_at": NOW, "current_base_sha": self.base, "current_head_sha": self.request["head_sha"],
                    "current_upstream_sha": self.upstream, "source_fingerprint": self.request["source_fingerprint"],
                    "official_release": {"repository": self.config["upstream_repository"], "tag": self.request["tag"],
                                         "sha": self.upstream, "published_at": PUBLISHED, "fingerprint": "a" * 64,
                                         "draft": False, "prerelease": False, "complete": True},
                    "attempt_status": "active", "installed_anchor": installed,
                    "published_anchor": {"source_sha": self.base, "tag": "v7.5.1", "fork_build": 40011,
                                         "manifest_sha256": "b" * 64},
                    "production_identity": None if phase == "admit" else
                        {"run_id": 51001, "run_number": 51, "run_attempt": 1, "fork_build": 51011},
                    "signed_release_sha256": "c" * 64 if phase == "activate" else None,
                    "checks": {}}
        count = 4 if phase == "admit" else 6 if phase == "stage" else 8
        for index, kind in enumerate(policy.CHECKS[:count]):
            evidence["checks"][kind] = {"status": "success", "head_sha": self.request["head_sha"],
                                         "run_id": 51001 if kind in ("production", "production_packages") else 50000 + index,
                                         "run_attempt": 1, "event": "push" if kind in ("candidate_push", "production") else "workflow_dispatch",
                                         "evidence_sha256": hashlib.sha256(kind.encode()).hexdigest(),
                                         "subject_sha256": policy.proof_subject(source, kind=kind,
                                             production_identity=evidence["production_identity"], installed_anchor=installed,
                                             published_anchor=evidence["published_anchor"], signed_release_sha256=evidence["signed_release_sha256"])}
        return evidence


@unittest.skipUnless(shutil.which("git"), "Git is required for policy histories")
class SourceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.history = History(self.directory.name)

    def assertBlocked(self, code, function=None):
        with self.assertRaisesRegex(policy.PolicyError, code):
            (function or self.history.source)()

    def test_real_clean_merge_has_no_publication_permission(self):
        source = self.history.source()
        self.assertIs(source["publication_allowed"], False)
        self.assertEqual(source["changed_paths"], ["Telegram/SourceFiles/ui/widget.cpp", "Telegram/build/version"])
        self.assertEqual(source["merge_tree"], self.history.git("rev-parse", self.history.request["head_sha"] + "^{tree}"))

    def test_next_patch_uses_advanced_official_anchor_within_same_series(self):
        h = self.history
        first_candidate = h.request["head_sha"]
        prior_official = h.upstream
        h.git("checkout", "--detach", prior_official)
        h.write("Telegram/build/version", version("v7.5.3"))
        h.write("Telegram/SourceFiles/ui/widget.cpp", "int upstream = 3;\n")
        h.upstream = h.commit("Official 7.5.3")
        h.base = first_candidate
        h.request.update(base_sha=first_candidate, baseline_upstream_sha=prior_official,
                         baseline_tag="v7.5.2", upstream_sha=h.upstream, tag="v7.5.3")
        h.candidate()
        self.assertIs(h.source()["publication_allowed"], False)

    def test_candidate_repair_with_exact_merge_parents_is_rejected(self):
        self.history.candidate(extra={"Telegram/SourceFiles/ui/widget.cpp": "int model_fix = 9;\n"})
        self.assertBlocked("CANDIDATE_IS_NOT_EXACT_CLEAN_MERGE")

    def test_upstream_touching_any_fork_feature_file_is_rejected(self):
        self.history.official_change("Telegram/SourceFiles/ui/quiet.cpp", "int quiet = 9;\n")
        self.assertBlocked("FORK_FEATURE_PATH_CHANGED")

    def test_candidate_replacing_fork_feature_is_rejected(self):
        self.history.candidate(extra={"Telegram/SourceFiles/ui/fork.cpp": "int replaced = 1;\n"})
        self.assertBlocked("FORK_FEATURE_PATH_CHANGED")

    def test_one_parent_and_reordered_parent_candidates_are_rejected(self):
        for parents in ((self.history.base,), (self.history.upstream, self.history.base)):
            with self.subTest(parents=parents):
                self.history.candidate(parents=parents)
                self.assertBlocked("EXACT_MERGE_PARENTS_REQUIRED")

    def test_forbidden_official_domains_stop_before_restoration(self):
        for path in (".github/workflows/build.yml", "AGENTS.md", "Telegram/CMakeLists.txt", ".gitmodules",
                     "Telegram/SourceFiles/storage/local.cpp", "Telegram/SourceFiles/core/update_verify.cpp",
                     "Telegram/SourceFiles/main/main_account.cpp", "Telegram/SourceFiles/mtproto/keys.cpp",
                     "Telegram/SourceFiles/ui/password_box.cpp", "Telegram/SourceFiles/tests/test_quiet.cpp",
                     "Telegram/SourceFiles/test/test_main.cpp", "Telegram/SourceFiles/ui/tests/quiet.cpp",
                     "Telegram/Resources/no-stories/update/root-public.pem"):
            with self.subTest(path=path):
                temporary = tempfile.TemporaryDirectory()
                try:
                    fixture = History(temporary.name)
                    fixture.official_change(path, "changed official content\n")
                    with self.assertRaisesRegex(policy.PolicyError, "PROTECTED_UPSTREAM_CHANGE"):
                        fixture.source()
                finally:
                    temporary.cleanup()

    def test_candidate_restoring_incoming_controls_still_rejected(self):
        self.history.official_change(".github/workflows/build.yml", "new: true\n")
        self.history.candidate(extra={".github/workflows/build.yml": "trusted: true\n"})
        self.assertBlocked("PROTECTED_UPSTREAM_CHANGE")

    def test_new_gitlink_is_rejected(self):
        h = self.history
        h.git("checkout", "--detach", h.upstream)
        h.git("update-index", "--add", "--cacheinfo", "160000," + h.old + ",Telegram/SourceFiles/ui/new_module")
        h.git("commit", "-qm", "New submodule")
        h.upstream = h.git("rev-parse", "HEAD")
        h.request["upstream_sha"] = h.upstream
        h.candidate()
        self.assertBlocked("NONREGULAR_OR_EXECUTABLE_CHANGE")

    def test_executable_mode_change_is_rejected(self):
        h = self.history
        h.git("checkout", "--detach", h.upstream)
        h.git("update-index", "--chmod=+x", "Telegram/SourceFiles/ui/widget.cpp")
        h.git("commit", "-qm", "Executable source")
        h.upstream = h.git("rev-parse", "HEAD")
        h.request["upstream_sha"] = h.upstream
        h.candidate()
        self.assertBlocked("NONREGULAR_OR_EXECUTABLE_CHANGE")

    def test_malformed_version_or_beta_cannot_be_a_stable_release(self):
        self.history.official_change("Telegram/build/version", version("v7.5.2").replace("BetaChannel 0", "BetaChannel 1"))
        self.assertBlocked("STABLE_VERSION_IDENTITY_MISMATCH")

    def test_true_directory_file_conflict_cannot_be_manually_resolved(self):
        h = self.history
        h.git("checkout", "--detach", h.base)
        h.write("Telegram/SourceFiles/ui/panel", "Fork file preserved in manual resolution.\n")
        h.base = h.commit("Fork file")
        h.request["base_sha"] = h.base
        h.config["initial_installed_anchor"]["source_sha"] = h.base
        h.git("checkout", "--detach", h.upstream)
        h.write("Telegram/SourceFiles/ui/panel/new.cpp", "Official conflicting directory.\n")
        h.upstream = h.commit("Official directory")
        h.request["upstream_sha"] = h.upstream
        # A manual repair drops the incoming path and preserves the fork file.
        # Parents and final source/version checks still look valid.
        h.git("read-tree", h.base)
        version_blob = h.git("rev-parse", h.upstream + ":Telegram/build/version")
        h.git("update-index", "--cacheinfo", "100644," + version_blob + ",Telegram/build/version")
        tree = h.git("write-tree")
        h.request["head_sha"] = h.git("commit-tree", tree, "-p", h.base, "-p", h.upstream, data=b"Manual conflict repair\n")
        self.assertBlocked("CLEAN_MERGE_REQUIRED")

    def test_case_colliding_directories_are_rejected_without_checkout(self):
        # Build a tree with two differently-cased directory names through the
        # index, because Windows cannot reliably check out such a tree.
        h = self.history
        blob = h.git("rev-parse", h.upstream + ":Telegram/SourceFiles/ui/widget.cpp")
        h.git("read-tree", h.upstream)
        h.git("update-index", "--add", "--cacheinfo", "100644," + blob + ",Telegram/SourceFiles/UI/other.cpp")
        tree = h.git("write-tree")
        h.upstream = h.git("commit-tree", tree, "-p", h.upstream, data=b"Colliding directory\n")
        h.request["upstream_sha"] = h.upstream
        h.candidate()
        self.assertBlocked("CASE_COLLIDING_PATHS")

    def test_missing_local_object_fails_without_network(self):
        self.history.request["head_sha"] = "e" * 40
        self.assertBlocked("GIT_INSPECTION_FAILED")

    def test_local_merge_driver_and_hooks_never_run(self):
        h = self.history
        sentinel = Path(self.directory.name) / "UNSAFE_DRIVER_RAN"
        h.git("config", "merge.fixture-driver.driver", "touch " + sentinel.as_posix())
        hooks = h.repo / ".git" / "hooks"
        hook = hooks / "post-index-change"
        hook.write_text("#!/bin/sh\ntouch '" + sentinel.as_posix() + "'\n", encoding="utf-8")
        hook.chmod(0o755)
        h.source()
        self.assertFalse(sentinel.exists())

    def test_source_repository_index_and_worktree_remain_unchanged(self):
        before_status = self.history.git("status", "--porcelain=v1")
        before_head = self.history.git("rev-parse", "HEAD")
        self.history.source()
        self.assertEqual(before_status, self.history.git("status", "--porcelain=v1"))
        self.assertEqual(before_head, self.history.git("rev-parse", "HEAD"))


class InputTests(unittest.TestCase):
    def test_policy_file_is_the_narrow_adopted_class(self):
        config = policy.load_policy()
        self.assertEqual(config["series"], [7, 5])
        self.assertEqual(config["minimum_age_hours"], 48)
        self.assertEqual(config["initial_installed_anchor"]["fork_build"], 40011)
        self.assertEqual(config["required_checks"], list(policy.CHECKS))

    def test_config_cannot_widen_major_window_cooldown_or_checks(self):
        for key, value in (("series", [7, 6]), ("minimum_age_hours", 0), ("activation_start_hour", 0),
                           ("activation_end_hour", 24), ("activation_timezone", "Europe/Berlin"),
                           ("required_checks", []), ("schema", True), ("evidence_max_age_seconds", 90000)):
            with self.subTest(key=key):
                config = policy.load_policy()
                config[key] = value
                with self.assertRaises(policy.PolicyError):
                    policy.validate_policy(config)

    def test_noncanonical_patch_tags_are_rejected(self):
        for value in ("7.5.2", "v7.5", "v7.5.02", "v7.5.2-beta", "v7.5.2+build", "v7.5.1000", 752, None):
            with self.subTest(value=value), self.assertRaises(policy.PolicyError):
                policy.stable_version(value)

    def test_duplicate_json_unknown_constants_and_oversize_are_rejected(self):
        for data in (b'{"schema":1,"schema":1}', b'{"a":NaN}', b"x" * (policy.MAX_JSON + 1), b"[" * 10000):
            with self.subTest(size=len(data)), self.assertRaises(policy.PolicyError):
                policy.load_json(data)

    def test_unsafe_windows_paths_are_rejected(self):
        for path in (b"../x", b"/x", b"a\\b", b"a:b", b"a/CON.cpp", b"x. /file", b"x/..", b"x\x00y"):
            with self.subTest(path=path), self.assertRaises(policy.PolicyError):
                policy._path(path)


@unittest.skipUnless(shutil.which("git"), "Git is required for policy histories")
class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.history = History(self.directory.name)
        self.source = self.history.source()

    def assess(self, evidence, phase="activate", now=NOW):
        return policy.assess_release(self.source, evidence, phase=phase, policy=self.history.config, now=now)

    def test_admit_and_stage_have_distinct_permissions_without_signature_cycle(self):
        for phase in ("admit", "stage"):
            with self.subTest(phase=phase):
                result = self.assess(self.history.evidence(self.source, phase), phase)
                self.assertIs(result["promotion_allowed"], phase == "admit")
                self.assertIs(result["staging_allowed"], phase == "stage")
                self.assertIs(result["publication_allowed"], False)

    def test_patch_series_floor_and_cooldown_no_security_bypass(self):
        for field, value, code in (("tag", "v7.6.1", "SAME_SERIES_PATCH_REQUIRED"),
                                   ("tag", "v7.5.1", "SAME_SERIES_PATCH_REQUIRED"),
                                   ("baseline_tag", "v7.4.9", "SAME_SERIES_PATCH_REQUIRED"),
                                   ("published_at", "2026-12-06T03:00:01Z", "OFFICIAL_COOLDOWN_NOT_FINISHED"),
                                   ("published_at", "2027-01-01T00:00:00Z", "OFFICIAL_COOLDOWN_NOT_FINISHED")):
            with self.subTest(field=field, value=value):
                request = copy.deepcopy(self.history.request)
                request[field] = value
                with self.assertRaisesRegex(policy.PolicyError, code):
                    policy.validate_request(request, self.history.config, now=NOW)

    def test_cooldown_exact_boundary_is_inclusive(self):
        policy.validate_request(self.history.request, self.history.config, now=NOW)

    def test_naive_clock_or_boolean_counter_is_rejected(self):
        with self.assertRaises(policy.PolicyError):
            self.assess(self.history.evidence(self.source), now="2026-12-08T03:00:00")
        evidence = self.history.evidence(self.source, "stage")
        evidence["production_identity"]["fork_build"] = True
        with self.assertRaises(policy.PolicyError):
            self.assess(evidence, "stage")

    def test_missing_failed_skipped_or_unknown_proof_cannot_pass(self):
        for name in policy.CHECKS:
            for status in (None, "failure", "skipped", "cancelled", "unknown"):
                with self.subTest(name=name, status=status):
                    evidence = self.history.evidence(self.source)
                    if status is None:
                        evidence["checks"].pop(name)
                    else:
                        evidence["checks"][name]["status"] = status
                    with self.assertRaises(policy.PolicyError):
                        self.assess(evidence)

    def test_dispatch_cannot_replace_actual_push_admission(self):
        for name in ("candidate_push", "production"):
            with self.subTest(name=name):
                evidence = self.history.evidence(self.source)
                evidence["checks"][name]["event"] = "workflow_dispatch"
                with self.assertRaisesRegex(policy.PolicyError, "ACTUAL_PUSH_ADMISSION_REQUIRED"):
                    self.assess(evidence)

    def test_stale_future_or_unknown_facts_fail(self):
        for timestamp in ("2026-12-08T02:44:59Z", "2026-12-08T03:00:01Z"):
            evidence = self.history.evidence(self.source)
            evidence["collected_at"] = timestamp
            with self.subTest(timestamp=timestamp), self.assertRaisesRegex(policy.PolicyError, "FRESH_FACTS_REQUIRED"):
                self.assess(evidence)

    def test_source_or_policy_fingerprint_and_head_changes_fail(self):
        for field in ("policy_sha256", "request_id", "current_base_sha", "current_head_sha", "current_upstream_sha", "source_fingerprint"):
            with self.subTest(field=field):
                evidence = self.history.evidence(self.source)
                evidence[field] = "d" * (64 if "sha256" in field or "fingerprint" in field or field == "request_id" else 40)
                with self.assertRaises(policy.PolicyError):
                    self.assess(evidence)

    def test_mutated_or_withdrawn_official_release_fails(self):
        for field, value in (("draft", True), ("prerelease", True), ("complete", False), ("complete", 1),
                             ("tag", "v7.5.3"), ("sha", "b" * 40), ("fingerprint", "d" * 64),
                             ("published_at", "2026-12-06T02:59:59Z")):
            with self.subTest(field=field):
                evidence = self.history.evidence(self.source)
                evidence["official_release"][field] = value
                with self.assertRaises(policy.PolicyError):
                    self.assess(evidence)

    def test_no_blind_retry_from_unknown_failed_or_consumed_claim(self):
        for status in ("unknown", "failed", "cancelled", "published", "not_claimed"):
            evidence = self.history.evidence(self.source)
            evidence["attempt_status"] = status
            with self.subTest(status=status), self.assertRaisesRegex(policy.PolicyError, "DURABLE_ATTEMPT_NOT_ACTIVE"):
                self.assess(evidence)

    def test_changed_initial_installed_anchor_or_stale_prebootstrap_fails(self):
        for field, value in (("fork_build", 40010), ("source_sha", "a" * 40), ("verifier_sha256", "d" * 64),
                             ("confirmation_ref", "invented-reference"), ("tag", "v7.3.3")):
            evidence = self.history.evidence(self.source)
            evidence["installed_anchor"][field] = value
            with self.subTest(field=field), self.assertRaises(policy.PolicyError):
                self.assess(evidence)

    def test_counter_must_match_production_attempt_and_increase_both_anchors(self):
        for counter, published_counter in ((51009, 40011), (51012, 40011), (51011, 51011), (51011, 52011)):
            evidence = self.history.evidence(self.source, "stage")
            evidence["production_identity"]["fork_build"] = counter
            evidence["published_anchor"]["fork_build"] = published_counter
            with self.subTest(counter=counter, previous=published_counter), self.assertRaises(policy.PolicyError):
                self.assess(evidence, "stage")

    def test_production_package_from_another_run_is_rejected(self):
        evidence = self.history.evidence(self.source, "stage")
        evidence["checks"]["production_packages"]["run_id"] += 1
        with self.assertRaisesRegex(policy.PolicyError, "PRODUCTION_PROOF_RUN_MISMATCH"):
            self.assess(evidence, "stage")

    def test_different_signed_payload_or_old_verifier_cannot_reuse_proof(self):
        evidence = self.history.evidence(self.source)
        evidence["signed_release_sha256"] = "e" * 64
        with self.assertRaisesRegex(policy.PolicyError, "CHECK_SUBJECT_MISMATCH"):
            self.assess(evidence)

    def test_proof_for_other_candidate_cannot_be_replayed(self):
        evidence = self.history.evidence(self.source, "admit")
        evidence["checks"]["startup"]["head_sha"] = "e" * 40
        with self.assertRaisesRegex(policy.PolicyError, "REQUIRED_CHECK_NOT_SUCCESSFUL"):
            self.assess(evidence, "admit")

    def test_unknown_extra_fields_and_checks_are_rejected(self):
        for level in ("evidence", "proof", "checks"):
            evidence = self.history.evidence(self.source)
            if level == "evidence":
                evidence["owner_override"] = True
            elif level == "proof":
                evidence["checks"]["startup"]["agent_says_ok"] = True
            else:
                evidence["checks"]["unregistered"] = evidence["checks"]["startup"]
            with self.subTest(level=level), self.assertRaises(policy.PolicyError):
                self.assess(evidence)

    def test_later_phase_proof_cannot_be_injected_into_admit(self):
        evidence = self.history.evidence(self.source, "admit")
        evidence["checks"]["production"] = copy.deepcopy(evidence["checks"]["candidate_push"])
        with self.assertRaisesRegex(policy.PolicyError, "CHECK_SET_PHASE_MISMATCH"):
            self.assess(evidence, "admit")


try:
    ZoneInfo("Europe/Amsterdam")
    HAS_IANA = True
except ZoneInfoNotFoundError:
    HAS_IANA = False


class NightTests(unittest.TestCase):
    @unittest.skipUnless(HAS_IANA, "Host has no IANA database; Linux CI must run these")
    def test_boundaries_and_summer_offset(self):
        for at, allowed in (("2026-12-08T01:59:59Z", False), ("2026-12-08T02:00:00Z", True),
                            ("2026-12-08T04:59:59Z", True), ("2026-12-08T05:00:00Z", False),
                            ("2026-07-08T00:59:59Z", False), ("2026-07-08T01:00:00Z", True),
                            ("2026-07-08T04:00:00Z", False)):
            with self.subTest(at=at):
                self.assertIs(policy.activation_window_allowed(now=at), allowed)

    @unittest.skipUnless(HAS_IANA, "Host has no IANA database; Linux CI must run these")
    def test_both_dst_transition_dates_use_dutch_wall_clock(self):
        for at, allowed in (("2027-03-28T00:59:59Z", False), ("2027-03-28T01:00:00Z", True),
                            ("2027-03-28T04:00:00Z", False), ("2027-10-31T01:59:59Z", False),
                            ("2027-10-31T02:00:00Z", True), ("2027-10-31T05:00:00Z", False)):
            with self.subTest(at=at):
                self.assertIs(policy.activation_window_allowed(now=at), allowed)

    def test_missing_timezone_database_is_a_failure(self):
        with mock.patch.object(policy, "ZoneInfo", side_effect=ZoneInfoNotFoundError("missing")):
            with self.assertRaisesRegex(policy.PolicyError, "ACTIVATION_TIMEZONE_UNAVAILABLE"):
                policy.activation_window_allowed(now=NOW)

    @unittest.skipUnless(HAS_IANA and shutil.which("git"), "IANA database and Git required")
    def test_daytime_ready_release_defers_without_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            history = History(directory)
            source = history.source()
            evidence = history.evidence(source)
            evidence["collected_at"] = "2026-12-08T14:00:00Z"
            result = policy.assess_release(source, evidence, phase="activate", policy=history.config, now=evidence["collected_at"])
            self.assertEqual(result["status"], "deferred")
            self.assertIs(result["publication_allowed"], False)
            evidence["collected_at"] = NOW
            result = policy.assess_release(source, evidence, phase="activate", policy=history.config, now=NOW)
            self.assertIs(result["publication_allowed"], True)
            self.assertIs(result["promotion_allowed"], False)
            self.assertIs(result["staging_allowed"], False)


if __name__ == "__main__":
    unittest.main()
