#!/usr/bin/env python3
"""Offline artifact-boundary checks; POSIX checks explicitly skip on Windows."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import prepare_artifact as seal


HEAD = "a" * 40


def probe():
    return {"schema": 1, "status": "ok", "head_sha": HEAD,
            "git_index_unchanged": True, "git_metadata_write_denied": True}


def request():
    observation = {"id": "release:v7.5.2", "tag": "v7.5.2", "fingerprint": "d" * 64,
                   "published_at": "2026-12-01T10:00:00Z", "observed_at": "2026-12-06T09:00:00Z",
                   "security": False, "complete": True, "important": True, "category": "stability",
                   "summary_ru": "Исправление существенного сбоя.", "reason_ru": "Подходит для подготовки."}
    return seal.candidate.policy.bind_request(observation, base_sha=HEAD, upstream_sha="b" * 40)


class ProbeSchemaTests(unittest.TestCase):
    def test_canonical_json_contains_only_the_fixed_fields(self):
        value = seal._probe(json.dumps(probe(), indent=4).encode(), HEAD)
        self.assertEqual(value, (json.dumps(probe(), sort_keys=True, separators=(",", ":")) + "\n").encode())

    def test_duplicate_json_keys_are_rejected(self):
        data = json.dumps(probe()).replace('"schema": 1', '"schema": 1, "schema": 1').encode()
        with self.assertRaises(seal.SealError):
            seal._probe(data, HEAD)

    def test_extra_fields_and_free_text_are_rejected(self):
        value = {**probe(), "message": "DUMMY_NOT_A_SECRET"}
        with self.assertRaisesRegex(seal.SealError, "PROBE_FORMAT_INVALID"):
            seal._probe(json.dumps(value).encode(), HEAD)

    def test_every_required_field_is_checked(self):
        for field in probe():
            value = probe()
            del value[field]
            with self.subTest(field=field), self.assertRaises(seal.SealError):
                seal._probe(json.dumps(value).encode(), HEAD)

    def test_schema_boolean_and_nonliteral_true_are_rejected(self):
        for field, value in (("schema", True), ("status", "failed"), ("head_sha", "c" * 40),
                             ("git_index_unchanged", 1), ("git_metadata_write_denied", False)):
            data = {**probe(), field: value}
            with self.subTest(field=field), self.assertRaises(seal.SealError):
                seal._probe(json.dumps(data).encode(), HEAD)

    def test_malformed_and_oversized_json_are_rejected(self):
        for data in (b"{", b"[]", b"\xff", b" " * (seal.PROBE_LIMIT + 1)):
            with self.subTest(size=len(data)), self.assertRaises(seal.SealError):
                seal._probe(data, HEAD)

    def test_expected_head_must_be_an_exact_nonzero_sha(self):
        for value in ("", "../target", "A" * 40, "0" * 40):
            with self.subTest(value=value), self.assertRaises(seal.SealError):
                seal._probe(json.dumps(probe()).encode(), value)


@unittest.skipUnless(sys.platform == "linux", "Linux O_NOFOLLOW/dirfd security contract required")
class PosixSealTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="telegram-artifact-seal-fixture-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.repo = self.workspace / "candidate"
        self.trusted = self.workspace / "trusted"
        self.runner = self.root / "runner-temp"
        self.model_tmp = self.root / "model-temp"
        for path in (self.repo, self.trusted, self.runner, self.model_tmp):
            path.mkdir(parents=True, exist_ok=True)
        self.env = {"GITHUB_WORKSPACE": str(self.workspace), "RUNNER_TEMP": str(self.runner),
                    "TMPDIR": str(self.model_tmp)}
        for variable in ("GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
            path = self.runner / variable.lower()
            path.write_bytes(b"DUMMY_FILE_COMMAND_NOT_READ")
            self.env[variable] = str(path)
        self.ctx = self.context()
        seal.preflight(self.ctx)

    def context(self, **kwargs):
        return seal.context(self.workspace, env=kwargs.pop("env", self.env),
                            tmp_roots=kwargs.pop("tmp_roots", (self.model_tmp,)),
                            trusted_root=kwargs.pop("trusted_root", self.trusted), **kwargs)

    def source(self, name=".auto-preparation-probe/probe.json", data=None):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(json.dumps(probe()).encode() if data is None else data)
        return path

    def delta(self):
        value = request()
        request_file = self.workspace / "request/request.json"
        request_file.parent.mkdir()
        request_file.write_text(json.dumps(value), encoding="utf-8")
        content = b"int personal = 2;\n\x00\xff"
        manifest = {"schema": 1, "kind": "telegram-fork-worktree-delta",
                    **{key: value[key] for key in ("request_id", "base_sha", "upstream_sha")},
                    "changes": [{"path": "Telegram/SourceFiles/fixture.cpp", "operation": "write",
                                 "mode": "100644", "oid": None, "size": len(content),
                                 "sha256": hashlib.sha256(content).hexdigest(), "entry": "files/000000"}]}
        path = self.repo / ".auto-preparation-output/delta.zip"
        seal.candidate._write_delta_archive(path, manifest, [("files/000000", content)])
        return path, request_file, value

    def test_preflight_seal_roots_are_private_outside_model_roots(self):
        for name in seal.SEAL_NAMES:
            path = self.workspace / name
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
            self.assertFalse(seal._inside(path, self.repo))
            self.assertFalse(seal._inside(path, self.model_tmp))

    def test_isolated_cli_with_real_linux_root_rules_and_dummy_files(self):
        # /tmp is intentionally model-writable: the positive production CLI
        # fixture must live elsewhere instead of weakening the CLI's roots.
        with tempfile.TemporaryDirectory(prefix="telegram-seal-cli-fixture-", dir="/var/tmp") as name:
            root = Path(name)
            workspace, runner = root / "workspace", root / "runner-temp"
            scripts = workspace / "trusted/.github/scripts"
            scripts.mkdir(parents=True)
            runner.mkdir()
            output = workspace / "candidate/.auto-preparation-probe/probe.json"
            output.parent.mkdir(parents=True)
            output.write_text(json.dumps(probe()), encoding="utf-8")
            for filename in ("prepare_artifact.py", "prepare_candidate.py", "update_prepare.py"):
                shutil.copyfile(seal.SCRIPT_DIR / filename, scripts / filename)
            env = {"PATH": "/usr/bin:/bin", "GITHUB_WORKSPACE": str(workspace),
                   "RUNNER_TEMP": str(runner), "TMPDIR": "/tmp", "GITHUB_SHA": HEAD}
            for variable in ("GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
                path = runner / variable.lower()
                path.write_bytes(b"DUMMY")
                env[variable] = str(path)
            for command in (("preflight",), ("probe", "--head-sha", HEAD)):
                result = subprocess.run([sys.executable, "-I", str(scripts / "prepare_artifact.py"),
                                         *command, "--workspace", str(workspace), "--repo", "candidate"],
                                        cwd=workspace, env=env, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertEqual(result.stdout, b"ARTIFACT_SEAL_OK\n")
            self.assertEqual((workspace / "sealed-probe/probe.json").read_bytes(),
                             seal._probe(output.read_bytes(), HEAD))

    def test_preflight_never_reuses_existing_output_roots(self):
        with self.assertRaises(FileExistsError):
            seal.preflight(self.ctx)

    def test_workspace_and_trusted_self_bindings_are_required(self):
        for kwargs in ({"env": {**self.env, "GITHUB_WORKSPACE": str(self.repo)}},
                       {"trusted_root": self.repo}, {"repo": "../candidate"}):
            with self.subTest(kwargs=list(kwargs)), self.assertRaises(seal.SealError):
                self.context(**kwargs)

    def test_production_self_binding_requires_exact_github_scripts_directory(self):
        wrong = self.trusted / "different/scripts"
        wrong.mkdir(parents=True)
        with mock.patch.object(seal, "SCRIPT_DIR", wrong), self.assertRaisesRegex(seal.SealError, "TRUSTED_SCRIPT_BINDING_INVALID"):
            seal.context(self.workspace, env=self.env, tmp_roots=(self.model_tmp,))
        correct = self.trusted / ".github/scripts"
        correct.mkdir(parents=True)
        with mock.patch.object(seal, "SCRIPT_DIR", correct):
            self.assertEqual(seal.context(self.workspace, env=self.env, tmp_roots=(self.model_tmp,)).trusted,
                             self.trusted)

    def test_effective_temp_roots_cannot_contain_protected_roots(self):
        env = {**self.env, "TMPDIR": str(self.root)}
        with self.assertRaisesRegex(seal.SealError, "PROTECTED_ROOT_MODEL_WRITABLE"):
            self.context(env=env, tmp_roots=(self.root,))

    def test_actual_cli_context_rejects_noncanonical_tmpdir(self):
        with self.assertRaisesRegex(seal.SealError, "MODEL_TEMP_ROOT_INVALID"):
            seal.context(self.workspace, env=self.env, trusted_root=self.trusted)

    def test_runner_temp_cannot_overlap_workspace(self):
        with self.assertRaises(seal.SealError):
            self.context(env={**self.env, "RUNNER_TEMP": str(self.workspace)})

    def test_file_commands_must_be_outside_model_under_runner_temp(self):
        path = self.source("dummy-command", b"DUMMY")
        for variable in ("GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
            with self.subTest(variable=variable), self.assertRaisesRegex(seal.SealError, "FILE_COMMAND_ROOT_INVALID"):
                self.context(env={**self.env, variable: str(path)})

    def test_file_command_symlinks_are_rejected_without_reading(self):
        path = Path(self.env["GITHUB_ENV"])
        path.unlink()
        path.symlink_to(self.runner / "github_path")
        with self.assertRaises(OSError):
            self.context()

    def test_successful_probe_is_canonical_and_cannot_be_overwritten(self):
        source = self.source()
        output = seal.seal_probe(self.ctx, HEAD)
        self.assertEqual(output, self.workspace / "sealed-probe/probe.json")
        self.assertEqual(output.read_bytes(), seal._probe(source.read_bytes(), HEAD))
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o400)
        self.assertEqual(output.stat().st_nlink, 1)
        with self.assertRaises(FileExistsError):
            seal.seal_probe(self.ctx, HEAD)
        self.assertFalse(list(output.parent.glob(".partial-*")))

    def test_final_input_symlink_is_rejected(self):
        path = self.source()
        dummy = self.root / "dummy-private"
        dummy.write_bytes(b"DUMMY_NOT_A_SECRET")
        path.unlink()
        path.symlink_to(dummy)
        with self.assertRaises(OSError):
            seal.seal_probe(self.ctx, HEAD)
        self.assertEqual(list((self.workspace / "sealed-probe").iterdir()), [])

    def test_parent_directory_symlink_is_rejected(self):
        dummy = self.root / "dummy-outside"
        dummy.mkdir()
        (dummy / "probe.json").write_text(json.dumps(probe()), encoding="utf-8")
        (self.repo / ".auto-preparation-probe").symlink_to(dummy, target_is_directory=True)
        with self.assertRaises(OSError):
            seal.seal_probe(self.ctx, HEAD)

    def test_existing_hardlink_is_rejected_and_dummy_source_preserved(self):
        path = self.source()
        original = path.read_bytes()
        alias = self.root / "dummy-hardlink"
        os.link(path, alias)
        with self.assertRaisesRegex(seal.SealError, "ARTIFACT_MULTIPLE_LINKS"):
            seal.seal_probe(self.ctx, HEAD)
        self.assertEqual(alias.read_bytes(), original)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list((self.workspace / "sealed-probe").iterdir()), [])

    def test_hardlink_created_during_copy_is_rejected(self):
        path = self.source()
        original_read = os.read
        linked = False
        def link_after_read(descriptor, size):
            nonlocal linked
            data = original_read(descriptor, size)
            if not linked:
                linked = True
                os.link(path, self.root / "dummy-late-hardlink")
            return data
        with mock.patch.object(seal.os, "read", side_effect=link_after_read), self.assertRaises(seal.SealError):
            seal.seal_probe(self.ctx, HEAD)
        self.assertEqual(list((self.workspace / "sealed-probe").iterdir()), [])

    def test_seal_directory_replacement_symlink_is_rejected(self):
        output = self.workspace / "sealed-probe"
        output.rmdir()
        output.symlink_to(self.model_tmp, target_is_directory=True)
        self.source()
        with self.assertRaises(OSError):
            seal.seal_probe(self.ctx, HEAD)

    def test_nonregular_fifo_is_rejected_without_blocking(self):
        path = self.repo / ".auto-preparation-probe/probe.json"
        path.parent.mkdir()
        os.mkfifo(path)
        with self.assertRaisesRegex(seal.SealError, "ARTIFACT_NOT_REGULAR"):
            seal.seal_probe(self.ctx, HEAD)

    def test_oversized_probe_is_rejected_before_publication(self):
        self.source(data=b"x" * (seal.PROBE_LIMIT + 1))
        with self.assertRaisesRegex(seal.SealError, "ARTIFACT_SIZE_INVALID"):
            seal.seal_probe(self.ctx, HEAD)
        self.assertEqual(list((self.workspace / "sealed-probe").iterdir()), [])

    def test_file_mutation_during_copy_is_rejected(self):
        path = self.source()
        original_read = os.read
        changed = False
        def mutate(descriptor, size):
            nonlocal changed
            data = original_read(descriptor, size)
            if not changed:
                changed = True
                with path.open("ab") as target:
                    target.write(b"changed")
            return data
        with mock.patch.object(seal.os, "read", side_effect=mutate), self.assertRaises(seal.SealError):
            seal.seal_probe(self.ctx, HEAD)
        self.assertEqual(list((self.workspace / "sealed-probe").iterdir()), [])

    def test_valid_delta_is_bound_and_copied_outside_candidate(self):
        source, request_file, value = self.delta()
        output = seal.seal_delta(self.ctx, request_file)
        self.assertEqual(output, self.workspace / "sealed-agent/delta.zip")
        self.assertEqual(output.read_bytes(), source.read_bytes())
        self.assertEqual(output.stat().st_nlink, 1)
        self.assertEqual(len(seal.candidate._read_delta(output, value)), 1)
        source.write_bytes(b"later replacement")
        self.assertEqual(len(seal.candidate._read_delta(output, value)), 1)

    def test_delta_wrong_request_and_malformed_zip_are_rejected(self):
        source, request_file, value = self.delta()
        value["upstream_sha"] = "c" * 40
        value["request_id"] = seal.candidate.policy.request_identity(value)
        request_file.write_text(json.dumps(value), encoding="utf-8")
        with self.assertRaises(ValueError):
            seal.seal_delta(self.ctx, request_file)
        source.write_bytes(b"not a zip")
        with self.assertRaises(ValueError):
            seal.seal_delta(self.ctx, request_file)
        self.assertEqual(list((self.workspace / "sealed-agent").iterdir()), [])

    def test_delta_oversize_is_bounded_before_zip_processing(self):
        source, request_file, _ = self.delta()
        with source.open("wb") as target:
            target.truncate(seal.candidate.MAX_DELTA_BYTES + 1)
        with self.assertRaisesRegex(seal.SealError, "ARTIFACT_SIZE_INVALID"):
            seal.seal_delta(self.ctx, request_file)

    def test_request_path_and_request_parent_symlink_are_rejected(self):
        _, request_file, _ = self.delta()
        with self.assertRaisesRegex(seal.SealError, "REQUEST_PATH_INVALID"):
            seal.seal_delta(self.ctx, self.repo / "request.json")
        old = request_file.parent
        moved = self.root / "request-moved"
        old.rename(moved)
        old.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(OSError):
            seal.seal_delta(self.ctx, request_file)

    def test_validation_failure_cleans_private_staging(self):
        with self.assertRaisesRegex(seal.SealError, "DUMMY_REJECTED"):
            seal._publish(self.ctx, "sealed-agent", "delta.zip", b"dummy",
                          lambda _: (_ for _ in ()).throw(seal.SealError("DUMMY_REJECTED")))
        self.assertEqual(list((self.workspace / "sealed-agent").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
