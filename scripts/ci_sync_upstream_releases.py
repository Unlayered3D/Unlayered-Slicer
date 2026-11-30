#!/usr/bin/env python3
"""Check for and merge new stable upstream releases from Unlayered Slicer and OrcaSlicer.

Subcommands:
  check  Query the GitHub Releases API for newer stable releases than the current
         baseline (version.inc + .github/upstream-sync.json) and output a JSON plan.
         Runs without needing full git history so scheduled polls stay fast.
  sync   Fetch each planned upstream tag, attempt a --no-ff merge into a dedicated
         sync/<upstream>-<tag> branch, and either open a Pull Request (on clean merge)
         or open/update a GitHub Issue listing conflicts and resolution steps.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_FILE = REPO_ROOT / ".github" / "upstream-sync.json"
DEFAULT_VERSION_FILE = REPO_ROOT / "version.inc"

UPSTREAM_SPECS: dict[str, dict[str, str]] = {
    "unlayered": {
        "display_name": "Unlayered Slicer",
        "default_repo": "Unlayered3D/Unlayered-Slicer",
        "version_var": "UNLAYERED_VERSION",
    },
    "orca": {
        "display_name": "OrcaSlicer",
        "default_repo": "OrcaSlicer/OrcaSlicer",
        "version_var": "ORCA_BASE_VERSION",
    },
}

SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-(.+))?$")
SYNC_LABEL = "upstream-sync"
SYNC_LABEL_COLOR = "0e8a16"
SYNC_LABEL_DESC = "Automated sync of stable releases from upstream repositories"


@dataclasses.dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: Optional[str] = None

    def sort_key(self) -> tuple[int, int, int, int, str]:
        # Standard semver precedence: 2.5.0-dev < 2.5.0
        return (
            self.major,
            self.minor,
            self.patch,
            0 if self.prerelease is not None else 1,
            self.prerelease or "",
        )

    def __lt__(self, other: "SemVer") -> bool:
        return self.sort_key() < other.sort_key()

    def __le__(self, other: "SemVer") -> bool:
        return self.sort_key() <= other.sort_key()

    def __gt__(self, other: "SemVer") -> bool:
        return self.sort_key() > other.sort_key()

    def __ge__(self, other: "SemVer") -> bool:
        return self.sort_key() >= other.sort_key()

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{self.prerelease}" if self.prerelease else base


def parse_version(raw: str) -> Optional[SemVer]:
    """Parse a tag or version string like 'v2.5.0', '0.1.10', or '2.5.0-dev'."""
    m = SEMVER_RE.match(raw.strip())
    if not m:
        return None
    return SemVer(int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4))


def read_version_inc(path: Path) -> dict[str, str]:
    """Extract set(KEY "VALUE") variables from version.inc."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    text = path.read_text(encoding="utf-8")
    for m in re.finditer(r'set\(\s*([A-Z0-9_]+)\s+"([^"]+)"\s*\)', text):
        values[m.group(1)] = m.group(2)
    return values


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "upstreams": {
                key: {
                    "repo": spec["default_repo"],
                    "last_merged_tag": None,
                    "last_merged_sha": None,
                }
                for key, spec in UPSTREAM_SPECS.items()
            }
        }
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def effective_baseline(upstream_key: str, state: dict[str, Any], version_inc: dict[str, str]) -> Optional[SemVer]:
    """Return the higher of version.inc's baseline and upstream-sync.json's last_merged_tag."""
    candidates: list[SemVer] = []
    var_name = UPSTREAM_SPECS[upstream_key]["version_var"]
    if var_name in version_inc:
        v = parse_version(version_inc[var_name])
        if v is not None:
            candidates.append(v)

    entry = state.get("upstreams", {}).get(upstream_key, {})
    last_tag = entry.get("last_merged_tag")
    if isinstance(last_tag, str) and last_tag:
        v = parse_version(last_tag)
        if v is not None:
            candidates.append(v)

    return max(candidates) if candidates else None


def is_stable_release(release: dict[str, Any]) -> bool:
    if release.get("draft") or release.get("prerelease"):
        return False
    tag = str(release.get("tag_name") or "")
    ver = parse_version(tag)
    return ver is not None and ver.prerelease is None


def select_latest_new_release(
    releases: list[dict[str, Any]],
    baseline: Optional[SemVer],
    explicit_tag: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Pick the newest stable release strictly greater than baseline, or match explicit_tag."""
    if explicit_tag:
        for rel in releases:
            if rel.get("tag_name") == explicit_tag:
                return rel
        return None

    best: Optional[tuple[SemVer, dict[str, Any]]] = None
    for rel in releases:
        if not is_stable_release(rel):
            continue
        ver = parse_version(str(rel["tag_name"]))
        assert ver is not None
        if baseline is not None and not (ver > baseline):
            continue
        if best is None or ver > best[0]:
            best = (ver, rel)
    return best[1] if best is not None else None


def sync_branch_name(upstream_key: str, tag: str) -> str:
    safe_tag = re.sub(r"[^A-Za-z0-9._-]", "-", tag)
    return f"sync/{upstream_key}-{safe_tag}"


def conflict_issue_title(upstream_key: str, tag: str) -> str:
    display = UPSTREAM_SPECS[upstream_key]["display_name"]
    return f"Upstream sync conflict: {display} {tag}"


def pr_title(upstream_key: str, tag: str) -> str:
    display = UPSTREAM_SPECS[upstream_key]["display_name"]
    return f"Merge {display} {tag}"


class GitHubAPI:
    def __init__(self, token: Optional[str], api_base: str = "https://api.github.com"):
        self.token = token
        self.api_base = api_base.rstrip("/")

    def request(self, method: str, path: str, body: Optional[dict[str, Any]] = None) -> Any:
        url = path if path.startswith("http") else f"{self.api_base}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "Unlayered-Slicer-upstream-sync",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GitHub API {method} {url} failed ({e.code}): {detail}") from e

    def list_releases(self, repo: str, per_page: int = 30) -> list[dict[str, Any]]:
        return self.request("GET", f"/repos/{repo}/releases?per_page={per_page}") or []

    def get_release_by_tag(self, repo: str, tag: str) -> Optional[dict[str, Any]]:
        encoded = urllib.parse.quote(tag, safe="")
        try:
            return self.request("GET", f"/repos/{repo}/releases/tags/{encoded}")
        except RuntimeError as e:
            if "(404)" in str(e):
                return None
            raise

    def find_open_pr(self, repo: str, head_branch: str) -> Optional[dict[str, Any]]:
        owner = repo.split("/", 1)[0]
        head = urllib.parse.quote(f"{owner}:{head_branch}", safe="")
        prs = self.request("GET", f"/repos/{repo}/pulls?state=open&head={head}") or []
        return prs[0] if prs else None

    def create_pr(
        self,
        repo: str,
        title: str,
        head: str,
        base: str,
        body: str,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/repos/{repo}/pulls",
            {"title": title, "head": head, "base": base, "body": body},
        )

    def ensure_label(self, repo: str, name: str, color: str, description: str) -> None:
        encoded = urllib.parse.quote(name, safe="")
        try:
            self.request("GET", f"/repos/{repo}/labels/{encoded}")
            return
        except RuntimeError as e:
            if "(404)" not in str(e):
                raise
        try:
            self.request(
                "POST",
                f"/repos/{repo}/labels",
                {"name": name, "color": color, "description": description},
            )
        except RuntimeError as e:
            # Ignore race if created concurrently (422 already_exists).
            if "(422)" not in str(e):
                raise

    def find_open_issue(self, repo: str, title: str, label: str) -> Optional[dict[str, Any]]:
        encoded_label = urllib.parse.quote(label, safe="")
        issues = self.request(
            "GET",
            f"/repos/{repo}/issues?state=open&labels={encoded_label}&per_page=100",
        ) or []
        for issue in issues:
            if "pull_request" not in issue and issue.get("title") == title:
                return issue
        return None

    def create_issue(self, repo: str, title: str, body: str, labels: list[str]) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/repos/{repo}/issues",
            {"title": title, "body": body, "labels": labels},
        )

    def update_issue(
        self,
        repo: str,
        number: int,
        body: Optional[str] = None,
        state: Optional[str] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if body is not None:
            payload["body"] = body
        if state is not None:
            payload["state"] = state
        return self.request("PATCH", f"/repos/{repo}/issues/{number}", payload)

    def comment_issue(self, repo: str, number: int, body: str) -> dict[str, Any]:
        return self.request("POST", f"/repos/{repo}/issues/{number}/comments", {"body": body})

    def add_labels(self, repo: str, number: int, labels: list[str]) -> None:
        self.request("POST", f"/repos/{repo}/issues/{number}/labels", {"labels": labels})


def run_git(
    args: list[str],
    cwd: Path,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (rc={proc.returncode}):\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    return proc


def write_github_output(outputs: dict[str, str]) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as fh:
        for key, value in outputs.items():
            if "\n" in value:
                delim = "EOF_UPSTREAM_SYNC"
                fh.write(f"{key}<<{delim}\n{value}\n{delim}\n")
            else:
                fh.write(f"{key}={value}\n")


def build_pr_body(
    upstream_key: str,
    upstream_repo: str,
    tag: str,
    release_url: str,
    upstream_sha: str,
    base_branch: str,
    merge_base_sha: Optional[str],
    commit_count: Optional[int],
) -> str:
    display = UPSTREAM_SPECS[upstream_key]["display_name"]
    lines = [
        f"Automated merge of stable release **{tag}** from [{upstream_repo}](https://github.com/{upstream_repo}).",
        "",
        f"- **Release:** [{display} {tag}]({release_url})" if release_url else f"- **Release:** `{display} {tag}`",
        f"- **Upstream commit:** `{upstream_sha}`",
    ]
    if merge_base_sha:
        lines.append(f"- **Merge base:** `{merge_base_sha}`")
    if commit_count is not None:
        lines.append(f"- **Upstream commits merged:** {commit_count}")
    lines.extend(
        [
            "",
            "> [!IMPORTANT]",
            f"> Merge this PR into `{base_branch}` using **Create a merge commit** (not squash or rebase) so Git preserves the upstream parent commit as the merge base for future releases.",
        ]
    )
    return "\n".join(lines) + "\n"


def build_conflict_issue_body(
    upstream_key: str,
    upstream_repo: str,
    tag: str,
    release_url: str,
    upstream_sha: str,
    base_branch: str,
    base_sha: str,
    branch: str,
    conflicted_files: list[str],
    state_file_rel: str,
) -> str:
    display = UPSTREAM_SPECS[upstream_key]["display_name"]
    shown = conflicted_files[:100]
    file_list = "\n".join(f"- `{f}`" for f in shown)
    if len(conflicted_files) > len(shown):
        file_list += f"\n- *... and {len(conflicted_files) - len(shown)} more files*"

    remote_name = f"upstream-{upstream_key}"
    lines = [
        f"<!-- upstream-sync:base={base_sha} -->",
        f"Attempting to automatically merge **{display} `{tag}`** from `{upstream_repo}` into `{base_branch}` (`{base_sha[:10]}`) hit merge conflicts.",
        "",
        f"- **Release:** [{display} {tag}]({release_url})" if release_url else f"- **Release:** `{display} {tag}`",
        f"- **Upstream commit:** `{upstream_sha}`",
        f"- **Conflicted files ({len(conflicted_files)}):**",
        "",
        file_list or "- *(none reported by git diff --diff-filter=U; check merge output)*",
        "",
        "### Resolve locally",
        "```bash",
        f"git fetch origin {base_branch}",
        f"git checkout -B {branch} origin/{base_branch}",
        f"git remote add {remote_name} https://github.com/{upstream_repo}.git 2>/dev/null || true",
        f"git fetch --no-tags {remote_name} refs/tags/{tag}:refs/remotes/{remote_name}/{tag}",
        f"git -c merge.renamelimit=20000 merge --no-ff --no-commit refs/remotes/{remote_name}/{tag}",
        "# Resolve the conflicts listed above, then update the sync state and commit:",
        f"# Update {state_file_rel}: set upstreams.{upstream_key}.last_merged_tag = \"{tag}\" and last_merged_sha = \"{upstream_sha}\"",
        f"git add {state_file_rel}",
        f"git commit -m \"Merge {upstream_repo} {tag}\"",
        f"git push -u origin {branch}",
        "```",
        "",
        f"Then open a Pull Request from `{branch}` into `{base_branch}` and merge it with **Create a merge commit** (not squash-merge) so future upstream releases share this merge base.",
    ]
    return "\n".join(lines) + "\n"


def attempt_merge(
    repo_root: Path,
    upstream_key: str,
    upstream_repo: str,
    upstream_url: str,
    tag: str,
    base_branch: str,
    state_file: Path,
) -> dict[str, Any]:
    """Fetch upstream tag into repo_root and attempt a --no-ff merge on a sync branch.

    Returns a dict describing the result:
      status: 'already_merged' | 'clean' | 'conflict'
    """
    branch = sync_branch_name(upstream_key, tag)
    fetch_ref = f"refs/remotes/upstream-{upstream_key}/{tag}"

    run_git(["fetch", "--no-tags", upstream_url, f"refs/tags/{tag}:{fetch_ref}"], cwd=repo_root)
    upstream_sha = run_git(["rev-parse", f"{fetch_ref}^{{commit}}"], cwd=repo_root).stdout.strip()

    # Check whether base_branch already contains this commit.
    ancestor = run_git(["merge-base", "--is-ancestor", upstream_sha, base_branch], cwd=repo_root, check=False)
    if ancestor.returncode == 0:
        return {
            "status": "already_merged",
            "branch": branch,
            "upstream_sha": upstream_sha,
        }

    mb_proc = run_git(["merge-base", base_branch, upstream_sha], cwd=repo_root, check=False)
    merge_base_sha = mb_proc.stdout.strip() if mb_proc.returncode == 0 else None

    commit_count: Optional[int] = None
    if merge_base_sha:
        cnt_proc = run_git(["rev-list", "--count", f"{merge_base_sha}..{upstream_sha}"], cwd=repo_root, check=False)
        if cnt_proc.returncode == 0 and cnt_proc.stdout.strip().isdigit():
            commit_count = int(cnt_proc.stdout.strip())

    run_git(["checkout", "-B", branch, base_branch], cwd=repo_root)

    merge_proc = run_git(
        ["-c", "merge.renamelimit=20000", "merge", "--no-ff", "--no-commit", upstream_sha],
        cwd=repo_root,
        check=False,
    )
    if merge_proc.returncode != 0:
        unmerged = run_git(["diff", "--name-only", "--diff-filter=U"], cwd=repo_root, check=False)
        conflicted = [line.strip() for line in unmerged.stdout.splitlines() if line.strip()]
        run_git(["merge", "--abort"], cwd=repo_root, check=False)
        run_git(["checkout", base_branch], cwd=repo_root)
        run_git(["branch", "-D", branch], cwd=repo_root, check=False)
        return {
            "status": "conflict",
            "branch": branch,
            "upstream_sha": upstream_sha,
            "merge_base_sha": merge_base_sha,
            "commit_count": commit_count,
            "conflicted_files": conflicted,
            "stderr": merge_proc.stderr.strip(),
        }

    # Clean merge: update state file inside the merge commit so merging the PR advances state.
    state = load_state(state_file)
    state.setdefault("upstreams", {}).setdefault(upstream_key, {})
    state["upstreams"][upstream_key]["repo"] = upstream_repo
    state["upstreams"][upstream_key]["last_merged_tag"] = tag
    state["upstreams"][upstream_key]["last_merged_sha"] = upstream_sha
    save_state(state_file, state)

    rel_state = state_file.resolve().relative_to(repo_root.resolve()).as_posix()
    run_git(["add", rel_state], cwd=repo_root)
    run_git(
        ["commit", "-m", f"Merge {upstream_repo} {tag}"],
        cwd=repo_root,
    )
    head_sha = run_git(["rev-parse", "HEAD"], cwd=repo_root).stdout.strip()
    run_git(["checkout", base_branch], cwd=repo_root)

    return {
        "status": "clean",
        "branch": branch,
        "upstream_sha": upstream_sha,
        "merge_commit_sha": head_sha,
        "merge_base_sha": merge_base_sha,
        "commit_count": commit_count,
    }


def cmd_check(args: argparse.Namespace) -> int:
    state = load_state(Path(args.state_file))
    version_inc = read_version_inc(Path(args.version_file))
    api = GitHubAPI(token=args.token)
    target_repo = args.target_repo

    keys = list(UPSTREAM_SPECS.keys()) if args.upstream == "all" else [args.upstream]
    if args.tag and len(keys) != 1:
        raise SystemExit("--tag requires --upstream to be a single upstream ('unlayered' or 'orca').")

    plan: list[dict[str, Any]] = []
    for key in keys:
        entry = state.get("upstreams", {}).get(key, {})
        upstream_repo = entry.get("repo") or UPSTREAM_SPECS[key]["default_repo"]
        baseline = effective_baseline(key, state, version_inc)

        if args.tag:
            rel = api.get_release_by_tag(upstream_repo, args.tag)
            if rel is None:
                # Allow syncing a raw git tag even if it has no GitHub Release entry.
                rel = {"tag_name": args.tag, "html_url": f"https://github.com/{upstream_repo}/releases/tag/{args.tag}"}
        else:
            releases = api.list_releases(upstream_repo)
            rel = select_latest_new_release(releases, baseline)

        if rel is None:
            print(f"[{key}] {upstream_repo}: no stable release newer than baseline {baseline}")
            continue

        tag = str(rel["tag_name"])
        branch = sync_branch_name(key, tag)
        if target_repo and not args.force:
            existing_pr = api.find_open_pr(target_repo, branch)
            if existing_pr:
                print(f"[{key}] {upstream_repo} {tag}: open PR #{existing_pr['number']} already exists; skipping")
                continue
            if args.base_sha:
                existing_issue = api.find_open_issue(target_repo, conflict_issue_title(key, tag), SYNC_LABEL)
                if existing_issue and f"<!-- upstream-sync:base={args.base_sha} -->" in str(existing_issue.get("body") or ""):
                    print(
                        f"[{key}] {upstream_repo} {tag}: conflict issue #{existing_issue['number']} "
                        f"already recorded for base {args.base_sha[:10]}; skipping"
                    )
                    continue

        print(f"[{key}] {upstream_repo}: found new release {tag} (baseline: {baseline})")
        plan.append(
            {
                "upstream": key,
                "repo": upstream_repo,
                "tag": tag,
                "release_url": str(rel.get("html_url") or ""),
            }
        )

    plan_json = json.dumps(plan)
    write_github_output(
        {
            "has_updates": "true" if plan else "false",
            "plan": plan_json,
        }
    )
    print(f"Plan: {plan_json}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    plan: list[dict[str, Any]] = json.loads(args.plan)
    if not plan:
        print("Nothing to sync.")
        return 0

    repo_root = Path(args.repo_root).resolve()
    state_file = Path(args.state_file).resolve()
    rel_state = state_file.relative_to(repo_root).as_posix()
    base_branch = args.base_branch
    api = GitHubAPI(token=args.token)
    target_repo = args.target_repo

    for item in plan:
        key = item["upstream"]
        upstream_repo = item["repo"]
        tag = item["tag"]
        release_url = item.get("release_url", "")
        upstream_url = f"https://github.com/{upstream_repo}.git"

        print(f"=== Syncing {key}: {upstream_repo} {tag} ===")
        res = attempt_merge(
            repo_root=repo_root,
            upstream_key=key,
            upstream_repo=upstream_repo,
            upstream_url=upstream_url,
            tag=tag,
            base_branch=base_branch,
            state_file=state_file,
        )
        status = res["status"]
        branch = res["branch"]
        upstream_sha = res["upstream_sha"]
        print(f"Result for {key} {tag}: {status} (upstream sha {upstream_sha})")

        if status == "already_merged":
            continue

        if args.dry_run:
            if status == "conflict":
                print(f"[dry-run] Conflicted files ({len(res['conflicted_files'])}): {res['conflicted_files'][:20]}")
            else:
                print(f"[dry-run] Clean merge created locally on branch {branch} ({res['merge_commit_sha']})")
            continue

        if not target_repo:
            raise SystemExit("--target-repo is required unless --dry-run is set.")

        api.ensure_label(target_repo, SYNC_LABEL, SYNC_LABEL_COLOR, SYNC_LABEL_DESC)
        base_sha = run_git(["rev-parse", base_branch], cwd=repo_root).stdout.strip()

        if status == "clean":
            run_git(["push", "--force", "origin", f"{branch}:{branch}"], cwd=repo_root)
            existing_pr = api.find_open_pr(target_repo, branch)
            if existing_pr:
                pr_number = existing_pr["number"]
                pr_url = existing_pr["html_url"]
                print(f"Updated existing PR #{pr_number}: {pr_url}")
            else:
                body = build_pr_body(
                    upstream_key=key,
                    upstream_repo=upstream_repo,
                    tag=tag,
                    release_url=release_url,
                    upstream_sha=upstream_sha,
                    base_branch=base_branch,
                    merge_base_sha=res.get("merge_base_sha"),
                    commit_count=res.get("commit_count"),
                )
                pr = api.create_pr(
                    repo=target_repo,
                    title=pr_title(key, tag),
                    head=branch,
                    base=base_branch,
                    body=body,
                )
                pr_number = pr["number"]
                pr_url = pr["html_url"]
                api.add_labels(target_repo, pr_number, [SYNC_LABEL])
                print(f"Opened PR #{pr_number}: {pr_url}")

            # If an earlier run opened a conflict issue for this release, close it now that it merges cleanly.
            existing_issue = api.find_open_issue(target_repo, conflict_issue_title(key, tag), SYNC_LABEL)
            if existing_issue:
                api.comment_issue(
                    target_repo,
                    existing_issue["number"],
                    f"This release now merges cleanly against `{base_branch}` (`{base_sha[:10]}`). Opened PR #{pr_number}: {pr_url}",
                )
                api.update_issue(target_repo, existing_issue["number"], state="closed")
                print(f"Closed superseded conflict issue #{existing_issue['number']}")
        elif status == "conflict":
            title = conflict_issue_title(key, tag)
            body = build_conflict_issue_body(
                upstream_key=key,
                upstream_repo=upstream_repo,
                tag=tag,
                release_url=release_url,
                upstream_sha=upstream_sha,
                base_branch=base_branch,
                base_sha=base_sha,
                branch=branch,
                conflicted_files=res["conflicted_files"],
                state_file_rel=rel_state,
            )
            existing_issue = api.find_open_issue(target_repo, title, SYNC_LABEL)
            if existing_issue:
                api.update_issue(target_repo, existing_issue["number"], body=body)
                print(f"Updated existing conflict issue #{existing_issue['number']}: {existing_issue['html_url']}")
            else:
                issue = api.create_issue(target_repo, title, body, [SYNC_LABEL])
                print(f"Opened conflict issue #{issue['number']}: {issue['html_url']}")

    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help="Check upstream repos for newer stable releases")
    p_check.add_argument("--upstream", choices=["all", *UPSTREAM_SPECS.keys()], default="all")
    p_check.add_argument("--tag", default="", help="Optional explicit tag to sync (single upstream only)")
    p_check.add_argument("--state-file", default=str(DEFAULT_STATE_FILE))
    p_check.add_argument("--version-file", default=str(DEFAULT_VERSION_FILE))
    p_check.add_argument("--target-repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    p_check.add_argument("--base-sha", default=os.environ.get("GITHUB_SHA", ""))
    p_check.add_argument("--token", default=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "")
    p_check.add_argument("--force", action="store_true", help="Include release even if a sync PR is already open")

    p_sync = sub.add_parser("sync", help="Attempt merges and open PRs or conflict issues")
    p_sync.add_argument("--plan", required=True, help="JSON plan emitted by the check subcommand")
    p_sync.add_argument("--repo-root", default=str(REPO_ROOT))
    p_sync.add_argument("--state-file", default=str(DEFAULT_STATE_FILE))
    p_sync.add_argument("--base-branch", default="main")
    p_sync.add_argument("--target-repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    p_sync.add_argument("--token", default=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "")
    p_sync.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "check":
        return cmd_check(args)
    if args.cmd == "sync":
        return cmd_sync(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
