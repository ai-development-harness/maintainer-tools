from __future__ import annotations

import contextlib
import importlib.util
import io
import os
from pathlib import Path
import tempfile
import unittest


QUALIFY_PATH = Path(__file__).resolve().parents[1] / "docs/evidence/issue-403/qualify.py"


def load_qualify_module():
    spec = importlib.util.spec_from_file_location("issue403_qualify_module", QUALIFY_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Issue403QualificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.q = load_qualify_module()

    def test_module_loaded_and_exact_scenario_ids(self) -> None:
        self.assertEqual(
            self.q.SCENARIO_IDS,
            (
                "s1-uninitialized",
                "s2-after-init",
                "s3-in-progress-local-state",
                "s4-completed-v1-v2-v3",
                "s5-custom-paths-local-skills",
                "s6-modified-retired-docs",
                "s7-dirty-worktree",
            ),
        )

    def test_snapshot_bytes_mode_git_index_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="issue403-snap-test-") as td:
            root = Path(td)
            (root / ".git").mkdir()
            (root / ".git/index").write_bytes(b"index-v1")
            f = root / "tracked.txt"
            f.write_bytes(b"original")
            os.chmod(f, 0o644)

            s0 = self.q.snapshot(root)
            self.assertEqual(s0["tracked.txt"][1], "0o644")
            self.assertIsInstance(s0["__git_index__"], str)

            f.write_bytes(b"changed")
            s_bytes = self.q.snapshot(root)
            self.assertNotEqual(s_bytes["tracked.txt"], s0["tracked.txt"])
            self.assertEqual(s_bytes["__git_index__"], s0["__git_index__"])

            f.write_bytes(b"original")
            os.chmod(f, 0o600)
            s_mode = self.q.snapshot(root)
            self.assertNotEqual(s_mode["tracked.txt"][1], s0["tracked.txt"][1])
            self.assertNotEqual(s_mode, s0)

            os.chmod(f, 0o644)
            (root / ".git/index").write_bytes(b"index-v2")
            s_index = self.q.snapshot(root)
            self.assertNotEqual(s_index["__git_index__"], s0["__git_index__"])
            self.assertEqual(s_index["tracked.txt"], s0["tracked.txt"])
            non_index_s0 = {k: v for k, v in s0.items() if k != "__git_index__"}
            non_index_si = {k: v for k, v in s_index.items() if k != "__git_index__"}
            self.assertEqual(non_index_si, non_index_s0)

            # Исключаемые пути не меняют file entries snapshot: journal, __pycache__, *.pyc.
            (root / ".harness/local/update-journal/blobs").mkdir(parents=True)
            (root / ".harness/local/update-journal/journal.json").write_text("{}", encoding="utf-8")
            (root / ".harness/local/update-journal/blobs/1").write_bytes(b"backup")
            (root / "__pycache__").mkdir()
            (root / "__pycache__/mod.pyc").write_bytes(b"pyc")
            (root / "stray.pyc").write_bytes(b"pyc")
            s_excl = self.q.snapshot(root)
            self.assertEqual(s_excl, s_index)
            self.assertNotIn(".git/index", s_excl)

    def test_distribution_delta_and_markdown_table(self) -> None:
        base = {
            "trackedTotal": 455, "harnessOwnedTotal": 383, "managedTotal": 421,
            "corePyLoc": 46979, "testPyLoc": 28745, "skillCount": 33, "skillChars": 158945,
        }
        cand = {
            "trackedTotal": 434, "harnessOwnedTotal": 360, "managedTotal": 400,
            "corePyLoc": 50664, "testPyLoc": 31459, "skillCount": 33, "skillChars": 136682,
            "workflows": [".github/workflows/harness-integrity.yml", ".github/workflows/harness-windows-group.yml"],
        }
        header, rows = self.q.build_distribution_table(base, cand, base_label="v0.16.2", candidate_label="cand")
        self.assertEqual(header, ["Метрика", "v0.16.2", "cand", "Δ"])
        by_label = {row[0]: row for row in rows}
        self.assertEqual(by_label["Tracked files (repo)"][3], -21)
        self.assertEqual(by_label["harness_owned files (repo)"][3], -23)
        self.assertEqual(by_label["Core Python LOC"][3], 3685)
        self.assertEqual(by_label["SKILL.md total chars"][3], 136682 - 158945)

        dist = {
            "baseLabel": "v0.16.2", "candidateLabel": "cand",
            "baseCommit": "a" * 40, "candidateCommit": "b" * 40,
            "base": base, "candidate": cand,
            "deletedDocs": [".harness/docs/ISSUE_382_VERIFICATION.md", ".harness/docs/evidence/issue-363/baseline-1.json"],
            "retiredPaths": [".harness/docs/ISSUE_382_VERIFICATION.md", ".harness/docs/evidence/issue-363/baseline-1.json"],
            "addedOrRenamedDocs": [{"status": "A", "path": ".harness/docs/UPDATES.md"}],
            "candidateHygiene": {
                "patterns": {
                    ".harness/docs/evidence/**": [],
                    ".harness/docs/ISSUE_*.md": [],
                    ".harness/docs/*QUALIFICATION*.md": [],
                    ".harness/docs/HARDENING_TEST_BUDGET.md": [],
                },
                "workflows": cand["workflows"],
            },
        }
        md = self.q.format_distribution_markdown(dist)
        self.assertIn("| Метрика | v0.16.2 | cand | Δ |", md)
        for required in ("Tracked files", "harness_owned", "Core Python LOC", "SKILL.md"):
            self.assertIn(required, md)
        self.assertIn(str(136682 - 158945), md)
        self.assertIn(".harness/docs/ISSUE_382_VERIFICATION.md", md)
        self.assertIn(".harness/docs/evidence/issue-363/baseline-1.json", md)

    def test_hygiene_patterns_catch_nested_evidence_and_temp_docs(self) -> None:
        dirty_files = [
            ".harness/docs/evidence/issue-999/extra.json",
            ".harness/docs/evidence/notes.md",
            ".harness/docs/ISSUE_999_VERIFICATION.md",
            ".harness/docs/RELEASE_QUALIFICATION.md",
            ".harness/docs/INITIALIZED_UPGRADE_QUALIFICATION.md",
            ".harness/docs/HARDENING_TEST_BUDGET.md",
        ]
        found = self.q.candidate_hygiene_matches(dirty_files)
        for pattern, matches in found.items():
            self.assertTrue(matches, f"pattern {pattern} missed all dirty paths")
        self.assertEqual(
            found[".harness/docs/evidence/**"],
            sorted(dirty_files[:2]),
        )
        clean = [
            ".harness/docs/UPDATES.md",
            ".harness/docs/VALIDATORS.md",
            ".harness/docs/AGENT_CONFIGURATION.md",
        ]
        self.assertTrue(all(not v for v in self.q.candidate_hygiene_matches(clean).values()))
        self.assertTrue(self.q.distribution_hygiene_ok({"candidateHygiene": {"allClean": True, "workflowCountOk": True}}))
        self.assertFalse(self.q.distribution_hygiene_ok({"candidateHygiene": {"allClean": False, "workflowCountOk": True}}))
        self.assertFalse(self.q.distribution_hygiene_ok({"candidateHygiene": {"allClean": True, "workflowCountOk": False}}))

    def test_cli_conflicts_and_unknown_scenarios_rejected_early(self) -> None:
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.q.parse_args(["--candidate-dir", td, "--prepare-disposable"])
            self.assertEqual(ctx.exception.code, 2)

            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                with self.assertRaises(SystemExit) as ctx2:
                    self.q.parse_args(["--scenarios", "s1-uninitialized,does-not-exist"])
            self.assertEqual(ctx2.exception.code, 2)
            self.assertIn("does-not-exist", stderr_buf.getvalue())

        parsed = self.q.parse_args(["--scenarios", "s6-modified-retired-docs,s1-uninitialized"])
        self.assertEqual(parsed.selected_scenarios, ["s1-uninitialized", "s6-modified-retired-docs"])
        self.assertTrue(parsed.scenarios_explicit)


if __name__ == "__main__":
    unittest.main()
