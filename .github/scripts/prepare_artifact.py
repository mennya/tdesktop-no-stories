#!/usr/bin/env python3
"""Seal bounded model output outside its writable roots before artifact upload.

Run only the trusted checkout's copy with /usr/bin/python3 -I. No candidate
source is imported or executed; the fresh finalizer must still validate again.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

# -I deliberately removes the script directory as well as PYTHONPATH. Add only
# this trusted script's own directory, never the candidate or current directory.
SCRIPT_DIR = Path(__file__).absolute().parent
sys.path.insert(0, str(SCRIPT_DIR))
import prepare_candidate as candidate

PROBE_LIMIT = 4096
PROBE_FIELDS = {"schema", "status", "head_sha", "git_index_unchanged", "git_metadata_write_denied"}
SEAL_NAMES = ("sealed-agent", "sealed-probe")


class SealError(ValueError):
    """Fixed safe error code; never include input bytes, paths, or OS errors."""


def _absolute(value):
    if not isinstance(value, str) or not value.startswith("/") or "\0" in value:
        raise SealError("ARTIFACT_PATH_INVALID")
    if value != os.path.normpath(value) or value.startswith("//"):
        raise SealError("ARTIFACT_PATH_INVALID")
    return Path(value)


def _inside(path, root):
    return path == root or root in path.parents


def _linux():
    if sys.platform != "linux" or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise SealError("LINUX_NOFOLLOW_REQUIRED")


def _directory(path):
    """Open every absolute component without following a mutable parent link."""
    _linux()
    path = _absolute(str(path))
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for component in path.parts[1:]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _regular(directory, name):
    if "/" in name or name in ("", ".", ".."):
        raise SealError("ARTIFACT_PATH_INVALID")
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                         dir_fd=directory)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise SealError("ARTIFACT_NOT_REGULAR")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _bounded(descriptor, limit):
    before = os.fstat(descriptor)
    if before.st_nlink != 1:
        raise SealError("ARTIFACT_MULTIPLE_LINKS")
    if not stat.S_ISREG(before.st_mode) or not 0 <= before.st_size <= limit:
        raise SealError("ARTIFACT_SIZE_INVALID")
    result = bytearray()
    while len(result) <= limit:
        chunk = os.read(descriptor, min(65536, limit + 1 - len(result)))
        if not chunk:
            break
        result.extend(chunk)
    after = os.fstat(descriptor)
    identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns,
                              value.st_ctime_ns, value.st_nlink)
    if (after.st_nlink != 1 or len(result) > limit or len(result) != before.st_size
            or identity(before) != identity(after)):
        raise SealError("ARTIFACT_CHANGED_OR_TOO_LARGE")
    return bytes(result)


def _read_file(path, limit):
    directory = _directory(path.parent)
    try:
        descriptor = _regular(directory, path.name)
        try:
            return _bounded(descriptor, limit)
        finally:
            os.close(descriptor)
    finally:
        os.close(directory)


@dataclass(frozen=True)
class Context:
    workspace: Path
    repo: Path
    trusted: Path
    runner_temp: Path
    tmp_roots: tuple[Path, ...]


def context(workspace, repo="candidate", *, env=None, tmp_roots=None, trusted_root=None):
    """Test-only root injection cannot be selected by the command-line caller."""
    _linux()
    env = os.environ if env is None else env
    workspace = _absolute(str(workspace))
    if env.get("GITHUB_WORKSPACE") != str(workspace) or repo != "candidate":
        raise SealError("WORKSPACE_BINDING_INVALID")
    if tmp_roots is None:
        if env.get("TMPDIR") != "/tmp":
            raise SealError("MODEL_TEMP_ROOT_INVALID")
        tmp_roots = (Path("/tmp"),)
    else:
        tmp_roots = tuple(_absolute(str(root)) for root in tmp_roots)
        if not tmp_roots or env.get("TMPDIR") != str(tmp_roots[0]):
            raise SealError("MODEL_TEMP_ROOT_INVALID")
    model = workspace / "candidate"
    trusted = workspace / "trusted"
    actual_trusted = SCRIPT_DIR.parents[1] if trusted_root is None else Path(trusted_root)
    if (actual_trusted != trusted
            or trusted_root is None and SCRIPT_DIR != trusted / ".github" / "scripts"):
        raise SealError("TRUSTED_SCRIPT_BINDING_INVALID")
    runner_temp = _absolute(env.get("RUNNER_TEMP", ""))
    protected = (workspace, trusted, runner_temp, *(workspace / name for name in SEAL_NAMES))
    for path in protected:
        if _inside(path, model) or any(_inside(path, root) for root in tmp_roots):
            raise SealError("PROTECTED_ROOT_MODEL_WRITABLE")
    if _inside(runner_temp, workspace) or _inside(workspace, runner_temp):
        raise SealError("RUNNER_TEMP_ROOT_OVERLAP")
    for path in (workspace, model, trusted, runner_temp):
        descriptor = _directory(path)
        os.close(descriptor)
    if trusted_root is None:
        descriptor = _directory(SCRIPT_DIR)
        os.close(descriptor)
    for variable in ("GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        path = _absolute(env.get(variable, ""))
        if (not _inside(path, runner_temp) or path == runner_temp or _inside(path, model)
                or any(_inside(path, root) for root in tmp_roots)):
            raise SealError("FILE_COMMAND_ROOT_INVALID")
        directory = _directory(path.parent)
        try:
            descriptor = _regular(directory, path.name)
            os.close(descriptor)  # Metadata only: never read file-command contents.
        finally:
            os.close(directory)
    return Context(workspace, model, trusted, runner_temp, tuple(tmp_roots))


def _seal_directory(ctx, name):
    descriptor = _directory(ctx.workspace / name)
    metadata = os.fstat(descriptor)
    if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
        os.close(descriptor)
        raise SealError("SEALED_DIRECTORY_PERMISSIONS_INVALID")
    return descriptor


def preflight(ctx):
    """Create the protected output directories before model execution."""
    descriptor = _directory(ctx.workspace)
    created = []
    try:
        for name in SEAL_NAMES:
            os.mkdir(name, 0o700, dir_fd=descriptor)
            created.append(name)
            child = _seal_directory(ctx, name)
            os.close(child)
    except BaseException:
        for name in reversed(created):
            os.rmdir(name, dir_fd=descriptor)
        raise
    finally:
        os.close(descriptor)


def _publish(ctx, seal_name, name, data, validator):
    directory = _seal_directory(ctx, seal_name)
    staging = ".partial-" + uuid.uuid4().hex
    created = False
    try:
        descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=directory)
        created = True
        try:
            with os.fdopen(descriptor, "wb") as destination:
                destination.write(data)
                destination.flush()
                os.fsync(destination.fileno())
            path = ctx.workspace / seal_name / staging
            validator(path)
            checked = _regular(directory, staging)
            try:
                os.fchmod(checked, 0o400)
            finally:
                os.close(checked)
            # link is create-only: never replace an earlier sealed output or link.
            os.link(staging, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            return ctx.workspace / seal_name / name
        finally:
            if created:
                os.unlink(staging, dir_fd=directory)
    finally:
        os.close(directory)


def seal_delta(ctx, request_path):
    request_path = Path(request_path)
    if not request_path.is_absolute():
        request_path = ctx.workspace / request_path
    if request_path != ctx.workspace / "request" / "request.json":
        raise SealError("REQUEST_PATH_INVALID")
    request = candidate.policy.load_json(_read_file(request_path, candidate.policy.MAX_CONTROL_BYTES))
    candidate.policy.validate_request(request)
    data = _read_file(ctx.repo / ".auto-preparation-output" / "delta.zip", candidate.MAX_DELTA_BYTES)
    return _publish(ctx, "sealed-agent", "delta.zip", data,
                    lambda path: candidate._read_delta(path, request))


def _probe(data, head_sha):
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha) or head_sha == "0" * 40:
        raise SealError("PROBE_HEAD_INVALID")
    try:
        value = candidate.policy.load_json(data, max_bytes=PROBE_LIMIT)
    except ValueError:
        raise SealError("PROBE_FORMAT_INVALID") from None
    if (not isinstance(value, dict) or set(value) != PROBE_FIELDS or type(value["schema"]) is not int
            or value["schema"] != 1 or value["status"] != "ok" or value["head_sha"] != head_sha
            or value["git_index_unchanged"] is not True or value["git_metadata_write_denied"] is not True):
        raise SealError("PROBE_FORMAT_INVALID")
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def seal_probe(ctx, head_sha):
    data = _read_file(ctx.repo / ".auto-preparation-probe" / "probe.json", PROBE_LIMIT)
    canonical = _probe(data, head_sha)
    return _publish(ctx, "sealed-probe", "probe.json", canonical, lambda _: None)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("preflight", "delta", "probe"):
        command = commands.add_parser(name)
        command.add_argument("--workspace", required=True)
        command.add_argument("--repo", required=True, choices=("candidate",))
        if name == "delta":
            command.add_argument("--request", required=True)
        if name == "probe":
            command.add_argument("--head-sha", required=True)
    args = parser.parse_args(argv)
    try:
        if not sys.flags.isolated:
            raise SealError("ISOLATED_PYTHON_REQUIRED")
        ctx = context(args.workspace, args.repo)
        if args.command == "preflight":
            preflight(ctx)
        elif args.command == "delta":
            seal_delta(ctx, args.request)
        else:
            if args.head_sha != os.environ.get("GITHUB_SHA"):
                raise SealError("PROBE_HEAD_INVALID")
            seal_probe(ctx, args.head_sha)
    except SealError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError):
        print("ARTIFACT_SEAL_REJECTED", file=sys.stderr)
        return 1
    print("ARTIFACT_SEAL_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
