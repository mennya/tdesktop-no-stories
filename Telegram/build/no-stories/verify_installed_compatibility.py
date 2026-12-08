"""Run pinned old-client verifiers against a new signed production payload.

This checks feed authentication, the update envelope and native extraction. It
does not launch Telegram, read accounts, install an update, or claim GUI coverage.
Only isolated GitHub-hosted Windows may execute the downloaded, hash-pinned tools.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile

from fork_update_tools import REPOSITORY, UpdateError, sha256, verify_artifact_checksums, version_base
import publish_update


ROOT = Path(__file__).resolve().parents[3]
MAX_ARCHIVE = 64 * 1024 * 1024
MAX_EXPANDED = 128 * 1024 * 1024
MAX_METADATA = 128 * 1024
HEX40 = re.compile(r"[0-9a-f]{40}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
ANCHOR_ID = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+-b[1-9][0-9]*\Z")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}\Z")
RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)}


def fail(message):
    raise UpdateError(message)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            fail("Duplicate JSON field in compatibility metadata.")
        result[key] = value
    return result


def read_json(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_METADATA:
        fail("Compatibility metadata file is invalid or oversized.")
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)


def positive_int(value, limit):
    return type(value) is int and 0 < value <= limit


def validate_baseline(value):
    if (not isinstance(value, dict) or type(value.get("schema")) is not int
            or value["schema"] != 1 or value.get("repository") != REPOSITORY
            or value.get("contract") != "native-feed-envelope-extraction-v1"):
        fail("Unknown installed-client compatibility baseline contract.")
    anchors = value.get("anchors")
    if not isinstance(anchors, list) or not 1 <= len(anchors) <= 32:
        fail("Compatibility anchors are absent or exceed bounds.")
    ids = set()
    for anchor in anchors:
        if not isinstance(anchor, dict):
            fail("Malformed compatibility anchor.")
        identity = anchor.get("id", "")
        if (not isinstance(identity, str) or not ANCHOR_ID.fullmatch(identity)
                or identity in ids or not HEX40.fullmatch(anchor.get("source_commit", ""))
                or not positive_int(anchor.get("source_run"), 2**63 - 1)
                or not positive_int(anchor.get("fork_build"), 2**32 - 1)
                or identity != f"v{anchor.get('version')}-b{anchor['fork_build']}"):
            fail("Compatibility anchor identity or provenance is invalid.")
        version_base(anchor.get("version", ""))
        ids.add(identity)
        artifact = anchor.get("artifact", {})
        fixture = anchor.get("fixture", {})
        files = anchor.get("files")
        if (not isinstance(artifact, dict) or not isinstance(fixture, dict)
                or not positive_int(artifact.get("id"), 2**63 - 1)
                or not re.fullmatch(r"fork-update-verifier-[1-9][0-9]*", artifact.get("name", ""))
                or not HEX64.fullmatch(artifact.get("sha256", ""))
                or not positive_int(artifact.get("bytes"), MAX_ARCHIVE)
                or not re.fullmatch(r"autopublish-compatibility-[A-Za-z0-9_.-]{1,100}", fixture.get("release_tag", ""))
                or not NAME.fullmatch(fixture.get("asset_name", ""))
                or not fixture["asset_name"].endswith(".zip")
                or not isinstance(files, list) or not 1 <= len(files) <= 64
                or not positive_int(anchor.get("native_checks"), 1000)):
            fail("Compatibility fixture pin is invalid.")
        names, expanded = set(), 0
        for item in files:
            if not isinstance(item, dict):
                fail("Malformed verifier file pin.")
            name = item.get("name", "")
            if (not isinstance(name, str) or not NAME.fullmatch(name)
                    or name.endswith(".") or name.lower() in names
                    or name.split(".")[0].upper() in RESERVED
                    or not name.lower().endswith((".exe", ".dll"))
                    or not HEX64.fullmatch(item.get("sha256", ""))
                    or not positive_int(item.get("bytes"), MAX_EXPANDED)):
                fail("Unsafe verifier file pin.")
            names.add(name.lower())
            expanded += item["bytes"]
        if "test_fork_update.exe" not in names or expanded > MAX_EXPANDED:
            fail("Pinned verifier executable is absent or expanded size exceeds bounds.")
    for name in ("installed_anchor", "published_anchor"):
        if value.get(name) not in ids:
            fail("Installed and last-published anchors must both be pinned.")
    return value


def require_latest_anchor(baseline, latest):
    anchor = next(a for a in baseline["anchors"] if a["id"] == baseline["published_anchor"])
    if (not isinstance(latest, dict) or latest.get("draft") is not False
            or latest.get("prerelease") is not False
            or latest.get("tag_name") != "fork-" + anchor["id"]
            or latest.get("target_commitish") != anchor["source_commit"]):
        fail("Public latest release differs from the trusted last-published anchor.")


def require_successor(baseline, release, commit):
    if (not HEX40.fullmatch(commit) or not isinstance(release, dict)
            or release.get("commit") != commit
            or release.get("product") != "telegram-no-stories"
            or release.get("platform") != "windows-x64"
            or not positive_int(release.get("build"), 2**32 - 1)):
        fail("New signed payload identity is invalid.")
    target = (version_base(release.get("version", "")), release["build"])
    for anchor in baseline["anchors"]:
        if target <= (version_base(anchor["version"]), anchor["fork_build"]):
            fail("New signed payload is not newer than every trusted client anchor.")


def require_source_provenance(anchor):
    run = publish_update.source_run(str(anchor["source_run"]), anchor["source_commit"])
    if anchor["artifact"]["name"] != "fork-update-verifier-" + str(run["run_number"]):
        fail("Pinned verifier artifact does not belong to its production run.")
    # Expiry does not invalidate the durable fixture: its immutable archive
    # digest was adopted while the source artifact was available.
    return run


def fixture_asset(anchor):
    fixture = anchor["fixture"]
    release = publish_update.find_release(fixture["release_tag"])
    if (not release or release.get("tag_name") != fixture["release_tag"]
            or release.get("target_commitish") != anchor["source_commit"]
            or release.get("prerelease") is not True):
        fail("Durable compatibility fixture release provenance differs.")
    assets = release.get("assets")
    if not isinstance(assets, list) or len(assets) > 64:
        fail("Durable compatibility fixture asset metadata is invalid.")
    matches = [a for a in assets if isinstance(a, dict) and a.get("name") == fixture["asset_name"]]
    if (len(matches) != 1 or not positive_int(matches[0].get("id"), 2**63 - 1)
            or matches[0].get("size") != anchor["artifact"]["bytes"]
            or matches[0].get("digest") != "sha256:" + anchor["artifact"]["sha256"]
            or matches[0].get("state") != "uploaded"):
        fail("Durable compatibility fixture asset differs from the adopted archive pin.")
    return matches[0]


def download_fixture(anchor, destination):
    asset = fixture_asset(anchor)
    request = publish_update.request(f"/repos/{REPOSITORY}/releases/assets/{asset['id']}")
    request.add_header("Accept", "application/octet-stream")
    opener = urllib.request.build_opener(publish_update.ArtifactRedirect())
    digest, size = hashlib.sha256(), 0
    try:
        with opener.open(request, timeout=45) as response, Path(destination).open("xb") as output:
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > anchor["artifact"]["bytes"]:
                    fail("Durable verifier download exceeds its adopted size.")
                digest.update(chunk)
                output.write(chunk)
    except (urllib.error.URLError, TimeoutError):
        fail("Durable verifier download failed; no signed URLs were recorded.")
    if size != anchor["artifact"]["bytes"] or digest.hexdigest() != anchor["artifact"]["sha256"]:
        fail("Downloaded durable verifier differs from its adopted archive pin.")


def unpack_fixture(anchor, archive, destination):
    archive, destination = Path(archive), Path(destination)
    if (archive.is_symlink() or archive.stat().st_size != anchor["artifact"]["bytes"]
            or sha256(archive) != anchor["artifact"]["sha256"]):
        fail("Verifier archive differs from its adopted digest or size.")
    pins = {item["name"]: item for item in anchor["files"]}
    with zipfile.ZipFile(archive) as source:
        entries = source.infolist()
        if len(entries) != len(pins) or {i.filename for i in entries} != set(pins):
            fail("Verifier archive inventory differs from the adopted files.")
        destination.mkdir(parents=True, exist_ok=False)
        for item in entries:
            pin = pins[item.filename]
            if (item.is_dir() or item.flag_bits & 1
                    or (item.external_attr >> 16) & 0o170000 == 0o120000
                    or item.file_size != pin["bytes"]):
                fail("Verifier archive contains an unsafe or differently sized entry.")
            digest = hashlib.sha256()
            with source.open(item) as stream, (destination / item.filename).open("xb") as output:
                size = 0
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > pin["bytes"]:
                        fail("Verifier file exceeds its adopted size.")
                    digest.update(chunk)
                    output.write(chunk)
            if size != pin["bytes"] or digest.hexdigest() != pin["sha256"]:
                fail("Verifier file differs from its adopted content digest.")
    return destination / "test_fork_update.exe"


def run_native(anchor, executable, directory, commit, task, capability, startup):
    # Recheck immediately before CreateProcess. No token, signing secret,
    # inherited HOME, account profile, plugin or arbitrary PATH reaches it.
    pin = next(i for i in anchor["files"] if i["name"] == "test_fork_update.exe")
    if executable.is_symlink() or sha256(executable) != pin["sha256"]:
        fail("Pinned verifier changed before execution.")
    environment = startup.sanitized_child_environment(task, capability.system_root)
    try:
        completed = subprocess.run(
            [str(executable), "--verify-release", str(directory), commit],
            cwd=executable.parent, env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120,
            startupinfo=capability.startupinfo, creationflags=capability.creationflags,
            check=False)
    except subprocess.TimeoutExpired:
        fail("Pinned old-client native verifier exceeded its time limit.")
    expected = f"Native signed-release checks: {anchor['native_checks']}, failures: 0"
    if completed.returncode != 0 or completed.stdout.strip() != expected.encode("ascii"):
        fail("Pinned old-client native feed/envelope/extraction acceptance failed.")
    return {"anchor": anchor["id"], "source_commit": anchor["source_commit"],
            "verifier_sha256": pin["sha256"], "native_checks": anchor["native_checks"], "status": "passed"}


def verify(args):
    baseline = validate_baseline(read_json(args.baseline))
    directory = args.directory.resolve(strict=True)
    # Reuse the already audited hosted-Windows path/capability and private
    # profile rules used by the package smoke test. This is a CLI verifier.
    sys.path.insert(0, str(ROOT / ".github" / "scripts"))
    import check_verification_startup as startup
    try:
        capability = startup.require_ci_launch_capability(directory)
    except startup.VerificationError as error:
        fail(error.code)
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    workflow_sha = os.environ.get("GITHUB_SHA", "")
    if not re.fullmatch(r"[1-9][0-9]*", attempt) or not HEX40.fullmatch(workflow_sha):
        fail("Exact compatibility producer attempt and workflow commit are required.")
    baseline_digest = sha256(args.baseline)
    feed_digest = sha256(directory / "fork-update.json")
    require_latest_anchor(baseline, publish_update.api(f"/repos/{REPOSITORY}/releases/latest"))
    verify_artifact_checksums(directory)
    wrapper = read_json(directory / "fork-update.json")
    if not isinstance(wrapper, dict) or not isinstance(wrapper.get("data"), str):
        fail("Signed update feed is malformed.")
    try:
        document = json.loads(base64.b64decode(wrapper["data"], validate=True), object_pairs_hook=unique_object)
    except (ValueError, TypeError):
        fail("Signed update feed data is malformed.")
    release = document.get("release") if isinstance(document, dict) else None
    require_successor(baseline, release, args.commit)
    results = []
    # The caller binds the exact receipt to its workflow run/attempt/commit;
    # no model-supplied boolean is an acceptance receipt.
    task = Path(tempfile.mkdtemp(prefix="tdesktop-verification-old-client-", dir=capability.temp_root)).resolve()
    try:
        for index, anchor in enumerate(baseline["anchors"]):
            require_source_provenance(anchor)
            archive = task / f"anchor-{index}.zip"
            download_fixture(anchor, archive)
            executable = unpack_fixture(anchor, archive, task / f"anchor-{index}")
            results.append(run_native(anchor, executable, directory, args.commit,
                                      task / f"profile-{index}", capability, startup))
    finally:
        # Validates resolved parent, owned prefix and no symlink/reparse point
        # before any recursive cleanup on Windows.
        startup._remove_owned_task(task, capability.temp_root)
    verify_artifact_checksums(directory)
    if sha256(args.baseline) != baseline_digest or sha256(directory / "fork-update.json") != feed_digest:
        fail("Compatibility baseline or signed payload changed during native acceptance.")
    result = {"schema": 1, "contract": baseline["contract"], "source_commit": args.commit,
              "installed_anchor": baseline["installed_anchor"], "published_anchor": baseline["published_anchor"],
              "baseline_sha256": baseline_digest, "feed_sha256": feed_digest,
              "producer": {"run_id": int(os.environ["GITHUB_RUN_ID"]), "run_attempt": int(attempt),
                           "workflow_commit": workflow_sha},
              "status": "passed", "anchors": results,
              "limitations": ["Native feed/envelope/extraction only; no GUI, account, installation or restart acceptance."]}
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": "passed", "old_client_anchors": len(results), "source_commit": args.commit}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=ROOT / ".github/installed-update-baseline.json")
    parser.add_argument("--directory", type=Path, default=Path("signed-release"))
    parser.add_argument("--commit", required=True)
    parser.add_argument("--output", type=Path, default=Path("installed-compatibility.json"))
    args = parser.parse_args()
    try:
        verify(args)
    except (UpdateError, OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
        print("Installed-client compatibility failed: " + (str(error) if isinstance(error, UpdateError)
                                                           else type(error).__name__), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
