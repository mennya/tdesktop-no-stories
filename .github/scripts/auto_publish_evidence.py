#!/usr/bin/env python3
"""Emit bounded release receipts from actually validated trusted CI outputs.

No model, secret, signing or executable launch. Run only the reviewed base copy
after the corresponding native commands succeeded; the collector independently
checks job/step metadata and authenticates this artifact by GitHub digest.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys

import auto_publish_policy as policy

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Telegram/build/no-stories"))
import fork_update_tools as tools


class EvidenceError(ValueError):
    pass


def fail(code):
    raise EvidenceError(code)


def producer(env, *, publication=False):
    if (env.get("GITHUB_REPOSITORY") != tools.REPOSITORY or env.get("GITHUB_ACTIONS") != "true"
            or env.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or not re.fullmatch(r"[1-9][0-9]{0,17}", env.get("GITHUB_RUN_ID", ""))
            or not re.fullmatch(r"[1-9][0-9]?", env.get("GITHUB_RUN_ATTEMPT", ""))):
        fail("TRUSTED_EVIDENCE_RUNNER_REQUIRED")
    policy._sha(env.get("GITHUB_SHA"))
    if publication and (env.get("GITHUB_REF") != "refs/heads/codex/no-stories"
                        or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"):
        fail("TRUSTED_PUBLICATION_CONTEXT_REQUIRED")
    return {"run_id": int(env["GITHUB_RUN_ID"]), "run_attempt": int(env["GITHUB_RUN_ATTEMPT"]), "workflow_sha": env["GITHUB_SHA"]}


def read_json(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 128_000:
        fail("EVIDENCE_INPUT_FILE_INVALID")
    return policy.load_json(path.read_bytes())


def validate_production(directory, commit, *, env=None, verifier):
    env = os.environ if env is None else env
    origin = producer(env)
    if env.get("GITHUB_EVENT_NAME") != "push" or env.get("GITHUB_REF") != "refs/heads/codex/no-stories" or commit != origin["workflow_sha"]:
        fail("PRODUCTION_PUSH_REQUIRED")
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir() or len(list(directory.iterdir())) > 64:
        fail("PRODUCTION_ARTIFACT_DIRECTORY_INVALID")
    tools.verify_artifact_checksums(directory)
    first = tools.counter_from_env(env)
    manifests = []
    for counter in (first, first + 1):
        actual, info, prefix = tools.select_build(directory, commit, counter)
        if actual != counter:
            fail("EXACT_PRODUCTION_PAIR_REQUIRED")
        expected = tools.portable_hashes(directory / (prefix + "-portable.zip"), info)
        base = tools.version_base(info["version"])
        unsigned = directory / f"td-update-win-x64-{base}-fork-{counter}.unsigned"
        if unsigned.stat().st_size > tools.MAX_PAYLOAD + 512 * 1024:
            fail("PRODUCTION_PAYLOAD_TOO_LARGE")
        envelope = tools.parse_envelope(unsigned.read_bytes())
        if ((envelope["channel"], envelope["os"], envelope["arch"]) != (0, 0, 1)
                or envelope["version"] != (base << 32 | counter) or envelope["signatures"]
                or tools.payload_hashes(envelope["payload"], base) != expected):
            fail("PRODUCTION_NATIVE_PAYLOAD_MISMATCH")
        if not (directory / (prefix + "-setup.exe")).is_file():
            fail("PRODUCTION_INSTALLER_MISSING")
        manifests.append((info, prefix, unsigned))
    info, prefix, unsigned = manifests[-1]
    verifier = Path(verifier)
    if verifier.is_symlink() or not verifier.is_file() or not 256 <= verifier.stat().st_size <= 128 * 1024 * 1024:
        fail("PRODUCTION_VERIFIER_INVALID")
    with verifier.open("rb") as source:
        if source.read(2) != b"MZ":
            fail("PRODUCTION_VERIFIER_NOT_PE")
    tools.verify_artifact_checksums(directory)
    return {"schema": 1, "kind": "telegram-production-packages", "repository": tools.REPOSITORY,
            "source_commit": commit, "producer": origin, "build_kind": "production", "version": info["version"],
            "bootstrap_build": first, "successor_build": first + 1,
            "packages_artifact_name": "no-stories-windows-x64-production-" + env["GITHUB_RUN_NUMBER"],
            "checksums_sha256": tools.sha256(directory / "SHA256SUMS.txt"),
            "portable_sha256": tools.sha256(directory / (prefix + "-portable.zip")),
            "installer_sha256": tools.sha256(directory / (prefix + "-setup.exe")),
            "unsigned_payload_sha256": tools.sha256(unsigned),
            "verifier_artifact_name": "fork-update-verifier-" + env["GITHUB_RUN_NUMBER"],
            "verifier_sha256": tools.sha256(verifier), "verifier_bytes": verifier.stat().st_size}


def signed_feed(directory):
    wrapper = read_json(Path(directory) / "fork-update.json")
    policy._object(wrapper, {"data", "signature"}, "SIGNED_FEED")
    try:
        raw = base64.b64decode(wrapper["data"], validate=True)
        signature = base64.b64decode(wrapper["signature"], validate=True)
    except (ValueError, TypeError):
        fail("SIGNED_FEED_ENCODING_INVALID")
    if not 64 <= len(signature) <= 512:
        fail("SIGNED_FEED_SIGNATURE_INVALID")
    data = policy.load_json(raw)
    return data["release"]


def validate_stage(directory, compatibility, native_output, *, request_id, intent_id, source_run, source_commit,
                   baseline, env=None):
    env = os.environ if env is None else env
    origin = producer(env, publication=True)
    policy._digest(request_id)
    if not re.fullmatch(r"[0-9a-f]{32}", intent_id):
        fail("STAGE_INTENT_INVALID")
    policy._sha(source_commit)
    directory = Path(directory)
    tools.verify_artifact_checksums(directory)
    release = signed_feed(directory)
    if release.get("commit") != source_commit or release.get("product") != "telegram-no-stories" or release.get("platform") != "windows-x64":
        fail("STAGE_SOURCE_MISMATCH")
    native_output = Path(native_output)
    if native_output.is_symlink() or native_output.stat().st_size > 1024:
        fail("NATIVE_SIGNATURE_OUTPUT_INVALID")
    if native_output.read_bytes().strip() != b"Native signed-release checks: 16, failures: 0":
        fail("ACTUAL_NATIVE_SIGNATURE_CHECK_REQUIRED")
    report, anchors = read_json(compatibility), read_json(baseline)
    if (type(report.get("schema")) is not int or report["schema"] != 1 or report.get("contract") != "native-feed-envelope-extraction-v1"
            or report.get("status") != "passed" or report.get("source_commit") != source_commit
            or report.get("baseline_sha256") != tools.sha256(baseline)
            or report.get("feed_sha256") != tools.sha256(directory / "fork-update.json")
            or report.get("installed_anchor") != anchors.get("installed_anchor")
            or report.get("published_anchor") != anchors.get("published_anchor")):
        fail("ACTUAL_INSTALLED_COMPATIBILITY_REQUIRED")
    expected_origin = {"run_id": origin["run_id"], "run_attempt": origin["run_attempt"], "workflow_commit": origin["workflow_sha"]}
    if report.get("producer") != expected_origin:
        fail("COMPATIBILITY_PRODUCER_MISMATCH")
    expected = {}
    for anchor in anchors["anchors"]:
        pin = next(item for item in anchor["files"] if item["name"] == "test_fork_update.exe")
        expected[anchor["id"]] = {"anchor": anchor["id"], "source_commit": anchor["source_commit"],
                                  "verifier_sha256": pin["sha256"], "native_checks": anchor["native_checks"], "status": "passed"}
    actual = report.get("anchors")
    if not isinstance(actual, list) or len(actual) != len(expected) or {item.get("anchor"): item for item in actual} != expected:
        fail("INSTALLED_ANCHOR_CHECKS_INCOMPLETE")
    return {"schema": 1, "kind": "telegram-auto-publication-stage", "repository": tools.REPOSITORY,
            "auto_request_id": request_id, "auto_intent_id": intent_id, "source_run": int(source_run),
            "source_commit": source_commit, "producer": origin, "policy_sha256": policy.policy_digest(),
            "fork_build": release["build"], "tag": release["tag"],
            "signed_release_sha256": tools.sha256(directory / "SHA256SUMS.txt"),
            "feed_sha256": tools.sha256(directory / "fork-update.json"),
            "signature_native": {"status": "passed", "checks": 16},
            "installed_client": {"status": "passed", "report_sha256": tools.sha256(compatibility),
                                 "baseline_sha256": tools.sha256(baseline), "anchors": actual}}


def publication_result(directory, *, request_id, intent_id, source_commit, status, env=None):
    origin = producer(os.environ if env is None else env, publication=True)
    policy._digest(request_id)
    policy._sha(source_commit)
    if status not in ("published", "deferred") or not re.fullmatch(r"[0-9a-f]{32}", intent_id):
        fail("PUBLICATION_RESULT_INVALID")
    directory = Path(directory)
    tools.verify_artifact_checksums(directory)
    if signed_feed(directory).get("commit") != source_commit:
        fail("PUBLICATION_RESULT_SOURCE_MISMATCH")
    return {"schema": 1, "kind": "telegram-auto-publication-result", "repository": tools.REPOSITORY,
            "source_commit": source_commit, "auto_request_id": request_id, "auto_intent_id": intent_id,
            "producer": origin, "policy_sha256": policy.policy_digest(), "status": status,
            "mutated": status == "published", "signed_release_sha256": tools.sha256(directory / "SHA256SUMS.txt")}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    production = commands.add_parser("production")
    production.add_argument("--artifacts", required=True, type=Path)
    production.add_argument("--commit", default=os.environ.get("GITHUB_SHA"))
    production.add_argument("--verifier", required=True, type=Path)
    stage = commands.add_parser("stage")
    result = commands.add_parser("result")
    for name in ("directory", "compatibility", "native-output", "baseline"):
        stage.add_argument("--" + name, required=True, type=Path)
    for name in ("request-id", "intent-id", "source-run", "source-commit"):
        stage.add_argument("--" + name, required=True)
    result.add_argument("--directory", required=True, type=Path)
    result.add_argument("--status", choices=("deferred", "published"), required=True)
    for name in ("request-id", "intent-id", "source-commit"):
        result.add_argument("--" + name, required=True)
    for command in (production, stage, result):
        command.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "production":
            result = validate_production(args.artifacts, args.commit, verifier=args.verifier)
        elif args.command == "stage":
            result = validate_stage(args.directory, args.compatibility, args.native_output, request_id=args.request_id,
                                    intent_id=args.intent_id, source_run=args.source_run, source_commit=args.source_commit,
                                    baseline=args.baseline)
        else:
            result = publication_result(args.directory, request_id=args.request_id, intent_id=args.intent_id,
                                        source_commit=args.source_commit, status=args.status)
        args.output.write_bytes(json.dumps(result, sort_keys=True, indent=2).encode() + b"\n")
        print(json.dumps({"status": "passed", "kind": result["kind"], "source_commit": result["source_commit"]}))
        return 0
    except (EvidenceError, policy.PolicyError, tools.UpdateError, OSError, ValueError, KeyError, TypeError):
        print("Automatic release evidence stopped: VALIDATED_EVIDENCE_REQUIRED", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
