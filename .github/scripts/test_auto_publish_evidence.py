"""Real package/envelope fixtures: receipts cannot mask malformed native bytes."""
import base64
import hashlib
import json
import lzma
from pathlib import Path
import struct
import tempfile
import unittest

import auto_publish_evidence as evidence


COMMIT = "a" * 40
ENV = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "GITHUB_REPOSITORY": evidence.tools.REPOSITORY,
       "GITHUB_RUN_ID": "100", "GITHUB_RUN_NUMBER": "50", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": COMMIT,
       "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/codex/no-stories"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def pe(counter, suffix=b""):
    raw = bytearray(256)
    raw[:2] = b"MZ"
    struct.pack_into("<I", raw, 60, 128)
    raw[128:134] = b"PE\0\0\x64\x86"
    return bytes(raw) + f"Telegram-No-Stories fork-build:{counter} windows-x64\0".encode() + suffix


def native_lzma(data):
    # A literal-only LZMA1 range encoder, deliberately without EOS, like the
    # shipping Windows SDK's LzmaCompress. Python's raw encoder always emits EOS
    # and cannot model the shipping known-size wire contract on all liblzmas.
    low, ran, cache, cache_size = 0, 0xFFFFFFFF, 0, 1
    output = bytearray()
    def shift():
        nonlocal low, cache, cache_size
        low32, high = low & 0xFFFFFFFF, low >> 32
        if low32 < 0xFF000000 or high:
            value = cache
            while True:
                output.append((value + high) & 255)
                value = 255
                cache_size -= 1
                if cache_size == 0:
                    break
            cache = low32 >> 24
        cache_size += 1
        low = (low32 & 0xFFFFFF) << 8
    def bit(probs, index, value):
        nonlocal low, ran
        bound = (ran >> 11) * probs[index]
        if value == 0:
            ran = bound
            probs[index] += (2048 - probs[index]) >> 5
        else:
            low += bound
            ran -= bound
            probs[index] -= probs[index] >> 5
        if ran < (1 << 24):
            ran <<= 8
            shift()
    matches, literals, previous = [1024] * 16, [[1024] * 768 for _ in range(8)], 0
    for position, value in enumerate(data):
        bit(matches, position & 3, 0)
        probs, context = literals[previous >> 5], 1
        for offset in range(7, -1, -1):
            current = (value >> offset) & 1
            bit(probs, context, current)
            context = (context << 1) | current
        previous = value
    for _ in range(5):
        shift()
    return bytes([93]) + struct.pack("<II", 4 * 1024 * 1024, len(data)) + output


def package(directory, counter, version="7.5.2"):
    import zipfile
    tools = evidence.tools
    base = tools.version_base(version)
    files = {"Telegram.exe": pe(counter), "Updater.exe": pe(counter, b"updater"),
             "modules/x64/TelegramWidgetHelper.exe": pe(counter, b"widget"), "LICENSE": b"Fixture license"}
    info = {"version": version, "commit": COMMIT, "platform": "windows-x64", "configuration": "Release",
            "build_kind": "production", "fork_auto_updates": True, "fork_build": counter,
            "executable_sha256": sha(files["Telegram.exe"]), "updater_sha256": sha(files["Updater.exe"]),
            "widget_helper_sha256": sha(files["modules/x64/TelegramWidgetHelper.exe"])}
    files["build-info.json"] = json.dumps(info).encode()
    prefix = f"telegram-no-stories-{version}-win-x64-{COMMIT[:8]}-b{counter}-production"
    with zipfile.ZipFile(directory / (prefix + "-portable.zip"), "w") as archive:
        for name, data in files.items():
            archive.writestr("Telegram No Stories/" + name, data)
        archive.writestr("Telegram No Stories/TelegramForcePortable/KEEP-THIS-FOLDER.txt", b"marker")
    (directory / (prefix + "-build-info.json")).write_bytes(files["build-info.json"])
    (directory / (prefix + "-setup.exe")).write_bytes(pe(counter, b"installer"))
    data = bytearray(struct.pack(">II", base, len(files)))
    for name, value in files.items():
        encoded = name.encode("utf-16-be")
        data += struct.pack(">I", len(encoded)) + encoded + struct.pack(">II", len(value), len(value)) + value
    payload = native_lzma(data)
    manifest, signature = b"fixture public manifest", b"x" * 64
    blob = b"TDUP" + struct.pack("<IBBBQQI", 2, 0, 0, 1, base << 32 | counter, 1, len(manifest))
    blob += manifest + struct.pack("<I", len(signature)) + signature + struct.pack("<II", 0, len(payload)) + payload
    (directory / f"td-update-win-x64-{base}-fork-{counter}.unsigned").write_bytes(blob)
    tools.checksum_file(directory)


class ProductionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.packages = self.root / "packages"
        self.packages.mkdir()
        package(self.packages, 50010)
        package(self.packages, 50011)
        self.verifier = self.root / "test_fork_update.exe"
        self.verifier.write_bytes(pe(50011))

    def emit(self, env=None):
        return evidence.validate_production(self.packages, COMMIT, env=ENV if env is None else env, verifier=self.verifier)

    def test_actual_portable_payload_and_pair_are_validated(self):
        result = self.emit()
        self.assertEqual(result["bootstrap_build"], 50010)
        self.assertEqual(result["successor_build"], 50011)
        self.assertEqual(result["source_commit"], COMMIT)
        self.assertEqual(result["verifier_sha256"], sha(self.verifier.read_bytes()))

    def test_missing_successor_cannot_be_substituted_by_bootstrap(self):
        for file in self.packages.glob("*-b50011-*"):
            file.unlink()
        (self.packages / "td-update-win-x64-7005002-fork-50011.unsigned").unlink()
        evidence.tools.checksum_file(self.packages)
        with self.assertRaises(evidence.tools.UpdateError):
            self.emit()

    def test_recomputed_outer_checksums_do_not_hide_malformed_unsigned_payload(self):
        file = self.packages / "td-update-win-x64-7005002-fork-50011.unsigned"
        file.write_bytes(file.read_bytes()[:-10] + b"malformed")
        evidence.tools.checksum_file(self.packages)
        with self.assertRaises((evidence.tools.UpdateError, evidence.EvidenceError)):
            self.emit()

    def test_dispatch_or_non_hosted_runner_cannot_emit_production(self):
        for field, value in (("GITHUB_EVENT_NAME", "workflow_dispatch"), ("RUNNER_ENVIRONMENT", "self-hosted"),
                             ("GITHUB_SHA", "b" * 40), ("GITHUB_RUN_ATTEMPT", "0")):
            env = dict(ENV, **{field: value})
            with self.subTest(field=field), self.assertRaises((evidence.EvidenceError, evidence.policy.PolicyError)):
                self.emit(env)


class StageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.signed = self.root / "signed"
        self.signed.mkdir()
        release = {"commit": COMMIT, "product": "telegram-no-stories", "platform": "windows-x64", "version": "7.5.2",
                   "build": 50011, "tag": "fork-v7.5.2-b50011"}
        self.write(self.signed / "fork-update.json", {"data": base64.b64encode(json.dumps({"release": release}).encode()).decode(),
                                                    "signature": base64.b64encode(b"s" * 64).decode()})
        evidence.tools.checksum_file(self.signed)
        self.baseline = self.root / "baseline.json"
        pin = {"name": "test_fork_update.exe", "sha256": "d" * 64}
        anchor = {"id": "v7.5.1-b40011", "source_commit": "c" * 40, "native_checks": 16, "files": [pin]}
        self.write(self.baseline, {"installed_anchor": anchor["id"], "published_anchor": anchor["id"], "anchors": [anchor]})
        self.compatibility = self.root / "compatibility.json"
        self.report = {"schema": 1, "contract": "native-feed-envelope-extraction-v1", "source_commit": COMMIT,
                       "status": "passed", "installed_anchor": anchor["id"], "published_anchor": anchor["id"],
                       "baseline_sha256": evidence.tools.sha256(self.baseline), "feed_sha256": evidence.tools.sha256(self.signed / "fork-update.json"),
                       "producer": {"run_id": 100, "run_attempt": 1, "workflow_commit": COMMIT},
                       "anchors": [{"anchor": anchor["id"], "source_commit": "c" * 40, "native_checks": 16,
                                    "verifier_sha256": "d" * 64, "status": "passed"}]}
        self.write(self.compatibility, self.report)
        self.native = self.root / "native.txt"
        self.native.write_bytes(b"Native signed-release checks: 16, failures: 0\n")
        self.env = dict(ENV, GITHUB_EVENT_NAME="workflow_dispatch")

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    def emit(self):
        return evidence.validate_stage(self.signed, self.compatibility, self.native, request_id="e" * 64,
                                       intent_id="f" * 32, source_run=50, source_commit=COMMIT, baseline=self.baseline, env=self.env)

    def test_stage_binds_actual_feed_baseline_native_count_and_installed_verifier(self):
        result = self.emit()
        self.assertEqual(result["signature_native"], {"status": "passed", "checks": 16})
        self.assertEqual(result["signed_release_sha256"], evidence.tools.sha256(self.signed / "SHA256SUMS.txt"))

    def test_wrong_native_count_failure_or_false_anchor_is_rejected(self):
        for native in (b"Native signed-release checks: 0, failures: 0", b"Native signed-release checks: 16, failures: 1"):
            self.native.write_bytes(native)
            with self.subTest(native=native), self.assertRaises(evidence.EvidenceError):
                self.emit()

    def test_different_feed_or_missing_previous_published_verifier_is_rejected(self):
        for field, value in (("feed_sha256", "a" * 64), ("anchors", []), ("baseline_sha256", "b" * 64)):
            report = dict(self.report, **{field: value})
            self.write(self.compatibility, report)
            with self.subTest(field=field), self.assertRaises(evidence.EvidenceError):
                self.emit()

    def test_result_distinguishes_confirmed_no_write_from_publication(self):
        for status, mutated in (("deferred", False), ("published", True)):
            result = evidence.publication_result(self.signed, request_id="e" * 64, intent_id="f" * 32,
                                                  source_commit=COMMIT, status=status, env=self.env)
            self.assertIs(result["mutated"], mutated)


if __name__ == "__main__":
    unittest.main()
