#!/usr/bin/env python3
"""Maintainer-only qualification runner #403: upgrade с v0.16.2 + distribution report.

Не входит в Harness Distribution и не является runtime contract. Все операции
с модулями checkout выполняются в отдельных subprocess; внешний updater — только CLI.
"""
from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from datetime import datetime, timezone
from typing import Any


SCENARIO_IDS = (
    "s1-uninitialized",
    "s2-after-init",
    "s3-in-progress-local-state",
    "s4-completed-v1-v2-v3",
    "s5-custom-paths-local-skills",
    "s6-modified-retired-docs",
    "s7-dirty-worktree",
)
DEFAULT_BASE_TAG = "v0.16.2"
DEFAULT_BASELINE_COMMIT = "16e0ab8d30f65687c4ff2e5b6210d37d318513c0"
DEFAULT_CANDIDATE_TAG = "v0.17.0"
JOURNAL_REL = ".harness/local/update-journal"
GIT_INDEX_KEY = "__git_index__"
OWNERSHIP_CLASSES = ("harness_owned", "shared", "marker_merge")
INTERRUPTION_POINTS = ("before_cleanup", "during_cleanup", "after_cleanup")

METRIC_ROWS: tuple[tuple[str, str], ...] = (
    ("trackedTotal", "Tracked files (repo)"),
    ("trackedInHarness", "Tracked files in .harness"),
    ("harnessOwnedTotal", "harness_owned files (repo)"),
    ("harnessOwnedInHarness", "harness_owned files in .harness"),
    ("managedTotal", "Managed files (owned+shared+marker) (repo)"),
    ("managedInHarness", "Managed files in .harness"),
    ("corePyFiles", "Core Python files (.harness/tools, non-self-test)"),
    ("corePyLoc", "Core Python LOC"),
    ("testPyFiles", "Test Python files (*-self-test.py)"),
    ("testPyLoc", "Test Python LOC"),
    ("pyLocTotal", "Total Python LOC (.harness/tools)"),
    ("docsFiles", ".harness/docs files (all)"),
    ("docsMdFiles", ".harness/docs .md files"),
    ("docsChars", ".harness/docs chars UTF-8 (all)"),
    ("docsMdChars", ".harness/docs chars UTF-8 (.md)"),
    ("docsBytes", ".harness/docs bytes (all)"),
    ("docsMdBytes", ".harness/docs bytes (.md)"),
    ("docsEvidenceCount", ".harness/docs/evidence tracked paths"),
    ("skillCount", "SKILL.md count"),
    ("skillChars", "SKILL.md total chars"),
    ("codexControlledChars", "Always-on codex controlledChars"),
    ("codexMaxChars", "Always-on codex maxChars ceiling"),
    ("claudeControlledChars", "Always-on claude controlledChars"),
    ("claudeMaxChars", "Always-on claude maxChars ceiling"),
    ("planSkillChars", "Phase plan skillChars"),
    ("planHandoffChars", "Phase plan handoffChars"),
    ("planTotalChars", "Phase plan totalChars"),
    ("planMaxTotalChars", "Phase plan maxTotalChars ceiling"),
    ("implementSkillChars", "Phase implement skillChars"),
    ("implementHandoffChars", "Phase implement handoffChars"),
    ("implementTotalChars", "Phase implement totalChars"),
    ("implementMaxTotalChars", "Phase implement maxTotalChars ceiling"),
    ("reviewSkillChars", "Phase review skillChars"),
    ("reviewHandoffChars", "Phase review handoffChars"),
    ("reviewTotalChars", "Phase review totalChars"),
    ("reviewMaxTotalChars", "Phase review maxTotalChars ceiling"),
)


def default_maintainer_tools() -> Path:
    # qualify.py -> issue-403 -> evidence -> docs -> maintainer root
    return Path(__file__).resolve().parents[3]


def default_template_repo() -> Path:
    env = os.environ.get("HARNESS_TEMPLATE_REPO")
    if env:
        return Path(env)
    sibling = Path(__file__).resolve()
    for parent in sibling.parents:
        candidate = parent / "ai-development-harness-template"
        if (candidate / ".git").exists() or (candidate / "config/release.json").exists():
            # Не выбирать maintainer-tools по ошибке: template содержит .harness/tools.
            if (candidate / ".harness/tools").is_dir():
                return candidate
    return Path.cwd() / "ai-development-harness-template"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template-repo", type=Path, default=default_template_repo())
    parser.add_argument("--maintainer-tools", type=Path, default=default_maintainer_tools())
    parser.add_argument("--candidate-tag", default=DEFAULT_CANDIDATE_TAG)
    parser.add_argument("--base-tag", default=DEFAULT_BASE_TAG)
    parser.add_argument("--baseline-commit", default=DEFAULT_BASELINE_COMMIT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--candidate-dir", type=Path,
                      help="Уже release-prepared checkout кандидата (clean, exact SHA).")
    mode.add_argument("--prepare-disposable", action="store_true",
                      help="Клонировать --candidate-source и выполнить release.py prepare во временной копии.")
    parser.add_argument("--candidate-source", type=Path, default=None,
                        help="Источник template для --prepare-disposable (default: --template-repo).")
    parser.add_argument("--candidate-source-sha", default=None,
                        help="Exact commit SHA источника template для checkout до release.py prepare.")
    parser.add_argument("--candidate-sha", default=None,
                        help="Ожидаемый exact commit SHA после checkout/prepare.")
    parser.add_argument("--scenarios", default=None,
                        help="Comma-separated IDs для отладки (без флага — все 7).")
    parser.add_argument("--skip-interruptions", action="store_true",
                        help="Только отладка: пропустить SIGKILL interruption matrix.")
    parser.add_argument("--reload-required", action="store_true",
                        help="Передать --reload-required в release.py prepare.")
    parser.add_argument("--distribution-only", action="store_true",
                        help="Только посчитать distribution report и выйти.")
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--markdown-out", type=Path, default=None)
    parser.add_argument("--keep-tmp", action="store_true",
                        help="Сохранить временную директорию прогона для диагностики.")
    args = parser.parse_args(argv)

    if args.scenarios is not None:
        requested = [part.strip() for part in args.scenarios.split(",") if part.strip()]
        unknown = [item for item in requested if item not in SCENARIO_IDS]
        if unknown:
            parser.error(f"unknown scenario id(s): {', '.join(unknown)}; valid: {', '.join(SCENARIO_IDS)}")
        if not requested:
            parser.error("--scenarios must list at least one scenario ID")
        # Сохраняем порядок SCENARIO_IDS, убирая дубликаты.
        selected = [sid for sid in SCENARIO_IDS if sid in requested]
        args.selected_scenarios = selected
        args.scenarios_explicit = True
    else:
        args.selected_scenarios = list(SCENARIO_IDS)
        args.scenarios_explicit = False

    args.template_repo = args.template_repo.resolve()
    args.maintainer_tools = args.maintainer_tools.resolve()
    if args.candidate_source is not None:
        args.candidate_source = args.candidate_source.resolve()
    elif args.prepare_disposable:
        args.candidate_source = args.template_repo
    if args.candidate_dir is not None:
        args.candidate_dir = args.candidate_dir.resolve()
    return args


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot(root: Path) -> dict[str, Any]:
    """Файлы вне .git/__pycache__/update-journal: {rel: [sha256, mode_oct]} + __git_index__."""
    root = Path(root)
    result: dict[str, Any] = {}
    excluded_dir_names = {".git", "__pycache__"}
    for current, dirs, files in os.walk(root, followlinks=False):
        cur_rel = Path(current).relative_to(root)
        kept_dirs = []
        for d in sorted(dirs):
            rel_dir = (cur_rel / d).as_posix() if cur_rel.as_posix() != "." else d
            if d in excluded_dir_names:
                continue
            if rel_dir == JOURNAL_REL or rel_dir.startswith(JOURNAL_REL + ".discarded-"):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs
        for name in sorted(files):
            if name.endswith((".pyc", ".pyo")):
                continue
            full = Path(current) / name
            rel = full.relative_to(root).as_posix()
            if full.is_symlink():
                digest = "symlink:" + sha256_bytes(os.readlink(full).encode("utf-8", "surrogateescape"))
                mode_oct = oct(stat.S_IMODE(full.lstat().st_mode))
            elif full.is_file():
                digest = sha256_bytes(full.read_bytes())
                mode_oct = oct(stat.S_IMODE(full.lstat().st_mode))
            else:
                continue
            result[rel] = [digest, mode_oct]
    index_path = root / ".git" / "index"
    result[GIT_INDEX_KEY] = sha256_bytes(index_path.read_bytes()) if index_path.is_file() else None
    return result


def snapshot_diff(before: dict[str, Any], after: dict[str, Any], *, limit: int = 12) -> list[str]:
    diffs: list[str] = []
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            diffs.append(key)
            if len(diffs) >= limit:
                break
    return diffs


def build_distribution_table(base: dict[str, Any], candidate: dict[str, Any],
                             *, base_label: str = "v0.16.2",
                             candidate_label: str = "candidate") -> tuple[list[str], list[list[Any]]]:
    header = ["Метрика", base_label, candidate_label, "Δ"]
    rows: list[list[Any]] = []
    for key, label in METRIC_ROWS:
        b = base.get(key)
        c = candidate.get(key)
        delta = (c - b) if isinstance(b, (int, float)) and isinstance(c, (int, float)) else "—"
        rows.append([label, b, c, delta])
    return header, rows


def format_distribution_markdown(dist: dict[str, Any]) -> str:
    base_label = dist.get("baseLabel", "v0.16.2")
    cand_label = dist.get("candidateLabel", "candidate")
    header, rows = build_distribution_table(
        dist["base"], dist["candidate"], base_label=base_label, candidate_label=cand_label,
    )
    lines = [
        "## Distribution report",
        "",
        f"Сравнение `{base_label}` (`{dist.get('baseCommit', '—')}`) и `{cand_label}` (`{dist.get('candidateCommit', '—')}`).",
        "",
        "| " + " | ".join(header) + " |",
        "| --- | ---: | ---: | ---: |",
    ]
    def fmt_cell(value: Any) -> str:
        return "—" if value is None else str(value)

    for row in rows:
        lines.append("| " + " | ".join(fmt_cell(cell) for cell in row) + " |")

    b_ctx = dist["base"].get("contextBudgetSummary", {})
    c_ctx = dist["candidate"].get("contextBudgetSummary", {})
    lines += [
        "",
        "### Always-on и phase context budgets",
        "",
        "| Параметр | " + base_label + " | " + cand_label + " |",
        "| --- | --- | --- |",
        f"| context-budget status | {fmt_cell(b_ctx.get('status'))} | {fmt_cell(c_ctx.get('status'))} |",
        f"| phaseContext status | {fmt_cell(b_ctx.get('phaseStatus'))} | {fmt_cell(c_ctx.get('phaseStatus'))} |",
        f"| phaseContext fixture | `{b_ctx.get('referenceFixture') or '—'}` | `{c_ctx.get('referenceFixture') or '—'}` |",
        f"| Workflows tracked | {len(dist['base'].get('workflows', []))} | {len(dist['candidate'].get('workflows', []))} |",
        "",
        "Phase ceilings (`maxTotalChars` / `maxHandoffChars`; на `v0.16.2` секции `phaseContext` в `context-budget.py` ещё не было):",
        "",
        "| Phase | " + base_label + " total/ceiling | " + cand_label + " total/ceiling | " + base_label + " handoff/ceiling | " + cand_label + " handoff/ceiling |",
        "| --- | --- | --- | --- | --- |",
    ]
    for phase in ("plan", "implement", "review"):
        bp = (b_ctx.get("phases") or {}).get(phase) or {}
        cp = (c_ctx.get("phases") or {}).get(phase) or {}
        lines.append(
            f"| {phase} | {fmt_cell(bp.get('totalChars'))}/{fmt_cell(bp.get('maxTotalChars'))} | {fmt_cell(cp.get('totalChars'))}/{fmt_cell(cp.get('maxTotalChars'))} "
            f"| {fmt_cell(bp.get('handoffChars'))}/{fmt_cell(bp.get('maxHandoffChars'))} | {fmt_cell(cp.get('handoffChars'))}/{fmt_cell(cp.get('maxHandoffChars'))} |"
        )

    deleted_docs = dist.get("deletedDocs", [])
    md_docs = [p for p in deleted_docs if p.endswith(".md")]
    other_docs = [p for p in deleted_docs if not p.endswith(".md")]
    lines += [
        "",
        f"### Удалённые `.harness/docs` файлы ({len(deleted_docs)}: {len(md_docs)} `.md` и {len(other_docs)} прочих)",
        "",
        "Полный список 26 retired managed paths и удалённых docs приведён ниже; `deletedDocs` в JSON содержит все удалённые пути `.harness/docs`.",
        "",
        "Удалённые `.md` (`" + str(len(md_docs)) + "`):",
        "",
    ]
    lines += [f"- `{p}`" for p in md_docs]
    lines += ["", "Удалённые прочие файлы `.harness/docs` (`" + str(len(other_docs)) + "`):", ""]
    lines += [f"- `{p}`" for p in other_docs]

    lines += ["", "### Retired managed paths (`" + str(len(dist.get("retiredPaths", []))) + "`)", ""]
    lines += [f"- `{p}`" for p in dist.get("retiredPaths", [])]

    added = dist.get("addedOrRenamedDocs", [])
    lines += ["", f"### Добавленные/переименованные `.harness/docs` (`{len(added)}`)", ""]
    if added:
        lines += [f"- `{item['status']}` `{item['path']}`" + (f" ← `{item['oldPath']}`" if item.get("oldPath") else "")
                  for item in added]
    else:
        lines.append("- нет")

    hygiene = dist.get("candidateHygiene", {})
    lines += ["", "### Проверка release tree кандидата от временных/issue-specific artifacts", ""]
    for pattern, matches in (hygiene.get("patterns") or {}).items():
        lines.append(f"- `{pattern}`: совпадений `{len(matches)}`" + (f" — {matches}" if matches else ""))
    lines += [
        f"- Workflows tracked (`{len(dist['candidate'].get('workflows', []))}`): "
        + ", ".join(f"`{w}`" for w in dist["candidate"].get("workflows", [])),
        "",
    ]
    return "\n".join(lines)


class QualifyError(RuntimeError):
    def __init__(self, message: str, *, tail: str | None = None):
        super().__init__(message)
        self.tail = (tail if tail is not None else message)[-1600:]


def tail_text(text: str, limit: int = 1200) -> str:
    cleaned = (text or "").strip()
    return cleaned[-limit:]


def run_bounded(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 60,
) -> dict[str, Any]:
    start = time.monotonic()
    proc = subprocess.Popen(
        args,
        cwd=str(cwd) if cwd is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            proc.kill()
        try:
            out, err = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate(timeout=10)
    duration_ms = int((time.monotonic() - start) * 1000)
    return {
        "returncode": proc.returncode,
        "stdout": out or "",
        "stderr": err or "",
        "durationMs": duration_ms,
        "timedOut": timed_out,
    }


def git(root: Path | None, *args: str, timeout: float = 60, check: bool = True) -> dict[str, Any]:
    res = run_bounded(["git", *args], cwd=root, timeout=timeout)
    if check and (res["returncode"] != 0 or res["timedOut"]):
        raise QualifyError(
            f"git {' '.join(args)} failed rc={res['returncode']} timedOut={res['timedOut']}",
            tail=tail_text(res["stderr"] + "\n" + res["stdout"]),
        )
    return res


def git_out(root: Path | None, *args: str, timeout: float = 60) -> str:
    return git(root, *args, timeout=timeout)["stdout"].strip()


def parse_json_output(stdout: str) -> Any:
    text = stdout.strip()
    if not text:
        raise ValueError("empty stdout")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise


def run_py_json(
    root: Path,
    tools_dir: Path | None,
    script: str,
    payload: Any = None,
    *,
    timeout: float = 300,
    check: bool = True,
) -> tuple[Any, dict[str, Any]]:
    prelude = f"import sys\nsys.path.insert(0, {str(tools_dir)!r})\n" if tools_dir is not None else ""
    args = [sys.executable, "-B", "-c", prelude + script, json.dumps(payload if payload is not None else {})]
    res = run_bounded(args, cwd=root, timeout=timeout)
    data = None
    if res["stdout"].strip():
        try:
            data = parse_json_output(res["stdout"])
        except ValueError:
            data = None
    if check and (res["returncode"] != 0 or res["timedOut"] or data is None):
        raise QualifyError(
            f"python helper failed rc={res['returncode']} timedOut={res['timedOut']}",
            tail=tail_text(res["stderr"] + "\n" + res["stdout"]),
        )
    return data, res


def configure_git_repo(root: Path) -> None:
    git(root, "config", "user.email", "issue403-qualification@example.invalid")
    git(root, "config", "user.name", "Issue 403 Qualification")
    git(root, "config", "gc.auto", "0")
    git(root, "config", "maintenance.auto", "false")


def normalize_tracked_modes(root: Path) -> None:
    """Привести tracked file modes к Git 100644/100755 (независимо от host umask 0002)."""
    if os.name != "posix":
        return
    out = git_out(root, "ls-files", "--stage")
    for line in out.splitlines():
        meta, _, rel = line.partition("\t")
        if not rel:
            continue
        mode_str = meta.split(" ", 1)[0]
        target = root / rel
        if not target.is_file() or target.is_symlink():
            continue
        if mode_str == "100644":
            os.chmod(target, 0o644)
        elif mode_str == "100755":
            os.chmod(target, 0o755)


def clone_baseline(template_repo: Path, base_tag: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    git(None, "clone", "--quiet", "--no-local", str(template_repo), str(dest), timeout=60)
    git(dest, "checkout", "--quiet", "-B", "main", base_tag, timeout=60)
    configure_git_repo(dest)
    normalize_tracked_modes(dest)
    return dest


def clone_fixture(fixture_repo: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    git(None, "clone", "--quiet", "--no-local", str(fixture_repo), str(dest), timeout=60)
    configure_git_repo(dest)
    normalize_tracked_modes(dest)
    return dest


def commit_all(root: Path, message: str) -> str:
    git(root, "add", "-A")
    git(root, "commit", "--quiet", "-m", message)
    return git_out(root, "rev-parse", "HEAD")


def updater_cli(
    root: Path,
    *,
    action: str,
    target: str | None,
    mirror: Path | None,
    external_tools: Path | None,
    timeout: float = 300,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if external_tools is not None:
        exe = str(external_tools / "harness-update.py")
        args = [sys.executable, "-B", exe, action, "--root", str(root)]
    else:
        args = [sys.executable, "-B", ".harness/tools/harness-update.py", action]
    if action in ("check", "apply"):
        if target is not None:
            args += ["--to", target]
        if mirror is not None:
            args += ["--source-url", str(mirror)]
    args.append("--json")
    res = run_bounded(args, cwd=root, timeout=timeout)
    try:
        data = parse_json_output(res["stdout"])
    except ValueError as exc:
        raise QualifyError(
            f"updater {action} produced non-JSON output rc={res['returncode']} timedOut={res['timedOut']}",
            tail=tail_text(res["stderr"] + "\n" + res["stdout"]),
        ) from exc
    return data, res


def settle_apply(
    root: Path,
    *,
    target: str,
    mirror: Path,
    external_tools: Path | None,
    max_attempts: int = 5,
) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    last: tuple[dict[str, Any], dict[str, Any]] | None = None
    for _ in range(max_attempts):
        data, res = updater_cli(
            root, action="apply", target=target, mirror=mirror,
            external_tools=external_tools, timeout=300,
        )
        status_val = data.get("status")
        reason = data.get("reasonCode")
        attempts.append({
            "status": status_val,
            "reasonCode": reason,
            "exitCode": res["returncode"],
            "durationMs": res["durationMs"],
        })
        last = (data, res)
        if status_val == "UPDATER_RELOAD_REQUIRED" or (status_val == "BLOCKED" and reason == "UPDATER_RELOAD_REQUIRED"):
            continue
        return {"result": data, "exitCode": res["returncode"], "attempts": attempts, "lastExitCode": res["returncode"]}
    assert last is not None
    raise QualifyError(f"apply did not settle after {max_attempts} attempts: {attempts}")


CLASSIFY_CODE = r"""
import json, sys
from pathlib import Path
import harness_update
root = Path.cwd()
policy = harness_update.load_update_policy(root)
own = harness_update._ownership(policy)
classify = getattr(harness_update, 'classify_ownership', None) or harness_update._classify
paths = json.loads(sys.argv[1])["paths"]
result = {p: classify(p, own) for p in paths}
print(json.dumps(result))
"""


def checkout_ref(source_repo: Path, ref: str, dest: Path) -> Path:
    git(None, "clone", "--quiet", "--no-local", str(source_repo), str(dest), timeout=60)
    git(dest, "checkout", "--quiet", "--detach", ref, timeout=60)
    configure_git_repo(dest)
    return dest


def ref_metrics(
    repo: Path,
    ref: str,
    checkout: Path,
    files: list[str],
    tools_dir: Path,
) -> tuple[dict[str, Any], dict[str, str]]:
    data, _ = run_py_json(checkout, tools_dir, CLASSIFY_CODE, {"paths": files}, timeout=120)
    classes: dict[str, str] = data

    def in_h(paths: list[str]) -> list[str]:
        return [p for p in paths if p.startswith(".harness/")]

    owned = [p for p in files if classes.get(p) == "harness_owned"]
    managed = [p for p in files if classes.get(p) in OWNERSHIP_CLASSES]
    tools_py = [p for p in files if p.startswith(".harness/tools/") and p.endswith(".py")]
    core_py = [p for p in tools_py if not p.endswith("-self-test.py")]
    test_py = [p for p in tools_py if p.endswith("-self-test.py")]
    docs = [p for p in files if p.startswith(".harness/docs/")]
    docs_md = [p for p in docs if p.endswith(".md")]
    evidence = sorted(p for p in files if p.startswith(".harness/docs/evidence/"))
    skills = [p for p in files if p.startswith(".agents/skills/") and p.endswith("/SKILL.md") and p.count("/") == 3]
    workflows = sorted(p for p in files if p.startswith(".github/workflows/"))

    def read(rel: str) -> bytes:
        return (checkout / rel).read_bytes()

    def loc(paths: list[str]) -> int:
        return sum(read(p).count(b"\n") for p in paths)

    def chars(paths: list[str]) -> int:
        total = 0
        for p in paths:
            raw = read(p)
            total += len(raw.decode("utf-8"))
        return total

    def byte_len(paths: list[str]) -> int:
        return sum(len(read(p)) for p in paths)

    budget_res = run_bounded(
        [sys.executable, "-B", ".harness/tools/context-budget.py", "--root", str(checkout), "--json"],
        cwd=checkout, timeout=300,
    )
    if budget_res["returncode"] != 0:
        raise QualifyError("context-budget.py failed", tail=tail_text(budget_res["stderr"] + budget_res["stdout"]))
    budget = parse_json_output(budget_res["stdout"])
    phases_raw = (budget.get("phaseContext") or {}).get("phases") or {}
    phases_summary: dict[str, Any] = {}
    flat_phases: dict[str, Any] = {}
    for phase in ("plan", "implement", "review"):
        info = phases_raw.get(phase) or {}
        phases_summary[phase] = {
            k: info.get(k) for k in (
                "skillChars", "handoffChars", "totalChars", "maxHandoffChars",
                "maxTotalChars", "withinBudget", "skillPath",
            )
        }
        cap = phase.capitalize()
        flat_phases[f"{phase}SkillChars"] = info.get("skillChars")
        flat_phases[f"{phase}HandoffChars"] = info.get("handoffChars")
        flat_phases[f"{phase}TotalChars"] = info.get("totalChars")
        flat_phases[f"{phase}MaxTotalChars"] = info.get("maxTotalChars")
    runtimes = budget.get("runtimes") or {}
    codex = runtimes.get("codex") or {}
    claude = runtimes.get("claude") or {}

    metrics: dict[str, Any] = {
        "trackedTotal": len(files),
        "trackedInHarness": len(in_h(files)),
        "harnessOwnedTotal": len(owned),
        "harnessOwnedInHarness": len(in_h(owned)),
        "managedTotal": len(managed),
        "managedInHarness": len(in_h(managed)),
        "corePyFiles": len(core_py),
        "corePyLoc": loc(core_py),
        "testPyFiles": len(test_py),
        "testPyLoc": loc(test_py),
        "pyLocTotal": loc(tools_py),
        "docsFiles": len(docs),
        "docsMdFiles": len(docs_md),
        "docsChars": chars(docs),
        "docsMdChars": chars(docs_md),
        "docsBytes": byte_len(docs),
        "docsMdBytes": byte_len(docs_md),
        "docsEvidenceCount": len(evidence),
        "skillCount": len(skills),
        "skillChars": chars(skills),
        "codexControlledChars": codex.get("controlledChars"),
        "codexMaxChars": codex.get("maxChars"),
        "claudeControlledChars": claude.get("controlledChars"),
        "claudeMaxChars": claude.get("maxChars"),
        "contextBudgetSummary": {
            "status": budget.get("status"),
            "phaseStatus": (budget.get("phaseContext") or {}).get("status"),
            "referenceFixture": (budget.get("phaseContext") or {}).get("referenceFixture"),
            "phases": phases_summary,
            "codexWithinBudget": codex.get("withinBudget"),
            "claudeWithinBudget": claude.get("withinBudget"),
        },
        "workflows": workflows,
        "evidencePaths": evidence,
        "docsEvidencePaths": evidence,
    }
    metrics.update(flat_phases)
    return metrics, classes


HYGIENE_PATTERNS = (
    ".harness/docs/evidence/**",
    ".harness/docs/ISSUE_*.md",
    ".harness/docs/*QUALIFICATION*.md",
    ".harness/docs/HARDENING_TEST_BUDGET.md",
)


def candidate_hygiene_matches(files: list[str]) -> dict[str, list[str]]:
    return {
        pattern: sorted(p for p in files if fnmatch.fnmatchcase(p, pattern))
        for pattern in HYGIENE_PATTERNS
    }


def distribution_hygiene_ok(dist: dict[str, Any]) -> bool:
    hygiene = dist.get("candidateHygiene") or {}
    return bool(hygiene.get("allClean")) and bool(hygiene.get("workflowCountOk"))


def compute_distribution(
    *,
    repo_with_both: Path,
    template_repo: Path,
    candidate_clone_source: Path,
    base_tag: str,
    candidate_ref: str,
    candidate_label: str,
    tmp_root: Path,
) -> dict[str, Any]:
    git_ops = tmp_root / "dist-git-ops"
    git(None, "clone", "--quiet", "--no-local", str(candidate_clone_source), str(git_ops), timeout=60)
    base_check = git(git_ops, "rev-parse", "--verify", "--quiet", f"refs/tags/{base_tag}^{{commit}}", check=False)
    if base_check["returncode"] != 0:
        git(git_ops, "fetch", "--quiet", str(template_repo), f"refs/tags/{base_tag}:refs/tags/{base_tag}", timeout=60)
    base_commit = git_out(git_ops, "rev-parse", f"refs/tags/{base_tag}^{{commit}}")
    candidate_commit = git_out(git_ops, "rev-parse", f"{candidate_ref}^{{commit}}")

    base_checkout = checkout_ref(git_ops, base_commit, tmp_root / "dist-base-checkout")
    cand_checkout = checkout_ref(git_ops, candidate_commit, tmp_root / "dist-cand-checkout")

    base_files = sorted(git_out(git_ops, "ls-tree", "-r", "--name-only", base_commit).splitlines())
    cand_files = sorted(git_out(git_ops, "ls-tree", "-r", "--name-only", candidate_commit).splitlines())
    base_metrics, base_classes = ref_metrics(
        git_ops, base_commit, base_checkout, base_files, base_checkout / ".harness/tools",
    )
    cand_metrics, _ = ref_metrics(
        git_ops, candidate_commit, cand_checkout, cand_files, cand_checkout / ".harness/tools",
    )

    deleted_all = sorted(set(base_files) - set(cand_files))
    retired_paths = sorted(p for p in deleted_all if base_classes.get(p) == "harness_owned")
    deleted_docs = git_out(
        git_ops, "diff", "--diff-filter=D", "--name-only", base_commit, candidate_commit, "--", ".harness/docs",
    ).splitlines()
    deleted_docs = sorted(p for p in deleted_docs if p)
    name_status = git_out(
        git_ops, "diff", "--name-status", base_commit, candidate_commit, "--", ".harness/docs",
    ).splitlines()
    added_or_renamed: list[dict[str, Any]] = []
    for line in name_status:
        parts = line.split("\t")
        if not parts or not parts[0]:
            continue
        status_code = parts[0]
        if status_code[0] in ("A", "R"):
            item: dict[str, Any] = {"status": status_code, "path": parts[-1]}
            if status_code[0] == "R" and len(parts) >= 3:
                item["oldPath"] = parts[1]
            added_or_renamed.append(item)

    pattern_matches = candidate_hygiene_matches(cand_files)
    hygiene = {
        "patterns": pattern_matches,
        "allClean": all(len(v) == 0 for v in pattern_matches.values()),
        "workflows": cand_metrics["workflows"],
        "workflowCount": len(cand_metrics["workflows"]),
        "expectedWorkflowCount": 2,
        "workflowCountOk": len(cand_metrics["workflows"]) == 2,
    }
    return {
        "baseLabel": base_tag,
        "candidateLabel": candidate_label,
        "baseCommit": base_commit,
        "candidateCommit": candidate_commit,
        "base": base_metrics,
        "candidate": cand_metrics,
        "retiredPaths": retired_paths,
        "deletedDocs": deleted_docs,
        "deletedDocsMdCount": sum(1 for p in deleted_docs if p.endswith(".md")),
        "addedOrRenamedDocs": added_or_renamed,
        "candidateHygiene": hygiene,
    }


# --- Subprocess scripts (выполняются только в отдельном Python процессе checkout) ---

INIT_FIXTURE_SCRIPT = r"""
import json, sys, importlib.util, shutil
from pathlib import Path
cfg = json.loads(sys.argv[1])
root = Path.cwd()
tools = root / '.harness/tools'
spec = importlib.util.spec_from_file_location('issue403_vs_fixture', tools / 'verification-self-test.py')
vs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vs)
from planning_contract import init_review_basis
from projection_contract import write_projections

custom = cfg['custom']
step_ids = cfg['stepIds']
name = cfg['name']
if custom:
    req_dir = Path('custom/requirements')
    task_dir = Path('custom/tasks')
    rev_dir = Path('custom/reviews')
    req_dir.mkdir(parents=True, exist_ok=True)
    task_dir.mkdir(parents=True, exist_ok=True)
    rev_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / 'docs/requirements/TEMPLATE.md', req_dir / 'TEMPLATE.md')
    shutil.copy2(root / 'planning/tasks/TEMPLATE.md', task_dir / 'TEMPLATE.md')
    for fn in ('README.md', 'TEMPLATE.md'):
        shutil.copy2(root / 'planning' / 'reviews' / fn, rev_dir / fn)
    mf = root / '.harness/manifest.yaml'
    text = mf.read_text(encoding='utf-8')
    for old, new in (
        ('requirements: docs/requirements', 'requirements: custom/requirements'),
        ('taskDirectory: planning/tasks', 'taskDirectory: custom/tasks'),
        ('reviewDirectory: planning/reviews', 'reviewDirectory: custom/reviews'),
    ):
        assert old in text, old
        text = text.replace(old, new, 1)
    mf.write_text(text, encoding='utf-8')
    req_rel, task_rel = req_dir, task_dir
else:
    req_rel, task_rel = Path('docs/requirements'), Path('planning/tasks')

(root / 'docs/PROJECT.md').write_text('# Project overview\n\nBaseline qualification project.\n', encoding='utf-8')
for p in req_rel.glob('REQ-*-template.md'):
    p.unlink()
steps_yaml = ''.join('  - ' + s + '\n' for s in step_ids)
req_text = (
    '---\nschema: 1\nid: REQ-001\npriority: medium\nsource: base-11-qualification\nsteps:\n'
    + steps_yaml + 'adrs:\n  - ADR-001\n---\n\n'
    + '# REQ-001 — Baseline requirement\n\n## Requirement\n\nБазовая функциональность должна сохраняться после обновления.\n\n'
    + '## Rationale\n\nПроверка обратной совместимости истории.\n\n## Acceptance\n\n'
    + '- Независимый review принял базу.\n- Исторические STEP остаются completed.\n'
)
(root / req_rel / 'REQ-001-base.md').write_text(req_text, encoding='utf-8')
adr_dir = root / 'docs/adr'
adr_dir.mkdir(parents=True, exist_ok=True)
adr_text = (
    '---\nschema: 1\nid: ADR-001\nstatus: accepted\ndate: 2027-01-02\ndeciders:\n  - maintainer\n'
    + 'supersedes: []\nsuperseded_by: []\nrequirements:\n  - REQ-001\nsteps:\n' + steps_yaml + '---\n\n'
    + '# ADR-001 — Base decision\n\n## Context\n\nBaseline qualification context.\n\n'
    + '## Problem\n\nPreserve history across Harness upgrade.\n\n## Decision\n\nKeep canonical artifacts immutable.\n\n'
    + '## Alternatives considered\n\n### Вариант A\n\nRewrite history — rejected.\n\n### Вариант B\n\nPreserve — chosen.\n\n'
    + '## Consequences\n\nHistorical proofs remain valid.\n\n## Security implications\n\nНе применимо.\n\n'
    + '## Data / migration implications\n\nНе применимо.\n\n'
    + '## Compatibility / operational implications\n\nHistorical STEP without mutation_paths remain valid.\n'
)
(adr_dir / 'ADR-001-base.md').write_text(adr_text, encoding='utf-8')
for sid in step_ids:
    body = vs.task('\n- command: `python3 -c "print(1)"`').replace('STEP-001', sid)
    body = body.replace('requirements: []', 'requirements:\n  - REQ-001', 1)
    body = body.replace('adrs: []', 'adrs:\n  - ADR-001', 1)
    (root / task_rel / (sid + '.md')).write_text(body, encoding='utf-8')
mf = root / '.harness/manifest.yaml'
mf.write_text(mf.read_text(encoding='utf-8').replace('  name: null', '  name: ' + name, 1), encoding='utf-8')
write_projections(root)
for idx, stage in enumerate(('requirements', 'roadmap'), 1):
    basis = init_review_basis(root, stage)
    ts_h = f'2027-01-02T00:00:0{idx}Z'
    ts_f = f'20270102T00000{idx}Z'
    review_text = (
        f'---\nschema: 1\nkind: init_review\nstage: {stage}\nverdict: pass\nreviewer_role: reviewer\n'
        f'finding_count: 0\nbasis: {basis}\ncreated_at: {ts_h}\n---\n\n'
        f'# PROJECT INIT Review — {stage}\n\n## Scope checked\n\nCurrent candidate contracts.\n\n'
        f'## Findings\n\nNo material findings.\n\n## Verdict rationale\n\npass.\n'
    )
    out = root / 'planning/init-reviews' / f'INIT-REVIEW-{ts_f}.md'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(review_text, encoding='utf-8')
print(json.dumps({'prepared': True, 'taskDir': str(task_rel), 'reqDir': str(req_rel)}))
"""

COMPLETE_STEP_SCRIPT = r"""
import json, sys, importlib.util, re
from pathlib import Path
cfg = json.loads(sys.argv[1])
sid, idx = cfg['sid'], int(cfg['idx'])
root = Path.cwd()
tools = root / '.harness/tools'
sys.path.insert(0, str(tools))
def load(name):
    spec = importlib.util.spec_from_file_location('issue403_' + name, tools / (name + '.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m
hr = load('verification-high-risk-self-test')
pc = load('planning_contract')
rc = load('review_contract')
hr.plan(root, sid, ['python3 -c "print(1)"'])
ver = hr.__dict__['run_step_verification'](root, sid)
r = hr.review(root, sid, location=None)
reports = sorted((root / 'planning/reviews' / sid).glob('REVIEW-*.md'))
if len(reports) != 1:
    raise RuntimeError('expected 1 review report for ' + sid)
rp = reports[0]
txt = rp.read_text(encoding='utf-8')
if idx == 0:
    txt = txt.replace('finding_contract: 3\n', '', 1)
    txt = re.sub(r'\n## Machine-readable findings\n.*?(?=\n## |\Z)', '\n', txt, flags=re.S)
elif idx == 1:
    txt = txt.replace('finding_contract: 3', 'finding_contract: 2', 1)
    txt = txt.replace('"schemaVersion": 3', '"schemaVersion": 2')
rp.write_text(txt, encoding='utf-8')
st_path = root / 'planning/tasks' / (sid + '.md')
st = st_path.read_text(encoding='utf-8').replace('status: in_progress', 'status: completed', 1)
st_path.write_text(st, encoding='utf-8')
from projection_contract import write_projections
write_projections(root)
proof = pc.step_completion_proof(root, sid)
errs = rc.validate_review_report(root, rp)
print(json.dumps({
    'step': sid, 'verStatus': ver['status'], 'reviewStatus': r['status'],
    'report': str(rp.relative_to(root)), 'proofComplete': proof['complete'],
    'proofReasons': proof['reasons'][:5], 'reviewErrors': errs[:5],
}))
"""

S4_PROOFS_SCRIPT = r"""
import json, sys
from pathlib import Path
root = Path.cwd()
import planning_contract as pc
import review_contract as rc
out = {}
for sid in ('STEP-001', 'STEP-002', 'STEP-003'):
    proof = pc.step_completion_proof(root, sid)
    reports = sorted((root / 'planning/reviews' / sid).glob('REVIEW-*.md'))
    out[sid] = {
        'complete': proof['complete'], 'reasons': proof['reasons'][:5],
        'reviewPath': str(reports[0].relative_to(root)) if reports else None,
        'reviewErrors': rc.validate_review_report(root, reports[0])[:5] if reports else ['missing review'],
        'statusCompleted': 'status: completed' in (root / 'planning/tasks' / (sid + '.md')).read_text(encoding='utf-8'),
        'noMutationPaths': 'mutation_paths' not in (root / 'planning/tasks' / (sid + '.md')).read_text(encoding='utf-8').split('---', 2)[1],
    }
out['immutabilityErrors'] = rc.validate_review_immutability(root, ci_mode=False)
print(json.dumps(out))
"""

S3_DISPATCH_SCRIPT = r"""
import json
from pathlib import Path
from command_dispatch import start_dispatch
root = Path.cwd()
res = start_dispatch(root, 'STEP PLAN STEP-001')
state_path = root / '.harness/local/execution/execution-status.json'
state = json.loads(state_path.read_text(encoding='utf-8'))
active = [e for e in state.get('executions', []) if e.get('status') == 'running']
print(json.dumps({
    'dispatchStatus': res.get('status'), 'reasonCode': res.get('reasonCode'),
    'activeCount': len(active), 'activeRootCommands': [e.get('rootCommand') for e in active],
    'stateRel': '.harness/local/execution/execution-status.json',
}))
"""

CANDIDATE_HISTORY_SCRIPT = r"""
import json
from pathlib import Path
import planning_contract as pc
import review_contract as rc
import control_api
from semantic_artifacts import write_plan_draft
root = Path.cwd()
cfg = json.loads(sys.argv[1])
out = {'steps': {}}
for sid in cfg['stepIds']:
    t = pc.read_task(root, sid)
    fm = t['frontmatter']
    item = {
        'status': fm.get('status'),
        'hasMutationPaths': 'mutation_paths' in fm,
        'scopeIssuesOptional': pc.mutation_scope_issues(root, t, required=False),
    }
    if cfg.get('checkProofs'):
        proof = pc.step_completion_proof(root, sid)
        reports = sorted((root / 'planning/reviews' / sid).glob('REVIEW-*.md'))
        item['proofComplete'] = proof['complete']
        item['proofReasons'] = proof['reasons'][:5]
        item['reviewErrors'] = rc.validate_review_report(root, reports[0]) if reports else ['missing review']
    out['steps'][sid] = item
out['immutabilityErrors'] = rc.validate_review_immutability(root, ci_mode=False) if cfg.get('checkProofs') else []
res = control_api.invoke({
    'schemaVersion': 1,
    'operation': 'StartOrResumeStepRun',
    'projectRoot': str(root),
    'gitRoot': str(root),
    'input': {'stepId': cfg['legacyStartStep']},
})
out['legacyStart'] = {
    'status': res.get('status'),
    'outcome': res.get('outcome'),
    'errorCode': (res.get('error') or {}).get('code') if isinstance(res.get('error'), dict) else None,
}
try:
    write_plan_draft(root, cfg['legacyStartStep'], {
        'implementationPlan': [{'title': 'Probe', 'actions': ['Probe action'], 'files': ['src/probe.py']}],
        'verification': [{'kind': 'command', 'value': 'python3 -V'}],
        'mutationPaths': None,
        'executionGroups': None,
    })
    out['nullMutationPathsDraft'] = {'raised': False, 'code': None}
except Exception as exc:
    out['nullMutationPathsDraft'] = {'raised': True, 'type': type(exc).__name__, 'code': getattr(exc, 'code', None)}
print(json.dumps(out))
"""

WRITER_LOCK_SCRIPT = r"""
import json
from pathlib import Path
from execution_status import execution_state_lock
root = Path.cwd()
try:
    with execution_state_lock(root):
        print(json.dumps({'acquired': True, 'error': None}))
except Exception as exc:
    print(json.dumps({'acquired': False, 'error': str(exc)[:400]}))
"""

INTERRUPT_CHILD_SCRIPT = r"""
import json, os, sys, time
from pathlib import Path
cfg = json.loads(sys.argv[1])
sys.path.insert(0, cfg['toolsDir'])
import harness_update
root = Path(cfg['root']).resolve()
os.chdir(root)
marker = Path(cfg['marker'])
retired = set(cfg['retired'])
point = cfg['point']
state = {'count': 0, 'done': False}

def write_marker(extra):
    payload = {'point': point, **extra}
    marker.write_text(json.dumps(payload), encoding='utf-8')
    time.sleep(60)

orig_write = harness_update.WorkingTree.write_bytes
orig_validator = harness_update._run_validator

if point in ('before_cleanup', 'during_cleanup'):
    def patched_write(self, path, content, *, mode=None):
        is_retired_delete = content is None and path in retired
        if is_retired_delete and point == 'before_cleanup' and not state['done']:
            state['done'] = True
            present = sum(1 for r in retired if (root / r).exists())
            write_marker({'retiredPresent': present, 'hook': 'before-delete'})
            return orig_write(self, path, content, mode=mode)
        res = orig_write(self, path, content, mode=mode)
        if is_retired_delete and point == 'during_cleanup':
            state['count'] += 1
            if state['count'] == cfg['nthDelete'] and not state['done']:
                state['done'] = True
                present = sum(1 for r in retired if (root / r).exists())
                write_marker({'retiredPresent': present, 'deletedCount': state['count'], 'hook': 'after-delete'})
        return res
    harness_update.WorkingTree.write_bytes = patched_write
elif point == 'after_cleanup':
    def patched_validator(root_arg, *, phase):
        orig_validator(root_arg, phase=phase)
        if phase == 'postcondition' and not state['done']:
            state['done'] = True
            present = sum(1 for r in retired if (root / r).exists())
            jpath = root / '.harness/local/update-journal/journal.json'
            jstate = json.loads(jpath.read_text(encoding='utf-8')).get('state') if jpath.is_file() else None
            lock = json.loads((root / '.harness/harness.lock.json').read_text(encoding='utf-8'))
            write_marker({
                'retiredPresent': present, 'journalState': jstate,
                'lockRelease': lock.get('release'), 'hook': 'postcondition-after-validator',
            })
    harness_update._run_validator = patched_validator
else:
    raise RuntimeError('unknown point ' + point)

result = harness_update.apply_update(root, target=cfg['target'], source_url=cfg['mirror'])
print(json.dumps({'unexpectedlyFinished': result.get('status')}))
"""

ROLLBACK_CHILD_SCRIPT = r"""
import json, sys
from pathlib import Path
cfg = json.loads(sys.argv[1])
sys.path.insert(0, cfg['toolsDir'])
import harness_update
root = Path(cfg['root']).resolve()
orig_validator = harness_update._run_validator

def failing_validator(root_arg, *, phase):
    orig_validator(root_arg, phase=phase)
    if phase == 'postcondition':
        raise harness_update.UpdateError('POSTCONDITION_FAILED', 'injected rollback probe')

harness_update._run_validator = failing_validator
try:
    result = harness_update.apply_update(root, target=cfg['target'], source_url=cfg['mirror'])
except Exception as exc:
    print(json.dumps({'raised': True, 'type': type(exc).__name__, 'code': getattr(exc, 'code', None)}))
    sys.exit(3)
print(json.dumps({'raised': False, 'status': result.get('status')}))
"""


def verify_baseline_tag(template_repo: Path, base_tag: str, expected_commit: str) -> dict[str, Any]:
    local_oid = git_out(template_repo, "rev-parse", f"refs/tags/{base_tag}^{{commit}}")
    if local_oid != expected_commit:
        raise QualifyError(f"{base_tag} local OID {local_oid} != expected {expected_commit}")
    ls = git(template_repo, "ls-remote", "origin", f"refs/tags/{base_tag}", timeout=60, check=False)
    remote_oid = None
    note = None
    if ls["returncode"] == 0 and ls["stdout"].strip():
        remote_oid = ls["stdout"].splitlines()[0].split()[0]
        if remote_oid != expected_commit:
            raise QualifyError(f"remote {base_tag} OID {remote_oid} != expected {expected_commit}")
    else:
        note = tail_text(ls["stderr"], 300) or "remote ls-remote returned empty"
    return {
        "tag": base_tag,
        "expectedCommit": expected_commit,
        "localCommit": local_oid,
        "remoteCommit": remote_oid,
        "remoteVerified": remote_oid == expected_commit,
        "remoteNote": note,
    }


def manifest_release_value(root: Path) -> str:
    text = (root / ".harness/manifest.yaml").read_text(encoding="utf-8")
    m = re.search(r'(?m)^  release:\s*["\']?([^"\'\s#]+)', text)
    if not m:
        raise QualifyError("cannot read manifest harness.release")
    return m.group(1).removeprefix("v")


def prepare_candidate_context(
    args: argparse.Namespace,
    tmp_root: Path,
) -> dict[str, Any]:
    tag = args.candidate_tag
    plain = tag.removeprefix("v")
    if args.candidate_dir is not None:
        cand_dir = args.candidate_dir
        status = git_out(cand_dir, "status", "--porcelain")
        if status:
            raise QualifyError(f"--candidate-dir is dirty: {tail_text(status, 500)}")
        head = git_out(cand_dir, "rev-parse", "HEAD")
        if args.candidate_sha and head != args.candidate_sha:
            raise QualifyError(f"--candidate-sha mismatch: HEAD={head}, expected={args.candidate_sha}")
        lock = json.loads((cand_dir / ".harness/harness.lock.json").read_text(encoding="utf-8"))
        graph = json.loads((cand_dir / ".harness/harness-update-graph.json").read_text(encoding="utf-8"))
        manifest_rel = manifest_release_value(cand_dir)
        if manifest_rel != plain or lock.get("release") != plain or lock.get("source", {}).get("ref") != tag or graph.get("latest") != tag:
            raise QualifyError(f"candidate-dir release metadata mismatch: manifest={manifest_rel}, lock={lock.get('release')}/{lock.get('source', {}).get('ref')}, graph={graph.get('latest')}")
        cand_repo_root = cand_dir
        source_commit = head
        release_files: list[str] = []
        mode_name = "candidate-dir"
        validate_res = run_bounded(
            [sys.executable, "-B", ".harness/tools/validate.py", "--mode", "ci"],
            cwd=cand_dir, timeout=300,
        )
        if validate_res["returncode"] != 0:
            raise QualifyError("candidate-dir validate.py --mode ci failed", tail=tail_text(validate_res["stdout"] + validate_res["stderr"]))
    else:
        source = args.candidate_source or args.template_repo
        disposable = tmp_root / "candidate-disposable"
        git(None, "clone", "--quiet", "--no-local", str(source), str(disposable), timeout=60)
        source_commit = args.candidate_source_sha or git_out(disposable, "rev-parse", "HEAD")
        git(disposable, "checkout", "--quiet", "--detach", source_commit, timeout=60)
        source_commit = git_out(disposable, "rev-parse", "HEAD")
        configure_git_repo(disposable)
        normalize_tracked_modes(disposable)
        release_py = args.maintainer_tools / "scripts" / "release.py"
        config_path = args.maintainer_tools / "config" / "release.json"
        prep_args = [
            sys.executable, str(release_py), "--config", str(config_path), "prepare",
            "--repo-dir", str(disposable), "--version", tag, "--transition-kind", "standard",
        ]
        if args.reload_required:
            prep_args.append("--reload-required")
        prep = run_bounded(prep_args, cwd=args.maintainer_tools, timeout=300)
        if prep["returncode"] != 0:
            raise QualifyError("release.py prepare failed", tail=tail_text(prep["stderr"] + prep["stdout"]))
        ver = run_bounded(
            [sys.executable, str(release_py), "--config", str(config_path), "verify",
             "--repo-dir", str(disposable), "--version", tag],
            cwd=args.maintainer_tools, timeout=300,
        )
        if ver["returncode"] != 0:
            raise QualifyError("release.py verify failed", tail=tail_text(ver["stderr"] + ver["stdout"]))
        release_files = git_out(disposable, "diff", "--name-only").splitlines()
        expected_release_files = {".harness/manifest.yaml", ".harness/harness.lock.json", ".harness/harness-update-graph.json"}
        if set(release_files) != expected_release_files:
            raise QualifyError(f"unexpected release.py prepare diff files: {release_files}")
        prepared_commit = commit_all(disposable, f"chore: prepare {tag} release snapshot")
        head = git_out(disposable, "rev-parse", "HEAD")
        if head != prepared_commit:
            raise QualifyError("HEAD moved after release prepare commit")
        if args.candidate_sha and head != args.candidate_sha:
            raise QualifyError(f"--candidate-sha mismatch after prepare: {head} != {args.candidate_sha}")
        cand_repo_root = disposable
        mode_name = "prepare-disposable"
        validate_res = run_bounded(
            [sys.executable, "-B", ".harness/tools/validate.py", "--mode", "ci"],
            cwd=disposable, timeout=300,
        )
        if validate_res["returncode"] != 0:
            raise QualifyError("prepared candidate validate.py --mode ci failed", tail=tail_text(validate_res["stdout"] + validate_res["stderr"]))

    prepared_commit = head
    candidate_tools = cand_repo_root / ".harness/tools"
    policy = tomllib.loads((cand_repo_root / ".harness/harness-update.toml").read_text(encoding="utf-8"))
    default_branch = policy.get("source", {}).get("default_branch")
    if not isinstance(default_branch, str) or not default_branch.strip():
        raise QualifyError("candidate policy source.default_branch missing")

    mirror = tmp_root / "candidate-mirror"
    git(None, "clone", "--quiet", "--mirror", "--no-local", str(cand_repo_root), str(mirror), timeout=60)
    for ref in (f"refs/heads/{default_branch}", f"refs/remotes/origin/{default_branch}", f"refs/tags/{tag}"):
        git(mirror, "update-ref", ref, prepared_commit)
    base_check = git(mirror, "rev-parse", "--verify", "--quiet", f"refs/tags/{args.base_tag}^{{commit}}", check=False)
    if base_check["returncode"] != 0:
        git(mirror, "fetch", "--quiet", str(args.template_repo), f"refs/tags/{args.base_tag}:refs/tags/{args.base_tag}", timeout=60)
    for ref in (f"refs/heads/{default_branch}", f"refs/remotes/origin/{default_branch}", f"refs/tags/{tag}"):
        observed = git_out(mirror, "rev-parse", ref)
        if observed != prepared_commit:
            raise QualifyError(f"mirror ref {ref} = {observed} != {prepared_commit}")
    mirror_base = git_out(mirror, "rev-parse", f"refs/tags/{args.base_tag}^{{commit}}")
    if mirror_base != args.baseline_commit:
        raise QualifyError(f"mirror {args.base_tag} OID {mirror_base} != baseline {args.baseline_commit}")

    return {
        "tag": tag,
        "plainRelease": plain,
        "mode": mode_name,
        "sourceCommit": source_commit,
        "preparedCommit": prepared_commit,
        "manifestRelease": manifest_release_value(cand_repo_root),
        "lockRelease": json.loads((cand_repo_root / ".harness/harness.lock.json").read_text(encoding="utf-8"))["release"],
        "graphLatest": json.loads((cand_repo_root / ".harness/harness-update-graph.json").read_text(encoding="utf-8"))["latest"],
        "releaseFilesChanged": release_files,
        "candidateTools": candidate_tools,
        "candidateRepoRoot": cand_repo_root,
        "mirror": mirror,
        "defaultBranch": default_branch,
        "candidateCiStatus": "PASS",
    }


# --- Fixture builders и overlays ---

LOCAL_SKILL_REL = ".agents/skills/local-custom-skill/SKILL.md"
LOCAL_SKILL_TEXT = (
    "---\nname: local-custom-skill\ndescription: Local project skill for issue 403 upgrade qualification.\n"
    "---\n\n# Local custom skill\n\nProject-owned third-party skill instructions; must survive Harness update.\n"
)
S6_MODIFIED_RELS = (
    ".harness/docs/ISSUE_382_VERIFICATION.md",
    ".harness/docs/RELEASE_QUALIFICATION.md",
)


def files_under(root: Path, rel_dir: str) -> list[str]:
    base = root / rel_dir
    if not base.is_dir():
        return []
    return sorted(p.relative_to(root).as_posix() for p in base.rglob("*") if p.is_file())


def build_scenario_fixture(
    sid: str,
    fixture_root: Path,
    *,
    args: argparse.Namespace,
) -> dict[str, Any]:
    """Создаёт committed fixture_base; возвращает meta для apply_overlay и protected_paths."""
    clone_baseline(args.template_repo, args.base_tag, fixture_root)
    meta: dict[str, Any] = {"overlayKind": "none", "protectedPaths": []}

    if sid == "s1-uninitialized":
        manifest_text = (fixture_root / ".harness/manifest.yaml").read_text(encoding="utf-8")
        if "  initialized: false" not in manifest_text:
            raise QualifyError("s1 baseline manifest must have initialized: false")
        return meta

    if sid == "s2-after-init":
        run_py_json(fixture_root, fixture_root / ".harness/tools", INIT_FIXTURE_SCRIPT,
                    {"custom": False, "stepIds": ["STEP-001"], "name": "qual-s2"}, timeout=120)
        fin = run_bounded(
            [sys.executable, "-B", ".harness/tools/finalize-project-init.py", "--name", "qual-s2", "--json"],
            cwd=fixture_root, timeout=300,
        )
        if fin["returncode"] != 0 or parse_json_output(fin["stdout"]).get("status") != "INITIALIZED":
            raise QualifyError("s2 finalize failed", tail=tail_text(fin["stdout"] + fin["stderr"]))
        commit_all(fixture_root, "baseline init STEP-001")
        vi = run_bounded([sys.executable, "-B", ".harness/tools/validate.py", "--mode", "ci"], cwd=fixture_root, timeout=300)
        if vi["returncode"] != 0:
            raise QualifyError("s2 baseline validate.py --mode ci failed", tail=tail_text(vi["stdout"] + vi["stderr"]))
        meta["protectedPaths"] = [
            "docs/requirements/REQ-001-base.md", "docs/adr/ADR-001-base.md",
            "planning/tasks/STEP-001.md", "docs/PROJECT.md",
        ]
        return meta

    if sid == "s3-in-progress-local-state":
        run_py_json(fixture_root, fixture_root / ".harness/tools", INIT_FIXTURE_SCRIPT,
                    {"custom": False, "stepIds": ["STEP-001"], "name": "qual-s3"}, timeout=120)
        fin = run_bounded(
            [sys.executable, "-B", ".harness/tools/finalize-project-init.py", "--name", "qual-s3", "--json"],
            cwd=fixture_root, timeout=300,
        )
        if fin["returncode"] != 0:
            raise QualifyError("s3 finalize failed", tail=tail_text(fin["stdout"] + fin["stderr"]))
        commit_all(fixture_root, "baseline init in-progress STEP-001")
        disp, _ = run_py_json(fixture_root, fixture_root / ".harness/tools", S3_DISPATCH_SCRIPT, {}, timeout=120)
        if disp["dispatchStatus"] != "SEMANTIC" or disp["activeCount"] < 1:
            raise QualifyError(f"s3 start_dispatch did not create active execution: {disp}")
        state_bytes = (fixture_root / ".harness/local/execution/execution-status.json").read_bytes()
        meta["overlayKind"] = "s3-local-state"
        meta["executionStateB64"] = __import__("base64").b64encode(state_bytes).decode("ascii")
        meta["executionStateSize"] = len(state_bytes)
        meta["activeExecutionCount"] = disp["activeCount"]
        meta["protectedPaths"] = [
            "planning/tasks/STEP-001.md",
            ".harness/local/execution/execution-status.json",
        ]
        return meta

    if sid == "s4-completed-v1-v2-v3":
        sids = ["STEP-001", "STEP-002", "STEP-003"]
        run_py_json(fixture_root, fixture_root / ".harness/tools", INIT_FIXTURE_SCRIPT,
                    {"custom": False, "stepIds": sids, "name": "qual-s4"}, timeout=120)
        fin = run_bounded(
            [sys.executable, "-B", ".harness/tools/finalize-project-init.py", "--name", "qual-s4", "--json"],
            cwd=fixture_root, timeout=300,
        )
        if fin["returncode"] != 0:
            raise QualifyError("s4 finalize failed", tail=tail_text(fin["stdout"] + fin["stderr"]))
        commit_all(fixture_root, "baseline init for completed v1/v2/v3 history")
        completions = []
        review_paths: list[str] = []
        for idx, step_id in enumerate(sids):
            data, _ = run_py_json(fixture_root, fixture_root / ".harness/tools", COMPLETE_STEP_SCRIPT,
                                  {"sid": step_id, "idx": idx}, timeout=120)
            if not data["proofComplete"] or data["reviewErrors"]:
                raise QualifyError(f"s4 pre-update proof/review invalid for {step_id}: {data}")
            commit_all(fixture_root, f"complete {step_id} with historical review contract")
            review_paths.append(data["report"])
            completions.append(data)
        vi = run_bounded([sys.executable, "-B", ".harness/tools/validate.py", "--mode", "ci"], cwd=fixture_root, timeout=300)
        if vi["returncode"] != 0:
            raise QualifyError("s4 pre-update validate.py --mode ci failed", tail=tail_text(vi["stdout"] + vi["stderr"]))
        proofs, _ = run_py_json(fixture_root, fixture_root / ".harness/tools", S4_PROOFS_SCRIPT, {}, timeout=120)
        for step_id in sids:
            item = proofs[step_id]
            if not item["complete"] or item["reviewErrors"] or not item["statusCompleted"] or not item["noMutationPaths"]:
                raise QualifyError(f"s4 baseline history not complete for {step_id}: {item}")
        if proofs["immutabilityErrors"]:
            raise QualifyError(f"s4 baseline review immutability errors: {proofs['immutabilityErrors'][:5]}")
        meta["protectedPaths"] = sorted(set(review_paths + [
            f"planning/tasks/{s}.md" for s in sids
        ] + ["docs/requirements/REQ-001-base.md", "docs/adr/ADR-001-base.md"]))
        meta["reviewPaths"] = sorted(review_paths)
        meta["preUpdateProofs"] = {k: v for k, v in proofs.items() if k != "immutabilityErrors"}
        meta["preUpdateImmutabilityClean"] = True
        meta["preUpdateCiPass"] = True
        return meta

    if sid == "s5-custom-paths-local-skills":
        run_py_json(fixture_root, fixture_root / ".harness/tools", INIT_FIXTURE_SCRIPT,
                    {"custom": True, "stepIds": ["STEP-001"], "name": "qual-s5"}, timeout=120)
        skill_path = fixture_root / LOCAL_SKILL_REL
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        skill_path.write_text(LOCAL_SKILL_TEXT, encoding="utf-8")
        fin = run_bounded(
            [sys.executable, "-B", ".harness/tools/finalize-project-init.py", "--name", "qual-s5", "--json"],
            cwd=fixture_root, timeout=300,
        )
        if fin["returncode"] != 0:
            raise QualifyError("s5 finalize failed", tail=tail_text(fin["stdout"] + fin["stderr"]))
        commit_all(fixture_root, "baseline init with custom paths and local skill")
        vi = run_bounded([sys.executable, "-B", ".harness/tools/validate.py", "--mode", "ci"], cwd=fixture_root, timeout=300)
        if vi["returncode"] != 0:
            raise QualifyError("s5 baseline validate.py --mode ci failed", tail=tail_text(vi["stdout"] + vi["stderr"]))
        cls_data, _ = run_py_json(fixture_root, fixture_root / ".harness/tools", CLASSIFY_CODE,
                                  {"paths": [LOCAL_SKILL_REL, "docs/local-user-notes.md", "custom/data/keep.bin"]}, timeout=60)
        skill_class = cls_data[LOCAL_SKILL_REL]
        if skill_class == "harness_owned":
            raise QualifyError("local skill unexpectedly classified as harness_owned")
        meta["localSkillOwnershipClass"] = skill_class
        meta["overlayKind"] = "s5-user-files"
        meta["customPaths"] = {
            "requirements": "custom/requirements",
            "taskDirectory": "custom/tasks",
            "reviewDirectory": "custom/reviews",
            "protocolFile": ".harness/docs/EXECUTION_PROTOCOL.md",
        }
        meta["protectedPaths"] = sorted(set(
            files_under(fixture_root, "custom")
            + files_under(fixture_root, "docs/requirements")
            + [LOCAL_SKILL_REL, "docs/local-user-notes.md", "custom/data/keep.bin"]
        ))
        return meta

    if sid == "s6-modified-retired-docs":
        for rel in S6_MODIFIED_RELS:
            p = fixture_root / rel
            p.write_bytes(p.read_bytes() + b"\nMaintainer customization retained across update (#403).\n")
        commit_all(fixture_root, "customize two retired managed docs")
        meta["overlayKind"] = "s6-mode"
        meta["protectedPaths"] = list(S6_MODIFIED_RELS)
        return meta

    if sid == "s7-dirty-worktree":
        notes = fixture_root / "docs/local-user-notes.md"
        notes.write_text("# Local user notes\n\nBaseline line.\n", encoding="utf-8")
        commit_all(fixture_root, "add baseline user notes file")
        meta["overlayKind"] = "s7-dirty"
        meta["protectedPaths"] = [
            "docs/local-user-notes.md", "docs/user-staged.md",
            "docs/user-untracked.txt", ".harness/local/user-scratch/keep.txt",
        ]
        return meta

    raise QualifyError(f"unknown scenario {sid}")


def apply_scenario_overlay(root: Path, meta: dict[str, Any]) -> None:
    kind = meta["overlayKind"]
    if kind == "none":
        return
    if kind == "s3-local-state":
        state_path = root / ".harness/local/execution/execution-status.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_bytes(base64.b64decode(meta["executionStateB64"]))
        lock_path = root / ".harness/local/execution/execution-status.lock"
        if not lock_path.exists():
            lock_path.write_bytes(b"")
        return
    if kind == "s5-user-files":
        notes = root / "docs/local-user-notes.md"
        notes.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text("# User notes outside Harness ownership\n\nMust not be touched by updater.\n", encoding="utf-8")
        os.chmod(notes, 0o644)
        blob = root / "custom/data/keep.bin"
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(bytes(range(256)) + b"\x00\xffissue403-binary\n" * 3)
        os.chmod(blob, 0o600)
        return
    if kind == "s6-mode":
        os.chmod(root / S6_MODIFIED_RELS[1], 0o600)
        return
    if kind == "s7-dirty":
        notes = root / "docs/local-user-notes.md"
        notes.write_bytes(notes.read_bytes() + b"Unstaged user edit before HARNESS UPDATE.\n")
        staged = root / "docs/user-staged.md"
        staged.write_text("# Staged user file\n\nAdded in git index before update.\n", encoding="utf-8")
        git(root, "add", "docs/user-staged.md")
        untracked = root / "docs/user-untracked.txt"
        untracked.write_bytes(b"untracked user content\n" * 4)
        os.chmod(untracked, 0o640)
        scratch = root / ".harness/local/user-scratch/keep.txt"
        scratch.parent.mkdir(parents=True, exist_ok=True)
        scratch.write_bytes(b"local ignored scratch content\n")
        return
    raise QualifyError(f"unknown overlay kind {kind}")


def make_instance(
    sid: str,
    fixture_repo: Path,
    meta: dict[str, Any],
    dest: Path,
    *,
    reference_non_index: dict[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]]:
    root = clone_fixture(fixture_repo, dest)
    apply_scenario_overlay(root, meta)
    s0 = snapshot(root)
    if reference_non_index is not None:
        non_index_s0 = {k: v for k, v in s0.items() if k != GIT_INDEX_KEY}
        if non_index_s0 != reference_non_index:
            diff = snapshot_diff(reference_non_index, non_index_s0)
            raise QualifyError(f"{sid} overlay S0 differs from reference S0 at: {diff}")
    return root, s0


# --- Postconditions и сценарии ---

def protected_mismatches(root: Path, s0: dict[str, Any], protected: list[str]) -> list[str]:
    now = snapshot(root)
    return [rel for rel in protected if now.get(rel) != s0.get(rel)]


def verify_lock_manifest(root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    lock = json.loads((root / ".harness/harness.lock.json").read_text(encoding="utf-8"))
    plain = manifest_release_value(root)
    expected = ctx["cand"]["plainRelease"]
    commit_expected = ctx["cand"]["preparedCommit"]
    checks = {
        "lockRelease": lock.get("release"),
        "lockSourceRef": (lock.get("source") or {}).get("ref"),
        "lockSourceCommit": (lock.get("source") or {}).get("commit"),
        "manifestRelease": plain,
    }
    ok = (
        checks["lockRelease"] == expected
        and checks["lockSourceRef"] == ctx["cand"]["tag"]
        and checks["lockSourceCommit"] == commit_expected
        and plain == expected
    )
    if not ok:
        raise QualifyError(f"lock/manifest mismatch after update: {checks}")
    return checks


def verify_post_update(root: Path, s0: dict[str, Any], sid: str, ctx: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    lock_info = verify_lock_manifest(root, ctx)
    if (root / JOURNAL_REL / "journal.json").exists():
        raise QualifyError("update journal still present after completed APPLY")
    mismatches = protected_mismatches(root, s0, meta["protectedPaths"])
    if mismatches:
        raise QualifyError(f"protected paths changed bytes/mode: {mismatches[:8]}")
    keep = set(S6_MODIFIED_RELS) if sid == "s6-modified-retired-docs" else set()
    pristine = [p for p in ctx["retired"] if p not in keep]
    remaining = [p for p in pristine if (root / p).exists()]
    if remaining:
        raise QualifyError(f"pristine retired paths not deleted ({len(remaining)}): {remaining[:8]}")
    extra: dict[str, Any] = {}
    if sid == "s5-custom-paths-local-skills":
        mf_data, _ = run_py_json(root, ctx["cand"]["candidateTools"], r"""
import json
from harness_config import load_manifest, get
m = load_manifest(__import__('pathlib').Path.cwd())
print(json.dumps({
    'requirements': get(m, 'sources.requirements'),
    'taskDirectory': get(m, 'protocol.taskDirectory'),
    'reviewDirectory': get(m, 'protocol.reviewDirectory'),
    'protocolFile': get(m, 'protocol.file'),
}))
""", {}, timeout=60)
        expected_cp = meta["customPaths"]
        if mf_data != expected_cp:
            raise QualifyError(f"s5 custom manifest paths changed: {mf_data} != {expected_cp}")
        cand_cls, _ = run_py_json(root, ctx["cand"]["candidateTools"], CLASSIFY_CODE,
                                  {"paths": [LOCAL_SKILL_REL]}, timeout=60)
        if cand_cls[LOCAL_SKILL_REL] == "harness_owned":
            raise QualifyError("local skill became harness_owned in candidate policy")
        extra["manifestPathsAfter"] = mf_data
        extra["candidateSkillOwnershipClass"] = cand_cls[LOCAL_SKILL_REL]
    if sid == "s6-modified-retired-docs":
        modes = {rel: oct(stat.S_IMODE((root / rel).stat().st_mode)) for rel in S6_MODIFIED_RELS}
        if modes[S6_MODIFIED_RELS[1]] != "0o600":
            raise QualifyError(f"s6 expected 0o600 mode preserved for RELEASE_QUALIFICATION.md, got {modes}")
        extra["preservedModes"] = modes
    return {
        "lockManifest": lock_info,
        "pristineRetiredDeleted": len(pristine) - len(remaining),
        "pristineRetiredExpected": len(pristine),
        "protectedVerified": len(meta["protectedPaths"]),
        **extra,
    }


def repeat_no_update(root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    before = snapshot(root)
    data, res = updater_cli(
        root, action="apply", target=ctx["cand"]["tag"], mirror=ctx["cand"]["mirror"],
        external_tools=ctx["cand"]["candidateTools"], timeout=300,
    )
    after = snapshot(root)
    if data.get("status") != "NO_UPDATE":
        raise QualifyError(f"repeat APPLY expected NO_UPDATE, got {data.get('status')} ({data.get('reasonCode')})")
    if before != after:
        raise QualifyError(f"repeat NO_UPDATE mutated snapshot: {snapshot_diff(before, after)}")
    return {
        "status": data.get("status"),
        "exitCode": res["returncode"],
        "repositoryMutated": data.get("repositoryMutated"),
        "snapshotUnchanged": True,
        "durationMs": res["durationMs"],
    }


def run_candidate_history_checks(root: Path, ctx: dict[str, Any], step_ids: list[str], check_proofs: bool) -> dict[str, Any]:
    data, _ = run_py_json(
        root, ctx["cand"]["candidateTools"], CANDIDATE_HISTORY_SCRIPT,
        {"stepIds": step_ids, "legacyStartStep": "STEP-001", "checkProofs": check_proofs}, timeout=120,
    )
    for sid in step_ids:
        info = data["steps"][sid]
        if info["hasMutationPaths"] or info["scopeIssuesOptional"] != []:
            raise QualifyError(f"non-retroactivity failed for {sid}: {info}")
        if check_proofs:
            if info["status"] != "completed" or not info.get("proofComplete") or info.get("reviewErrors"):
                raise QualifyError(f"historical completion invalid after update for {sid}: {info}")
    if data["immutabilityErrors"]:
        raise QualifyError(f"review immutability errors after update: {data['immutabilityErrors'][:5]}")
    if data["legacyStart"].get("errorCode") != "MUTATION_PATHS_REQUIRED" or data["legacyStart"].get("status") != "BLOCKED":
        raise QualifyError(f"legacy StartOrResumeStepRun expected MUTATION_PATHS_REQUIRED, got {data['legacyStart']}")
    draft = data["nullMutationPathsDraft"]
    if not draft.get("raised") or draft.get("code") != "MUTATION_PATHS_INVALID":
        raise QualifyError(f"mutationPaths None expected MUTATION_PATHS_INVALID, got {draft}")
    return data


def run_s4_manual_and_ci(root: Path) -> dict[str, Any]:
    manual = run_bounded([sys.executable, "-B", ".harness/tools/validate.py", "--mode", "manual"], cwd=root, timeout=300)
    if manual["returncode"] != 0:
        raise QualifyError("s4 post-update validate.py --mode manual failed", tail=tail_text(manual["stdout"] + manual["stderr"]))
    commit_all(root, "chore: apply candidate Harness update in s4")
    ci = run_bounded([sys.executable, "-B", ".harness/tools/validate.py", "--mode", "ci"], cwd=root, timeout=300)
    if ci["returncode"] != 0:
        raise QualifyError("s4 post-update validate.py --mode ci failed after commit", tail=tail_text(ci["stdout"] + ci["stderr"]))
    return {"manualStatus": "PASS", "ciAfterCommitStatus": "PASS", "manualTail": tail_text(manual["stdout"], 200)}


def run_main_normal_flow(sid: str, root: Path, s0: dict[str, Any], ctx: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    checked, cres = updater_cli(
        root, action="check", target=ctx["cand"]["tag"], mirror=ctx["cand"]["mirror"],
        external_tools=ctx["cand"]["candidateTools"], timeout=300,
    )
    if checked.get("status") != "PASS" or cres["returncode"] != 0:
        raise QualifyError(f"external CHECK expected PASS, got {checked.get('status')}/{checked.get('reasonCode')}", tail=checked.get("message"))
    if snapshot(root) != s0:
        raise QualifyError("external CHECK is not read-only (snapshot changed)")
    handed_over: list[str] = []
    for hop in checked.get("hops") or []:
        for p in hop.get("handedOver") or []:
            if p not in handed_over:
                handed_over.append(p)
    check_info = {
        "status": checked.get("status"),
        "exitCode": cres["returncode"],
        "durationMs": cres["durationMs"],
        "resolvedTarget": checked.get("resolvedTarget"),
        "route": checked.get("route"),
        "checkedThrough": checked.get("checkedThrough"),
        "handedOverCount": len(handed_over),
        "snapshotUnchanged": True,
    }
    settled = settle_apply(
        root, target=ctx["cand"]["tag"], mirror=ctx["cand"]["mirror"],
        external_tools=ctx["cand"]["candidateTools"],
    )
    applied = settled["result"]
    if applied.get("status") != "UPDATED":
        raise QualifyError(f"external APPLY expected UPDATED, got {applied.get('status')}/{applied.get('reasonCode')}", tail=applied.get("message"))
    post = verify_post_update(root, s0, sid, ctx, meta)
    scenario_extra: dict[str, Any] = {}
    if sid == "s2-after-init":
        scenario_extra["nonRetroactivityAndMachineApi"] = run_candidate_history_checks(root, ctx, ["STEP-001"], False)
    elif sid == "s4-completed-v1-v2-v3":
        scenario_extra["nonRetroactivityAndHistory"] = run_candidate_history_checks(
            root, ctx, ["STEP-001", "STEP-002", "STEP-003"], True,
        )
        scenario_extra["validators"] = run_s4_manual_and_ci(root)
        # Повторная проверка protected bytes/mode после commit (git commit не меняет bytes).
        post_commit_mm = protected_mismatches(root, s0, meta["protectedPaths"])
        if post_commit_mm:
            raise QualifyError(f"s4 protected paths changed after commit: {post_commit_mm}")
    elif sid == "s6-modified-retired-docs":
        missing_ho = [p for p in S6_MODIFIED_RELS if p not in handed_over]
        if missing_ho:
            raise QualifyError(f"s6 external CHECK handedOver missing modified retired: {missing_ho}; got {handed_over[:12]}")
        scenario_extra["handedOverVerified"] = list(S6_MODIFIED_RELS)
    repeat = repeat_no_update(root, ctx)
    return {
        "check": check_info,
        "apply": {
            "status": applied.get("status"),
            "exitCode": settled["lastExitCode"],
            "reloadRequired": applied.get("reloadRequired"),
            "attempts": settled["attempts"],
            "report": applied.get("report"),
        },
        "postconditions": post,
        "scenarioExtra": scenario_extra,
        "repeatNoUpdate": repeat,
    }


def run_s1_embedded_extra(sid: str, fixture_repo: Path, meta: dict[str, Any], sdir: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    root, s0 = make_instance(sid, fixture_repo, meta, sdir / "embedded-v0162")
    chk, cres = updater_cli(
        root, action="check", target=ctx["cand"]["tag"], mirror=ctx["cand"]["mirror"],
        external_tools=None, timeout=300,
    )
    if chk.get("status") != "PASS" or snapshot(root) != s0:
        raise QualifyError(f"embedded v0.16.2 check failed or mutated snapshot: {chk.get('status')}/{chk.get('reasonCode')}")
    settled = settle_apply(
        root, target=ctx["cand"]["tag"], mirror=ctx["cand"]["mirror"], external_tools=None,
    )
    applied = settled["result"]
    if applied.get("status") != "UPDATED":
        raise QualifyError(f"embedded v0.16.2 apply expected UPDATED, got {applied.get('status')}", tail=applied.get("message"))
    post = verify_post_update(root, s0, sid, ctx, meta)
    rep = repeat_no_update(root, ctx)
    return {
        "checkStatus": chk.get("status"), "checkExitCode": cres["returncode"],
        "applyStatus": applied.get("status"), "applyExitCode": settled["lastExitCode"],
        "attempts": settled["attempts"], "pristineRetiredDeleted": post["pristineRetiredDeleted"],
        "repeatStatus": rep["status"],
    }


def run_s6_embedded_blocked(fixture_repo: Path, meta: dict[str, Any], sdir: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    sid = "s6-modified-retired-docs"
    root, s0 = make_instance(sid, fixture_repo, meta, sdir / "embedded-blocked")
    results = {}
    for action in ("check", "apply"):
        data, res = updater_cli(
            root, action=action, target=ctx["cand"]["tag"], mirror=ctx["cand"]["mirror"],
            external_tools=None, timeout=300,
        )
        if data.get("status") != "BLOCKED" or data.get("reasonCode") != "CURRENT_RELEASE_DRIFT" or res["returncode"] != 2:
            raise QualifyError(f"s6 embedded {action} expected BLOCKED CURRENT_RELEASE_DRIFT rc=2, got {data.get('status')}/{data.get('reasonCode')}/rc={res['returncode']}")
        if snapshot(root) != s0:
            raise QualifyError(f"s6 embedded {action} mutated snapshot before BLOCKED")
        results[action] = {
            "status": data.get("status"), "reasonCode": data.get("reasonCode"),
            "exitCode": res["returncode"], "snapshotUnchanged": True,
        }
    return results


def run_s7_preflight_blocked(fixture_repo: Path, meta: dict[str, Any], sdir: Path, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    subchecks = []
    for mode in ("unstaged-managed-drift", "staged-managed-drift"):
        root, _ = make_instance("s7-dirty-worktree", fixture_repo, meta, sdir / f"blocked-{mode}")
        target_file = root / ".harness/tools/validate.py"
        target_file.write_bytes(target_file.read_bytes() + b"\n# local managed drift probe (#403)\n")
        if mode == "staged-managed-drift":
            git(root, "add", ".harness/tools/validate.py")
        s0 = snapshot(root)
        for label, ext in (("embedded", None), ("external", ctx["cand"]["candidateTools"])):
            for action in ("check", "apply"):
                data, res = updater_cli(
                    root, action=action, target=ctx["cand"]["tag"], mirror=ctx["cand"]["mirror"],
                    external_tools=ext, timeout=300,
                )
                if data.get("status") != "BLOCKED":
                    raise QualifyError(f"s7 {mode} {label} {action} expected BLOCKED, got {data.get('status')}")
                if data.get("reasonCode") != "CURRENT_RELEASE_DRIFT":
                    raise QualifyError(f"s7 {mode} {label} {action} expected CURRENT_RELEASE_DRIFT, got {data.get('reasonCode')}")
                if snapshot(root) != s0:
                    raise QualifyError(f"s7 {mode} {label} {action} mutated snapshot on BLOCKED")
                subchecks.append({
                    "mode": mode, "engine": label, "action": action,
                    "status": data.get("status"), "reasonCode": data.get("reasonCode"),
                    "exitCode": res["returncode"], "snapshotUnchanged": True,
                })
    return subchecks


# --- SIGKILL interruption и in-process rollback ---

def run_sigkill_point(
    root: Path,
    *,
    payload: dict[str, Any],
    marker: Path,
    stderr_path: Path,
    stdout_path: Path,
    deadline_seconds: float = 120,
) -> dict[str, Any]:
    with open(stdout_path, "wb") as out_fh, open(stderr_path, "wb") as err_fh:
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", INTERRUPT_CHILD_SCRIPT, json.dumps(payload)],
            cwd=str(root), stdout=out_fh, stderr=err_fh, start_new_session=True,
        )
        deadline = time.monotonic() + deadline_seconds
        reached = False
        while time.monotonic() < deadline:
            if marker.is_file():
                reached = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        if proc.poll() is None:
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                proc.kill()
            proc.wait(timeout=15)
        else:
            proc.wait(timeout=5)
    err_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
    if not reached:
        raise QualifyError(
            f"child exited/timeout before interruption marker point={payload['point']} rc={proc.returncode}",
            tail=tail_text(err_text, 1400),
        )
    try:
        marker_data = json.loads(marker.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise QualifyError(f"marker is not valid JSON for {payload['point']}", tail=tail_text(err_text, 800)) from exc
    return {"markerData": marker_data, "killedPid": proc.pid, "childExitAfterKill": proc.returncode}


def run_one_interruption(
    sid: str,
    point: str,
    *,
    fixture_repo: Path,
    meta: dict[str, Any],
    ref_non_index: dict[str, Any],
    sdir: Path,
    ctx: dict[str, Any],
    nth_delete: int,
) -> dict[str, Any]:
    t0 = time.monotonic()
    root, s0 = make_instance(sid, fixture_repo, meta, sdir / f"int-{point}", reference_non_index=ref_non_index)
    pristine_count = meta["pristineRetiredCount"]
    marker = sdir / "markers" / f"{sid}-{point}-marker.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    if marker.exists():
        marker.unlink()
    keep_retired_set = set(S6_MODIFIED_RELS) if sid == "s6-modified-retired-docs" else set()
    pristine_retired = [rel for rel in ctx["retired"] if rel not in keep_retired_set]
    payload = {
        "root": str(root), "toolsDir": str(ctx["cand"]["candidateTools"]),
        "target": ctx["cand"]["tag"], "mirror": str(ctx["cand"]["mirror"]),
        "retired": pristine_retired, "point": point, "marker": str(marker),
        "nthDelete": nth_delete,
    }
    kill_info = run_sigkill_point(
        root, payload=payload, marker=marker,
        stderr_path=sdir / "markers" / f"{sid}-{point}-stderr.log",
        stdout_path=sdir / "markers" / f"{sid}-{point}-stdout.log",
        deadline_seconds=120,
    )
    marker_data = kill_info["markerData"]
    journal_path = root / JOURNAL_REL / "journal.json"
    if not journal_path.is_file():
        raise QualifyError(f"journal.json missing after SIGKILL at {point}")

    keep_retired = set(S6_MODIFIED_RELS) if sid == "s6-modified-retired-docs" else set()
    present_on_disk = sum(1 for rel in ctx["retired"] if rel not in keep_retired and (root / rel).exists())
    if point == "before_cleanup":
        if marker_data.get("retiredPresent") != pristine_count or present_on_disk != pristine_count:
            raise QualifyError(f"before_cleanup retired counts mismatch: marker={marker_data.get('retiredPresent')} disk={present_on_disk} expected={pristine_count}")
        non_index_now = {k: v for k, v in snapshot(root).items() if k != GIT_INDEX_KEY}
        if non_index_now == {k: v for k, v in s0.items() if k != GIT_INDEX_KEY}:
            raise QualifyError("before_cleanup reached without partial managed writes before first retired delete")
    elif point == "during_cleanup":
        expected_left = pristine_count - nth_delete
        if marker_data.get("retiredPresent") != expected_left or present_on_disk != expected_left:
            raise QualifyError(f"during_cleanup retired counts mismatch: marker={marker_data.get('retiredPresent')} disk={present_on_disk} expected={expected_left}")
    else:
        if present_on_disk != 0 or marker_data.get("retiredPresent") != 0:
            raise QualifyError(f"after_cleanup expected 0 retired files left, found {present_on_disk}")
        if marker_data.get("journalState") != "verifying":
            raise QualifyError(f"after_cleanup expected journal state verifying, got {marker_data.get('journalState')}")
        lock_now = json.loads((root / ".harness/harness.lock.json").read_text(encoding="utf-8"))
        if lock_now.get("release") != ctx["cand"]["plainRelease"]:
            raise QualifyError("after_cleanup lock not yet candidate at kill point")

    extra: dict[str, Any] = {}
    if point == "after_cleanup" and sid == "s3-in-progress-local-state":
        wdata, _ = run_py_json(root, ctx["cand"]["candidateTools"], WRITER_LOCK_SCRIPT, {}, timeout=60)
        if wdata.get("acquired") is not False or "UPDATE_IN_PROGRESS" not in (wdata.get("error") or ""):
            raise QualifyError(f"foreign execution writer was not blocked by pending journal: {wdata}")
        extra["writerBlockedByJournal"] = {"blocked": True, "code": "UPDATE_IN_PROGRESS", "detail": wdata.get("error")}

    if point == "before_cleanup" and sid == "s1-uninitialized":
        chk, _ = updater_cli(
            root, action="check", target=ctx["cand"]["tag"], mirror=ctx["cand"]["mirror"],
            external_tools=ctx["cand"]["candidateTools"], timeout=300,
        )
        if chk.get("status") != "BLOCKED" or chk.get("reasonCode") != "UPDATE_JOURNAL_PENDING":
            raise QualifyError(f"CHECK with pending journal expected UPDATE_JOURNAL_PENDING, got {chk.get('status')}/{chk.get('reasonCode')}")
        extra["checkWhilePendingJournal"] = {"status": chk.get("status"), "reasonCode": chk.get("reasonCode")}

    rec = run_bounded(
        [sys.executable, "-B", ".harness/tools/harness-update.py", "recover", "--json"],
        cwd=root, timeout=300,
    )
    rec_json = parse_json_output(rec["stdout"])
    if rec["returncode"] != 0 or rec_json.get("status") != "RECOVERED" or rec_json.get("rolledBack") is not True:
        raise QualifyError(f"recover CLI failed at {point}: rc={rec['returncode']} status={rec_json.get('status')}", tail=tail_text(rec["stderr"]))
    if journal_path.exists():
        raise QualifyError("journal.json still exists after recover")
    after_rec = snapshot(root)
    if after_rec != s0:
        raise QualifyError(f"recover snapshot != S0 at {point}: {snapshot_diff(s0, after_rec)}")

    settled = settle_apply(
        root, target=ctx["cand"]["tag"], mirror=ctx["cand"]["mirror"],
        external_tools=ctx["cand"]["candidateTools"],
    )
    if settled["result"].get("status") != "UPDATED":
        raise QualifyError(f"post-recover APPLY expected UPDATED, got {settled['result'].get('status')}")
    post = verify_post_update(root, s0, sid, ctx, meta)
    rep = repeat_no_update(root, ctx)
    return {
        "point": point,
        "passed": True,
        "durationMs": int((time.monotonic() - t0) * 1000),
        "marker": marker_data,
        "journalPresentAfterKill": True,
        "recover": {
            "status": rec_json.get("status"), "rolledBack": rec_json.get("rolledBack"),
            "exitCode": rec["returncode"], "snapshotEqualsS0": True,
        },
        "reapplyStatus": "UPDATED",
        "reapplyProtectedVerified": post["protectedVerified"],
        "repeatStatus": rep["status"],
        **extra,
    }


def run_one_rollback(
    sid: str,
    *,
    fixture_repo: Path,
    meta: dict[str, Any],
    ref_non_index: dict[str, Any],
    sdir: Path,
    ctx: dict[str, Any],
) -> dict[str, Any]:
    root, s0 = make_instance(sid, fixture_repo, meta, sdir / "rollback", reference_non_index=ref_non_index)
    payload = {
        "root": str(root), "toolsDir": str(ctx["cand"]["candidateTools"]),
        "target": ctx["cand"]["tag"], "mirror": str(ctx["cand"]["mirror"]),
    }
    res = run_bounded(
        [sys.executable, "-B", "-c", ROLLBACK_CHILD_SCRIPT, json.dumps(payload)],
        cwd=root, timeout=300,
    )
    data = parse_json_output(res["stdout"])
    if data.get("raised") is not True or res["returncode"] == 0:
        raise QualifyError(f"injected rollback probe did not raise to caller: rc={res['returncode']} data={data}")
    if data.get("code") != "POSTCONDITION_FAILED":
        raise QualifyError(f"rollback probe raised unexpected code: {data}")
    if (root / JOURNAL_REL / "journal.json").exists():
        raise QualifyError("journal.json remains after synchronous rollback")
    after = snapshot(root)
    if after != s0:
        raise QualifyError(f"rollback snapshot != S0: {snapshot_diff(s0, after)}")
    return {
        "passed": True, "exitCode": res["returncode"], "errorCode": data.get("code"),
        "durationMs": res["durationMs"], "snapshotEqualsS0": True, "journalAbsent": True,
    }


def run_one_scenario(
    sid: str,
    args: argparse.Namespace,
    cand_ctx: dict[str, Any],
    retired: list[str],
    tmp_root: Path,
    progress: Any,
) -> dict[str, Any]:
    t0 = time.monotonic()
    sdir = tmp_root / "scenarios" / sid
    sdir.mkdir(parents=True, exist_ok=True)
    ctx = {"cand": cand_ctx, "retired": retired}
    res: dict[str, Any] = {
        "id": sid, "status": "FAIL", "interruptions": [], "rollback": None, "reasons": [],
    }
    try:
        fixture_repo = sdir / "fixture_base"
        meta = build_scenario_fixture(sid, fixture_repo, args=args)
        progress(f"{sid}: fixture готов")
        res["protectedPathsCount"] = len(meta["protectedPaths"])
        keep = set(S6_MODIFIED_RELS) if sid == "s6-modified-retired-docs" else set()
        pristine_retired = [p for p in retired if p not in keep]
        meta["pristineRetiredCount"] = len(pristine_retired)
        res["pristineRetiredCount"] = len(pristine_retired)
        if "localSkillOwnershipClass" in meta:
            res["localSkillOwnershipClass"] = meta["localSkillOwnershipClass"]
        if "activeExecutionCount" in meta:
            res["baselineActiveExecutionCount"] = meta["activeExecutionCount"]
        if "customPaths" in meta:
            res["customPaths"] = meta["customPaths"]
        nth_delete = 2 if len(pristine_retired) >= 3 else 1
        res["interruptionNthDelete"] = nth_delete

        main_root, s0_main = make_instance(sid, fixture_repo, meta, sdir / "normal")
        ref_non_index = {k: v for k, v in s0_main.items() if k != GIT_INDEX_KEY}

        res["mainFlow"] = run_main_normal_flow(sid, main_root, s0_main, ctx, meta)
        progress(f"{sid}: основной CHECK/APPLY/postconditions/NO_UPDATE пройден")

        if sid == "s1-uninitialized":
            res["embeddedLegacyUpdater"] = run_s1_embedded_extra(sid, fixture_repo, meta, sdir, ctx)
            progress(f"{sid}: embedded v0.16.2 legacy updater extra пройден")
        elif sid == "s6-modified-retired-docs":
            res["embeddedBlocked"] = run_s6_embedded_blocked(fixture_repo, meta, sdir, ctx)
            progress(f"{sid}: embedded v0.16.2 BLOCKED subcheck пройден")
        elif sid == "s7-dirty-worktree":
            res["preflightBlockedSubchecks"] = run_s7_preflight_blocked(fixture_repo, meta, sdir, ctx)
            progress(f"{sid}: preflight BLOCKED subchecks пройдены")

        try:
            res["rollback"] = run_one_rollback(
                sid, fixture_repo=fixture_repo, meta=meta, ref_non_index=ref_non_index, sdir=sdir, ctx=ctx,
            )
        except Exception as exc:
            res["rollback"] = {
                "passed": False, "reason": str(exc),
                "diagnosticTail": tail_text(getattr(exc, "tail", str(exc)), 1000),
            }
            res["reasons"].append(f"in-process rollback: {exc}")
        progress(f"{sid}: in-process rollback {'PASS' if res['rollback']['passed'] else 'FAIL'}")

        if not args.skip_interruptions:
            for point in INTERRUPTION_POINTS:
                try:
                    item = run_one_interruption(
                        sid, point, fixture_repo=fixture_repo, meta=meta,
                        ref_non_index=ref_non_index, sdir=sdir, ctx=ctx, nth_delete=nth_delete,
                    )
                    res["interruptions"].append(item)
                except Exception as exc:
                    res["interruptions"].append({
                        "point": point, "passed": False, "reason": str(exc),
                        "diagnosticTail": tail_text(getattr(exc, "tail", str(exc)), 1000),
                    })
                    res["reasons"].append(f"interruption {point}: {exc}")
                progress(f"{sid}: interruption {point} {'PASS' if res['interruptions'][-1]['passed'] else 'FAIL'}")
    except Exception as exc:
        res["reasons"].append(str(exc))
        res["diagnosticTail"] = tail_text(getattr(exc, "tail", str(exc)), 1400)
    res["status"] = "PASS" if not res["reasons"] else "FAIL"
    res["durationMs"] = int((time.monotonic() - t0) * 1000)
    return res


def summarize_contracts(report: dict[str, Any]) -> dict[str, Any]:
    scenarios = report.get("scenarios", [])
    check_statuses = sorted({s["mainFlow"]["check"]["status"] for s in scenarios if "mainFlow" in s})
    check_exit_codes = sorted({s["mainFlow"]["check"]["exitCode"] for s in scenarios if "mainFlow" in s})
    apply_statuses = sorted({s["mainFlow"]["apply"]["status"] for s in scenarios if "mainFlow" in s})
    no_update_statuses = sorted({s["mainFlow"]["repeatNoUpdate"]["status"] for s in scenarios if "mainFlow" in s})
    blocked_codes: set[str] = set()
    blocked_exit_codes: set[int] = set()
    rec_statuses: set[str] = set()
    rec_exit_codes: set[int] = set()
    for s in scenarios:
        for item in s.get("preflightBlockedSubchecks") or []:
            blocked_codes.add(str(item.get("reasonCode")))
            blocked_exit_codes.add(item.get("exitCode"))
        eb = s.get("embeddedBlocked") or {}
        for action_info in eb.values():
            blocked_codes.add(str(action_info.get("reasonCode")))
            blocked_exit_codes.add(action_info.get("exitCode"))
        for it in s.get("interruptions") or []:
            rec = it.get("recover")
            if rec:
                rec_statuses.add(str(rec.get("status")))
                rec_exit_codes.add(rec.get("exitCode"))
    prepared = (report.get("candidate") or {}).get("preparedCommit")
    with_main = [s for s in scenarios if "mainFlow" in s]
    lock_commit_ok = (
        all((s["mainFlow"]["postconditions"]["lockManifest"].get("lockSourceCommit") == prepared) for s in with_main)
        if with_main else None
    )
    s6_reasons = sorted({
        info.get("reasonCode")
        for s in scenarios for info in (s.get("embeddedBlocked") or {}).values()
        if info.get("reasonCode")
    })
    rolled_back_flags = [
        it["recover"].get("rolledBack")
        for s in scenarios for it in (s.get("interruptions") or []) if it.get("recover")
    ]
    return {
        "checkStatuses": check_statuses,
        "checkExitCodes": check_exit_codes,
        "applyStatuses": apply_statuses,
        "repeatNoUpdateStatuses": no_update_statuses,
        "blockedReasonCodes": sorted(blocked_codes),
        "blockedExitCodes": sorted(x for x in blocked_exit_codes if x is not None),
        "recoverStatuses": sorted(rec_statuses),
        "recoverExitCodes": sorted(x for x in rec_exit_codes if x is not None),
        "recoverRolledBackAllTrue": bool(rolled_back_flags) and all(rolled_back_flags),
        "lockSourceCommitEqualsPreparedCommit": lock_commit_ok,
        "s6EmbeddedBlockedReasonCodes": s6_reasons,
        "s7ContractNote": "dirty project/user files сохраняются с UPDATED; preflight BLOCKED подтверждён на harness_owned drift (CURRENT_RELEASE_DRIFT)",
        "protocolFileNote": "protocol.file — bootstrap-fixed (.harness/docs/EXECUTION_PROTOCOL.md), relocation не поддерживается validator-ом",
    }


def format_matrix_markdown(report: dict[str, Any]) -> str:
    summary = report.get("summary", {})
    lines = [
        "# Issue #403 — real v0.16.2 upgrade qualification report",
        "",
        f"- Статус отчёта: **{report.get('status')}**; полная квалификация #403 (`qualificationStatus`): **{report.get('qualificationStatus')}**.",
        f"- Сгенерировано: `{report.get('generatedAt')}`; длительность: `{summary.get('durationMs', report.get('durationMs'))}` мс.",
        f"- Baseline `{report.get('baseline', {}).get('tag')}`: `{report.get('baseline', {}).get('localCommit')}` (remoteVerified: `{report.get('baseline', {}).get('remoteVerified')}`).",
        f"- Candidate `{report.get('candidate', {}).get('tag')}`: prepared commit `{report.get('candidate', {}).get('preparedCommit')}`, mode `{report.get('candidate', {}).get('mode')}`, source commit `{report.get('candidate', {}).get('sourceCommit')}`.",
        f"- Interruptions included: `{report.get('interruptionsIncluded')}`; selected scenarios: `{len(report.get('scenarios', []))}`.",
        f"- Сценариев PASS: `{summary.get('scenariosPassed')}/{summary.get('scenariosTotal')}`; interruptions PASS: `{summary.get('interruptionsPassed')}/{summary.get('interruptionsAttempted')}`; rollback PASS: `{summary.get('rollbacksPassed')}/{summary.get('rollbacksAttempted')}`.",
        "",
        "## Сценарии",
        "",
        "| ID | Статус | Время, с | Interruptions PASS | Rollback | Причина FAIL |",
        "| --- | --- | ---: | ---: | --- | --- |",
    ]
    for s in report.get("scenarios", []):
        int_total = len(s.get("interruptions") or [])
        int_pass = sum(1 for it in s.get("interruptions") or [] if it.get("passed"))
        rb = "PASS" if (s.get("rollback") or {}).get("passed") else ("FAIL" if s.get("rollback") else "—")
        reason = "; ".join(s.get("reasons") or [])[:240].replace("|", "\\|")
        lines.append(f"| `{s['id']}` | {s['status']} | {s.get('durationMs', 0) / 1000:.1f} | {int_pass}/{int_total if int_total else '—'} | {rb} | {reason} |")

    contracts = report.get("contractsObserved") or {}
    lines += [
        "",
        "## Фактически наблюдаемые контракты",
        "",
        f"- CHECK: status `{contracts.get('checkStatuses')}`, exitCode `{contracts.get('checkExitCodes')}`, read-only snapshot доказан.",
        f"- APPLY: итоговые статусы `{contracts.get('applyStatuses')}`; повторный APPLY `{contracts.get('repeatNoUpdateStatuses')}`.",
        f"- BLOCKED reasonCode: `{contracts.get('blockedReasonCodes')}`, exitCode CLI `{contracts.get('blockedExitCodes')}` (runner проверяет JSON `status`/`reasonCode`, а не только exit code).",
        f"- Lock после обновления: `source.commit` = immutable tag OID (`{report.get('candidate', {}).get('preparedCommit')}`), совпадает с prepared commit; `release`/`source.ref`/`manifest.release` на candidate tag.",
        f"- Recover после SIGKILL: `status` `{contracts.get('recoverStatuses')}`, `rolledBack=True`, exitCode `{contracts.get('recoverExitCodes')}`; snapshot после recover == S0 (включая `.git/index` и local execution state).",
        "- s6: embedded `v0.16.2` updater блокирует изменённые retired (`BLOCKED`), внешний installer кандидата возвращает их в `handedOver` и сохраняет bytes/mode (для `RELEASE_QUALIFICATION.md` подтверждён mode `0o600`), остальные pristine retired удалены.",
        "- s7: dirty unstaged/staged/untracked/ignored user files НЕ вызывают BLOCKED — updater возвращает `UPDATED` и сохраняет их байт-в-байт и по mode (контракт `UPDATES.md`: «Никакое состояние рабочих артефактов не блокирует обновление»). Preflight `BLOCKED` доказан отдельно на `harness_owned` drift (`CURRENT_RELEASE_DRIFT`). Это расхождение с краткой формулировкой #403 «dirty worktree -> preflight BLOCKED» зафиксировано явно.",
        "- Custom `protocol.file` не переносился: валидатор проверяет его как bootstrap-fixed `.harness/docs/EXECUTION_PROTOCOL.md`. В s5 перенесены `sources.requirements`, `protocol.taskDirectory`, `protocol.reviewDirectory`, проект прошёл реальный INIT и `validate.py --mode ci` на `v0.16.2`, все custom/user/skill файлы сохранены после upgrade. Ownership локального skill: `" + str(next((s.get("localSkillOwnershipClass") for s in report.get("scenarios", []) if s["id"] == "s5-custom-paths-local-skills"), None)) + "` (не `harness_owned`).",
        "- Non-retroactivity: исторические STEP без `mutation_paths` прошли post-update проверки без пересмотра PASS; Machine API `StartOrResumeStepRun` вернул `MUTATION_PATHS_REQUIRED`, `write_plan_draft` с `mutationPaths: None` — `MUTATION_PATHS_INVALID`.",
    ]
    if report.get("reasons"):
        lines += ["", "## Причины FAIL верхнего уровня", ""] + [f"- {r}" for r in report["reasons"]]
    failed_details = [
        (s["id"], r) for s in report.get("scenarios", []) for r in s.get("reasons", [])
    ]
    if failed_details:
        lines += ["", "## Диагностика упавших проверок", ""]
        for sid, reason in failed_details:
            lines.append(f"- `{sid}`: {reason}")

    if report.get("distribution"):
        lines.append("")
        lines.append(format_distribution_markdown(report["distribution"]))
    return "\n".join(lines) + "\n"


def write_outputs(report: dict[str, Any], json_out: Path | None, markdown_out: Path | None, markdown_text: str) -> None:
    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if markdown_out is not None:
        markdown_out.parent.mkdir(parents=True, exist_ok=True)
        markdown_out.write_text(markdown_text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    t0 = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    tmp_root = Path(tempfile.mkdtemp(prefix="issue-403-qual-"))
    progress = lambda msg: print(f"[issue-403] {msg}", flush=True)

    report: dict[str, Any] = {
        "schemaVersion": 1,
        "kind": "issue-403-qualification",
        "status": "FAIL",
        "qualificationStatus": "INCOMPLETE",
        "startedAt": started_at,
        "interruptionsIncluded": not args.skip_interruptions,
        "scenariosExplicitlySelected": args.scenarios_explicit,
        "selectedScenarioIds": args.selected_scenarios,
        "reasons": [],
    }
    markdown_text = ""
    exit_code = 1
    try:
        base_info = verify_baseline_tag(args.template_repo, args.base_tag, args.baseline_commit)
        report["baseline"] = base_info
        progress(f"baseline {args.base_tag} verified at {base_info['localCommit']} (remoteVerified={base_info['remoteVerified']})")

        if args.distribution_only:
            if args.candidate_dir is not None:
                cand_dir = args.candidate_dir
                if git_out(cand_dir, "status", "--porcelain"):
                    raise QualifyError("--candidate-dir dirty")
                head = git_out(cand_dir, "rev-parse", "HEAD")
                if args.candidate_sha and head != args.candidate_sha:
                    raise QualifyError(f"--candidate-sha mismatch: {head} != {args.candidate_sha}")
                candidate_ref = head
                clone_source = cand_dir
                cand_label = f"{args.candidate_tag}-dir ({head[:12]})"
            elif args.prepare_disposable:
                cand_ctx = prepare_candidate_context(args, tmp_root)
                candidate_ref = cand_ctx["preparedCommit"]
                clone_source = cand_ctx["candidateRepoRoot"]
                cand_label = f"{args.candidate_tag} prepared ({candidate_ref[:12]})"
                report["candidate"] = {k: (str(v) if isinstance(v, Path) else v) for k, v in cand_ctx.items()}
            else:
                source = args.candidate_source or args.template_repo
                candidate_ref = args.candidate_sha or git_out(source, "rev-parse", "HEAD")
                clone_source = source
                cand_label = candidate_ref[:12]
                report["candidate"] = {"mode": "existing-ref", "ref": candidate_ref, "sourceRepo": str(source)}

            progress(f"считаю distribution {args.base_tag} -> {candidate_ref[:12]}")
            dist = compute_distribution(
                repo_with_both=clone_source, template_repo=args.template_repo,
                candidate_clone_source=clone_source, base_tag=args.base_tag,
                candidate_ref=candidate_ref, candidate_label=cand_label,
                tmp_root=tmp_root / "distribution-work",
            )
            report["distribution"] = dist
            hygiene_ok = distribution_hygiene_ok(dist)
            report["status"] = "PASS" if hygiene_ok else "FAIL"
            report["qualificationStatus"] = "DISTRIBUTION_ONLY"
            if not hygiene_ok:
                report["reasons"].append("candidate distribution hygiene checks failed")
            report["durationMs"] = int((time.monotonic() - t0) * 1000)
            report["generatedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            json_out = args.json_out or Path("/tmp/issue-403-distribution-preview.json")
            md_out = args.markdown_out or Path("/tmp/issue-403-distribution-preview.md")
            markdown_text = format_distribution_markdown(dist)
            write_outputs(report, json_out, md_out, markdown_text)
            b = dist["base"]
            c = dist["candidate"]
            progress(f"distribution {report['status']}: tracked {b['trackedTotal']}->{c['trackedTotal']}, "
                     f"owned {b['harnessOwnedTotal']}->{c['harnessOwnedTotal']}, "
                     f"skillChars {b['skillChars']}->{c['skillChars']}, retired {len(dist['retiredPaths'])}, "
                     f"deleted .md {dist['deletedDocsMdCount']}")
            progress(f"записано: {json_out} и {md_out}")
            exit_code = 0 if report["status"] == "PASS" else 1
            return exit_code

        cand_ctx = prepare_candidate_context(args, tmp_root)
        report["candidate"] = {k: (str(v) if isinstance(v, Path) else v) for k, v in cand_ctx.items()}
        progress(f"candidate подготовлен: mode={cand_ctx['mode']} commit={cand_ctx['preparedCommit']} (source {cand_ctx['sourceCommit'][:12]})")

        dist = compute_distribution(
            repo_with_both=cand_ctx["candidateRepoRoot"], template_repo=args.template_repo,
            candidate_clone_source=cand_ctx["candidateRepoRoot"], base_tag=args.base_tag,
            candidate_ref=cand_ctx["preparedCommit"],
            candidate_label=f"{args.candidate_tag} ({cand_ctx['preparedCommit'][:12]})",
            tmp_root=tmp_root / "distribution-work",
        )
        report["distribution"] = dist
        retired = dist["retiredPaths"]
        if len(retired) != 26 or any(rel not in retired for rel in S6_MODIFIED_RELS):
            raise QualifyError(f"expected 26 retired harness_owned paths incl. s6 files, got {len(retired)}: {retired}")
        progress(f"distribution готов: retired managed={len(retired)}; стартую последовательный прогон сценариев")

        scenarios: list[dict[str, Any]] = []
        for sid in args.selected_scenarios:
            progress(f"{sid}: START")
            sres = run_one_scenario(sid, args, cand_ctx, retired, tmp_root, progress)
            scenarios.append(sres)
            line = f"{sid}: {sres['status']} ({sres['durationMs'] / 1000:.1f}s)"
            if sres["status"] != "PASS":
                line += " — " + "; ".join(sres["reasons"][:2])
            progress(line)

        report["scenarios"] = scenarios
        dist_hygiene_pass = distribution_hygiene_ok(dist)
        all_pass = bool(scenarios) and all(s["status"] == "PASS" for s in scenarios) and dist_hygiene_pass
        report["status"] = "PASS" if all_pass else "FAIL"
        is_full = (
            all_pass and not args.scenarios_explicit and len(scenarios) == len(SCENARIO_IDS)
            and not args.skip_interruptions and report["interruptionsIncluded"]
        )
        report["qualificationStatus"] = "PASS" if is_full else ("FAIL" if not all_pass else "INCOMPLETE")
        summary = {
            "scenariosTotal": len(scenarios),
            "scenariosPassed": sum(1 for s in scenarios if s["status"] == "PASS"),
            "scenariosFailed": sum(1 for s in scenarios if s["status"] != "PASS"),
            "interruptionsAttempted": sum(len(s.get("interruptions") or []) for s in scenarios),
            "interruptionsPassed": sum(1 for s in scenarios for it in (s.get("interruptions") or []) if it.get("passed")),
            "rollbacksAttempted": sum(1 for s in scenarios if s.get("rollback")),
            "rollbacksPassed": sum(1 for s in scenarios if (s.get("rollback") or {}).get("passed")),
            "durationMs": int((time.monotonic() - t0) * 1000),
        }
        report["summary"] = summary
        report["contractsObserved"] = summarize_contracts(report)
        if not all_pass:
            if not dist_hygiene_pass:
                report["reasons"].append("candidate distribution hygiene checks failed")
            for s in scenarios:
                for r in s.get("reasons", []):
                    report["reasons"].append(f"{s['id']}: {r}")
        report["durationMs"] = summary["durationMs"]
        report["generatedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        markdown_text = format_matrix_markdown(report)
        write_outputs(report, args.json_out, args.markdown_out, markdown_text)
        progress(
            f"ИТОГ {report['status']} / qualification403={report['qualificationStatus']}: "
            f"сценарии {summary['scenariosPassed']}/{summary['scenariosTotal']}, "
            f"interruptions {summary['interruptionsPassed']}/{summary['interruptionsAttempted']}, "
            f"rollback {summary['rollbacksPassed']}/{summary['rollbacksAttempted']}, "
            f"время {summary['durationMs'] / 1000:.1f}s"
        )
        if report["status"] != "PASS":
            for reason in report["reasons"][:20]:
                progress(f"FAIL reason: {reason}")
        if args.json_out:
            progress(f"JSON: {args.json_out}")
        if args.markdown_out:
            progress(f"Markdown: {args.markdown_out}")
        exit_code = 0 if report["status"] == "PASS" else 1
        return exit_code
    except Exception as exc:
        report["status"] = "FAIL"
        report["qualificationStatus"] = "FAIL"
        report["reasons"].append(f"runner error: {exc}")
        report["diagnosticTail"] = tail_text(getattr(exc, "tail", str(exc)), 1500)
        report["durationMs"] = int((time.monotonic() - t0) * 1000)
        report["generatedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        markdown_text = format_matrix_markdown(report) if not args.distribution_only else (
            format_distribution_markdown(report["distribution"]) if report.get("distribution") else report["diagnosticTail"]
        )
        try:
            write_outputs(report, args.json_out, args.markdown_out, markdown_text)
        except OSError as out_exc:
            progress(f"не удалось записать отчёт: {out_exc}")
        progress(f"ИТОГ FAIL (runner error): {exc}")
        progress(f"диагностика: {report['diagnosticTail'][-800:]}")
        return 1
    finally:
        if args.keep_tmp:
            progress(f"--keep-tmp: временная директория сохранена: {tmp_root}")
        else:
            shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
