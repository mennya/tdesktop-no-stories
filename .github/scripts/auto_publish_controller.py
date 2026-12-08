#!/usr/bin/env python3
"""Trusted, one-action-at-a-time automatic release controller.

Run only the reviewed protected-branch copy. Plan performs remote GETs only;
advance independently repeats planning, records a CAS intent, and performs at
most one external action. A lost action response is reconciled read-only and
never retried. No candidate executable, checkout, model or signing key is used.
"""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import hmac
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
import urllib.request
import uuid
import zipfile

import auto_publish_policy as policy
import prepare_candidate as preparation
import release_watch as watch
import update_prepare


REPOSITORY = "mennya/tdesktop-no-stories"
RELEASE_BRANCH = "codex/no-stories"
WORKFLOW = ".github/workflows/auto-publish-fork-update.yml"
BUILD_WORKFLOW = ".github/workflows/no-stories-windows.yml"
PUBLISH_WORKFLOW = ".github/workflows/publish-fork-update.yml"
WATCH_WORKFLOW = ".github/workflows/release-watch.yml"
STATE_FIELD = "auto_publication_v1"
MAX_RECORDS = 256
MAX_SMALL_ARCHIVE = 512_000
MAX_SMALL_JSON = 128_000
ACTIVE = {"candidate_pending", "production_pending", "stage_pending", "ready", "activation_pending"}
TERMINAL = {"published", "blocked", "unknown"}
ACTIONS = {"create_candidate", "promote", "stage", "retain_fixture_release", "retain_fixture_asset", "activate"}
ROOT = Path(__file__).resolve().parents[2]
GUI_CASES = {"stories_hidden", "strict_mute", "personal_avatars", "account_isolation", "restart_persistence"}
GUI_NEGATIVE_CONTROLS = {"actual_stories_widget", "unmuted_attention", "personal_photo_pixels", "forced_failure_tripwire"}


class ControllerError(ValueError):
    def __init__(self, code, *, uncertain=False):
        super().__init__(code)
        self.code, self.uncertain = code, uncertain


def fail(code, **kwargs):
    raise ControllerError(code, **kwargs)


def stamp(at=None):
    return policy._time(at if at is not None else datetime.now(timezone.utc)).isoformat(timespec="seconds").replace("+00:00", "Z")


def digest(value):
    return hashlib.sha256(policy._canonical(value)).hexdigest()


def positive(value, maximum=2**63 - 1):
    return type(value) is int and 0 < value <= maximum


def require_context(env, config):
    if env.get("TELEGRAM_AUTO_PUBLISH_ENABLED") != "true":
        fail("AUTO_PUBLICATION_DISABLED")
    if env.get("TELEGRAM_AUTO_PUBLISH_POLICY_SHA256") != policy.policy_digest(config):
        fail("APPROVED_POLICY_DIGEST_MISMATCH")
    if (env.get("GITHUB_REPOSITORY") != REPOSITORY
            or env.get("GITHUB_REF") != "refs/heads/" + RELEASE_BRANCH
            or env.get("GITHUB_WORKFLOW_REF") != REPOSITORY + "/" + WORKFLOW + "@refs/heads/" + RELEASE_BRANCH
            or env.get("GITHUB_EVENT_NAME") not in ("workflow_run", "schedule", "workflow_dispatch")):
        fail("TRUSTED_CONTROLLER_CONTEXT_REQUIRED")
    if not re.fullmatch(r"[1-9][0-9]{0,17}", env.get("GITHUB_RUN_ID", "")):
        fail("CONTROLLER_RUN_ID_INVALID")
    return True


def publication_dispatch_headers():
    """Use only the separate ephemeral workflow token for the fixed dispatch.

    The installation token remains contents-write/actions-read. It must not be
    used as a fallback dispatch/rerun credential, including bad workflow wiring.
    No credential value is returned in a receipt, diagnostic, or command line.
    """
    token = os.environ.get("TELEGRAM_PUBLICATION_DISPATCH_TOKEN", "")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,2048}", token):
        fail("PUBLICATION_DISPATCH_TOKEN_REQUIRED")
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        installation = os.environ.get(name, "")
        if installation and hmac.compare_digest(token.encode(), installation.encode()):
            fail("SEPARATE_PUBLICATION_DISPATCH_TOKEN_REQUIRED")
    return {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "Telegram-Publication-Controller", "Content-Type": "application/json",
            "Authorization": "Bearer " + token}


def ledger(state, config):
    value = state.get(STATE_FIELD)
    if value is None:
        return {"schema": 1, "policy_sha256": policy.policy_digest(config), "records": {}, "published_anchor": None}
    policy._object(value, {"schema", "policy_sha256", "records", "published_anchor"}, "AUTO_LEDGER")
    if type(value["schema"]) is not int or value["schema"] != 1 or value["policy_sha256"] != policy.policy_digest(config):
        fail("AUTO_LEDGER_POLICY_MISMATCH")
    records = value["records"]
    if not isinstance(records, dict) or len(records) > MAX_RECORDS:
        fail("AUTO_LEDGER_CAPACITY")
    inflight = 0
    for key, record in records.items():
        if not isinstance(record, dict) or record.get("request_id") != key:
            fail("AUTO_RECORD_IDENTITY_INVALID")
        policy._digest(key)
        if record.get("status") not in ACTIVE | TERMINAL:
            fail("AUTO_RECORD_STATUS_INVALID")
        if record.get("request_id") != policy.request_id(record.get("request"), config):
            fail("AUTO_RECORD_REQUEST_MISMATCH")
        if record.get("branch") != candidate_branch(record["request"], config):
            fail("AUTO_RECORD_BRANCH_MISMATCH")
        intent = record.get("intent")
        if intent is not None:
            policy._object(intent, {"id", "action", "status", "created_at", "controller_run"}, "AUTO_INTENT")
            if (not re.fullmatch(r"[0-9a-f]{32}", intent["id"]) or intent["action"] not in ACTIONS
                    or intent["status"] not in ("pending", "confirmed", "unknown")):
                fail("AUTO_INTENT_INVALID")
        inflight += record["status"] in ACTIVE or record["status"] == "unknown"
    if inflight > 1:
        fail("MULTIPLE_ACTIVE_RELEASES")
    return copy.deepcopy(value)


def candidate_branch(request, config):
    key = policy.request_id(request, config)
    return "codex/candidate/auto-strict-" + request["tag"][1:].replace(".", "-") + "-" + key[:20]


def small_json_archive(raw, artifact, filename):
    """One exact regular file, digest authenticated before ZIP/JSON parsing."""
    if (not isinstance(raw, bytes) or len(raw) > MAX_SMALL_ARCHIVE
            or artifact.get("digest") != "sha256:" + hashlib.sha256(raw).hexdigest()
            or artifact.get("expired") is not False):
        fail("PROOF_ARTIFACT_DIGEST_INVALID")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if (archive.comment or len(entries) != 1 or entries[0].filename != filename
                    or entries[0].file_size > MAX_SMALL_JSON or entries[0].flag_bits & 1
                    or (entries[0].external_attr >> 16) & 0o170000 not in (0, 0o100000)):
                fail("PROOF_ARTIFACT_INVENTORY_INVALID")
            data = archive.read(entries[0])
            result = policy.load_json(data)
            if not isinstance(result, dict):
                fail("PROOF_DOCUMENT_INVALID")
            return result, hashlib.sha256(data).hexdigest()
    except (zipfile.BadZipFile, RuntimeError, EOFError, OSError):
        fail("PROOF_ARCHIVE_INVALID")


def require_run(run, *, head, branch, path, event):
    if (not isinstance(run, dict) or not positive(run.get("id")) or not positive(run.get("run_number"))
            or not positive(run.get("run_attempt"), 99) or run.get("head_sha") != head
            or run.get("head_branch") != branch or run.get("path") != path or run.get("event") != event
            or (run.get("repository") or {}).get("full_name") != REPOSITORY
            or (run.get("head_repository") or {}).get("full_name") != REPOSITORY):
        fail("WORKFLOW_RUN_IDENTITY_INVALID")
    if run.get("status") != "completed":
        return False
    if run.get("conclusion") != "success":
        fail("WORKFLOW_RUN_NOT_SUCCESSFUL")
    return True


def require_jobs(jobs, head, required):
    if not isinstance(jobs, list) or len(jobs) > 100:
        fail("WORKFLOW_JOBS_INCOMPLETE")
    names = [item.get("name") for item in jobs]
    if len(set(names)) != len(names):
        fail("WORKFLOW_JOB_NAMES_AMBIGUOUS")
    for name, steps in required.items():
        found = [job for job in jobs if job.get("name") == name]
        if len(found) != 1:
            fail("REQUIRED_WORKFLOW_JOB_MISSING")
        job = found[0]
        if job.get("status") != "completed" or job.get("conclusion") != "success" or job.get("head_sha") != head:
            fail("REQUIRED_WORKFLOW_JOB_FAILED")
        actual = job.get("steps")
        if not isinstance(actual, list) or len({step.get("name") for step in actual}) != len(actual):
            fail("WORKFLOW_STEPS_AMBIGUOUS")
        for expected in steps:
            found = [step for step in actual if step.get("name") == expected]
            if len(found) != 1 or found[0].get("status") != "completed" or found[0].get("conclusion") != "success":
                fail("REQUIRED_WORKFLOW_STEP_NOT_EXECUTED")
        if "Windows" in name and "windows-2022" not in job.get("labels", []):
            fail("HOSTED_WINDOWS_PROOF_REQUIRED")


def require_producer(value, run):
    producer = value.get("producer")
    if (not isinstance(producer, dict) or producer.get("run_id") != run["id"]
            or producer.get("run_attempt") != run["run_attempt"]
            or producer.get("workflow_sha", producer.get("workflow_commit")) != run["head_sha"]):
        fail("PROOF_PRODUCER_MISMATCH")


def validate_startup(report, request):
    if (type(report.get("schema")) is not int or report["schema"] != 1 or report.get("status") != "passed"
            or report.get("expected_commit") != request["head_sha"] or report.get("scope") != "isolated-startup-smoke"):
        fail("ACTUAL_STARTUP_PROOF_REQUIRED")
    checks = {"archive_checksum", "safe_paths", "no_account_data", "manifest_identity", "executables_hashes",
              "executables_amd64", "portable_marker", "archive_crc"}
    if not isinstance(report.get("checks"), dict) or set(report["checks"]) != checks or any(v is not True for v in report["checks"].values()):
        fail("STARTUP_PACKAGE_CHECKS_INCOMPLETE")
    launch, package = report.get("launch", {}), report.get("package", {})
    if (launch.get("performed") is not True or launch.get("requested") is not True
            or type(launch.get("survived_seconds")) is not int or launch["survived_seconds"] < 10
            or launch.get("owned_process_stopped") is not True or launch.get("task_directory_removed") is not True
            or package.get("commit") != request["head_sha"] or package.get("build_kind") != "verification"
            or package.get("platform") != "windows-x64" or package.get("version") != request["tag"][1:]):
        fail("STARTUP_OR_PACKAGE_IDENTITY_INVALID")
    policy._digest(package.get("sha256"))


def validate_features(report, request, run):
    if (type(report.get("schema")) is not int or report["schema"] != 1
            or report.get("kind") != "telegram-fork-feature-acceptance" or report.get("status") != "passed"
            or report.get("source_commit") != request["head_sha"] or report.get("repository") != REPOSITORY
            or report.get("isolated_profile") is not True or report.get("network_denial_verified") is not True):
        fail("ACTUAL_FORK_FEATURE_PROOF_REQUIRED")
    require_producer(report, run)
    policy._digest(report.get("executable_sha256"))
    cases = report.get("cases")
    if not isinstance(cases, dict) or set(cases) != GUI_CASES or any(value != "passed" for value in cases.values()):
        fail("FORK_FEATURE_MATRIX_INCOMPLETE")
    controls = report.get("negative_controls")
    if (not isinstance(controls, dict) or set(controls) != GUI_NEGATIVE_CONTROLS
            or any(value != "detected" for value in controls.values())):
        fail("FORK_FEATURE_NEGATIVE_CONTROLS_REQUIRED")


def _cas(store, config, key, expected, replacement, *, published_anchor=None):
    """Known CAS conflict gets one fresh merge; uncertainty only gets a GET."""
    for retry in range(2):
        state = store.load()
        current = ledger(state, config)
        if current["records"].get(key) != expected:
            fail("AUTO_LEDGER_RECORD_CHANGED")
        if key not in current["records"] and len(current["records"]) >= MAX_RECORDS:
            fail("AUTO_LEDGER_CAPACITY")
        current["records"][key] = copy.deepcopy(replacement)
        if published_anchor is not None:
            current["published_anchor"] = copy.deepcopy(published_anchor)
        state[STATE_FIELD] = current
        ledger(state, config)
        try:
            store.save(state)
            return replacement
        except watch.WatchError as error:
            if error.uncertain:
                fresh = ledger(store.load(), config)
                if fresh["records"].get(key) == replacement and (published_anchor is None or fresh["published_anchor"] == published_anchor):
                    return replacement
                fail("AUTO_LEDGER_WRITE_OUTCOME_UNKNOWN", uncertain=True)
            if error.code == "STATE_HTTP_409" and retry == 0:
                continue
            fail("AUTO_LEDGER_WRITE_REJECTED")
    fail("AUTO_LEDGER_CAS_CONFLICT")


class Controller:
    """State machine; the backend supplies authenticated facts, never agent claims."""
    def __init__(self, store, backend, config, *, clock=None, controller_run="0"):
        self.store, self.backend = store, backend
        self.config = policy.validate_policy(config)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.controller_run = controller_run

    def plan(self, *, watch_run=None, watch_attempt=None):
        state = self.store.load()
        current = ledger(state, self.config)
        active = [r for r in current["records"].values() if r["status"] in ACTIVE or r["status"] == "unknown"]
        if active:
            record = active[0]
            if (record.get("intent") or {}).get("status") in ("pending", "unknown"):
                observed = self.backend.reconcile(record)
                if observed and observed.get("waiting"):
                    return {"status": "waiting", "action": None, "record": record}
                return {"status": "reconcile", "action": None, "record": record, "observed": observed}
            if record["status"] == "activation_pending":
                observed = self.backend.reconcile(record)
                if observed and observed.get("waiting"):
                    return {"status": "waiting", "action": None, "record": record}
                return {"status": "reconcile", "action": None, "record": record, "observed": observed}
            facts = self.backend.collect(record, current["published_anchor"], self.clock())
            if facts.get("waiting"):
                return {"status": "waiting", "action": None, "record": record}
            source = facts["source"]
            phase = {"candidate_pending": "admit", "production_pending": "stage", "stage_pending": "activate", "ready": "activate"}.get(record["status"])
            result = policy.assess_release(source, facts["evidence"], phase=phase, policy=self.config, now=self.clock())
            action = {"admit": "promote", "stage": "stage", "activate": "activate"}[phase]
            if phase == "activate":
                fixture, fixture_action = self.backend.fixture_plan(record, facts)
                facts["verifier_fixture"] = fixture
                if fixture_action:
                    return {"status": "ready", "action": fixture_action, "record": record, "facts": facts}
            if phase == "activate" and not result["publication_allowed"]:
                return {"status": "deferred", "action": None, "record": record, "facts": facts}
            return {"status": "ready", "action": action, "record": record, "facts": facts}
        if watch_run is None:
            return {"status": "idle", "action": None}
        request, source, provenance = self.backend.prepare(watch_run, watch_attempt, self.clock())
        if request is None:
            return {"status": "no_eligible_release", "action": None}
        key = policy.request_id(request, self.config)
        if key in current["records"]:
            return {"status": "already_claimed", "action": None, "record": current["records"][key]}
        if len(current["records"]) >= MAX_RECORDS:
            fail("AUTO_LEDGER_CAPACITY")
        record = {"request_id": key, "request": request, "branch": candidate_branch(request, self.config),
                  "status": "candidate_pending", "intent": None, "source": source, "watch": provenance,
                  "created_at": stamp(self.clock()), "stage_run": None, "stage_attempt": None}
        return {"status": "ready", "action": "create_candidate", "record": record, "expected": None}

    def advance(self, **kwargs):
        planned = self.plan(**kwargs)
        record, action = planned.get("record"), planned.get("action")
        if planned["status"] == "reconcile":
            observed = planned["observed"]
            if observed is None:
                fail("EXTERNAL_ACTION_OUTCOME_UNKNOWN", uncertain=True)
            replacement = self.backend.apply_observation(record, observed)
            _cas(self.store, self.config, record["request_id"], record, replacement,
                 published_anchor=observed.get("published_anchor"))
            return self.receipt(replacement, "reconciled", None)
        if action is None:
            return self.receipt(record, planned["status"], None)
        expected = planned.get("expected", record)
        pending = copy.deepcopy(record)
        intent = {"id": uuid.uuid4().hex, "action": action, "status": "pending",
                  "created_at": stamp(self.clock()), "controller_run": self.controller_run}
        pending["intent"] = intent
        if action == "stage":
            pending["stage_intent_id"] = intent["id"]
        if planned.get("facts"):
            pending["evidence"] = planned["facts"]["evidence"]
            pending["source"] = planned["facts"]["source"]
            for name in ("stage_run", "stage_attempt", "stage_proof", "production_identity", "verifier_fixture"):
                if name in planned["facts"]:
                    pending[name] = planned["facts"][name]
        _cas(self.store, self.config, record["request_id"], expected, pending)
        try:
            observed = self.backend.execute(action, pending)
        except (ControllerError, watch.WatchError) as error:
            # Do not repeat this write. Even a known rejection consumes the
            # automatic attempt; an operator may explicitly diagnose/re-arm.
            observed = self.backend.reconcile(pending)
            if observed is None:
                replacement = copy.deepcopy(pending)
                replacement["status"] = "unknown" if getattr(error, "uncertain", True) else "blocked"
                replacement["intent"]["status"] = "unknown"
                replacement["error"] = "EXTERNAL_ACTION_OUTCOME_UNKNOWN" if replacement["status"] == "unknown" else "EXTERNAL_ACTION_REJECTED"
                _cas(self.store, self.config, record["request_id"], pending, replacement)
                raise ControllerError(replacement["error"], uncertain=replacement["status"] == "unknown") from None
        replacement = self.backend.apply_observation(pending, observed)
        _cas(self.store, self.config, record["request_id"], pending, replacement,
             published_anchor=observed.get("published_anchor"))
        return self.receipt(replacement, "advanced", action)

    @staticmethod
    def receipt(record, status, action):
        result = {"schema": 1, "status": status, "action": action,
                  "publication_allowed": False, "promotion_allowed": False}
        if record:
            result.update(request_id=record["request_id"], head_sha=record["request"]["head_sha"],
                          state=record["status"], intent_id=(record.get("intent") or {}).get("id"))
        return result


def trusted_module(name, filename):
    specification = importlib.util.spec_from_file_location(name, ROOT / "Telegram/build/no-stories" / filename)
    module = importlib.util.module_from_spec(specification)
    sys.path.insert(0, str(ROOT / "Telegram/build/no-stories"))
    specification.loader.exec_module(module)
    return module


def retained_anchors(seed, records):
    anchors = {}
    identities = {}
    for anchor in seed:
        if anchor.get("id") in anchors:
            fail("DUPLICATE_RETAINED_VERIFIER")
        anchors[anchor["id"]] = copy.deepcopy(anchor)
    for record in records:
        if record["status"] != "published":
            continue
        anchor = record.get("verifier_fixture")
        if (not isinstance(anchor, dict) or anchor.get("source_commit") != record["request"]["head_sha"]
                or "v" + anchor.get("version", "") != record["request"]["tag"]):
            fail("PUBLISHED_VERIFIER_FIXTURE_NOT_RETAINED")
        previous = anchors.get(anchor.get("id"))
        if previous is not None and previous != anchor:
            fail("RETAINED_VERIFIER_IDENTITY_CHANGED")
        anchors[anchor["id"]] = copy.deepcopy(anchor)
    if not 1 <= len(anchors) <= 32:
        fail("RETAINED_VERIFIER_CAPACITY_REQUIRES_MAINTENANCE")
    for anchor in anchors.values():
        key = (anchor.get("source_commit"), anchor.get("fork_build"))
        if key in identities:
            fail("DUPLICATE_RETAINED_VERIFIER")
        identities[key] = anchor["id"]
    return sorted(anchors.values(), key=lambda a: (policy.stable_version("v" + a["version"]), a["fork_build"], a["source_commit"]))


class GitHubBackend:
    def __init__(self, repo, config, *, http=None):
        self.repo, self.config = Path(repo), config
        self.http = http or watch.Http()
        self.ci = trusted_module("auto_release_admission", "ci.py")
        self.publisher = trusted_module("auto_release_artifacts", "publish_update.py")
        self.compatibility = trusted_module("auto_release_compatibility", "verify_installed_compatibility.py")

    def api(self, path):
        result, _ = self.http.json("AUTO_READ", "https://api.github.com/" + path, watch.gh_headers())
        return result

    def ref(self, branch):
        result = self.api("repos/" + REPOSITORY + "/git/matching-refs/heads/" + branch)
        if not isinstance(result, list) or len(result) > 10:
            fail("REMOTE_REF_LIST_INVALID")
        exact = [r for r in result if r.get("ref") == "refs/heads/" + branch]
        if not exact:
            return None
        if len(exact) != 1 or exact[0].get("object", {}).get("type") != "commit":
            fail("REMOTE_REF_INVALID")
        return policy._sha(exact[0]["object"]["sha"])

    def ensure(self, sha, *, official=False):
        code, _ = preparation._git(self.repo, "cat-file", "-e", sha + "^{commit}", allowed=(0, 1, 128), limit=128)
        if code:
            url = preparation.UPSTREAM_URL if official else preparation.REPOSITORY_URL
            preparation._git(self.repo, "fetch", "--no-tags", "--", url, sha, timeout=180)

    def clean_commit(self, base, upstream, tag, publication_time, identity):
        # Only local object data enters this fresh bare repository. In
        # particular, source repo merge-driver configuration cannot execute.
        _, raw = policy._git(self.repo, "rev-parse", "--path-format=absolute", "--git-path", "objects", limit=4096)
        objects = Path(raw.decode("utf-8").strip()).resolve(strict=True)
        if not objects.is_dir() or any(c in str(objects) for c in "\r\n\0"):
            fail("SOURCE_OBJECT_STORE_INVALID")
        with tempfile.TemporaryDirectory(prefix="strict-release-objects-") as temporary:
            isolated = Path(temporary)
            policy._git(isolated, "init", "--bare", "--template=", ".", limit=4096)
            (isolated / "objects/info/alternates").write_bytes((objects.as_posix() + "\n").encode())
            code, raw = policy._git(isolated, "merge-tree", "--write-tree", "--no-messages", base, upstream, allowed=(0, 1))
            if code:
                fail("CLEAN_MERGE_REQUIRED")
            tree = policy._sha(raw.decode("ascii").strip())
            date = policy._time(publication_time).isoformat()
            env = {"GIT_AUTHOR_NAME": "Telegram strict update", "GIT_AUTHOR_EMAIL": "actions@users.noreply.github.com",
                   "GIT_COMMITTER_NAME": "Telegram strict update", "GIT_COMMITTER_EMAIL": "actions@users.noreply.github.com",
                   "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
            _, raw = preparation._git(isolated, "commit-tree", tree, "-p", base, "-p", upstream,
                                      data=("Strict Telegram " + tag + "\n\nIdentity: " + identity + "\n").encode(),
                                      limit=128, extra_env=env)
            head = policy._sha(raw.decode("ascii").strip())
            # Copy only trusted Git's newly generated loose objects, without a
            # checkout, fetch helper, config or candidate file execution.
            for directory in (isolated / "objects").iterdir():
                if not re.fullmatch(r"[0-9a-f]{2}", directory.name):
                    continue
                for source in directory.iterdir():
                    if not re.fullmatch(r"[0-9a-f]{38}", source.name) or source.is_symlink() or source.stat().st_size > policy.MAX_TREE:
                        fail("GENERATED_GIT_OBJECT_INVALID")
                    destination = objects / directory.name / source.name
                    destination.parent.mkdir(exist_ok=True)
                    if not destination.exists():
                        with destination.open("xb") as output:
                            output.write(source.read_bytes())
            return head

    def runs(self, *, head=None, path=None):
        query = "?per_page=100" + ("&head_sha=" + head if head else "")
        result = self.api("repos/" + REPOSITORY + "/actions/runs" + query)
        if not isinstance(result.get("workflow_runs"), list) or result.get("total_count", 0) > 100:
            fail("WORKFLOW_RUN_HISTORY_INCOMPLETE")
        return [r for r in result["workflow_runs"] if path is None or r.get("path") == path]

    def jobs(self, run):
        result = self.api(f"repos/{REPOSITORY}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")
        if result.get("total_count", 0) > 100:
            fail("WORKFLOW_JOBS_INCOMPLETE")
        return result.get("jobs")

    def artifact_meta(self, run, name):
        result = self.api(f"repos/{REPOSITORY}/actions/runs/{run['id']}/artifacts?per_page=100")
        if result.get("total_count", 0) > 100:
            fail("WORKFLOW_ARTIFACTS_INCOMPLETE")
        matches = [a for a in result.get("artifacts", []) if a.get("name") == name]
        if (len(matches) != 1 or matches[0].get("expired") is not False
                or not positive(matches[0].get("id")) or not positive(matches[0].get("size_in_bytes"), 2 * 1024**3)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", matches[0].get("digest", ""))
                or matches[0].get("workflow_run", {}).get("head_sha") != run["head_sha"]):
            fail("EXACT_PROOF_ARTIFACT_REQUIRED")
        return matches[0]

    def artifact(self, run, name, filename):
        metadata = self.artifact_meta(run, name)
        if metadata["size_in_bytes"] > MAX_SMALL_ARCHIVE:
            fail("SMALL_PROOF_ARTIFACT_TOO_LARGE")
        opener = urllib.request.build_opener(self.publisher.ArtifactRedirect())
        request = self.publisher.request(f"/repos/{REPOSITORY}/actions/artifacts/{metadata['id']}/zip")
        try:
            with opener.open(request, timeout=45) as source:
                raw = source.read(MAX_SMALL_ARCHIVE + 1)
        except (OSError, TimeoutError):
            fail("PROOF_ARTIFACT_DOWNLOAD_FAILED")
        return small_json_archive(raw, metadata, filename)

    def official(self, request):
        # Re-collect complete current official source text as well as tag SHA.
        sha = preparation.resolve_upstream(request["tag"], request["published_at"])
        items = watch.collect(self.http, {"installed_tag": request["baseline_tag"]})
        if getattr(items, "errors", []):
            fail("OFFICIAL_SOURCE_INCOMPLETE")
        found = [i for i in items if i.get("id") == "release:" + request["tag"]]
        if len(found) != 1 or found[0].get("complete") is not True:
            fail("OFFICIAL_SOURCE_NOT_FRESH")
        item = found[0]
        fingerprint = update_prepare.source_fingerprint(item)
        if sha != request["upstream_sha"] or fingerprint != request["source_fingerprint"]:
            fail("OFFICIAL_SOURCE_CHANGED")
        return {"repository": self.config["upstream_repository"], "tag": request["tag"], "sha": sha,
                "published_at": request["published_at"], "fingerprint": fingerprint,
                "draft": False, "prerelease": False, "complete": True}

    def published(self, expected=None):
        release = self.api(f"repos/{REPOSITORY}/releases/latest")
        if release.get("draft") is not False or release.get("prerelease") is not False:
            fail("PUBLISHED_FEED_RELEASE_INVALID")
        assets = [a for a in release.get("assets", []) if a.get("name") == "fork-update.json"]
        if len(assets) != 1 or not positive(assets[0].get("size"), MAX_SMALL_JSON):
            fail("PUBLIC_FEED_ASSET_INVALID")
        asset = assets[0]
        request = self.publisher.request(f"/repos/{REPOSITORY}/releases/assets/{asset['id']}")
        request.add_header("Accept", "application/octet-stream")
        opener = urllib.request.build_opener(self.publisher.ArtifactRedirect())
        with opener.open(request, timeout=45) as source:
            raw = source.read(MAX_SMALL_JSON + 1)
        sha = hashlib.sha256(raw).hexdigest()
        if len(raw) > MAX_SMALL_JSON or asset.get("digest") != "sha256:" + sha:
            fail("PUBLIC_FEED_DIGEST_INVALID")
        document = policy.load_json(raw)
        try:
            data = policy.load_json(base64.b64decode(document["data"], validate=True))["release"]
        except (ValueError, KeyError, TypeError):
            fail("PUBLIC_FEED_ENCODING_INVALID")
        anchor = {"source_sha": data.get("commit"), "tag": "v" + data.get("version", ""),
                  "fork_build": data.get("build"), "manifest_sha256": sha}
        if (data.get("product") != "telegram-no-stories" or data.get("platform") != "windows-x64"
                or release.get("tag_name") != f"fork-{anchor['tag']}-b{anchor['fork_build']}"
                or release.get("target_commitish") != anchor["source_sha"]):
            fail("PUBLIC_FEED_IDENTITY_INVALID")
        if expected is not None and anchor != expected:
            fail("PUBLIC_FEED_BASELINE_CHANGED")
        if expected is None:
            initial = self.config["initial_installed_anchor"]
            if any(anchor[key] != initial[key] for key in ("source_sha", "tag", "fork_build")):
                fail("INITIAL_PUBLIC_FEED_ANCHOR_CHANGED")
        return anchor

    def prepare(self, run_id, attempt, now):
        if not positive(run_id):
            fail("WATCH_RUN_ID_INVALID")
        if attempt is None:
            attempt = self.api(f"repos/{REPOSITORY}/actions/runs/{run_id}").get("run_attempt")
        if not positive(attempt, 99):
            fail("WATCH_RUN_ID_INVALID")
        run = self.api(f"repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}")
        base = self.ref(RELEASE_BRANCH)
        if not require_run(run, head=base, branch=RELEASE_BRANCH, path=WATCH_WORKFLOW, event=run.get("event")):
            fail("WATCH_RUN_NOT_FINISHED")
        if run["event"] not in ("schedule", "workflow_dispatch", "push"):
            fail("WATCH_RUN_EVENT_INVALID")
        manifest, artifact_digest = self.artifact(run, "preparation-manifest-" + str(attempt), "preparation-manifest.json")
        if (set(manifest) != preparation.MANIFEST_FIELDS or manifest.get("schema") != 1
                or manifest.get("kind") != "telegram-fork-preparation" or manifest.get("repository") != REPOSITORY
                or manifest.get("source_status") != "ok" or manifest.get("base_sha") != base
                or not timedelta(0) <= policy._time(now) - policy._time(manifest.get("generated_at")) <= timedelta(hours=48)):
            fail("WATCH_MANIFEST_IDENTITY_INVALID")
        observations = manifest.get("observations")
        if not isinstance(observations, list) or len(observations) > 1:
            fail("WATCH_SELECTION_INVALID")
        if not observations:
            return None, None, None
        item = observations[0]
        update_prepare.validate_observation(item)
        if item["complete"] is not True or item["important"] is not True:
            return None, None, None
        old_tag = manifest["fork_tag"]
        old_release = self.api("repos/telegramdesktop/tdesktop/releases/tags/" + old_tag)
        old = preparation.resolve_upstream(old_tag, old_release.get("published_at"))
        new = preparation.resolve_upstream(item["tag"], item["published_at"])
        request = {"schema": 1, "repository": REPOSITORY, "channel": self.config["channel"], "base_sha": base,
                   "head_sha": "f" * 40, "baseline_upstream_sha": old, "baseline_tag": old_tag,
                   "upstream_sha": new, "tag": item["tag"], "source_fingerprint": item["fingerprint"],
                   "published_at": item["published_at"]}
        policy.validate_request(request, self.config, now=now)
        self.official(request)
        for sha, official in ((base, False), (old, True), (new, True), (self.config["initial_installed_anchor"]["source_sha"], False)):
            self.ensure(sha, official=official)
        identity = digest({key: value for key, value in request.items() if key != "head_sha"})
        request["head_sha"] = self.clean_commit(base, new, item["tag"], item["published_at"], identity)
        source = policy.inspect_source(self.repo, request, policy=self.config, now=now)
        if self.ref(candidate_branch(request, self.config)) is not None:
            fail("UNCLAIMED_CANDIDATE_ALREADY_EXISTS")
        return request, source, {"run_id": run_id, "run_attempt": attempt, "head_sha": base, "manifest_sha256": artifact_digest}

    def build_run(self, request, branch):
        runs = [r for r in self.runs(head=request["head_sha"], path=BUILD_WORKFLOW) if r.get("head_branch") == branch]
        if not runs:
            return None
        # A newer manual diagnostic intentionally invalidates actual push
        # admission exactly as ci.py already requires; do not filter it away.
        run = max(runs, key=lambda r: r["id"])
        if not require_run(run, head=request["head_sha"], branch=branch, path=BUILD_WORKFLOW, event="push"):
            return None
        return run

    def collect(self, record, published_anchor, now, *, phase=None):
        request = record["request"]
        phase = phase or ("admit" if record["status"] == "candidate_pending" else "stage" if record["status"] == "production_pending" else "activate")
        expected_ref = request["base_sha"] if phase == "admit" else request["head_sha"]
        if self.ref(RELEASE_BRANCH) != expected_ref or self.ref(record["branch"]) != request["head_sha"]:
            fail("CURRENT_RELEASE_OR_CANDIDATE_MOVED")
        for key in ("base_sha", "head_sha", "baseline_upstream_sha", "upstream_sha"):
            self.ensure(request[key], official="upstream" in key)
        source = policy.inspect_source(self.repo, request, policy=self.config, now=now)
        official = self.official(request)
        published = self.published(published_anchor)
        candidate = self.build_run(request, record["branch"])
        if candidate is None:
            return {"waiting": True}
        admission = self.ci.require_validation(request["head_sha"])
        self.ci.verify_checkout(self.repo, admission["validation_plan"], expected_base=request["base_sha"])
        if admission["id"] != candidate["id"] or admission["run_attempt"] != candidate["run_attempt"]:
            fail("CANDIDATE_ADMISSION_CHANGED")
        required_steps = {"Build Windows x64 Release", "Package isolated portable and installer",
                          "Check candidate package identity and isolated startup", "Retain verification packages and startup evidence",
                          "Exercise actual fork features in an offline synthetic profile", "Retain actual fork feature evidence"}
        require_jobs(self.jobs(candidate), request["head_sha"], {"candidate-checks / Windows compiler": required_steps,
                     "candidate-checks / regression-models": set(), "regression-models": set(), "Windows validation": set()})
        suffix = str(candidate["run_number"]) + "-" + str(candidate["run_attempt"])
        startup, startup_hash = self.artifact(candidate, "no-stories-candidate-startup-" + suffix, "verification-startup.json")
        validate_startup(startup, request)
        package = self.artifact_meta(candidate, "no-stories-candidate-verification-" + suffix)
        features, features_hash = self.artifact(candidate, "fork-feature-acceptance-" + suffix, "fork-feature-acceptance.json")
        validate_features(features, request, candidate)
        evidence = {"schema": 1, "request_id": record["request_id"], "policy_sha256": policy.policy_digest(self.config),
                    "collected_at": stamp(now), "current_base_sha": request["base_sha"], "current_head_sha": request["head_sha"],
                    "current_upstream_sha": request["upstream_sha"], "source_fingerprint": request["source_fingerprint"],
                    "official_release": official, "attempt_status": "active", "installed_anchor": self.config["initial_installed_anchor"],
                    "published_anchor": published, "production_identity": None, "signed_release_sha256": None, "checks": {}}
        proof_data = {"candidate_push": (candidate, digest(admission["validation_plan"])),
                      "verification_packages": (candidate, digest({"artifact": package["digest"], "startup": startup_hash})),
                      "startup": (candidate, startup_hash), "fork_features": (candidate, features_hash)}
        result = {"source": source, "evidence": evidence}
        if phase != "admit":
            production = self.build_run(request, RELEASE_BRANCH)
            if production is None:
                return {"waiting": True}
            require_jobs(self.jobs(production), request["head_sha"], {"Windows production": {"Build Windows x64 Release",
                         "Authenticate production packages and emit source receipt", "Retain small production receipt"},
                         "regression-models": set(), "Windows validation": set()})
            n = str(production["run_number"])
            report, report_hash = self.artifact(production, f"auto-production-{n}-{production['run_attempt']}", "auto-production.json")
            require_producer(report, production)
            first = production["run_number"] * 1000 + production["run_attempt"] * 10
            if (type(report.get("schema")) is not int or report["schema"] != 1 or report.get("kind") != "telegram-production-packages"
                    or report.get("repository") != REPOSITORY or report.get("source_commit") != request["head_sha"]
                    or report.get("build_kind") != "production" or report.get("version") != request["tag"][1:]
                    or report.get("bootstrap_build") != first or report.get("successor_build") != first + 1):
                fail("ACTUAL_PRODUCTION_PACKAGES_REQUIRED")
            for key in ("checksums_sha256", "portable_sha256", "installer_sha256", "unsigned_payload_sha256", "verifier_sha256"):
                policy._digest(report.get(key))
            self.artifact_meta(production, report["packages_artifact_name"])
            self.artifact_meta(production, report["verifier_artifact_name"])
            evidence["production_identity"] = {"run_id": production["id"], "run_number": production["run_number"],
                                                "run_attempt": production["run_attempt"], "fork_build": first + 1}
            proof_data.update(production=(production, digest({"run": production["id"], "attempt": production["run_attempt"], "report": report_hash})),
                              production_packages=(production, report_hash))
            result["production_identity"] = evidence["production_identity"]
            result["production_report"] = report
        if phase == "activate":
            staged = self.api(f"repos/{REPOSITORY}/actions/runs/{record['stage_run']}/attempts/{record['stage_attempt']}") if record.get("stage_run") else self.publisher_run(record, "stage")
            if staged is None or staged.get("status") != "completed":
                return {"waiting": True}
            require_run(staged, head=request["head_sha"], branch=RELEASE_BRANCH, path=PUBLISH_WORKFLOW, event="workflow_dispatch")
            require_jobs(self.jobs(staged), request["head_sha"], {"sign": set(), "verify-windows": set(), "publish": set()})
            report, report_hash = self.artifact(staged, f"auto-publication-stage-{staged['run_attempt']}", "auto-stage.json")
            require_producer(report, staged)
            if (type(report.get("schema")) is not int or report["schema"] != 1 or report.get("kind") != "telegram-auto-publication-stage"
                    or report.get("repository") != REPOSITORY or report.get("auto_request_id") != record["request_id"]
                    or report.get("auto_intent_id") != record.get("stage_intent_id", record["intent"]["id"]) or report.get("source_commit") != request["head_sha"]
                    or report.get("source_run") != evidence["production_identity"]["run_id"]
                    or report.get("policy_sha256") != policy.policy_digest(self.config)
                    or report.get("fork_build") != evidence["production_identity"]["fork_build"]
                    or report.get("signature_native") != {"status": "passed", "checks": 16}
                    or report.get("installed_client", {}).get("status") != "passed"):
                fail("ACTUAL_SIGNED_INSTALLED_PROOF_REQUIRED")
            policy._digest(report.get("feed_sha256"))
            evidence["signed_release_sha256"] = policy._digest(report.get("signed_release_sha256"))
            installed_checks = report["installed_client"].get("anchors")
            initial = self.config["initial_installed_anchor"]
            match = [a for a in installed_checks or [] if a.get("source_commit") == initial["source_sha"]
                     and a.get("verifier_sha256") == initial["verifier_sha256"] and a.get("native_checks") == 16 and a.get("status") == "passed"]
            if len(match) != 1:
                fail("PINNED_INSTALLED_CLIENT_PROOF_MISSING")
            runtime = self.runtime_baseline(published_anchor)
            if report["installed_client"].get("baseline_sha256") != hashlib.sha256(self.baseline_bytes(runtime)).hexdigest():
                fail("CURRENT_PUBLISHED_CLIENT_PROOF_MISSING")
            wanted = {anchor["id"] for anchor in runtime["anchors"]}
            if {anchor.get("anchor") for anchor in installed_checks} != wanted:
                fail("CURRENT_PUBLISHED_CLIENT_PROOF_MISSING")
            proof_data.update(signature_native=(staged, report_hash), installed_client=(staged, report_hash))
            result.update(stage_run=staged["id"], stage_attempt=staged["run_attempt"], stage_proof=report)
        for kind, (run, proof_hash) in proof_data.items():
            evidence["checks"][kind] = {"status": "success", "head_sha": request["head_sha"], "run_id": run["id"],
                                         "run_attempt": run["run_attempt"], "event": run["event"], "evidence_sha256": proof_hash,
                                         "subject_sha256": policy.proof_subject(source, kind=kind,
                                             production_identity=evidence["production_identity"], installed_anchor=evidence["installed_anchor"],
                                             published_anchor=published, signed_release_sha256=evidence["signed_release_sha256"])}
        return result

    @staticmethod
    def baseline_bytes(value):
        return json.dumps(value, sort_keys=True, indent=2).encode() + b"\n"

    def runtime_baseline(self, published_anchor):
        seed = self.compatibility.validate_baseline(self.compatibility.read_json(ROOT / ".github/installed-update-baseline.json"))
        initial = self.config["initial_installed_anchor"]
        installed = next(a for a in seed["anchors"] if a["id"] == seed["installed_anchor"])
        exe = next(f for f in installed["files"] if f["name"] == "test_fork_update.exe")
        if (installed["source_commit"] != initial["source_sha"] or installed["fork_build"] != initial["fork_build"]
                or "v" + installed["version"] != initial["tag"] or exe["sha256"] != initial["verifier_sha256"]):
            fail("INSTALLED_BASELINE_PIN_CHANGED")
        actual = self.published(published_anchor)
        # Preserve *every* previously published client. A client may skip any
        # number of intermediate updates; fixture retention is not GC consent.
        state = watch.Store(self.http, watch.load_config(ROOT / ".github/release-watch-config.json")).load()
        retained = retained_anchors(seed["anchors"], ledger(state, self.config)["records"].values())
        matches = [anchor for anchor in retained if anchor["source_commit"] == actual["source_sha"]
                   and anchor["fork_build"] == actual["fork_build"] and "v" + anchor["version"] == actual["tag"]]
        if len(matches) != 1:
            fail("PUBLISHED_VERIFIER_FIXTURE_NOT_RETAINED")
        published, anchors = matches[0], retained
        value = {"schema": 1, "repository": REPOSITORY, "contract": "native-feed-envelope-extraction-v1",
                 "installed_anchor": installed["id"], "published_anchor": published["id"], "anchors": anchors}
        self.compatibility.validate_baseline(value)
        for anchor in anchors:
            self.compatibility.fixture_asset(anchor)
        return value

    def verifier_bytes(self, run, metadata):
        if metadata["size_in_bytes"] > 64 * 1024 * 1024:
            fail("VERIFIER_ARCHIVE_TOO_LARGE")
        opener = urllib.request.build_opener(self.publisher.ArtifactRedirect())
        request = self.publisher.request(f"/repos/{REPOSITORY}/actions/artifacts/{metadata['id']}/zip")
        with opener.open(request, timeout=45) as source:
            raw = source.read(64 * 1024 * 1024 + 1)
        if len(raw) != metadata["size_in_bytes"] or metadata["digest"] != "sha256:" + hashlib.sha256(raw).hexdigest():
            fail("VERIFIER_ARCHIVE_DIGEST_MISMATCH")
        return raw

    def fixture_plan(self, record, facts):
        production = facts["evidence"]["production_identity"]
        run = self.api(f"repos/{REPOSITORY}/actions/runs/{production['run_id']}/attempts/{production['run_attempt']}")
        metadata = self.artifact_meta(run, "fork-update-verifier-" + str(run["run_number"]))
        raw = self.verifier_bytes(run, metadata)
        files = []
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries, names, expanded = archive.infolist(), set(), 0
            if not 1 <= len(entries) <= 64:
                fail("VERIFIER_ARCHIVE_INVENTORY_INVALID")
            for item in entries:
                expanded += item.file_size
                if (item.is_dir() or item.flag_bits & 1 or (item.external_attr >> 16) & 0o170000 not in (0, 0o100000)
                        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}\.(?:exe|dll)", item.filename, re.I)
                        or item.filename.casefold() in names or expanded > 128 * 1024 * 1024
                        or item.filename.split(".")[0].upper() in self.compatibility.RESERVED):
                    fail("VERIFIER_ARCHIVE_INVENTORY_INVALID")
                names.add(item.filename.casefold())
                data = archive.read(item)
                files.append({"name": item.filename, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        exe = [f for f in files if f["name"] == "test_fork_update.exe"]
        if len(exe) != 1 or exe[0]["sha256"] != facts["production_report"]["verifier_sha256"]:
            fail("PRODUCTION_VERIFIER_PIN_MISMATCH")
        request, counter = record["request"], production["fork_build"]
        fixture = {"id": f"{request['tag']}-b{counter}", "version": request["tag"][1:], "fork_build": counter,
                   "source_commit": request["head_sha"], "source_run": production["run_id"], "native_checks": 16,
                   "artifact": {"id": metadata["id"], "name": metadata["name"], "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()},
                   "fixture": {"release_tag": f"autopublish-compatibility-v1-{request['head_sha'][:12]}-b{counter}",
                               "asset_name": f"verifier-{request['head_sha']}-b{counter}.zip"}, "files": files}
        if record.get("verifier_fixture") is not None and record["verifier_fixture"] != fixture:
            fail("RETAINED_VERIFIER_IDENTITY_CHANGED")
        release = self.publisher.find_release(fixture["fixture"]["release_tag"])
        if release is None:
            return fixture, "retain_fixture_release"
        if (release.get("target_commitish") != request["head_sha"] or release.get("prerelease") is not True
                or release.get("draft") is not False):
            fail("VERIFIER_FIXTURE_RELEASE_CHANGED")
        assets = [a for a in release.get("assets", []) if a.get("name") == fixture["fixture"]["asset_name"]]
        if not assets:
            return fixture, "retain_fixture_asset"
        self.compatibility.fixture_asset(fixture)
        return fixture, None

    def publisher_run(self, record, mode):
        title = f"Auto fork update {record['request_id']} {record['intent']['id']} {mode}"
        runs = [r for r in self.runs(head=record["request"]["head_sha"], path=PUBLISH_WORKFLOW) if r.get("display_title") == title]
        if len(runs) > 1:
            fail("DUPLICATE_PUBLISHER_DISPATCH")
        return runs[0] if runs else None

    def execute(self, action, record):
        request = record["request"]
        if action in ("create_candidate", "promote"):
            branch = record["branch"] if action == "create_candidate" else RELEASE_BRANCH
            expected = "" if action == "create_candidate" else request["base_sha"]
            if self.ref(branch) != (None if action == "create_candidate" else expected):
                fail("WRITE_LEASE_CHANGED")
            if action == "promote":
                checked = self.ci.require_validation(request["head_sha"])
                self.ci.verify_checkout(self.repo, checked["validation_plan"], expected_base=expected)
                if self.ref(record["branch"]) != request["head_sha"]:
                    fail("REMOTE_CANDIDATE_CHANGED")
            # Explicit lease prevents overwrites and stale-main promotion. Both
            # histories are proven fast-forwards independently; no force repair.
            try:
                preparation._git(self.repo, "push", "--porcelain", "--force-with-lease=refs/heads/" + branch + ":" + expected,
                                  preparation.REPOSITORY_URL, request["head_sha"] + ":refs/heads/" + branch,
                                  authenticated=True, timeout=120)
            except preparation.PreparationError:
                fail("GIT_WRITE_OUTCOME_UNKNOWN", uncertain=True)
            return {"action": action, "effect": "accepted"}
        if action in ("retain_fixture_release", "retain_fixture_asset"):
            fixture = record["verifier_fixture"]
            if action == "retain_fixture_release":
                payload = {"tag_name": fixture["fixture"]["release_tag"], "target_commitish": request["head_sha"],
                           "name": "Automatic update compatibility fixture", "body": "Immutable verifier fixture; not a client release.",
                           "draft": False, "prerelease": True, "make_latest": "false"}
                self.http.json("AUTO_FIXTURE", f"https://api.github.com/repos/{REPOSITORY}/releases", watch.gh_headers(), payload, "POST")
            else:
                release = self.publisher.find_release(fixture["fixture"]["release_tag"])
                if release is None:
                    fail("VERIFIER_FIXTURE_RELEASE_ABSENT")
                if any(a.get("name") == fixture["fixture"]["asset_name"] for a in release.get("assets", [])):
                    fail("VERIFIER_FIXTURE_ASSET_ALREADY_EXISTS")
                run = self.api(f"repos/{REPOSITORY}/actions/runs/{fixture['source_run']}")
                metadata = self.artifact_meta(run, fixture["artifact"]["name"])
                raw = self.verifier_bytes(run, metadata)
                if hashlib.sha256(raw).hexdigest() != fixture["artifact"]["sha256"]:
                    fail("VERIFIER_FIXTURE_UPLOAD_BYTES_CHANGED")
                url = f"https://uploads.github.com/repos/{REPOSITORY}/releases/{release['id']}/assets?name=" + fixture["fixture"]["asset_name"]
                self.http.request("AUTO_FIXTURE", url, {**watch.gh_headers(), "Content-Type": "application/zip"}, raw, "POST", limit=128_000)
            return {"action": action, "effect": "accepted"}
        if action not in ("stage", "activate"):
            fail("ACTION_INVALID")
        intent = record.get("intent")
        if not isinstance(intent, dict) or intent.get("action") != action or intent.get("status") != "pending":
            fail("PUBLICATION_DISPATCH_INTENT_REQUIRED")
        mode = "stage" if action == "stage" else "activate-existing"
        production = record["evidence"]["production_identity"]
        inputs = {"source_run": str(production["run_id"]), "source_commit": request["head_sha"],
                  "fork_build": str(production["fork_build"]), "mode": mode, "auto_request_id": record["request_id"],
                  "auto_intent_id": record["intent"]["id"], "staged_run": str(record.get("stage_run") or ""),
                  "staged_attempt": str(record.get("stage_attempt") or "")}
        headers = publication_dispatch_headers()
        try:
            self.http.request("AUTO_DISPATCH", f"https://api.github.com/repos/{REPOSITORY}/actions/workflows/publish-fork-update.yml/dispatches",
                              headers,
                              json.dumps({"ref": RELEASE_BRANCH, "inputs": inputs}).encode(), "POST", limit=4096)
        except watch.WatchError:
            fail("PUBLISH_DISPATCH_OUTCOME_UNKNOWN", uncertain=True)
        return {"action": action, "effect": "accepted"}

    def reconcile(self, record):
        intent = record.get("intent") or {}
        action, request = intent.get("action"), record["request"]
        if action in ("create_candidate", "promote"):
            branch = record["branch"] if action == "create_candidate" else RELEASE_BRANCH
            return {"action": action, "effect": "accepted"} if self.ref(branch) == request["head_sha"] else None
        if action in ("stage", "activate"):
            if action == "activate":
                # The feed is the effect. A runner can die after the feed flip
                # and before uploading its receipt; confirm exact approved
                # bytes by GET rather than repeating publication.
                stage = record.get("stage_proof")
                if stage and record.get("verifier_fixture"):
                    anchor = {"source_sha": request["head_sha"], "tag": request["tag"],
                              "fork_build": record["evidence"]["production_identity"]["fork_build"],
                              "manifest_sha256": stage["feed_sha256"]}
                    try:
                        self.published(anchor)
                    except ControllerError as error:
                        if error.code != "PUBLIC_FEED_BASELINE_CHANGED":
                            raise
                    else:
                        self.compatibility.fixture_asset(record["verifier_fixture"])
                        return {"action": action, "effect": "published", "published_anchor": anchor}
            run = self.publisher_run(record, "stage" if action == "stage" else "activate-existing")
            if run is None:
                return None
            if action == "stage":
                return {"action": action, "effect": "accepted", "run_id": run["id"], "run_attempt": run["run_attempt"]}
            if not require_run(run, head=request["head_sha"], branch=RELEASE_BRANCH, path=PUBLISH_WORKFLOW, event="workflow_dispatch"):
                return {"waiting": True}
            result, _ = self.artifact(run, f"auto-publication-result-{run['run_attempt']}", "auto-publication-result.json")
            require_producer(result, run)
            if (type(result.get("schema")) is not int or result["schema"] != 1 or result.get("kind") != "telegram-auto-publication-result"
                    or result.get("repository") != REPOSITORY or result.get("source_commit") != request["head_sha"]
                    or result.get("policy_sha256") != policy.policy_digest(self.config)
                    or result.get("signed_release_sha256") != record["evidence"]["signed_release_sha256"]
                    or result.get("auto_request_id") != record["request_id"] or result.get("auto_intent_id") != intent["id"]):
                fail("PUBLICATION_RESULT_IDENTITY_INVALID")
            if result.get("status") == "deferred" and result.get("mutated") is False:
                return {"action": action, "effect": "deferred"}
            if result.get("status") != "published" or result.get("mutated") is not True:
                fail("PUBLICATION_RESULT_UNKNOWN", uncertain=True)
            stage = record["stage_proof"]
            anchor = {"source_sha": request["head_sha"], "tag": request["tag"],
                      "fork_build": record["evidence"]["production_identity"]["fork_build"], "manifest_sha256": stage["feed_sha256"]}
            self.published(anchor)
            return {"action": action, "effect": "published", "published_anchor": anchor}
        if action in ("retain_fixture_release", "retain_fixture_asset"):
            fixture = record["verifier_fixture"]
            release = self.publisher.find_release(fixture["fixture"]["release_tag"])
            if release is None:
                return None
            if release.get("target_commitish") != request["head_sha"] or release.get("prerelease") is not True:
                fail("VERIFIER_FIXTURE_RELEASE_CHANGED")
            if action == "retain_fixture_asset":
                self.compatibility.fixture_asset(fixture)
            return {"action": action, "effect": "accepted"}
        return None

    @staticmethod
    def apply_observation(record, observed):
        if not isinstance(observed, dict) or observed.get("action") != record["intent"]["action"]:
            fail("ACTION_RECONCILIATION_INVALID")
        replacement = copy.deepcopy(record)
        replacement["intent"]["status"] = "confirmed"
        action, effect = observed["action"], observed["effect"]
        if effect == "published":
            replacement["status"] = "published"
        elif effect == "deferred" and action == "activate":
            replacement["status"] = "ready"
        elif effect == "accepted":
            replacement["status"] = {"create_candidate": "candidate_pending", "promote": "production_pending",
                                       "stage": "stage_pending", "retain_fixture_release": "ready",
                                       "retain_fixture_asset": "ready", "activate": "activation_pending"}[action]
        else:
            fail("ACTION_RECONCILIATION_EFFECT_INVALID")
        if action == "stage" and observed.get("run_id"):
            replacement.update(stage_run=observed["run_id"], stage_attempt=observed["run_attempt"])
        return replacement


def publisher_record(store, backend, config, *, request_id, intent_id, phase, env=None):
    env = os.environ if env is None else env
    records = ledger(store.load(), config)["records"]
    record = records.get(request_id)
    action = "stage" if phase == "stage" else "activate"
    if (record is None or record.get("status") not in ACTIVE or record.get("intent", {}).get("id") != intent_id
            or record["intent"]["action"] != action or record["intent"]["status"] not in ("pending", "confirmed")
            or env.get("GITHUB_REPOSITORY") != REPOSITORY or env.get("GITHUB_REF") != "refs/heads/" + RELEASE_BRANCH
            or env.get("GITHUB_WORKFLOW_REF") != REPOSITORY + "/" + PUBLISH_WORKFLOW + "@refs/heads/" + RELEASE_BRANCH
            or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or env.get("TELEGRAM_AUTO_PUBLISH_ENABLED") != "true"
            or env.get("TELEGRAM_AUTO_PUBLISH_POLICY_SHA256") != policy.policy_digest(config)):
        fail("PUBLISHER_INTENT_AUTHORIZATION_REQUIRED")
    current_run = backend.publisher_run(record, "stage" if phase == "stage" else "activate-existing")
    if current_run is None or str(current_run["id"]) != env.get("GITHUB_RUN_ID"):
        fail("EXACT_PUBLISHER_RUN_REQUIRED")
    if backend.ref(RELEASE_BRANCH) != record["request"]["head_sha"] or backend.ref(record["branch"]) != record["request"]["head_sha"]:
        fail("CURRENT_RELEASE_OR_CANDIDATE_MOVED")
    return record


def export_baseline(store, backend, config, *, request_id=None, intent_id=None, env=None):
    """Export metadata only; this never authorizes signing or a feed mutation.

    Automatic callers retain their exact intent checks. A manual hosted
    publisher may read the same retained anchors while automatic publication is
    disabled, so actual old-client integration can be checked before activation.
    """
    env = os.environ if env is None else env
    if request_id is not None or intent_id is not None:
        if not request_id or not intent_id:
            fail("PARTIAL_AUTOMATIC_IDENTITY_REJECTED")
        policy._digest(request_id)
        if not isinstance(intent_id, str) or not re.fullmatch(r"[0-9a-f]{32}", intent_id):
            fail("AUTOMATIC_INTENT_ID_INVALID")
        record = ledger(store.load(), config)["records"].get(request_id)
        phase = "stage" if record and (record.get("intent") or {}).get("action") == "stage" else "activate"
        publisher_record(store, backend, config, request_id=request_id, intent_id=intent_id, phase=phase, env=env)
    else:
        if (env.get("GITHUB_ACTIONS") != "true" or env.get("RUNNER_ENVIRONMENT") != "github-hosted"
                or env.get("GITHUB_REPOSITORY") != REPOSITORY or env.get("GITHUB_REF") != "refs/heads/" + RELEASE_BRANCH
                or env.get("GITHUB_WORKFLOW_REF") != REPOSITORY + "/" + PUBLISH_WORKFLOW + "@refs/heads/" + RELEASE_BRANCH
                or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
                or not re.fullmatch(r"[1-9][0-9]{0,17}", env.get("GITHUB_RUN_ID", ""))
                or not re.fullmatch(r"[1-9][0-9]?", env.get("GITHUB_RUN_ATTEMPT", ""))):
            fail("TRUSTED_MANUAL_PUBLISHER_CONTEXT_REQUIRED")
        head = policy._sha(env.get("GITHUB_SHA"))
        run_id, attempt = int(env["GITHUB_RUN_ID"]), int(env["GITHUB_RUN_ATTEMPT"])
        run = backend.api(f"repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}")
        require_run(run, head=head, branch=RELEASE_BRANCH, path=PUBLISH_WORKFLOW, event="workflow_dispatch")
        if run["id"] != run_id or run["run_attempt"] != attempt or run.get("status") != "in_progress":
            fail("EXACT_RUNNING_MANUAL_PUBLISHER_REQUIRED")
        if backend.ref(RELEASE_BRANCH) != head:
            fail("CURRENT_MANUAL_PUBLISHER_HEAD_CHANGED")
    return backend.runtime_baseline(ledger(store.load(), config)["published_anchor"])


def authorize(store, backend, config, *, request_id, intent_id, phase, env=None, now=None, signed_directory=None):
    record = publisher_record(store, backend, config, request_id=request_id, intent_id=intent_id, phase=phase, env=env)
    if phase == "activate":
        # Keep the stage's old nonce for proof lookup after replacing the active
        # intent with activation. The stage run itself is pinned in the record.
        facts = backend.collect(record, ledger(store.load(), config)["published_anchor"], now, phase="activate")
    else:
        facts = backend.collect(record, ledger(store.load(), config)["published_anchor"], now, phase="stage")
    if facts.get("waiting"):
        fail("PUBLICATION_PROOFS_NOT_READY")
    decision = policy.assess_release(facts["source"], facts["evidence"], phase=phase, policy=config, now=now)
    if phase == "activate":
        if signed_directory is None:
            fail("EXACT_SIGNED_DIRECTORY_REQUIRED")
        import auto_publish_evidence
        directory = Path(signed_directory)
        auto_publish_evidence.tools.verify_artifact_checksums(directory)
        if auto_publish_evidence.tools.sha256(directory / "SHA256SUMS.txt") != facts["evidence"]["signed_release_sha256"]:
            fail("STAGED_SIGNED_BYTES_CHANGED")
    return {"schema": 1, "status": decision["status"], "auto_request_id": request_id, "auto_intent_id": intent_id,
            "publication_allowed": decision["publication_allowed"], "staging_allowed": decision["staging_allowed"],
            "reason": decision["reason"], "source_commit": record["request"]["head_sha"]}


def notify_failure(http, store, *, code, request_id=None, run_id=None, source_sha=None, policy_sha256=None):
    if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{1,127}", code):
        fail("NOTICE_CODE_INVALID")
    if request_id is not None:
        policy._digest(request_id)
    if not isinstance(run_id, str) or not re.fullmatch(r"[1-9][0-9]{0,17}", run_id):
        fail("NOTICE_RUN_ID_INVALID")
    if request_id is None:
        policy._sha(source_sha)
        policy._digest(policy_sha256)
    state = store.load()
    fallback = digest({"policy_sha256": policy_sha256, "source_sha": source_sha})
    key = "auto-publication-failure:" + (request_id or fallback) + ":" + code
    url = f"https://github.com/{REPOSITORY}/actions/runs/{run_id}"
    sent = watch.deliver(http, store, state, key, "Telegram: автообновление остановлено",
                         "Автоматический выпуск остановился. Код: " + code + ". Неопределённые операции повторно не запускаются. Подробности по ссылке.", url)
    return {"schema": 1, "status": "notified" if sent else "already_notified", "error": code}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "advance", "authorize", "baseline", "notify"))
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--config", default=".github/release-watch-config.json")
    parser.add_argument("--watch-run", type=int)
    parser.add_argument("--watch-attempt", type=int)
    parser.add_argument("--request-id")
    parser.add_argument("--intent-id")
    parser.add_argument("--phase", choices=("stage", "activate"))
    parser.add_argument("--code")
    parser.add_argument("--signed-directory", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        config = policy.load_policy()
        if args.command == "notify":
            if (os.environ.get("GITHUB_REPOSITORY") != REPOSITORY
                    or os.environ.get("GITHUB_WORKFLOW_REF") != REPOSITORY + "/" + WORKFLOW + "@refs/heads/" + RELEASE_BRANCH):
                fail("NOTICE_CONTEXT_INVALID")
        elif args.command not in ("authorize", "baseline"):
            require_context(os.environ, config)
        store = watch.Store(watch.Http(), watch.load_config(args.config))
        backend = GitHubBackend(args.repo, config) if args.command != "notify" else None
        if args.command == "notify":
            result = notify_failure(watch.Http(), store, code=args.code, request_id=args.request_id, run_id=os.environ.get("GITHUB_RUN_ID"),
                                    source_sha=os.environ.get("GITHUB_SHA"), policy_sha256=policy.policy_digest(config))
        elif args.command == "baseline":
            result = export_baseline(store, backend, config, request_id=args.request_id, intent_id=args.intent_id)
        elif args.command == "authorize":
            if args.phase is None:
                record = ledger(store.load(), config)["records"].get(args.request_id)
                args.phase = "stage" if record and (record.get("intent") or {}).get("action") == "stage" else "activate"
            result = authorize(store, backend, config, request_id=args.request_id, intent_id=args.intent_id, phase=args.phase,
                               signed_directory=args.signed_directory)
        else:
            controller = Controller(store, backend, config, controller_run=os.environ["GITHUB_RUN_ID"])
            planned = controller.plan(watch_run=args.watch_run, watch_attempt=args.watch_attempt) if args.command == "plan" else None
            result = controller.receipt(planned.get("record"), planned["status"], planned["action"]) if planned is not None else controller.advance(watch_run=args.watch_run, watch_attempt=args.watch_attempt)
        if args.output:
            args.output.write_bytes(json.dumps(result, sort_keys=True, indent=2).encode() + b"\n")
        if os.environ.get("GITHUB_OUTPUT") and args.command != "baseline":
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                for key in ("status", "action", "request_id", "intent_id", "publication_allowed", "staging_allowed"):
                    if key in result:
                        value = str(result[key]).lower() if isinstance(result[key], bool) else str(result[key] or "")
                        if not re.fullmatch(r"[a-zA-Z0-9_:-]*", value):
                            fail("WORKFLOW_OUTPUT_INVALID")
                        output.write(key + "=" + value + "\n")
        print(json.dumps({"status": "baseline_exported", "anchors": len(result["anchors"])} if args.command == "baseline" else result, sort_keys=True))
        return 0
    except Exception as error:
        code = str(error) if isinstance(error, (ControllerError, policy.PolicyError, watch.WatchError, preparation.PreparationError)) else "AUTO_CONTROLLER_INTERNAL_ERROR"
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,127}", code):
            code = "AUTO_CONTROLLER_REJECTED"
        result = {"schema": 1, "status": "blocked", "error": code, "publication_allowed": False, "promotion_allowed": False}
        if args.output:
            try:
                args.output.write_bytes(json.dumps(result, sort_keys=True).encode() + b"\n")
            except OSError:
                pass
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write("status=blocked\nerror=" + code + "\n")
        print("Automatic release controller stopped: " + code, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
