"""Stav CI (GitHub Actions) pushnutých commitů pro strážce skillů."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

from guard_git import git_output, run_tool

# Stav běhů CI, který se počítá za úspěch (gh run list, pole conclusion).
CI_OK = frozenset({"success", "skipped", "neutral"})
# Běh čeká na schválení správcem cizího repozitáře (první příspěvek z forku).
# Agent ho neschválí a oprava ani nový push na tom nic nezmění, proto
# konec práce neblokuje; agent to ohlásí uživateli (skill cekani-na-ci).
CI_AWAITING_APPROVAL = frozenset({"action_required"})
CI_FIELDS = "databaseId,workflowName,status,conclusion"
# Adresář workflow GitHub Actions v repozitáři.
WORKFLOWS_DIR = ".github/workflows"


def ci_status(top: Path, push: dict[str, Any], settle_seconds: int) -> str:
    """Stav CI pushnutého commitu: prázdný řetězec, když je hotovo, jinak popis."""
    sha = str(push["sha"])
    if has_workflows(top, sha) is False:
        return ""
    runs, error = fetch_ci_runs(top, sha)
    if error:
        return f"stav CI commitu {sha[:7]} nejde zjistit: {error}"
    if not runs and time.time() - float(push["time"]) < settle_seconds:
        return f"CI commitu {sha[:7]} se ještě nespustilo; počkej a zkontroluj gh run list"
    return describe_runs(sha, runs)


def has_workflows(top: Path, sha: str) -> bool | None:
    """Má commit workflow GitHub Actions? None, když to git nezjistí.

    Bez workflow se CI spustit nemůže, takže se na něj nečeká.
    """
    listing = git_output(top, "ls-tree", "--name-only", sha, f"{WORKFLOWS_DIR}/")
    if listing is None:
        return None
    return any(name.endswith((".yml", ".yaml")) for name in listing.splitlines())


def fetch_ci_runs(top: Path, sha: str) -> tuple[list[dict[str, Any]], str]:
    """Běhy CI commitu z `gh run list`, nebo popis chyby."""
    try:
        result = run_tool(
            ["gh", "run", "list", "--commit", sha, "--json", CI_FIELDS, "--limit", "50"], top
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], str(exc)
    if result.returncode != 0:
        return [], result.stderr.strip()[:200]
    try:
        runs = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return [], "gh vrátil neplatný výstup"
    return [r for r in runs if isinstance(r, dict)], ""


def describe_runs(sha: str, runs: list[dict[str, Any]]) -> str:
    """Popis běžících nebo neúspěšných běhů; prázdný, když vše skončilo úspěchem."""
    running = [r for r in runs if r.get("status") != "completed"]
    if running:
        names = ", ".join(f"{r.get('workflowName')} ({r.get('databaseId')})" for r in running)
        return f"CI commitu {sha[:7]} běží: {names}; počkej: gh run watch <id> --exit-status"
    failed = [r for r in runs if r.get("conclusion") not in CI_OK | CI_AWAITING_APPROVAL]
    if failed:
        names = ", ".join(
            f"{r.get('workflowName')} ({r.get('databaseId')}: {r.get('conclusion')})"
            for r in failed
        )
        return f"CI commitu {sha[:7]} selhalo: {names}; oprav a pushni znovu"
    return ""
