"""The offline fixture must never enter a production build configuration."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]


class FeatureConfigurationTests(unittest.TestCase):
    def run_configuration(self, kind, feature):
        keep = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "USERPROFILE", "HOME"}
        env = {k: v for k, v in os.environ.items() if k.upper() in keep}
        env.update(BUILD_KIND=kind, FORK_FEATURE_ACCEPTANCE=feature,
                   GITHUB_RUN_NUMBER="60", GITHUB_RUN_ATTEMPT="1")
        return subprocess.run([sys.executable, str(ROOT / "Telegram/build/no-stories/configure.py"),
                               "--validate-only"], env=env, capture_output=True, text=True, timeout=15)

    def test_production_refuses_fixture_before_accepting_or_reading_api_configuration(self):
        result = self.run_configuration("production", "true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("only in an explicit verification build", result.stderr)
        self.assertNotIn("valid TDESKTOP_API", result.stderr)

    def test_unknown_feature_mode_cannot_silently_enable_a_fixture(self):
        result = self.run_configuration("verification", "yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("only in an explicit verification build", result.stderr)

    def test_explicit_verification_accepts_public_test_configuration_without_secrets(self):
        for feature in ("true", "false"):
            with self.subTest(feature=feature):
                result = self.run_configuration("verification", feature)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Build kind: verification", result.stdout)


if __name__ == "__main__":
    unittest.main()
