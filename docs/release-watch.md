# Important Telegram release monitoring

[Telegram Release Watch](https://github.com/mennya/tdesktop-no-stories/actions/workflows/release-watch.yml)
targets a nightly start on GitHub-hosted Ubuntu at **03:00 Europe/Amsterdam**,
the owner's Netherlands time zone, including daylight saving time changes.
The owner's PC and MS-01 do not need to be running. GitHub may delay or
occasionally drop scheduled jobs; this is a daily advisory check, not a
guaranteed-time security feed.

Scheduled checks start only between 00:00 (inclusive) and 06:00 (exclusive)
in Europe/Amsterdam. A scheduled job delayed outside that window reports
`outside_night_window` and exits without source/model calls, notifications,
state changes or a preparation manifest. It waits for the next scheduled night;
there is no daytime catch-up. Manual `check` and `test` runs are explicit operator
overrides. The guard applies to the start of Watch. Candidate preparation
follows its completion; downstream preparation and builds may start or finish
later when GitHub queues them. They are not cancelled at 06:00.

## Sources and decisions

The monitor reads official stable
[releases](https://github.com/telegramdesktop/tdesktop/releases), the
[changelog](https://telegramdesktop.github.io/tdesktop/changelog/) and published
[security advisories](https://github.com/telegramdesktop/tdesktop/security/advisories).
It checks versions since the installed baseline, including edited release
information. Prereleases are excluded. Missing sources and parser errors fail
the run rather than imply that there are no updates.

Stable version identity uses numeric major/minor/patch values: v7.4.0 on
GitHub and v7.4 in the changelog match. Release tags, URLs and notification-state
identities stay unchanged. Genuinely absent or conflicting notes still report
an incomplete check; the collector keeps usable positive security evidence.

New or changed information is classified using `gpt-6-luna` through the OpenAI
Responses API. Public source text is treated as data, without tools or code
execution. Requests disable response storage and use a strict JSON schema,
bounded input and output, and at most six model calls per normal run. Unchanged
information incurs no model call. Explicit security signals and published
advisories bypass model filtering; an advisory is not proof that the installed
version is affected. No published advisory does not prove the absence of flaws.

Pushover receives concise Russian notices for security/privacy fixes, data loss,
serious Windows crashes, login/compatibility issues and substantial ordinary
messaging/calling changes. Cosmetic, Stories-only and unspecified minor fixes
stay quiet. The monitor persists eligible source decisions in a separate
preparation ledger and uploads a manifest bound to that exact run attempt.
When enabled, [automatic preparation](automatic-preparation.md) consumes this
manifest in a separate workflow, prepares a candidate and requests verification.
The general preparation path remains owner-confirmed. The separate opt-in
[strict publication path](automatic-publication.md) can publish its adopted
class after all machine gates pass; model-prepared candidates do not enter it.
The installed baseline changes only after the owner confirms installation.

The adopted installed baseline is 7.5.1 (owner-confirmed fork build 40011).
An explicit 7.3.3-to-7.5.1 migration carries an opaque private confirmation
receipt. Loading old state changes only its installed tag in memory, retaining
all review/outbox/preparation/publication fields and the original CAS SHA.
The next normal save persists that fact. Unknown or future mismatches still
fail; automatic publication never advances the installed baseline.

## Credentials and state

Set these repository Actions secrets; never put their values in Git, logs,
workflow inputs or chat:

- `OPENAI_API_KEY`: dedicated OpenAI project key with model/Responses access.
- `PUSHOVER_APP_TOKEN`: dedicated Telegram Release Watch application token.
- `PUSHOVER_USER_KEY`: the owner's Pushover user key.

Optional repository variable `PUSHOVER_DEVICE` selects a device. If omitted,
Pushover sends to all active devices on that account. The workflow's ephemeral
`GITHUB_TOKEN` authenticates upstream release/advisory API reads and writes
state; no personal access token is required. Public changelog requests do not
receive this token. Telegram build credentials are not passed to this workflow.

`.github/release-watch-config.json` records the owner-confirmed installed tag
and build commit. `state.json` on the separate `codex/release-watch-state` branch
records source fingerprints, notification outcomes and check health. This is
public operational metadata and contains no credentials or Telegram account
data. Daily checkpoints retain meaningful repository activity. GitHub can
disable public-repository schedules after 60 days without activity; inspect the
workflow's enabled state when investigating missing checks.

## Verification and operation

Use **Run workflow**, branch `codex/no-stories`:

- `mode=test` makes two small live model classifications and sends one clearly
  marked test notification. It does not alter the release ledger.
- `mode=check` checks real sources and saves state. A repeated unchanged check
  should report zero model calls and zero notifications.

A manual run on a feature branch runs the unit tests and a read-only check of
upstream release/advisory API access using that run's automatic GitHub token.
It reports success and rate-limit metadata, without reading production secrets,
calling the model, sending Pushover notifications or updating monitor state.
Use this probe when investigating `GITHUB_RELEASES_HTTP_403` or
`GITHUB_ADVISORIES_HTTP_403`; the normal default-branch check remains the final
end-to-end verification.

Pushover API acceptance confirms the service accepted a message, not that a
particular device displayed it. Confirm initial device receipt separately.
The job summary contains counts; failed jobs contain sanitized error codes.

The notification ledger records intent before sending and acceptance afterward.
An ambiguous network result is retained as `sending` or `unknown` and is not
automatically resent. Inspect the matching message in Pushover and the Actions
run before changing that exact ledger entry to `sent` or `rejected`. A known
rejection can be retried after its cause is corrected. Do not delete all state
to retry one message: that can repeat old notifications. Repeated check errors
are deduplicated; inspect failed Actions runs if Pushover itself is unavailable.

After the owner confirms installing a newer reviewed fork build, deliberately
update the installed tag/commit in configuration and the matching installed tag
in state. Do not advance the baseline merely because an upstream release or
build exists. Keep the notification history.

Disable this workflow to stop monitoring. The previous local Codex monitor
should remain paused after successful migration. Re-enable it only as an
explicit fallback, to avoid duplicate notices.

Run local checks with Python 3.12 or newer:

```sh
python3 -m unittest discover -s .github/scripts -p 'test_release_watch.py' -v
```

Every candidate push receives the required admission checks, including changes
limited to the four Watch files or Markdown documentation. These changes run
workflow linting, validation of the actual Watch configuration, and Watch and
admission regression tests on Linux. The Windows compiler job is skipped, and
an automatic release-branch push creates no client packages.

The required check named Windows validation is an admission gate: it verifies
the exact source classification and requires the actual compiler job whenever
native inputs changed. A retained validation plan binds the base commit, head
commit and real candidate run. Publication rechecks that plan and the current
release base. Use the ordinary promotion command in
[build instructions](building-no-stories.md); a manual Windows dispatch remains
diagnostic and does not replace push-triggered admission.

Client, updater, build, CI-policy and unrecognized changes retain native checks.
Changing a Watch file into a symlink or renaming a native file into documentation
also requires them. Manual dispatch of the Windows workflow explicitly requests
native validation even at a Watch-only head.
