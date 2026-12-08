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

| Area | Required behavior with actual production components | Current evidence |
| --- | --- | --- |
| Stories | A synthetic account with story data has no story strip, add-story control, story avatar ring or story context entry in dialogs/profile/menu; normal avatar and live-stream actions still work. | No actual application fixture. `test_stories_content` tests upstream story ordering; it does not prove hiding. |
| Strict mute | Toggle through the real menu; new incoming synthetic message/mention/reaction/call produces no toast, sound, badge or reorder. Raw unread state remains unchanged; unmuting restores normal attention. | Extracted shipping methods execute with mocked dependencies; no Qt/native notification integration. |
| Avatars | Actual chat/profile/menu widgets show initials for a person's remote photo and show an explicit personal photo; same-ID replace/remove, late download and warm-cache transitions do not leak old pixels. Exempt self/bot/service/group photos still render. | Avatar model uses synthetic `QImage`, `PeerData` and session; no actual painting/widget evidence. |
| Account isolation | Two synthetic accounts with the same peer ID keep strict-mute settings and personal-photo/cache state separate; switching accounts and restarting preserves each account's own policy, with no cross-account pixels or settings. | No actual two-account/Storage::Account fixture. |

The current full Release build and isolated package startup remain useful separate
gates. They cannot fill these feature rows.

### Concrete missing test seam

`Dialogs::Widget` constructs its story list using
`Core::ForkSettings::kStoriesEnabled`, but also constructs `InnerWidget`, session
filters and real data/story subscriptions. `Ui::UserpicButton` needs real
`PeerData`/`Data::Session`, and its session-driven form needs
`Window::SessionController`. `Main::StrictMute` reads encrypted account preferences
through `Main::Session::local()` during construction. `Main::Session` constructs
`ApiWrap`, MTProto download/upload, storage/data and other account subsystems;
there is no offline synthetic-account constructor or fixture in this tree.

The next implementation is a test-only no-network Account/Session factory using
temporary account-local storage, synthetic peers/histories/photos and the actual
Qt dialogs/profile/menu widgets. It must drive real widgets/events, assert visible
state/rendered pixels and side-effect sinks, and exercise two accounts and restart.
It must use the shipping production paths, without replacing them with miniature
widget implementations or treating source searches as acceptance. Compile the
fixture on the isolated Windows runner and require it as a distinct exact-source
gate. Any test-only entry point must be absent from production binaries.

A VM GUI alternative also needs a verified dedicated task context, current GUI
capability/application permissions and an isolated synthetic test profile. SSH
reachability and historical GUI receipts establish none of those current facts.
The primary PC and personal Telegram profiles are outside this acceptance path.

**Activation remains blocked until this genuine feature fixture passes.** Do not
replace it with a fixed green status, manually supplied proof field or empty-profile
intro-screen smoke test.
