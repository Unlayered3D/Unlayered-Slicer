#!/usr/bin/env python3
"""Unit and integration tests for scripts/ci_sync_upstream_releases.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ci_sync_upstream_releases as mod


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), text=True, capture_output=True)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout.strip()


class VersionAndSelectionTests(unittest.TestCase):
    def test_semver_ordering_and_dev_baseline(self) -> None:
        dev = mod.parse_version("2.5.0-dev")
        stable = mod.parse_version("v2.5.0")
        older = mod.parse_version("v2.4.2")
        newer = mod.parse_version("v2.5.1")
        assert dev and stable and older and newer

        self.assertTrue(older < dev < stable < newer)
        self.assertIsNone(mod.parse_version("nightly-builds"))

    def test_effective_baseline_uses_max_of_version_inc_and_state(self) -> None:
        version_inc = {"UNLAYERED_VERSION": "0.1.10", "ORCA_BASE_VERSION": "2.5.0-dev"}
        state = {
            "upstreams": {
                "unlayered": {"repo": "Unlayered3D/Unlayered-Slicer", "last_merged_tag": "v0.1.12"},
                "orca": {"repo": "OrcaSlicer/OrcaSlicer", "last_merged_tag": None},
            }
        }
        self.assertEqual(mod.effective_baseline("unlayered", state, version_inc), mod.parse_version("0.1.12"))
        self.assertEqual(mod.effective_baseline("orca", state, version_inc), mod.parse_version("2.5.0-dev"))

    def test_select_latest_new_release_filters_prereleases_and_old_tags(self) -> None:
        releases = [
            {"tag_name": "nightly-builds", "draft": False, "prerelease": False},
            {"tag_name": "v2.6.0-beta", "draft": False, "prerelease": False},
            {"tag_name": "v2.5.1", "draft": True, "prerelease": False},
            {"tag_name": "v2.5.2-rc1", "draft": False, "prerelease": True},
            {"tag_name": "v2.4.1", "draft": False, "prerelease": False},
            {"tag_name": "v2.5.0", "draft": False, "prerelease": False, "html_url": "https://example/v2.5.0"},
        ]
        chosen = mod.select_latest_new_release(releases, mod.parse_version("2.5.0-dev"))
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen["tag_name"], "v2.5.0")

        # After v2.5.0 is merged, none of the remaining entries qualify.
        self.assertIsNone(mod.select_latest_new_release(releases, mod.parse_version("2.5.0")))

    def test_unlayered_changelog_tag_is_ignored(self) -> None:
        releases = [
            {"tag_name": "v0.1.10", "draft": False, "prerelease": False},
            {"tag_name": "v0.1.11-changelog", "draft": False, "prerelease": False},
        ]
        self.assertIsNone(mod.select_latest_new_release(releases, mod.parse_version("0.1.10")))


class GitMergeFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.upstream = root / "upstream"
        self.fork = root / "fork"
        self.upstream.mkdir()
        git(self.upstream, "init", "-b", "main")
        git(self.upstream, "config", "user.name", "Test")
        git(self.upstream, "config", "user.email", "test@example.com")

        (self.upstream / "shared.txt").write_text("base\n", encoding="utf-8")
        (self.upstream / "version.inc").write_text(
            'set(UNLAYERED_VERSION "0.1.10")\nset(ORCA_BASE_VERSION "2.5.0-dev")\n',
            encoding="utf-8",
        )
        state_file = self.upstream / ".github" / "upstream-sync.json"
        mod.save_state(
            state_file,
            {
                "upstreams": {
                    "unlayered": {
                        "repo": "Unlayered3D/Unlayered-Slicer",
                        "last_merged_tag": "v0.1.10",
                        "last_merged_sha": None,
                    },
                    "orca": {
                        "repo": "OrcaSlicer/OrcaSlicer",
                        "last_merged_tag": None,
                        "last_merged_sha": None,
                    },
                }
            },
        )
        git(self.upstream, "add", ".")
        git(self.upstream, "commit", "-m", "Base release 0.1.10")
        git(self.upstream, "tag", "v0.1.10")

        git(root, "clone", str(self.upstream), str(self.fork))
        git(self.fork, "config", "user.name", "Test")
        git(self.fork, "config", "user.email", "test@example.com")

        # Fork adds its own feature commit.
        (self.fork / "fork_feature.txt").write_text("brim_filament\n", encoding="utf-8")
        git(self.fork, "add", "fork_feature.txt")
        git(self.fork, "commit", "-m", "Fork feature")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_clean_merge_and_already_merged(self) -> None:
        (self.upstream / "upstream_feature.txt").write_text("release 0.1.11\n", encoding="utf-8")
        git(self.upstream, "add", "upstream_feature.txt")
        git(self.upstream, "commit", "-m", "Upstream 0.1.11")
        git(self.upstream, "tag", "v0.1.11")
        upstream_sha = git(self.upstream, "rev-parse", "HEAD")

        state_file = self.fork / ".github" / "upstream-sync.json"
        res = mod.attempt_merge(
            repo_root=self.fork,
            upstream_key="unlayered",
            upstream_repo="Unlayered3D/Unlayered-Slicer",
            upstream_url=str(self.upstream),
            tag="v0.1.11",
            base_branch="main",
            state_file=state_file,
        )
        self.assertEqual(res["status"], "clean")
        self.assertEqual(res["upstream_sha"], upstream_sha)
        self.assertEqual(res["commit_count"], 1)
        # Returned cleanly to main.
        self.assertEqual(git(self.fork, "rev-parse", "--abbrev-ref", "HEAD"), "main")

        # Sync branch has a true 2-parent merge commit and updated state file.
        parents = git(self.fork, "rev-list", "--parents", "-n", "1", res["branch"]).split()
        self.assertEqual(len(parents), 3)  # commit + 2 parents
        merged_state = json.loads(git(self.fork, "show", f"{res['branch']}:.github/upstream-sync.json"))
        self.assertEqual(merged_state["upstreams"]["unlayered"]["last_merged_tag"], "v0.1.11")
        self.assertEqual(merged_state["upstreams"]["unlayered"]["last_merged_sha"], upstream_sha)

        # Merge the sync branch into main (simulating PR merge); a second attempt reports already_merged.
        git(self.fork, "merge", "--ff-only", res["branch"])
        res2 = mod.attempt_merge(
            repo_root=self.fork,
            upstream_key="unlayered",
            upstream_repo="Unlayered3D/Unlayered-Slicer",
            upstream_url=str(self.upstream),
            tag="v0.1.11",
            base_branch="main",
            state_file=state_file,
        )
        self.assertEqual(res2["status"], "already_merged")

    def test_conflict_aborts_cleanly_and_reports_files(self) -> None:
        (self.fork / "shared.txt").write_text("fork change\n", encoding="utf-8")
        git(self.fork, "add", "shared.txt")
        git(self.fork, "commit", "-m", "Fork modifies shared.txt")

        (self.upstream / "shared.txt").write_text("upstream change\n", encoding="utf-8")
        git(self.upstream, "add", "shared.txt")
        git(self.upstream, "commit", "-m", "Upstream modifies shared.txt")
        git(self.upstream, "tag", "v2.5.0")

        state_file = self.fork / ".github" / "upstream-sync.json"
        res = mod.attempt_merge(
            repo_root=self.fork,
            upstream_key="orca",
            upstream_repo="OrcaSlicer/OrcaSlicer",
            upstream_url=str(self.upstream),
            tag="v2.5.0",
            base_branch="main",
            state_file=state_file,
        )
        self.assertEqual(res["status"], "conflict")
        self.assertEqual(res["conflicted_files"], ["shared.txt"])
        # Working tree is clean and back on main with no leftover sync branch.
        self.assertEqual(git(self.fork, "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertEqual(git(self.fork, "status", "--porcelain"), "")
        self.assertEqual(git(self.fork, "branch", "--list", res["branch"]), "")

        body = mod.build_conflict_issue_body(
            upstream_key="orca",
            upstream_repo="OrcaSlicer/OrcaSlicer",
            tag="v2.5.0",
            release_url="https://github.com/OrcaSlicer/OrcaSlicer/releases/tag/v2.5.0",
            upstream_sha=res["upstream_sha"],
            base_branch="main",
            base_sha="abcdef1234567890",
            branch=res["branch"],
            conflicted_files=res["conflicted_files"],
            state_file_rel=".github/upstream-sync.json",
        )
        self.assertIn("<!-- upstream-sync:base=abcdef1234567890 -->", body)
        self.assertIn("- `shared.txt`", body)
        self.assertIn("git -c merge.renamelimit=20000 merge --no-ff --no-commit", body)


if __name__ == "__main__":
    unittest.main()
