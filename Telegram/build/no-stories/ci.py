"""Plan source-bound validation and promote an exactly checked commit."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from urllib.parse import urlencode
import zipfile


REPOSITORY = "mennya/tdesktop-no-stories"
RELEASE_BRANCH = "codex/no-stories"
CANDIDATE_PREFIX = "codex/candidate/"
WORKFLOW = "no-stories-windows.yml"
WORKFLOW_PATH = ".github/workflows/" + WORKFLOW
CHECKS = {"regression-models", "Windows validation"}
NATIVE_CHECK = "Windows compiler"
REUSABLE_NATIVE_CHECK = "candidate-checks / Windows compiler"
REUSABLE_REGRESSION_CHECK = "candidate-checks / regression-models"
SKIPPED_NATIVE_CHECK = (
    "Windows ${{ (((needs.pipeline.outputs.pipeline == 'production') "
    "&& 'production') || 'compiler') }}"
)
PLAN_ARTIFACT = "validation-plan"
PLAN_FILE = "validation-plan.json"
MAX_PLAN_ARCHIVE = 65536
WATCH_FILES = {
    ".github/workflows/release-watch.yml",
    ".github/scripts/release_watch.py",
    ".github/scripts/test_release_watch.py",
    ".github/release-watch-config.json",
}


class ValidationError(RuntimeError):
    pass


def commit_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value) or value == "0" * 40:
        raise ValidationError("Expected a complete nonzero commit SHA.")
    return value


def pipeline(event_name, ref):
    if event_name not in ("push", "workflow_dispatch"):
        raise ValidationError("Only repository pushes and manual dispatch are supported.")
    if ref == "refs/heads/" + RELEASE_BRANCH:
        return "production"
    if ref.startswith("refs/heads/" + CANDIDATE_PREFIX):
        return "validation"
    raise ValidationError("Use the release branch or a codex/candidate/ task branch.")


def git(root, *arguments):
    result = subprocess.run(
        ["git", "-C", str(root), *arguments],
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    if result.returncode:
        raise ValidationError("Git operation failed: " + arguments[0] + ".")
    return result.stdout.strip()


def github_bytes(endpoint):
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", endpoint],
        capture_output=True, check=False, timeout=30,
    )
    if result.returncode:
        status = re.search(rb"HTTP (\d{3})", result.stderr)
        suffix = " (HTTP " + status.group(1).decode("ascii") + ")" if status else ""
        raise ValidationError("GitHub validation lookup failed" + suffix + ".")
    return result.stdout


def api(endpoint):
    try:
        return json.loads(github_bytes(endpoint))
    except (ValueError, UnicodeError):
        raise ValidationError("GitHub returned an invalid validation response.") from None


def changed_entries(raw):
    parts = raw.split("\0")
    if parts == [""]:
        return []
    if parts[-1] != "" or len(parts[:-1]) % 2:
        raise ValidationError("Incomplete changed-file metadata.")
    result = []
    for index in range(0, len(parts) - 1, 2):
        header, path = parts[index:index + 2]
        fields = header.lstrip(":").split()
        if not header.startswith(":") or len(fields) != 5:
            raise ValidationError("Unexpected changed-file metadata.")
        old_mode, new_mode, old_blob, new_blob, status = fields
        if not all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (old_blob, new_blob)):
            raise ValidationError("Unexpected changed-file object identity.")
        parsed = PurePosixPath(path)
        if (not path or parsed.is_absolute() or ".." in parsed.parts
                or "\\" in path or ":" in path or any(ord(c) < 32 for c in path)):
            raise ValidationError("Unsafe changed-file path.")
        result.append((path, old_mode, new_mode, status))
    return result


def change_scope(entries):
    if not entries:
        return "native"
    watch = False
    for path, old_mode, new_mode, status in entries:
        if (old_mode not in ("000000", "100644", "100755")
                or new_mode not in ("000000", "100644", "100755")
                or status not in ("A", "D", "M")):
            return "native"
        if path in WATCH_FILES:
            watch = True
        elif path != "README.md" and not (
                path.startswith("docs/") and PurePosixPath(path).suffix.lower() == ".md"):
            return "native"
    return "watch" if watch else "docs"


def source_plan(root, base, head):
    commit_id(base)
    commit_id(head)
    if base == head or git(root, "merge-base", base, head) != base:
        raise ValidationError("Rebase the candidate onto the current release branch.")
    raw = git(root, "diff", "--raw", "--no-abbrev", "--no-renames", "-z", base, head, "--")
    entries = changed_entries(raw)
    scope = change_scope(entries)
    return {
        "base_commit": base,
        "head_commit": head,
        "change_scope": scope,
        "native_required": scope == "native",
        "changed_paths": len(entries),
        "diff_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    }


def candidate_run(run, head, workflow_id):
    return (
        run.get("head_sha") == head
        and run.get("workflow_id") == workflow_id
        and isinstance(run.get("path"), str)
        and run["path"].split("@", 1)[0] == WORKFLOW_PATH
        and (run.get("head_repository") or {}).get("full_name", "").lower()
        == REPOSITORY.lower()
        and isinstance(run.get("head_branch"), str)
        and run["head_branch"].startswith(CANDIDATE_PREFIX)
        and run.get("event") in ("push", "workflow_dispatch")
    )


def checked_run(runs, jobs, head, workflow_id):
    eligible = [run for run in runs if candidate_run(run, head, workflow_id)]
    if not eligible:
        raise ValidationError("This commit has no trusted candidate validation run.")
    latest = max(eligible, key=lambda run: run["id"])
    if latest.get("event") != "push":
        raise ValidationError("Publication requires push-triggered candidate checks; manual dispatch is diagnostic.")
    if latest.get("status") != "completed" or latest.get("conclusion") != "success":
        raise ValidationError("The latest candidate validation has not succeeded.")
    records = jobs(latest["id"])
    actual = {job.get("name"): job for job in records}
    if len(actual) != len(records):
        raise ValidationError("Validation job names are ambiguous.")
    for name in CHECKS | {"pipeline"}:
        job = actual.get(name, {})
        if job.get("status") != "completed" or job.get("conclusion") != "success":
            raise ValidationError("Required validation job did not succeed: " + name)
        if job.get("head_sha") != head:
            raise ValidationError("Validation job belongs to another commit.")
    return latest


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate validation plan field.")
        result[key] = value
    return result


def read_manifest(data):
    if len(data) > MAX_PLAN_ARCHIVE:
        raise ValidationError("Validation plan archive exceeds its size limit.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) != 1 or members[0].filename != PLAN_FILE or members[0].file_size > 16384:
                raise ValidationError("Unexpected validation plan archive contents.")
            return json.loads(archive.read(members[0]), object_pairs_hook=unique_object)
    except (ValueError, UnicodeError, OSError, KeyError, zipfile.BadZipFile, RuntimeError):
        raise ValidationError("Validation plan archive is invalid.") from None


def validate_manifest(manifest, run, head):
    if not isinstance(manifest, dict):
        raise ValidationError("Invalid validation plan.")
    if (type(manifest.get("schema")) is not int or manifest["schema"] != 1
            or manifest.get("repository") != REPOSITORY
            or manifest.get("head_commit") != head
            or type(manifest.get("run_id")) is not int or manifest["run_id"] != run["id"]
            or manifest.get("event") != "push"):
        raise ValidationError("Validation plan is not bound to this candidate run.")
    commit_id(manifest.get("base_commit"))
    scope = manifest.get("change_scope")
    count = manifest.get("changed_paths")
    if (scope not in ("watch", "docs", "native")
            or type(manifest.get("native_required")) is not bool
            or manifest["native_required"] != (scope == "native")
            or type(count) is not int or count < 0 or (not count and scope != "native")
            or not isinstance(manifest.get("diff_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", manifest["diff_sha256"])):
        raise ValidationError("Validation plan classification is invalid.")
    return manifest


def require_validation(head, request=api, download=github_bytes):
    commit_id(head)
    workflow = request("repos/" + REPOSITORY + "/actions/workflows/" + WORKFLOW)
    if workflow.get("path") != WORKFLOW_PATH:
        raise ValidationError("Unexpected validation workflow identity.")
    query = urlencode({"head_sha": head, "per_page": 100})
    result = request(
        "repos/" + REPOSITORY + "/actions/workflows/" + WORKFLOW + "/runs?" + query
    )
    job_records = {}

    def jobs(run_id):
        response = request(
            "repos/" + REPOSITORY + "/actions/runs/" + str(run_id)
            + "/jobs?filter=latest&per_page=100"
        )
        if response.get("total_count", 0) > 100:
            raise ValidationError("Validation job list is incomplete.")
        job_records[run_id] = response.get("jobs", [])
        return job_records[run_id]

    run = checked_run(result.get("workflow_runs", []), jobs, head, workflow["id"])
    response = request(
        "repos/" + REPOSITORY + "/actions/runs/" + str(run["id"]) + "/artifacts?per_page=100"
    )
    if response.get("total_count", 0) > 100:
        raise ValidationError("Validation artifact list is incomplete.")
    artifacts = [item for item in response.get("artifacts", []) if item.get("name") == PLAN_ARTIFACT]
    if (len(artifacts) != 1 or artifacts[0].get("expired") is not False
            or type(artifacts[0].get("id")) is not int or artifacts[0]["id"] <= 0
            or type(artifacts[0].get("size_in_bytes")) is not int
            or not 0 < artifacts[0]["size_in_bytes"] <= MAX_PLAN_ARCHIVE):
        raise ValidationError("Trusted validation plan is missing or expired; run fresh candidate push checks.")
    artifact = artifacts[0]
    data = download("repos/" + REPOSITORY + "/actions/artifacts/" + str(artifact["id"]) + "/zip")
    digest = artifact.get("digest")
    if digest != "sha256:" + hashlib.sha256(data).hexdigest():
        raise ValidationError("Validation plan artifact digest does not match.")
    manifest = validate_manifest(read_manifest(data), run, head)
    # Reusable workflows prefix inner job names with the exact caller job id.
    # Keep the former explicit compiler identity for still-retained legacy
    # push plans, never accept arbitrary suffix/prefix matches.
    names = {NATIVE_CHECK, REUSABLE_NATIVE_CHECK}
    if not manifest["native_required"]:
        names.add(SKIPPED_NATIVE_CHECK)
    matches = [job for job in job_records[run["id"]] if job.get("name") in names]
    if len(matches) != 1:
        raise ValidationError("Native compiler job identity is missing or ambiguous.")
    native = matches[0]
    reusable_regressions = [job for job in job_records[run["id"]]
                            if job.get("name") == REUSABLE_REGRESSION_CHECK]
    if native.get("name") == REUSABLE_NATIVE_CHECK:
        if (len(reusable_regressions) != 1
                or reusable_regressions[0].get("status") != "completed"
                or reusable_regressions[0].get("conclusion") != "success"
                or reusable_regressions[0].get("head_sha") != head):
            raise ValidationError("Reusable source regression job did not succeed for this commit.")
    elif reusable_regressions:
        raise ValidationError("Validation mixes legacy and reusable job identities.")
    expected = "success" if manifest["native_required"] else "skipped"
    if (native.get("status") != "completed" or native.get("conclusion") != expected
            or native.get("head_sha") != head):
        raise ValidationError("Native compiler result does not match the validated source plan.")
    if manifest["native_required"] and "windows-2022" not in native.get("labels", []):
        raise ValidationError("Native compiler validation did not run on the required Windows runner.")
    if not manifest["native_required"] and (
            native.get("runner_id") not in (None, 0) or native.get("runner_name") not in (None, "")):
        raise ValidationError("Skipped native validation unexpectedly allocated a runner.")
    return {**run, "validation_plan": manifest}


def verify_checkout(root, manifest, expected_base=None):
    if expected_base is not None and manifest["base_commit"] != expected_base:
        raise ValidationError("The release baseline changed; validate a new candidate push.")
    actual = source_plan(root, manifest["base_commit"], manifest["head_commit"])
    if any(manifest.get(key) != value for key, value in actual.items()):
        raise ValidationError("Validation plan does not match the exact source changes.")
    return actual


def context(root):
    if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY:
        raise ValidationError("This workflow is scoped to the personal fork.")
    head = commit_id(os.environ.get("GITHUB_SHA", ""))
    if git(root, "rev-parse", "HEAD") != head:
        raise ValidationError("Checkout does not match the requested commit.")
    mode = pipeline(os.environ.get("GITHUB_EVENT_NAME"), os.environ.get("GITHUB_REF", ""))
    return head, mode


def plan(root, manifest_path=None):
    head, mode = context(root)
    if mode == "validation":
        base = commit_id(git(root, "rev-parse", "origin/" + RELEASE_BRANCH))
        selected = source_plan(root, base, head)
        validation_run = ""
    else:
        run = require_validation(head)
        selected = verify_checkout(root, run["validation_plan"])
        if os.environ.get("GITHUB_EVENT_NAME") == "push":
            if commit_id(os.environ.get("PUSH_BASE", "")) != selected["base_commit"]:
                raise ValidationError("Production push does not match the validated release baseline.")
        validation_run = str(run["id"])
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if not re.fullmatch(r"[1-9][0-9]*", run_id):
        raise ValidationError("Expected a GitHub workflow run identity.")
    manifest = {
        "schema": 1, "repository": REPOSITORY, **selected,
        "run_id": int(run_id), "event": os.environ["GITHUB_EVENT_NAME"],
    }
    windows_required = selected["native_required"] or os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch"
    outputs = {
        "pipeline": mode,
        "base_commit": selected["base_commit"],
        "validation_run_id": validation_run,
        "change_scope": selected["change_scope"],
        "native_required": str(selected["native_required"]).lower(),
        "windows_required": str(windows_required).lower(),
        "diff_sha256": selected["diff_sha256"],
        "changed_paths": str(selected["changed_paths"]),
    }
    if manifest_path is not None:
        Path(manifest_path).write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for key, value in outputs.items():
            output.write(key + "=" + value + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        Path(summary).write_text(
            "Change class: " + selected["change_scope"] + "\n\n"
            + "Windows compiler: " + ("required" if windows_required else "not required for allowlisted Watch/docs changes")
            + "\n\nBase: " + selected["base_commit"] + "\n\nHead: " + head + "\n",
            encoding="utf-8",
        )
    print(json.dumps({"commit": head, **outputs}))
    return manifest


def gate(root):
    head, _mode = context(root)
    actual = source_plan(root, os.environ.get("BASE_COMMIT", ""), head)
    if (actual["change_scope"] != os.environ.get("CHANGE_SCOPE")
            or actual["diff_sha256"] != os.environ.get("DIFF_SHA256")
            or str(actual["changed_paths"]) != os.environ.get("CHANGED_PATHS")
            or str(actual["native_required"]).lower() != os.environ.get("NATIVE_REQUIRED")):
        raise ValidationError("Admission gate does not match the checked source plan.")
    windows_required = actual["native_required"] or os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch"
    if str(windows_required).lower() != os.environ.get("WINDOWS_REQUIRED"):
        raise ValidationError("Unexpected Windows compiler requirement.")
    if os.environ.get("PIPELINE_RESULT") != "success" or os.environ.get("REGRESSION_RESULT") != "success":
        raise ValidationError("Planning and source regression checks must succeed.")
    expected = "success" if windows_required else "skipped"
    if os.environ.get("WINDOWS_RESULT") != expected:
        raise ValidationError("Required Windows compiler validation did not finish as planned.")
    print(json.dumps({"admission": "passed", "change_scope": actual["change_scope"], "windows_result": expected}))


def promote(root, head, expected_base):
    commit_id(head)
    commit_id(expected_base)
    if git(root, "rev-parse", "HEAD") != head or git(root, "status", "--porcelain"):
        raise ValidationError("Promote the exact clean candidate checkout.")
    branch = git(root, "branch", "--show-current")
    if not branch.startswith(CANDIDATE_PREFIX):
        raise ValidationError("Promotion requires a candidate task branch.")
    run = require_validation(head)
    if run["head_branch"] != branch:
        raise ValidationError("Validation belongs to another candidate branch.")
    remote = git(root, "ls-remote", "origin", "refs/heads/" + RELEASE_BRANCH).split()
    if len(remote) != 2 or remote[0] != expected_base:
        raise ValidationError("The release branch moved; rebase and validate again.")
    verify_checkout(root, run["validation_plan"], expected_base)
    git(root, "push", "origin", head + ":refs/heads/" + RELEASE_BRANCH)
    print(json.dumps({"promoted_commit": head, "validation_run_id": run["id"], "change_scope": run["validation_plan"]["change_scope"]}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    planning = sub.add_parser("plan")
    planning.add_argument("--manifest", type=Path)
    sub.add_parser("gate")
    promotion = sub.add_parser("promote")
    promotion.add_argument("--commit", required=True)
    promotion.add_argument("--expected-base", required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[3]
    try:
        if args.command == "plan":
            plan(root, args.manifest)
        elif args.command == "gate":
            gate(root)
        else:
            promote(root, args.commit, args.expected_base)
    except (ValidationError, OSError, UnicodeError, subprocess.TimeoutExpired) as error:
        if isinstance(error, ValidationError):
            parser.exit(1, str(error) + "\n")
        parser.exit(1, "Validation helper could not finish its local or API operation.\n")


if __name__ == "__main__":
    main()
