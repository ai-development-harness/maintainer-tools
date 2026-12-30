#!/usr/bin/env python3
"""Integration: tagged v0.11.4 updater и real v0.16.2 retirement, offline.

Запуск: HARNESS_TEMPLATE_REPO=/absolute/template python3 reproduce.py.
Проверяемый template checkout должен содержать candidate commit и immutable tags.

Первый сценарий проверяет старый runtime/local state; вторая матрица создаёт
baseline непосредственно из tag v0.16.2 и проверяет distribution cleanup,
customization, custom paths, interruption/recovery, idempotency и rollback.
Исторические immutable tags и production project files не изменяются.

Оба сценария требуют соответствующие immutable Git tags. В release-canary их
нет, поэтому там тест пропускается: initialized canary проверяет отдельный
release gate. GitHub/network не используются; mutations выполняются только в
disposable Git repositories.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time


ROOT = Path(os.environ["HARNESS_TEMPLATE_REPO"]).resolve()
BASELINE = "v0.11.4"
SYNTHETIC_TARGET = "v99.0.0"
REAL_BASELINE = "v0.16.2"
REAL_TARGET = "v98.0.0"


def run(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        list(args), cwd=root, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
        timeout=120,
    )
    if check and proc.returncode:
        raise AssertionError(
            f"{' '.join(args)} ({proc.returncode})\n"
            f"stdout: {proc.stdout[-1800:]}\nstderr: {proc.stderr[-1800:]}"
        )
    return proc


def git(root: Path, *args: str) -> str:
    return run(root, "git", *args).stdout.strip()


def write(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8", newline="\n")


def candidate_from_current_checkout(
    source: Path, *, baseline: str = BASELINE, target: str = SYNTHETIC_TARGET,
) -> None:
    git(ROOT, "init", "--quiet", "--initial-branch=main", str(source))
    git(source, "config", "user.email", "upgrade-self-test@example.invalid")
    git(source, "config", "user.name", "Upgrade Self Test")
    # Fetch exact current HEAD and historical immutable tags through local Git.
    git(source, "fetch", "--quiet", "--tags", str(ROOT), "HEAD")
    git(source, "checkout", "--quiet", "-B", "main", "FETCH_HEAD")
    assert git(source, "rev-parse", "--verify", f"{baseline}^{{commit}}")

    lock_path = source / ".harness/harness.lock.json"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["release"] = target.removeprefix("v")
    lock["source"]["ref"] = target
    # A candidate source SHA is created locally only; release identity remains
    # consistent with the synthetic target tag, not a published GitHub tag.
    lock["source"].pop("commit", None)
    write(lock_path, json.dumps(lock, indent=2) + "\n")

    manifest_path = source / ".harness/manifest.yaml"
    manifest = manifest_path.read_text(encoding="utf-8")
    manifest, count = re.subn(
        r'(?m)^(  release:)\s*"[^"]+"',
        rf'\g<1> "{target[1:]}"',
        manifest, count=1,
    )
    assert count == 1, "candidate manifest release cannot be updated"
    write(manifest_path, manifest)

    graph_path = source / ".harness/harness-update-graph.json"
    graph = json.loads(graph_path.read_text(encoding="utf-8"))
    def semver(value: str) -> tuple[int, int, int]:
        return tuple(int(part) for part in value.removeprefix("v").split("."))
    # Use the exact previous stable as the sole final hop even if this test is
    # executed after subsequent real releases have been published.
    graph["transitions"] = [
        edge for edge in graph["transitions"]
        if semver(edge["from"]) < semver(baseline)
    ]
    if graph.get("strategy") == "direct":
        for edge in graph["transitions"]:
            edge["to"] = target
    graph["transitions"].append({
        "from": baseline, "to": target,
        "kind": "standard", "reloadRequired": True,
    })
    graph["latest"] = target
    write(graph_path, json.dumps(graph, indent=2) + "\n")

    git(source, "add", ".harness/harness.lock.json",
        ".harness/manifest.yaml", ".harness/harness-update-graph.json")
    git(source, "commit", "--quiet", "-m", "synthetic release candidate")
    git(source, "tag", target)


def real_v0162_retirement_matrix() -> None:
    """Семь upgrade сценариев от настоящего tag v0.16.2 (#396)."""
    tag = run(ROOT, "git", "rev-parse", "--verify", "--quiet",
              f"refs/tags/{REAL_BASELINE}^{{commit}}", check=False)
    if tag.returncode:
        print(f"real retirement matrix: SKIP ({REAL_BASELINE} tag not available)")
        return
    with tempfile.TemporaryDirectory(prefix="harness-v0162-retirement-") as td:
        temp = Path(td)
        source = temp / "candidate-source"
        candidate_from_current_checkout(
            source, baseline=REAL_BASELINE, target=REAL_TARGET,
        )
        reference = temp / "reference"
        git(temp, "clone", "--quiet", "--no-local", str(source), str(reference))
        git(reference, "checkout", "--quiet", REAL_BASELINE)
        retired = [
            ".harness/docs/ISSUE_382_VERIFICATION.md",
            ".harness/docs/ISSUE_385_VERIFICATION.md",
            ".harness/docs/ISSUE_387_VERIFICATION.md",
            ".harness/docs/RELEASE_QUALIFICATION.md",
            ".harness/docs/INITIALIZED_UPGRADE_QUALIFICATION.md",
            ".harness/docs/HARDENING_TEST_BUDGET.md",
        ]
        retired += [
            path.relative_to(reference).as_posix()
            for path in (reference / ".harness/docs/evidence").rglob("*")
            if path.is_file()
        ]

        def project(name: str) -> Path:
            root = temp / name
            git(temp, "clone", "--quiet", "--no-local", str(source), str(root))
            git(root, "checkout", "--quiet", "-B", "main", REAL_BASELINE)
            git(root, "config", "user.email", "retirement@example.invalid")
            git(root, "config", "user.name", "Real Retirement Fixture")
            if os.name == "posix":
                # Git BASE — 100644; исключаем влияние host umask на pristine fixture.
                for rel in retired:
                    (root / rel).chmod(0o644)
            return root

        def update_command(root: Path, *, external: bool, action: str = "apply") -> tuple[str, ...]:
            executable = (source if external else root) / ".harness/tools/harness-update.py"
            args = [sys.executable, str(executable), action]
            if external:
                args += ["--root", str(root)]
            args += ["--to", REAL_TARGET, "--source-url", str(source), "--json"]
            return tuple(args)

        def settle(root: Path, *, external: bool = True) -> dict:
            for _attempt in range(6):
                result = json.loads(run(root, *update_command(root, external=external)).stdout)
                if result.get("status") != "UPDATER_RELOAD_REQUIRED":
                    assert result.get("status") in {"UPDATED", "NO_UPDATE"}, result
                    return result
            raise AssertionError("real update did not settle")

        def assert_retired_absent(root: Path, *, keep: set[str] | None = None) -> None:
            keep = keep or set()
            assert all((root / rel).exists() == (rel in keep) for rel in retired)

        def snapshot(root: Path) -> dict[str, bytes]:
            return {
                path.relative_to(root).as_posix(): path.read_bytes()
                for path in root.rglob("*")
                if path.is_file() and ".git" not in path.relative_to(root).parts
                and "__pycache__" not in path.parts
            }

        # 1. Чистый pre-INIT template обновляется прежним embedded engine.
        clean = project("clean")
        settle(clean, external=False)
        assert_retired_absent(clean)
        # 6. Повторный APPLY не создаёт вторую mutation.
        assert settle(clean, external=False)["status"] == "NO_UPDATE"

        # 2. Initialized history остаётся byte-identical.
        history = project("history")
        manifest = history / ".harness/manifest.yaml"
        write(manifest, manifest.read_text(encoding="utf-8")
              .replace("  initialized: false", "  initialized: true", 1)
              .replace("  name: null", "  name: retirement-history", 1))
        historical = {
            "docs/requirements/REQ-901-history.md": "---\nid: REQ-901\n---\n# Historical requirement\n",
            "planning/tasks/STEP-901.md": "---\nid: STEP-901\nstatus: completed\n---\n# Historical STEP\n",
            "planning/reviews/STEP-901/REVIEW-historical.md": "---\nverdict: PASS\n---\nHistorical review.\n",
        }
        for rel, content in historical.items():
            write(history / rel, content)
        git(history, "add", ".harness/manifest.yaml", *historical)
        git(history, "commit", "--quiet", "-m", "initialized history")
        settle(history)
        assert_retired_absent(history)
        assert all((history / rel).read_text(encoding="utf-8") == content for rel, content in historical.items())

        # 3. Custom sources/protocol paths не входят в cleanup.
        custom = project("custom-paths")
        manifest = custom / ".harness/manifest.yaml"
        write(manifest, manifest.read_text(encoding="utf-8")
              .replace("requirements: docs/requirements", "requirements: custom/requirements", 1)
              .replace("taskDirectory: planning/tasks", "taskDirectory: custom/tasks", 1))
        owned = {
            "custom/requirements/REQ-902-custom.md": "custom requirement\n",
            "custom/tasks/STEP-902.md": "custom task\n",
        }
        for rel, content in owned.items():
            write(custom / rel, content)
        git(custom, "add", ".harness/manifest.yaml", "custom")
        git(custom, "commit", "--quiet", "-m", "custom project paths")
        settle(custom)
        assert_retired_absent(custom)
        assert all((custom / rel).read_text(encoding="utf-8") == content for rel, content in owned.items())

        # 4. Старый engine fail-closed; official target installer сохраняет customization.
        modified = project("modified")
        rel = ".harness/docs/ISSUE_382_VERIFICATION.md"
        path = modified / rel
        write(path, path.read_text(encoding="utf-8") + "\nUser-maintainer note.\n")
        git(modified, "add", rel)
        git(modified, "commit", "--quiet", "-m", "customize retired managed doc")
        customized = path.read_bytes()
        blocked = run(modified, *update_command(modified, external=False), check=False)
        assert blocked.returncode != 0 and json.loads(blocked.stdout)["status"] == "BLOCKED", blocked.stdout
        assert path.read_bytes() == customized
        checked = json.loads(run(modified, *update_command(modified, external=True, action="check")).stdout)
        assert rel in checked["hops"][0]["handedOver"], checked
        settle(modified)
        assert path.read_bytes() == customized
        assert_retired_absent(modified, keep={rel})

        # 5. Kill после ownership cleanup оставляет journal; recovery восстанавливает BASE.
        if os.name == "posix":
            interrupted = project("interrupted")
            before = snapshot(interrupted)
            code = (
                "import sys,time\n"
                f"sys.path.insert(0, {str(source / '.harness/tools')!r})\n"
                "from pathlib import Path\nimport harness_update\n"
                f"root=Path({str(interrupted)!r})\n"
                "def pause(root, *, phase):\n"
                "    (root / 'validator-started').write_text('1')\n"
                "    time.sleep(60)\n"
                "harness_update._run_validator=pause\n"
                f"harness_update.apply_update(root, target={REAL_TARGET!r}, source_url={str(source)!r})\n"
            )
            proc = subprocess.Popen([sys.executable, "-c", code], cwd=interrupted,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
            deadline = time.time() + 30
            while not (interrupted / "validator-started").exists():
                if proc.poll() is not None or time.time() > deadline:
                    proc.kill()
                    raise AssertionError("real interruption fixture did not reach post-cleanup phase")
                time.sleep(0.05)
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            (interrupted / "validator-started").unlink()
            assert (interrupted / ".harness/local/update-journal/journal.json").is_file()
            recovered = json.loads(run(interrupted, sys.executable,
                                       ".harness/tools/harness-update.py", "recover", "--json").stdout)
            assert recovered["status"] == "RECOVERED" and recovered["rolledBack"] is True, recovered
            assert snapshot(interrupted) == before
            settle(interrupted)
            assert_retired_absent(interrupted)

        # 7. Post-cleanup failure откатывает удалённые managed bytes byte-for-byte.
        rollback = project("rollback")
        before = snapshot(rollback)
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(source / '.harness/tools')!r})\n"
            "from pathlib import Path\nimport harness_update\n"
            "def fail(root, *, phase):\n    raise RuntimeError('injected post-cleanup failure')\n"
            "harness_update._run_validator=fail\n"
            f"harness_update.apply_update(Path({str(rollback)!r}), target={REAL_TARGET!r}, source_url={str(source)!r})\n"
        )
        failed = run(rollback, sys.executable, "-c", code, check=False)
        assert failed.returncode != 0
        assert snapshot(rollback) == before

    print("REAL V0.16.2 RETIREMENT MATRIX: PASS (7 scenarios)")


def main() -> int:
    tag = run(ROOT, "git", "rev-parse", "--verify", "--quiet",
              f"refs/tags/{BASELINE}^{{commit}}", check=False)
    if tag.returncode:
        print(f"step-next upgrade integration: SKIP ({BASELINE} tag not available)")
        return 0

    with tempfile.TemporaryDirectory(prefix="harness-previous-stable-upgrade-") as td:
        temp = Path(td)
        source = temp / "candidate-source"
        candidate_from_current_checkout(source)

        project = temp / "project-v0.11.4"
        git(temp, "clone", "--quiet", "--no-local", str(source), str(project))
        git(project, "checkout", "--quiet", "-B", "main", BASELINE)
        git(project, "config", "user.email", "upgrade-project@example.invalid")
        git(project, "config", "user.name", "Upgrade Project")

        # Product-owned tracked files must survive unchanged across updater.
        user_file = project / "docs/synthetic-owned-note.md"
        write(user_file, "# Project-owned\n\nNever replace on Harness upgrade.\n")
        git(project, "add", "docs/synthetic-owned-note.md")
        git(project, "commit", "--quiet", "-m", "project-owned fixture")
        original_user_bytes = user_file.read_bytes()
        templates = {p.relative_to(project).as_posix(): p.read_bytes()
                     for folder in (project / "docs", project / "planning")
                     for p in folder.rglob("TEMPLATE.md")}

        # A real v0.11.4 runtime creates a schema-v2 durable interrupted
        # command. It must survive updater/reload exactly, including identity.
        old_runtime = (
            "import sys; from pathlib import Path; "
            "sys.path.insert(0, str(Path('.harness/tools').resolve())); "
            "from execution_status import start_execution; "
            "start_execution(Path('.'), 'HARNESS CONFIG')"
        )
        run(project, sys.executable, "-c", old_runtime)
        state_file = project / ".harness/local/execution/execution-status.json"
        original_state = state_file.read_bytes()
        identity = json.loads(original_state)["executions"][0]["executionId"]

        update_cmd = (
            sys.executable, ".harness/tools/harness-update.py",
            "apply", "--to", SYNTHETIC_TARGET,
            "--source-url", str(source), "--json",
        )
        statuses: list[str] = []
        for attempt in range(6):
            result = json.loads(run(project, *update_cmd).stdout)
            status = result.get("status")
            statuses.append(str(status))
            if status == "UPDATER_RELOAD_REQUIRED":
                continue
            assert status in {"UPDATED", "NO_UPDATE"}, result
            break
        else:
            raise AssertionError(f"updater did not settle: {statuses}")
        assert "UPDATER_RELOAD_REQUIRED" in statuses, statuses
        assert json.loads(
            (project / ".harness/harness.lock.json").read_text(encoding="utf-8")
        )["source"]["ref"] == SYNTHETIC_TARGET
        assert user_file.read_bytes() == original_user_bytes
        assert state_file.read_bytes() == original_state, "updater rewrote old local state"
        assert not (project / ".harness/local/update-journal/journal.json").exists()

        # Repeat APPLY must be a true NO_UPDATE, not a silent second mutation.
        repeat = json.loads(run(project, *update_cmd).stdout)
        assert repeat["status"] == "NO_UPDATE", repeat
        assert repeat.get("repositoryMutated") is False, repeat
        assert user_file.read_bytes() == original_user_bytes
        assert state_file.read_bytes() == original_state

        run(project, sys.executable, ".harness/tools/validate.py", "--mode", "update")
        # Project template/schema reconciliation belongs to later user work.
        assert all((project / rel).read_bytes() == data for rel, data in templates.items())
        # New runtime must resume the v0.11.4 record under the same identity.
        command = run(
            project, sys.executable, ".harness/tools/harness-dispatch.py",
            "start", "--command", "HARNESS RESUME",
        )
        payload = json.loads(command.stdout)
        assert payload.get("executionId") == identity, payload
        assert user_file.read_bytes() == original_user_bytes
    real_v0162_retirement_matrix()
    print("STEP NEXT PREVIOUS-STABLE UPGRADE INTEGRATION: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
