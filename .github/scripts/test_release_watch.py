import copy
import io
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import json
import os
import unittest
from unittest.mock import MagicMock, patch

import release_watch as watch


CONFIG = {"schema": 1, "installed_tag": "v7.3.3", "model": "gpt-6-luna",
          "state_branch": "codex/release-watch-state", "max_model_calls": 6}
ENV = {"GITHUB_REPOSITORY": "example/tdesktop-no-stories", "GITHUB_TOKEN": "fixture-github",
       "OPENAI_API_KEY": "fixture-openai", "PUSHOVER_APP_TOKEN": "fixture-app", "PUSHOVER_USER_KEY": "fixture-user"}


def state():
    return {"schema": 1, "installed_tag": "v7.3.3", "reviewed": {}, "outbox": {}, "failures": {}}


def item(tag="v7.3.4", text="Fix important Windows login failure.", kind="release"):
    return {"id": kind + ":" + tag, "tag": tag, "text": text, "kind": kind,
            "url": "https://github.com/telegramdesktop/tdesktop/releases/tag/" + tag}


def answer(important=True):
    return {"important": important, "category": "login" if important else "minor",
            "summary_ru": "Исправлена ошибка входа." if important else "Изменён цвет значка.",
            "reason_ru": "Влияет на обычный вход." if important else "Косметика."}


class MemoryStore:
    def __init__(self):
        self.saved = []

    def save(self, value):
        self.saved.append(copy.deepcopy(value))


class FakeHttp:
    def __init__(self, json_responses=None, raw=b""):
        self.responses = list(json_responses or [])
        self.calls = []
        self.raw = raw

    def json(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.raw, {}


class TransportTests(unittest.TestCase):
    def server_error(self):
        return watch.urllib.error.HTTPError("https://example.invalid/state", 500, "fixture", {}, None)

    def test_get_failure_retries_once_and_recovers(self):
        http = watch.Http()
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b"{}"
        response.headers = {}
        with patch.object(http.opener, "open", side_effect=[self.server_error(), response]) as opened, patch.object(watch.time, "sleep") as sleep:
            raw, headers = http.request("STATE", "https://example.invalid/state")
        self.assertEqual(raw, b"{}")
        self.assertEqual(headers, {})
        self.assertEqual(opened.call_count, 2)
        sleep.assert_called_once_with(2)

    def test_get_retry_is_bounded_and_preserves_failure(self):
        http = watch.Http()
        with patch.object(http.opener, "open", side_effect=self.server_error()) as opened, patch.object(watch.time, "sleep") as sleep:
            with self.assertRaisesRegex(watch.WatchError, "STATE_HTTP_500") as failure:
                http.request("STATE", "https://example.invalid/state")
        self.assertFalse(failure.exception.uncertain)
        self.assertEqual(opened.call_count, 2)
        sleep.assert_called_once_with(2)

    def test_ambiguous_post_has_no_automatic_retry(self):
        http = watch.Http()
        with patch.object(http.opener, "open", side_effect=self.server_error()) as opened, patch.object(watch.time, "sleep") as sleep:
            with self.assertRaisesRegex(watch.WatchError, "PUSHOVER_HTTP_500") as failure:
                http.request("PUSHOVER", "https://example.invalid/send", data=b"fixture", method="POST")
        self.assertTrue(failure.exception.uncertain)
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()


@patch.dict(os.environ, ENV)
class SourceTests(unittest.TestCase):
    def test_stable_version_filter(self):
        self.assertEqual(watch.version("v7.4"), (7, 4, 0))
        self.assertEqual(watch.version("v7.3.10"), (7, 3, 10))
        self.assertIsNone(watch.version("v7.4.0-beta"))

    def test_actual_changelog_markup(self):
        html = '<article class="entry" id="v7.3.3"><h2><a href="#v7.3.3"></a>7.3.3 <time>21.10.26</time></h2><ul><li>Fix &#x27;?&#x27; key.</li></ul></article>'
        self.assertIn("Fix '?' key.", watch.parse_changelog(html)["v7.3.3"])

    def test_collect_accepts_equivalent_release_labels(self):
        baseline = {"tag_name": "v7.3.3", "published_at": "2026-10-21T00:00:00Z",
                    "body": "Baseline", "html_url": "https://github.com/telegramdesktop/tdesktop/releases/tag/v7.3.3"}
        for tag, heading in (("v7.4.0", "v7.4"), ("v7.4", "v7.4.0"),
                             ("7.4.0", "v7.4"), ("v7.4.0", "7.4")):
            with self.subTest(tag=tag, heading=heading):
                release = dict(baseline, tag_name=tag, body="Widget release",
                               html_url="https://github.com/telegramdesktop/tdesktop/releases/tag/" + tag)
                html = ('<article class="entry" id="v7.3.3">Baseline notes</article>'
                        + '<article class="entry" id="' + heading + '">Widget notes</article>')
                http = FakeHttp([([release, baseline], {}), ([], {})], html.encode())
                sources = watch.collect(http, CONFIG)
                self.assertEqual(sources.errors, [])
                actual = next(source for source in sources if source["tag"] == tag)
                self.assertTrue(actual["complete"])
                self.assertEqual(json.loads(actual["text"])["changelog"], "Widget notes")
                self.assertEqual(actual["id"], "release:" + tag)
                self.assertEqual(actual["url"], release["html_url"])

    def test_changelog_lookup_does_not_match_different_or_beta_versions(self):
        for identifier in ("v7.4.1", "v7.40", "v7.4-beta", "invalid"):
            with self.subTest(identifier=identifier):
                self.assertIsNone(watch.release_changelog({identifier: "Other notes"}, "v7.4.0"))
        self.assertIsNone(watch.release_changelog({"invalid": "Other notes"}, "invalid"))

    def test_equivalent_changelog_aliases_require_consistent_text(self):
        self.assertEqual(watch.release_changelog({"v7.4": "", "v7.4.0": ""}, "v7.4.0"), "")
        self.assertEqual(watch.release_changelog({"v7.4": "Same", "v7.4.0": "Same"}, "v7.4.0"), "Same")
        with self.assertRaisesRegex(watch.WatchError, "CHANGELOG_RELEASE_AMBIGUOUS"):
            watch.release_changelog({"v7.4": "First", "v7.4.0": "Different"}, "v7.4.0")

    def test_collect_conflicting_alias_does_not_discard_other_security_evidence(self):
        baseline = {"tag_name": "v7.3.3", "published_at": "2026-10-21T00:00:00Z",
                    "body": "Baseline", "html_url": "https://github.com/telegramdesktop/tdesktop/releases/tag/v7.3.3"}
        ambiguous = dict(baseline, tag_name="v7.4.0",
                         html_url=baseline["html_url"].replace("7.3.3", "7.4.0"))
        security = dict(baseline, tag_name="v7.4.1", body="Fix CVE-2026-12345",
                        html_url=baseline["html_url"].replace("7.3.3", "7.4.1"))
        html = ('<article class="entry" id="v7.3.3">Baseline</article>'
                '<article class="entry" id="v7.4">First</article>'
                '<article class="entry" id="v7.4.0">Different</article>'
                '<article class="entry" id="v7.4.1">Security notes</article>')
        sources = watch.collect(FakeHttp([([ambiguous, security, baseline], {}), ([], {})], html.encode()), CONFIG)
        self.assertEqual([error.code for error in sources.errors], ["CHANGELOG_RELEASE_AMBIGUOUS"])
        self.assertEqual(sources[0]["tag"], "v7.4.1")
        self.assertTrue(sources[0]["complete"])
        self.assertFalse(next(source for source in sources if source["tag"] == "v7.4.0")["complete"])

    def test_changelog_fail_closed(self):
        for html in ("<html>Bad Gateway</html>", '<article class="entry" id="v7.3.3">unfinished'):
            with self.assertRaises(watch.WatchError):
                watch.parse_changelog(html)

    def test_no_duplicate_changelog_ids(self):
        with self.assertRaises(watch.WatchError):
            watch.parse_changelog('<article class="entry" id="v7.3.3"></article>' * 2)

    def test_release_pagination_reaches_installed_baseline(self):
        page = [{"tag_name": "v8.0.0-beta", "prerelease": True}] * 99
        page.append({"tag_name": "v8.0.1", "prerelease": False})
        http = FakeHttp([(page, {}), ([{"tag_name": "v7.3.3"}, {"tag_name": "v7.2.0"}], {})])
        releases = watch.fetch_releases(http, (7, 3, 3))
        self.assertEqual([r["tag_name"] for r in releases], ["v8.0.1", "v7.3.3"])
        self.assertIn("page=2", http.calls[1][0][1])
        for args, _ in http.calls:
            self.assertEqual(args[2]["Authorization"], "Bearer fixture-github")

    def test_missing_baseline_is_error(self):
        with self.assertRaisesRegex(watch.WatchError, "INSTALLED_RELEASE_NOT_FOUND"):
            watch.fetch_releases(FakeHttp([([], {})]), (7, 3, 3))

    def test_advisory_pagination_and_auth_boundary(self):
        next_url = watch.GITHUB + "/repos/telegramdesktop/tdesktop/security-advisories?after=cursor"
        http = FakeHttp([([{"ghsa_id": "a"}], {"Link": '<' + next_url + '>; rel="next"'}),
                         ([{"ghsa_id": "b"}], {})])
        self.assertEqual(len(watch.fetch_advisories(http)), 2)
        self.assertEqual(http.calls[1][0][1], next_url)
        for args, _ in http.calls:
            self.assertEqual(args[2]["Authorization"], "Bearer fixture-github")

    def test_upstream_fetch_refuses_missing_token_before_request(self):
        for fetch, arguments in ((watch.fetch_releases, ((7, 3, 3),)),
                                 (watch.fetch_advisories, ())):
            with self.subTest(fetch=fetch.__name__), patch.dict(os.environ, {}, clear=True):
                http = FakeHttp()
                with self.assertRaisesRegex(watch.WatchError, "MISSING_GITHUB_TOKEN"):
                    fetch(http, *arguments)
                self.assertEqual(http.calls, [])

    def test_advisory_external_next_page_is_not_requested(self):
        http = FakeHttp([([], {"Link": '<https://outside.invalid/advisories>; rel="next"'})])
        with self.assertRaisesRegex(watch.WatchError, "SOURCE_URL_INVALID"):
            watch.fetch_advisories(http)
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(http.calls[0][0][2]["Authorization"], "Bearer fixture-github")

    def test_github_token_is_not_sent_to_public_changelog(self):
        release = {"tag_name": "v7.3.3", "published_at": "2026-10-21T00:00:00Z", "body": "Baseline",
                   "html_url": "https://github.com/telegramdesktop/tdesktop/releases/tag/v7.3.3"}
        http = FakeHttp([([release], {}), ([], {})],
                        b'<article class="entry" id="v7.3.3">Baseline notes</article>')
        watch.collect(http, CONFIG)
        external = [(args, kwargs) for args, kwargs in http.calls if args[1] == watch.CHANGELOG]
        self.assertEqual(len(external), 1)
        args, kwargs = external[0]
        headers = args[2] if len(args) > 2 else kwargs.get("headers", {})
        self.assertNotIn("Authorization", headers)

    def test_advisory_failure_is_not_empty_success(self):
        for status in (403, 429, 503):
            code = f"GITHUB_ADVISORIES_HTTP_{status}"
            with self.subTest(status=status), self.assertRaisesRegex(watch.WatchError, code):
                watch.fetch_advisories(FakeHttp([watch.WatchError(code)]))

    def test_release_failure_is_not_empty_success(self):
        for status in (403, 429, 503):
            code = f"GITHUB_RELEASES_HTTP_{status}"
            with self.subTest(status=status), self.assertRaisesRegex(watch.WatchError, code):
                watch.fetch_releases(FakeHttp([watch.WatchError(code)]), (7, 3, 3))

    def test_collect_excludes_old_and_withdrawn_advisories(self):
        release = {"tag_name": "v7.3.3", "published_at": "2026-10-21T00:00:00Z", "body": "Baseline",
                   "html_url": "https://github.com/telegramdesktop/tdesktop/releases/tag/v7.3.3"}
        fresh = {"ghsa_id": "GHSA-abcd-1234-5678", "state": "published", "updated_at": "2026-10-24T00:00:00Z",
                 "html_url": "https://github.com/telegramdesktop/tdesktop/security/advisories/GHSA-abcd-1234-5678"}
        old = dict(fresh, ghsa_id="GHSA-old", updated_at="2026-10-20T00:00:00Z")
        withdrawn = dict(fresh, ghsa_id="GHSA-withdrawn", withdrawn_at="2026-10-24T01:00:00Z")
        http = FakeHttp([([release], {}), ([fresh, old, withdrawn], {})],
                        b'<article class="entry" id="v7.3.3">Baseline notes</article>')
        self.assertEqual([r["tag"] for r in watch.collect(http, CONFIG)], [fresh["ghsa_id"], "v7.3.3"])

    def test_partial_sources_keep_positive_security_evidence_first(self):
        release = {"tag_name": "v7.3.3", "published_at": "2026-10-21T00:00:00Z", "body": "Baseline",
                   "html_url": "https://github.com/telegramdesktop/tdesktop/releases/tag/v7.3.3"}
        security = dict(release, tag_name="v7.3.5", body="Fix CVE-2026-12345", html_url=release["html_url"].replace("3.3", "3.5"))
        cosmetic = dict(release, tag_name="v7.3.4", html_url=release["html_url"].replace("3.3", "3.4"))
        http = FakeHttp([([release, cosmetic, security], {}), watch.WatchError("GITHUB_ADVISORIES_HTTP_503")],
                        b'<article class="entry" id="v7.3.3">Baseline notes</article>')
        items = watch.collect(http, CONFIG)
        self.assertEqual(items[0]["tag"], "v7.3.5")
        self.assertFalse(items[0]["complete"])
        self.assertEqual(len(items.errors), 3)


class ModelTests(unittest.TestCase):
    @patch.dict(os.environ, ENV)
    def test_structured_response_with_leading_reasoning_item(self):
        response = {"status": "completed", "output": [{"type": "reasoning"},
                    {"type": "message", "content": [{"type": "output_text", "text": json.dumps(answer())}]}]}
        http = FakeHttp([(response, {})])
        self.assertTrue(watch.classify(http, "public notes")["important"])
        payload = http.calls[0][0][3]
        self.assertEqual(payload["model"], "gpt-6-luna")
        self.assertFalse(payload["store"])
        self.assertEqual(payload["reasoning"], {"effort": "none"})
        self.assertEqual(payload["max_output_tokens"], 800)
        self.assertNotIn("tools", payload)

    @patch.dict(os.environ, ENV)
    def test_refusal_incomplete_and_bad_schema_fail_closed(self):
        bad_answer = dict(answer(), important="false")
        responses = [
            {"status": "incomplete", "output": []},
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "No"}]}]},
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(bad_answer)}]}]},
        ]
        for response in responses:
            with self.assertRaisesRegex(watch.WatchError, "OPENAI_INVALID_STRUCTURED_RESPONSE"):
                watch.classify(FakeHttp([(response, {})]), "notes")

    def test_overlong_notes_are_not_silently_truncated(self):
        with self.assertRaisesRegex(watch.WatchError, "MODEL_INPUT_LIMIT"):
            watch.classify(FakeHttp(), "x" * (watch.MAX_ITEM + 1))


class DeliveryTests(unittest.TestCase):
    def test_state_saved_before_external_side_effect(self):
        value, store = state(), MemoryStore()
        def send(*args):
            self.assertEqual(store.saved[-1]["outbox"]["event"]["status"], "sending")
        with patch.object(watch, "pushover", side_effect=send) as notify:
            self.assertTrue(watch.deliver(None, store, value, "event", "title", "message", "https://example.com"))
            self.assertFalse(watch.deliver(None, store, value, "event", "title", "message", "https://example.com"))
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(value["outbox"]["event"]["status"], "sent")

    def test_unknown_delivery_is_not_automatically_retried(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "pushover", side_effect=watch.WatchError("PUSHOVER_NETWORK", True)) as notify:
            with self.assertRaises(watch.WatchError):
                watch.deliver(None, store, value, "event", "title", "message", "https://example.com")
            with self.assertRaisesRegex(watch.WatchError, "OUTCOME_UNKNOWN"):
                watch.deliver(None, store, value, "event", "title", "message", "https://example.com")
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(value["outbox"]["event"]["status"], "unknown")

    def test_known_rejection_remains_retryable(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "pushover", side_effect=[watch.WatchError("PUSHOVER_HTTP_429"), None]) as notify:
            with self.assertRaises(watch.WatchError):
                watch.deliver(None, store, value, "event", "title", "message", "https://example.com")
            self.assertEqual(value["outbox"]["event"]["status"], "rejected")
            watch.deliver(None, store, value, "event", "title", "message", "https://example.com")
        self.assertEqual(notify.call_count, 2)

    def test_checkpoint_failure_prevents_send(self):
        value, store = state(), MemoryStore()
        with patch.object(store, "save", side_effect=watch.WatchError("STATE_HTTP_409")):
            with patch.object(watch, "pushover") as notify:
                with self.assertRaises(watch.WatchError):
                    watch.deliver(None, store, value, "event", "title", "message", "https://example.com")
                notify.assert_not_called()


class MonitorTests(unittest.TestCase):
    def test_security_bypasses_unavailable_model_and_deduplicates(self):
        value, store = state(), MemoryStore()
        source = item(text="Fix vulnerability CVE-2026-12345.")
        with patch.object(watch, "collect", return_value=[source]), patch.object(watch, "classify") as model:
            with patch.object(watch, "pushover") as notify:
                first = watch.check(None, store, value, CONFIG)
                second = watch.check(None, store, value, CONFIG)
        model.assert_not_called()
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(first["notifications"], 1)
        self.assertEqual(second["changed"], 0)
        self.assertEqual(value["installed_tag"], "v7.3.3")

    def test_initial_baseline_silent_but_edited_baseline_reassessed(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "collect", return_value=[item("v7.3.3", "Existing fixes")]):
            with patch.object(watch, "classify") as model, patch.object(watch, "pushover") as notify:
                watch.check(None, store, value, CONFIG)
                model.assert_not_called()
                notify.assert_not_called()
        with patch.object(watch, "collect", return_value=[item("v7.3.3", "Security fix for CVE-2026-12345")]):
            with patch.object(watch, "pushover") as notify:
                watch.check(None, store, value, CONFIG)
                self.assertEqual(notify.call_count, 1)

    def test_minor_new_release_silent_and_installed_baseline_preserved(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "collect", return_value=[item()]), patch.object(watch, "classify", return_value=answer(False)):
            with patch.object(watch, "pushover") as notify:
                watch.check(None, store, value, CONFIG)
                watch.check(None, store, value, CONFIG)
        notify.assert_not_called()
        self.assertEqual(value["installed_tag"], "v7.3.3")

    def test_model_limit_leaves_backlog_unreviewed(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "collect", return_value=[item("v7.3." + str(n)) for n in range(4, 12)]):
            with patch.object(watch, "classify", return_value=answer(False)) as model:
                counts = watch.check(None, store, value, CONFIG)
        self.assertEqual(model.call_count, 6)
        self.assertEqual(counts["deferred"], 2)
        self.assertEqual(len(value["reviewed"]), 6)
        self.assertEqual(value["last_status"], "backlog")

    def test_security_notification_limit_leaves_backlog(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "collect", return_value=[item("v7.3." + str(n), "Security fix") for n in range(4, 12)]):
            with patch.object(watch, "pushover") as notify:
                counts = watch.check(None, store, value, CONFIG)
        self.assertEqual(notify.call_count, 6)
        self.assertEqual(counts["deferred"], 2)

    def test_model_failure_does_not_mark_reviewed_or_hide_security(self):
        value, store = state(), MemoryStore()
        sources = [item("v7.3.4"), item("v7.3.5", "Fix CVE-2026-12345")]
        with patch.object(watch, "collect", return_value=sources):
            with patch.object(watch, "classify", side_effect=watch.WatchError("OPENAI_HTTP_429")):
                with patch.object(watch, "pushover") as notify:
                    with self.assertRaisesRegex(watch.WatchError, "OPENAI_HTTP_429"):
                        watch.check(None, store, value, CONFIG)
        self.assertEqual(notify.call_count, 1)
        self.assertNotIn("release:v7.3.4", value["reviewed"])
        self.assertIn("release:v7.3.5", value["reviewed"])

    @patch.dict(os.environ, ENV)
    def test_source_failure_alert_only_once(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "pushover") as notify:
            watch.report_failure(None, store, value, "CHANGELOG_FORMAT_CHANGED")
            watch.report_failure(None, store, value, "CHANGELOG_FORMAT_CHANGED")
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(value["last_status"], "failed")

    @patch.dict(os.environ, ENV)
    def test_failure_recurrence_alerts_again_after_recovery(self):
        value, store = state(), MemoryStore()
        with patch.object(watch, "pushover") as notify:
            watch.report_failure(None, store, value, "CHANGELOG_FORMAT_CHANGED")
            with patch.object(watch, "collect", return_value=[]):
                watch.check(None, store, value, CONFIG)
            self.assertNotIn("last_error", value)
            watch.report_failure(None, store, value, "CHANGELOG_FORMAT_CHANGED")
        self.assertEqual(notify.call_count, 2)

    def test_ambiguous_old_delivery_does_not_block_new_security(self):
        value, store = state(), MemoryStore()
        old = item("v7.3.4", "Security fix one")
        new = item("v7.3.5", "Security fix two")
        key = old["id"] + ":" + watch.digest({"text": old["text"], "url": old["url"]})
        value["outbox"][key] = {"status": "unknown"}
        with patch.object(watch, "collect", return_value=[old, new]), patch.object(watch, "pushover") as notify:
            with self.assertRaisesRegex(watch.WatchError, "OUTCOME_UNKNOWN"):
                watch.check(None, store, value, CONFIG)
        self.assertEqual(notify.call_count, 1)
        self.assertIn(new["id"], value["reviewed"])
        self.assertNotIn(old["id"], value["reviewed"])

    def test_partial_source_error_still_sends_security_and_stays_failed(self):
        value, store = state(), MemoryStore()
        source = dict(item(text="Security fix CVE-2026-12345"), complete=False)
        items = watch.Candidates([source], [watch.WatchError("CHANGELOG_RELEASE_MISSING")])
        with patch.object(watch, "collect", return_value=items), patch.object(watch, "pushover") as notify:
            with self.assertRaisesRegex(watch.WatchError, "CHANGELOG_RELEASE_MISSING"):
                watch.check(None, store, value, CONFIG)
        self.assertEqual(notify.call_count, 1)
        self.assertNotIn(source["id"], value["reviewed"])
        self.assertEqual(value["last_status"], "failed")

    @patch.dict(os.environ, ENV)
    def test_connection_sends_exactly_one_explicit_test(self):
        with patch.object(watch, "classify", side_effect=[answer(False), answer(True)]) as model:
            with patch.object(watch, "pushover") as notify:
                result = watch.test_connection(None, CONFIG)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(notify.call_count, 1)
        self.assertIn("ТЕСТ", notify.call_args.args[1])
        self.assertFalse(result["release_state_changed"])


def _amsterdam_iana_available():
    try:
        ZoneInfo("Europe/Amsterdam")
    except ZoneInfoNotFoundError:
        return False
    return True

HAS_AMSTERDAM_IANA = _amsterdam_iana_available()

class NightWindowTests(unittest.TestCase):
    def assert_schedule_times(self, cases):
        for utc_time, allowed in cases:
            with self.subTest(utc_time=utc_time, allowed=allowed):
                instant = datetime.fromisoformat(utc_time.replace("Z", "+00:00"))
                self.assertIs(watch.scheduled_check_allowed("schedule", instant), allowed)

    @unittest.skipUnless(HAS_AMSTERDAM_IANA, "Europe/Amsterdam IANA tzdata unavailable")
    def test_winter_midnight_inclusive_and_six_exclusive(self):
        self.assert_schedule_times([
            ("2026-01-15T22:59:59Z", False),
            ("2026-01-15T23:00:00Z", True),
            ("2026-01-16T04:59:59.999999Z", True),
            ("2026-01-16T05:00:00Z", False),
            ("2026-01-16T12:00:00Z", False),
        ])

    @unittest.skipUnless(HAS_AMSTERDAM_IANA, "Europe/Amsterdam IANA tzdata unavailable")
    def test_summer_midnight_inclusive_and_six_exclusive(self):
        self.assert_schedule_times([
            ("2026-07-15T21:59:59Z", False),
            ("2026-07-15T22:00:00Z", True),
            ("2026-07-16T03:59:59.999999Z", True),
            ("2026-07-16T04:00:00Z", False),
            ("2026-07-16T12:00:00Z", False),
        ])

    @unittest.skipUnless(HAS_AMSTERDAM_IANA, "Europe/Amsterdam IANA tzdata unavailable")
    def test_spring_dst_jump_keeps_local_night_boundary(self):
        self.assert_schedule_times([
            ("2026-03-28T22:59:59Z", False),
            ("2026-03-28T23:00:00Z", True),
            ("2026-03-29T00:59:59Z", True),
            ("2026-03-29T01:00:00Z", True),
            ("2026-03-29T03:59:59Z", True),
            ("2026-03-29T04:00:00Z", False),
        ])

    @unittest.skipUnless(HAS_AMSTERDAM_IANA, "Europe/Amsterdam IANA tzdata unavailable")
    def test_fall_dst_repeated_hour_is_allowed_but_six_is_not(self):
        self.assert_schedule_times([
            ("2026-10-24T21:59:59Z", False),
            ("2026-10-24T22:00:00Z", True),
            ("2026-10-25T00:30:00Z", True),
            ("2026-10-25T01:30:00Z", True),
            ("2026-10-25T04:59:59Z", True),
            ("2026-10-25T05:00:00Z", False),
        ])

    @unittest.skipUnless(HAS_AMSTERDAM_IANA, "Europe/Amsterdam IANA tzdata unavailable")
    def test_omitted_time_uses_current_aware_utc_instant(self):
        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = cls(2026, 7, 15, 22, 0, tzinfo=timezone.utc)
                return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

        with patch.object(watch, "datetime", FrozenDateTime):
            self.assertIs(watch.scheduled_check_allowed("schedule"), True)

    def test_scheduled_naive_datetime_is_rejected(self):
        with patch.object(watch, "ZoneInfo", return_value=timezone.utc):
            with self.assertRaises(watch.WatchError) as raised:
                watch.scheduled_check_allowed("schedule", datetime(2026, 1, 16, 3, 0))
        self.assertEqual(raised.exception.code, "NIGHT_CHECK_TIME_INVALID")

    def test_missing_iana_timezone_fails_closed(self):
        with patch.object(watch, "ZoneInfo", side_effect=ZoneInfoNotFoundError("fixture")):
            with self.assertRaises(watch.WatchError) as raised:
                watch.scheduled_check_allowed("schedule", datetime(2026, 1, 16, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(raised.exception.code, "NIGHT_TIMEZONE_UNAVAILABLE")

    def test_non_schedule_events_bypass_timezone_backend(self):
        for event in ("workflow_dispatch", "push", "workflow_run", "", None):
            with self.subTest(event=event):
                with patch.object(watch, "ZoneInfo", side_effect=AssertionError("timezone lookup forbidden")) as zone:
                    # A manual request is an explicit override even if its optional
                    # time would be invalid for an automatic scheduled request.
                    self.assertIs(watch.scheduled_check_allowed(event, datetime(2026, 1, 16, 12, 0)), True)
                    zone.assert_not_called()

    def test_main_daytime_schedule_defers_before_any_external_work(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "preparation-manifest.json"
            arguments = ["release_watch.py", "--mode", "check", "--config", "not-loaded.json",
                         "--preparation-manifest", str(manifest)]
            output = io.StringIO()
            with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}, clear=True):
                with patch.object(sys, "argv", arguments), redirect_stdout(output):
                    with patch.object(watch, "scheduled_check_allowed", return_value=False), \
                            patch.object(watch, "Http") as http, \
                            patch.object(watch, "load_config") as config, \
                            patch.object(watch, "Store") as store, \
                            patch.object(watch, "classify") as classify, \
                            patch.object(watch, "pushover") as pushover, \
                            patch.object(watch, "write_preparation_manifest") as write_manifest:
                        self.assertEqual(watch.main(), 0)
            text = output.getvalue().strip()
            result = json.loads(text[text.index("{"):])
            self.assertEqual(result["status"], "deferred")
            self.assertEqual(result["reason"], "outside_night_window")
            self.assertEqual(result["window"], "00:00-06:00")
            self.assertEqual(result["timezone"], "Europe/Amsterdam")
            for collaborator in (http, config, store, classify, pushover, write_manifest):
                collaborator.assert_not_called()
            self.assertFalse(manifest.exists())
            self.assertEqual(list(Path(directory).iterdir()), [])


class InstalledBaselineMigrationTests(unittest.TestCase):
    def config(self):
        value = dict(CONFIG, installed_tag="v7.5.1")
        value["installed_baseline_migration"] = {"from_tag": "v7.3.3", "to_tag": "v7.5.1",
            "confirmation_ref": "private-receipt:sha256:" + "a" * 64}
        return value

    def load(self, value, config):
        response = {"content": watch.base64.b64encode(json.dumps(value).encode()).decode(), "sha": "b" * 40}
        http = FakeHttp([(response, {})])
        with patch.dict(os.environ, ENV):
            store = watch.Store(http, config)
            loaded = store.load()
        return loaded, store, http

    def test_confirmed_install_preserves_all_fields_and_cas_sha(self):
        value = state()
        value.update(reviewed={"r": {"fingerprint": "one"}}, outbox={"n": {"status": "sending"}},
            failures={"f": "uncertain"}, preparations={"claim": {"status": "active"}},
            auto_publication_v1={"unknown": {"intent": "keep"}}, future_field=[1, 2, 3])
        expected = dict(value, installed_tag="v7.5.1")
        loaded, store, http = self.load(value, self.config())
        self.assertEqual(loaded, expected)
        self.assertEqual(value["installed_tag"], "v7.3.3")
        self.assertEqual(store.sha, "b" * 40)
        self.assertEqual(len(http.calls), 1)  # GET only, no implicit state write.
        http.responses.append(({"content": {"sha": "c" * 40}}, {}))
        with patch.dict(os.environ, ENV):
            store.save(loaded)
        payload = http.calls[-1][0][3]
        self.assertEqual(payload["sha"], "b" * 40)
        self.assertEqual(json.loads(watch.base64.b64decode(payload["content"])), expected)

    def test_other_baselines_and_unconfirmed_publications_cannot_advance_install(self):
        for tag in ("v7.4.0", "v7.5.2"):
            with self.subTest(tag=tag), self.assertRaises(watch.WatchError):
                self.load(dict(state(), installed_tag=tag), self.config())
        with self.assertRaises(watch.WatchError):
            self.load(state(), dict(CONFIG, installed_tag="v7.5.1"))

    def test_requires_exact_target_and_opaque_confirmation_ref(self):
        for change in ({"to_tag": "v7.5.2"}, {"confirmation_ref": "assistant said approved"},
                       {"from_tag": "v7.6.0"}, {"unexpected": True}):
            config = self.config()
            config["installed_baseline_migration"].update(change)
            with self.subTest(change=change), self.assertRaises(watch.WatchError):
                watch.installed_baseline_migration(config)


if __name__ == "__main__":
    unittest.main()
