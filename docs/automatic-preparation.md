# Automatic update preparation

Release Watch remains the single scheduled upstream detector. After a completed
default-branch check, **Prepare fork update** can prepare a source candidate and
request Windows verification. Its scheduled source check targets 03:00
Europe/Amsterdam (Netherlands) and runs only during the 00:00-06:00 local start
window. A late daytime scheduled check is deferred to the next night. Manual
operator checks can run immediately. The night guard controls the Watch start;
downstream preparation/builds may start or finish later due to GitHub queues.
See [Watch operation](release-watch.md).

It never advances `codex/no-stories`, calls the
signed publisher, changes the installed baseline or installs an update.

## Selection and state

The checked-in source version in `Telegram/build/version` is the preparation
baseline. The owner-confirmed installed tag remains the notification baseline;
the two values must not be conflated.

Only complete, current official stable release information that the existing
Watch detector classified as important is eligible. Ordinary releases wait
48 hours after official publication. Explicit security signals in the release
information can bypass that wait, but never bypass verification. A separate
advisory still indicates potential relevance; it does not prove that the local
build is affected or identify a safe replacement without evidence.

Preparation observations are persisted separately from the notification ledger.
Pushover delivery failure cannot erase an eligible decision. A fresh manifest
must still match the current official source fingerprint and release base;
changed, withdrawn, missing or incomplete information cannot reuse an old
decision. Candidate identity binds the tag, exact upstream SHA, source
fingerprint and exact fork base SHA.

An existing deterministic candidate branch prevents another model run for the
same identity. Its existence does not establish that Windows checks passed.
Ambiguous branch-write or dispatch results stop for read-only reconciliation;
the automation does not blindly repeat the write or overwrite an existing ref.

A separate trusted job saves a durable attempt claim before invoking Codex.
That exact identity is not automatically retried after failure, cancellation or
an uncertain result, including when no branch was created. A changed source
fingerprint or fork base is a new identity; repeating an unchanged failed
attempt requires an explicit operator decision after reviewing its receipt.
Manual `prepare` mode respects this claim and is not a retry bypass.

## Execution and credentials

Set repository variable `TELEGRAM_AUTO_PREPARE_ENABLED` to `true` only after
validating the workflow. Leaving it unset or setting it to `false` disables
automatic preparation. The workflow's manual `plan` mode inspects a trusted
Watch run without starting Codex; `prepare` explicitly requests a candidate;
`probe` makes one small Codex access check. A manual run can select an exact
Watch run ID, which must still belong to the current release base and expected
repository/workflow/event.

The Linux agent runs in a reusable workflow that receives only the explicitly
forwarded OpenAI key. It uses the pinned Codex Action's proxy and has only
repository read access. Telegram API, Pushover and update-signing credentials
are not forwarded. It runs in the workspace sandbox for at
most 30 minutes and is instructed to attempt at most two repair rounds. Its
repository Git metadata remains read-only. Source/API usage depends on the
configured OpenAI project; the job timeout is a runtime limit, not a monetary
spending cap. No larger or paid runner is selected by this workflow.

The manual access probe is designed to test actual Git-metadata write denial:
it attempts to create one uniquely named empty sentinel beside the Git index.
Only a permission/read-only-filesystem denial counts; an unexpectedly created
sentinel is removed and the probe fails. It also verifies the index digest is
unchanged and records both results in the retained probe JSON. Local contract
tests do not establish that this hosted runtime probe has already passed;
verify its actual run receipt before enabling automatic preparation.

The agent exports a bounded worktree delta inside its writable checkout. Before
upload, a trusted controller outside that checkout opens the expected input
without following links, requires a regular file, bounds its bytes and validates
the archive against the trusted request. It seals a checked copy in a sibling
directory outside the model's writable roots. Probe JSON is validated against
an exact schema and reconstructed there before upload. Both model modes use the
candidate checkout as their writable workspace; preflight rejects overlap with
trusted code, sealed output or workflow-command files.

A separate job without the model key validates the sealed archive and constructs a
canonical patch in a fresh checkout. The recorder independently validates that
patch in another fresh checkout before creating only a
`codex/candidate/auto-*` branch. It applies source changes to the Git index and
does not execute candidate code while holding repository write permission.

CI, instruction, credential, fork regression/publication controls and the update
trust root remain identical to the trusted base. Ordinary upstream build/docs
changes and existing submodule updates must match the pinned official upstream.
New dependencies, protected changes, unsupported paths or unresolved conflicts
require review rather than weaker checks.

## Verification output

The recorder dispatches only `No Stories Windows x64`, with
`build_kind=verification` and `verification_packages=true`. The candidate uses
public test API configuration. Both candidate Linux regressions and Windows
execution run in a separate reusable workflow with no secrets map, no secret
inheritance and no environment. Its automatic GitHub token is read-only.
Production execution is a different job bound to the protected release ref;
its mode and credential expressions come from immutable workflow inputs rather
than environment values writable by candidate programs.

Candidate runs restore existing dependency caches, including the protected
default-branch caches, and never save branch-scoped copies. Those copies compete
for the repository's cache quota. Reviewed protected-release production builds
refresh the default caches; a candidate with new dependency inputs may rebuild
them on repeated checks until the reviewed inputs reach production. Cache limits
are unchanged; no paid limit increase is enabled.

The candidate runs the existing regression/native checks,
builds the full Release, and produces separately named verification packages
and startup evidence. It does not create a signed update envelope or successor
production package and cannot be selected by the production publisher.

The startup smoke verifies checksums, source/build identity, AMD64 payloads,
portable isolation and ten seconds of process survival on a fresh Windows
GitHub-hosted runner. It does not log in, send messages, import sessions or
establish interactive feature acceptance. Logged-in checks for Stories, strict
mute, avatars, account isolation and other personal features remain explicit
acceptance items; use the documented dedicated VM route when needed.

Verification packages are test artifacts, not daily-client releases. Candidate
packages/evidence are retained for 14 days; source requests/deltas/patches for
30 days; claim and recorder receipts for 90 days. Follow the exact linked run, attempt and
SHA. A diagnostic result or retained branch is not production admission.
The required contexts `regression-models` and `Windows validation` stay in place;
admission additionally checks the exact qualified candidate compiler/regression
job names, source plan and source SHA.

Fixed Russian Pushover notices report preparation failures and completed
diagnostics through the existing notification ledger. A successful notice
requires actual regression, Windows compiler, packaging and startup steps in
that exact run attempt; overall workflow success or a skipped compiler is not
enough. Notices retain the GUI/account acceptance limit and owner-confirmation
requirement. Notification API acceptance does not prove a device displayed it;
an uncertain delivery is preserved and is not automatically sent again.

## Owner-confirmed release

Publication still needs an explicit owner instruction identifying the candidate.
An update alert, successful checks or permission to configure this automation is
not that instruction. Pushover links to the exact verification run; it has no
approval button and does not create a chat message. Return to this chat with
that link and an explicit instruction, for example "Publish this candidate",
or name the version and candidate SHA. One confirmation applies to that exact
candidate, while later candidates need their own confirmation.

After confirmation, review the complete current diff and
remaining acceptance limits, then use the existing protected release procedure.

GitHub's automatic token does not start push workflows when it creates a branch.
Therefore this automation's manual diagnostic dispatch cannot satisfy the
existing push-triggered admission contract. Using the established operator
authentication, push the reviewed exact commit to a new candidate branch, wait
for its real push CI and retained validation plan, and only then use ordinary
promotion. Pushing the same commit to an unchanged existing branch is a no-op
and does not start that CI.

The production build and isolated signed publisher remain separate operations.
Do not grant the preparation agent their credentials or weaken their checks.
Respect any outstanding bootstrap transition: the 7.5.1 helper component needs
the compatible fork installer before an older client can use the new payload.
Preparing a new source base does not prove that the owner installed that
bootstrap and does not authorize switching the discovery feed.
See [build admission](building-no-stories.md) and
[signed publication and recovery](auto-updates.md).
