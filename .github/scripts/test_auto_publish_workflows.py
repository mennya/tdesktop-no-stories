"""Offline security contracts for strict automatic publication wiring.

No model, native executable, candidate checkout, token, network or remote action
is used. Mutation cases check that a future workflow edit cannot silently put
execution next to operator credentials or remove the final publication gate.
"""

import ast
import json
from pathlib import Path
import re
from types import SimpleNamespace
import unittest


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
APP_ACTION = "actions/create-github-app-token@fee1f7d63c2ff003460e3d139729b119787bc349"
REPOSITORY = "mennya/tdesktop-no-stories"


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def job(text, name):
    match = re.search(r"(?ms)^  " + re.escape(name) + r":\n(.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)", text)
    if not match:
        raise AssertionError("Required boundary job missing: " + name)
    return match.group(1)


def steps(text):
    markers = list(re.finditer(r"(?m)^      - ", text))
    return [text[item.start():markers[index + 1].start() if index + 1 < len(markers) else len(text)]
            for index, item in enumerate(markers)]


def one_step(text, fragment):
    matches = [step for step in steps(text) if fragment in step]
    if len(matches) != 1:
        raise AssertionError("Expected one boundary step for " + fragment)
    return matches[0]


def operator_findings(text):
    findings = []
    plan, advance = job(text, "plan"), job(text, "advance")
    if ("github.ref == 'refs/heads/codex/no-stories'" not in plan
            or "vars.TELEGRAM_AUTO_PUBLISH_ENABLED == 'true'" not in plan
            or "github.repository == 'mennya/tdesktop-no-stories'" not in plan):
        findings.append("immutable_entry_gate")
    if "secrets." in plan or "environment:" in plan or "auto_publish_controller.py plan" not in plan:
        findings.append("plan_must_be_keyless")
    if "environment: tdesktop-release-operator" not in advance:
        findings.append("operator_environment")
    if "needs: plan" not in advance or "needs.plan.outputs.status" not in advance:
        findings.append("readonly_plan_before_operator")
    token = one_step(advance, "uses: " + APP_ACTION)
    expected = {"app-id": "${{ vars.TDESKTOP_RELEASE_APP_ID }}",
                "private-key": "${{ secrets.TDESKTOP_RELEASE_APP_PRIVATE_KEY }}",
                "owner": "mennya", "repositories": "tdesktop-no-stories",
                "permission-contents": "write", "permission-actions": "write"}
    actual = dict(re.findall(r"(?m)^          ([a-z-]+): (.+)$", token))
    if actual != expected:
        findings.append("repository_only_token_inputs")
    if re.search(r"openai/codex|TBuild|--launch|(?:build|configure)\.py|\.exe(?:\s|$)", advance):
        findings.append("no_model_or_native_with_operator")
    if "TDESKTOP_UPDATE_SIGNING_KEY" in text or "secrets: inherit" in text:
        findings.append("no_signing_or_secret_inheritance")
    if "auto_publish_controller.py advance" not in advance:
        findings.append("trusted_controller_only")
    if "persist-credentials: false" not in plan or "persist-credentials: false" not in advance:
        findings.append("no_checkout_credential_persistence")
    return findings


def activation_findings(source):
    tree = ast.parse(source)
    publish = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "publish")
    branches = [node for node in ast.walk(publish) if isinstance(node, ast.If)
                and 'activate-existing' in ast.unparse(node.test)
                and any(isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)
                        and item.func.attr == "run" and item.args
                        and isinstance(item.args[0], ast.List)
                        and [value.value for value in item.args[0].elts[:3]
                             if isinstance(value, ast.Constant)] == ["gh", "release", "edit"]
                        for item in ast.walk(node))]
    if len(branches) != 1:
        return ["single_activation_branch"]
    branch = branches[0]
    edits = [node for node in ast.walk(branch) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute) and node.func.attr == "run"
             and node.args and isinstance(node.args[0], ast.List)
             and [value.value for value in node.args[0].elts[:3] if isinstance(value, ast.Constant)]
             == ["gh", "release", "edit"]]
    gates = [node for node in ast.walk(branch) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "authorize_automatic"
             and len(node.args) == 2 and isinstance(node.args[0], ast.Constant)
             and node.args[0].value == "activate" and ast.unparse(node.args[1]) == "args.directory"]
    findings = []
    if len(edits) != 1 or len(gates) != 1 or gates[0].lineno >= edits[0].lineno:
        findings.append("fresh_final_gate_with_exact_signed_directory")
    deferrals = [node for node in branch.body if isinstance(node, ast.If)
                 and "publication_allowed" in ast.unparse(node.test)
                 and any(isinstance(item, ast.Return) for item in node.body)
                 and 'automatic_result(args, \'deferred\')' in ast.unparse(node)]
    if (not deferrals or not edits or deferrals[0].lineno >= edits[0].lineno
            or "mutated=False" not in ast.unparse(deferrals[0])):
        findings.append("deferred_means_no_release_edit")
    checks = [node for node in branch.body if isinstance(node, ast.If)
              and ast.unparse(node.test) == "actual != expected"
              and any(isinstance(item, ast.Raise) for item in node.body)]
    if not checks or not gates or checks[0].lineno >= gates[0].lineno:
        findings.append("immutable_existing_asset_digest_set")
    return findings


class WorkflowIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.controller = read(".github/workflows/auto-publish-fork-update.yml")
        cls.publisher = read(".github/workflows/publish-fork-update.yml")
        cls.windows = read(".github/workflows/no-stories-windows.yml")
        cls.candidate = read(".github/workflows/no-stories-candidate.yml")
        cls.helper = read("Telegram/build/no-stories/publish_update.py")

    def test_operator_contract(self):
        self.assertEqual(operator_findings(self.controller), [])
        top = self.controller.split("\npermissions:\n", 1)[1].split("\nconcurrency:", 1)[0]
        self.assertEqual({line.strip() for line in top.splitlines() if line.strip()},
                         {"contents: read", "actions: read"})

    def test_scope_and_execution_mutations_are_rejected(self):
        mutations = [self.controller.replace("repositories: tdesktop-no-stories", "repositories: other"),
                     self.controller.replace("permission-actions: write", "permission-actions: write\n          permission-workflows: write"),
                     self.controller.replace("auto_publish_controller.py advance", "build.py --launch"),
                     self.controller.replace("environment: tdesktop-release-operator", "environment: tdesktop-fork-updates"),
                     self.controller.replace("github.ref == 'refs/heads/codex/no-stories'", "env.PIPELINE == 'production'")]
        for value in mutations:
            with self.subTest(mutation=value[-120:]):
                self.assertTrue(operator_findings(value))

    def test_app_key_is_absent_from_model_native_and_signer(self):
        for name in (".github/workflows/prepare-codex-agent.yml", ".github/workflows/no-stories-candidate.yml",
                     ".github/workflows/publish-fork-update.yml"):
            text = read(name)
            self.assertNotIn("TDESKTOP_RELEASE_APP_PRIVATE_KEY", text)
            self.assertNotIn("create-github-app-token@", text)
        self.assertNotIn("secrets: inherit", self.controller)

    def test_strict_candidate_uses_actual_push_and_full_package_path(self):
        caller = job(self.windows, "candidate-checks")
        self.assertIn("github.event_name == 'push'", caller)
        self.assertIn("startsWith(github.ref, 'refs/heads/codex/candidate/auto-strict-')", caller)
        self.assertIn("verification_packages:", caller)
        self.assertNotIn("secrets:", caller.split("# No secrets", 1)[0])
        for fragment in ("name: Build Windows x64 Release", "package.py --output artifacts", "check_verification_startup.py",
                         "check_feature_acceptance.py"):
            selected = one_step(job(self.candidate, "windows"), fragment)
            self.assertIn("if: inputs.verification_packages", selected)

    def test_native_feature_receipt_is_distinct_from_startup_and_packages(self):
        windows = job(self.candidate, "windows")
        feature = one_step(windows, "check_feature_acceptance.py")
        self.assertIn("--launch", feature)
        self.assertIn("--expected-commit $env:EXPECTED_SOURCE", feature)
        self.assertIn("--output feature-evidence/fork-feature-acceptance.json", feature)
        upload = one_step(windows, "path: feature-evidence/fork-feature-acceptance.json")
        self.assertIn("fork-feature-acceptance-${{ github.run_number }}-${{ github.run_attempt }}", upload)
        self.assertIn("retention-days: 90", upload)
        self.assertNotIn("secrets.", windows)
        self.assertNotIn("environment:", windows)

    def test_automatic_stage_authorization_precedes_signing_key_step(self):
        sign = job(self.publisher, "sign")
        authorize = one_step(sign, "auto_publish_controller.py authorize")
        key_step = one_step(sign, "secrets.TDESKTOP_UPDATE_SIGNING_KEY")
        self.assertLess(sign.index(authorize), sign.index(key_step))
        self.assertIn("--phase stage", authorize)
        self.assertIn("--request-id", authorize)
        self.assertIn("--intent-id", authorize)
        self.assertNotIn("secrets.", authorize)
        self.assertIn("inputs.auto_request_id != ''", authorize)
        self.assertIn("inputs.mode != 'activate-existing'", key_step)
        self.assertIn("environment: tdesktop-fork-updates", sign)
        prepare = next(node for node in ast.parse(self.helper).body
                       if isinstance(node, ast.FunctionDef) and node.name == "prepare")
        self.assertEqual(ast.unparse(prepare.body[0]), "authorize_automatic('stage')")

    def test_activation_reuses_exact_stage_attempt_without_resigning(self):
        restore = one_step(job(self.publisher, "sign"), "publish_update.py staged")
        self.assertIn("inputs.mode == 'activate-existing'", restore)
        self.assertIn("--stage-run", restore)
        self.assertIn("--stage-attempt", restore)
        self.assertNotIn("secrets.", restore)
        self.assertIn("--signed-directory", self.helper)

    def test_final_helper_checks_gate_asset_identity_and_no_write_deferral(self):
        self.assertEqual(activation_findings(self.helper), [])

    def test_removing_last_gate_or_asset_identity_is_detected(self):
        for value in (self.helper.replace('decision = authorize_automatic("activate", args.directory)',
                                          'decision = {"publication_allowed": True}'),
                      self.helper.replace("if actual != expected:", "if False:"),
                      self.helper.replace('automatic_result(args, "deferred")', 'automatic_result(args, "published")')):
            with self.subTest():
                self.assertTrue(activation_findings(value))

    def test_native_signature_and_old_verifiers_have_no_release_write_or_keys(self):
        native = job(self.publisher, "verify-windows")
        self.assertIn("runs-on: windows-2022", native)
        self.assertIn("contents: read", native)
        self.assertIn("actions: read", native)
        for forbidden in ("secrets.", "environment:", "contents: write", "create-github-app-token"):
            self.assertNotIn(forbidden, native)
        for fragment in ("--verify-release", "auto_publish_controller.py baseline",
                         "verify_installed_compatibility.py", "auto_publish_evidence.py stage"):
            self.assertIn(fragment, native)

    def test_exact_identity_inputs_and_receipts_remain_in_publisher(self):
        for key in ("auto_request_id", "auto_intent_id", "staged_run", "staged_attempt"):
            self.assertRegex(self.publisher, r"(?m)^      " + key + ":$")
        self.assertIn("format('Auto fork update {0} {1} {2}'", self.publisher)
        for name, path in (("auto-publication-stage", "auto-stage.json"),
                           ("auto-publication-result", "auto-publication-result.json")):
            artifact = one_step(self.publisher, "name: " + name + "-${{ github.run_attempt }}")
            self.assertIn("path: " + path, artifact)
            self.assertIn("if-no-files-found: error", artifact)
            self.assertIn("retention-days: 90", artifact)


class AppManifestTests(unittest.TestCase):
    def test_manifest_requests_only_repo_contents_and_actions(self):
        value = json.loads(read(".github/release-operator-app-manifest.json"))
        self.assertEqual(value["default_permissions"], {"contents": "write", "actions": "write"})
        self.assertIs(value["public"], False)
        self.assertEqual(value["default_events"], [])
        self.assertIs(value["hook_attributes"]["active"], False)
        self.assertIs(value["request_oauth_on_install"], False)
        self.assertEqual(value["url"], "https://github.com/" + REPOSITORY)
        self.assertFalse(set(value) & {"private_key", "token", "client_secret", "repository_selection"})

    def test_policy_pin_is_canonical_digest_not_json_file_bytes(self):
        import auto_publish_policy as policy
        value = policy.load_policy()
        expected = policy.policy_digest(value)
        alternate = policy.load_json(json.dumps(value, indent=7, sort_keys=True).encode())
        self.assertEqual(policy.policy_digest(alternate), expected)
        import hashlib
        self.assertNotEqual(hashlib.sha256((ROOT / ".github/auto-publish-policy.json").read_bytes()).hexdigest(), expected)
        self.assertEqual(value["minimum_age_hours"], 48)
        self.assertEqual((value["activation_timezone"], value["activation_start_hour"], value["activation_end_hour"]),
                         ("Europe/Amsterdam", 3, 6))


class EvidenceBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Compile only this pure function; never import helpers that could grow
        # network/native side effects in future versions.
        source = ast.parse(read(".github/scripts/auto_publish_evidence.py"))
        function = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == "producer")
        def exact_sha(value):
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
                raise ValueError("bad SHA")
        namespace = {"re": re, "tools": SimpleNamespace(REPOSITORY=REPOSITORY),
                     "policy": SimpleNamespace(_sha=exact_sha),
                     "fail": lambda code: (_ for _ in ()).throw(ValueError(code))}
        exec(compile(ast.Module(body=[function], type_ignores=[]), "<pure-producer-contract>", "exec"), namespace)
        cls.producer = staticmethod(namespace["producer"])

    def env(self):
        return {"GITHUB_REPOSITORY": REPOSITORY, "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
                "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2", "GITHUB_SHA": "a" * 40,
                "GITHUB_REF": "refs/heads/codex/no-stories", "GITHUB_EVENT_NAME": "workflow_dispatch"}

    def test_receipt_producer_binds_run_attempt_and_workflow_sha(self):
        self.assertEqual(self.producer(self.env(), publication=True),
                         {"run_id": 123, "run_attempt": 2, "workflow_sha": "a" * 40})

    def test_primary_pc_self_hosted_wrong_repo_and_wrong_publication_ref_rejected(self):
        for change in ({"GITHUB_ACTIONS": "false"}, {"RUNNER_ENVIRONMENT": "self-hosted"},
                       {"GITHUB_REPOSITORY": "other/repo"}, {"GITHUB_REF": "refs/heads/codex/candidate/x"},
                       {"GITHUB_EVENT_NAME": "push"}, {"GITHUB_RUN_ATTEMPT": "0"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.producer({**self.env(), **change}, publication=True)


if __name__ == "__main__":
    unittest.main()
