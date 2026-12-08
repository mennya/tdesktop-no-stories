#!/usr/bin/env python3
"""One explicit, disposable App push probe; never promote or publish a release.

Only a fixed Markdown file is added on a unique candidate branch. All operative
source/CI trees remain identical to current protected main. Every write has a
prior receipt; uncertain object writes abort, uncertain refs get GET-only
reconciliation. Run once from the reviewed hosted controller workflow.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import tempfile
import time
from datetime import datetime, timezone

import auto_publish_controller as trusted
import auto_publish_policy as policy
import prepare_candidate as git_tools
import release_watch as watch


REPOSITORY = trusted.REPOSITORY
RELEASE_BRANCH = trusted.RELEASE_BRANCH
WORKFLOW = trusted.WORKFLOW
ROOT = Path(__file__).resolve().parents[2]
MAX_WAIT_SECONDS = 12 * 60
POLL_SECONDS = 30


class ProbeError(ValueError):
    def __init__(self, code, *, uncertain=False):
        super().__init__(code)
        self.uncertain = uncertain


def fail(code, **kwargs):
    raise ProbeError(code, **kwargs)


def require_context(env, repo):
    if (env.get("GITHUB_ACTIONS") != "true" or env.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or env.get("RUNNER_OS") != "Linux" or env.get("GITHUB_REPOSITORY") != REPOSITORY
            or env.get("GITHUB_REF") != "refs/heads/" + RELEASE_BRANCH
            or env.get("GITHUB_WORKFLOW_REF") != REPOSITORY + "/" + WORKFLOW + "@refs/heads/" + RELEASE_BRANCH
            or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch" or env.get("TELEGRAM_OPERATOR_PROBE") != "true"
            or env.get("TELEGRAM_AUTO_PUBLISH_ENABLED") != "false"
            or env.get("GITHUB_RUN_ATTEMPT") != "1"
            or not re.fullmatch(r"[1-9][0-9]{0,17}", env.get("GITHUB_RUN_ID", ""))):
        fail("TRUSTED_FIRST_ATTEMPT_PROBE_CONTEXT_REQUIRED")
    source = policy._sha(env.get("GITHUB_SHA"))
    _, raw = policy._git(repo, "rev-parse", "--verify", "HEAD^{commit}", limit=128)
    if raw.decode("ascii").strip() != source:
        fail("PROBE_CHECKOUT_SOURCE_MISMATCH")
    return source


def verify_token_scope(value):
    if (not isinstance(value, dict) or type(value.get("total_count")) is not int or value["total_count"] != 1
            or not isinstance(value.get("repositories"), list) or len(value["repositories"]) != 1
            or value["repositories"][0].get("full_name") != REPOSITORY):
        fail("PROBE_TOKEN_MUST_EXPOSE_ONLY_TARGET_REPOSITORY")


def probe_document(run_id, source):
    return ("# Disposable release operator probe\n\n"
            "This fixed Markdown fixture verifies GitHub App push-triggered CI.\n"
            "It changes no operative source, permissions, update feed or installed client.\n\n"
            "Controller run: " + run_id + "\nSource: " + source + "\n").encode("ascii")


def write_receipt(path, value, *, first=False):
    path = Path(path)
    if path.is_symlink() or (first and os.path.lexists(path)):
        fail("PROBE_RECEIPT_ALREADY_EXISTS_OR_UNSAFE")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".operator-probe-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(json.dumps(value, sort_keys=True, indent=2).encode() + b"\n")
            output.flush()
            os.fsync(output.fileno())
        if first:
            try:
                os.link(temporary, path)
            except FileExistsError:
                fail("PROBE_RECEIPT_ALREADY_EXISTS_OR_UNSAFE")
        else:
            os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def prepare_objects(repo, isolated, source, run_id, at):
    """Use an index-only bare overlay: no checkout, hooks, filters or execution."""
    _, raw = policy._git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects", limit=4096)
    objects = Path(raw.decode("utf-8").strip()).resolve(strict=True)
    if not objects.is_dir() or any(c in str(objects) for c in "\r\n\0"):
        fail("PROBE_OBJECT_STORE_INVALID")
    policy._git(isolated, "init", "--bare", "--template=", ".", limit=4096)
    (Path(isolated) / "objects/info/alternates").write_bytes((objects.as_posix() + "\n").encode())
    _, raw = policy._git(isolated, "rev-parse", source + "^{tree}", limit=128)
    original_tree = policy._sha(raw.decode("ascii").strip())
    path, body = "docs/operator-probes/" + run_id + ".md", probe_document(run_id, source)
    _, present = policy._git(isolated, "ls-tree", source, "--", path, limit=1024)
    if present:
        fail("PROBE_DOCUMENT_ALREADY_EXISTS")
    _, raw = git_tools._git(isolated, "hash-object", "-w", "--stdin", data=body, limit=128)
    blob = policy._sha(raw.decode("ascii").strip())
    expected_blob = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
    if blob != expected_blob:
        fail("PROBE_BLOB_IDENTITY_INVALID")
    policy._git(isolated, "read-tree", source, limit=128)
    policy._git(isolated, "update-index", "--add", "--cacheinfo", "100644," + blob + "," + path, limit=128)
    _, raw = policy._git(isolated, "write-tree", limit=128)
    tree = policy._sha(raw.decode("ascii").strip())
    _, raw = policy._git(isolated, "diff-tree", "--no-commit-id", "--raw", "--no-abbrev", "--no-renames", "-r", "-z", original_tree, tree, limit=4096)
    expected = b":000000 100644 " + b"0" * 40 + b" " + blob.encode() + b" A\0" + path.encode() + b"\0"
    if raw != expected:
        fail("PROBE_MUST_CHANGE_ONLY_FIXED_MARKDOWN")
    message = "Probe release operator push " + run_id + "\n"
    identity = {"name": "Telegram release operator probe", "email": "actions@users.noreply.github.com", "date": at}
    env = {"GIT_AUTHOR_NAME": identity["name"], "GIT_AUTHOR_EMAIL": identity["email"], "GIT_AUTHOR_DATE": at,
           "GIT_COMMITTER_NAME": identity["name"], "GIT_COMMITTER_EMAIL": identity["email"], "GIT_COMMITTER_DATE": at}
    _, raw = git_tools._git(isolated, "commit-tree", tree, "-p", source, data=message.encode(), limit=128, extra_env=env)
    commit = policy._sha(raw.decode("ascii").strip())
    return {"source_tree": original_tree, "tree": tree, "blob": blob, "path": path,
            "body": body.decode(), "message": message, "identity": identity, "commit": commit}


class API:
    def __init__(self, http=None):
        self.http = http or watch.Http()
        self.reader = trusted.GitHubBackend(ROOT, policy.load_policy(), http=self.http)
        self.last_ci = None

    def get(self, path):
        return self.http.json("PROBE_READ", "https://api.github.com/" + path, watch.gh_headers())[0]

    def write(self, path, payload, method="POST"):
        headers = {**watch.gh_headers(), "Content-Type": "application/json"}
        try:
            raw, _ = self.http.request("PROBE_WRITE", "https://api.github.com/" + path, headers,
                                       None if payload is None else json.dumps(payload).encode(), method, limit=128_000)
            return policy.load_json(raw) if raw else None
        except watch.WatchError as error:
            fail("PROBE_WRITE_REJECTED" if not error.uncertain else "PROBE_WRITE_OUTCOME_UNKNOWN", uncertain=error.uncertain)
        except policy.PolicyError:
            fail("PROBE_WRITE_RESPONSE_UNKNOWN", uncertain=True)

    def ref(self, branch):
        values = self.get(f"repos/{REPOSITORY}/git/matching-refs/heads/" + branch)
        if not isinstance(values, list) or len(values) > 10:
            fail("PROBE_REF_LOOKUP_INVALID")
        exact = [v for v in values if v.get("ref") == "refs/heads/" + branch]
        if not exact:
            return None
        if len(exact) != 1 or exact[0].get("object", {}).get("type") != "commit":
            fail("PROBE_REF_IDENTITY_INVALID")
        return policy._sha(exact[0]["object"].get("sha"))

    def admitted(self, probe, branch, source, repo):
        ci = self.reader.ci
        endpoint = f"repos/{REPOSITORY}/actions/workflows/no-stories-windows.yml/runs?head_sha={probe}&per_page=100"
        response = self.get(endpoint)
        if response.get("total_count", 0) > 100 or not isinstance(response.get("workflow_runs"), list):
            fail("PROBE_CI_HISTORY_INCOMPLETE")
        runs = [r for r in response["workflow_runs"] if r.get("head_sha") == probe and r.get("head_branch") == branch]
        if not runs:
            return None
        latest = max(runs, key=lambda r: r["id"])
        self.last_ci = {"run_id": latest.get("id") if trusted.positive(latest.get("id")) else None,
                        "run_attempt": latest.get("run_attempt") if trusted.positive(latest.get("run_attempt"), 99) else None,
                        "head_sha": probe, "branch": branch,
                        "status": latest.get("status") if latest.get("status") in ("queued", "in_progress", "completed") else "unknown",
                        "conclusion": latest.get("conclusion") if latest.get("conclusion") in (None, "success", "failure", "cancelled", "skipped", "timed_out", "neutral", "action_required") else "unknown"}
        trusted.require_run(latest, head=probe, branch=branch, path=trusted.BUILD_WORKFLOW, event="push")
        if latest["status"] != "completed":
            return None
        # Existing exact-run admission authenticates the validation-plan digest,
        # required statuses, reusable job identities, runner and scope behavior.
        try:
            checked = ci.require_validation(probe)
        except Exception:
            fail("PROBE_EXISTING_SOURCE_ADMISSION_FAILED")
        if checked["id"] != latest["id"] or checked["run_attempt"] != latest["run_attempt"]:
            fail("PROBE_CI_ADMISSION_CHANGED")
        manifest = checked["validation_plan"]
        actual = ci.verify_checkout(repo, manifest, expected_base=source)
        if actual["changed_paths"] != 1 or actual["change_scope"] != "docs" or actual["native_required"] is not False:
            fail("PROBE_CI_SOURCE_SCOPE_MISMATCH")
        return {"run_id": checked["id"], "run_attempt": checked["run_attempt"], "head_sha": probe,
                "branch": branch, "event": "push", "workflow": trusted.BUILD_WORKFLOW,
                "admission": "success", "source_plan_sha256": trusted.digest(manifest)}

    def delete_owned(self, branch, expected_sha, repo):
        if (not re.fullmatch(r"codex/candidate/operator-probe-[1-9][0-9]{0,17}", branch)
                or branch != "codex/candidate/operator-probe-" + os.environ.get("GITHUB_RUN_ID", "")):
            fail("PROBE_CLEANUP_BRANCH_INVALID")
        policy._sha(expected_sha)
        api_token, git_token = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GH_TOKEN", "")
        if not api_token or not git_token or not hmac.compare_digest(api_token, git_token):
            fail("PROBE_CLEANUP_TOKEN_CONTEXT_MISMATCH")
        try:
            git_tools._git(repo, "push", "--porcelain", "--force-with-lease=refs/heads/" + branch + ":" + expected_sha,
                           git_tools.REPOSITORY_URL, ":refs/heads/" + branch, authenticated=True, timeout=90)
        except git_tools.PreparationError:
            fail("PROBE_CLEANUP_OUTCOME_UNKNOWN", uncertain=True)


def run_probe(api, output, *, env=None, repo=ROOT, sleep=time.sleep, monotonic=time.monotonic, now=None):
    env = os.environ if env is None else env
    source = require_context(env, repo)
    run_id = env["GITHUB_RUN_ID"]
    receipt = {"schema": 1, "kind": "telegram-release-operator-probe", "repository": REPOSITORY,
               "producer": {"run_id": int(run_id), "run_attempt": 1, "workflow_sha": source},
               "source_sha": source, "branch": "codex/candidate/operator-probe-" + run_id,
               "status": "planned", "token_scope_verified": False, "ci": None,
               "cleanup": {"requested": False, "verified": False}, "promotion_allowed": False, "publication_allowed": False}
    write_receipt(output, receipt, first=True)
    def save(status, **fields):
        receipt.update(status=status, **fields)
        write_receipt(output, receipt)
    try:
        verify_token_scope(api.get("installation/repositories?per_page=100"))
        receipt["token_scope_verified"] = True
        if api.ref(RELEASE_BRANCH) != source or api.ref(receipt["branch"]) is not None:
            fail("PROBE_SOURCE_OR_OWNED_REF_CHANGED")
        at = policy._time(now or datetime.now(timezone.utc)).isoformat(timespec="seconds").replace("+00:00", "Z")
        with tempfile.TemporaryDirectory(prefix="operator-probe-git-") as temporary:
            objects = prepare_objects(repo, Path(temporary), source, run_id, at)
            receipt.update(source_tree=objects["source_tree"], probe_sha=objects["commit"], probe_tree=objects["tree"],
                           document_path=objects["path"], document_blob=objects["blob"])
            prefix = "repos/" + REPOSITORY + "/git/"
            for kind, payload, expected in (
                ("blobs", {"content": objects["body"], "encoding": "utf-8"}, objects["blob"]),
                ("trees", {"base_tree": objects["source_tree"], "tree": [{"path": objects["path"], "mode": "100644", "type": "blob", "sha": objects["blob"]}]}, objects["tree"]),
                ("commits", {"message": objects["message"], "tree": objects["tree"], "parents": [source],
                             "author": objects["identity"], "committer": objects["identity"]}, objects["commit"])):
                save("object_intent", object_kind=kind)
                result = api.write(prefix + kind, payload)
                if not isinstance(result, dict) or result.get("sha") != expected:
                    fail("PROBE_OBJECT_WRITE_IDENTITY_UNKNOWN", uncertain=True)
                save("object_confirmed")
            remote = api.get(prefix + "commits/" + objects["commit"])
            if (remote.get("sha") != objects["commit"] or remote.get("tree", {}).get("sha") != objects["tree"]
                    or [p.get("sha") for p in remote.get("parents", [])] != [source]):
                fail("PROBE_REMOTE_TREE_OR_PARENT_MISMATCH")
            if api.ref(RELEASE_BRANCH) != source or api.ref(receipt["branch"]) is not None:
                fail("PROBE_SOURCE_OR_OWNED_REF_CHANGED")
            save("ref_intent")
            try:
                api.write(prefix + "refs", {"ref": "refs/heads/" + receipt["branch"], "sha": objects["commit"]})
            except ProbeError:
                if api.ref(receipt["branch"]) != objects["commit"]:
                    raise
            if api.ref(receipt["branch"]) != objects["commit"]:
                fail("PROBE_REF_WRITE_UNCONFIRMED", uncertain=True)
            save("waiting_for_push_ci")
            deadline = monotonic() + MAX_WAIT_SECONDS
            while True:
                if api.ref(RELEASE_BRANCH) != source or api.ref(receipt["branch"]) != objects["commit"]:
                    fail("PROBE_SOURCE_OR_OWNED_REF_CHANGED")
                admitted = api.admitted(objects["commit"], receipt["branch"], source, Path(temporary))
                if getattr(api, "last_ci", None) is not None:
                    save("waiting_for_push_ci", observed_ci=api.last_ci)
                if admitted is not None:
                    save("push_ci_success", ci=admitted)
                    break
                remaining = deadline - monotonic()
                if remaining <= 0:
                    save("pending", reason="bounded_ci_wait_expired")
                    return receipt
                sleep(min(POLL_SECONDS, remaining))
            # Only this exact ref, only after successful real push admission.
            if api.ref(receipt["branch"]) != objects["commit"]:
                fail("PROBE_CLEANUP_REF_CHANGED")
            receipt["cleanup"]["requested"] = True
            save("cleanup_intent")
            try:
                api.delete_owned(receipt["branch"], objects["commit"], Path(temporary))
            except ProbeError:
                if api.ref(receipt["branch"]) is not None:
                    raise
            if api.ref(receipt["branch"]) is not None:
                fail("PROBE_CLEANUP_UNCONFIRMED", uncertain=True)
            receipt["cleanup"]["verified"] = True
            save("complete")
            return receipt
    except Exception as error:
        code = str(error) if isinstance(error, (ProbeError, policy.PolicyError, watch.WatchError, git_tools.PreparationError, trusted.ControllerError)) else "PROBE_INTERNAL_ERROR"
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,127}", code):
            code = "PROBE_REJECTED"
        if getattr(api, "last_ci", None) is not None:
            receipt["observed_ci"] = api.last_ci
        save("unknown" if getattr(error, "uncertain", False) else "failed", error=code)
        raise ProbeError(code, uncertain=getattr(error, "uncertain", False)) from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("operator-probe.json"))
    args = parser.parse_args(argv)
    try:
        receipt = run_probe(API(), args.output)
        emit_outputs(status=receipt["status"], error="")
        print(json.dumps({key: receipt[key] for key in ("status", "source_sha", "probe_sha", "branch", "ci", "cleanup")}, sort_keys=True))
        return 0 if receipt["status"] == "complete" else 2
    except Exception as error:
        code = str(error) if isinstance(error, (ProbeError, policy.PolicyError)) else "PROBE_INTERNAL_ERROR"
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,127}", code):
            code = "PROBE_REJECTED"
        print("Operator probe stopped: " + code)
        emit_outputs(status="failed", error=code)
        return 1


def emit_outputs(**values):
    destination = os.environ.get("GITHUB_OUTPUT")
    if not destination:
        return
    with open(destination, "a", encoding="utf-8") as output:
        for key, value in values.items():
            if not re.fullmatch(r"[a-z_]+", key) or not re.fullmatch(r"[A-Za-z0-9_]*", value):
                fail("PROBE_WORKFLOW_OUTPUT_INVALID")
            output.write(key + "=" + value + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
