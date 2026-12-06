#!/usr/bin/env python3
"""Validate verification packages; optionally smoke-start on hosted Windows CI.

No launch is permitted on a primary PC or an unknown execution context.
Process survival is not GUI acceptance or acceptance after account login.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path


ROOT = "Telegram No Stories"
MARKER = "TelegramForcePortable/KEEP-THIS-FOLDER.txt"
BINARIES = {
    "Telegram.exe": "executable_sha256",
    "Updater.exe": "updater_sha256",
    "modules/x64/TelegramWidgetHelper.exe": "widget_helper_sha256",
}
MANIFEST_FIELDS = {
    "name", "version", "commit", "platform", "configuration", "build_kind",
    "official_auto_updates", "fork_auto_updates", "fork_build", "signed",
    "update_signature", *BINARIES.values(),
}
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_MEMBER_BYTES = 512 * 1024 * 1024
MAX_ENTRIES = 2000
MAX_METADATA_BYTES = 64 * 1024
SURVIVAL_SECONDS = 10
HEX40 = re.compile(r"[0-9a-f]{40}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
LIMITATIONS = [
    "Package validation and process survival only; no GUI or logged-in acceptance.",
    "No account login, imported sessions or message operations are performed.",
]


class VerificationError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _fail(code):
    raise VerificationError(code)


def _is_reparse(path):
    return bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def _regular_file(path, maximum):
    try:
        metadata = path.lstat()
        if path.is_symlink() or _is_reparse(path) or not stat.S_ISREG(metadata.st_mode) or metadata.st_size > maximum:
            _fail("ARTIFACT_FILE_INVALID")
        return metadata.st_size
    except OSError:
        _fail("ARTIFACT_FILE_UNAVAILABLE")


def _validate_expected_commit(commit):
    if not isinstance(commit, str) or not HEX40.fullmatch(commit) or commit == "0" * 40:
        _fail("EXPECTED_COMMIT_INVALID")


def _path_parts(path, *, directory=False):
    if not isinstance(path, str) or not path or len(path.encode("utf-8")) > 512:
        _fail("ARCHIVE_PATH_INVALID")
    if directory and path.endswith("/"):
        path = path[:-1]
    if path.startswith("/") or any(char in path for char in '\\:<>"|?*') or any(ord(char) < 32 or ord(char) == 127 for char in path):
        _fail("ARCHIVE_PATH_INVALID")
    parts = path.split("/")
    for part in parts:
        if part in ("", ".", "..") or part[-1] in (" ", "."):
            _fail("ARCHIVE_PATH_INVALID")
        if part.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"(?:COM|LPT)[1-9](?:\..*)?", part, flags=re.I):
            _fail("ARCHIVE_PATH_INVALID")
    return parts


def _checksums(path):
    _regular_file(path, MAX_METADATA_BYTES)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        _fail("CHECKSUM_FILE_INVALID")
    result = {}
    lines = text.splitlines()
    if not 1 <= len(lines) <= 256:
        _fail("CHECKSUM_FILE_INVALID")
    for line in lines:
        match = re.fullmatch(r"([0-9a-f]{64})[ \t]+\*?([A-Za-z0-9_.-]+)", line)
        if not match:
            _fail("CHECKSUM_FILE_INVALID")
        digest, filename = match.groups()
        if filename.casefold() in result:
            _fail("CHECKSUM_FILE_DUPLICATE")
        result[filename.casefold()] = digest
    return result


def _hash_stream(stream, maximum):
    digest, total = hashlib.sha256(), 0
    while chunk := stream.read(1024 * 1024):
        total += len(chunk)
        if total > maximum:
            _fail("CONTENT_SIZE_LIMIT")
        digest.update(chunk)
    return digest.hexdigest()


def _archive_members(archive):
    infos = archive.infolist()
    if not 1 <= len(infos) <= MAX_ENTRIES:
        _fail("ARCHIVE_ENTRY_LIMIT")
    files, seen, directories = {}, set(), set()
    total = 0
    for info in infos:
        if info.orig_filename != info.filename:
            _fail("ARCHIVE_PATH_INVALID")
        parts = _path_parts(info.filename, directory=info.is_dir())
        if parts[0] != ROOT or (len(parts) < 2 and not info.is_dir()):
            _fail("ARCHIVE_ROOT_INVALID")
        canonical = "/".join(parts)
        if canonical.casefold() in seen:
            _fail("ARCHIVE_DUPLICATE_PATH")
        seen.add(canonical.casefold())
        mode = stat.S_IFMT(info.external_attr >> 16)
        wanted = stat.S_IFDIR if info.is_dir() else stat.S_IFREG
        if mode not in (0, wanted) or info.flag_bits & 1:
            _fail("ARCHIVE_NONREGULAR_OR_ENCRYPTED")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            _fail("ARCHIVE_COMPRESSION_INVALID")
        relative = "/".join(parts[1:])
        lowered = [part.casefold() for part in parts[1:]]
        if any(part in {"tdata", "profile", "profiles", "logs", "debuglogs", "crashreports", "dumps", "crash_dumps", "crashdumps", ".git", ".ssh"} for part in lowered):
            _fail("ACCOUNT_OR_LOG_DATA_PRESENT")
        if lowered and (lowered[-1].endswith((".session", ".log")) or lowered[-1] in {"log.txt", "key_datas", "map0", "map1", "settings0", "settings1"}
                        or re.fullmatch(r"log_start[0-9]*\.txt", lowered[-1])):
            _fail("ACCOUNT_OR_LOG_DATA_PRESENT")
        if "telegramforceportable" in lowered:
            if not ((info.is_dir() and relative == "TelegramForcePortable") or relative == MARKER):
                _fail("PORTABLE_ACCOUNT_DATA_PRESENT")
        if info.file_size < 0 or info.file_size > MAX_MEMBER_BYTES:
            _fail("ARCHIVE_MEMBER_SIZE_LIMIT")
        total += info.file_size
        if total > MAX_TOTAL_BYTES or (info.file_size > 1024 * 1024 and info.file_size > max(1, info.compress_size) * 250):
            _fail("ARCHIVE_EXPANSION_LIMIT")
        if info.is_dir():
            directories.add(canonical.casefold())
        else:
            files[relative] = info
    file_paths = {ROOT.casefold() + "/" + path.casefold() for path in files}
    for path in file_paths | directories:
        components = path.split("/")
        if any("/".join(components[:index]) in file_paths for index in range(1, len(components))):
            _fail("ARCHIVE_FILE_DIRECTORY_CONFLICT")
    return files


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _fail("MANIFEST_DUPLICATE_FIELD")
        result[key] = value
    return result


def _read_manifest(archive, files, expected_commit):
    info = files.get("build-info.json")
    if not info or info.file_size > MAX_METADATA_BYTES:
        _fail("MANIFEST_MISSING_OR_TOO_LARGE")
    try:
        manifest = json.loads(archive.read(info).decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        _fail("MANIFEST_JSON_INVALID")
    if not isinstance(manifest, dict) or set(manifest) != MANIFEST_FIELDS:
        _fail("MANIFEST_SCHEMA_INVALID")
    expected = {"name": ROOT, "commit": expected_commit, "platform": "windows-x64",
                "configuration": "Release", "build_kind": "verification", "update_signature": "Ed25519"}
    if any(manifest.get(key) != value for key, value in expected.items()):
        _fail("MANIFEST_BUILD_IDENTITY_MISMATCH")
    if (manifest["official_auto_updates"] is not False or manifest["fork_auto_updates"] is not True
            or manifest["signed"] is not False):
        _fail("MANIFEST_UPDATE_FLAGS_INVALID")
    if type(manifest["fork_build"]) is not int or not 1 <= manifest["fork_build"] <= 0xFFFFFFFF:
        _fail("MANIFEST_COUNTER_INVALID")
    if not isinstance(manifest["version"], str) or not re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}(?:\.[0-9]{1,6})?", manifest["version"]):
        _fail("MANIFEST_VERSION_INVALID")
    for field in BINARIES.values():
        if not isinstance(manifest[field], str) or not HEX64.fullmatch(manifest[field]):
            _fail("MANIFEST_HASH_INVALID")
    return manifest


def _verify_binary(archive, info, expected_digest):
    if not info or info.file_size < 256:
        _fail("REQUIRED_EXECUTABLE_MISSING_OR_TRUNCATED")
    with archive.open(info) as member:
        if _hash_stream(member, MAX_MEMBER_BYTES) != expected_digest:
            _fail("EXECUTABLE_HASH_MISMATCH")
    with archive.open(info) as member:
        dos = member.read(64)
        if len(dos) != 64 or dos[:2] != b"MZ":
            _fail("EXECUTABLE_PE_INVALID")
        offset = struct.unpack_from("<I", dos, 0x3C)[0]
        if offset < 64 or offset > 1024 * 1024 or offset + 26 > info.file_size:
            _fail("EXECUTABLE_PE_INVALID")
        member.seek(offset)
        header = member.read(26)
        if header[:4] != b"PE\0\0" or struct.unpack_from("<H", header, 4)[0] != 0x8664:
            _fail("EXECUTABLE_NOT_AMD64")
        sections = struct.unpack_from("<H", header, 6)[0]
        optional_size = struct.unpack_from("<H", header, 20)[0]
        flags = struct.unpack_from("<H", header, 22)[0]
        if not 1 <= sections <= 96 or optional_size < 112 or offset + 24 + optional_size > info.file_size or not flags & 2 or flags & 0x2000 or struct.unpack_from("<H", header, 24)[0] != 0x20B:
            _fail("EXECUTABLE_PE_INVALID")


@dataclass(frozen=True)
class LaunchCapability:
    temp_root: Path
    system_root: Path
    startupinfo: object
    creationflags: int


def _is_windows():
    return os.name == "nt"


def require_ci_launch_capability(artifacts):
    if (not _is_windows() or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("RUNNER_OS") != "Windows"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or os.environ.get("GITHUB_REPOSITORY") != "mennya/tdesktop-no-stories"
            or not re.fullmatch(r"[1-9][0-9]*", os.environ.get("GITHUB_RUN_ID", ""))):
        _fail("LAUNCH_REQUIRES_WINDOWS_GITHUB_HOSTED_CI")
    try:
        workspace = Path(os.environ["GITHUB_WORKSPACE"]).resolve(strict=True)
        temp_root = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        system_root = Path(os.environ["SystemRoot"]).resolve(strict=True)
        if not artifacts.is_relative_to(workspace) or not temp_root.is_dir() or not system_root.is_dir():
            _fail("CI_PATH_CONTEXT_INVALID")
    except (KeyError, OSError):
        _fail("CI_PATH_CONTEXT_INVALID")
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0
    return LaunchCapability(temp_root, system_root, startupinfo,
                            subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)


def sanitized_child_environment(task, system_root):
    profile, scratch = task / "profile", task / "temp"
    for directory in (profile, scratch, profile / "AppData" / "Roaming", profile / "AppData" / "Local"):
        directory.mkdir(parents=True, exist_ok=True)
    return {"SystemRoot": str(system_root), "WINDIR": str(system_root),
            "PATH": os.pathsep.join((str(system_root / "System32"), str(system_root))),
            "USERPROFILE": str(profile), "APPDATA": str(profile / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(profile / "AppData" / "Local"), "TEMP": str(scratch), "TMP": str(scratch)}


def _remove_owned_task(task, parent):
    try:
        if (task.parent.resolve() != parent.resolve() or not task.name.startswith("tdesktop-verification-")
                or task.is_symlink() or _is_reparse(task) or task.resolve() != parent.resolve() / task.name):
            _fail("TASK_CLEANUP_TARGET_INVALID")
        shutil.rmtree(task)
    except OSError:
        _fail("TASK_CLEANUP_FAILED")


def _stop_owned_process(process):
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _fail("OWNED_PROCESS_STOP_FAILED")


def _launch_verified_archive(archive, files, capability):
    task = None
    process = None
    survived = False
    try:
        task = Path(tempfile.mkdtemp(prefix="tdesktop-verification-", dir=capability.temp_root)).resolve()
        app = task / "app"
        app.mkdir()
        for relative, info in files.items():
            target = app.joinpath(*relative.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("xb") as destination:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
        environment = sanitized_child_environment(task, capability.system_root)
        workdir = app / "TelegramForcePortable"
        process = subprocess.Popen([str(app / "Telegram.exe"), "-noupdate", "-workdir", str(workdir)],
            cwd=app, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            startupinfo=capability.startupinfo, creationflags=capability.creationflags, close_fds=True)
        try:
            process.wait(timeout=SURVIVAL_SECONDS)
        except subprocess.TimeoutExpired:
            survived = True
        if not survived:
            _fail("APPLICATION_EXITED_EARLY")
    except OSError:
        _fail("STARTUP_OR_EXTRACTION_FAILED")
    finally:
        try:
            if process is not None:
                _stop_owned_process(process)
        finally:
            if task is not None:
                _remove_owned_task(task, capability.temp_root)
    return {"requested": True, "performed": True, "survived_seconds": SURVIVAL_SECONDS,
            "owned_process_stopped": True, "task_directory_removed": True}


def check_artifacts(artifacts, expected_commit, *, launch=False):
    _validate_expected_commit(expected_commit)
    try:
        original = Path(artifacts)
        if original.is_symlink() or _is_reparse(original):
            _fail("ARTIFACT_DIRECTORY_INVALID")
        directory = original.resolve(strict=True)
        if not directory.is_dir():
            _fail("ARTIFACT_DIRECTORY_INVALID")
        entries = list(directory.iterdir())
        if len(entries) > 256:
            _fail("ARTIFACT_DIRECTORY_TOO_LARGE")
        packages = [entry for entry in entries if entry.name.endswith("-verification-portable.zip")]
        checksums = [entry for entry in entries if entry.name.casefold() == "sha256sums.txt"]
        if len(packages) != 1 or len(checksums) != 1 or checksums[0].name != "SHA256SUMS.txt":
            _fail("EXACT_VERIFICATION_PACKAGE_AND_CHECKSUM_REQUIRED")
        package = packages[0]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+-verification-portable\.zip", package.name):
            _fail("PACKAGE_FILENAME_INVALID")
        _regular_file(package, MAX_ARCHIVE_BYTES)
        checksum = _checksums(checksums[0]).get(package.name.casefold())
        if not checksum:
            _fail("PACKAGE_CHECKSUM_MISSING")
        capability = require_ci_launch_capability(directory) if launch else None
        with package.open("rb") as handle:
            if _hash_stream(handle, MAX_ARCHIVE_BYTES) != checksum:
                _fail("PACKAGE_CHECKSUM_MISMATCH")
            handle.seek(0)
            with zipfile.ZipFile(handle) as archive:
                files = _archive_members(archive)
                manifest = _read_manifest(archive, files, expected_commit)
                expected_filename = f"telegram-no-stories-{manifest['version']}-win-x64-{expected_commit[:8]}-b{manifest['fork_build']}-verification-portable.zip"
                if package.name != expected_filename:
                    _fail("PACKAGE_FILENAME_IDENTITY_MISMATCH")
                marker = files.get(MARKER)
                if not marker or not 1 <= marker.file_size <= 4096:
                    _fail("PORTABLE_MARKER_MISSING")
                archive.read(marker)
                for filename, hash_field in BINARIES.items():
                    _verify_binary(archive, files.get(filename), manifest[hash_field])
                # Check every member's CRC before any future CI launch.
                for info in files.values():
                    with archive.open(info) as source:
                        _hash_stream(source, MAX_MEMBER_BYTES)
                launch_result = (_launch_verified_archive(archive, files, capability) if launch else
                    {"requested": False, "performed": False, "survived_seconds": 0,
                     "owned_process_stopped": None, "task_directory_removed": None})
        return {"schema": 1, "status": "passed", "expected_commit": expected_commit,
                "scope": "isolated-startup-smoke" if launch else "package-validation",
                "package": {"filename": package.name, "sha256": checksum, "commit": manifest["commit"],
                            "build_kind": manifest["build_kind"], "platform": manifest["platform"],
                            "version": manifest["version"], "fork_build": manifest["fork_build"]},
                "checks": {"archive_checksum": True, "safe_paths": True, "no_account_data": True,
                           "manifest_identity": True, "executables_hashes": True,
                           "executables_amd64": True, "portable_marker": True, "archive_crc": True},
                "launch": launch_result, "limitations": LIMITATIONS}
    except VerificationError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError, EOFError, struct.error):
        _fail("ARTIFACT_VALIDATION_FAILED")


def write_evidence(artifacts, evidence):
    directory = Path(artifacts)
    if not directory.is_dir() or directory.is_symlink() or _is_reparse(directory):
        _fail("EVIDENCE_DIRECTORY_INVALID")
    directory = directory.resolve(strict=True)
    target = directory / "verification-startup.json"
    if target.exists() and (target.is_symlink() or _is_reparse(target) or not target.is_file()):
        _fail("EVIDENCE_TARGET_INVALID")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", prefix=".verification-startup-",
                                         suffix=".json", dir=directory, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(evidence, handle, sort_keys=True, indent=2)
            handle.write("\n")
        os.replace(temporary, target)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", required=True, type=Path)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--launch", action="store_true", help="Hosted Windows CI only; never use on the primary PC")
    args = parser.parse_args(argv)
    try:
        evidence = check_artifacts(args.artifacts, args.expected_commit, launch=args.launch)
    except VerificationError as error:
        evidence = {"schema": 1, "status": "failed", "error": error.code,
                    "launch_requested": args.launch, "limitations": LIMITATIONS}
    try:
        write_evidence(args.artifacts, evidence)
    except (OSError, VerificationError):
        print(json.dumps({"schema": 1, "status": "failed", "error": "EVIDENCE_WRITE_FAILED"}))
        return 1
    print(json.dumps(evidence, sort_keys=True))
    return 0 if evidence["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
