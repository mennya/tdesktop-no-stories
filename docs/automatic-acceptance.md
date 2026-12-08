# Strict automatic publication: acceptance evidence

Automatic publication needs all mandatory gates for the exact production source,
workflow run and attempt. Unknown, skipped, expired, missing or mismatched evidence
stops publication. A compiler success, extracted-function model, a process staying
alive or a hand-written `passed` field does not prove feature acceptance.

## Installed-client compatibility

`.github/installed-update-baseline.json` pins the owner-confirmed installed client
and last public release separately. Initially both are Telegram 7.5.1 build 40011,
source `c559c0ce9bb97c00c8318d1f702ef08914969cf5`, production run 47673254724.
The original owner confirmation is referenced in the baseline. This confirms
update/restart and preservation of login/settings; it does not certify every fork
feature or future updates.

The production run's static Windows native verifier is retained as a dedicated
`autopublish-compatibility-*` **prerelease**, with `make_latest=false`. It must never
replace the client feed or a normal release. Its ZIP SHA256 and every inner file's
name, size and SHA256 are pinned. The durable copy survives Actions artifact
expiry. A new copy with a different digest requires a new trusted baseline.

The helper `Telegram/build/no-stories/verify_installed_compatibility.py`:

1. Requires an isolated GitHub-hosted Windows runner before executing anything.
2. Checks that public `latest` still matches the trusted last-published anchor.
3. Checks that the proposed signed production payload is newer than every anchor.
4. Verifies each old verifier's exact protected production source/run and durable
   archive/inner file pins.
5. Runs each old verifier against the **new signed payload** using private empty
   profile/TEMP directories and an environment without tokens or signing keys.
6. Requires the pinned verifier's full native check count, zero failures and exit
   code zero; binds the receipt to the new source commit and feed SHA256.

The native checks authenticate the feed and update envelope against the old trust
root, decompress/extract with the old implementation and verify payload identity
and executable hashes. This catches changes such as a new packaged component that
the installed updater cannot extract. It does not install or launch Telegram.

After a publication, the trusted controller must retain its exact production
verifier durably and add the new published anchor to trusted baseline state before
the next automatic publication. Keep the owner-installed anchor until an actual
owner confirmation changes it. Older anchors must not silently disappear: clients
can skip versions. A stale public-release pointer blocks further publication.
Candidate code and model output cannot edit this baseline or mint acceptance.

Example in the trusted, keyless Windows verification job:

```text
python Telegram/build/no-stories/verify_installed_compatibility.py --baseline trusted-baseline.json --directory signed-release --commit FULL40 --output installed-compatibility.json
```

The workflow must upload this exact receipt and independently bind its producer,
run/attempt, source SHA, baseline digest and signed-feed digest before publication.
The helper's unit tests verify controller containment, not native compatibility.
An actual pinned Windows execution is still required.

## Mandatory fork-feature acceptance

The following actual Qt/application behavior is required. Test data must be
synthetic, with isolated account storage and no production account, private chat,
real message, phone login or server mutation.

| Area | Required behavior with actual production components | Implementation and required proof |
| --- | --- | --- |
| Stories | A synthetic account with story data has no story strip, add-story control, story avatar ring or story context entry in dialogs/profile/menu; normal avatar and live-stream actions still work. | Real MTP Stories/GroupCall data, Dialogs/Profile/menu controls, raster outlines and Qt click routes. Require the complete exact-run native receipt; upstream story-ordering tests are separate. |
| Strict mute | Toggle through the real menu; new incoming synthetic message/mention/reaction/call produces no toast, sound, badge or reorder. Raw unread state remains unchanged; unmuting restores normal attention. | Real menu/confirmation, unread/mention providers, ordering, notification scheduler, Calls::Instance/Call/Panel and waiting-track/sound decisions. Require all native checks and positive controls. |
| Avatars | Actual chat/profile/menu widgets show initials for a person's remote photo and show an explicit personal photo; same-ID replace/remove, late download and warm-cache transitions do not leak old pixels. Exempt self/bot/service/group photos still render. | Actual PeerData/UserData providers, Qt painting and controller-backed UserpicButton roles, exemptions, obsolete-completion and cross-account poisoned-cache checks. Source/model checks cannot replace the executed pixel assertions. |
| Account isolation | Two synthetic accounts with the same peer ID keep strict-mute settings and personal-photo/cache state separate; switching accounts and restarting preserves each account's own policy, with no cross-account pixels or settings. | Two real Test-environment Accounts/Sessions and Storage::Account; a second process must observe stored policies. Require seed, restart and forced-failure rejection evidence. |

The current full Release build and isolated package startup remain useful separate
gates. They cannot fill these feature rows.

### Native implementation and acceptance contract

The existing integration harness lives in `Telegram/SourceFiles/test/` (singular).
It already has application startup hooks, a Runner, real Qt widget discovery,
actual confirmation-button input, disposable-copy markers and completion logs.
The fork's conditional scenario reuses these facilities; no second application
startup hook or miniature replacement widget was introduced. The ordinary
`test_scenario.cpp` remains a no-op unless the fork feature option is enabled.

The native fixture is in `SourceFiles/tests/fork_feature_acceptance.cpp` and
`fork_story_acceptance.cpp`. It creates real
Test-environment Account/Session objects with synthetic users and peers via the
existing public Account API. It uses real account-local storage, real data
providers and actual Qt widgets. Avatar checks compare expected initials and
placement in the actual chat top bar, profile and peer-menu confirmation avatar.
A native pixel-oracle control must accept a real initials frame and reject both a
uniform blank image and a deliberately displaced frame. Before restart checks
recreate any state, they restore ordinary recent-peer metadata and read each
account's actual image-cache database; contrasting personal/remote photo state
and cache bytes must remain separate after switching and relaunch.
The call checks feed synthetic incoming updates
through the real Calls::Instance/Call/Panel route; guarded test-only observation
and event seams expose waiting-track/sound decisions and feed ordinary call state
transitions without connecting a call or requesting a microphone/camera.

The dedicated CMake option `TDESKTOP_FORK_FEATURE_ACCEPTANCE` defaults OFF and
requires Windows, test credentials, the Release harness and LTO disabled. Configure
verification with `FORK_FEATURE_ACCEPTANCE=true`; production configuration refuses
this setting. The existing `Telegram` Release target embeds an exact Git source
SHA and a test-only marker only in that test configuration.

The trusted driver `Telegram/build/no-stories/check_feature_acceptance.py` refuses
the primary PC before network, firewall or process operations. On the hosted runner
it copies the test-only executable and DLL/RCC dependencies into fresh owned
portable profiles, never an account profile. It installs and reads back outbound
block rules for those exact executable paths, checks the firewall service/profiles,
and compares successful parent TCP controls against an actual denied child TCP
probe before synthetic data is created. Children receive private profile/TEMP
paths and no token or signing key. Seed/restart share one disposable portable
profile; a forced-failure phase uses a different empty profile. Cleanup removes
only those task-owned rules and the validated owned task directory.

Each phase must produce its complete native matrix and TEST_COMPLETE, with no
N/A/skipped cases. Positive phases require zero failures. The forced-failure phase
must fail solely on its explicit tripwire. The wrapper binds native compiled-source
SHA, producer run/attempt/workflow SHA and unchanged executable hashes. It retains
only small derived receipts, not profiles or raw logs. The aggregate publishes
five feature-case results and the actual controls for story-widget presence,
unmuted attention, personal-photo pixels and failed-receipt rejection. It does not
invent a separate mutation control for every aggregate feature.

CLI in the trusted Windows verification job:

```text
python Telegram/build/no-stories/check_feature_acceptance.py --executable out/Release/Telegram.exe --expected-commit FULL40 --output feature-evidence/fork-feature-acceptance.json --launch
```

Source presence never establishes acceptance. Every mandatory row above must
pass genuine hosted compilation and execution for the exact candidate. The
receipt must include actual story data, profile/menu/ring/add-story behavior,
mention/call/avatar variants and account restart; a narrower control cannot
silently stand in for the whole matrix. Native checks observe real component
state, pixels and side-effect decisions. They do not measure acoustic output,
record Windows toast rendering, connect a real call, request a microphone/camera
or establish live media playback. No production account or server behavior is
claimed. Automatic publication remains fail closed until every required feature
and compatibility gate passes for the exact source. The Actions receipts, rather
than this document or a controller unit-test result, establish that outcome.
