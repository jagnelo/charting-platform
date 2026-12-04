#!/usr/bin/env python3
"""Safe local worktree interface used by the Makefile."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml


PREFIXES = ("feat/", "fix/", "chore/", "docs/", "test/")


def git(*args: str, cwd: Path | None = None, check: bool = True) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True)
    if check and result.returncode:
        raise SystemExit(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def git_succeeds(*args: str, cwd: Path | None = None) -> bool:
    """Return Git's exit status without confusing it with command output."""
    result = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True)
    return result.returncode == 0


def repo_root() -> Path:
    return Path(git("rev-parse", "--show-toplevel")).resolve()


def branch_slug(branch: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9]+", "-", branch).strip("-").lower()
    return value or "detached-head"


def common_root() -> Path:
    common = Path(git("rev-parse", "--git-common-dir"))
    if not common.is_absolute():
        common = repo_root() / common
    return common.resolve().parent


def ensure_operator_ready(*, allow_degraded: bool = False) -> None:
    root = repo_root()
    common = common_root()
    branch = git("branch", "--show-current")
    coordinator = (
        root == common / ".ai" / "worktrees" / "staging" and branch == "staging"
    )
    if not coordinator and not (root == common and branch == "master"):
        raise SystemExit(
            "worktree creation must run from the clean root master or persistent staging coordinator checkout"
        )
    if git("status", "--porcelain"):
        raise SystemExit(
            "operator checkout is dirty; commit or otherwise account for changes first"
        )
    if git("diff", "--check"):
        raise SystemExit("operator checkout has whitespace errors")
    git(
        "fetch",
        "origin",
        "+refs/heads/master:refs/remotes/origin/master",
    )
    remote = git("rev-parse", "--verify", "origin/master", check=False)
    if not remote:
        raise SystemExit(
            "origin/master is unavailable; fetch before creating a worktree"
        )
    # A coordinator checks the master ref without touching unrelated edits in
    # the root control checkout. Its own staging source still has to be clean
    # and synchronized below; feature/impostor paths never qualify.
    if git("rev-parse", "master" if coordinator else "HEAD") != remote:
        raise SystemExit("master is not synchronized with origin/master")
    if not git_succeeds("rev-parse", "--verify", "refs/heads/staging"):
        raise SystemExit(
            "staging is not bootstrapped; create staging before starting work"
        )
    staging_path = branch_path("staging")
    git(
        "fetch",
        "origin",
        "+refs/heads/staging:refs/remotes/origin/staging",
        cwd=staging_path,
    )
    if git("status", "--porcelain", cwd=staging_path):
        raise SystemExit("staging is dirty; do not branch from it")
    if git("rev-parse", "HEAD", cwd=staging_path) != git(
        "rev-parse", "origin/staging", cwd=staging_path, check=False
    ):
        raise SystemExit("staging is not synchronized with origin/staging")
    degraded_staging = common_root() / ".ai" / "staging-degraded.json"
    if degraded_staging.exists() and not allow_degraded:
        raise SystemExit(
            "staging is marked degraded; repair it before creating ordinary work"
        )
    degraded = common_root() / ".ai" / "staging-degraded.json"
    if degraded.exists() and not allow_degraded:
        raise SystemExit(
            "staging is degraded; create only an explicitly authorized remediation branch"
        )
    master_degraded = common_root() / ".ai" / "master-degraded.json"
    if master_degraded.exists():
        try:
            data = json.loads(master_degraded.read_text())
        except json.JSONDecodeError:
            data = {}
        sha = data.get("master_sha", "unknown")
        reason = data.get("reason", "master release provenance checks did not pass")
        raise SystemExit(
            f"master is marked degraded at {sha}: {reason}; "
            "repair or rerun exact master release checks before creating new work"
        )


def worktree_records() -> list[dict[str, str]]:
    lines = git("worktree", "list", "--porcelain").splitlines()
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in lines + [""]:
        if not line:
            if current:
                records.append(current)
                current = {}
        elif line.startswith("worktree "):
            current["path"] = line.removeprefix("worktree ")
        elif line.startswith("branch "):
            current["branch"] = line.removeprefix("branch ").removeprefix("refs/heads/")
        elif line == "detached":
            current["branch"] = "(detached)"
    return records


def branch_path(branch: str) -> Path:
    for record in worktree_records():
        if record.get("branch") == branch:
            return Path(record["path"]).resolve()
    raise SystemExit(f"branch is not checked out in a worktree: {branch}")


def initialise_docs(
    path: Path, branch: str, request: str, base: str, dependency_authorization: str
) -> None:
    directory = path / "ops" / "workstreams" / branch_slug(branch)
    directory.mkdir(parents=True, exist_ok=False)
    base_sha = git("rev-parse", base, cwd=path)
    (directory / "plan.yaml").write_text(
        "schema: 4\n"
        f"branch: {branch}\n"
        f"base_sha: {base_sha}\n"
        f"parent_branch: {base}\n"
        f"parent_sha: {base_sha}\n"
        f"dependency_authorization: {json.dumps(dependency_authorization or 'not applicable: independent staging-based topic')}\n"
        f"human_intent_authorization: {json.dumps(request)}\n"
        "planning_state: draft\n"
        "human_closure_authorization: pending\n"
        "closure_summary: pending\n"
        "validation_tier: full_integration\n"
        "human_validation_authorization: agent_default_full_integration\n"
        "local_validation_profile: pending_agent_assessment\n"
        "local_validation_reason: pending agent assessment from changed paths and runtime impact\n"
        "goal_budget_policy: unbounded_unless_human_authorized\n"
        "human_goal_budget_authorization: none\n"
        f"goal: {json.dumps(request)}\n"
        "scope: []\n"
        "owned_paths: []\n"
        "dependencies: []\n"
        "acceptance_criteria: []\n"
        "branch_tests: []\n"
        "branch_tests_reason: pending agent assessment\n"
        "live_test_impact: none\n"
        "migration_impact: none\n"
        "deployment_impact: none\n"
        "status: authorized\n"
        "remaining_gaps: []\n"
        "progress:\n"
        "  completed: []\n"
        "  total: 0\n"
        "  current_phase: plan\n"
        "  current_blocker: none\n"
        "  next_action: complete the branch-owned plan before creating a goal\n"
    )
    (directory / "handoff.md").write_text(
        f"# {branch}\n\nCreated from `{base}` at `{base_sha}`.\n\n"
        "## Human authorization\n\n"
        f"- Recorded at: {datetime.now(UTC).isoformat()}\n"
        f"- Request: {request}\n"
        "- Closure authorization: pending; do not integrate or deploy until the human explicitly authorizes closure.\n"
        "- Planning state: draft; the implementation agent must complete scope, acceptance criteria, tests, and local validation profile before creating a goal.\n\n"
        "Update this handoff at each coherent boundary.\n"
    )
    (directory / "validation.jsonl").write_text("")
    (directory / "session.json").write_text(
        json.dumps(
            {
                "schema": 2,
                "branch": branch,
                "parent_branch": base,
                "implementation_sha": base_sha,
                "remote_sha": None,
                "active_session_id": None,
                "previous_session_ids": [],
                "goal_state": "not_started",
                "goal_budget_policy": "unbounded_unless_human_authorized",
                "planning_state": "draft",
                "progress": {
                    "completed": [],
                    "total": 0,
                    "current_phase": "plan",
                    "current_blocker": "none",
                },
                "next_action": "run make agent-session-start",
                "retained_docker_resources": [],
            },
            indent=2,
        )
        + "\n"
    )


def create(
    branch: str,
    request: str,
    base: str,
    dependency_authorization: str,
    remediation: bool,
) -> None:
    if not branch.startswith(PREFIXES) or branch.endswith("/"):
        raise SystemExit(
            "branch must use feat/, fix/, chore/, docs/, or test/ and include a name"
        )
    if ":" in branch or ".." in branch:
        raise SystemExit("branch name contains an unsafe path component")
    if not request.strip():
        raise SystemExit(
            "a recorded human request is required; pass --request with the approved intent"
        )
    ensure_operator_ready(allow_degraded=remediation)
    degraded = common_root() / ".ai" / "staging-degraded.json"
    if remediation:
        if not degraded.exists() or base != "staging":
            raise SystemExit(
                "remediation creation requires the current degraded staging base"
            )
        if not dependency_authorization.strip():
            raise SystemExit(
                "remediation creation requires explicit human authorization"
            )
        staging = branch_path("staging")
        git(
            "fetch",
            "origin",
            "+refs/heads/staging:refs/remotes/origin/staging",
            cwd=staging,
        )
        if git("status", "--porcelain", cwd=staging):
            raise SystemExit("staging is dirty")
        staging_sha = git("rev-parse", "HEAD", cwd=staging)
        remote_staging = git("rev-parse", "origin/staging", cwd=staging, check=False)
        marker_sha = json.loads(degraded.read_text()).get("staging_sha")
        if staging_sha != remote_staging or staging_sha != marker_sha:
            raise SystemExit(
                "remediation must start from the exact synchronized degraded staging SHA"
            )
    elif base != "staging":
        if not dependency_authorization.strip():
            raise SystemExit(
                "dependent branch creation requires explicit human dependency authorization"
            )
        parent = branch_path(base)
        git(
            "fetch",
            "origin",
            f"+refs/heads/{base}:refs/remotes/origin/{base}",
            cwd=parent,
        )
        if git("status", "--porcelain", cwd=parent):
            raise SystemExit(f"parent branch worktree is dirty: {parent}")
        remote_parent = git("rev-parse", f"origin/{base}", cwd=parent, check=False)
        if not remote_parent or git("rev-parse", "HEAD", cwd=parent) != remote_parent:
            raise SystemExit(f"parent branch is not synchronized with origin/{base}")
    elif dependency_authorization.strip():
        raise SystemExit(
            "dependency authorization is valid only with a non-staging base"
        )
    else:
        staging = branch_path("staging")
        git(
            "fetch",
            "origin",
            "+refs/heads/staging:refs/remotes/origin/staging",
            cwd=staging,
        )
        if git("status", "--porcelain", cwd=staging):
            raise SystemExit("staging is dirty")
        remote_staging = git("rev-parse", "origin/staging", cwd=staging, check=False)
        if (
            not remote_staging
            or git("rev-parse", "HEAD", cwd=staging) != remote_staging
        ):
            raise SystemExit("staging is not synchronized with origin/staging")
    if git("show-ref", "--verify", f"refs/heads/{branch}", check=False):
        raise SystemExit(f"local branch already exists: {branch}")
    if git("ls-remote", "--exit-code", "--heads", "origin", branch, check=False):
        raise SystemExit(f"remote branch already exists: {branch}")
    target = common_root() / ".ai" / "worktrees" / branch_slug(branch)
    if target.exists():
        raise SystemExit(f"worktree path already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "-b", branch, str(target), base)
    initialise_docs(
        target, branch, request.strip(), base, dependency_authorization.strip()
    )
    files = [
        f"ops/workstreams/{branch_slug(branch)}/plan.yaml",
        f"ops/workstreams/{branch_slug(branch)}/handoff.md",
        f"ops/workstreams/{branch_slug(branch)}/validation.jsonl",
        f"ops/workstreams/{branch_slug(branch)}/session.json",
    ]
    git("add", "--", *files, cwd=target)
    git("commit", "-m", f"chore(workflow): bootstrap {branch} workstream", cwd=target)
    push = subprocess.run(
        ["git", "push", "-u", "origin", branch],
        cwd=target,
        text=True,
        capture_output=True,
    )
    if push.returncode:
        raise SystemExit(
            f"workstream bootstrap committed locally at {git('rev-parse', 'HEAD', cwd=target)} but push failed: {push.stderr.strip()}"
        )
    if git("rev-parse", "HEAD", cwd=target) != git(
        "rev-parse", f"origin/{branch}", cwd=target, check=False
    ):
        raise SystemExit(
            "bootstrap push completed but local and origin branch heads differ"
        )
    print(target)


def status(branch: str) -> None:
    path = branch_path(branch)
    git("fetch", "origin")
    print(
        json.dumps(
            {
                "branch": branch,
                "path": str(path),
                "status": git("status", "--short", "--branch", cwd=path),
                "head": git("rev-parse", "HEAD", cwd=path),
                "remote": git("rev-parse", f"origin/{branch}", cwd=path, check=False),
                "staging": git("rev-parse", "staging", cwd=path),
            },
            indent=2,
        )
    )


def size_bytes(path: Path) -> int:
    result = subprocess.run(["du", "-sk", str(path)], text=True, capture_output=True)
    return (
        int(result.stdout.split()[0]) * 1024
        if result.returncode == 0 and result.stdout
        else 0
    )


def plan_values(path: Path, branch: str) -> dict[str, Any]:
    plan = path / "ops" / "workstreams" / branch_slug(branch) / "plan.yaml"
    if not plan.exists():
        return {}
    try:
        values = yaml.safe_load(plan.read_text())
    except yaml.YAMLError as exc:
        raise SystemExit(f"invalid workstream YAML: {plan}: {exc}") from exc
    return values if isinstance(values, dict) else {}


def closure_reasons(branch: str, path: Path) -> list[str]:
    reasons: list[str] = []
    if git("status", "--porcelain", cwd=path):
        reasons.append("dirty")
    if not git_succeeds("merge-base", "--is-ancestor", branch, "staging", cwd=path):
        reasons.append("unmerged")
    try:
        slug = branch_slug(branch)
        projects = running_projects(f"charting-dev-{slug}") + running_projects(
            f"charting-stack-{slug}"
        )
        if projects:
            reasons.append("running:" + ",".join(projects))
    except SystemExit:
        reasons.append("Docker status unavailable")
    return reasons


def pre_staging_archive_reasons(branch: str, path: Path) -> list[str]:
    """Return blockers for removing a published local checkout before staging exists.

    This is deliberately separate from normal ``close``.  It does not claim that a
    topic was accepted into staging; it only proves that the local checkout has no
    source that is missing from the synchronized master branch.  The remote branch
    and its tracked workstream record are retained as the durable audit trail.
    """
    reasons: list[str] = []
    integration_path = branch_path("master")
    if path == integration_path:
        reasons.append("root integration checkout")
    expected_root = common_root() / ".ai" / "worktrees"
    if path.parent != expected_root:
        reasons.append("worktree is outside .ai/worktrees")
    if git("status", "--porcelain", cwd=path):
        reasons.append("dirty")
    if git_succeeds("rev-parse", "--verify", "MERGE_HEAD", cwd=path):
        reasons.append("merge in progress")
    if not git_succeeds("merge-base", "--is-ancestor", branch, "master", cwd=path):
        reasons.append("branch contains commits not published on master")
    local_sha = git("rev-parse", "HEAD", cwd=path, check=False)
    remote_sha = git("rev-parse", f"origin/{branch}", cwd=path, check=False)
    if not local_sha or not remote_sha:
        reasons.append("remote branch is unavailable")
    elif local_sha != remote_sha:
        reasons.append("local branch is not synchronized with its remote")
    master_path = branch_path("master")
    if git("status", "--porcelain", cwd=master_path):
        reasons.append("master is dirty")
    if git("diff", "--check", cwd=master_path):
        reasons.append("master has whitespace errors")
    local_master = git("rev-parse", "refs/heads/master", cwd=master_path, check=False)
    remote_master = git(
        "rev-parse", "refs/remotes/origin/master", cwd=master_path, check=False
    )
    if not local_master or not remote_master or local_master != remote_master:
        reasons.append("master is not synchronized with origin/master")
    try:
        slug = branch_slug(branch)
        projects = running_projects(f"charting-dev-{slug}") + running_projects(
            f"charting-stack-{slug}"
        )
        if projects:
            reasons.append("running:" + ",".join(projects))
    except SystemExit as exc:
        reasons.append(str(exc))
    return reasons


def overview() -> None:
    git("fetch", "origin")
    # During the one-time staging migration there is no staging ref yet. The
    # overview must remain usable so the human can see the worktree inventory
    # and what cannot be closed before bootstrapping. Once staging exists it is
    # the sole comparison line.
    comparison_base = (
        "staging"
        if git_succeeds("rev-parse", "--verify", "refs/heads/staging")
        else "master"
    )
    rows: list[dict[str, object]] = []
    for record in worktree_records():
        branch = record.get("branch", "(unknown)")
        path = Path(record["path"])
        if not path.exists() or not (path / ".git").exists():
            rows.append(
                {
                    "branch": branch,
                    "path": str(path),
                    "kind": "stale-git-worktree-record",
                    "close": "remove with git worktree prune after inspection",
                    "size_bytes": 0,
                }
            )
            continue
        if branch in {"master", "staging", "(detached)"}:
            kind = "legacy-integration-artifact" if branch == "(detached)" else branch
            rows.append(
                {
                    "branch": branch,
                    "path": str(path),
                    "kind": kind,
                    "size_bytes": size_bytes(path),
                }
            )
            continue
        behind, ahead = git(
            "rev-list",
            "--left-right",
            "--count",
            f"{comparison_base}...{branch}",
            cwd=path,
        ).split()
        plan = plan_values(path, branch)
        reasons = closure_reasons(branch, path)
        pre_staging_reasons = pre_staging_archive_reasons(branch, path)
        rows.append(
            {
                "branch": branch,
                "path": str(path),
                "goal": plan.get("goal", "unrecorded"),
                "workstream_status": plan.get("status", "missing"),
                "comparison_base": comparison_base,
                "ahead": int(ahead),
                "behind": int(behind),
                "dirty": bool(git("status", "--porcelain", cwd=path)),
                "remote_synchronized": git("rev-parse", "HEAD", cwd=path)
                == git("rev-parse", f"origin/{branch}", cwd=path, check=False),
                "size_bytes": size_bytes(path),
                "close": "safe" if not reasons else "blocked: " + "; ".join(reasons),
                "pre_staging_archive": (
                    "eligible"
                    if not pre_staging_reasons
                    else "blocked: " + "; ".join(pre_staging_reasons)
                ),
            }
        )
    print(json.dumps(rows, indent=2))


def archive(branch: str, confirm: str) -> None:
    if confirm != branch:
        raise SystemExit("archive confirmation must exactly match BRANCH")
    path = branch_path(branch)
    if path == repo_root():
        raise SystemExit("refusing to archive the root integration checkout")
    reasons = closure_reasons(branch, path)
    if reasons:
        raise SystemExit("refusing to archive: " + "; ".join(reasons))
    values = plan_values(path, branch)
    if values.get("status") not in {"blocked", "closed"}:
        raise SystemExit(
            "archive requires workstream status blocked or closed with its reason recorded"
        )
    git("worktree", "remove", str(path))
    git("branch", "-D", branch)
    print(
        f"archived local worktree and branch {branch}; remote audit branch was retained"
    )


def archive_pre_staging(branch: str, confirm: str, reason: str) -> None:
    """Remove only a published local duplicate while staging is not bootstrapped.

    This command is for local storage housekeeping, not semantic branch closure.
    It therefore accepts an explicit operator reason but intentionally leaves both
    the remote branch and its tracked workstream record untouched.
    """
    if confirm != branch:
        raise SystemExit("pre-staging archive confirmation must exactly match BRANCH")
    if not reason.strip():
        raise SystemExit("pre-staging archive requires a non-empty reason")
    path = branch_path(branch)
    reasons = pre_staging_archive_reasons(branch, path)
    if reasons:
        raise SystemExit("refusing pre-staging archive: " + "; ".join(reasons))
    git("worktree", "remove", str(path))
    git("branch", "-d", branch)
    print(
        f"archived local checkout for {branch} ({reason.strip()}); "
        "remote branch and tracked workstream record were retained"
    )


def archive_subsumed(branch: str, parent: str, confirm: str, reason: str) -> None:
    """Remove a local branch already contained in one cumulative parent branch.

    This is the counterpart to pre-staging archive for a dependency chain.  It
    proves containment in the named parent (not in master), requires both local
    branches to match their remotes, and deletes neither remote history nor the
    parent checkout.  It is not a merge or a semantic closure operation.
    """
    if confirm != branch:
        raise SystemExit("subsumed archive confirmation must exactly match BRANCH")
    if branch == parent:
        raise SystemExit("a branch cannot be subsumed by itself")
    if not reason.strip():
        raise SystemExit("subsumed archive requires a non-empty reason")
    path = branch_path(branch)
    parent_path = branch_path(parent)
    integration_path = branch_path("master")
    if path == integration_path or parent_path == integration_path:
        raise SystemExit("refusing to archive the root integration checkout")
    expected_root = common_root() / ".ai" / "worktrees"
    if path.parent != expected_root:
        raise SystemExit("worktree is outside .ai/worktrees")
    for label, checkout, ref in (
        ("branch", path, branch),
        ("parent", parent_path, parent),
    ):
        if git("status", "--porcelain", cwd=checkout):
            raise SystemExit(f"{label} worktree is dirty")
        if git_succeeds("rev-parse", "--verify", "MERGE_HEAD", cwd=checkout):
            raise SystemExit(f"{label} worktree has a merge in progress")
        local_sha = git("rev-parse", "HEAD", cwd=checkout, check=False)
        remote_sha = git("rev-parse", f"origin/{ref}", cwd=checkout, check=False)
        if not local_sha or not remote_sha or local_sha != remote_sha:
            raise SystemExit(f"{label} branch is not synchronized with its remote")
    if not git_succeeds("merge-base", "--is-ancestor", branch, parent, cwd=parent_path):
        raise SystemExit("branch is not fully contained in the named parent")
    try:
        slug = branch_slug(branch)
        projects = running_projects(f"charting-dev-{slug}") + running_projects(
            f"charting-stack-{slug}"
        )
        if projects:
            raise SystemExit(
                "branch has running managed Compose projects: " + ", ".join(projects)
            )
    except SystemExit:
        raise
    git("worktree", "remove", str(path))
    git("branch", "-d", branch, cwd=parent_path)
    print(
        f"archived local checkout for {branch} as subsumed by {parent} "
        f"({reason.strip()}); remote branch and tracked workstream record were retained"
    )


def operational_tail_reasons(branch: str, path: Path) -> list[str]:
    """Return blockers for archiving a closed, record-only branch tail.

    This is intentionally narrower than the pre-staging duplicate path. It is
    for a branch whose implementation has already been integrated into master,
    while a later commit only refreshed that branch's own operational record.
    The remote branch remains the audit trail; no product or deployment source
    may be discarded by this command.
    """
    reasons: list[str] = []
    if git_succeeds("rev-parse", "--verify", "refs/heads/staging") or git_succeeds(
        "rev-parse", "--verify", "refs/remotes/origin/staging"
    ):
        reasons.append(
            "staging is bootstrapped; use normal staging integration and close instead"
        )
    integration_path = branch_path("master")
    expected_root = common_root() / ".ai" / "worktrees"
    if path == integration_path:
        reasons.append("root integration checkout")
    if path.parent != expected_root:
        reasons.append("worktree is outside .ai/worktrees")
    if git("status", "--porcelain", cwd=path):
        reasons.append("dirty")
    if git_succeeds("rev-parse", "--verify", "MERGE_HEAD", cwd=path):
        reasons.append("merge in progress")
    local_sha = git("rev-parse", "HEAD", cwd=path, check=False)
    remote_sha = git("rev-parse", f"origin/{branch}", cwd=path, check=False)
    if not local_sha or not remote_sha:
        reasons.append("remote branch is unavailable")
    elif local_sha != remote_sha:
        reasons.append("local branch is not synchronized with its remote")
    master_path = branch_path("master")
    if git("status", "--porcelain", cwd=master_path):
        reasons.append("master is dirty")
    if git("diff", "--check", cwd=master_path):
        reasons.append("master has whitespace errors")
    local_master = git("rev-parse", "refs/heads/master", cwd=master_path, check=False)
    remote_master = git(
        "rev-parse", "refs/remotes/origin/master", cwd=master_path, check=False
    )
    if not local_master or not remote_master or local_master != remote_master:
        reasons.append("master is not synchronized with origin/master")
    if not git_succeeds("merge-base", "--is-ancestor", branch, "master", cwd=path):
        base = git("merge-base", "master", branch, cwd=path, check=False)
        changed = (
            git(
                "diff", "--name-only", f"{base}..{branch}", cwd=path, check=False
            ).splitlines()
            if base
            else []
        )
        expected_prefix = f"ops/workstreams/{branch_slug(branch)}/"
        if not changed or any(not item.startswith(expected_prefix) for item in changed):
            reasons.append(
                "branch contains unmerged files outside its own workstream record"
            )
    values = plan_values(path, branch)
    if values.get("status") not in {"closed", "superseded"}:
        reasons.append("workstream status is not closed or superseded")
    if not values.get("closure_summary"):
        reasons.append("workstream closure_summary is missing")
    try:
        slug = branch_slug(branch)
        projects = running_projects(f"charting-dev-{slug}") + running_projects(
            f"charting-stack-{slug}"
        )
        if projects:
            reasons.append("running:" + ",".join(projects))
    except SystemExit as exc:
        reasons.append(str(exc))
    return reasons


def archive_operational_tail(branch: str, confirm: str, reason: str) -> None:
    """Remove only a closed, record-only local branch tail before staging bootstrap."""
    if confirm != branch:
        raise SystemExit("operational-tail confirmation must exactly match BRANCH")
    if not reason.strip():
        raise SystemExit("operational-tail archive requires a non-empty reason")
    path = branch_path(branch)
    reasons = operational_tail_reasons(branch, path)
    if reasons:
        raise SystemExit("refusing operational-tail archive: " + "; ".join(reasons))
    git("worktree", "remove", str(path))
    # The branch is intentionally not an ancestor of master because its final
    # commit is the durable closure record. The guarded checks above prove that
    # the remote branch is the preserved source of that record.
    git("branch", "-D", branch)
    print(
        f"archived local operational tail for {branch} ({reason.strip()}); "
        "remote branch and tracked workstream record were retained"
    )


def running_projects(prefix: str) -> list[str]:
    if not shutil.which("docker"):
        raise SystemExit("docker is required to prove that the worktree is not running")
    result = subprocess.run(
        ["docker", "ps", "--format", '{{.Label "com.docker.compose.project"}}'],
        text=True,
        capture_output=True,
    )
    if result.returncode:
        raise SystemExit("could not inspect Docker; refusing to close the worktree")
    return sorted(
        set(
            line for line in result.stdout.splitlines() if line.startswith(prefix + "-")
        )
    )


def green_receipt_covers(attempts: Path, branch: str, source_sha: str) -> bool:
    for receipt in attempts.glob("*.json") if attempts.exists() else []:
        try:
            data = json.loads(receipt.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or data.get("state") != "green":
            continue
        sources = data.get("sources")
        if not isinstance(sources, list):
            continue
        if any(
            isinstance(item, dict)
            and item.get("branch") == branch
            and item.get("sha") == source_sha
            for item in sources
        ):
            return True
    return False


def close(branch: str) -> None:
    path = branch_path(branch)
    if path == repo_root():
        raise SystemExit("refusing to close the root integration checkout")
    if git("status", "--porcelain", cwd=path):
        raise SystemExit(
            "worktree is dirty; commit or account for changes before closing"
        )
    plan = plan_values(path, branch)
    if plan.get("status") not in {"ready_for_integration", "integrated", "closed"}:
        raise SystemExit(
            "workstream is not closure-authorized; finish human review and record ready_for_integration"
        )
    source_sha = git("rev-parse", "HEAD", cwd=path)
    attempts = common_root() / ".ai" / "staging-attempts"
    green = green_receipt_covers(attempts, branch, source_sha)
    if not green:
        raise SystemExit(
            "no green staging receipt covers this exact source SHA; keep the worktree until staging CI passes"
        )
    if not git_succeeds("merge-base", "--is-ancestor", branch, "staging", cwd=path):
        raise SystemExit("worktree is not merged into staging")
    slug = branch_slug(branch)
    projects = running_projects(f"charting-dev-{slug}") + running_projects(
        f"charting-stack-{slug}"
    )
    if projects:
        raise SystemExit(
            f"worktree has running managed Compose projects: {', '.join(projects)}"
        )
    git("worktree", "remove", str(path))
    git("branch", "-d", branch)


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("create")
    p.add_argument("branch")
    p.add_argument("--request", required=True)
    p.add_argument("--base", default="staging")
    p.add_argument("--dependency-authorization", default="")
    p.add_argument("--remediation", action="store_true")
    p = sub.add_parser("status")
    p.add_argument("branch")
    p = sub.add_parser("close")
    p.add_argument("branch")
    p = sub.add_parser("archive")
    p.add_argument("branch")
    p.add_argument("--confirm", required=True)
    p.add_argument(
        "--pre-staging",
        action="store_true",
        help="archive a clean branch already published on master before staging exists",
    )
    p.add_argument(
        "--reason",
        default="",
        help="human-readable local-storage disposition for pre-staging archive",
    )
    p = sub.add_parser("archive-subsumed")
    p.add_argument("branch")
    p.add_argument("--parent", required=True)
    p.add_argument("--confirm", required=True)
    p.add_argument(
        "--reason",
        required=True,
        help="why this local checkout is redundant under the named parent",
    )
    p = sub.add_parser("archive-operational-tail")
    p.add_argument("branch")
    p.add_argument("--confirm", required=True)
    p.add_argument(
        "--reason",
        required=True,
        help="why this closed record-only tail is locally redundant",
    )
    sub.add_parser("list")
    sub.add_parser("overview")
    args = parser.parse_args()
    if args.command == "create":
        create(
            args.branch,
            args.request,
            args.base,
            args.dependency_authorization,
            args.remediation,
        )
    elif args.command == "status":
        status(args.branch)
    elif args.command == "close":
        close(args.branch)
    elif args.command == "archive":
        if args.pre_staging:
            archive_pre_staging(args.branch, args.confirm, args.reason)
        else:
            archive(args.branch, args.confirm)
    elif args.command == "archive-subsumed":
        archive_subsumed(args.branch, args.parent, args.confirm, args.reason)
    elif args.command == "archive-operational-tail":
        archive_operational_tail(args.branch, args.confirm, args.reason)
    elif args.command == "overview":
        overview()
    else:
        print(json.dumps(worktree_records(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
