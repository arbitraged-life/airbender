#!/usr/bin/env python3
"""Trusted default-branch sync control plane; never imports proposed code."""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys

MARKER = "<!-- upstream-sync-status:v1 -->"
SHA = re.compile(r"[0-9a-f]{40}\Z")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
BRANCH = re.compile(r"[A-Za-z0-9_./-]{1,200}\Z")


def command(args, **kwargs):
    return subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, **kwargs).stdout.strip()


def git(*args):
    return command(["git", *args])


def api(endpoint, method="GET", body=None):
    args = ["gh", "api", endpoint, "--method", method]
    if body is not None:
        args += ["--input", "-"]
    return json.loads(command(args, input=json.dumps(body) if body is not None else None))


def ancestor(left, right):
    result = subprocess.run(["git", "merge-base", "--is-ancestor", left, right], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if result.returncode not in (0, 1):
        raise RuntimeError("Could not determine ancestry")
    return result.returncode == 0


def ancestry(base, upstream, proposal):
    ahead, behind = map(int, git("rev-list", "--left-right", "--count", f"{proposal}...{upstream}").split())
    return {"latest_in_target": ancestor(upstream, base), "latest_in_proposal": ancestor(upstream, proposal),
            "target_in_proposal": ancestor(base, proposal), "proposal_ahead_upstream": ahead, "proposal_behind_upstream": behind}


def workflow_files(base, proposal):
    # Evidence only: differing fork CI does not establish GitHub's push policy.
    paths = git("diff", "--name-only", base, proposal, "--", ".github/workflows").splitlines()
    return [p for p in paths if re.fullmatch(r"\.github/workflows/[A-Za-z0-9_./-]{1,200}", p)][:100]


def push_failure(stderr):
    text = stderr.lower()
    if "workflow" in text and any(word in text for word in ("refusing", "permission", "scope")):
        return "workflow-file push"
    return "branch push"


def safe_report(value):
    if not isinstance(value, dict):
        raise ValueError("Invalid sync evidence")
    for key in ("repo", "upstream_repo"):
        if not REPO.fullmatch(value.get(key, "")):
            raise ValueError("Invalid repository identity")
    for key in ("target", "branch"):
        if value.get(key) and (not BRANCH.fullmatch(value[key]) or ".." in value[key]):
            raise ValueError("Invalid branch identity")
    for key in ("base", "upstream", "proposal"):
        if value.get(key) and not SHA.fullmatch(value[key]):
            raise ValueError("Invalid revision")
    if type(value.get("pr", 0)) is not int or not 0 <= value.get("pr", 0) < 10**10:
        raise ValueError("Invalid PR number")
    if value.get("result") not in ("failed", "proposed", "existing", "declined", "up-to-date"):
        raise ValueError("Invalid proposal outcome")
    if value.get("stage") not in ("configuration", "target fetch", "upstream fetch", "proposal discovery", "proposal fetch", "branch identity", "branch push", "workflow-file push", "PR creation", "ancestry", "ready"):
        raise ValueError("Invalid proposal stage")
    facts = value.get("ancestry", {})
    for key in ("latest_in_target", "latest_in_proposal", "target_in_proposal"):
        if facts and type(facts.get(key)) is not bool:
            raise ValueError("Invalid ancestry")
    for key in ("proposal_ahead_upstream", "proposal_behind_upstream"):
        if facts and (type(facts.get(key)) is not int or not 0 <= facts[key] < 10**9):
            raise ValueError("Invalid commit lag")
    paths = value.get("workflow_files", [])
    if not isinstance(paths, list) or len(paths) > 100 or any(not isinstance(p, str) or not re.fullmatch(r"\.github/workflows/[A-Za-z0-9_./-]{1,200}", p) for p in paths):
        raise ValueError("Invalid workflow paths")
    return value


def render(report, needs):
    r = safe_report(report)
    lines = [MARKER, "## Upstream sync status", "", f"Target: `{r['target']}`", ""]
    for key, label, repo in (("base", "Target/base SHA", r["repo"]), ("upstream", "Latest upstream main SHA", r["upstream_repo"]), ("proposal", "Actual proposed SHA", r["repo"])):
        sha = r.get(key)
        lines.append(f"- {label}: [{sha}](https://github.com/{repo}/commit/{sha})" if sha else f"- {label}: unavailable (see first failed stage)")
    if r.get("base") and r.get("proposal"):
        lines.append(f"- Proposed comparison: https://github.com/{r['repo']}/compare/{r['base']}...{r['proposal']}")
    if r.get("base") and r.get("upstream"):
        lines.append(f"- Latest upstream comparison: https://github.com/{r['repo']}/compare/{r['base']}...{r['upstream']}")
    if r.get("proposal") and r.get("upstream"):
        lines.append(f"- Proposal versus latest: https://github.com/{r['repo']}/compare/{r['proposal']}...{r['upstream']}")
    facts = r.get("ancestry", {})
    if facts:
        lines += [f"- Latest upstream included in target: {facts['latest_in_target']}; included in proposal: {facts['latest_in_proposal']}.",
                  f"- Target included in proposal: {facts['target_in_proposal']}; proposal ahead/behind latest upstream: {facts['proposal_ahead_upstream']}/{facts['proposal_behind_upstream']} commits."]
        if not facts["latest_in_proposal"]:
            lines.append("- **Stale proposal:** immutable open proposal does not include latest upstream. Finish or close it before a newer proposal; no force-push.")
    pr = r.get("pr", 0)
    lines.append(f"- Proposal PR: https://github.com/{r['repo']}/pull/{pr}" if pr else "- No PR is available for this attempt.")
    outcome = "pending review" if r.get("result") in ("proposed", "existing") else r.get("result", "failed")
    lines += ["", f"Proposal outcome: **{outcome}**."]
    failure = r.get("stage", "unknown") if r.get("result") == "failed" else None
    validation = needs.get("validate", {})
    if validation.get("result") == "failure":
        stage = validation.get("outputs", {}).get("stage")
        allowed = ("checkout", "fetch", "merge", "node", "dependencies", "typescript", "tests", "go", "go-tests")
        failure = failure or (stage if stage in allowed else "language validation")
    elif validation.get("result") in ("cancelled", "skipped") and r.get("proposal") and r.get("result") in ("proposed", "existing"):
        failure = failure or "validation " + validation["result"]
    native = needs.get("native-arm")
    if native and native.get("result") not in ("success", "failure", "cancelled", "skipped"):
        raise ValueError("Invalid native validation result")
    if native and native.get("result") not in ("success", "skipped"):
        failure = failure or "native ARM validation " + native.get("result", "unknown")
    if failure:
        lines.append(f"First failed stage: **{failure}**. The failed job remains failed; this status does not override checks.")
    elif validation.get("result") == "success":
        lines.append("**Validation passed** against the recorded current target. A successful recheck records recovery without changing earlier failed checks.")
    else:
        lines.append("Language validation has not run for this attempt.")
    if native:
        lines.append(f"Native ARM validation: **{native.get('result', 'unknown')}**.")
    if r.get("workflow_files"):
        lines.append("Workflow paths differ between target and proposal (evidence, not a predicted permission refusal):")
        lines.extend(f"- `{path}`" for path in r["workflow_files"])
    if failure and "workflow" in failure:
        lines += ["", "**Manual workflow review required:** inspect the comparisons and workflow changes. In a local clone with your normal human-authorized workflow permissions, fetch both repositories, review the exact proposed SHA, then push that immutable SHA to the shown sync branch and open/reopen its PR against the target. If it needs reconciliation, create a reviewed reconciliation branch/PR instead. Do not broaden this workflow's token permissions."]
    elif failure == "branch push":
        lines.append("Inspect the proposal job's push error; resolve repository access or branch policy manually, then rerun. No permission expansion or force-push is attempted.")
    elif failure:
        lines.append("Inspect the first failed Actions step; resolve merge conflicts or language failures in a manually reviewed reconciliation PR, then rerun to record recovery. Do not bypass the failed check.")
    if r.get("branch"):
        lines.append(f"Sync branch: `{r['branch']}`.")
    if r.get("result") == "declined":
        lines.append("This exact upstream revision already had a PR. Reopen it to reconsider; no duplicate is created.")
    lines += ["", "Review and merge manually. No approval, auto-merge, force-push, release, or deployment. Open proposals are rechecked without rewriting their head.",
              f"[Scheduled upstream sync runs](https://github.com/{r['repo']}/actions/workflows/upstream-sync.yml) · Run on default `main` to recheck. Status comments change only when evidence changes."]
    return "\n".join(lines) + "\n"


def upsert_comment(repo, number, body):
    # Bounded API reads; never overwrite a human's comment bearing the marker.
    matches = []
    for page in range(1, 11):
        comments = api(f"repos/{repo}/issues/{number}/comments?per_page=100&page={page}")
        matches += [c for c in comments if c.get("user", {}).get("login") == "github-actions[bot]" and c.get("user", {}).get("type") == "Bot" and c.get("body", "").startswith(MARKER)]
        if len(comments) < 100:
            break
    else:
        raise RuntimeError("Comment scan limit reached; inspect PR manually")
    if len(matches) > 1:
        raise RuntimeError("Multiple bot status comments; inspect PR manually")
    if matches:
        if matches[0]["body"] != body:
            api(f"repos/{repo}/issues/comments/{int(matches[0]['id'])}", "PATCH", {"body": body})
    else:
        api(f"repos/{repo}/issues/{number}/comments", "POST", {"body": body})


def find_prs(repo, target, state="open", head=None):
    args = ["gh", "pr", "list", "--repo", repo, "--base", target, "--state", state, "--limit", "100", "--json", "number,headRefName,headRefOid,isCrossRepository,baseRefName,headRepositoryOwner"]
    if head:
        args += ["--head", head]
    values = json.loads(command(args))
    if len(values) >= 100:
        raise RuntimeError("PR scan limit reached; inspect manually")
    owner = repo.split("/")[0].lower()
    return [p for p in values if not p["isCrossRepository"] and p["baseRefName"] == target and p.get("headRepositoryOwner", {}).get("login", "").lower() == owner and p["headRefName"].startswith("upstream-sync/")]


def propose():
    r = {"repo": os.environ["GH_REPO"], "upstream_repo": os.environ["UPSTREAM_REPO"], "target": os.environ["TARGET_BRANCH"], "pr": 0, "result": "failed", "stage": "configuration"}
    status = 1
    try:
        safe_report(r)
        r["stage"] = "target fetch"
        git("fetch", "--no-tags", "origin", r["target"])
        r["base"] = git("rev-parse", "FETCH_HEAD")
        r["stage"] = "upstream fetch"
        git("fetch", "--no-tags", f"https://github.com/{r['upstream_repo']}.git", "main")
        r["upstream"] = git("rev-parse", "FETCH_HEAD")
        r["stage"] = "proposal discovery"
        prs = find_prs(r["repo"], r["target"])
        if len(prs) > 1:
            raise RuntimeError("Multiple open sync PRs; resolve manually")
        if prs:
            p = prs[0]
            r.update(pr=p["number"], proposal=p["headRefOid"], branch=p["headRefName"])
            safe_report(r)
            r["stage"] = "proposal fetch"
            git("fetch", "--no-tags", "origin", r["branch"])
            if git("rev-parse", "FETCH_HEAD") != r["proposal"]:
                raise RuntimeError("Proposal head changed during discovery; rerun")
            r["result"] = "existing"
        else:
            r.update(proposal=r["upstream"], branch=f"upstream-sync/{r['upstream']}")
            if ancestor(r["upstream"], r["base"]):
                r["result"] = "up-to-date"
            else:
                previous = find_prs(r["repo"], r["target"], "all", r["branch"])
                if previous:
                    r.update(pr=previous[0]["number"], proposal=previous[0]["headRefOid"], result="declined")
                    safe_report(r)
                    r["stage"] = "proposal fetch"
                    git("fetch", "--no-tags", "origin", r["proposal"])
                else:
                    r["workflow_files"] = workflow_files(r["base"], r["proposal"])
                    r["stage"] = "branch identity"
                    remote = git("ls-remote", "--heads", "origin", f"refs/heads/{r['branch']}")
                    if remote and remote.split()[0] != r["proposal"]:
                        raise RuntimeError("Immutable branch already exists at another SHA; inspect manually")
                    r["stage"] = "branch push"
                    env = os.environ.copy()
                    auth = base64.b64encode(("x-access-token:" + env["GH_TOKEN"]).encode()).decode()
                    env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="credential.helper", GIT_CONFIG_VALUE_0="", GIT_CONFIG_KEY_1="http.https://github.com/.extraheader", GIT_CONFIG_VALUE_1="AUTHORIZATION: basic " + auth)
                    try:
                        command(["git", "push", "--no-follow-tags", "origin", f"{r['proposal']}:refs/heads/{r['branch']}"], env=env)
                    except subprocess.CalledProcessError as error:
                        r["stage"] = push_failure(error.stderr)
                        # Do not copy arbitrary remote text or credentials into summaries.
                        print("Push refused; classification: " + r["stage"], file=sys.stderr)
                        raise
                    r["stage"] = "PR creation"
                    url = command(["gh", "pr", "create", "--repo", r["repo"], "--base", r["target"], "--head", r["branch"], "--title", f"Sync upstream main ({r['upstream'][:12]}) into {r['target']}", "--body", "Immutable upstream proposal. Review and merge manually; no auto-merge. Validation and a marked status comment are maintained by Scheduled upstream sync on default main. Token-created PRs do not trigger ordinary PR workflows. Close to decline this revision; reopen to reconsider. Merge conflicts require a manually reviewed reconciliation PR."])
                    match = re.fullmatch(r"https://github.com/" + re.escape(r["repo"]) + r"/pull/(\d+)", url)
                    if not match:
                        raise RuntimeError("Unexpected PR response; inspect repository manually")
                    r.update(pr=int(match[1]), result="proposed")
        r["stage"] = "ancestry"
        r["ancestry"] = ancestry(r["base"], r["upstream"], r["proposal"])
        r["workflow_files"] = workflow_files(r["base"], r["proposal"])
        r["stage"] = "ready"
        status = 0
    except (subprocess.CalledProcessError, RuntimeError, ValueError, KeyError) as error:
        r["result"] = "failed"
        print(f"Upstream sync failed at {r['stage']}: {type(error).__name__}. See failed step; no check is suppressed.", file=sys.stderr)
        diagnostic = error.stderr if isinstance(error, subprocess.CalledProcessError) else str(error)
        for secret in (os.environ.get("GH_TOKEN", ""), locals().get("auth", "")):
            if secret:
                diagnostic = diagnostic.replace(secret, "[redacted]")
        for line in diagnostic[:6000].splitlines():
            print("Diagnostic: " + line, file=sys.stderr)
        # Still produce useful ancestry when push/PR creation failed.
        if all(r.get(k) for k in ("base", "upstream", "proposal")):
            try:
                r["ancestry"] = ancestry(r["base"], r["upstream"], r["proposal"])
            except (subprocess.CalledProcessError, RuntimeError):
                pass
    finally:
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            out.write("report=" + json.dumps(r, separators=(",", ":")) + "\n")
            if status == 0 and r["result"] in ("proposed", "existing"):
                out.write(f"base_sha={r['base']}\nhead_sha={r['proposal']}\n")
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(render(r, {}))
    return status


def publish():
    needs = json.loads(os.environ["NEEDS_JSON"])
    raw = needs.get("propose", {}).get("outputs", {}).get("report")
    if not raw:
        body = "## Upstream sync status\nProposal control plane failed before emitting evidence. Inspect its first failed step; no PR status can safely be published.\n"
        Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(body)
        raise RuntimeError("Missing structured proposal evidence")
    r = safe_report(json.loads(raw))
    if r["repo"] != os.environ["GH_REPO"] or r["target"] != os.environ["TARGET_BRANCH"] or r["upstream_repo"] != os.environ["UPSTREAM_REPO"]:
        raise ValueError("Sync identity mismatch")
    body = render(r, needs)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        summary.write(body)
    if r.get("pr") and r["result"] != "declined":
        # Recheck identity immediately before a write; never trust only a number.
        p = api(f"repos/{r['repo']}/pulls/{r['pr']}")
        if p["state"] != "open":
            print("The proposal closed during validation; no comment was written.")
            return
        if p["base"]["ref"] != r["target"] or p["base"]["repo"]["full_name"].lower() != r["repo"].lower() or p["head"]["repo"]["full_name"].lower() != r["repo"].lower() or p["head"]["ref"] != r.get("branch") or p["head"]["sha"] != r.get("proposal"):
            raise RuntimeError("PR identity/head changed; rerun before publishing")
        # PR base.sha can retain its creation-time value after the base advances.
        base = api(f"repos/{r['repo']}/git/ref/heads/{r['target']}")
        if base["object"]["sha"] != r.get("base"):
            raise RuntimeError("Target changed during validation; rerun for the new base")
        upsert_comment(r["repo"], r["pr"], body)


if __name__ == "__main__":
    if sys.argv[1:] == ["propose"]:
        sys.exit(propose())
    if sys.argv[1:] == ["publish"]:
        publish()
    else:
        sys.exit("Expected propose or publish")
