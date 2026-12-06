import base64
import hashlib
import json
import lzma
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
import zipfile

import fork_update_tools as updates


COMMIT = "a" * 40
BUILD = 20010
BASE = 7004001
HELPER = "modules/x64/TelegramWidgetHelper.exe"


def pe():
    result = bytearray(256)
    result[:2] = b"MZ"
    struct.pack_into("<I", result, 60, 128)
    result[128:134] = b"PE\0\0\x64\x86"
    return bytes(result) + f"Telegram-No-Stories fork-build:{BUILD} windows-x64\0".encode()


class Fixture:
    def __init__(self, root, version="7.4.1"):
        self.root = root
        self.base = updates.version_base(version)
        self.trust, self.inputs = root / "trust", root / "inputs"
        self.trust.mkdir()
        self.inputs.mkdir()
        self.key = updates.openssl(["genpkey", "-algorithm", "ED25519"])
        self.public = updates.openssl(["pkey", "-pubout"], self.key)
        raw = updates.openssl(["pkey", "-pubout", "-outform", "DER"], self.key)[-32:]
        self.manifest = json.dumps(dict(format=1, manifest_version=1, issued=1, expires=0,
            keys=[dict(id=updates.KEY_ID.decode(), alg="Ed25519", x=base64.urlsafe_b64encode(raw).decode().rstrip("="))],
            channels={"stable": [[updates.KEY_ID.decode()]]}, revoked=[]), separators=(",", ":")).encode()
        (self.trust / "root-public.pem").write_bytes(self.public)
        (self.trust / "manifest.min.json").write_bytes(self.manifest)
        with tempfile.TemporaryDirectory() as private:
            directory = Path(private)
            key = directory / "fixture.pem"
            key.write_bytes(self.key)
            self.manifest_signature = updates.sign_bytes(self.manifest, key, directory)
        (self.trust / "manifest.sig").write_bytes(self.manifest_signature)
        self.info = dict(name="Telegram No Stories", version=version, commit=COMMIT,
            platform="windows-x64", configuration="Release", build_kind="production",
            official_auto_updates=False, fork_auto_updates=True, fork_build=BUILD,
            signed=False, update_signature="Ed25519",
            executable_sha256=hashlib.sha256(pe()).hexdigest(),
            updater_sha256=hashlib.sha256(pe() + b"updater").hexdigest())
        self.prefix = f"telegram-no-stories-{version}-win-x64-{COMMIT[:8]}-b{BUILD}-production"
        self.filename = f"td-update-win-x64-{self.base}-fork-{BUILD}"
        self.files = {"Telegram.exe": pe(), "Updater.exe": pe() + b"updater", "LICENSE": b"License fixture"}
        self.write()

    def write(self, *, payload_extra=None, target=(0, 0, 1), info=None):
        info = self.info if info is None else info
        document = (json.dumps(info, indent=2) + "\n").encode()
        files = dict(self.files, **{"build-info.json": document})
        with zipfile.ZipFile(self.inputs / (self.prefix + "-portable.zip"), "w", zipfile.ZIP_DEFLATED) as archive:
            for name, value in files.items():
                archive.writestr("Telegram No Stories/" + name, value)
            archive.writestr("Telegram No Stories/TelegramForcePortable/KEEP-THIS-FOLDER.txt", "Marker")
        (self.inputs / (self.prefix + "-build-info.json")).write_bytes(document)
        (self.inputs / (self.prefix + "-setup.exe")).write_bytes(b"installer fixture")
        files.update(payload_extra or {})
        data = bytearray(struct.pack(">II", self.base, len(files)))
        for name, value in files.items():
            encoded = name.encode("utf-16-be")
            data += struct.pack(">I", len(encoded)) + encoded + struct.pack(">II", len(value), len(value)) + value
        filters = dict(id=lzma.FILTER_LZMA1, dict_size=4 * 1024 * 1024, lc=3, lp=0, pb=2)
        payload = bytes([93]) + struct.pack("<II", filters["dict_size"], len(data))
        payload += lzma.compress(data, format=lzma.FORMAT_RAW, filters=[filters])
        blob = b"TDUP" + struct.pack("<IBBBQQI", 2, *target, self.base << 32 | BUILD, 1, len(self.manifest))
        blob += self.manifest + struct.pack("<I", len(self.manifest_signature)) + self.manifest_signature
        blob += struct.pack("<II", 0, len(payload)) + payload
        (self.inputs / (self.filename + ".unsigned")).write_bytes(blob)
        updates.checksum_file(self.inputs)

    def sign(self):
        return updates.sign_release(self.inputs, self.root / "signed", self.trust, COMMIT, self.key, BUILD)


class CounterTests(unittest.TestCase):
    def test_own_fix_and_retry_are_monotonic(self):
        first = updates.counter_from_env({"GITHUB_RUN_NUMBER": "20", "GITHUB_RUN_ATTEMPT": "1"})
        retry = updates.counter_from_env({"GITHUB_RUN_NUMBER": "20", "GITHUB_RUN_ATTEMPT": "2"})
        fresh = updates.counter_from_env({"GITHUB_RUN_NUMBER": "21"})
        self.assertLess(first, first + 1)
        self.assertLess(first + 1, retry)
        self.assertLess(retry, fresh)

    def test_counter_bounds(self):
        for env in ({}, {"FORK_BUILD_COUNTER": "0"}, {"FORK_BUILD_COUNTER": "4294967296"},
                    {"GITHUB_RUN_NUMBER": "20", "GITHUB_RUN_ATTEMPT": "100"}):
            with self.subTest(env=env), self.assertRaises(updates.UpdateError):
                updates.counter_from_env(env)


class WindowsPayloadTests(unittest.TestCase):
    # Synthetic QDataStream compressed by the real LzmaCompress API (no EOS),
    # ip7z/7zip commit d3296e39e1f1f92c7b41c0c3848e65640428d42d, C/LzmaLib.c.
    # Settings match the shipping Packer (lc=4, lp=0, pb=2); 4 MiB dictionary.
    payload = bytes.fromhex(
        "5e000040007600000000001b9cce86ea488ebb0cacbbc7362c1dac4a329f3b529ea50a400c00edcd"
        "add64bf90c574cb963d820b9f2d324b54f7dce1f39352ccb716e93c2a3cbb3b0b31dd1c39e22e530"
        "4ba086063c5cb132290a074b85da23d0d07cdeac3279c6061ae3"
    )

    def test_sdk_stream_stops_at_its_declared_size(self):
        self.assertEqual(updates.payload_hashes(self.payload, BASE), {
            "Telegram.exe": "6e99b72f2d3a0c81f53a11e87bbb40077e1a635e77da6f2d4d93c44fad3a63a3",
            "LICENSE": "20e2adbd8bf0da66031f56b084da95de2088fb6fa41a05a8174c6f6a027563fc",
        })

    def test_sdk_stream_rejects_truncation_and_trailing_compressed_bytes(self):
        for payload in (self.payload[:-8], self.payload + b"trailing"):
            with self.subTest(payload_size=len(payload)), self.assertRaises(updates.UpdateError):
                updates.payload_hashes(payload, BASE)

    def test_sdk_stream_rejects_inconsistent_declared_size(self):
        original = struct.unpack_from("<I", self.payload, 5)[0]
        for size in (original - 1, original + 1):
            payload = bytearray(self.payload)
            struct.pack_into("<I", payload, 5, size)
            with self.subTest(size=size), self.assertRaises(updates.UpdateError):
                updates.payload_hashes(payload, BASE)

    def test_sdk_stream_preserves_dictionary_and_output_bounds(self):
        for offset, size in ((1, 4095), (1, 256 * 1024 * 1024), (5, 0), (5, 1024 * 1024 * 1024 + 1)):
            payload = bytearray(self.payload)
            struct.pack_into("<I", payload, offset, size)
            with self.subTest(offset=offset, size=size), self.assertRaises(updates.UpdateError):
                updates.payload_hashes(payload, BASE)


class SigningTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.fixture = Fixture(Path(self.temporary.name))

    def test_signs_only_the_verified_portable_payload(self):
        release = self.fixture.sign()
        signed = self.fixture.root / "signed"
        envelope = updates.parse_envelope((signed / release["filename"]).read_bytes())
        self.assertEqual(envelope["version"], BASE << 32 | BUILD)
        self.assertEqual([x[0] for x in envelope["signatures"]], [updates.KEY_ID])
        with tempfile.TemporaryDirectory() as temporary:
            updates.verify_bytes(updates.signing_input(envelope), envelope["signatures"][0][1],
                                 self.fixture.trust / "root-public.pem", Path(temporary))
            feed = json.loads((signed / "fork-update.json").read_text())
            data, signature = base64.b64decode(feed["data"]), base64.b64decode(feed["signature"])
            updates.verify_bytes(data, signature, self.fixture.trust / "root-public.pem", Path(temporary))
        self.assertEqual(json.loads(data)["release"], release)
        self.assertEqual(release["sha256"], updates.sha256(signed / release["filename"]))
        updates.verify_artifact_checksums(signed)

    def test_signs_the_verified_widget_helper_in_portable_and_payload(self):
        helper = pe() + b"widget helper"
        self.fixture.files[HELPER] = helper
        self.fixture.info["widget_helper_sha256"] = hashlib.sha256(helper).hexdigest()
        self.fixture.write()
        release = self.fixture.sign()
        signed = self.fixture.root / "signed"
        envelope = updates.parse_envelope((signed / release["filename"]).read_bytes())
        payload = updates.payload_hashes(envelope["payload"], BASE)
        portable = updates.portable_hashes(
            signed / (self.fixture.prefix + "-portable.zip"), self.fixture.info)
        self.assertEqual(payload, portable)
        self.assertEqual(payload[HELPER], self.fixture.info["widget_helper_sha256"])
        with tempfile.TemporaryDirectory() as temporary:
            updates.verify_bytes(updates.signing_input(envelope), envelope["signatures"][0][1],
                                 self.fixture.trust / "root-public.pem", Path(temporary))

    def test_widget_helper_path_is_case_insensitive(self):
        helper = pe() + b"widget helper"
        name = "MODULES/X64/TELEGRAMWIDGETHELPER.EXE"
        self.fixture.files[name] = helper
        self.fixture.info["widget_helper_sha256"] = hashlib.sha256(helper).hexdigest()
        self.fixture.write()
        release = self.fixture.sign()
        envelope = updates.parse_envelope(
            (self.fixture.root / "signed" / release["filename"]).read_bytes())
        self.assertIn(name, updates.payload_hashes(envelope["payload"], BASE))

    def test_rejects_widget_helper_with_wrong_pe_architecture(self):
        helper = bytearray(pe())
        helper[132:134] = b"\x4c\x01"
        self.fixture.files[HELPER.upper()] = bytes(helper)
        self.fixture.info["widget_helper_sha256"] = hashlib.sha256(helper).hexdigest()
        self.fixture.write()
        with self.assertRaisesRegex(updates.UpdateError, "AMD64"):
            self.fixture.sign()

    def test_rejects_widget_helper_without_its_hash(self):
        self.fixture.files[HELPER] = pe() + b"widget helper"
        self.fixture.write()
        with self.assertRaisesRegex(updates.UpdateError, "widget helper"):
            self.fixture.sign()

    def test_rejects_widget_helper_hash_mismatch(self):
        self.fixture.files[HELPER] = pe() + b"widget helper"
        self.fixture.info["widget_helper_sha256"] = "0" * 64
        self.fixture.write()
        with self.assertRaisesRegex(updates.UpdateError, "widget helper"):
            self.fixture.sign()

    def test_751_requires_widget_helper_and_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = Fixture(Path(temporary), version="7.5.1")
            with self.assertRaisesRegex(updates.UpdateError, "widget helper"):
                fixture.sign()
            fixture.info["widget_helper_sha256"] = "0" * 64
            fixture.write()
            with self.assertRaisesRegex(updates.UpdateError, "widget helper"):
                fixture.sign()
            helper = pe() + b"widget helper"
            fixture.files[HELPER] = helper
            del fixture.info["widget_helper_sha256"]
            fixture.write()
            with self.assertRaisesRegex(updates.UpdateError, "widget helper"):
                fixture.sign()
            fixture.info["widget_helper_sha256"] = hashlib.sha256(helper).hexdigest()
            fixture.write()
            release = fixture.sign()
            self.assertEqual(release["base_version"], 7005001)

    def test_rejects_arbitrary_and_misplaced_module_executables(self):
        names = ("modules/x64/Other.exe", "modules/x86/TelegramWidgetHelper.exe",
                 "modules/TelegramWidgetHelper.exe", "TelegramWidgetHelper.exe",
                 "modules/x64/nested/TelegramWidgetHelper.exe")
        for name in names:
            for portable in (False, True):
                with self.subTest(name=name, portable=portable):
                    if portable:
                        self.fixture.files[name] = pe()
                    self.fixture.write(payload_extra={} if portable else {name: pe()})
                    with self.assertRaisesRegex(updates.UpdateError, "[Uu]nsafe"):
                        self.fixture.sign()
                    self.fixture.files.pop(name, None)

    def test_rejects_account_data_even_in_an_authenticated_build_artifact(self):
        for name in ("TelegramForcePortable/tdata/settings", "tdata/key_data", "../Telegram.exe"):
            with self.subTest(name=name):
                self.fixture.write(payload_extra={name: b"not allowed"})
                with self.assertRaises(updates.UpdateError):
                    self.fixture.sign()

    def test_rejects_wrong_architecture(self):
        self.fixture.write(target=(0, 0, 2))
        with self.assertRaisesRegex(updates.UpdateError, "identity"):
            self.fixture.sign()

    def test_rejects_modified_package(self):
        file = self.fixture.inputs / (self.fixture.filename + ".unsigned")
        file.write_bytes(file.read_bytes() + b"damage")
        with self.assertRaisesRegex(updates.UpdateError, "checksum"):
            self.fixture.sign()

    def test_rejects_payload_that_differs_from_portable(self):
        self.fixture.write(payload_extra={"unexpected.dll": b"unexpected"})
        with self.assertRaisesRegex(updates.UpdateError, "differs"):
            self.fixture.sign()

    def test_rejects_verification_and_mismatched_source(self):
        self.fixture.write(info=dict(self.fixture.info, build_kind="verification"))
        with self.assertRaises(updates.UpdateError):
            self.fixture.sign()
        self.fixture.write()
        with self.assertRaises(updates.UpdateError):
            updates.sign_release(self.fixture.inputs, self.fixture.root / "signed", self.fixture.trust,
                                 "b" * 40, self.fixture.key, BUILD)

    def test_rejects_other_private_key(self):
        other = updates.openssl(["genpkey", "-algorithm", "ED25519"])
        with self.assertRaisesRegex(updates.UpdateError, "pinned"):
            updates.sign_release(self.fixture.inputs, self.fixture.root / "signed", self.fixture.trust,
                                 COMMIT, other, BUILD)

    def test_rejects_truncated_or_overlong_envelope(self):
        original = (self.fixture.inputs / (self.fixture.filename + ".unsigned")).read_bytes()
        for data in (original[:20], original[:-1], original + b"trailing"):
            with self.assertRaises(updates.UpdateError):
                updates.parse_envelope(data)


if __name__ == "__main__":
    unittest.main()
