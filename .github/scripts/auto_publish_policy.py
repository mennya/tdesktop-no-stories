#!/usr/bin/env python3
"""Fail-closed, offline policy for one owner-adopted automatic release class.

Run this file and load the policy from the independently trusted release base,
never from a candidate checkout. No network, signing, dispatch, publication,
checkout, candidate program or Git hook is used here. The controller must
collect official identities, actual CI/artifact proofs and installed-client
provenance independently; an agent report is not evidence.

``inspect_source`` proves the exact merge and source restrictions.
``assess_release`` additionally checks the controller's bound proof records.
Only its ``activate`` phase can allow a public feed change. Re-run both at the
last responsible moment; a stored success is not a permanent authorization.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


SHA = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
TAG = re.compile(r"v(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\Z")
VERSION_PATH = "Telegram/build/version"
CHECKS = ("candidate_push", "verification_packages", "startup", "fork_features", "production",
          "production_packages", "signature_native", "installed_client")
POLICY_FIELDS = {
    "schema", "id", "repository", "upstream_repository", "release_branch", "channel",
    "series", "initial_upstream_tag", "initial_upstream_sha", "initial_installed_anchor", "minimum_age_hours",
    "activation_timezone", "activation_start_hour", "activation_end_hour",
    "evidence_max_age_seconds", "required_checks", "owner_authorization_ref",
}
REQUEST_FIELDS = {
    "schema", "repository", "channel", "base_sha", "head_sha", "baseline_upstream_sha",
    "baseline_tag", "upstream_sha", "tag", "source_fingerprint", "published_at",
}
SOURCE_FIELDS = {
    "schema", "kind", "request", "request_id", "policy_sha256", "merge_tree",
    "source_diff_sha256", "fork_paths_sha256", "changed_paths", "publication_allowed",
}
MAX_JSON = 128_000
MAX_TREE = 16_000_000
MAX_PATHS = 100_000
MAX_CHANGES = 1024
MAX_PATCH = 8_000_000
INSTALLED_FIELDS = {"source_sha", "tag", "fork_build", "verifier_sha256", "confirmation_ref"}
PUBLISHED_FIELDS = {"source_sha", "tag", "fork_build", "manifest_sha256"}
EVIDENCE_FIELDS = {
    "schema", "request_id", "policy_sha256", "collected_at", "current_base_sha", "current_head_sha",
    "current_upstream_sha", "source_fingerprint", "official_release", "attempt_status",
    "installed_anchor", "published_anchor", "production_identity", "checks",
    "signed_release_sha256",
}
PROOF_FIELDS = {"status", "head_sha", "run_id", "run_attempt", "event", "evidence_sha256", "subject_sha256"}


class PolicyError(ValueError):
    """Fixed safe code, without raw command output or candidate-controlled text."""


def _object(value, fields, label):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise PolicyError(label + "_SCHEMA")


def _digest(value, label="DIGEST"):
    if not isinstance(value, str) or not DIGEST.fullmatch(value) or value == "0" * 64:
        raise PolicyError(label + "_INVALID")
    return value


def _sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value) or value == "0" * 40:
        raise PolicyError("COMMIT_INVALID")
    return value


def _integer(value, minimum, maximum, label):
    if type(value) is not int or not minimum <= value <= maximum:
        raise PolicyError(label + "_INVALID")
    return value


def stable_version(value):
    if not isinstance(value, str) or not (match := TAG.fullmatch(value)):
        raise PolicyError("STABLE_PATCH_TAG_REQUIRED")
    return tuple(map(int, match.groups()))


def _time(value):
    if isinstance(value, str):
        if len(value) > 40:
            raise PolicyError("TIMESTAMP_INVALID")
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise PolicyError("TIMESTAMP_INVALID") from None
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise PolicyError("AWARE_TIMESTAMP_REQUIRED")
    return value.astimezone(timezone.utc)


def _canonical(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=True,
                          allow_nan=False, separators=(",", ":")).encode("ascii")
    except (ValueError, TypeError, UnicodeError):
        raise PolicyError("JSON_INVALID") from None


def _hash(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PolicyError("JSON_DUPLICATE_KEY")
        result[key] = value
    return result


def load_json(data):
    if not isinstance(data, bytes) or len(data) > MAX_JSON:
        raise PolicyError("JSON_SIZE_INVALID")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object,
                          parse_constant=lambda _: (_ for _ in ()).throw(PolicyError("JSON_INVALID")))
    except (ValueError, UnicodeError, RecursionError):
        raise PolicyError("JSON_INVALID") from None


def validate_policy(policy):
    """No configuration-only widening of the adopted v1 class is accepted."""
    _object(policy, POLICY_FIELDS, "POLICY")
    expected = {
        "schema": 1, "id": "telegram-patch-autopublish-v1",
        "repository": "mennya/tdesktop-no-stories", "upstream_repository": "telegramdesktop/tdesktop",
        "release_branch": "codex/no-stories", "channel": "windows-x64", "series": [7, 5],
        "initial_upstream_tag": "v7.5.1", "minimum_age_hours": 48,
        "activation_timezone": "Europe/Amsterdam", "activation_start_hour": 3,
        "activation_end_hour": 6, "evidence_max_age_seconds": 900,
        "required_checks": list(CHECKS),
        "owner_authorization_ref": "private-receipt:sha256:a5892b4f7419801c4c83f4f6043143adb12e4677b503c8e4d4ea77b420bc0f06",
    }
    for key, value in expected.items():
        if type(policy[key]) is not type(value) or policy[key] != value:
            raise PolicyError("POLICY_V1_SCOPE_CHANGED")
    if any(type(part) is not int for part in policy["series"]):
        raise PolicyError("POLICY_V1_SCOPE_CHANGED")
    _sha(policy["initial_upstream_sha"])
    _validate_installed_anchor(policy["initial_installed_anchor"])
    if policy["initial_installed_anchor"]["tag"] != policy["initial_upstream_tag"]:
        raise PolicyError("INITIAL_INSTALLED_TAG_MISMATCH")
    return copy.deepcopy(policy)


def load_policy(path=None):
    path = Path(path) if path is not None else Path(__file__).resolve().parents[1] / "auto-publish-policy.json"
    try:
        with path.open("rb") as source:
            raw = source.read(MAX_JSON + 1)
    except OSError:
        raise PolicyError("POLICY_READ_FAILED") from None
    return validate_policy(load_json(raw))


def policy_digest(policy=None):
    return _hash(validate_policy(policy if policy is not None else load_policy()))


def _validate_installed_anchor(anchor):
    _object(anchor, INSTALLED_FIELDS, "INSTALLED_ANCHOR")
    _sha(anchor["source_sha"])
    stable_version(anchor["tag"])
    _integer(anchor["fork_build"], 1, 0xFFFFFFFF, "INSTALLED_COUNTER")
    _digest(anchor["verifier_sha256"], "INSTALLED_VERIFIER")
    if (not isinstance(anchor["confirmation_ref"], str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{1,255}", anchor["confirmation_ref"])):
        raise PolicyError("INSTALLED_CONFIRMATION_REF_INVALID")


def validate_request(request, policy=None, *, now=None):
    policy = validate_policy(policy if policy is not None else load_policy())
    _object(request, REQUEST_FIELDS, "REQUEST")
    if type(request["schema"]) is not int or request["schema"] != 1:
        raise PolicyError("REQUEST_SCHEMA")
    if request["repository"] != policy["repository"] or request["channel"] != policy["channel"]:
        raise PolicyError("REPOSITORY_OR_CHANNEL_MISMATCH")
    for name in ("base_sha", "head_sha", "baseline_upstream_sha", "upstream_sha"):
        _sha(request[name])
    _digest(request["source_fingerprint"], "SOURCE_FINGERPRINT")
    old, new = stable_version(request["baseline_tag"]), stable_version(request["tag"])
    floor = stable_version(policy["initial_upstream_tag"])
    if old[:2] != tuple(policy["series"]) or new[:2] != old[:2] or not floor <= old < new:
        raise PolicyError("SAME_SERIES_PATCH_REQUIRED")
    if request["baseline_tag"] == policy["initial_upstream_tag"] and request["baseline_upstream_sha"] != policy["initial_upstream_sha"]:
        raise PolicyError("INITIAL_UPSTREAM_ANCHOR_MISMATCH")
    if len({request[name] for name in ("base_sha", "head_sha", "upstream_sha")}) != 3:
        raise PolicyError("DISTINCT_COMMITS_REQUIRED")
    published = _time(request["published_at"])
    if not isinstance(request["published_at"], str):
        raise PolicyError("PUBLICATION_TIMESTAMP_REQUIRED")
    current = _time(now if now is not None else datetime.now(timezone.utc))
    if current - published < timedelta(hours=policy["minimum_age_hours"]):
        raise PolicyError("OFFICIAL_COOLDOWN_NOT_FINISHED")
    return copy.deepcopy(request)


def request_id(request, policy=None):
    # Validation at the caller's explicit clock happens before this hash.
    _object(request, REQUEST_FIELDS, "REQUEST")
    return _hash({"policy_sha256": policy_digest(policy), "request": request})


def _git_env():
    allowed = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
               "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "SYSTEMDRIVE", "LANG", "LC_ALL"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0",
               GIT_ATTR_NOSYSTEM="1", GIT_CONFIG_SYSTEM=os.devnull)
    return env


def _git(directory, *args, allowed=(0,), limit=MAX_TREE):
    command = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
               "-c", "core.attributesFile=" + os.devnull, "-c", "credential.helper=",
               "-c", "protocol.allow=never", "-c", "merge.renormalize=false",
               "-c", "safe.bareRepository=all", "-C", str(directory), *args]
    process = timer = None
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_git_env())
        timer = threading.Timer(45, process.kill)
        timer.daemon = True
        timer.start()
        output = process.stdout.read(limit + 1)
        if len(output) > limit:
            process.kill()
        code = process.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        raise PolicyError("GIT_INSPECTION_FAILED") from None
    finally:
        if timer is not None:
            timer.cancel()
        if process is not None:
            if process.poll() is None:
                process.kill()
                process.wait()
            if process.stdout:
                process.stdout.close()
    if code not in allowed or len(output) > limit:
        raise PolicyError("GIT_INSPECTION_FAILED_OR_TOO_LARGE")
    return code, output


def _path(raw):
    try:
        path = raw.decode("utf-8")
    except UnicodeError:
        raise PolicyError("PATH_ENCODING_INVALID") from None
    parts = path.split("/")
    if (not path or len(raw) > 1024 or any(not p or p in (".", "..") or p.endswith((".", " ")) for p in parts)
            or any(ord(char) < 32 or ord(char) == 127 for char in path) or "\\" in path or ":" in path):
        raise PolicyError("PATH_INVALID")
    if any(re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", p, re.I) for p in parts):
        raise PolicyError("WINDOWS_PATH_INVALID")
    return path


def _tree(repo, sha):
    _, raw = _git(repo, "ls-tree", "-r", "-z", "--full-tree", sha)
    if not raw or not raw.endswith(b"\0"):
        raise PolicyError("TREE_INVALID")
    records = raw[:-1].split(b"\0")
    if len(records) > MAX_PATHS:
        raise PolicyError("TREE_TOO_LARGE")
    result, folded, components = {}, set(), {}
    for record in records:
        match = re.fullmatch(rb"(100644|100755|120000|160000) (blob|commit) ([0-9a-f]{40})\t(.+)", record)
        if not match:
            raise PolicyError("TREE_ENTRY_INVALID")
        mode, kind, oid, raw_path = match.groups()
        if (mode == b"160000") != (kind == b"commit"):
            raise PolicyError("TREE_OBJECT_INVALID")
        path = _path(raw_path)
        if path.casefold() in folded:
            raise PolicyError("CASE_COLLIDING_PATHS")
        parts = path.split("/")
        for index in range(1, len(parts) + 1):
            prefix = "/".join(parts[:index])
            previous = components.setdefault(prefix.casefold(), prefix)
            if previous != prefix:
                raise PolicyError("CASE_COLLIDING_PATHS")
        folded.add(path.casefold())
        result[path] = (mode.decode("ascii"), oid.decode("ascii"))
    return result


def _changed(before, after):
    return sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))


def protected_path(path):
    """Conservative boundaries: an official patch touching these is a review case."""
    lower = path.casefold()
    parts = lower.split("/")
    if lower == VERSION_PATH.casefold():
        return False
    if any(part in {".git", ".github", ".agents", ".codex", ".claude", ".grok"} for part in parts):
        return True
    if any(part in {"test", "tests", "testing", "fixtures"} for part in parts):
        return True
    if parts[-1] in {"agents.md", "claude.md", "grok.md", "review.md", "skill.md", ".gitmodules",
                     ".gitattributes", ".gitignore", "cmakelists.txt", "makefile"}:
        return True
    # A narrow source-only allowlist prevents unenumerated build/dependency controls.
    if not lower.startswith(("telegram/sourcefiles/", "telegram/resources/")):
        return True
    if lower.endswith((".cmake", ".py", ".ps1", ".bat", ".cmd", ".sh", ".yml", ".yaml", ".tl")):
        return True
    if lower.startswith(("telegram/resources/no-stories/", "telegram/sourcefiles/tests/",
                         "telegram/sourcefiles/mtproto/", "telegram/sourcefiles/storage/",
                         "telegram/sourcefiles/intro/", "telegram/sourcefiles/main/",
                         "telegram/sourcefiles/passport/", "telegram/sourcefiles/codegen/")):
        return True
    return bool(re.search(r"(?:auth|account|session|storage|migration|migrate|database|passport|passcode|"
                          r"password|encrypt|crypto|private.?key|public.?key|signing|fork_update|"
                          r"update_(?:channel|checker|unpack|verify|keys|install)|updater|packer|dependencies|thirdparty)", lower))


def _version(repo, tree, sha, tag):
    entry = tree.get(VERSION_PATH)
    if not entry or entry[0] != "100644":
        raise PolicyError("VERSION_REGULAR_FILE_REQUIRED")
    _, raw = _git(repo, "show", sha + ":" + VERSION_PATH, limit=4096)
    try:
        text = raw.decode("ascii")
    except UnicodeError:
        raise PolicyError("VERSION_INVALID") from None
    if any(ord(char) < 32 and char not in "\t\r\n" for char in text):
        raise PolicyError("VERSION_INVALID")
    fields = {}
    for line in text.splitlines():
        match = re.fullmatch(r"([A-Za-z]+)[ \t]+([0-9.]+)[ \t]*", line)
        if not match or match[1] in fields:
            raise PolicyError("VERSION_INVALID")
        fields[match[1]] = match[2]
    a, b, c = stable_version(tag)
    expected = {"AppVersion": str(a * 1_000_000 + b * 1000 + c),
                "AppVersionStrMajor": f"{a}.{b}", "AppVersionStrSmall": f"{a}.{b}.{c}",
                "AppVersionStr": f"{a}.{b}.{c}", "BetaChannel": "0", "AlphaVersion": "0",
                "AppVersionOriginal": f"{a}.{b}.{c}"}
    if fields != expected:
        raise PolicyError("STABLE_VERSION_IDENTITY_MISMATCH")


def inspect_source(repo, request, *, policy=None, now=None, scratch_root=None):
    """Recompute an exact clean merge in a bare, credential-free object overlay.

    The source repository must already hold the needed complete objects. Lazy
    fetching is disabled. Local configuration, hooks, replace refs, worktree
    filters, indexes and files from it are never copied. The isolated overlay
    is removed before return; only the bounded receipt survives.
    """
    policy = validate_policy(policy if policy is not None else load_policy())
    request = validate_request(request, policy, now=now)
    _, objects_raw = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects", limit=4096)
    try:
        objects = Path(objects_raw.decode("utf-8").strip()).resolve(strict=True)
    except (OSError, UnicodeError):
        raise PolicyError("OBJECT_STORE_INVALID") from None
    if not objects.is_dir() or any(char in str(objects) for char in "\r\n\0"):
        raise PolicyError("OBJECT_STORE_INVALID")
    with tempfile.TemporaryDirectory(prefix="telegram-policy-", dir=scratch_root) as directory:
        isolated = Path(directory)
        # An empty template prevents local/system init templates from installing
        # hooks, alternate configs or replacement refs in the overlay.
        _git(isolated, "init", "--bare", "--template=", ".", limit=4096)
        (isolated / "objects" / "info" / "alternates").write_bytes((objects.as_posix() + "\n").encode("utf-8"))
        return _inspect_isolated(isolated, request, policy)


def _inspect_isolated(repo, request, policy):
    base, head, old, upstream = (request[key] for key in ("base_sha", "head_sha", "baseline_upstream_sha", "upstream_sha"))
    initial_installed = policy["initial_installed_anchor"]["source_sha"]
    for sha in {base, head, old, upstream, policy["initial_upstream_sha"], initial_installed}:
        _, raw = _git(repo, "rev-parse", "--verify", sha + "^{commit}", limit=128)
        if raw.decode("ascii").strip() != sha:
            raise PolicyError("COMMIT_IDENTITY_MISMATCH")
    for ancestor, descendant in ((policy["initial_upstream_sha"], old), (old, base), (old, upstream), (initial_installed, base)):
        code, _ = _git(repo, "merge-base", "--is-ancestor", ancestor, descendant, allowed=(0, 1), limit=128)
        if code:
            raise PolicyError("OFFICIAL_ANCESTRY_MISMATCH")
    _, raw = _git(repo, "merge-base", "--all", base, upstream, limit=512)
    if raw.decode("ascii").split() != [old]:
        raise PolicyError("DECLARED_BASELINE_MISMATCH")
    _, raw = _git(repo, "rev-list", "--parents", "-n", "1", head, limit=512)
    if raw.decode("ascii").split() != [head, base, upstream]:
        raise PolicyError("EXACT_MERGE_PARENTS_REQUIRED")
    trees = {sha: _tree(repo, sha) for sha in (base, head, old, upstream)}
    for sha, tag in ((base, request["baseline_tag"]), (old, request["baseline_tag"]), (upstream, request["tag"]), (head, request["tag"])):
        _version(repo, trees[sha], sha, tag)
    fork_paths = _changed(trees[old], trees[base])
    incoming = _changed(trees[old], trees[upstream])
    changed = _changed(trees[base], trees[head])
    if not incoming or not changed or len(incoming) > MAX_CHANGES or len(changed) > MAX_CHANGES:
        raise PolicyError("CHANGESET_SIZE_INVALID")
    # Inspect the incoming delta before computing/restoring any merge. This also
    # rejects forbidden upstream changes that the fork would otherwise overwrite.
    if any(protected_path(path) for path in incoming):
        raise PolicyError("PROTECTED_UPSTREAM_CHANGE")
    if any(protected_path(path) for path in changed):
        raise PolicyError("PROTECTED_CANDIDATE_CHANGE")
    for before, after, paths in ((trees[old], trees[upstream], incoming), (trees[base], trees[head], changed)):
        for path in paths:
            modes = (before.get(path, (None,))[0], after.get(path, (None,))[0])
            if any(mode not in (None, "100644") for mode in modes):
                raise PolicyError("NONREGULAR_OR_EXECUTABLE_CHANGE")
    for path in fork_paths:
        if path != VERSION_PATH and (path in incoming or trees[head].get(path) != trees[base].get(path)):
            raise PolicyError("FORK_FEATURE_PATH_CHANGED")
    code, raw = _git(repo, "merge-tree", "--write-tree", "--no-messages", base, upstream, allowed=(0, 1), limit=MAX_TREE)
    if code:
        raise PolicyError("CLEAN_MERGE_REQUIRED")
    try:
        expected = raw.decode("ascii").strip()
    except UnicodeError:
        raise PolicyError("MERGE_TREE_INVALID") from None
    _sha(expected)
    _, raw_head = _git(repo, "rev-parse", head + "^{tree}", limit=128)
    if raw_head.decode("ascii").strip() != expected:
        raise PolicyError("CANDIDATE_IS_NOT_EXACT_CLEAN_MERGE")
    _, patch = _git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", "--full-index", "--no-renames",
                    base, head, "--", limit=MAX_PATCH)
    return {"schema": 1, "kind": "telegram-strict-source", "request": request,
            "request_id": request_id(request, policy), "policy_sha256": policy_digest(policy),
            "merge_tree": expected, "source_diff_sha256": hashlib.sha256(patch).hexdigest(),
            "fork_paths_sha256": _hash({path: trees[base].get(path) for path in fork_paths}),
            "changed_paths": changed, "publication_allowed": False}


def activation_window_allowed(*, now=None, policy=None):
    policy = validate_policy(policy if policy is not None else load_policy())
    current = _time(now if now is not None else datetime.now(timezone.utc))
    try:
        local = current.astimezone(ZoneInfo(policy["activation_timezone"]))
    except (ZoneInfoNotFoundError, ValueError):
        raise PolicyError("ACTIVATION_TIMEZONE_UNAVAILABLE") from None
    return policy["activation_start_hour"] <= local.hour < policy["activation_end_hour"]


def _validate_source_receipt(source, policy, now):
    _object(source, SOURCE_FIELDS, "SOURCE_RECEIPT")
    if (type(source["schema"]) is not int or source["schema"] != 1
            or source["kind"] != "telegram-strict-source" or source["publication_allowed"] is not False):
        raise PolicyError("SOURCE_RECEIPT_INVALID")
    request = validate_request(source["request"], policy, now=now)
    if source["policy_sha256"] != policy_digest(policy) or source["request_id"] != request_id(request, policy):
        raise PolicyError("SOURCE_RECEIPT_IDENTITY_MISMATCH")
    _sha(source["merge_tree"])
    for key in ("source_diff_sha256", "fork_paths_sha256"):
        _digest(source[key])
    paths = source["changed_paths"]
    if (not isinstance(paths, list) or not 1 <= len(paths) <= MAX_CHANGES
            or any(not isinstance(path, str) for path in paths) or paths != sorted(set(paths))):
        raise PolicyError("SOURCE_RECEIPT_PATHS_INVALID")
    for path in paths:
        _path(path.encode("utf-8"))
        if protected_path(path):
            raise PolicyError("SOURCE_RECEIPT_PROTECTED_PATH")
    return request


def _validate_official_release(release, request, policy):
    _object(release, {"repository", "tag", "sha", "published_at", "fingerprint", "draft", "prerelease", "complete"}, "OFFICIAL_RELEASE")
    if (release["repository"] != policy["upstream_repository"] or release["tag"] != request["tag"]
            or release["sha"] != request["upstream_sha"] or release["published_at"] != request["published_at"]
            or release["fingerprint"] != request["source_fingerprint"]):
        raise PolicyError("OFFICIAL_RELEASE_CHANGED")
    if release["draft"] is not False or release["prerelease"] is not False or release["complete"] is not True:
        raise PolicyError("OFFICIAL_RELEASE_INCOMPLETE_OR_UNSTABLE")


def _validate_proof(kind, proof, head):
    # Generic receipts are deliberately not accepted as raw CI evidence. The
    # collector first validates exact workflow/job names, event, artifact hashes,
    # complete step results and source-bound native/GUI proofs, then emits this
    # narrow summary. Never deserialize this mapping from an agent artifact.
    _object(proof, PROOF_FIELDS, "CHECK_PROOF")
    if proof["status"] != "success" or proof["head_sha"] != head:
        raise PolicyError("REQUIRED_CHECK_NOT_SUCCESSFUL")
    _integer(proof["run_id"], 1, 2**63 - 1, "RUN_ID")
    _integer(proof["run_attempt"], 1, 99, "RUN_ATTEMPT")
    if proof["event"] not in ("push", "workflow_dispatch", "workflow_run"):
        raise PolicyError("CHECK_EVENT_INVALID")
    if kind in ("candidate_push", "production") and proof["event"] != "push":
        raise PolicyError("ACTUAL_PUSH_ADMISSION_REQUIRED")
    _digest(proof["evidence_sha256"], "CHECK_EVIDENCE")
    _digest(proof["subject_sha256"], "CHECK_SUBJECT")


def proof_subject(source_receipt, *, kind, production_identity=None, installed_anchor=None,
                  published_anchor=None, signed_release_sha256=None):
    """Canonical subject to bind verified proof summaries, not a proof producer."""
    if kind not in CHECKS:
        raise PolicyError("CHECK_KIND_INVALID")
    if kind in CHECKS[:4]:
        return _hash({"kind": "candidate-source", "request_id": source_receipt["request_id"],
                      "policy_sha256": source_receipt["policy_sha256"],
                      "merge_tree": source_receipt["merge_tree"]})
    subject = {"kind": "production-release", "request_id": source_receipt["request_id"],
               "policy_sha256": source_receipt["policy_sha256"], "production_identity": production_identity}
    if kind in CHECKS[6:]:
        _digest(signed_release_sha256, "SIGNED_RELEASE")
        subject.update(kind="signed-installed-compatibility", installed_anchor=installed_anchor,
                       published_anchor=published_anchor, signed_release_sha256=signed_release_sha256)
    return _hash(subject)


def assess_release(source_receipt, evidence, *, phase, policy=None, now=None):
    """Check trusted collector receipts with distinct, non-cyclic phase gates.

    ``admit``: real push admission + test packages/startup/fork features; source
    promotion only. ``stage``: also real production + its packages; isolated
    signing/staging only. ``activate``: also shipping signature verification and
    the *installed old client's* retained verifier against those exact signed
    files, current official facts, increasing counters, and Amsterdam 03–06.

    Callers must rerun ``inspect_source`` and use its in-memory return value,
    not accept a source receipt supplied by a candidate. The collector owns
    authenticated remote-ref and proof provenance checks; this offline module
    cannot authenticate a GitHub/API response or an owner message by itself.
    """
    if phase not in ("admit", "stage", "activate"):
        raise PolicyError("RELEASE_PHASE_INVALID")
    policy = validate_policy(policy if policy is not None else load_policy())
    current = _time(now if now is not None else datetime.now(timezone.utc))
    request = _validate_source_receipt(source_receipt, policy, current)
    _object(evidence, EVIDENCE_FIELDS, "EVIDENCE")
    if type(evidence["schema"]) is not int or evidence["schema"] != 1:
        raise PolicyError("EVIDENCE_SCHEMA")
    if (evidence["request_id"] != source_receipt["request_id"]
            or evidence["policy_sha256"] != source_receipt["policy_sha256"]):
        raise PolicyError("EVIDENCE_IDENTITY_MISMATCH")
    if (evidence["current_base_sha"] != request["base_sha"] or evidence["current_head_sha"] != request["head_sha"]
            or evidence["current_upstream_sha"] != request["upstream_sha"]
            or evidence["source_fingerprint"] != request["source_fingerprint"]):
        raise PolicyError("CURRENT_IDENTITY_CHANGED")
    age = current - _time(evidence["collected_at"])
    if not timedelta(0) <= age <= timedelta(seconds=policy["evidence_max_age_seconds"]):
        raise PolicyError("FRESH_FACTS_REQUIRED")
    if evidence["attempt_status"] != "active":
        raise PolicyError("DURABLE_ATTEMPT_NOT_ACTIVE")
    _validate_official_release(evidence["official_release"], request, policy)
    installed = evidence["installed_anchor"]
    _validate_installed_anchor(installed)
    floor = stable_version(policy["initial_upstream_tag"])
    if not floor <= stable_version(installed["tag"]) <= stable_version(request["baseline_tag"]):
        raise PolicyError("COMPATIBLE_INSTALLED_BOOTSTRAP_REQUIRED")
    initial = policy["initial_installed_anchor"]
    if installed["tag"] == initial["tag"] and installed != initial:
        raise PolicyError("INITIAL_INSTALLED_ANCHOR_CHANGED")
    if stable_version(installed["tag"])[:2] != tuple(policy["series"]):
        raise PolicyError("INSTALLED_SERIES_CHANGED")
    published = evidence["published_anchor"]
    _object(published, PUBLISHED_FIELDS, "PUBLISHED_ANCHOR")
    _sha(published["source_sha"])
    _integer(published["fork_build"], 1, 0xFFFFFFFF, "PUBLISHED_COUNTER")
    _digest(published["manifest_sha256"], "PUBLISHED_MANIFEST")
    if stable_version(published["tag"]) > stable_version(request["baseline_tag"]):
        raise PolicyError("PUBLISHED_BASELINE_AHEAD")
    proofs = evidence["checks"]
    if not isinstance(proofs, dict) or set(proofs) - set(CHECKS):
        raise PolicyError("CHECK_SET_INVALID")
    count = 4 if phase == "admit" else 6 if phase == "stage" else len(CHECKS)
    if not set(CHECKS[:count]) <= set(proofs):
        raise PolicyError("REQUIRED_CHECK_MISSING")
    if set(proofs) != set(CHECKS[:count]):
        raise PolicyError("CHECK_SET_PHASE_MISMATCH")
    for kind, proof in proofs.items():
        _validate_proof(kind, proof, request["head_sha"])
    production = evidence["production_identity"]
    if phase == "admit":
        if production is not None:
            raise PolicyError("PREMATURE_PRODUCTION_IDENTITY")
    else:
        _object(production, {"run_id", "run_number", "run_attempt", "fork_build"}, "PRODUCTION_IDENTITY")
        _integer(production["run_id"], 1, 2**63 - 1, "PRODUCTION_RUN")
        _integer(production["run_number"], 1, 4_294_967, "PRODUCTION_RUN_NUMBER")
        _integer(production["run_attempt"], 1, 99, "PRODUCTION_RUN_ATTEMPT")
        counter = _integer(production["fork_build"], 1, 0xFFFFFFFF, "PRODUCTION_COUNTER")
        expected = production["run_number"] * 1000 + production["run_attempt"] * 10
        if counter not in (expected, expected + 1):
            raise PolicyError("PRODUCTION_COUNTER_MISMATCH")
        if counter <= max(installed["fork_build"], published["fork_build"]):
            raise PolicyError("COUNTER_NOT_INCREASING")
        for kind in ("production", "production_packages"):
            if any(proofs[kind][key] != production[key] for key in ("run_id", "run_attempt")):
                raise PolicyError("PRODUCTION_PROOF_RUN_MISMATCH")
    if phase == "activate":
        _digest(evidence["signed_release_sha256"], "SIGNED_RELEASE")
    elif evidence["signed_release_sha256"] is not None:
        raise PolicyError("PREMATURE_SIGNED_RELEASE_IDENTITY")
    for kind, proof in proofs.items():
        expected_subject = proof_subject(source_receipt, kind=kind, production_identity=production,
                                         installed_anchor=installed, published_anchor=published,
                                         signed_release_sha256=evidence["signed_release_sha256"])
        if proof["subject_sha256"] != expected_subject:
            raise PolicyError("CHECK_SUBJECT_MISMATCH")
    in_window = activation_window_allowed(now=current, policy=policy) if phase == "activate" else False
    # Outside the window is a durable ready/deferred state, not permission to
    # activate. The controller schedules the next window and re-collects facts.
    return {"schema": 1, "kind": "telegram-strict-release", "phase": phase,
            "request_id": source_receipt["request_id"], "policy_sha256": source_receipt["policy_sha256"],
            "head_sha": request["head_sha"], "evidence_sha256": _hash(evidence),
            "installed_anchor_sha256": _hash(installed), "published_anchor_sha256": _hash(published),
            "promotion_allowed": phase == "admit", "staging_allowed": phase == "stage",
            "publication_allowed": phase == "activate" and in_window,
            "status": "deferred" if phase == "activate" and not in_window else "eligible",
            "reason": "outside_activation_window" if phase == "activate" and not in_window else "all_required_conditions_passed"}
