# Strict automatic publication

This opt-in path publishes only the adopted narrow policy class. It is separate
from general automatic preparation and from manually reviewed releases. The
checked-in policy and the controller must agree with the owner-pinned policy
digest; absence, mismatch or an unknown result stops mutation.

The setup is supplied as code and configuration. It does not establish that the
GitHub App is installed, keys are provisioned, the feature fixture has passed or
automatic publication is enabled. Keep TELEGRAM_AUTO_PUBLISH_ENABLED=false until
the exact reviewed setup and every mandatory native gate have been verified.

## Accepted release class and evidence

Only official stable 7.5.x patches newer than the current source are eligible.
They must have been published for at least 48 hours; security importance does
not bypass this publication cooldown. The official tag resolves to an exact
commit, metadata/fingerprint must remain current, and the complete source tree
must equal a conflict-free Git merge of the trusted fork base and that upstream
commit. Model repairs, cherry-pick approximations and unrelated edits are outside
this class.

The policy rejects changes to CI/instructions/tests, build/dependency controls,
submodules, update/verifier/signing trust roots, authentication, accounts,
sessions, storage/database migrations and other protected domains. It allows
only its narrow source/resource paths plus the exact upstream version file.
Even an official patch touching a protected domain requires separate review.

Each decision binds repository, policy digest, request/intent identity, exact
base/upstream/source SHA, official-source fingerprint, actual run and attempt,
producer SHA and artifact digest. Required gates are:

1. A real push to codex/candidate/auto-strict-* with the existing source-bound
   admission plan, Linux regressions and actual native Windows validation.
2. Full verification Release packages, checksums and isolated startup, plus
   genuine offline native/Qt fork-feature acceptance using production components.
   A successful compile, source search, extracted model or ten-second startup is
   insufficient for Stories, strict mute, avatar rendering or account isolation.
3. Ordinary protected-source promotion and actual full production build/package
   evidence for that same source, including the selected increasing fork counter.
4. Isolated signing/staging, shipping native signature/feed/envelope verification,
   and the retained old updater/verifier against the new exact signed bytes.
   Both the owner-installed anchor and the last-published anchor must pass.

See [native acceptance](automatic-acceptance.md) for the actual feature and old
verifier contracts. Required evidence that is missing, skipped, expired, failed
or mismatched is a stop, regardless of an overall workflow success label.

## Separate identities and jobs

The read-only controller plan job inspects authenticated facts. Only the trusted
advance job receives a short-lived GitHub App installation token. It performs
one recorded state action and never runs a model, candidate binary or native
test. Native/GUI acceptance runs on isolated hosted verification runners with
public test configuration and no operator or signing key.

Register the App with repository Contents write and Actions read. Both its
registration and minted token must have this ceiling: downscoping a token does
not remove the App's ability to mint a broader token. The App reads Actions
evidence and writes source/state/retained fixtures, but cannot dispatch or rerun
a workflow. In particular, it cannot rerun a historical publisher that predates
the current authorization checks.

Only the trusted advance step receives the job's separate, ephemeral Actions
write GITHUB_TOKEN as TELEGRAM_PUBLICATION_DISPATCH_TOKEN. The controller uses
it only for the fixed publish-fork-update.yml dispatch after recording the exact
request and intent; it never falls back to the App token. GH_TOKEN and
GITHUB_TOKEN in that step remain the Contents write / Actions read App token for
the other operations. The setup probe step receives no dispatch token. Neither
credential is passed to model or native verification jobs.
The fixed-workflow restriction is enforced by trusted controller code; GitHub's
Actions write permission itself is broader than that one dispatch endpoint.

The existing tdesktop-fork-updates signing environment stays separate. Automatic
staging authorization runs before the signing-key step, and the signing helper
checks again before reading the key. Activation reuses the exact staged run and
attempt; it does not sign a replacement payload. The final publication helper
compares the complete staged draft asset digest set, checks the actual copied
signed directory and re-authorizes immediately before the release becomes
public/latest.

The legacy manual publisher requires both github.actor and
github.triggering_actor to be the repository owner before its signing or
publication job can run. A keyless access step and the publication helper also
authenticate that owner dispatch against the actual run. Automatic calls use
the exact machine request/intent instead. Checking both actors matters because
a rerun keeps the original actor's privileges and source/ref.

These are boundaries between jobs and credential purposes, not independent
authorization by two agents or two names. Repository workflow/controller code,
the privileged service and its runner remain trusted. An environment name is
not a separate sandbox, and these checks do not protect against a malicious
owner or a compromised privileged runner. No new signing environment, key
migration or per-release approval is introduced.

The current App token action is pinned to
actions/create-github-app-token@fee1f7d63c2ff003460e3d139729b119787bc349.
Its actual v2 action schema supports app-id, private-key, owner, repositories,
permission-contents: write and permission-actions: read. Default
skip-token-revoke is false; the post action revokes the token. Do not select all
repositories by omitting the
explicit repository input or grant additional token permissions.

GitHub's automatic GITHUB_TOKEN does not start push workflows when it pushes a
branch. The App identity supplies the real push that admission requires. A
workflow_dispatch diagnostic, a green manual check or re-pushing an unchanged
existing ref cannot substitute for that push-triggered exact-source run. No
workflow or branch-protection permission is granted to the App to bypass it.

## One-time owner setup

This section is a reviewable setup recipe, not an instruction to an agent to
create an App, inspect a private key or modify account settings automatically.
The [manifest](../.github/release-operator-app-manifest.json) contains no secrets.
It records App registration defaults; repository selection and environment
restrictions are separate owner-controlled setup steps.

1. Create a private GitHub App owned by the repository owner, using the manifest
   as the registration template (or enter its exact fields in GitHub App
   settings). Homepage: https://github.com/mennya/tdesktop-no-stories. Webhook
   delivery is disabled, with no subscribed events and no OAuth-on-install flow.
   The manifest is not a hosted registration/callback service; do not send a
   registration code or generated key to the repository URL.
   The template name is `mennya Telegram release operator` (32 characters).
   GitHub limits App names to 34 characters and requires global uniqueness; if
   that name is taken, choose another unique name within the limit. The configured
   numeric App ID, rather than its display name, identifies the operator.
2. Grant only repository Contents: read and write and Actions: read-only at App
   registration. Confirm that the installed App also has no Actions write grant;
   changing only the workflow token inputs is insufficient.
   GitHub supplies its mandatory Metadata read permission. Grant no Workflows,
   Administration, Secrets, Environments, organization/account permissions or
   branch-protection bypass. Install with Only selected repositories and select
   only mennya/tdesktop-no-stories. The manifest cannot enforce installation scope.
3. Create environment tdesktop-release-operator. Its deployment branch policy
   must allow only the branch codex/no-stories; add no tag rule or wildcard and
   do not allow every protected branch. Preserve existing repository protections.
   A required per-run reviewer would pause unattended execution; any selected
   environment protection must match the adopted automatic flow.
4. Store the generated App private key only as environment secret
   TDESKTOP_RELEASE_APP_PRIVATE_KEY in tdesktop-release-operator. Enter it through
   the owner's private GitHub secret UI/channel, never chat, Git, an artifact,
   a command argument or a task log. Do not copy it into model/native jobs or the
   signing environment. Set repository variable TDESKTOP_RELEASE_APP_ID to the
   non-secret numeric App ID.
5. From the exact reviewed checkout, calculate the semantic policy digest:

   ~~~text
   python -c "import sys; sys.path.insert(0, '.github/scripts'); from auto_publish_policy import policy_digest; print(policy_digest())"
   ~~~

   Set repository variable TELEGRAM_AUTO_PUBLISH_POLICY_SHA256 to that output.
   It is auto_publish_policy.policy_digest(), not the raw JSON file's SHA256.
   Canonical validation binds policy meaning, not indentation. An adopted policy
   change needs review and a new pinned digest; do not auto-update the variable.
6. Set TELEGRAM_AUTO_PUBLISH_ENABLED=false initially; an unset value does not
   qualify for the setup probe. Keep existing signing
   credentials in tdesktop-fork-updates, with its existing release-ref restriction.
   Provisioning the App does not grant authority to rotate keys or weaken those
   settings. The App itself needs no access to read or manage repository secrets.
7. Verify installation scope, the two App permission grants, environment branch
   restriction, current protected source, semantic digest and all exact native
   receipts before a separately recorded enable action. Run the setup probe below
   while the flag remains false. Do not print secret values while checking their
   presence. A configured key alone is not validation.

The manifest flow can generate credentials while registering an App. If that
flow is used rather than the manual settings UI, its private callback/code
exchange must be arranged separately; this repository supplies no callback
endpoint. No such flow is executed by these files or tests.

## Setup-only operator probe

After the reviewed workflow is on codex/no-stories and the owner has provisioned
the narrowly scoped App, explicitly dispatch Automatic fork publication on that
branch with probe_operator=true and TELEGRAM_AUTO_PUBLISH_ENABLED=false. This
selects the probe instead of the normal plan/advance path. It does not enable
automatic publication, promote a source, load a signing key or dispatch a
publisher.

The probe verifies that its installation token exposes only the target
repository. It creates codex/candidate/operator-probe-<run-id> from the exact
protected source, adding only one fixed Markdown document under
docs/operator-probes/. It constructs Git objects without checking out or
executing candidate code. The resulting real App-authenticated ref creation
must trigger the existing push CI and pass that exact source-bound admission.
This documentation-only probe does not establish full native, package, signing
or publication acceptance.

The CI wait is capped at twelve minutes. A pending result, even if a run was
created, is not successful admission or permission to enable the flow. Retain
operator-probe-<attempt>/operator-probe.json with the source, probe SHA, observed
CI and cleanup state. On success, cleanup deletes only that run's disposable
branch using an atomic exact-SHA lease and verifies its absence. Pending,
changed or uncertain state retains the receipt and branch for read-only
reconciliation; do not blindly repeat the probe or delete a changed branch.

## Night activation, failures and reconciliation

Only feed activation is allowed from 03:00 inclusive to 06:00 exclusive in
Europe/Amsterdam. Staging and verification may finish earlier. Scheduled UTC
wake-ups are best effort; they are not permission to publish. The final helper
checks the current local window again after queues and immediately before the
public feed change. Outside it, the recorded result is deferred, mutated=false,
with no release edit. The next invocation re-collects facts before another
recorded intent; a stale green authorization cannot be replayed.

Bad or unknown evidence stops progression and produces a bounded, deduplicated
failure notice with the exact run link. A timeout or ambiguous write enters
read-only reconciliation against exact refs, run attempts, release assets and
durable intent state. It is not automatically repeated or overwritten. A failed
notification must not manufacture release success or a second publication.

Retained receipts include the source-bound validation plan; actual feature and
startup evidence; production-package evidence; auto-publication-stage with exact
signature/old-client proof; and auto-publication-result for publication or a
no-write deferral. Names include the producer attempt and their digests are
authenticated before use. The controller durably retains required verifier
fixtures before activation so Actions artifact expiry cannot silently remove
the old-client gate. A new published anchor does not silently advance or remove
the owner-installed anchor.

This flow publishes signed release/feed artifacts within the adopted class. It
does not authorize an agent to install or restart Telegram, access a personal
session, log in, send messages or drive the primary PC. Synthetic hosted-native
acceptance does not replace acceptance of a real logged-in personal session.
Updates outside this narrow class follow the ordinary explicit review process.

## Verification and official references

test_auto_publish_workflows.py checks App registration and token scope, separate
dispatch credentials, setup-probe isolation, both manual actors, real push/full
package wiring, pre-key authorization, final helper gates and immutable artifact
contracts without a token, network, model or native process. Policy/controller
and native-driver tests cover their own semantics. Passing local contracts is
not a claim that the App or remote flow is enabled, and actual native receipts
remain mandatory before publication.

- [Pinned token-action schema](https://github.com/actions/create-github-app-token/blob/fee1f7d63c2ff003460e3d139729b119787bc349/action.yml).
- [GitHub App manifest fields](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest).
- [GITHUB_TOKEN lifetime, scope and event restrictions](https://docs.github.com/en/actions/concepts/security/github_token).
- [Rerun actor privileges and original source/ref](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs).
- [Dispatch permission requirements](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event) and [rerun permission requirements](https://docs.github.com/en/rest/actions/workflow-runs#re-run-a-workflow).
- [Environment deployment branch restrictions](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#deployment-branches-and-tags).
