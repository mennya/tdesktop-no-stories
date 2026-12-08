#!/usr/bin/env python3
"""Pure release preparation policy and read-only candidate inspection.

No helper publishes, promotes, authenticates, dispatches CI, or changes Git.
Candidate diff metadata must come from trusted Git, never an agent report.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path


MAX_OBSERVATIONS = 256
MAX_SOURCE_BYTES = 64_000
MAX_CONTROL_BYTES = 64_000
MAX_PATCH_BYTES = 8_000_000
MAX_CHANGED_PATHS = 1024
UPSTREAM_RELEASES = "https://github.com/telegramdesktop/tdesktop/releases/tag/"
SHA = re.compile(r"[0-9a-f]{40}\Z")
FINGERPRINT = re.compile(r"[0-9a-f]{64}\Z")
VERSION = re.compile(r"v?([0-9]{1,6})\.([0-9]{1,6})(?:\.([0-9]{1,6}))?\Z")
OBSERVATION_FIELDS = {
    "id", "tag", "fingerprint", "published_at", "observed_at", "security",
    "complete", "important", "category", "summary_ru", "reason_ru",
}
REQUEST_FIELDS = OBSERVATION_FIELDS | {"upstream_sha", "base_sha", "request_id"}
CONTROL_FIELDS = {
    "schema", "request_id", "base_sha", "upstream_sha", "head_sha",
    "changed_paths", "summary_ru",
}


class PolicyError(ValueError):
    """An input is invalid or requires owner review."""


def _object(value, fields, label):
    if not isinstance(value, dict) or set(value) != fields:
        raise PolicyError(label + "_SCHEMA")


def _string(value, maximum, label, *, allow_empty=False):
    if not isinstance(value, str):
        raise PolicyError(label + "_INVALID")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError:
        raise PolicyError(label + "_INVALID") from None
    if size > maximum or (not value and not allow_empty) or "\0" in value:
        raise PolicyError(label + "_INVALID")
    return value


def stable_version(tag):
    """Accept stable numeric tags only; v7.4 and v7.4.0 compare equally."""
    if not isinstance(tag, str) or not (match := VERSION.fullmatch(tag)):
        raise PolicyError("STABLE_TAG_REQUIRED")
    return tuple(int(part or 0) for part in match.groups())


def _sha(value, label):
    if not isinstance(value, str) or not SHA.fullmatch(value) or value == "0" * 40:
        raise PolicyError(label + "_INVALID")
    return value


def _fingerprint(value):
    if not isinstance(value, str) or not FINGERPRINT.fullmatch(value):
        raise PolicyError("SOURCE_FINGERPRINT_INVALID")
    return value


def _time(value=None):
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, str):
        if len(value) > 40:
            raise PolicyError("TIMESTAMP_INVALID")
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise PolicyError("TIMESTAMP_INVALID") from None
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise PolicyError("TIMEZONE_REQUIRED")
    return value.astimezone(timezone.utc)


def _timestamp(value=None):
    return _time(value).isoformat(timespec="seconds").replace("+00:00", "Z")


def normalize_timestamp(value):
    if not isinstance(value, str):
        raise PolicyError("OFFICIAL_PUBLICATION_TIME_REQUIRED")
    return _timestamp(value)


def source_fingerprint(item):
    """Match release_watch.digest on its public source identity exactly."""
    if not isinstance(item, dict):
        raise PolicyError("WATCH_ITEM_INVALID")
    text = _string(item.get("text"), MAX_SOURCE_BYTES, "SOURCE_TEXT", allow_empty=True)
    url = _string(item.get("url"), 512, "SOURCE_URL")
    payload = json.dumps({"text": text, "url": url}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def empty_queue():
    return {"schema": 1, "observations": {}}


def validate_observation(item):
    _object(item, OBSERVATION_FIELDS, "OBSERVATION")
    stable_version(item["tag"])
    if item["id"] != "release:" + item["tag"]:
        raise PolicyError("RELEASE_ID_INVALID")
    _fingerprint(item["fingerprint"])
    normalize_timestamp(item["published_at"])
    normalize_timestamp(item["observed_at"])
    for field in ("security", "complete", "important"):
        if type(item[field]) is not bool:
            raise PolicyError("OBSERVATION_BOOLEAN_INVALID")
    _string(item["category"], 64, "CATEGORY")
    _string(item["summary_ru"], 2048, "SUMMARY", allow_empty=True)
    _string(item["reason_ru"], 2048, "REASON", allow_empty=True)


def observation_id(item):
    validate_observation(item)
    return item["id"] + ":" + item["fingerprint"]


def validate_queue(queue):
    _object(queue, {"schema", "observations"}, "QUEUE")
    if type(queue["schema"]) is not int or queue["schema"] != 1:
        raise PolicyError("QUEUE_SCHEMA")
    observations = queue["observations"]
    if not isinstance(observations, dict) or len(observations) > MAX_OBSERVATIONS:
        raise PolicyError("QUEUE_CAPACITY")
    for key, item in observations.items():
        if key != observation_id(item):
            raise PolicyError("OBSERVATION_IDENTITY_MISMATCH")


def record_observation(queue, item, result, *, published_at, security=False, observed_at=None):
    """Persist classification before notification; the input queue is unchanged.

    Old source fingerprints remain history. The caller must intersect eligible
    observations with fresh complete official sources before scheduling work.
    """
    validate_queue(queue)
    updated = copy.deepcopy(queue)
    if not isinstance(item, dict):
        raise PolicyError("WATCH_ITEM_INVALID")
    if item.get("kind") != "release":
        return updated
    tag = item.get("tag")
    stable_version(tag)
    if item.get("id") != "release:" + tag or item.get("url") != UPSTREAM_RELEASES + tag:
        raise PolicyError("OFFICIAL_RELEASE_IDENTITY_REQUIRED")
    if not isinstance(result, dict) or type(result.get("important")) is not bool:
        raise PolicyError("CLASSIFICATION_INVALID")
    if type(security) is not bool or type(item.get("complete", True)) is not bool:
        raise PolicyError("OBSERVATION_BOOLEAN_INVALID")
    published_at = normalize_timestamp(published_at)
    observation = {
        "id": item["id"], "tag": tag, "fingerprint": source_fingerprint(item),
        "published_at": published_at, "observed_at": _timestamp(observed_at),
        "security": security, "complete": item.get("complete", True),
        "important": result["important"], "category": result.get("category", "other"),
        "summary_ru": result.get("summary_ru", ""), "reason_ru": result.get("reason_ru", ""),
    }
    key = observation_id(observation)
    previous = updated["observations"].get(key)
    if previous:
        observation["observed_at"] = previous["observed_at"]
    elif len(updated["observations"]) >= MAX_OBSERVATIONS:
        raise PolicyError("QUEUE_CAPACITY")
    updated["observations"][key] = observation
    return updated


def eligible_observations(queue, *, fork_tag, now=None, cooldown_hours=48):
    """Return newest suitable releases, independently of notification history.

    fork_tag is the current fork SOURCE upstream version, not installed_tag.
    security must come from the trusted detector, never from an agent report.
    """
    validate_queue(queue)
    base = stable_version(fork_tag)
    if type(cooldown_hours) is not int or not 0 <= cooldown_hours <= 720:
        raise PolicyError("COOLDOWN_INVALID")
    current = _time(now)
    suitable = []
    for item in queue["observations"].values():
        published = _time(item["published_at"])
        if (stable_version(item["tag"]) <= base or not item["important"]
                or not item["complete"] or published > current):
            continue
        if not item["security"] and current - published < timedelta(hours=cooldown_hours):
            continue
        suitable.append(copy.deepcopy(item))
    return sorted(suitable, key=lambda x: (stable_version(x["tag"]), _time(x["published_at"]), x["fingerprint"]), reverse=True)


def request_identity(request):
    """Bind tag, exact upstream commit, source fingerprint and fork base."""
    if not isinstance(request, dict):
        raise PolicyError("REQUEST_SCHEMA")
    stable_version(request.get("tag"))
    payload = {
        "tag": request["tag"], "upstream_sha": _sha(request.get("upstream_sha"), "UPSTREAM_SHA"),
        "fingerprint": _fingerprint(request.get("fingerprint")),
        "base_sha": _sha(request.get("base_sha"), "BASE_SHA"),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def bind_request(observation, *, upstream_sha, base_sha):
    validate_observation(observation)
    request = {**copy.deepcopy(observation), "upstream_sha": _sha(upstream_sha, "UPSTREAM_SHA"),
               "base_sha": _sha(base_sha, "BASE_SHA")}
    request["request_id"] = request_identity(request)
    return request


def validate_request(request):
    _object(request, REQUEST_FIELDS, "REQUEST")
    validate_observation({key: request[key] for key in OBSERVATION_FIELDS})
    if request["request_id"] != request_identity(request):
        raise PolicyError("REQUEST_IDENTITY_MISMATCH")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PolicyError("DUPLICATE_JSON_FIELD")
        result[key] = value
    return result


def load_json(data, *, max_bytes=MAX_CONTROL_BYTES):
    if not isinstance(data, bytes) or len(data) > max_bytes:
        raise PolicyError("CONTROL_SIZE")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs,
                          parse_constant=lambda _value: (_ for _ in ()).throw(PolicyError("NONFINITE_JSON")))
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise PolicyError("CONTROL_JSON_INVALID") from None


def validate_path(path):
    _string(path, 512, "PATH")
    if (path.startswith("/") or "\\" in path or ":" in path
            or any(ord(char) < 32 or ord(char) == 127 for char in path)):
        raise PolicyError("PATH_INVALID")
    for component in path.split("/"):
        if component in ("", ".", "..") or component[-1] in (" ", "."):
            raise PolicyError("PATH_INVALID")
        stem = component.split(".", 1)[0].upper()
        if stem in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"(?:COM|LPT)[1-9]", stem):
            raise PolicyError("WINDOWS_RESERVED_PATH")
    return path


def _require_non_control_path(path):
    validate_path(path)
    lower = path.casefold()
    parts = lower.split("/")
    if any(part in {".git", ".github", ".agents", ".codex", ".claude", ".grok"} for part in parts):
        raise PolicyError("CONTROL_PATH_REQUIRES_OWNER_REVIEW")
    if parts[-1] in {"agents.md", "review.md", "skill.md", ".gitmodules", ".gitattributes",
                     ".env", ".netrc", ".npmrc", ".pypirc", "auth.json"}:
        raise PolicyError("POLICY_PATH_REQUIRES_OWNER_REVIEW")
    if (lower.startswith(("telegram/build/no-stories/", "telegram/resources/no-stories/update/", "telegram/sourcefiles/updater/",
                          "telegram/sourcefiles/test/", "telegram/sourcefiles/tests/fork_feature_acceptance."))
            or "fork_update" in lower or "signing" in lower or "private_key" in lower):
        raise PolicyError("UPDATE_TRUST_PATH_REQUIRES_OWNER_REVIEW")
    return path


def require_source_path(path):
    """Allow native source adaptation, separately from exact upstream entries."""
    _require_non_control_path(path)
    lower = path.casefold()
    if lower == "telegram/build/version":
        return path
    if (lower.split("/")[-1] in {"cmakelists.txt", "makefile"}
            or lower.endswith((".cmake", ".yml", ".yaml"))):
        raise PolicyError("BUILD_ADAPTATION_REQUIRES_OWNER_REVIEW")
    if not lower.startswith(("telegram/sourcefiles/", "telegram/resources/")):
        raise PolicyError("NON_SOURCE_PATH_REQUIRES_OWNER_REVIEW")
    return path


def parse_tree(raw):
    """Parse trusted git ls-tree -r -z output, including exact gitlinks."""
    if not isinstance(raw, bytes) or len(raw) > 8_000_000 or not raw.endswith(b"\0"):
        raise PolicyError("TREE_INVALID")
    result = {}
    records = raw[:-1].split(b"\0")
    if len(records) > 100_000:
        raise PolicyError("TREE_TOO_LARGE")
    for record in records:
        match = re.fullmatch(rb"(100644|100755|120000|160000) (blob|commit) ([0-9a-f]{40})\t(.+)", record)
        if not match:
            raise PolicyError("TREE_ENTRY_INVALID")
        mode, kind, sha, path_bytes = match.groups()
        if (mode == b"160000") != (kind == b"commit"):
            raise PolicyError("TREE_OBJECT_INVALID")
        try:
            path = path_bytes.decode("utf-8")
        except UnicodeError:
            raise PolicyError("PATH_ENCODING_INVALID") from None
        validate_path(path)
        if path in result:
            raise PolicyError("DUPLICATE_TREE_ENTRY")
        result[path] = {"mode": mode.decode(), "sha": sha.decode()}
    return result


def _validate_tree_map(entries):
    if not isinstance(entries, dict) or len(entries) > 100_000:
        raise PolicyError("TREE_MAP_INVALID")
    for path, entry in entries.items():
        validate_path(path)
        _object(entry, {"mode", "sha"}, "TREE_MAP_ENTRY")
        if entry["mode"] not in ("100644", "100755", "120000", "160000"):
            raise PolicyError("TREE_MAP_MODE_INVALID")
        _sha(entry["sha"], "TREE_OBJECT")


def parse_raw_diff(raw, *, upstream_entries=None, base_entries=None, upstream_gitlinks=None):
    """Parse trusted git diff --raw --no-abbrev --no-renames -z output."""
    if not isinstance(raw, bytes) or len(raw) > MAX_CONTROL_BYTES * 8 or not raw.endswith(b"\0"):
        raise PolicyError("RAW_DIFF_INVALID")
    tokens = raw[:-1].split(b"\0")
    if len(tokens) % 2 or not tokens or len(tokens) // 2 > MAX_CHANGED_PATHS:
        raise PolicyError("CHANGESET_SIZE")
    changes, seen = [], set()
    upstream_entries = upstream_entries or {}
    base_entries = base_entries or {}
    if upstream_gitlinks:
        upstream_entries = {**upstream_entries, **{
            path: {"mode": "160000", "sha": sha} for path, sha in upstream_gitlinks.items()}}
    _validate_tree_map(upstream_entries)
    _validate_tree_map(base_entries)
    pattern = rb":([0-7]{6}) ([0-7]{6}) ([0-9a-f]{40}) ([0-9a-f]{40}) ([AMD])"
    for index in range(0, len(tokens), 2):
        match = re.fullmatch(pattern, tokens[index])
        if not match:
            raise PolicyError("RAW_DIFF_ENTRY_INVALID")
        old_mode, new_mode, old_sha, new_sha, status = (part.decode("ascii") for part in match.groups())
        if ((status == "A" and (old_mode != "000000" or new_mode == "000000"))
                or (status == "D" and (new_mode != "000000" or old_mode == "000000"))
                or (status == "M" and "000000" in (old_mode, new_mode))):
            raise PolicyError("RAW_DIFF_MODE_INVALID")
        if (old_mode == "000000") != (old_sha == "0" * 40) or (new_mode == "000000") != (new_sha == "0" * 40):
            raise PolicyError("RAW_DIFF_OBJECT_INVALID")
        try:
            path = tokens[index + 1].decode("utf-8")
        except UnicodeError:
            raise PolicyError("PATH_ENCODING_INVALID") from None
        _require_non_control_path(path)
        official = upstream_entries.get(path)
        before = base_entries.get(path)
        if "160000" in (old_mode, new_mode):
            if (old_mode != "160000" or new_mode != "160000" or status != "M"
                    or not before or before.get("mode") != "160000"
                    or before.get("sha") != old_sha
                    or official != {"mode": "160000", "sha": new_sha}):
                raise PolicyError("GITLINK_REQUIRES_OWNER_REVIEW")
        elif old_mode not in ("000000", "100644", "100755") or new_mode not in ("000000", "100644", "100755"):
            raise PolicyError("NONREGULAR_FILE_REQUIRES_OWNER_REVIEW")
        elif ((new_mode == "000000" and upstream_entries and path not in upstream_entries)
              or official == {"mode": new_mode, "sha": new_sha}):
            pass
        else:
            require_source_path(path)
        if path.casefold() in seen:
            raise PolicyError("CASE_COLLIDING_PATHS")
        seen.add(path.casefold())
        changes.append({"path": path, "old_mode": old_mode, "new_mode": new_mode,
                        "old_sha": old_sha, "new_sha": new_sha, "status": status})
    return changes


def validate_control(data, *, request, head_sha, changed_paths):
    validate_request(request)
    _sha(head_sha, "HEAD_SHA")
    control = load_json(data) if isinstance(data, bytes) else data
    _object(control, CONTROL_FIELDS, "CONTROL")
    if type(control["schema"]) is not int or control["schema"] != 1:
        raise PolicyError("CONTROL_SCHEMA")
    if any(control[field] != request[field] for field in ("request_id", "base_sha", "upstream_sha")) or control["head_sha"] != head_sha:
        raise PolicyError("CONTROL_IDENTITY_MISMATCH")
    paths = control["changed_paths"]
    if (not isinstance(paths, list) or not 1 <= len(paths) <= MAX_CHANGED_PATHS
            or any(not isinstance(path, str) for path in paths)
            or len(set(paths)) != len(paths) or set(paths) != set(changed_paths)):
        raise PolicyError("CONTROL_PATHS_MISMATCH")
    for path in paths:
        _require_non_control_path(path)
    _string(control["summary_ru"], 4096, "CONTROL_SUMMARY")
    return copy.deepcopy(control)


def _git(repo, *args, limit=MAX_PATCH_BYTES):
    process = timer = None
    try:
        process = subprocess.Popen(["git", "-c", "core.fsmonitor=false", "-C", str(repo), *args],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   env=dict(os.environ))
        timer = threading.Timer(30, process.kill)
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
    if code or len(output) > limit:
        raise PolicyError("GIT_INSPECTION_FAILED_OR_TOO_LARGE")
    return output


def inspect_candidate(repo, *, request, head_sha, control):
    """Read exact committed trees; never trust agent-provided file lists.

    This proves source/control policy only. It is not CI admission, application
    validation, or permission to publish. The caller owns checkout isolation and
    must apply no unreviewed agent patch to a credential-bearing worktree.
    """
    validate_request(request)
    _sha(head_sha, "HEAD_SHA")
    for commit in (request["base_sha"], request["upstream_sha"], head_sha):
        if _git(repo, "rev-parse", "--verify", commit + "^{commit}", limit=128).decode().strip() != commit:
            raise PolicyError("COMMIT_IDENTITY_MISMATCH")
    for ancestor in (request["base_sha"], request["upstream_sha"]):
        _git(repo, "merge-base", "--is-ancestor", ancestor, head_sha, limit=128)
    upstream_entries = parse_tree(_git(repo, "ls-tree", "-r", "-z", "--full-tree", request["upstream_sha"], limit=8_000_000))
    base_entries = parse_tree(_git(repo, "ls-tree", "-r", "-z", "--full-tree", request["base_sha"], limit=8_000_000))
    official_version = upstream_entries.get("Telegram/build/version")
    if official_version:
        version_raw = _git(repo, "ls-tree", "-z", "--full-tree", head_sha, "--", "Telegram/build/version", limit=1024)
        candidate_version = parse_tree(version_raw).get("Telegram/build/version") if version_raw else None
        if candidate_version != official_version:
            raise PolicyError("UPSTREAM_VERSION_IDENTITY_MISMATCH")
    raw = _git(repo, "diff", "--raw", "--no-abbrev", "--no-renames", "-z", request["base_sha"], head_sha, "--", limit=MAX_CONTROL_BYTES * 8)
    changes = parse_raw_diff(raw, upstream_entries=upstream_entries, base_entries=base_entries)
    patch = _git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", "--full-index", "--no-renames", request["base_sha"], head_sha, "--", limit=MAX_PATCH_BYTES)
    if not patch:
        raise PolicyError("EMPTY_PATCH")
    validate_control(control, request=request, head_sha=head_sha, changed_paths=[change["path"] for change in changes])
    return {"schema": 1, "request_id": request["request_id"], "base_sha": request["base_sha"],
            "upstream_sha": request["upstream_sha"], "head_sha": head_sha,
            "patch_sha256": hashlib.sha256(patch).hexdigest(), "patch_bytes": len(patch),
            "changed_paths": sorted(change["path"] for change in changes),
            "publication_allowed": False, "promotion_allowed": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    planning = sub.add_parser("plan", help="Print suitable persisted observations; never dispatch work")
    planning.add_argument("--queue", type=Path, required=True)
    planning.add_argument("--fork-tag", required=True)
    planning.add_argument("--now")
    args = parser.parse_args(argv)
    try:
        queue = load_json(args.queue.read_bytes(), max_bytes=2_000_000)
        result = eligible_observations(queue, fork_tag=args.fork_tag, now=args.now)
        print(json.dumps({"schema": 1, "eligible": result, "publication_allowed": False,
                          "promotion_allowed": False}, ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, PolicyError) as error:
        print("Preparation planning rejected: " + (str(error) if isinstance(error, PolicyError) else "QUEUE_READ_FAILED"))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
