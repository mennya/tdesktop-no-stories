"""Trusted hosted-Windows driver for real, disposable Qt fork acceptance.

No Telegram process can be launched on the primary PC. The binary must carry
the test-only marker; production configurations refuse that compile option.
Only small derived receipts are retained, never an account profile or raw log.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import uuid


ROOT = Path(__file__).resolve().parents[3]
REPOSITORY = "mennya/tdesktop-no-stories"
MARKER = "TDESKTOP_FORK_FEATURE_ACCEPTANCE_ONLY"
HEX40 = re.compile(r"[0-9a-f]{40}\Z")
COMMON = {"fixture_isolated", "network_denied", "stories_hidden", "strict_mute_menu",
          "strict_mute_attention", "strict_mute_mentions", "strict_mute_notifications", "personal_avatars",
          "avatar_late_completion", "avatar_exemptions", "profile_avatar_pixels", "strict_mute_calls", "account_isolation",
          "stories_fixture_data", "stories_dialogs_hidden", "stories_context_hidden", "stories_profile_hidden",
          "stories_userpic_ring", "stories_self_profile_hidden", "stories_normal_userpic", "stories_live_stream_route"}
CONTROLS = {"unmuted_attention", "personal_photo_pixels", "actual_stories_widget"}
NATIVE_CONTROLS = CONTROLS | {"incoming_call_rings", "stories_live_ring_positive",
                              "stories_normal_avatar_positive", "avatar_initials_oracle"}
AGGREGATE = {"stories_hidden", "strict_mute", "personal_avatars", "account_isolation", "restart_persistence"}
MAX_BINARY = 512 * 1024 * 1024
MAX_JSON = 128 * 1024


class AcceptanceError(ValueError):
    pass


def fail(code):
    raise AcceptanceError(code)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def regular(path, maximum):
    path = Path(path)
    info = path.lstat()
    if (path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400
            or not path.is_file() or not 0 < info.st_size <= maximum):
        fail("FEATURE_FILE_INVALID")
    return info.st_size


def check_binary(path):
    regular(path, MAX_BINARY)
    with path.open("rb") as stream:
        header = stream.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            fail("FEATURE_BINARY_PE_INVALID")
        offset = struct.unpack_from("<I", header, 60)[0]
        if not 64 <= offset < 1024 * 1024:
            fail("FEATURE_BINARY_PE_INVALID")
        stream.seek(offset)
        header = stream.read(6)
        if header[:4] != b"PE\0\0" or len(header) != 6 or struct.unpack_from("<H", header, 4)[0] != 0x8664:
            fail("FEATURE_BINARY_NOT_AMD64")
        stream.seek(0)
        marker, previous, found = MARKER.encode("utf-16-le"), b"", False
        while chunk := stream.read(1024 * 1024):
            data = previous + chunk
            found |= marker in data
            previous = data[-len(marker):]
        if not found:
            fail("FEATURE_BINARY_IS_NOT_TEST_ONLY")
    return digest(path)


def validate_native(value, phase, commit):
    if (not isinstance(value, dict) or type(value.get("schema")) is not int or value["schema"] != 1
            or value.get("contract") != "fork-feature-acceptance-native-v1"
            or value.get("build_marker") != MARKER or value.get("source_commit") != commit
            or value.get("phase") != phase):
        fail("FEATURE_NATIVE_IDENTITY_MISMATCH")
    cases, controls = value.get("cases"), value.get("negative_controls")
    required = COMMON | ({"account_restart_persistence"} if phase == "restart" else set())
    if (not isinstance(cases, dict) or not isinstance(controls, dict)
            or any(cases.get(k) is not True for k in required)
            or any(controls.get(k) is not True for k in NATIVE_CONTROLS)):
        fail("FEATURE_NATIVE_CASE_MISSING_SKIPPED_OR_FAILED")
    if phase == "negative-control":
        if value.get("status") != "failed" or cases.get("forced_failure_tripwire") is not False:
            fail("FEATURE_FAILED_CONTROL_WAS_NOT_DETECTED")
    elif value.get("status") != "passed" or "forced_failure_tripwire" in cases:
        fail("FEATURE_NATIVE_DID_NOT_PASS")
    return value


def validate_log(text, phase):
    lines = text.splitlines()
    if lines.count("TEST_COMPLETE") != 1 or any("TEST_RESULT: N/A:" in line for line in lines):
        fail("FEATURE_NATIVE_INCOMPLETE_OR_SKIPPED")
    summary = [line for line in lines if line.startswith("SCENARIO_RESULT:")]
    if len(summary) != 1:
        fail("FEATURE_NATIVE_SUMMARY_MISSING")
    failures = [line for line in lines if line.startswith("TEST_RESULT: FAIL:")]
    if phase == "negative-control":
        if (len(failures) != 1 or "forced_failure_tripwire" not in failures[0]
                or not re.fullmatch(r"SCENARIO_RESULT: FAIL \(failures: 1\)", summary[0])):
            fail("FEATURE_NEGATIVE_CONTROL_FAILED_FOR_ANOTHER_REASON")
    elif failures or summary[0] != "SCENARIO_RESULT: PASS (failures: 0)":
        fail("FEATURE_NATIVE_LOG_HAS_FAILURES")


def aggregate(commit, executable_sha256, producer, receipts):
    if set(receipts) != {"seed", "restart", "negative-control"}:
        fail("FEATURE_PHASE_MISSING")
    for phase, value in receipts.items():
        validate_native(value, phase, commit)
    # Each aggregate result is derived from real required assertions above;
    # no caller-provided status or policy boolean can replace a native phase.
    return {"schema": 1, "kind": "telegram-fork-feature-acceptance", "status": "passed",
            "repository": REPOSITORY, "source_commit": commit, "producer": producer,
            "executable_sha256": executable_sha256,
            "isolated_profile": True, "network_denial_verified": True,
            "cases": {name: "passed" for name in sorted(AGGREGATE)},
            "negative_controls": {name: "detected" for name in sorted(CONTROLS | {"forced_failure_tripwire"})},
            "failed_receipt_rejected": True, "native_receipts": receipts}


def ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def powershell(script):
    result = subprocess.run(["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=45)
    if result.returncode:
        fail("FEATURE_FIREWALL_OPERATION_FAILED")
    try:
        return json.loads(result.stdout.decode("utf-8-sig"))
    except (ValueError, UnicodeError):
        fail("FEATURE_FIREWALL_RECEIPT_INVALID")


def install_fence(name, executable):
    result = powershell(
        "$ErrorActionPreference='Stop'; "
        "if ((Get-Service -Name MpsSvc).Status -ne 'Running') { throw 'Firewall service unavailable' }; "
        "if (@(Get-NetFirewallProfile | Where-Object { $_.Enabled -ne $true }).Count -ne 0) { throw 'Firewall profile disabled' }; "
        f"New-NetFirewallRule -Name {ps_quote(name)} -DisplayName {ps_quote(name)} -Direction Outbound "
        f"-Program {ps_quote(executable)} -Action Block -Enabled True -Profile Any | Out-Null; "
        f"$rule=Get-NetFirewallRule -Name {ps_quote(name)}; "
        "$program=Get-NetFirewallApplicationFilter -AssociatedNetFirewallRule $rule; "
        "[ordered]@{name=$rule.Name;enabled=[string]$rule.Enabled;direction=[string]$rule.Direction;"
        "action=[string]$rule.Action;program=[string]$program.Program} | ConvertTo-Json -Compress")
    if result != {"name": name, "enabled": "True", "direction": "Outbound", "action": "Block", "program": str(executable)}:
        fail("FEATURE_FIREWALL_READBACK_MISMATCH")


def remove_fence(name):
    result = powershell(
        "$ErrorActionPreference='Stop'; "
        f"Get-NetFirewallRule -Name {ps_quote(name)} -ErrorAction SilentlyContinue | Remove-NetFirewallRule; "
        f"$remaining=@(Get-NetFirewallRule -Name {ps_quote(name)} -ErrorAction SilentlyContinue).Count; "
        "@{remaining=$remaining} | ConvertTo-Json -Compress")
    if result.get("remaining") != 0:
        fail("FEATURE_FIREWALL_CLEANUP_UNCONFIRMED")


def network_control(address):
    try:
        with socket.create_connection((address, 443), timeout=10):
            return
    except OSError:
        fail("FEATURE_PARENT_NETWORK_CONTROL_UNAVAILABLE")


def copy_application(executable, destination):
    destination.mkdir(parents=True, exist_ok=False)
    files = [executable] + sorted(p for p in executable.parent.iterdir() if p.suffix.lower() in (".dll", ".rcc"))
    if len(files) > 64:
        fail("FEATURE_APPLICATION_FILE_LIMIT")
    size = 0
    for path in files:
        size += regular(path, MAX_BINARY)
        if size > 1024 * 1024 * 1024:
            fail("FEATURE_APPLICATION_SIZE_LIMIT")
        shutil.copyfile(path, destination / path.name)
    portable = destination / "TelegramForcePortable"
    portable.mkdir()
    (portable / "testing").write_text("disposable offline feature fixture\n", encoding="ascii")
    return destination / executable.name


def read_native(path):
    regular(path, MAX_JSON)
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                fail("FEATURE_NATIVE_DUPLICATE_FIELD")
            value[key] = item
        return value
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def failure_diagnostic(evidence, phase, code):
    # Export only names from this controller's fixed contract and booleans,
    # never raw logs, profile paths, account metadata or arbitrary native text.
    selected = {"phase": phase, "code": code, "native_receipt_present": False,
                "failed_cases": [], "missing_cases": sorted(COMMON), "failed_controls": []}
    try:
        value = read_native(evidence / "fork-feature-acceptance-native.json")
        if isinstance(value, dict):
            cases = value.get("cases", {})
            controls = value.get("negative_controls", {})
            if isinstance(cases, dict) and isinstance(controls, dict):
                selected.update(native_receipt_present=True,
                    failed_cases=sorted(k for k in COMMON if k in cases and cases[k] is not True),
                    missing_cases=sorted(k for k in COMMON if k not in cases),
                    failed_controls=sorted(k for k in NATIVE_CONTROLS if controls.get(k) is not True))
    except (OSError, ValueError):
        pass
    return selected


def run_phase(executable, task, phase, address, nonce, capability, startup, failure_output):
    evidence = task / ("evidence-" + phase)
    evidence.mkdir()
    environment = startup.sanitized_child_environment(task / ("profile-" + phase), capability.system_root)
    environment.update({"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
        "TDESKTOP_TEST_EVIDENCE_DIR": str(evidence),
        "TDESKTOP_FORK_ACCEPTANCE_PHASE": phase, "TDESKTOP_FORK_ACCEPTANCE_ROOT": str(task),
        "TDESKTOP_FORK_ACCEPTANCE_NONCE": nonce, "TDESKTOP_FORK_ACCEPTANCE_NETWORK_BLOCKED": "1",
        "TDESKTOP_FORK_ACCEPTANCE_PROBE_ADDRESS": address, "QT_OPENGL": "software"})
    network_control(address)
    process = subprocess.Popen([str(executable), "-testagent", "-many"], cwd=executable.parent,
        env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        startupinfo=capability.startupinfo, creationflags=capability.creationflags)
    try:
        try:
            exit_code = process.wait(timeout=120)
        except subprocess.TimeoutExpired:
            fail("FEATURE_NATIVE_PROCESS_TIMEOUT")
    finally:
        startup._stop_owned_process(process)
    try:
        if exit_code != 0:
            fail("FEATURE_NATIVE_PROCESS_FAILED")
        network_control(address)
        log = evidence / "test_log.txt"
        regular(log, 2 * 1024 * 1024)
        validate_log(log.read_text(encoding="utf-8-sig"), phase)
        result = read_native(evidence / "fork-feature-acceptance-native.json")
        validate_native(result, phase, os.environ["GITHUB_SHA"])
        return result
    except (AcceptanceError, OSError, ValueError) as error:
        code = str(error) if isinstance(error, AcceptanceError) else type(error).__name__
        diagnostic = failure_diagnostic(evidence, phase, code)
        failure_output.parent.mkdir(parents=True, exist_ok=True)
        failure_output.write_text(json.dumps(diagnostic, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"feature_failure": diagnostic}))
        raise


def check(args):
    if not HEX40.fullmatch(args.expected_commit) or args.expected_commit == "0" * 40:
        fail("FEATURE_EXPECTED_COMMIT_INVALID")
    sys.path.insert(0, str(ROOT / ".github/scripts"))
    import check_verification_startup as startup
    try:
        capability = startup.require_ci_launch_capability(Path(os.environ["GITHUB_WORKSPACE"]).resolve())
    except (KeyError, startup.VerificationError):
        fail("FEATURE_REQUIRES_WINDOWS_GITHUB_HOSTED_CI")
    if not args.launch:
        fail("FEATURE_EXPLICIT_LAUNCH_REQUIRED")
    if (os.environ.get("GITHUB_SHA") != args.expected_commit
            or not re.fullmatch(r"[1-9][0-9]*", os.environ.get("GITHUB_RUN_ATTEMPT", ""))):
        fail("FEATURE_PRODUCER_COMMIT_OR_ATTEMPT_INVALID")
    executable = args.executable.resolve(strict=True)
    if executable != ROOT / "out/Release/Telegram.exe":
        fail("FEATURE_EXECUTABLE_OUTSIDE_EXACT_BUILD_OUTPUT")
    current = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, timeout=15)
    if current.returncode or current.stdout.decode().strip() != args.expected_commit:
        fail("FEATURE_CHECKOUT_COMMIT_MISMATCH")
    source_digest = check_binary(executable)
    addresses = sorted({row[4][0] for row in socket.getaddrinfo("api.github.com", 443, socket.AF_INET, socket.SOCK_STREAM)
                        if ipaddress.ip_address(row[4][0]).is_global})
    if not addresses:
        fail("FEATURE_PUBLIC_NETWORK_CONTROL_ADDRESS_UNAVAILABLE")
    address = addresses[0]
    network_control(address)
    producer = {"run_id": int(os.environ["GITHUB_RUN_ID"]),
                "run_attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]), "workflow_sha": os.environ["GITHUB_SHA"]}
    task = Path(tempfile.mkdtemp(prefix="tdesktop-verification-fork-feature-", dir=capability.temp_root)).resolve()
    rules, receipts = [], {}
    nonce = uuid.uuid4().hex + uuid.uuid4().hex
    try:
        (task / "fork-acceptance.marker").write_text(nonce, encoding="ascii")
        app = copy_application(executable, task / "app")
        negative = copy_application(executable, task / "negative-app")
        for selected in (app, negative):
            if digest(selected) != source_digest:
                fail("FEATURE_COPIED_EXECUTABLE_DIGEST_MISMATCH")
            name = "codex-fork-feature-" + uuid.uuid4().hex
            # Register ownership BEFORE the write: cleanup reconciles even an
            # uncertain install/readback failure, without touching other rules.
            rules.append(name)
            install_fence(name, selected)
        for phase in ("seed", "restart", "negative-control"):
            selected = negative if phase == "negative-control" else app
            receipts[phase] = run_phase(selected, task, phase, address, nonce, capability, startup,
                                       args.output.parent / "fork-feature-acceptance-failure.json")
            validate_native(receipts[phase], phase, args.expected_commit)
        if digest(executable) != source_digest or digest(app) != source_digest or digest(negative) != source_digest:
            fail("FEATURE_EXECUTABLE_CHANGED_DURING_TEST")
        result = aggregate(args.expected_commit, source_digest, producer, receipts)
    finally:
        try:
            errors = []
            for name in reversed(rules):
                try:
                    remove_fence(name)
                except AcceptanceError as error:
                    errors.append(str(error))
            if errors:
                fail("FEATURE_FIREWALL_CLEANUP_FAILED")
        finally:
            # Audited cleanup checks resolved parent, owned prefix, symlinks and
            # Windows reparse points before deleting only this task directory.
            startup._remove_owned_task(task, capability.temp_root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": "passed", "source_commit": args.expected_commit, "cases": sorted(AGGREGATE)}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", type=Path, required=True)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--launch", action="store_true")
    args = parser.parse_args()
    try:
        check(args)
    except (AcceptanceError, OSError, ValueError, subprocess.SubprocessError) as error:
        print("Fork feature acceptance failed: " + (str(error) if isinstance(error, AcceptanceError) else type(error).__name__), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
