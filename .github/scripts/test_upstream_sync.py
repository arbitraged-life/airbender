import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("sync", Path(__file__).with_name("upstream_sync.py"))
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.getcwd()
        os.chdir(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Sync test")
        self.git("config", "user.email", "sync@example.invalid")
        Path(".github/workflows").mkdir(parents=True)
        Path(".github/workflows/ci.yml").write_text("upstream old\n")
        self.git("add", ".")
        self.git("commit", "-qm", "common")
        self.common = self.git("rev-parse", "HEAD")
        self.git("checkout", "-qb", "target")
        Path(".github/workflows/ci.yml").write_text("fork CI\n")
        self.git("commit", "-qam", "fork CI")
        self.base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-qb", "upstream", self.common)
        Path("feature").write_text("upstream change\n")
        self.git("add", ".")
        self.git("commit", "-qm", "feature")
        self.upstream = self.git("rev-parse", "HEAD")

    def tearDown(self):
        os.chdir(self.old)
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.check_output(["git", *args], text=True).strip()

    def test_diverged_ci_is_evidence_not_a_push_rejection(self):
        self.assertEqual(sync.workflow_files(self.base, self.upstream), [".github/workflows/ci.yml"])
        self.assertEqual(sync.push_failure("remote: ordinary permission denied"), "branch push")

    def test_server_workflow_refusal_is_classified(self):
        self.assertEqual(sync.push_failure("refusing to allow a GitHub App to create or update workflow `.github/workflows/ci.yml` without `workflows` permission"), "workflow-file push")
        self.assertEqual(sync.push_failure("refusing to allow a GitHub App to create or update workflow"), "workflow-file push")

    def test_reconciliation_sha_and_stale_upstream_are_distinct(self):
        self.git("checkout", "-q", "target")
        self.git("merge", "--no-edit", self.upstream)
        proposal = self.git("rev-parse", "HEAD")
        Path("later").write_text("later\n")
        self.git("add", ".")
        self.git("commit", "-qm", "later")
        latest = self.git("rev-parse", "HEAD")
        facts = sync.ancestry(self.base, latest, proposal)
        self.assertFalse(facts["latest_in_proposal"])
        self.assertEqual(facts["proposal_behind_upstream"], 1)
        self.assertNotEqual(proposal, self.upstream)

    def test_first_language_failure_and_recovery_are_material(self):
        report = {"repo": "owner/fork", "upstream_repo": "owner/source", "target": "custom", "base": "a" * 40, "upstream": "b" * 40, "proposal": "c" * 40, "stage": "ready", "result": "proposed", "pr": 4, "branch": "upstream-sync/reconciled"}
        needs = {"validate": {"result": "failure", "outputs": {"stage": "typescript"}}}
        failed = sync.render(report, needs)
        recovered = sync.render(report, {"validate": {"result": "success", "outputs": {"stage": "passed"}}})
        self.assertIn("typescript", failed)
        self.assertIn("Validation passed", recovered)
        self.assertNotEqual(failed, recovered)
        self.assertNotIn("actions/runs/", failed)
        report["result"] = "existing"
        self.assertEqual(recovered, sync.render(report, {"validate": {"result": "success", "outputs": {"stage": "passed"}}}))

    def test_untrusted_validation_text_is_not_published(self):
        report = {"repo": "owner/fork", "upstream_repo": "owner/source", "target": "custom", "stage": "ready", "result": "existing", "pr": 4}
        body = sync.render(report, {"validate": {"result": "failure", "outputs": {"stage": "untrusted @someone text"}}})
        self.assertNotIn("untrusted", body)
        self.assertIn("language validation", body)

    def test_no_pr_blocked_summary_has_manual_instructions(self):
        report = {"repo": "owner/fork", "upstream_repo": "owner/source", "target": "custom", "stage": "workflow-file push", "result": "failed", "pr": 0}
        body = sync.render(report, {})
        self.assertIn("No PR", body)
        self.assertIn("workflow", body)
        self.assertIn("manual", body.lower())

    def test_comment_upsert_ignores_run_url_and_human_marker(self):
        body = sync.MARKER + "\nstatus"
        comments = [{"id": 1, "user": {"login": "someone", "type": "User"}, "body": body}, {"id": 2, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": body}]
        with patch.object(sync, "api", return_value=comments) as api:
            sync.upsert_comment("owner/fork", 4, body)
        self.assertEqual(api.call_count, 1)
        with patch.object(sync, "api", side_effect=[comments, {}]) as api:
            sync.upsert_comment("owner/fork", 4, body + " recovered")
        self.assertEqual(api.call_args.args[1], "PATCH")
        self.assertIn("/comments/2", api.call_args.args[0])

    def test_duplicate_bot_comments_across_pages_refuse_all_writes(self):
        body = sync.MARKER + "\nstatus"
        human = {"user": {"login": "someone", "type": "User"}, "body": body}
        bot = {"id": 2, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": body}
        pages = [[human] * 99 + [bot], [dict(bot, id=3)]]
        with patch.object(sync, "api", side_effect=pages) as api:
            with self.assertRaisesRegex(RuntimeError, "Multiple bot status comments"):
                sync.upsert_comment("owner/fork", 4, body + " changed")
        self.assertEqual(api.call_count, 2)
        self.assertEqual([call.args for call in api.call_args_list], [
            ("repos/owner/fork/issues/4/comments?per_page=100&page=1",),
            ("repos/owner/fork/issues/4/comments?per_page=100&page=2",),
        ])

    def test_comment_scan_accepts_partial_last_page_but_refuses_full_limit(self):
        body = sync.MARKER + "\nstatus"
        human = {"user": {"login": "someone", "type": "User"}, "body": body}
        bot = {"id": 2, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": body}
        full_page = [human] * 100
        with patch.object(sync, "api", side_effect=[full_page] * 9 + [[bot], {}]) as api:
            sync.upsert_comment("owner/fork", 4, body + " changed")
        self.assertEqual(api.call_count, 11)
        self.assertEqual(api.call_args_list[9].args, ("repos/owner/fork/issues/4/comments?per_page=100&page=10",))
        self.assertEqual(api.call_args.args, ("repos/owner/fork/issues/comments/2", "PATCH", {"body": body + " changed"}))
        with patch.object(sync, "api", return_value=[human] * 99 + [bot]) as api:
            with self.assertRaisesRegex(RuntimeError, "Comment scan limit reached"):
                sync.upsert_comment("owner/fork", 4, body + " changed")
        self.assertEqual(api.call_count, 10)
        self.assertTrue(all(len(call.args) == 1 for call in api.call_args_list))

    def test_proposal_closed_during_validation_is_not_notified(self):
        repo = "owner/fork"
        report = {"repo": repo, "upstream_repo": "owner/source", "target": "custom", "stage": "ready",
                  "result": "existing", "pr": 8, "base": self.base, "proposal": self.upstream,
                  "branch": "upstream-sync/reconciled"}
        needs = {"propose": {"outputs": {"report": json.dumps(report)}}, "validate": {"result": "success"}}
        env = dict(NEEDS_JSON=json.dumps(needs), GH_REPO=repo, TARGET_BRANCH="custom",
                   UPSTREAM_REPO="owner/source", GITHUB_STEP_SUMMARY="summary")
        closed = {"state": "closed", "base": {"ref": "custom", "sha": self.base, "repo": {"full_name": repo}},
                  "head": {"ref": report["branch"], "sha": self.upstream, "repo": {"full_name": repo}}}
        with patch.dict(os.environ, env), patch.object(sync, "api", return_value=closed), patch.object(sync, "upsert_comment") as writer:
            sync.publish()
            writer.assert_not_called()

    def test_stale_pr_base_metadata_does_not_block_current_target_result(self):
        repo = "owner/fork"
        report = {"repo": repo, "upstream_repo": "owner/source", "target": "target", "stage": "ready",
                  "result": "existing", "pr": 8, "base": self.base, "proposal": self.upstream,
                  "branch": "upstream-sync/reconciled"}
        needs = {"propose": {"outputs": {"report": json.dumps(report)}}, "validate": {"result": "success"}}
        env = dict(NEEDS_JSON=json.dumps(needs), GH_REPO=repo, TARGET_BRANCH="target",
                   UPSTREAM_REPO="owner/source", GITHUB_STEP_SUMMARY="summary")
        current = {"state": "open", "base": {"ref": "target", "sha": self.upstream, "repo": {"full_name": repo}},
                   "head": {"ref": report["branch"], "sha": self.upstream, "repo": {"full_name": repo}}}
        with patch.dict(os.environ, env), patch.object(sync, "api", side_effect=[current, {"object": {"sha": self.base}}, [], {}]) as api:
            sync.publish()
        endpoint, method, payload = api.call_args.args
        self.assertEqual((endpoint, method), ("repos/owner/fork/issues/8/comments", "POST"))
        self.assertIn("Validation passed", payload["body"])

    def test_target_moved_during_validation_is_rejected_before_comment(self):
        self.git("checkout", "-q", "target")
        Path("target-update").write_text("new target\n")
        self.git("add", ".")
        self.git("commit", "-qm", "target advanced during validation")
        moved_base = self.git("rev-parse", "HEAD")
        repo = "owner/fork"
        report = {"repo": repo, "upstream_repo": "owner/source", "target": "target", "stage": "ready",
                  "result": "existing", "pr": 8, "base": self.base, "proposal": self.upstream,
                  "branch": "upstream-sync/reconciled"}
        needs = {"propose": {"outputs": {"report": json.dumps(report)}}, "validate": {"result": "success"}}
        env = dict(NEEDS_JSON=json.dumps(needs), GH_REPO=repo, TARGET_BRANCH="target",
                   UPSTREAM_REPO="owner/source", GITHUB_STEP_SUMMARY="summary")
        current = {"state": "open", "base": {"ref": "target", "sha": self.base, "repo": {"full_name": repo}},
                   "head": {"ref": report["branch"], "sha": self.upstream, "repo": {"full_name": repo}}}
        with patch.dict(os.environ, env), patch.object(sync, "api", side_effect=[current, {"object": {"sha": moved_base}}]), patch.object(sync, "upsert_comment") as writer:
            with self.assertRaisesRegex(RuntimeError, "Target changed during validation"):
                sync.publish()
            writer.assert_not_called()

    def test_publishing_failed_or_cancelled_validation_does_not_claim_success(self):
        repo = "owner/fork"
        report = {"repo": repo, "upstream_repo": "owner/source", "target": "target", "stage": "ready",
                  "result": "existing", "pr": 8, "base": self.base, "proposal": self.upstream,
                  "branch": "upstream-sync/reconciled"}
        current = {"state": "open", "base": {"ref": "target", "sha": self.base, "repo": {"full_name": repo}},
                   "head": {"ref": report["branch"], "sha": self.upstream, "repo": {"full_name": repo}}}
        for result in ("failure", "cancelled", "skipped"):
            with self.subTest(result=result):
                validation = {"result": result, "outputs": {"stage": "raw @someone secret", "error": "raw diagnostic secret"}}
                needs = {"propose": {"outputs": {"report": json.dumps(report)}}, "validate": validation}
                encoded = json.dumps(needs)
                env = dict(NEEDS_JSON=encoded, GH_REPO=repo, TARGET_BRANCH="target",
                           UPSTREAM_REPO="owner/source", GITHUB_STEP_SUMMARY="summary")
                with patch.dict(os.environ, env), patch.object(sync, "api", side_effect=[current, {"object": {"sha": self.base}}, [], {}]) as api:
                    sync.publish()
                    self.assertEqual(os.environ["NEEDS_JSON"], encoded)
                endpoint, method, payload = api.call_args.args
                self.assertEqual((endpoint, method), ("repos/owner/fork/issues/8/comments", "POST"))
                body = payload["body"]
                stage = "language validation" if result == "failure" else "validation " + result
                self.assertIn(f"First failed stage: **{stage}**", body)
                self.assertIn("The failed job remains failed", body)
                self.assertNotIn("Validation passed", body)
                self.assertNotIn("raw", body)

    def trial(self, open_pr=None, refusal=None, create_refusal=False):
        self.git("remote", "add", "origin", ".")
        output, summary = Path("output"), Path("summary")
        original = sync.command
        calls = []

        def command(args, **kwargs):
            calls.append(args)
            if args[:3] == ["gh", "pr", "list"]:
                return json.dumps([open_pr] if open_pr else [])
            if args[:3] == ["gh", "pr", "create"]:
                if create_refusal:
                    raise subprocess.CalledProcessError(1, args, stderr="PR creation denied")
                return "https://github.com/owner/fork/pull/4"
            if args[:3] == ["git", "fetch", "--no-tags"] and args[3].startswith("https:"):
                return original(["git", "fetch", "--no-tags", ".", "upstream"])
            if args[:2] == ["git", "push"] and refusal:
                raise subprocess.CalledProcessError(1, args, stderr=refusal)
            return original(args, **kwargs)

        with patch.dict(os.environ, GH_REPO="owner/fork", UPSTREAM_REPO="owner/source", TARGET_BRANCH="target", GH_TOKEN="test-token", GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(summary)), patch.object(sync, "command", side_effect=command):
            code = sync.propose()
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return code, json.loads(values["report"]), summary.read_text(), calls, values

    def test_successful_ordinary_push_with_different_fork_ci(self):
        code, report, summary, calls, values = self.trial()
        self.assertEqual(code, 0)
        self.assertEqual(report["pr"], 4)
        self.assertEqual(values["head_sha"], self.upstream)
        self.assertTrue(any(c[:2] == ["git", "push"] for c in calls))
        self.assertIn(self.base, summary)

    def test_refused_workflow_push_has_evidence_without_pr_and_stays_failed(self):
        code, report, summary, calls, values = self.trial(refusal="refusing to allow a GitHub App to create or update workflow without workflows permission")
        self.assertEqual(code, 1)
        self.assertEqual(report["stage"], "workflow-file push")
        self.assertEqual(report["pr"], 0)
        self.assertNotIn("head_sha", values)
        self.assertIn(self.upstream, summary)
        self.assertIn("Manual workflow review", summary)
        self.assertFalse(any(c[:3] == ["gh", "pr", "create"] for c in calls))

    def test_open_reconciled_head_is_validated_instead_of_raw_upstream(self):
        self.git("checkout", "-qb", "reconcile", "target")
        self.git("merge", "--no-edit", self.upstream)
        reconciled = self.git("rev-parse", "HEAD")
        self.git("branch", "upstream-sync/reconciled", reconciled)
        pr = {"number": 7, "headRefOid": reconciled, "headRefName": "upstream-sync/reconciled", "isCrossRepository": False, "baseRefName": "target", "headRepositoryOwner": {"login": "owner"}}
        code, report, summary, calls, values = self.trial(open_pr=pr)
        self.assertEqual(code, 0)
        self.assertEqual(values["head_sha"], reconciled)
        self.assertNotEqual(values["head_sha"], report["upstream"])
        self.assertFalse(any(c[:2] == ["git", "push"] for c in calls))

    def test_pr_creation_failure_still_publishes_no_pr_summary(self):
        code, report, summary, calls, values = self.trial(create_refusal=True)
        self.assertEqual(code, 1)
        self.assertEqual(report["stage"], "PR creation")
        self.assertIn("No PR", summary)
        self.assertIn(self.upstream, summary)


if __name__ == "__main__":
    unittest.main()
