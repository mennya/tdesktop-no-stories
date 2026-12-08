"""Adversarial tests for old-client provenance and executable selection.

Mocking CreateProcess here verifies controller containment, not client behavior.
Only the separate, pinned Windows native execution supplies compatibility proof.
"""
import copy
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

import verify_installed_compatibility as compatibility
from fork_update_tools import UpdateError


SOURCE = "c559c0ce9bb97c00c8318d1f702ef08914969cf5"
NEW = "a" * 40


def manifest():
    return {"schema": 1, "repository": "mennya/tdesktop-no-stories",
            "contract": "native-feed-envelope-extraction-v1",
            "installed_anchor": "v7.5.1-b40011", "published_anchor": "v7.5.1-b40011",
            "anchors": [{"id": "v7.5.1-b40011", "version": "7.5.1", "fork_build": 40011,
                         "source_commit": SOURCE, "source_run": 47673254724, "native_checks": 16,
                         "artifact": {"id": 16008322626, "name": "fork-update-verifier-40",
                                      "sha256": "a" * 64, "bytes": 100},
                         "fixture": {"release_tag": "autopublish-compatibility-v1-c559c0ce",
                                     "asset_name": "installed-751-c559-verifier.zip"},
                         "files": [{"name": "test_fork_update.exe", "sha256": "b" * 64, "bytes": 120}]}]}


def payload(**changes):
    result = {"product": "telegram-no-stories", "platform": "windows-x64", "version": "7.5.2",
              "build": 50011, "commit": NEW}
    result.update(changes)
    return result


class BaselineTests(unittest.TestCase):
    def test_initial_anchor_and_later_distinct_published_anchor(self):
        value = manifest()
        compatibility.validate_baseline(value)
        second = copy.deepcopy(value["anchors"][0])
        second.update(id="v7.5.2-b50011", version="7.5.2", fork_build=50011,
                      source_run=1234567, source_commit=NEW)
        value["anchors"].append(second)
        value["published_anchor"] = second["id"]
        compatibility.validate_baseline(value)
        self.assertEqual(value["installed_anchor"], "v7.5.1-b40011")

    def test_missing_installed_or_published_anchor_rejected(self):
        for field in ("installed_anchor", "published_anchor"):
            value = manifest()
            value[field] = "v7.5.2-b50011"
            with self.subTest(field=field), self.assertRaises(UpdateError):
                compatibility.validate_baseline(value)

    def test_bad_inventory_and_identity_rejected(self):
        for field, value in (("id", "v7.5.1-b40012"), ("source_commit", "c559"),
                             ("source_run", True), ("native_checks", 0)):
            data = manifest()
            data["anchors"][0][field] = value
            with self.subTest(field=field), self.assertRaises(UpdateError):
                compatibility.validate_baseline(data)
        for name in ("../evil.exe", "test_fork_update.exe.", "test_fork_update.ps1", "x/test_fork_update.exe", "NUL.exe"):
            data = manifest()
            data["anchors"][0]["files"][0]["name"] = name
            with self.subTest(name=name), self.assertRaises(UpdateError):
                compatibility.validate_baseline(data)

    def test_duplicate_anchor_or_file_rejected(self):
        data = manifest()
        data["anchors"].append(copy.deepcopy(data["anchors"][0]))
        with self.assertRaises(UpdateError):
            compatibility.validate_baseline(data)
        data = manifest()
        data["anchors"][0]["files"].append(copy.deepcopy(data["anchors"][0]["files"][0]))
        with self.assertRaises(UpdateError):
            compatibility.validate_baseline(data)

    def test_public_latest_must_match_trusted_published_anchor(self):
        latest = {"draft": False, "prerelease": False, "tag_name": "fork-v7.5.1-b40011",
                  "target_commitish": SOURCE}
        compatibility.require_latest_anchor(manifest(), latest)
        for change in ({"tag_name": "fork-v7.5.2-b50011"}, {"target_commitish": NEW},
                       {"draft": True}, {"prerelease": True}):
            with self.subTest(change=change), self.assertRaises(UpdateError):
                compatibility.require_latest_anchor(manifest(), {**latest, **change})

    def test_payload_must_be_newer_than_all_old_clients(self):
        compatibility.require_successor(manifest(), payload(), NEW)
        for change in ({"commit": SOURCE}, {"version": "7.5.1", "build": 40011},
                       {"version": "7.4.9", "build": 90000}, {"build": True}, {"platform": "linux"}):
            with self.subTest(change=change), self.assertRaises(UpdateError):
                compatibility.require_successor(manifest(), payload(**change), NEW)

    def test_duplicate_json_keys_rejected(self):
        with self.assertRaises(UpdateError):
            json.loads('{"schema":1,"schema":1}', object_pairs_hook=compatibility.unique_object)


class ProvenanceTests(unittest.TestCase):
    def test_production_run_and_artifact_number_bound(self):
        anchor = manifest()["anchors"][0]
        with mock.patch.object(compatibility.publish_update, "source_run", return_value={"run_number": 40}) as source:
            compatibility.require_source_provenance(anchor)
            source.assert_called_once_with("47673254724", SOURCE)
        with mock.patch.object(compatibility.publish_update, "source_run", return_value={"run_number": 41}):
            with self.assertRaises(UpdateError):
                compatibility.require_source_provenance(anchor)

    def test_durable_fixture_requires_pin_and_never_uses_client_feed(self):
        anchor = manifest()["anchors"][0]
        asset = {"id": 123, "name": anchor["fixture"]["asset_name"], "size": 100,
                 "digest": "sha256:" + "a" * 64, "state": "uploaded"}
        release = {"tag_name": anchor["fixture"]["release_tag"], "target_commitish": SOURCE,
                   "prerelease": True, "assets": [asset]}
        with mock.patch.object(compatibility.publish_update, "find_release", return_value=release):
            self.assertEqual(compatibility.fixture_asset(anchor)["id"], 123)
        for change in ({"prerelease": False}, {"target_commitish": NEW},
                       {"assets": [{**asset, "digest": "sha256:" + "b" * 64}]}, {"assets": [asset, asset]}):
            with mock.patch.object(compatibility.publish_update, "find_release", return_value={**release, **change}):
                with self.subTest(change=change), self.assertRaises(UpdateError):
                    compatibility.fixture_asset(anchor)


class FixtureTests(unittest.TestCase):
    def fixture(self, root, names=None, content=b"pinned executable"):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name in names or ["test_fork_update.exe"]:
                archive.writestr(name, content)
        data = buffer.getvalue()
        archive = root / "fixture.zip"
        archive.write_bytes(data)
        anchor = manifest()["anchors"][0]
        anchor["artifact"].update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
        anchor["files"] = [{"name": "test_fork_update.exe", "sha256": hashlib.sha256(content).hexdigest(),
                            "bytes": len(content)}]
        return anchor, archive

    def test_exact_pinned_executable_extracted(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            anchor, archive = self.fixture(root)
            path = compatibility.unpack_fixture(anchor, archive, root / "native")
            self.assertEqual(path.read_bytes(), b"pinned executable")

    def test_renamed_extra_and_traversal_files_rejected_before_execution(self):
        for names in (["evil.exe"], ["test_fork_update.exe", "extra.dll"], ["../test_fork_update.exe"]):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                anchor, archive = self.fixture(root, names)
                with self.subTest(names=names), self.assertRaises(UpdateError):
                    compatibility.unpack_fixture(anchor, archive, root / "native")
                self.assertFalse((root / "native").exists())

    def test_archive_or_inner_digest_drift_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            anchor, archive = self.fixture(root)
            anchor["files"][0]["sha256"] = "0" * 64
            with self.assertRaises(UpdateError):
                compatibility.unpack_fixture(anchor, archive, root / "bad-inner")
            archive.write_bytes(archive.read_bytes() + b"drift")
            with self.assertRaises(UpdateError):
                compatibility.unpack_fixture(anchor, archive, root / "bad-archive")

    def test_native_launch_uses_only_pinned_binary_and_clean_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            anchor, archive = self.fixture(root)
            executable = compatibility.unpack_fixture(anchor, archive, root / "native")
            capability = SimpleNamespace(system_root=root / "system", startupinfo=None, creationflags=0)
            clean = {"TEMP": str(root / "private"), "USERPROFILE": str(root / "profile")}
            startup = SimpleNamespace(sanitized_child_environment=mock.Mock(return_value=clean))
            completed = subprocess.CompletedProcess([], 0, stdout=b"Native signed-release checks: 16, failures: 0\r\n")
            with mock.patch.dict("os.environ", {"GH_TOKEN": "secret-must-not-inherit"}), \
                    mock.patch.object(compatibility.subprocess, "run", return_value=completed) as launch:
                result = compatibility.run_native(anchor, executable, root / "signed", NEW,
                                                  root / "task", capability, startup)
            args, kwargs = launch.call_args
            self.assertEqual(args[0], [str(executable), "--verify-release", str(root / "signed"), NEW])
            self.assertEqual(kwargs["env"], clean)
            self.assertNotIn("GH_TOKEN", kwargs["env"])
            self.assertEqual(kwargs["timeout"], 120)
            self.assertEqual(result["status"], "passed")
            for stdout, code in ((b"", 0), (b"Native signed-release checks: 15, failures: 0", 0),
                                 (b"Native signed-release checks: 16, failures: 0", 1)):
                with mock.patch.object(compatibility.subprocess, "run", return_value=subprocess.CompletedProcess([], code, stdout=stdout)):
                    with self.subTest(stdout=stdout, code=code), self.assertRaises(UpdateError):
                        compatibility.run_native(anchor, executable, root / "signed", NEW,
                                                 root / "task", capability, startup)


if __name__ == "__main__":
    unittest.main()
