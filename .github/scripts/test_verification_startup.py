"""Synthetic ZIP/PE and mocked process fixtures; never execute an application."""

import hashlib
import io
import json
import os
import stat
import struct
import subprocess
import tempfile
import unittest
import warnings
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import check_verification_startup as smoke


COMMIT = "1" * 40
OTHER_COMMIT = "2" * 40


def pe_image(machine=0x8664, *, tag=b"fixture"):
    data = bytearray(512)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<HH", data, 0x84, machine, 1)
    struct.pack_into("<HHH", data, 0x94, 240, 2, 0x20B)
    data[-len(tag):] = tag
    return bytes(data)


class PackageFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="verification-zip-tests-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        self.runner_temp = self.root / "runner-temp"
        self.runner_temp.mkdir()
        self.system_root = self.root / "Windows"
        self.system_root.mkdir()
        self.popener = self.enterContext(mock.patch.object(smoke.subprocess, "Popen",
            side_effect=AssertionError("Real application launch is forbidden in unit tests")))
        self.filename = f"telegram-no-stories-7.5.2-win-x64-{COMMIT[:8]}-b1010-verification-portable.zip"
        self.package = self.artifacts / self.filename
        self.payload = {name: pe_image(tag=name.encode()) for name in smoke.BINARIES}
        self.manifest = {"name": smoke.ROOT, "version": "7.5.2", "commit": COMMIT,
            "platform": "windows-x64", "configuration": "Release", "build_kind": "verification",
            "official_auto_updates": False, "fork_auto_updates": True, "fork_build": 1010,
            "signed": False, "update_signature": "Ed25519"}
        for name, field in smoke.BINARIES.items():
            self.manifest[field] = hashlib.sha256(self.payload[name]).hexdigest()

    def archive(self, *, files=None, manifest=None, extra=(), omit=(), duplicate_manifest=None):
        payload = dict(self.payload)
        payload.update(files or {})
        payload[smoke.MARKER] = b"Keep this portable marker.\n"
        payload["build-info.json"] = (duplicate_manifest if duplicate_manifest is not None else
            json.dumps(self.manifest if manifest is None else manifest).encode())
        with zipfile.ZipFile(self.package, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in payload.items():
                if name not in omit:
                    archive.writestr(smoke.ROOT + "/" + name, data)
            for name, data in extra:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    archive.writestr(name, data)
        self.write_checksum()
        return self.package

    def write_checksum(self):
        digest = hashlib.sha256(self.package.read_bytes()).hexdigest()
        (self.artifacts / "SHA256SUMS.txt").write_text(digest + "  " + self.package.name + "\n", encoding="utf-8")

    def check(self, **kwargs):
        return smoke.check_artifacts(self.artifacts, COMMIT, **kwargs)

    def capability(self):
        return smoke.LaunchCapability(self.runner_temp, self.system_root, object(), 0x208)

    def process(self, *, waits=None, poll=None):
        process = mock.Mock()
        process.poll.return_value = poll
        if waits is None:
            waits = [subprocess.TimeoutExpired("synthetic-owned-process", smoke.SURVIVAL_SECONDS), 0]
        process.wait.side_effect = waits
        self.popener.side_effect = None
        self.popener.return_value = process
        return process


class ArtifactValidationTests(PackageFixture):
    def test_complete_verification_archive_validates_without_launch(self):
        self.archive()
        report = self.check()
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["scope"], "package-validation")
        self.assertTrue(all(report["checks"].values()))
        self.assertFalse(report["launch"]["performed"])
        self.popener.assert_not_called()
        self.assertEqual(list(self.runner_temp.iterdir()), [])

    def test_wrong_archive_checksum_is_rejected(self):
        self.archive()
        (self.artifacts / "SHA256SUMS.txt").write_text("0" * 64 + "  " + self.filename + "\n")
        with self.assertRaisesRegex(smoke.VerificationError, "PACKAGE_CHECKSUM_MISMATCH"):
            self.check()

    def test_exactly_one_verification_package_is_required(self):
        self.archive()
        (self.artifacts / "other-verification-portable.zip").write_bytes(b"not a package")
        with self.assertRaisesRegex(smoke.VerificationError, "EXACT_VERIFICATION_PACKAGE"):
            self.check()

    def test_production_package_cannot_replace_verification(self):
        self.archive()
        production = self.artifacts / self.filename.replace("-verification-", "-production-")
        self.package.rename(production)
        with self.assertRaises(smoke.VerificationError):
            self.check()

    def test_checksum_file_missing_duplicate_or_unsafe_names(self):
        self.archive()
        checksum = self.artifacts / "SHA256SUMS.txt"
        for text in ("", "0" * 64 + "  ../package.zip\n", "bad\n",
                     ("0" * 64 + "  " + self.filename + "\n") * 2):
            checksum.write_text(text)
            with self.subTest(text=text[:10]), self.assertRaises(smoke.VerificationError):
                self.check()

    def test_wrong_manifest_source_kind_platform_and_flags(self):
        for field, value in (("commit", OTHER_COMMIT), ("build_kind", "production"),
            ("platform", "windows-arm64"), ("configuration", "Debug"), ("official_auto_updates", True),
            ("fork_auto_updates", False), ("signed", True), ("fork_build", True),
            ("fork_build", 0), ("version", "7.5.2-beta"), ("unexpected", "field")):
            with self.subTest(field=field, value=value):
                self.archive(manifest={**self.manifest, field: value})
                with self.assertRaises(smoke.VerificationError):
                    self.check()

    def test_duplicate_manifest_fields_rejected(self):
        text = json.dumps(self.manifest)
        text = text[:-1] + ', "commit": "' + COMMIT + '"}'
        self.archive(duplicate_manifest=text.encode())
        with self.assertRaisesRegex(smoke.VerificationError, "MANIFEST_DUPLICATE_FIELD"):
            self.check()

    def test_missing_marker_or_executable_is_rejected(self):
        for missing in (smoke.MARKER, "Telegram.exe", "Updater.exe", "modules/x64/TelegramWidgetHelper.exe"):
            with self.subTest(missing=missing):
                self.archive(omit=(missing,))
                with self.assertRaises(smoke.VerificationError):
                    self.check()

    def test_each_executable_hash_and_machine_are_checked(self):
        for name, field in smoke.BINARIES.items():
            with self.subTest(name=name):
                self.archive(files={name: pe_image(tag=b"different binary")})
                with self.assertRaisesRegex(smoke.VerificationError, "EXECUTABLE_HASH_MISMATCH"):
                    self.check()
                wrong = pe_image(machine=0xAA64)
                self.archive(files={name: wrong}, manifest={**self.manifest, field: hashlib.sha256(wrong).hexdigest()})
                with self.assertRaisesRegex(smoke.VerificationError, "EXECUTABLE_NOT_AMD64"):
                    self.check()

    def test_corrupt_pe_header_is_not_a_valid_executable(self):
        wrong = b"x" * 512
        self.archive(files={"Telegram.exe": wrong}, manifest={**self.manifest, "executable_sha256": hashlib.sha256(wrong).hexdigest()})
        with self.assertRaisesRegex(smoke.VerificationError, "EXECUTABLE_PE_INVALID"):
            self.check()

    def test_unsafe_archive_paths_are_rejected(self):
        paths = ("../outside.txt", smoke.ROOT + "/../outside.txt", "C:/outside.txt", "/absolute.txt",
            smoke.ROOT + "\\Telegram.exe", smoke.ROOT + "/modules/CON.dll", smoke.ROOT + "/bad:file",
            smoke.ROOT + "/trailing. ", smoke.ROOT + "/wild?.txt", smoke.ROOT + "/foo//bar")
        for path in paths:
            with self.subTest(path=path):
                self.archive(extra=((path, b"untrusted"),))
                with self.assertRaises(smoke.VerificationError):
                    self.check()

    def test_account_profiles_logs_and_nonmarker_portable_data_are_rejected(self):
        for path in ("tdata/key_data", "profiles/test.json", "DebugLogs/log.txt", "log_start0.txt",
            "TelegramForcePortable/settings0", "TelegramForcePortable/tdata/map0", "a.session"):
            with self.subTest(path=path):
                self.archive(extra=((smoke.ROOT + "/" + path, b"synthetic-private-data"),))
                with self.assertRaises(smoke.VerificationError):
                    self.check()

    def test_zip_symlink_and_case_duplicate_rejected(self):
        link = zipfile.ZipInfo(smoke.ROOT + "/link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.archive(extra=((link, b"../outside"),))
        with self.assertRaisesRegex(smoke.VerificationError, "ARCHIVE_NONREGULAR"):
            self.check()
        self.archive(extra=((smoke.ROOT + "/telegram.exe", b"duplicate alias"),))
        with self.assertRaisesRegex(smoke.VerificationError, "ARCHIVE_DUPLICATE_PATH"):
            self.check()

    def test_expansion_and_member_limits_are_enforced(self):
        self.archive()
        with mock.patch.object(smoke, "MAX_TOTAL_BYTES", 512), self.assertRaises(smoke.VerificationError):
            self.check()
        with mock.patch.object(smoke, "MAX_MEMBER_BYTES", 256), self.assertRaises(smoke.VerificationError):
            self.check()

    def test_artifact_reparse_point_and_manifest_size_are_rejected(self):
        self.archive()
        with mock.patch.object(smoke, "_is_reparse", return_value=True), self.assertRaises(smoke.VerificationError):
            self.check()
        with mock.patch.object(smoke, "MAX_METADATA_BYTES", 128), self.assertRaises(smoke.VerificationError):
            self.check()

    def test_expected_commit_and_filename_are_bound(self):
        self.archive()
        with self.assertRaises(smoke.VerificationError):
            smoke.check_artifacts(self.artifacts, "main")
        other = self.artifacts / "wrong-verification-portable.zip"
        self.package.rename(other)
        self.package = other
        self.write_checksum()
        with self.assertRaisesRegex(smoke.VerificationError, "PACKAGE_FILENAME_IDENTITY_MISMATCH"):
            self.check()


class LaunchSmokeTests(PackageFixture):
    def test_primary_or_unknown_context_is_refused_before_popen(self):
        self.archive()
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(smoke.VerificationError, "LAUNCH_REQUIRES_WINDOWS_GITHUB_HOSTED_CI"):
                self.check(launch=True)
        self.popener.assert_not_called()

    def test_gate_requires_hosted_windows_and_expected_repository(self):
        env = {"GITHUB_ACTIONS": "true", "RUNNER_OS": "Windows", "RUNNER_ENVIRONMENT": "github-hosted",
               "GITHUB_REPOSITORY": "mennya/tdesktop-no-stories", "GITHUB_RUN_ID": "123"}
        for field, wrong in (("GITHUB_ACTIONS", "false"), ("RUNNER_OS", "Linux"),
            ("RUNNER_ENVIRONMENT", "self-hosted"), ("GITHUB_REPOSITORY", "other/repo"), ("GITHUB_RUN_ID", "0")):
            with self.subTest(field=field), mock.patch.dict(os.environ, {**env, field: wrong}, clear=True), \
                    mock.patch.object(smoke, "_is_windows", return_value=True):
                with self.assertRaisesRegex(smoke.VerificationError, "LAUNCH_REQUIRES_WINDOWS_GITHUB_HOSTED_CI"):
                    smoke.require_ci_launch_capability(self.artifacts)
        self.popener.assert_not_called()

    def test_survival_uses_hidden_owned_handle_isolated_env_and_cleanup(self):
        self.archive()
        process = self.process()
        outside = self.runner_temp / "unrelated-owner-file.txt"
        outside.write_text("preserve")
        capability = self.capability()
        with mock.patch.object(smoke, "require_ci_launch_capability", return_value=capability), \
                mock.patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-not-a-secret", "GH_TOKEN": "synthetic-token"}):
            report = self.check(launch=True)
        args, kwargs = self.popener.call_args
        self.assertEqual(Path(args[0][0]).name, "Telegram.exe")
        self.assertEqual(args[0][1:3], ["-noupdate", "-workdir"])
        self.assertEqual(Path(args[0][3]).name, "TelegramForcePortable")
        self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
        self.assertNotIn("GH_TOKEN", kwargs["env"])
        self.assertNotIn("GITHUB_TOKEN", kwargs["env"])
        self.assertIs(kwargs["startupinfo"], capability.startupinfo)
        self.assertEqual(kwargs["creationflags"], capability.creationflags)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(process.wait.call_args_list[0], mock.call(timeout=10))
        process.terminate.assert_called_once()
        process.kill.assert_not_called()
        self.assertEqual(report["launch"]["survived_seconds"], 10)
        self.assertEqual(list(self.runner_temp.iterdir()), [outside])
        self.assertEqual(outside.read_text(), "preserve")

    def test_early_clean_or_error_exit_fails_and_cleans_task(self):
        self.archive()
        for code in (0, 7):
            with self.subTest(code=code):
                process = self.process(waits=[code], poll=code)
                with mock.patch.object(smoke, "require_ci_launch_capability", return_value=self.capability()):
                    with self.assertRaisesRegex(smoke.VerificationError, "APPLICATION_EXITED_EARLY"):
                        self.check(launch=True)
                process.terminate.assert_not_called()
                self.assertEqual(list(self.runner_temp.iterdir()), [])

    def test_owned_process_termination_timeout_escalates_only_same_handle(self):
        self.archive()
        process = self.process(waits=[subprocess.TimeoutExpired("fixture", 10),
                                     subprocess.TimeoutExpired("fixture", 5), 0])
        with mock.patch.object(smoke, "require_ci_launch_capability", return_value=self.capability()):
            self.check(launch=True)
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        self.assertEqual(list(self.runner_temp.iterdir()), [])

    def test_failed_spawn_cleans_extracted_profile_and_logs(self):
        self.archive()
        self.popener.side_effect = OSError("synthetic spawn error")
        with mock.patch.object(smoke, "require_ci_launch_capability", return_value=self.capability()):
            with self.assertRaisesRegex(smoke.VerificationError, "STARTUP_OR_EXTRACTION_FAILED"):
                self.check(launch=True)
        self.assertEqual(list(self.runner_temp.iterdir()), [])

    def test_runtime_session_like_data_and_logs_are_removed_not_retained(self):
        self.archive()
        process = self.process()
        def fake_spawn(command, **kwargs):
            workdir = Path(command[-1])
            (workdir / "tdata").mkdir()
            (workdir / "tdata" / "map0").write_text("synthetic-session-only")
            (Path(kwargs["env"]["APPDATA"]) / "log.txt").write_text("synthetic-log-only")
            return process
        self.popener.side_effect = fake_spawn
        with mock.patch.object(smoke, "require_ci_launch_capability", return_value=self.capability()):
            report = self.check(launch=True)
        self.assertTrue(report["launch"]["task_directory_removed"])
        self.assertEqual(list(self.runner_temp.iterdir()), [])

    def test_cleanup_failure_cannot_be_reported_as_success(self):
        self.archive()
        self.process()
        actual_remove = smoke._remove_owned_task
        owned = []
        def record_failed_cleanup(task, parent):
            owned.append((task, parent))
            raise smoke.VerificationError("TASK_CLEANUP_FAILED")
        try:
            with mock.patch.object(smoke, "require_ci_launch_capability", return_value=self.capability()), \
                    mock.patch.object(smoke, "_remove_owned_task", side_effect=record_failed_cleanup):
                with self.assertRaisesRegex(smoke.VerificationError, "TASK_CLEANUP_FAILED"):
                    self.check(launch=True)
        finally:
            for task, parent in owned:
                actual_remove(task, parent)

    def test_failed_owned_stop_is_not_reported_as_passed(self):
        self.archive()
        self.process(waits=[subprocess.TimeoutExpired("fixture", 10),
                            subprocess.TimeoutExpired("fixture", 5), subprocess.TimeoutExpired("fixture", 5)])
        with mock.patch.object(smoke, "require_ci_launch_capability", return_value=self.capability()):
            with self.assertRaisesRegex(smoke.VerificationError, "OWNED_PROCESS_STOP_FAILED"):
                self.check(launch=True)

    def test_cleanup_refuses_unowned_parent_or_unrelated_directory(self):
        unrelated = self.runner_temp / "do-not-remove"
        unrelated.mkdir()
        with self.assertRaisesRegex(smoke.VerificationError, "TASK_CLEANUP_TARGET_INVALID"):
            smoke._remove_owned_task(unrelated, self.runner_temp)
        self.assertTrue(unrelated.is_dir())


class EvidenceTests(PackageFixture):
    def test_cli_writes_sanitized_evidence_without_extracting(self):
        self.archive()
        with redirect_stdout(io.StringIO()):
            status = smoke.main(["--artifacts", str(self.artifacts), "--expected-commit", COMMIT])
        evidence = json.loads((self.artifacts / "verification-startup.json").read_text())
        self.assertEqual(status, 0)
        self.assertEqual(evidence["status"], "passed")
        self.assertNotIn(str(self.root), json.dumps(evidence))
        self.assertNotIn("pid", evidence)
        self.popener.assert_not_called()

    def test_failure_evidence_contains_code_without_raw_paths(self):
        self.archive(manifest={**self.manifest, "commit": OTHER_COMMIT})
        with redirect_stdout(io.StringIO()):
            status = smoke.main(["--artifacts", str(self.artifacts), "--expected-commit", COMMIT])
        evidence = json.loads((self.artifacts / "verification-startup.json").read_text())
        self.assertEqual(status, 1)
        self.assertEqual(evidence["error"], "MANIFEST_BUILD_IDENTITY_MISMATCH")
        self.assertNotIn(str(self.root), json.dumps(evidence))
        self.assertFalse(any(path.name.startswith(".verification-startup-") for path in self.artifacts.iterdir()))


if __name__ == "__main__":
    unittest.main()
