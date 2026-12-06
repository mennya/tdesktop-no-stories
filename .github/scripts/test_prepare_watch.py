import json
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import release_watch as watch
from test_release_watch import CONFIG, ENV, FakeHttp, MemoryStore, answer, item, state


@patch.dict(os.environ, ENV)
class PreparationWatchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.manifest_path = Path(self.directory.name) / "preparation.json"
        self.settings = {"fork_tag": "v7.5.1", "base_sha": "a" * 40,
                         "manifest_path": str(self.manifest_path)}

    def source(self, tag="v7.5.2", text="Fix important Windows login failure."):
        return dict(item(tag, text), complete=True, published_at="2026-12-07T00:00:00Z")

    def manifest(self):
        return json.loads(self.manifest_path.read_text(encoding="utf-8"))

    def run_check(self, value, store, sources, *, checked_at="2026-12-10T00:00:00+00:00"):
        with patch.object(watch, "collect", return_value=sources), patch.object(watch, "now", return_value=checked_at):
            return watch.check(None, store, value, CONFIG, preparation=self.settings)

    def test_collect_retains_official_publication_date(self):
        release = {"tag_name": "v7.3.3", "published_at": "2026-10-21T00:00:00Z", "body": "Baseline",
                   "html_url": "https://github.com/telegramdesktop/tdesktop/releases/tag/v7.3.3"}
        http = FakeHttp([([release], {}), ([], {})],
                        b'<article class="entry" id="v7.3.3">Baseline notes</article>')
        self.assertEqual(watch.collect(http, CONFIG)[0]["published_at"], release["published_at"])

    def test_cooldown_matures_without_reclassification_or_renotification(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "classify", return_value=answer()) as model, patch.object(watch, "pushover") as notify:
            first = self.run_check(value, store, [self.source()], checked_at="2026-12-07T01:00:00+00:00")
            second = self.run_check(value, store, [self.source()], checked_at="2026-12-09T01:00:00+00:00")
        self.assertEqual(first["preparations_ready"], 0)
        self.assertEqual(second["preparations_ready"], 1)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(self.manifest()["observations"][0]["tag"], "v7.5.2")
        self.assertEqual(value["installed_tag"], CONFIG["installed_tag"])

    def test_notification_unknown_does_not_block_preparation_or_repeat_model(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "classify", return_value=answer()) as model:
            with patch.object(watch, "pushover", side_effect=watch.WatchError("PUSHOVER_NETWORK", uncertain=True)):
                with self.assertRaisesRegex(watch.WatchError, "PUSHOVER_NETWORK"):
                    self.run_check(value, store, [self.source()])
            self.assertEqual(len(self.manifest()["observations"]), 1)
            self.assertTrue(store.saved[0]["preparations"]["observations"])
            self.assertEqual(store.saved[0]["outbox"], {})
            with patch.object(watch, "pushover") as notify:
                with self.assertRaisesRegex(watch.WatchError, "NOTIFICATION_OUTCOME_UNKNOWN"):
                    self.run_check(value, store, [self.source()])
                notify.assert_not_called()
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.manifest()["source_status"], "ok")

    def test_missing_notification_credential_is_known_failure_without_delivery_intent(self):
        value, store = state(), MemoryStore()
        env = {key: value for key, value in ENV.items() if not key.startswith("PUSHOVER_")}
        with patch.dict(os.environ, env, clear=True), patch.object(watch, "classify", return_value=answer()):
            with patch.object(watch, "pushover") as notify:
                with self.assertRaisesRegex(watch.WatchError, "MISSING_PUSHOVER_APP_TOKEN"):
                    self.run_check(value, store, [self.source()])
        notify.assert_not_called()
        self.assertEqual(value["outbox"], {})
        self.assertEqual(len(self.manifest()["observations"]), 1)

    def test_main_opt_in_defers_service_keys_but_legacy_remains_fail_fast(self):
        store = MagicMock()
        store.load.return_value = state()
        env = {"GITHUB_REPOSITORY": ENV["GITHUB_REPOSITORY"], "GITHUB_SHA": "a" * 40}
        with patch.dict(os.environ, env, clear=True), patch.object(watch, "Store", return_value=store):
            with patch.object(watch, "load_config", return_value=CONFIG), patch.object(watch, "fork_tag_from_version_file", return_value="v7.5.1"):
                with patch.object(watch, "check", return_value={"preparations_ready": 0}) as check:
                    with patch("sys.stdout", new_callable=io.StringIO), patch("sys.argv", ["release_watch", "--preparation-manifest", str(self.manifest_path)]):
                        self.assertEqual(watch.main(), 0)
                    check.assert_called_once()
                    with patch("sys.stdout", new_callable=io.StringIO), patch("sys.argv", ["release_watch"]):
                        self.assertEqual(watch.main(), 1)
                    self.assertEqual(check.call_count, 1)

    def test_source_error_removes_previous_manifest_without_preparing(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "classify", return_value=answer()), patch.object(watch, "pushover"):
            self.run_check(value, store, [self.source()])
            self.assertTrue(self.manifest_path.is_file())
            sources = watch.Candidates([self.source()], [watch.WatchError("CHANGELOG_FORMAT_CHANGED")])
            with self.assertRaisesRegex(watch.WatchError, "CHANGELOG_FORMAT_CHANGED"):
                self.run_check(value, store, sources)
        self.assertFalse(self.manifest_path.exists())

    def test_collect_exception_removes_stale_manifest(self):
        self.manifest_path.write_text("stale", encoding="utf-8")
        with patch.object(watch, "collect", side_effect=watch.WatchError("GITHUB_RELEASES_HTTP_403")):
            with self.assertRaisesRegex(watch.WatchError, "GITHUB_RELEASES_HTTP_403"):
                watch.check(None, MemoryStore(), state(), CONFIG, preparation=self.settings)
        self.assertFalse(self.manifest_path.exists())

    def test_changed_unclassified_source_cannot_reuse_old_decision(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "classify", return_value=answer()), patch.object(watch, "pushover"):
            self.run_check(value, store, [self.source()])
        with patch.object(watch, "classify", side_effect=watch.WatchError("OPENAI_HTTP_429")):
            with self.assertRaisesRegex(watch.WatchError, "OPENAI_HTTP_429"):
                self.run_check(value, store, [self.source(text="Edited release notes")])
        self.assertEqual(self.manifest()["observations"], [])

    def test_withdrawn_or_missing_release_cannot_reuse_persisted_queue(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "classify", return_value=answer()), patch.object(watch, "pushover"):
            self.run_check(value, store, [self.source()])
            self.run_check(value, store, [])
        self.assertEqual(self.manifest()["observations"], [])

    def test_edited_publication_time_restarts_cooldown_without_model_call(self):
        value, store = state(), MemoryStore()
        source = self.source()
        with patch.object(watch, "classify", return_value=answer()) as model, patch.object(watch, "pushover"):
            self.run_check(value, store, [source])
            edited = dict(source, published_at="2026-12-10T00:00:00Z")
            self.run_check(value, store, [edited], checked_at="2026-12-10T01:00:00+00:00")
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.manifest()["observations"], [])

    def test_equivalent_publication_timestamps_match_current_sources(self):
        value, store = state(), MemoryStore()
        source = dict(self.source(), published_at="2026-12-07T01:00:00+01:00")
        with patch.object(watch, "classify", return_value=answer()) as model, patch.object(watch, "pushover"):
            self.run_check(value, store, [source])
            second = self.run_check(value, store, [dict(source, published_at="2026-12-07T00:00:00.000Z")])
        self.assertEqual(model.call_count, 1)
        self.assertEqual(second["changed"], 0)
        self.assertEqual(len(self.manifest()["observations"]), 1)

    def test_missing_release_publication_time_cannot_prepare_even_for_security(self):
        source = self.source(text="Fix CVE-2026-12345")
        source.pop("published_at")
        with patch.object(watch, "pushover"), patch.object(watch, "classify") as model:
            with self.assertRaisesRegex(watch.WatchError, "PREPARATION_SOURCE"):
                self.run_check(state(), MemoryStore(), [source])
        model.assert_not_called()
        self.assertFalse(self.manifest_path.exists())

    def test_fork_source_version_prevents_preparing_already_included_release(self):
        value, store = state(), MemoryStore()
        source = self.source(tag="v7.4.1")
        value["reviewed"][source["id"]] = watch.digest({"text": source["text"], "url": source["url"]})
        with patch.object(watch, "classify") as model, patch.object(watch, "pushover") as notify:
            self.run_check(value, store, [source])
        model.assert_not_called()
        notify.assert_not_called()
        self.assertEqual(self.manifest()["fork_tag"], "v7.5.1")
        self.assertEqual(self.manifest()["observations"], [])

    def test_reviewed_release_without_decision_bootstraps_classification_once(self):
        value, store = state(), MemoryStore()
        source = self.source()
        value["reviewed"][source["id"]] = watch.digest({"text": source["text"], "url": source["url"]})
        with patch.object(watch, "classify", return_value=answer()) as model, patch.object(watch, "pushover"):
            self.run_check(value, store, [source])
            self.run_check(value, store, [source])
        self.assertEqual(model.call_count, 1)
        self.assertEqual(len(self.manifest()["observations"]), 1)

    def test_explicit_security_release_bypasses_cooldown_and_model(self):
        value, store = state(), MemoryStore()
        source = self.source(text="Fix Windows vulnerability CVE-2026-12345.")
        with patch.object(watch, "classify") as model, patch.object(watch, "pushover"):
            counts = self.run_check(value, store, [source], checked_at="2026-12-07T01:00:00+00:00")
        model.assert_not_called()
        self.assertEqual(counts["preparations_ready"], 1)
        self.assertTrue(self.manifest()["observations"][0]["security"])

    def test_advisory_does_not_invent_release_target(self):
        value, store = state(), MemoryStore()
        source = item("GHSA-abcd-1234-5678", "Official security advisory", kind="advisory")
        with patch.object(watch, "pushover"), patch.object(watch, "classify") as model:
            self.run_check(value, store, [source])
        model.assert_not_called()
        self.assertEqual(self.manifest()["observations"], [])

    def test_minor_release_is_saved_but_never_prepared(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "classify", return_value=answer(False)) as model, patch.object(watch, "pushover") as notify:
            self.run_check(value, store, [self.source()])
            self.run_check(value, store, [self.source()])
        self.assertEqual(model.call_count, 1)
        notify.assert_not_called()
        self.assertEqual(self.manifest()["observations"], [])

    def test_manifest_binds_exact_base_and_excludes_raw_release_text(self):
        with patch.object(watch, "classify", return_value=answer()), patch.object(watch, "pushover"):
            self.run_check(state(), MemoryStore(), [self.source()])
        manifest = self.manifest()
        self.assertEqual(manifest["base_sha"], "a" * 40)
        self.assertEqual(manifest["kind"], "telegram-fork-preparation")
        self.assertEqual(manifest["repository"], ENV["GITHUB_REPOSITORY"])
        self.assertNotIn("text", manifest["observations"][0])

    def test_untrusted_preparation_input_rejected_before_collection(self):
        settings = dict(self.settings, base_sha="main; echo unsafe")
        with patch.object(watch, "collect") as collect:
            with self.assertRaisesRegex(watch.WatchError, "PREPARATION_INPUT_INVALID"):
                watch.check(None, MemoryStore(), state(), CONFIG, preparation=settings)
        collect.assert_not_called()

    def test_version_file_parser_requires_stable_consistent_source_version(self):
        version_file = Path(self.directory.name) / "version"
        valid = "AppVersion 7005001\nAppVersionStrSmall 7.5.1\nBetaChannel 0\nAlphaVersion 0\n"
        version_file.write_text(valid, encoding="utf-8")
        self.assertEqual(watch.fork_tag_from_version_file(version_file), "v7.5.1")
        for invalid in (valid.replace("BetaChannel 0", "BetaChannel 1"),
                        valid.replace("7005001", "7005002"), valid + "AppVersion 7005001\n"):
            with self.subTest(invalid=invalid):
                version_file.write_text(invalid, encoding="utf-8")
                with self.assertRaisesRegex(watch.WatchError, "PREPARATION_FORK_VERSION_INVALID"):
                    watch.fork_tag_from_version_file(version_file)


if __name__ == "__main__":
    unittest.main()
