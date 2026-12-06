"""Stdlib regression guard for the candidate workflow's credential boundary.

This checks the deliberately narrow workflow structure; actionlint separately
checks YAML/expression syntax. It never interprets or executes workflow code.
"""

from pathlib import Path
import re
import unittest


def workflow_path():
    local = Path(__file__).with_name("no-stories-candidate.yml")
    return local if local.is_file() else Path(__file__).resolve().parents[1] / "workflows/no-stories-candidate.yml"


def steps(text):
    matches = list(re.finditer(r"(?m)^      - name: (.+)\n", text))
    return [(match.group(1), text[match.start():matches[index + 1].start() if index + 1 < len(matches) else len(text)])
            for index, match in enumerate(matches)]


def job_block(text, job_id):
    match = re.search(r"(?ms)^  " + re.escape(job_id) + r":\n(.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)", text)
    if not match:
        raise AssertionError("Required boundary job missing: " + job_id)
    return match.group(1)


def related_workflow(name):
    return workflow_path().with_name(name).read_text(encoding="utf-8")


def security_findings(text):
    """Detect recurrence of the concrete credential/env escalation shapes."""
    findings = []
    if re.search(r"(?m)^\s*(?:secrets|environment):", text) or re.search(r"\bsecrets(?:\.|\[)", text):
        findings.append("secret_or_environment_dependency")
    if re.search(r"env\.(?:PIPELINE|BUILD_KIND)", text):
        findings.append("mutable_environment_gate")
    for key, expected in (("PIPELINE", "validation"), ("BUILD_KIND", "verification")):
        if any(value.strip() != expected for value in re.findall(r"(?m)^\s*" + key + r":([^\n]*)", text)):
            findings.append("nonverification_mode")
    for key in ("TDESKTOP_API_ID", "TDESKTOP_API_HASH"):
        if any(value.strip() not in ("''", '""') for value in re.findall(r"(?m)^\s*" + key + r":([^\n]*)", text)):
            findings.append("nonempty_api_configuration")
    if re.search(r"/(?:publish_update|sign_update)\.py(?:\s|$)", text) or re.search(r"successor|fork-update-verifier-|no-stories-windows-x64-production", text, re.I):
        findings.append("production_or_publication_path")
    return findings


class CandidateIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = workflow_path().read_text(encoding="utf-8")
        cls.step_list = steps(cls.text)
        cls.step_map = dict(cls.step_list)

    def test_only_reusable_call_can_enter_without_secrets_or_environment(self):
        top = self.text.split("on:\n", 1)[1].split("\npermissions:\n", 1)[0]
        self.assertEqual(re.findall(r"(?m)^  ([A-Za-z0-9_-]+):", top), ["workflow_call"])
        self.assertEqual(security_findings(self.text), [])
        for forbidden in ("OPENAI_API_KEY", "PUSHOVER_APP_TOKEN", "PUSHOVER_USER_KEY", "TDESKTOP_UPDATE_SIGNING_KEY"):
            self.assertNotIn(forbidden, self.text)

    def test_regression_guard_rejects_secret_inheritance_and_env_escalation(self):
        mutations = [self.text + "\nsecrets: inherit\n", self.text + "\nenvironment: production\n",
                     self.text.replace("BUILD_KIND: verification", "BUILD_KIND: production", 1),
                     self.text + "\n        if: env.PIPELINE == 'production'\n",
                     self.text.replace("TDESKTOP_API_HASH: ''", "TDESKTOP_API_HASH: ${{ secrets.TDESKTOP_API_HASH }}", 1),
                     self.text + "\n        run: python Telegram/build/no-stories/publish_update.py publish\n"]
        for mutation in mutations:
            with self.subTest(tail=mutation[-100:]):
                self.assertTrue(security_findings(mutation))

    def test_permissions_are_read_only_and_workers_are_standard_hosted(self):
        permission_block = self.text.split("\npermissions:\n", 1)[1].split("\nenv:\n", 1)[0]
        self.assertEqual(set(line.strip() for line in permission_block.splitlines() if line.strip()),
                         {"contents: read", "actions: read"})
        self.assertEqual(re.findall(r"(?m)^    runs-on: (.+)$", self.text), ["ubuntu-24.04", "windows-2022", "ubuntu-24.04"])
        self.assertNotIn("self-hosted", self.text)

    def test_call_contract_exposes_only_fixed_inputs_and_result_outputs(self):
        inputs = self.text.split("    inputs:\n", 1)[1].split("    outputs:\n", 1)[0]
        self.assertEqual(re.findall(r"(?m)^      ([a-z_]+):", inputs),
                         ["source_sha", "base_sha", "windows_required", "verification_packages"])
        package_input = inputs.split("      verification_packages:\n", 1)[1]
        self.assertIn("        type: boolean\n", package_input)
        self.assertIn("        default: false\n", package_input)
        self.assertIn("value: ${{ jobs.summary.outputs.regression_result }}", self.text)
        self.assertIn("value: ${{ jobs.summary.outputs.windows_result }}", self.text)

    def test_summary_maps_actual_job_results_without_executing_candidate_source(self):
        summary = self.text.split("\n  summary:\n", 1)[1]
        self.assertIn("    if: always()\n", summary)
        self.assertIn("    needs: [regression-models, windows]\n", summary)
        self.assertIn("REGRESSION_RESULT: ${{ needs.regression-models.result }}", summary)
        self.assertIn("WINDOWS_RESULT: ${{ needs.windows.result }}", summary)
        self.assertNotIn("checkout@", summary)
        self.assertNotIn("TBuild", summary)
        self.assertNotIn("secrets", summary)
        self.assertIn("{'success', 'failure', 'cancelled', 'skipped'}", summary)

    def test_parent_call_does_not_inherit_credentials_or_environment(self):
        parent = related_workflow("no-stories-windows.yml")
        caller = job_block(parent, "candidate-checks")
        self.assertIn("if: github.ref != 'refs/heads/codex/no-stories'", caller)
        self.assertIn("uses: ./.github/workflows/no-stories-candidate.yml", caller)
        self.assertNotRegex(caller, r"(?m)^\s*(secrets|environment):")
        self.assertNotRegex(caller, r"\bsecrets(?:\.|\[)")
        self.assertIn("      contents: read\n", caller)
        self.assertIn("      actions: read\n", caller)
        self.assertNotIn(": write", caller)
        arguments = caller.split("    with:\n", 1)[1]
        self.assertEqual(re.findall(r"(?m)^      ([a-z_]+):", arguments),
                         ["source_sha", "base_sha", "windows_required", "verification_packages"])
        self.assertIn("source_sha: ${{ github.sha }}", arguments)

    def test_both_workers_bind_input_sha_to_actual_caller_before_checkout(self):
        bindings = [body for name, body in self.step_list if name == "Validate immutable candidate inputs"]
        self.assertEqual(len(bindings), 2)
        for binding in bindings:
            self.assertIn("SOURCE_SHA: ${{ inputs.source_sha }}", binding)
            self.assertIn("BASE_SHA: ${{ inputs.base_sha }}", binding)
            self.assertIn("CALLER_SHA: ${{ github.sha }}", binding)
            self.assertIn("s == os.environ['CALLER_SHA']", binding)
            self.assertIn("re.fullmatch('[0-9a-f]{40}', b)", binding)
            self.assertIn("startswith(('refs/heads/', 'refs/tags/'))", binding)
            self.assertIn("os.environ['CALLER_REF'] != 'refs/heads/codex/no-stories'", binding)
            self.assertIn("'mennya/tdesktop-no-stories'", binding)
        checkouts = [body for _, body in self.step_list if "uses: actions/checkout@" in body]
        self.assertEqual(len(checkouts), 2)
        for checkout in checkouts:
            self.assertIn("ref: ${{ inputs.source_sha }}", checkout)
            self.assertIn("persist-credentials: false", checkout)
            self.assertIn("fetch-depth: 0", checkout)

    def test_critical_windows_steps_reset_mode_after_any_prior_env_file_write(self):
        required = {"Validate API configuration for this pipeline", "Configure verification fork with public test credentials",
                    "Build focused shipping updater tests", "Run focused shipping updater tests",
                    "Verify exact Release object build selection", "Verify generated Qt plugin compilation",
                    "Compile shipping helpers and updater application boundaries",
                    "Compile changed Windows inputs with bounded multi-error diagnostics", "Build Windows x64 Release",
                    "Package isolated portable and installer", "Check candidate package identity and isolated startup"}
        for name in required:
            body = self.step_map[name]
            self.assertIn("        env:\n", body, name)
            for line in ("          PIPELINE: validation\n", "          BUILD_KIND: verification\n",
                         "          TDESKTOP_API_ID: ''\n", "          TDESKTOP_API_HASH: ''\n"):
                self.assertIn(line, body, name)

    def test_native_scope_uses_declared_base_and_boolean_package_input(self):
        windows = self.text.split("\n  windows:\n", 1)[1]
        self.assertIn("    name: Windows compiler\n", windows)
        self.assertIn("    if: inputs.windows_required\n", windows)
        changed = self.step_map["Compile changed Windows inputs with bounded multi-error diagnostics"]
        self.assertIn("VALIDATION_BASE: ${{ inputs.base_sha }}", changed)
        for name in ("Build Windows x64 Release", "Package isolated portable and installer",
                     "Check candidate package identity and isolated startup", "Retain verification packages and startup evidence"):
            self.assertIn("        if: inputs.verification_packages\n", self.step_map[name], name)

    def test_small_startup_evidence_is_retained_even_when_startup_fails(self):
        evidence = self.step_map["Retain isolated startup evidence"]
        self.assertIn("if: always() && inputs.verification_packages", evidence)
        self.assertIn("hashFiles('artifacts/verification-startup.json') != ''", evidence)
        self.assertIn("path: artifacts/verification-startup.json", evidence)
        self.assertNotIn("path: artifacts/*", evidence)
        self.assertIn("name: no-stories-candidate-startup-${{ github.run_number }}-${{ github.run_attempt }}", evidence)
        packages = self.step_map["Retain verification packages and startup evidence"]
        self.assertIn("name: no-stories-candidate-verification-${{ github.run_number }}-${{ github.run_attempt }}", packages)

    def test_all_action_uses_are_pinned_and_security_guard_runs_in_ci(self):
        actions = re.findall(r"(?m)^\s*uses: ([^\s]+)", self.text)
        self.assertGreaterEqual(len(actions), 5)
        self.assertTrue(all(re.fullmatch(r"[^@]+@[0-9a-f]{40}", action) for action in actions))
        self.assertIn("-p 'test_candidate_isolation.py'", self.step_map["Check admission policy and Watch regressions"])

    def test_candidate_lint_covers_both_callers_and_both_reusable_boundaries(self):
        lint = self.step_map["Lint workflow syntax with the pinned validator"]
        for name in ("no-stories-windows", "no-stories-candidate", "release-watch", "prepare-fork-update", "prepare-codex-agent"):
            self.assertIn(".github/workflows/" + name + ".yml", lint)

    def test_agent_and_probe_callers_forward_only_the_required_model_key(self):
        parent = related_workflow("prepare-fork-update.yml")
        for job_id, mode in (("agent", "prepare"), ("codex-probe", "probe")):
            caller = job_block(parent, job_id)
            self.assertIn("uses: ./.github/workflows/prepare-codex-agent.yml", caller)
            self.assertIn("      contents: read\n", caller)
            self.assertNotIn(": write", caller)
            self.assertNotRegex(caller, r"(?m)^\s*environment:")
            self.assertNotRegex(caller, r"secrets:\s*inherit")
            arguments = caller.split("    with:\n", 1)[1].split("    secrets:\n", 1)[0]
            self.assertEqual(re.findall(r"(?m)^      ([a-z_]+):", arguments), ["mode", "base_sha", "artifact_attempt"])
            self.assertIn("      mode: " + mode + "\n", arguments)
            mapping = caller.split("    secrets:\n", 1)[1]
            self.assertEqual(re.findall(r"(?m)^      ([A-Z0-9_]+):", mapping), ["OPENAI_API_KEY"])
            self.assertIn("OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}", mapping)
            self.assertEqual(set(re.findall(r"\bsecrets\.([A-Z0-9_]+)", caller)), {"OPENAI_API_KEY"})

    def test_model_reusable_workflow_declares_one_key_and_no_privileged_environment(self):
        worker = related_workflow("prepare-codex-agent.yml")
        top = worker.split("on:\n", 1)[1].split("\npermissions:\n", 1)[0]
        self.assertEqual(re.findall(r"(?m)^  ([A-Za-z0-9_-]+):", top), ["workflow_call"])
        declarations = top.split("    secrets:\n", 1)[1]
        self.assertEqual(re.findall(r"(?m)^      ([A-Z0-9_]+):", declarations), ["OPENAI_API_KEY"])
        self.assertIn("        required: true\n", declarations)
        self.assertNotRegex(worker, r"(?m)^\s*environment:")
        self.assertNotRegex(worker, r"secrets:\s*inherit|toJSON\(secrets\)|secrets\[")
        self.assertEqual(set(re.findall(r"\bsecrets\.([A-Z0-9_]+)", worker)), {"OPENAI_API_KEY"})
        for forbidden in ("TDESKTOP_API_HASH", "TDESKTOP_API_ID", "TDESKTOP_UPDATE_SIGNING_KEY", "PUSHOVER_APP_TOKEN", "PUSHOVER_USER_KEY"):
            self.assertNotIn(forbidden, worker)
        self.assertNotIn(": write", worker)
        for job_id in ("port", "probe"):
            job = job_block(worker, job_id)
            self.assertIn("      contents: read\n", job)
            self.assertIn("permission-profile: ':workspace'", job)
            self.assertIn("safety-strategy: drop-sudo", job)
            self.assertNotIn("danger-full-access", job)

    def test_model_binding_precedes_any_checkout_or_codex_and_checks_base_and_attempt(self):
        worker = related_workflow("prepare-codex-agent.yml")
        for job_id in ("port", "probe"):
            job = job_block(worker, job_id)
            first = job.split("    steps:\n", 1)[1]
            self.assertTrue(first.startswith("      - name: Validate the worker's immutable caller binding\n"))
            boundary = first.index("      - ", len("      - "))
            binding = first[:boundary]
            self.assertIn("WORKER_BASE: ${{ inputs.base_sha }}", binding)
            self.assertIn("ARTIFACT_ATTEMPT: ${{ inputs.artifact_attempt }}", binding)
            self.assertIn("os.environ['WORKER_BASE'] != os.environ['GITHUB_SHA']", binding)
            self.assertIn("os.environ['ARTIFACT_ATTEMPT'] != os.environ['GITHUB_RUN_ATTEMPT']", binding)
            self.assertIn("os.environ['GITHUB_REF'] != 'refs/heads/codex/no-stories'", binding)
            self.assertIn("os.environ['GITHUB_REPOSITORY'] != 'mennya/tdesktop-no-stories'", binding)
            self.assertIn("re.fullmatch(r'[0-9a-f]{40}', os.environ['WORKER_BASE'])", binding)
            self.assertIn("re.fullmatch(r'[1-9][0-9]{0,3}', os.environ['ARTIFACT_ATTEMPT'])", binding)
            self.assertNotIn("uses:", binding)
            self.assertIn("ref: ${{ inputs.base_sha }}", first)
            self.assertIn("persist-credentials: false", first)
            self.assertLess(first.index("UNTRUSTED_OR_REPLAYED_CODEX_WORKER"), first.index("uses: openai/codex-action@"))

    def test_production_worker_and_sensitive_steps_use_immutable_release_ref_guards(self):
        parent = related_workflow("no-stories-windows.yml")
        self.assertIn("    if: github.ref == 'refs/heads/codex/no-stories'\n", job_block(parent, "production-models"))
        production = job_block(parent, "windows")
        self.assertIn("    if: github.ref == 'refs/heads/codex/no-stories' && needs.pipeline.outputs.windows_required == 'true'", production)
        self.assertNotRegex(parent, r"(?m)^\s*if:.*env\.(?:PIPELINE|BUILD_KIND)")
        production_steps = dict(steps(production))
        for name in ("Build Windows x64 Release", "Package isolated portable and installer",
                     "Build and package successor for update acceptance", "Upload native verifier", "Upload packages and checksums"):
            body = production_steps[name]
            self.assertIn("        if: github.ref == 'refs/heads/codex/no-stories'", body, name)
        successor = production_steps["Build and package successor for update acceptance"]
        self.assertIn("inputs.build_kind == 'production'", successor)
        for name in ("Validate API configuration for this pipeline", "Configure fork with its signed update channel",
                     "Build Windows x64 Release", "Package isolated portable and installer", "Build and package successor for update acceptance"):
            body = production_steps[name]
            self.assertIn("          PIPELINE: production\n", body, name)
            self.assertIn("BUILD_KIND: ${{ github.event_name == 'workflow_dispatch' && inputs.build_kind || 'production' }}", body, name)
        secret_lines = re.findall(r"(?m)^\s*TDESKTOP_API_(?:ID|HASH): (.+)$", parent)
        self.assertEqual(len(secret_lines), 6)
        for expression in secret_lines:
            self.assertIn("github.ref == 'refs/heads/codex/no-stories'", expression)
            self.assertIn("inputs.build_kind == 'production'", expression)
            self.assertIn("|| ''", expression)


if __name__ == "__main__":
    unittest.main()
