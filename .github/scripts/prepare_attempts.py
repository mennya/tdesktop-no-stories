#!/usr/bin/env python3
"""Claim one preparation attempt durably before any model job may start.

This trusted controller uses the Watch state's Contents-API CAS. It never
calls a model, sends notifications, changes an installed baseline or resets a
previous claim. A failed/cancelled preparation remains claimed for that exact
request identity; any operator-approved reset is a separate operation.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import release_watch as watch
import update_prepare as policy


REPOSITORY = "mennya/tdesktop-no-stories"
STATE_FIELD = "preparation_attempts"
MAX_RECORDS = 256
ATTEMPT_FIELDS = {
    "request_id", "tag", "base_sha", "upstream_sha", "fingerprint", "claim_id",
    "run_id", "run_attempt", "claimed_at", "status",
}


class ClaimError(ValueError):
    """A fixed safe error code; raw service output is never included."""

    def __init__(self, code, *, receipt=None):
        super().__init__(code)
        self.receipt = receipt


def _run_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,17}", value):
        raise ClaimError("PREPARATION_RUN_ID_INVALID")
    return value


def _run_attempt(value):
    if type(value) is not int or not 1 <= value <= 9999:
        raise ClaimError("PREPARATION_RUN_ATTEMPT_INVALID")
    return value


def _validate_record(key, record):
    if (not isinstance(record, dict) or set(record) != ATTEMPT_FIELDS
            or record["request_id"] != key
            or policy.request_identity(record) != key
            or record["status"] != "claimed"
            or not isinstance(record["claim_id"], str)
            or not re.fullmatch(r"[0-9a-f]{32}", record["claim_id"])):
        raise ClaimError("PREPARATION_ATTEMPT_RECORD_INVALID")
    _run_id(record["run_id"])
    _run_attempt(record["run_attempt"])
    if policy.normalize_timestamp(record["claimed_at"]) != record["claimed_at"]:
        raise ClaimError("PREPARATION_ATTEMPT_TIME_INVALID")


def attempts(state):
    if not isinstance(state, dict):
        raise ClaimError("PREPARATION_STATE_INVALID")
    records = state.get(STATE_FIELD, {})
    if not isinstance(records, dict) or len(records) > MAX_RECORDS:
        raise ClaimError("PREPARATION_ATTEMPT_CAPACITY_OR_SCHEMA")
    for key, record in records.items():
        _validate_record(key, record)
    return records


def _record(request, run_id, run_attempt):
    return {
        "request_id": request["request_id"], "tag": request["tag"],
        "base_sha": request["base_sha"], "upstream_sha": request["upstream_sha"],
        "fingerprint": request["fingerprint"], "claim_id": uuid.uuid4().hex,
        "run_id": _run_id(run_id), "run_attempt": _run_attempt(run_attempt),
        "claimed_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "status": "claimed",
    }


def receipt(record, *, claimed, reason):
    return {
        "schema": 1, "request_id": record["request_id"], "claimed": claimed,
        "tag": record["tag"], "base_sha": record["base_sha"], "upstream_sha": record["upstream_sha"],
        "reason": reason, "claim_id": record["claim_id"], "status": record["status"],
        "run_id": record["run_id"], "run_attempt": record["run_attempt"],
        "run_url": "https://github.com/" + REPOSITORY + "/actions/runs/" + record["run_id"]
                   + "/attempts/" + str(record["run_attempt"]),
        "publication_allowed": False, "promotion_allowed": False,
    }


def _updated(state, record):
    records = attempts(state)
    if len(records) >= MAX_RECORDS:
        raise ClaimError("PREPARATION_ATTEMPT_CAPACITY")
    updated = copy.deepcopy(state)
    updated.setdefault(STATE_FIELD, {})[record["request_id"]] = record
    return updated


def _reconcile(store, record):
    """Read only after an uncertain write; never repeat that write."""
    try:
        state = store.load()
        previous = attempts(state).get(record["request_id"])
    except (watch.WatchError, ClaimError, policy.PolicyError, OSError):
        previous = None
    if previous is None:
        evidence = receipt(record, claimed=False, reason="claim_write_outcome_unknown")
        evidence.update(status="unknown", error="PREPARATION_CLAIM_OUTCOME_UNKNOWN")
        raise ClaimError("PREPARATION_CLAIM_OUTCOME_UNKNOWN", receipt=evidence) from None
    if previous == record:
        return receipt(previous, claimed=True, reason="claim_verified_after_uncertain_write")
    return receipt(previous, claimed=False, reason="attempt_already_claimed")


def claim(store, request, run_id, run_attempt):
    """Consume one exact request identity before a model may be invoked.

    The caller must supply a trusted producer request. Request validation here
    checks schema and identity; it does not grant source or publication trust.
    A CAS rejection is known not to have committed and may be retried once
    against freshly loaded state. Every uncertain outcome is reconciled by GET
    only, and the invocation proceeds solely when its own random nonce exists.
    """
    policy.validate_request(request)
    record = _record(request, run_id, run_attempt)
    state = store.load()
    previous = attempts(state).get(request["request_id"])
    if previous is not None:
        return receipt(previous, claimed=False, reason="attempt_already_claimed")
    for retry in range(2):
        updated = _updated(state, record)
        try:
            store.save(updated)
        except watch.WatchError as error:
            if error.uncertain:
                return _reconcile(store, record)
            if error.code == "STATE_HTTP_409" and retry == 0:
                # Preserve all concurrent Watch/other-request writes. Never
                # reuse the stale state or merge only the attempts subobject.
                state = store.load()
                previous = attempts(state).get(request["request_id"])
                if previous is not None:
                    return receipt(previous, claimed=False, reason="attempt_already_claimed")
                continue
            code = "PREPARATION_CLAIM_CONFLICT" if error.code == "STATE_HTTP_409" else "PREPARATION_CLAIM_WRITE_REJECTED"
            raise ClaimError(code) from None
        return receipt(record, claimed=True, reason="claim_saved")
    raise ClaimError("PREPARATION_CLAIM_CONFLICT")


def _outputs(value):
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    fields = {
        "claimed": str(value["claimed"]).lower(), "request_id": value["request_id"],
        "claim_id": value["claim_id"], "claim_run_id": value["run_id"],
        "claim_run_attempt": str(value["run_attempt"]), "claim_run_url": value["run_url"],
    }
    with open(path, "a", encoding="utf-8") as target:
        for key, text in fields.items():
            if any(character in text for character in "\r\n\0"):
                raise ClaimError("PREPARATION_OUTPUT_INVALID")
            target.write(key + "=" + text + "\n")


def _write_receipt(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    command = subcommands.add_parser("claim")
    command.add_argument("--request", type=Path, required=True)
    command.add_argument("--config", default=".github/release-watch-config.json")
    command.add_argument("--run-id", required=True)
    command.add_argument("--run-attempt", type=int, required=True)
    command.add_argument("--output", type=Path, help="Retain a safe claim receipt for audit")
    args = parser.parse_args(argv)
    try:
        # This route needs only the GitHub token. OpenAI and notification
        # credentials must never be supplied to the claim job.
        if watch.repository() != REPOSITORY:
            raise ClaimError("PREPARATION_REPOSITORY_INVALID")
        watch.required("GITHUB_TOKEN")
        _run_id(args.run_id)
        _run_attempt(args.run_attempt)
        if os.environ.get("GITHUB_RUN_ID", args.run_id) != args.run_id:
            raise ClaimError("PREPARATION_RUN_CONTEXT_MISMATCH")
        if os.environ.get("GITHUB_RUN_ATTEMPT", str(args.run_attempt)) != str(args.run_attempt):
            raise ClaimError("PREPARATION_RUN_CONTEXT_MISMATCH")
        with args.request.open("rb") as source:
            request = policy.load_json(source.read(policy.MAX_CONTROL_BYTES + 1))
        policy.validate_request(request)
        config = watch.load_config(args.config)
        result = claim(watch.Store(watch.Http(), config), request, args.run_id, args.run_attempt)
        if args.output:
            _write_receipt(args.output, result)
        _outputs(result)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, UnicodeError, watch.WatchError, ClaimError, policy.PolicyError) as error:
        code = str(error) if isinstance(error, (watch.WatchError, ClaimError, policy.PolicyError)) else "PREPARATION_LOCAL_IO_FAILED"
        if not re.fullmatch(r"[A-Z0-9_]+", code):
            code = "PREPARATION_CLAIM_REJECTED"
        if args.output:
            try:
                evidence = error.receipt if isinstance(error, ClaimError) and error.receipt is not None else {
                    "schema": 1, "claimed": False, "error": code,
                    "run_id": args.run_id if re.fullmatch(r"[1-9][0-9]{0,17}", args.run_id) else None,
                    "run_attempt": args.run_attempt if 1 <= args.run_attempt <= 9999 else None,
                    "publication_allowed": False, "promotion_allowed": False,
                }
                _write_receipt(args.output, evidence)
            except OSError:
                pass
        print("Preparation claim stopped: " + code, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
