#!/usr/bin/env python3
"""Prepare isolated candidates; never promote a source or publish a release.

Run this controller from the trusted release-base checkout. Agent patches are
applied to the index only in a fresh controller job; their code is never run
there. The agent job has no repository-write or production credentials.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import update_prepare as policy


REPOSITORY = "mennya/tdesktop-no-stories"
UPSTREAM = "telegramdesktop/tdesktop"
UPSTREAM_URL = "https://github.com/telegramdesktop/tdesktop.git"
REPOSITORY_URL = "https://github.com/" + REPOSITORY + ".git"
RELEASE_BRANCH = "codex/no-stories"
DIAGNOSTIC_WORKFLOW = "no-stories-windows.yml"
MANIFEST_FIELDS = {
    "schema", "kind", "repository", "base_sha", "fork_tag", "generated_at",
    "source_status", "observations",
}
DIFF_ARGS = (
    "--no-ext-diff", "--no-textconv", "--binary", "--full-index",
    "--no-renames", "--no-color", "--no-relative", "--src-prefix=a/",
    "--dst-prefix=b/", "--ignore-submodules=none",
)
PROTECTED_TOP = {".git", ".github", ".agents", ".codex", ".claude", ".grok"}
PROTECTED_NAMES = {"agents.md", "claude.md", "grok.md", "review.md", "skill.md"}
PROTECTED_EXACT = {".gitmodules", ".gitattributes", ".gitignore"}
MAX_OUTPUT = 2_000_000
DELTA_DIRECTORY = ".auto-preparation-output"
MAX_DELTA_MANIFEST = policy.MAX_CONTROL_BYTES * 8
MAX_DELTA_BYTES = policy.MAX_PATCH_BYTES + MAX_DELTA_MANIFEST + policy.MAX_CHANGED_PATHS * 256
DELTA_FIELDS = {"schema", "kind", "request_id", "base_sha", "upstream_sha", "changes"}
DELTA_CHANGE_FIELDS = {"path", "operation", "mode", "oid", "size", "sha256", "entry"}


class PreparationError(ValueError):
    """Fixed safe code, without command output or credential contents."""


def _time(value):
    if not isinstance(value, str) or len(value) > 40:
        raise PreparationError("TIMESTAMP_INVALID")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise PreparationError("TIMESTAMP_INVALID") from None
    if result.tzinfo is None or result.utcoffset() is None:
        raise PreparationError("TIMESTAMP_INVALID")
    return result.astimezone(timezone.utc)


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value) or value == "0" * 40:
        raise PreparationError("COMMIT_IDENTITY_INVALID")
    return value


def _read_json(path, limit=policy.MAX_CONTROL_BYTES):
    try:
        with Path(path).open("rb") as source:
            data = source.read(limit + 1)
    except OSError:
        raise PreparationError("INPUT_READ_FAILED") from None
    return policy.load_json(data, max_bytes=limit)


def _write_json(path, value):
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def _outputs(**values):
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as target:
            for key, value in values.items():
                text = str(value).lower() if isinstance(value, bool) else str(value)
                if not re.fullmatch(r"[a-z_]+", key) or any(char in text for char in "\r\n\0"):
                    raise PreparationError("OUTPUT_IDENTITY_INVALID")
                target.write(key + "=" + text + "\n")


def _git_env():
    # Git child processes do not need credentials until the create-only push.
    # Retain OS/executable discovery, never arbitrary runner secret variables.
    allowed = {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP",
        "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "LANG",
        "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR", "SYSTEMDRIVE",
    }
    result = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    result.update(GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    result["GIT_CONFIG_GLOBAL"] = os.devnull
    return result


def _git(repo, *args, data=None, allowed=(0,), limit=MAX_OUTPUT, timeout=30, authenticated=False, extra_env=None):
    env = _git_env()
    command = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
               "-c", "core.quotePath=true", "-c", "commit.gpgsign=false",
               "-c", "user.name=Telegram fork preparation",
               "-c", "user.email=actions@users.noreply.github.com", "-C", str(repo)]
    if authenticated:
        token = os.environ.get("GH_TOKEN")
        if not token:
            raise PreparationError("CONTROLLER_TOKEN_REQUIRED")
        env["GH_TOKEN"] = token
        command.extend(["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"])
    if extra_env:
        env.update(extra_env)
    try:
        result = subprocess.run(command + list(args), input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=env, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise PreparationError("GIT_OPERATION_FAILED") from None
    if result.returncode not in allowed or len(result.stdout) > limit:
        raise PreparationError("GIT_OPERATION_FAILED_OR_TOO_LARGE")
    return result.returncode, result.stdout


def _gh(args, *, mutation=False):
    try:
        result = subprocess.run(["gh", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise PreparationError("REMOTE_MUTATION_OUTCOME_UNKNOWN" if mutation else "GITHUB_READ_FAILED") from None
    if result.returncode or len(result.stdout) > policy.MAX_CONTROL_BYTES:
        raise PreparationError("REMOTE_MUTATION_OUTCOME_UNKNOWN" if mutation else "GITHUB_READ_FAILED")
    return result.stdout


def _api(path, fields):
    return policy.load_json(_gh(["api", path, "--jq", fields]), max_bytes=policy.MAX_CONTROL_BYTES)


def current_base():
    result = _api("repos/" + REPOSITORY + "/git/ref/heads/" + RELEASE_BRANCH, "{ref,object}")
    if not isinstance(result, dict) or result.get("ref") != "refs/heads/" + RELEASE_BRANCH:
        raise PreparationError("RELEASE_REF_IDENTITY_INVALID")
    obj = result.get("object", {})
    if not isinstance(obj, dict) or obj.get("type") != "commit":
        raise PreparationError("RELEASE_REF_IDENTITY_INVALID")
    return _sha(obj.get("sha"))


def resolve_upstream(tag, published_at):
    policy.stable_version(tag)
    escaped = quote(tag, safe="")
    release = _api("repos/" + UPSTREAM + "/releases/tags/" + escaped,
                   "{tag_name,draft,prerelease,published_at,html_url}")
    if (not isinstance(release, dict) or release.get("tag_name") != tag
            or release.get("draft") is not False or release.get("prerelease") is not False
            or release.get("html_url") != policy.UPSTREAM_RELEASES + tag
            or _time(release.get("published_at")) != _time(published_at)):
        raise PreparationError("OFFICIAL_STABLE_RELEASE_IDENTITY_INVALID")
    reference = _api("repos/" + UPSTREAM + "/git/ref/tags/" + escaped, "{ref,object}")
    if not isinstance(reference, dict) or reference.get("ref") != "refs/tags/" + tag:
        raise PreparationError("OFFICIAL_TAG_IDENTITY_INVALID")
    obj = reference.get("object", {})
    seen = set()
    for _ in range(5):
        if not isinstance(obj, dict):
            raise PreparationError("OFFICIAL_TAG_CHAIN_INVALID")
        sha = _sha(obj.get("sha"))
        if sha in seen:
            raise PreparationError("OFFICIAL_TAG_CHAIN_INVALID")
        seen.add(sha)
        if obj.get("type") == "commit":
            return sha
        if obj.get("type") != "tag":
            raise PreparationError("OFFICIAL_TAG_CHAIN_INVALID")
        annotated = _api("repos/" + UPSTREAM + "/git/tags/" + sha, "{sha,object}")
        if not isinstance(annotated, dict) or annotated.get("sha") != sha:
            raise PreparationError("OFFICIAL_TAG_CHAIN_INVALID")
        obj = annotated.get("object", {})
    raise PreparationError("OFFICIAL_TAG_CHAIN_INVALID")


def plan(manifest, output, *, now=None):
    now = now or datetime.now(timezone.utc)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    # Never leave a previous successful request available after a failed/no-op run.
    (output / "request.json").unlink(missing_ok=True)
    if not isinstance(manifest, dict) or set(manifest) != MANIFEST_FIELDS:
        raise PreparationError("WATCH_MANIFEST_SCHEMA_INVALID")
    if (type(manifest["schema"]) is not int or manifest["schema"] != 1
            or manifest["kind"] != "telegram-fork-preparation"
            or manifest["repository"] != REPOSITORY or manifest["source_status"] != "ok"):
        raise PreparationError("WATCH_SOURCE_CHECK_REQUIRED")
    generated = _time(manifest["generated_at"])
    if generated > now + timedelta(minutes=10) or now - generated > timedelta(hours=48):
        raise PreparationError("WATCH_MANIFEST_NOT_FRESH")
    base = _sha(manifest["base_sha"])
    observations = manifest["observations"]
    if not isinstance(observations, list) or len(observations) > 1:
        raise PreparationError("WATCH_OBSERVATION_SELECTION_INVALID")
    queue = policy.empty_queue()
    for observation in observations:
        policy.validate_observation(observation)
        queue["observations"][policy.observation_id(observation)] = observation
    eligible = policy.eligible_observations(queue, fork_tag=manifest["fork_tag"], now=now)
    if not eligible:
        _write_json(output / "plan.json", {"schema": 1, "request_ready": False,
                                          "promotion_allowed": False, "publication_allowed": False})
        _outputs(request_ready=False)
        return None
    if current_base() != base:
        raise PreparationError("RELEASE_BASE_MOVED")
    observation = eligible[0]
    upstream = resolve_upstream(observation["tag"], observation["published_at"])
    request = policy.bind_request(observation, upstream_sha=upstream, base_sha=base)
    branch = candidate_branch(request)
    existing = planned_candidate(branch)
    if existing is not None:
        _write_json(output / "plan.json", {"schema": 1, "request_ready": False,
                   "request_id": request["request_id"], "candidate_branch": branch, "candidate_sha": existing,
                   "candidate_url": "https://github.com/" + REPOSITORY + "/tree/" + branch,
                   "verification_status": "unknown",
                   "reason": "candidate_already_present", "promotion_allowed": False, "publication_allowed": False})
        _outputs(request_ready=False, request_id=request["request_id"], candidate_branch=branch)
        return None
    _write_json(output / "request.json", request)
    _write_json(output / "plan.json", {"schema": 1, "request_ready": True,
              "request_id": request["request_id"], "promotion_allowed": False, "publication_allowed": False})
    _outputs(request_ready=True, request_id=request["request_id"], candidate_branch=branch)
    return request


def candidate_branch(request):
    policy.validate_request(request)
    tag = request["tag"].removeprefix("v").replace(".", "-")
    return "codex/candidate/auto-" + tag + "-" + request["request_id"][:16]


def planned_candidate(branch):
    # matching-refs has an explicit empty-list result, avoiding ambiguous 404 handling.
    refs = _api("repos/" + REPOSITORY + "/git/matching-refs/heads/" + branch, "[.[] | {ref,object}]")
    if not isinstance(refs, list) or len(refs) > 10:
        raise PreparationError("CANDIDATE_REF_LOOKUP_INVALID")
    exact = [entry for entry in refs if isinstance(entry, dict) and entry.get("ref") == "refs/heads/" + branch]
    if not exact:
        return None
    if len(exact) != 1 or not isinstance(exact[0].get("object"), dict) or exact[0]["object"].get("type") != "commit":
        raise PreparationError("CANDIDATE_REF_LOOKUP_INVALID")
    return _sha(exact[0]["object"].get("sha"))


def _clean_base(repo, request):
    policy.validate_request(request)
    _, head = _git(repo, "rev-parse", "--verify", "HEAD", limit=128)
    if head.decode("ascii").strip() != request["base_sha"]:
        raise PreparationError("FRESH_RELEASE_BASE_CHECKOUT_REQUIRED")
    _, status = _git(repo, "status", "--porcelain=v1", "--untracked-files=all", limit=policy.MAX_CONTROL_BYTES)
    if status:
        raise PreparationError("CLEAN_CHECKOUT_REQUIRED")


def _fetch_upstream(repo, request):
    _git(repo, "fetch", "--no-tags", "--", UPSTREAM_URL, request["upstream_sha"], timeout=180)
    _, commit = _git(repo, "rev-parse", "--verify", request["upstream_sha"] + "^{commit}", limit=128)
    if commit.decode("ascii").strip() != request["upstream_sha"]:
        raise PreparationError("FETCHED_UPSTREAM_IDENTITY_INVALID")
    for sha, expected in ((request["base_sha"], None), (request["upstream_sha"], request["tag"])):
        _, version = _git(repo, "show", sha + ":Telegram/build/version", limit=4096)
        match = re.search(rb"^AppVersionStrSmall[ \t]+([0-9.]+)[ \t]*\r?$", version, re.MULTILINE)
        if not match:
            raise PreparationError("SOURCE_VERSION_IDENTITY_INVALID")
        actual = policy.stable_version(match[1].decode("ascii"))
        if ((expected and actual != policy.stable_version(expected))
                or (not expected and actual >= policy.stable_version(request["tag"]))):
            raise PreparationError("SOURCE_VERSION_IDENTITY_INVALID")
        for field in (b"BetaChannel", b"AlphaVersion"):
            value = re.search(rb"^" + field + rb"[ \t]+([0-9]+)[ \t]*\r?$", version, re.MULTILINE)
            if expected and (not value or value[1] != b"0"):
                raise PreparationError("STABLE_SOURCE_REQUIRED")


def _protected(path):
    pieces = path.casefold().split("/")
    return (any(piece in PROTECTED_TOP for piece in pieces)
            or pieces[-1] in PROTECTED_NAMES or path.casefold() in PROTECTED_EXACT
            or path.casefold().startswith(("telegram/build/no-stories/", "telegram/resources/no-stories/update/")))


def _paths(data):
    try:
        return {part.decode("utf-8") for part in data.split(b"\0") if part}
    except UnicodeError:
        raise PreparationError("PATH_ENCODING_INVALID") from None


def _restore_controls(repo, base):
    _, tracked = _git(repo, "ls-tree", "-r", "--name-only", "-z", base)
    _, staged = _git(repo, "ls-files", "--cached", "-z")
    base_paths = _paths(tracked)
    controls = {path for path in base_paths | _paths(staged) if _protected(path)}
    restore, remove = sorted(controls & base_paths), sorted(controls - base_paths)
    for paths, operation in ((restore, "restore"), (remove, "remove")):
        for offset in range(0, len(paths), 100):
            batch = paths[offset:offset + 100]
            if operation == "restore":
                _git(repo, "restore", "--source=" + base, "--staged", "--worktree", "--", *batch)
            else:
                _git(repo, "rm", "--force", "--ignore-unmatch", "--", *batch)


def start(repo, request):
    _clean_base(repo, request)
    _fetch_upstream(repo, request)
    already, _ = _git(repo, "merge-base", "--is-ancestor", request["upstream_sha"], request["base_sha"], allowed=(0, 1))
    if already == 0:
        raise PreparationError("UPSTREAM_ALREADY_IN_BASE")
    code, _ = _git(repo, "merge", "--no-ff", "--no-commit", request["upstream_sha"], allowed=(0, 1), timeout=120)
    _, merge_head = _git(repo, "rev-parse", "--verify", "MERGE_HEAD", limit=128)
    if merge_head.decode("ascii").strip() != request["upstream_sha"]:
        raise PreparationError("UPSTREAM_MERGE_IDENTITY_INVALID")
    _restore_controls(repo, request["base_sha"])
    _, unresolved = _git(repo, "diff", "--name-only", "--diff-filter=U", "-z")
    return {"schema": 1, "request_id": request["request_id"], "merge_conflicts": bool(unresolved),
            "merge_exit": code, "promotion_allowed": False, "publication_allowed": False}


def _patch(repo, base):
    return _git(repo, "diff", "--cached", *DIFF_ARGS, base, "--", limit=policy.MAX_PATCH_BYTES)[1]


def _commit(repo, request, tree, patch):
    digest = hashlib.sha256(patch).hexdigest()
    message = ("Prepare Telegram " + request["tag"] + "\n\nPreparation identity: " + request["request_id"]
               + "\nPatch SHA256: " + digest + "\nNo source promotion or publication.\n")
    date = _time(request["published_at"]).isoformat()
    env = {"GIT_AUTHOR_NAME": "Telegram fork preparation", "GIT_AUTHOR_EMAIL": "actions@users.noreply.github.com",
           "GIT_COMMITTER_NAME": "Telegram fork preparation", "GIT_COMMITTER_EMAIL": "actions@users.noreply.github.com",
           "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    return _git(repo, "commit-tree", tree, "-p", request["base_sha"], "-p", request["upstream_sha"],
                data=message.encode("utf-8"), limit=128, extra_env=env)[1].decode("ascii").strip()


def _tree_entries(repo, sha):
    _, data = _git(repo, "ls-tree", "-r", "-z", sha)
    entries = {}
    for part in data.split(b"\0"):
        if part:
            try:
                metadata, path = part.split(b"\t", 1)
                mode, _kind, oid = metadata.split()
                entries[path.decode("utf-8")] = {"mode": mode.decode("ascii"), "sha": oid.decode("ascii")}
            except (UnicodeError, ValueError):
                raise PreparationError("TREE_ENTRY_INVALID") from None
    return entries


def _index_plan(repo, request):
    upstream = _tree_entries(repo, request["upstream_sha"])
    expected_version = upstream.get("Telegram/build/version")
    _, final_version = _git(repo, "rev-parse", "--verify", ":Telegram/build/version", limit=128)
    if (not expected_version or expected_version["mode"] != "100644"
            or final_version.decode("ascii").strip() != expected_version["sha"]):
        raise PreparationError("FINAL_VERSION_MUST_MATCH_OFFICIAL_SOURCE")
    _, raw = _git(repo, "diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z",
                  request["base_sha"], "--", limit=policy.MAX_CONTROL_BYTES * 8)
    changes = policy.parse_raw_diff(raw, upstream_entries=upstream,
                                   base_entries=_tree_entries(repo, request["base_sha"]))
    patch = _patch(repo, request["base_sha"])
    if not patch:
        raise PreparationError("EMPTY_PATCH")
    _, tree = _git(repo, "write-tree", limit=128)
    head = _commit(repo, request, tree.decode("ascii").strip(), patch)
    return patch, head, sorted(change["path"] for change in changes)


def _candidate_output(repo, request, output):
    patch, head, paths = _index_plan(repo, request)
    control = {"schema": 1, "request_id": request["request_id"], "base_sha": request["base_sha"],
               "upstream_sha": request["upstream_sha"], "head_sha": head, "changed_paths": paths,
               "summary_ru": "Подготовлен кандидат " + request["tag"] + "; публикация требует подтверждения владельца."}
    checked = policy.inspect_candidate(repo, request=request, head_sha=head, control=control)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    (output / "candidate.patch").write_bytes(patch)
    _write_json(output / "report.json", control)
    _write_json(output / "policy.json", checked)
    return checked


def finish(repo, request, output):
    policy.validate_request(request)
    _, head = _git(repo, "rev-parse", "HEAD", limit=128)
    if head.decode("ascii").strip() != request["base_sha"]:
        raise PreparationError("AGENT_MUST_NOT_CREATE_COMMITS")
    _, merge_head = _git(repo, "rev-parse", "--verify", "MERGE_HEAD", limit=128)
    if merge_head.decode("ascii").strip() != request["upstream_sha"]:
        raise PreparationError("UPSTREAM_MERGE_IDENTITY_INVALID")
    _, unresolved = _git(repo, "diff", "--name-only", "--diff-filter=U", "-z")
    if unresolved:
        raise PreparationError("UNRESOLVED_NATIVE_CONFLICTS")
    _git(repo, "add", "--all", "--")
    return _candidate_output(repo, request, output)


def _delta_path(path):
    policy.validate_path(path)
    if _protected(path) or path.casefold().split("/")[0] == DELTA_DIRECTORY:
        raise PreparationError("DELTA_CONTROL_PATH_REJECTED")
    return path


def _index_entries(repo):
    _, raw = _git(repo, "ls-files", "--stage", "-z")
    result = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        try:
            metadata, name = record.split(b"\t", 1)
            mode, oid, stage = metadata.decode("ascii").split()
            path = name.decode("utf-8")
        except (ValueError, UnicodeError):
            raise PreparationError("INDEX_ENTRY_INVALID") from None
        result.setdefault(path, []).append({"mode": mode, "sha": oid, "stage": stage})
    return result


def _conflict_markers(data):
    return bool(re.search(rb"^(?:<<<<<<<(?: |$)|=======$|>>>>>>>(?: |$)|\|\|\|\|\|\|\|(?: |$))", data, re.MULTILINE))


def _write_delta_archive(destination, manifest, payloads):
    metadata = json.dumps(manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(metadata) > MAX_DELTA_MANIFEST:
        raise PreparationError("DELTA_MANIFEST_TOO_LARGE")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink() or destination.exists() and not destination.is_file():
        raise PreparationError("DELTA_OUTPUT_TYPE_INVALID")
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, data in [("manifest.json", metadata), *payloads]:
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o600) << 16
            archive.writestr(info, data, compress_type=zipfile.ZIP_STORED)
    if destination.stat().st_size > MAX_DELTA_BYTES:
        destination.unlink()
        raise PreparationError("DELTA_ARCHIVE_TOO_LARGE")


def export_delta(repo, request, output):
    """Read the final worktree without staging or writing any Git metadata."""
    policy.validate_request(request)
    repo = Path(repo).resolve(strict=True)
    output = Path(output).resolve()
    reserved = (repo / DELTA_DIRECTORY).resolve()
    if ((repo / DELTA_DIRECTORY).is_symlink() or not output.is_relative_to(reserved)
            or not reserved.is_relative_to(repo)):
        raise PreparationError("DELTA_OUTPUT_MUST_BE_INSIDE_RESERVED_WORKSPACE_DIRECTORY")
    _, head = _git(repo, "rev-parse", "HEAD", limit=128)
    _, merge_head = _git(repo, "rev-parse", "--verify", "MERGE_HEAD", limit=128)
    if head.decode("ascii").strip() != request["base_sha"] or merge_head.decode("ascii").strip() != request["upstream_sha"]:
        raise PreparationError("UPSTREAM_MERGE_IDENTITY_INVALID")
    _, tracked = _git(repo, "diff", "--name-only", "--no-ext-diff", "--no-textconv", "--no-renames", "-z",
                      "--ignore-submodules=none", request["base_sha"], "--")
    _, untracked = _git(repo, "ls-files", "--others", "--exclude-standard", "-z")
    paths = _paths(tracked) | _paths(untracked)
    paths = {path for path in paths if path.casefold().split("/")[0] != DELTA_DIRECTORY}
    if not 1 <= len(paths) <= policy.MAX_CHANGED_PATHS:
        raise PreparationError("DELTA_CHANGESET_SIZE_INVALID")
    base = _tree_entries(repo, request["base_sha"])
    upstream = _tree_entries(repo, request["upstream_sha"])
    index = _index_entries(repo)
    changes, payloads, seen, total = [], [], set(), 0
    for path in sorted(paths):
        _delta_path(path)
        if path.casefold() in seen:
            raise PreparationError("DELTA_CASE_COLLISION")
        seen.add(path.casefold())
        staged = index.get(path, [])
        entry = {"path": path, "operation": "delete", "mode": "000000", "oid": None,
                 "size": 0, "sha256": None, "entry": None}
        if any(item["mode"] == "160000" for item in staged):
            if (len(staged) != 1 or staged[0]["stage"] != "0" or base.get(path, {}).get("mode") != "160000"
                    or upstream.get(path, {}).get("mode") != "160000"
                    or staged[0]["sha"] != upstream[path]["sha"]):
                raise PreparationError("DELTA_GITLINK_REQUIRES_OWNER_REVIEW")
            entry.update(operation="gitlink", mode="160000", oid=staged[0]["sha"])
        else:
            target = repo / path
            cursor = repo
            for component in path.split("/"):
                cursor = cursor / component
                if cursor.is_symlink():
                    raise PreparationError("DELTA_REGULAR_BOUNDED_FILES_ONLY")
            if not target.resolve().is_relative_to(repo):
                raise PreparationError("DELTA_FILE_OUTSIDE_WORKSPACE")
            try:
                metadata = target.lstat()
            except FileNotFoundError:
                if base.get(path, {}).get("mode") not in ("100644", "100755"):
                    raise PreparationError("DELTA_DELETION_IDENTITY_INVALID") from None
            else:
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > policy.MAX_PATCH_BYTES:
                    raise PreparationError("DELTA_REGULAR_BOUNDED_FILES_ONLY")
                with target.open("rb") as source:
                    data = source.read(policy.MAX_PATCH_BYTES + 1)
                total += len(data)
                if total > policy.MAX_PATCH_BYTES or len(data) != metadata.st_size:
                    raise PreparationError("DELTA_CONTENT_TOO_LARGE_OR_CHANGED")
                if _conflict_markers(data):
                    raise PreparationError("DELTA_UNRESOLVED_CONFLICT_MARKERS")
                name = "files/" + str(len(payloads)).zfill(6)
                mode = "100755" if metadata.st_mode & 0o111 else "100644"
                if os.name == "nt" and path in base and base[path]["mode"] in ("100644", "100755"):
                    mode = base[path]["mode"]
                entry.update(operation="write", mode=mode, size=len(data),
                             sha256=hashlib.sha256(data).hexdigest(), entry=name)
                payloads.append((name, data))
        changes.append(entry)
    manifest = {"schema": 1, "kind": "telegram-fork-worktree-delta", "request_id": request["request_id"],
                "base_sha": request["base_sha"], "upstream_sha": request["upstream_sha"], "changes": changes}
    output.mkdir(parents=True, exist_ok=True)
    if (output / "delta-manifest.json").is_symlink():
        raise PreparationError("DELTA_OUTPUT_TYPE_INVALID")
    _write_delta_archive(output / "delta.zip", manifest, payloads)
    _write_json(output / "delta-manifest.json", manifest)
    return {"schema": 1, "request_id": request["request_id"], "files": len(changes),
            "delta_bytes": (output / "delta.zip").stat().st_size, "git_metadata_changed": False,
            "publication_allowed": False, "promotion_allowed": False}


def _read_delta(delta, request):
    policy.validate_request(request)
    delta = Path(delta)
    if delta.stat().st_size > MAX_DELTA_BYTES:
        raise PreparationError("DELTA_ARCHIVE_TOO_LARGE")
    try:
        with zipfile.ZipFile(delta) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if (archive.comment or len(infos) > policy.MAX_CHANGED_PATHS + 1
                    or len(set(names)) != len(names) or "manifest.json" not in names):
                raise PreparationError("DELTA_ARCHIVE_LAYOUT_INVALID")
            for info in infos:
                file_type = stat.S_IFMT(info.external_attr >> 16)
                if (info.filename != "manifest.json" and not re.fullmatch(r"files/[0-9]{6}", info.filename)
                        or info.is_dir() or info.compress_type != zipfile.ZIP_STORED or info.flag_bits & 1
                        or file_type not in (0, stat.S_IFREG)):
                    raise PreparationError("DELTA_ARCHIVE_ENTRY_INVALID")
            if archive.getinfo("manifest.json").file_size > MAX_DELTA_MANIFEST:
                raise PreparationError("DELTA_MANIFEST_TOO_LARGE")
            data = archive.read("manifest.json")
            manifest = policy.load_json(data, max_bytes=MAX_DELTA_MANIFEST)
            if (not isinstance(manifest, dict) or set(manifest) != DELTA_FIELDS
                    or type(manifest["schema"]) is not int or manifest["schema"] != 1
                    or manifest["kind"] != "telegram-fork-worktree-delta"
                    or any(manifest[key] != request[key] for key in ("request_id", "base_sha", "upstream_sha"))):
                raise PreparationError("DELTA_MANIFEST_IDENTITY_INVALID")
            changes = manifest["changes"]
            if not isinstance(changes, list) or not 1 <= len(changes) <= policy.MAX_CHANGED_PATHS:
                raise PreparationError("DELTA_CHANGESET_SIZE_INVALID")
            seen, entries, total, result = set(), {"manifest.json"}, 0, []
            for change in changes:
                if not isinstance(change, dict) or set(change) != DELTA_CHANGE_FIELDS:
                    raise PreparationError("DELTA_CHANGE_SCHEMA_INVALID")
                path = _delta_path(change["path"])
                if path.casefold() in seen:
                    raise PreparationError("DELTA_CASE_COLLISION")
                seen.add(path.casefold())
                operation = change["operation"]
                if type(change["size"]) is not int or not 0 <= change["size"] <= policy.MAX_PATCH_BYTES:
                    raise PreparationError("DELTA_CONTENT_SIZE_INVALID")
                payload = None
                if operation == "write":
                    name = change["entry"]
                    if (change["mode"] not in ("100644", "100755") or change["oid"] is not None
                            or not isinstance(name, str) or not re.fullmatch(r"files/[0-9]{6}", name)
                            or name in entries or name not in names or archive.getinfo(name).file_size != change["size"]
                            or not isinstance(change["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", change["sha256"])):
                        raise PreparationError("DELTA_FILE_METADATA_INVALID")
                    total += change["size"]
                    if total > policy.MAX_PATCH_BYTES:
                        raise PreparationError("DELTA_CONTENT_TOO_LARGE_OR_CHANGED")
                    payload = archive.read(name)
                    if len(payload) != change["size"] or hashlib.sha256(payload).hexdigest() != change["sha256"]:
                        raise PreparationError("DELTA_FILE_DIGEST_INVALID")
                    if _conflict_markers(payload):
                        raise PreparationError("DELTA_UNRESOLVED_CONFLICT_MARKERS")
                    entries.add(name)
                elif operation in ("delete", "gitlink"):
                    expected_mode = "000000" if operation == "delete" else "160000"
                    if (change["mode"] != expected_mode or change["size"] != 0
                            or change["entry"] is not None or change["sha256"] is not None
                            or operation == "delete" and change["oid"] is not None):
                        raise PreparationError("DELTA_NONFILE_METADATA_INVALID")
                    if operation == "gitlink":
                        _sha(change["oid"])
                else:
                    raise PreparationError("DELTA_OPERATION_INVALID")
                result.append((change, payload))
            if entries != set(names):
                raise PreparationError("DELTA_ARCHIVE_UNREFERENCED_ENTRIES")
            return result
    except (zipfile.BadZipFile, RuntimeError, EOFError, OverflowError):
        raise PreparationError("DELTA_ARCHIVE_INVALID") from None


def finalize(repo, request, delta, output):
    """Validate an agent archive in a fresh secret-free job and build canonical output."""
    _clean_base(repo, request)
    changes = _read_delta(delta, request)
    _fetch_upstream(repo, request)
    base = _tree_entries(repo, request["base_sha"])
    upstream = _tree_entries(repo, request["upstream_sha"])
    records = []
    for change, payload in changes:
        path, operation = change["path"], change["operation"]
        if operation == "delete":
            if base.get(path, {}).get("mode") not in ("100644", "100755"):
                raise PreparationError("DELTA_DELETION_IDENTITY_INVALID")
            mode, oid = "000000", "0" * 40
        elif operation == "gitlink":
            if (base.get(path, {}).get("mode") != "160000" or upstream.get(path, {}).get("mode") != "160000"
                    or upstream[path]["sha"] != change["oid"]):
                raise PreparationError("DELTA_GITLINK_REQUIRES_OWNER_REVIEW")
            mode, oid = "160000", change["oid"]
        else:
            mode = change["mode"]
            _, raw_oid = _git(repo, "hash-object", "-w", "--stdin", data=payload, limit=128)
            oid = _sha(raw_oid.decode("ascii").strip())
        records.append(mode.encode("ascii") + b" " + oid.encode("ascii") + b"\t" + path.encode("utf-8") + b"\0")
    _git(repo, "update-index", "-z", "--index-info", data=b"".join(records))
    return _candidate_output(repo, request, output)


def _remote_candidate(repo, branch):
    _, data = _git(repo, "ls-remote", "--refs", REPOSITORY_URL, "refs/heads/" + branch,
                   authenticated=True, limit=256, timeout=60)
    if not data:
        return None
    try:
        sha, ref = data.decode("ascii").strip().split("\t")
    except (UnicodeError, ValueError):
        raise PreparationError("CANDIDATE_REF_LOOKUP_INVALID") from None
    if ref != "refs/heads/" + branch:
        raise PreparationError("CANDIDATE_REF_LOOKUP_INVALID")
    return _sha(sha)


def record(repo, request, patch, control, output):
    _clean_base(repo, request)
    if not isinstance(patch, bytes) or not 1 <= len(patch) <= policy.MAX_PATCH_BYTES:
        raise PreparationError("PATCH_SIZE_INVALID")
    if current_base() != request["base_sha"]:
        raise PreparationError("RELEASE_BASE_MOVED")
    if resolve_upstream(request["tag"], request["published_at"]) != request["upstream_sha"]:
        raise PreparationError("OFFICIAL_TAG_MOVED")
    _fetch_upstream(repo, request)
    # --cached changes only the trusted job's index, never untrusted source on disk.
    _git(repo, "apply", "--cached", "--check", "--binary", "--whitespace=nowarn", data=patch)
    _git(repo, "apply", "--cached", "--binary", "--whitespace=nowarn", data=patch)
    canonical, head, paths = _index_plan(repo, request)
    if canonical != patch:
        raise PreparationError("NONCANONICAL_AGENT_PATCH")
    policy.validate_control(control, request=request, head_sha=head, changed_paths=paths)
    checked = policy.inspect_candidate(repo, request=request, head_sha=head, control=control)
    branch = candidate_branch(request)
    result = {**checked, "candidate_branch": branch, "candidate_sha": head,
              "candidate_url": "https://github.com/" + REPOSITORY + "/tree/" + branch,
              "diagnostic_dispatch": "not-requested", "admission_granted": False,
              "status": "recorded", "release_branch_changed": False}
    output = Path(output)
    if current_base() != request["base_sha"]:
        raise PreparationError("RELEASE_BASE_MOVED")
    existing = _remote_candidate(repo, branch)
    if existing is not None:
        if existing != head:
            raise PreparationError("CANDIDATE_BRANCH_EXISTS_DIFFERENT_HEAD")
        result["diagnostic_dispatch"] = "already-recorded"
    else:
        try:
            # Empty lease creates only an absent ref, and can never overwrite it.
            _git(repo, "push", "--porcelain", "--force-with-lease=refs/heads/" + branch + ":",
                 REPOSITORY_URL, head + ":refs/heads/" + branch, authenticated=True, timeout=120)
        except PreparationError:
            # Reconcile a lost push response read-only; never retry the write.
            try:
                observed = _remote_candidate(repo, branch)
            except PreparationError:
                observed = None
            if observed != head:
                result.update(status="blocked", diagnostic_dispatch="not-requested", reason="CANDIDATE_PUSH_OUTCOME_UNKNOWN")
                _write_json(output / "result.json", result)
                raise PreparationError("CANDIDATE_PUSH_OUTCOME_UNKNOWN") from None
        if current_base() != request["base_sha"]:
            result.update(status="blocked", reason="RELEASE_BASE_MOVED", diagnostic_dispatch="not-requested")
            _write_json(output / "result.json", result)
            raise PreparationError("RELEASE_BASE_MOVED")
        # This is diagnostic only. It cannot replace push-triggered admission.
        try:
            _gh(["workflow", "run", DIAGNOSTIC_WORKFLOW, "--repo", REPOSITORY, "--ref", branch,
                 "-f", "build_kind=verification", "-f", "verification_packages=true"], mutation=True)
            result["diagnostic_dispatch"] = "requested"
        except PreparationError:
            result.update(status="blocked", diagnostic_dispatch="unknown", reason="DIAGNOSTIC_DISPATCH_OUTCOME_UNKNOWN")
            _write_json(output / "result.json", result)
            _outputs(candidate_branch=branch, candidate_sha=head, diagnostic_dispatch="unknown")
            raise PreparationError("DIAGNOSTIC_DISPATCH_OUTCOME_UNKNOWN") from None
    _write_json(output / "result.json", result)
    _outputs(candidate_branch=branch, candidate_sha=head, diagnostic_dispatch=result["diagnostic_dispatch"])
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    planning = sub.add_parser("plan")
    planning.add_argument("--manifest", type=Path, required=True)
    planning.add_argument("--output", type=Path, required=True)
    for name in ("start", "finish", "export", "finalize", "record"):
        command = sub.add_parser(name)
        command.add_argument("--request", type=Path, required=True)
        command.add_argument("--repo", type=Path, required=True)
        if name != "start":
            command.add_argument("--output", type=Path, required=True)
        if name == "record":
            command.add_argument("--patch", type=Path, required=True)
            command.add_argument("--report", type=Path, required=True)
        if name == "finalize":
            command.add_argument("--delta", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            plan(_read_json(args.manifest), args.output)
        else:
            request = _read_json(args.request)
            policy.validate_request(request)
            if args.command == "start":
                result = start(args.repo, request)
            elif args.command == "finish":
                result = finish(args.repo, request, args.output)
            elif args.command == "export":
                result = export_delta(args.repo, request, args.output)
            elif args.command == "finalize":
                result = finalize(args.repo, request, args.delta, args.output)
            else:
                with args.patch.open("rb") as source:
                    patch = source.read(policy.MAX_PATCH_BYTES + 1)
                result = record(args.repo, request, patch, _read_json(args.report), args.output)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, UnicodeError, PreparationError, policy.PolicyError) as error:
        code = str(error) if isinstance(error, (PreparationError, policy.PolicyError)) else "LOCAL_INPUT_OR_OUTPUT_FAILED"
        if not re.fullmatch(r"[A-Z0-9_]+", code):
            code = "PREPARATION_REJECTED"
        print("Preparation stopped: " + code, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
