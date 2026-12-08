"""Adversarial receipt/launcher tests; these do not substitute for real Qt runs."""
import copy
import json
import os
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import check_feature_acceptance as driver

COMMIT = "a" * 40


def native(phase="seed"):
    cases = {name: True for name in driver.COMMON}
    if phase == "restart":
        cases["account_restart_persistence"] = True
    if phase == "negative-control":
        cases["forced_failure_tripwire"] = False
    return {"schema": 1, "contract": "fork-feature-acceptance-native-v1", "phase": phase,
            "source_commit": COMMIT, "build_marker": driver.MARKER,
            "status": "failed" if phase == "negative-control" else "passed",
            "cases": cases, "negative_controls": {name: True for name in driver.NATIVE_CONTROLS}}


class ReceiptTests(unittest.TestCase):
    def test_failure_diagnostic_exports_only_known_case_names(self):
        with tempfile.TemporaryDirectory() as temporary:
            evidence = Path(temporary)
            value = native()
            value["cases"]["stories_hidden"] = False
            value["cases"]["untrusted_private_field"] = "MUST_NOT_EXPORT_THIS_VALUE"
            (evidence / "fork-feature-acceptance-native.json").write_text(json.dumps(value))
            result = driver.failure_diagnostic(evidence, "seed", "EXPECTED_FAILURE")
            self.assertEqual(result["failed_cases"], ["stories_hidden"])
            self.assertNotIn("untrusted_private_field", json.dumps(result))
            self.assertNotIn("MUST_NOT_EXPORT_THIS_VALUE", json.dumps(result))

    def test_duplicate_native_json_fields_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "native.json"
            path.write_text('{"status":"failed","status":"passed"}')
            with self.assertRaisesRegex(driver.AcceptanceError, "DUPLICATE"):
                driver.read_native(path)

    def test_complete_real_phase_contracts(self):
        for phase in ("seed", "restart", "negative-control"):
            self.assertEqual(driver.validate_native(native(phase), phase, COMMIT)["phase"], phase)

    def test_every_native_case_is_mandatory_and_strict_boolean(self):
        for name in driver.COMMON:
            for value in (False, None, 1, "true", "passed"):
                receipt = native()
                receipt["cases"][name] = value
                with self.subTest(name=name, value=value), self.assertRaises(driver.AcceptanceError):
                    driver.validate_native(receipt, "seed", COMMIT)

    def test_every_native_control_is_mandatory_and_strict_boolean(self):
        for name in driver.NATIVE_CONTROLS:
            receipt = native()
            del receipt["negative_controls"][name]
            with self.subTest(name=name), self.assertRaises(driver.AcceptanceError):
                driver.validate_native(receipt, "seed", COMMIT)

    def test_restart_requires_actual_persistence_result(self):
        receipt = native("restart")
        del receipt["cases"]["account_restart_persistence"]
        with self.assertRaises(driver.AcceptanceError):
            driver.validate_native(receipt, "restart", COMMIT)

    def test_foreign_commit_phase_and_production_binary_marker_refused(self):
        for change in ({"source_commit": "b" * 40}, {"phase": "restart"},
                       {"schema": True}, {"build_marker": "Telegram"}, {"status": "skipped"}):
            with self.subTest(change=change), self.assertRaises(driver.AcceptanceError):
                driver.validate_native({**native(), **change}, "seed", COMMIT)

    def test_green_negative_control_and_wrong_failure_refused(self):
        for change in ({"status": "passed"}, {"cases": {**native("negative-control")["cases"],
                                                         "forced_failure_tripwire": True}}):
            with self.subTest(change=change), self.assertRaises(driver.AcceptanceError):
                driver.validate_native({**native("negative-control"), **change}, "negative-control", COMMIT)

    def test_completed_positive_log_and_expected_failed_control(self):
        driver.validate_log("SCENARIO_RESULT: PASS (failures: 0)\nTEST_COMPLETE\n", "seed")
        driver.validate_log("TEST_RESULT: FAIL: forced_failure_tripwire\nSCENARIO_RESULT: FAIL (failures: 1)\nTEST_COMPLETE\n", "negative-control")

    def test_partial_skipped_duplicate_and_other_failure_logs_refused(self):
        for text in ("SCENARIO_RESULT: PASS (failures: 0)\n",
                     "SCENARIO_RESULT: PASS (failures: 0)\nTEST_COMPLETE\nTEST_COMPLETE\n",
                     "TEST_RESULT: N/A: no account\nSCENARIO_RESULT: PASS (failures: 0)\nTEST_COMPLETE\n",
                     "TEST_RESULT: FAIL: assertion\nSCENARIO_RESULT: FAIL (failures: 1)\nTEST_COMPLETE\n"):
            with self.subTest(text=text), self.assertRaises(driver.AcceptanceError):
                driver.validate_log(text, "seed")
        with self.assertRaises(driver.AcceptanceError):
            driver.validate_log("TEST_RESULT: FAIL: unrelated\nSCENARIO_RESULT: FAIL (failures: 1)\nTEST_COMPLETE\n", "negative-control")

    def test_aggregate_requires_all_actual_phases(self):
        receipts = {phase: native(phase) for phase in ("seed", "restart", "negative-control")}
        producer = {"run_id": 1, "run_attempt": 2, "workflow_sha": COMMIT}
        result = driver.aggregate(COMMIT, "b" * 64, producer, receipts)
        self.assertEqual(result["source_commit"], COMMIT)
        self.assertEqual(result["producer"], producer)
        self.assertEqual(result["cases"], {name: "passed" for name in driver.AGGREGATE})
        self.assertEqual(result["negative_controls"], {name: "detected" for name in driver.CONTROLS | {"forced_failure_tripwire"}})
        del receipts["restart"]
        with self.assertRaises(driver.AcceptanceError):
            driver.aggregate(COMMIT, "b" * 64, producer, receipts)


class ContainmentTests(unittest.TestCase):
    def executable(self, root, *, marker=True, machine=0x8664):
        data = bytearray(256)
        data[:2] = b"MZ"
        struct.pack_into("<I", data, 60, 128)
        data[128:132] = b"PE\0\0"
        struct.pack_into("<H", data, 132, machine)
        if marker:
            data.extend(driver.MARKER.encode("utf-16-le"))
        path = root / "Telegram.exe"
        path.write_bytes(data)
        return path

    def test_production_executable_without_test_marker_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = self.executable(root)
            self.assertEqual(driver.check_binary(path), driver.digest(path))
            path = self.executable(root, marker=False)
            with self.assertRaises(driver.AcceptanceError):
                driver.check_binary(path)

    def test_foreign_architecture_and_non_pe_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = self.executable(root, machine=0x14c)
            with self.assertRaises(driver.AcceptanceError):
                driver.check_binary(path)
            path.write_bytes(b"not a PE")
            with self.assertRaises(driver.AcceptanceError):
                driver.check_binary(path)

    def test_copy_excludes_tdata_sessions_and_unrelated_executables(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            executable = self.executable(source)
            (source / "other.exe").write_bytes(b"unrelated")
            (source / "tdata").mkdir()
            (source / "tdata/account").write_bytes(b"must not read or copy")
            (source / "support.dll").write_bytes(b"dependency")
            copied = driver.copy_application(executable, root / "copy")
            self.assertEqual(driver.digest(copied), driver.digest(executable))
            self.assertFalse((copied.parent / "tdata").exists())
            self.assertFalse((copied.parent / "other.exe").exists())
            self.assertTrue((copied.parent / "TelegramForcePortable/testing").is_file())

    def test_firewall_readback_mismatch_is_not_acceptance(self):
        path = Path("owned-app/Telegram.exe")
        correct = {"name": "task-owned-rule", "enabled": "True", "direction": "Outbound", "action": "Block", "program": str(path)}
        with mock.patch.object(driver, "powershell", return_value=correct):
            driver.install_fence("task-owned-rule", path)
        for change in ({"action": "Allow"}, {"enabled": "False"}, {"program": "other.exe"}):
            with mock.patch.object(driver, "powershell", return_value={**correct, **change}):
                with self.subTest(change=change), self.assertRaises(driver.AcceptanceError):
                    driver.install_fence("task-owned-rule", path)

    def test_primary_pc_refused_before_network_firewall_or_process(self):
        args = SimpleNamespace(expected_commit=COMMIT, executable=Path("Telegram.exe"), output=Path("proof.json"), launch=True)
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(driver, "install_fence") as firewall, \
                mock.patch.object(driver.socket, "getaddrinfo") as network, \
                mock.patch.object(driver.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(driver.AcceptanceError, "HOSTED_CI"):
                driver.check(args)
        firewall.assert_not_called()
        network.assert_not_called()
        launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
