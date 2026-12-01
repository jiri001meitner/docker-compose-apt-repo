#!/usr/bin/env python3
"""Strážce skillů: vynutí načtení skillu před akcí a ověření před koncem práce.

Pravidla nejsou v tomto souboru. Každý `skills/<nazev>/SKILL.md` je má
ve frontmatteru v bloku `metadata.guard` (popis v `scripts/agent_guard/README.md`).
Jádro je nezávislé na agentovi. Formát hooků jednotlivých agentů (Claude Code,
Codex, Antigravity, Copilot CLI) překládají adaptéry v `guard_agents.py`.

Stav (načtené skilly, upravené soubory, proběhlá ověření) se vede pro každou
session zvlášť v `${XDG_STATE_HOME:-~/.local/state}/agent-guard/`.

Při vnitřní chybě strážce akci nezablokuje, ale ohlásí chybu uživateli.
Pokud by chyba zablokovala všechny akce, agent by nemohl pracovat ani chybu
opravit. Testy jsou v `tests/` a spouští je `.githooks/pre-commit`.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from guard_agents import ADAPTERS, Adapter, Decision, Event, Parsed
from guard_git import (
    GIT_PUSH,
    changed_files,
    ci_status,
    effective_dirs,
    file_text,
    git_output,
    has_github_remote,
    has_workflows,
    outgoing_targets,
    outgoing_texts,
    publishes,
    rel_to_root,
    snapshot,
    to_abs,
)

STATE_TTL_DAYS = 14
STOP_BLOCK_LIMIT = 3
MAIN_AGENT = "main"
READ_VERBS = re.compile(r"\b(cat|sed|head|tail|less|bat|more)\b")
SKILL_PATH = re.compile(r"(?:^|[\s/'\"=])skills/([^/\s'\"]+)/SKILL\.md")
SKILL_DIR = re.compile(r"^skills/([^/]+)/")
# Pole frontmatteru podle specifikace Agent Skills (https://agentskills.io/specification).
FRONTMATTER_FIELDS = {
    "name",
    "description",
    "license",
    "compatibility",
    "metadata",
    "allowed-tools",
}


@dataclass(frozen=True)
class PathRule:
    """Glob cesty (relativní ke kořeni projektu, nebo absolutní či `~/`)
    s volitelným regexem, který musí soubor obsahovat."""

    glob: str
    contains: re.Pattern[str] | None = None


@dataclass(frozen=True)
class VerifyRule:
    """Po úpravě souboru z `paths` musí úspěšně proběhnout příkaz
    odpovídající `commands`, nebo se musí přečíst soubor z `reads`."""

    rule_id: str
    paths: tuple[PathRule, ...]
    commands: tuple[re.Pattern[str], ...]
    reads: tuple[str, ...]
    message: str


@dataclass(frozen=True)
class ForeignRules:
    """Pravidla pro akce, které jdou do cizích (upstream) repozitářů."""

    own_owners: frozenset[str]
    forbid: tuple[re.Pattern[str], ...]
    confirm: bool


@dataclass(frozen=True)
class IsolateRule:
    """Příkaz odpovídající `commands` smí běžet jen přes obal `wrapper`
    (např. s limitem paměti a disku)."""

    commands: tuple[re.Pattern[str], ...]
    wrapper: re.Pattern[str]
    message: str


@dataclass(frozen=True)
class CiRule:
    """Po `git push` nejde práci ukončit, dokud CI pushnutého commitu
    neskončí úspěchem. Bez běhů CI po `settle_seconds` repozitář CI nemá."""

    settle_seconds: int
    message: str


@dataclass(frozen=True)
class GuardRules:
    """Pravidla z bloku `metadata.guard` jednoho skillu."""

    paths: tuple[PathRule, ...] = ()
    commands: tuple[re.Pattern[str], ...] = ()
    verify: tuple[VerifyRule, ...] = ()
    foreign: ForeignRules | None = None
    isolate: IsolateRule | None = None
    requires: tuple[str, ...] = ()
    ci: CiRule | None = None


@dataclass(frozen=True)
class Skill:
    """Skill a jeho spouštěče z frontmatteru."""

    name: str
    description: str
    rules: GuardRules = GuardRules()

    @property
    def paths(self) -> tuple[PathRule, ...]:
        """Globy souborů, jejichž úprava vyžaduje skill."""
        return self.rules.paths

    @property
    def commands(self) -> tuple[re.Pattern[str], ...]:
        """Regexy příkazů, které vyžadují skill."""
        return self.rules.commands

    @property
    def verify(self) -> tuple[VerifyRule, ...]:
        """Ověření předepsaná po úpravě souborů."""
        return self.rules.verify

    @property
    def foreign(self) -> ForeignRules | None:
        """Pravidla pro cizí repozitáře."""
        return self.rules.foreign

    @property
    def isolate(self) -> IsolateRule | None:
        """Příkazy, které smí běžet jen přes obal."""
        return self.rules.isolate

    @property
    def requires(self) -> tuple[str, ...]:
        """Soubory, které je nutné přečíst spolu se skillem."""
        return self.rules.requires

    @property
    def ci(self) -> CiRule | None:
        """Čekání na CI po pushi."""
        return self.rules.ci

    @property
    def rel_path(self) -> str:
        """Cesta k SKILL.md relativně ke kořeni projektu."""
        return f"skills/{self.name}/SKILL.md"


class GuardConfigError(ValueError):
    """Chybný blok `guard:` ve frontmatteru skillu."""


def _paths(raw: Any, where: str) -> tuple[PathRule, ...]:
    rules: list[PathRule] = []
    for item in raw or []:
        if isinstance(item, str):
            rules.append(PathRule(item))
        elif isinstance(item, dict) and isinstance(item.get("glob"), str):
            contains = item.get("contains")
            rules.append(PathRule(item["glob"], re.compile(contains) if contains else None))
        else:
            raise GuardConfigError(f"{where}: neplatná položka paths: {item!r}")
    return tuple(rules)


def _regexes(raw: Any, flags: int = 0) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(str(item), flags) for item in raw or [])


def parse_frontmatter(text: str, where: str) -> dict[str, Any]:
    """Vrátí `name`, `description` a `guard` z frontmatteru SKILL.md.

    Frontmatter musí být platný YAML jen s poli specifikace Agent Skills,
    jinak ho nativní načítání skillů (Claude Code, Codex, Gemini) nebo
    validátor `skills-ref` může odmítnout. Blok strážce je proto
    v `metadata.guard`; `guard` na nejvyšší úrovni je chyba.
    """
    if not text.startswith("---\n"):
        raise GuardConfigError(f"{where}: chybí frontmatter")
    end = text.find("\n---", 4)
    if end < 0:
        raise GuardConfigError(f"{where}: neukončený frontmatter")
    try:
        parsed = yaml.safe_load(text[4:end])
    except yaml.YAMLError as exc:
        raise GuardConfigError(f"{where}: frontmatter není platný YAML: {exc}") from exc
    if not isinstance(parsed, dict):
        raise GuardConfigError(f"{where}: frontmatter není mapa")
    unknown = set(parsed) - FRONTMATTER_FIELDS
    if unknown:
        raise GuardConfigError(
            f"{where}: pole mimo specifikaci Agent Skills: {sorted(unknown)}"
            + (" (blok guard patří pod metadata)" if "guard" in unknown else "")
        )
    metadata = parsed.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise GuardConfigError(f"{where}: metadata nejsou mapa")
    data: dict[str, Any] = {k: v for k, v in parsed.items() if k != "metadata"}
    if "guard" in metadata:
        data["guard"] = metadata["guard"]
    return data


def skill_from_frontmatter(name: str, data: dict[str, Any], where: str) -> Skill:
    """Sestaví Skill z frontmatteru; blok `guard` je povinný (i prázdný)."""
    if "guard" not in data:
        raise GuardConfigError(f"{where}: chybí blok metadata.guard (spouštěče skillu)")
    guard = data["guard"] or {}
    if not isinstance(guard, dict):
        raise GuardConfigError(f"{where}: guard není mapa")
    unknown = set(guard) - {
        "paths",
        "commands",
        "verify",
        "foreign_repos",
        "isolate",
        "requires",
        "ci_after_push",
    }
    if unknown:
        raise GuardConfigError(f"{where}: neznámé klíče guard: {sorted(unknown)}")
    verify = []
    for index, item in enumerate(guard.get("verify") or []):
        if not item.get("commands") and not item.get("reads"):
            raise GuardConfigError(f"{where}: verify[{index}] bez commands i reads")
        verify.append(
            VerifyRule(
                rule_id=f"{name}#{index}",
                paths=_paths(item.get("paths"), where),
                commands=_regexes(item.get("commands")),
                reads=tuple(str(r) for r in item.get("reads") or []),
                message=str(item.get("message", "")),
            )
        )
    foreign = None
    raw_foreign = guard.get("foreign_repos")
    if raw_foreign:
        foreign = ForeignRules(
            own_owners=frozenset(str(o).lower() for o in raw_foreign.get("own_owners") or []),
            forbid=_regexes(raw_foreign.get("forbid"), re.IGNORECASE),
            confirm=bool(raw_foreign.get("confirm", True)),
        )
    isolate = None
    raw_isolate = guard.get("isolate")
    if raw_isolate:
        if not raw_isolate.get("commands") or not raw_isolate.get("wrapper"):
            raise GuardConfigError(f"{where}: isolate potřebuje commands i wrapper")
        isolate = IsolateRule(
            commands=_regexes(raw_isolate["commands"]),
            wrapper=re.compile(str(raw_isolate["wrapper"])),
            message=str(raw_isolate.get("message", "")),
        )
    ci = None
    raw_ci = guard.get("ci_after_push")
    if raw_ci:
        if not isinstance(raw_ci, dict) or not isinstance(raw_ci.get("settle_seconds"), int):
            raise GuardConfigError(f"{where}: ci_after_push potřebuje settle_seconds (číslo)")
        ci = CiRule(settle_seconds=raw_ci["settle_seconds"], message=str(raw_ci.get("message", "")))
    return Skill(
        name=name,
        description=str(data.get("description", "")),
        rules=GuardRules(
            paths=_paths(guard.get("paths"), where),
            commands=_regexes(guard.get("commands")),
            verify=tuple(verify),
            foreign=foreign,
            isolate=isolate,
            requires=tuple(str(r) for r in guard.get("requires") or []),
            ci=ci,
        ),
    )


def load_skills(root: Path) -> list[Skill]:
    """Načte spouštěče všech skillů projektu."""
    skills = []
    for skill_md in sorted(root.glob("skills/*/SKILL.md")):
        where = str(skill_md.relative_to(root))
        data = parse_frontmatter(skill_md.read_text(encoding="utf-8"), where)
        name = skill_md.parent.name
        if data.get("name") != name:
            raise GuardConfigError(f"{where}: name se neshoduje s adresářem")
        skill = skill_from_frontmatter(name, data, where)
        for raw in skill.requires:
            if not Path(required_path(raw, root)).is_file():
                raise GuardConfigError(f"{where}: requires {raw} neexistuje")
        skills.append(skill)
    return skills


# --- cesty -----------------------------------------------------------------


def required_path(raw: str, root: Path) -> str:
    """Skutečná cesta souboru z `requires` (relativně ke kořeni, `~/` nebo absolutní)."""
    expanded = os.path.expanduser(raw)
    base = Path(expanded) if os.path.isabs(expanded) else root / expanded
    return os.path.realpath(base)


def real_rel(path: Path, root: Path) -> str | None:
    """Cesta po rozbalení symlinků relativně ke skutečnému kořeni projektu.

    Skilly jsou dostupné i přes symlinky `.claude/skills` a `.agents/skills`,
    takže stejný soubor má víc cest; porovnává se až skutečná cesta.
    """
    return rel_to_root(Path(os.path.realpath(path)), Path(os.path.realpath(root)))


def skill_md_name(path: Path, root: Path) -> str | None:
    """Název skillu, pokud cesta (i přes symlink) vede na jeho SKILL.md."""
    rel = real_rel(path, root) or ""
    match = SKILL_DIR.match(rel)
    if match and rel == f"skills/{match.group(1)}/SKILL.md":
        return match.group(1)
    return None


def glob_matches(rule: PathRule, path: Path, root: Path) -> bool:
    """Shoda absolutní cesty s globem pravidla."""
    if rule.glob.startswith(("/", "~")):
        pattern = os.path.expanduser(rule.glob)
        return PurePosixPath(path.as_posix()).full_match(pattern)
    rel = rel_to_root(path, root)
    return rel is not None and PurePosixPath(rel).full_match(rule.glob)


def path_rule_matches(rule: PathRule, path: Path, root: Path, extra_text: str = "") -> bool:
    """Shoda cesty a případně obsahu (současný obsah + nový text úpravy)."""
    if not glob_matches(rule, path, root):
        return False
    if rule.contains is None:
        return True
    return bool(rule.contains.search(file_text(path)) or rule.contains.search(extra_text))


# --- stav ------------------------------------------------------------------


def state_dir() -> Path:
    """Adresář se stavem sessions."""
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(base) / "agent-guard"


def empty_state() -> dict[str, Any]:
    """Výchozí stav session."""
    return {
        "seq": 0,
        "reads": {},
        "read_log": [],
        "edits": {},
        "verify_runs": {},
        "snapshots": {},
        "stop_blocks": 0,
        "pushes": {},
    }


@contextlib.contextmanager
def session_state(session_id: str) -> Iterator[dict[str, Any]]:
    """Načte stav session pod zámkem a po skončení ho uloží."""
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")
    path = directory / f"{safe}.json"
    with open(directory / f"{safe}.lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = empty_state()
        if path.exists():
            with contextlib.suppress(json.JSONDecodeError, OSError):
                state.update(json.loads(path.read_text(encoding="utf-8")))
        yield state
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(path)


def cleanup_states() -> None:
    """Smaže stav sessions starších než STATE_TTL_DAYS."""
    limit = time.time() - STATE_TTL_DAYS * 86400
    with contextlib.suppress(OSError):
        for item in state_dir().iterdir():
            if item.stat().st_mtime < limit:
                item.unlink(missing_ok=True)


def next_seq(state: dict[str, Any]) -> int:
    """Pořadové číslo události v session."""
    state["seq"] += 1
    return int(state["seq"])


# --- jádro -----------------------------------------------------------------


@dataclass
class Guard:
    """Vyhodnocuje normalizované události jedné session."""

    root: Path
    skills: list[Skill]
    state: dict[str, Any]
    agent: str = MAIN_AGENT
    notes: list[str] = field(default_factory=list)

    def _reads(self) -> dict[str, int]:
        reads: dict[str, int] = self.state["reads"].setdefault(self.agent, {})
        return reads

    def _file_reads(self) -> dict[str, int]:
        reads: dict[str, int] = self.state.setdefault("file_reads", {}).setdefault(self.agent, {})
        return reads

    def missing_requires(self, skill: Skill) -> list[str]:
        """Soubory z `requires`, které agent od zhuštění kontextu nepřečetl."""
        done = self._file_reads()
        return [raw for raw in skill.requires if required_path(raw, self.root) not in done]

    def has_read(self, skill: Skill) -> bool:
        """Načetl agent skill i jeho povinné soubory od posledního zhuštění kontextu?"""
        return skill.name in self._reads() and not self.missing_requires(skill)

    def _require(self, skills: list[Skill], trigger: str) -> Decision:
        missing = [s for s in dict.fromkeys(skills) if not self.has_read(s)]
        if not missing:
            return Decision()
        lines = []
        for skill in missing:
            if skill.name not in self._reads():
                lines.append(f"- {skill.rel_path}: {skill.description[:160]}")
            lines += [
                f"- {raw} (povinný soubor skillu {skill.name})"
                for raw in self.missing_requires(skill)
            ]
        return Decision(
            "deny",
            (
                f"Akce spadá pod skill, který jsi v této session (od posledního zhuštění "
                f"kontextu) nenačetl celý i s povinnými soubory. Spouštěč: {trigger}\n"
                + "\n".join(lines)
                + "\n"
                "Načti celý SKILL.md (nativně jako skill, nástrojem pro čtení souboru nebo "
                "cat) i uvedené soubory, postupuj podle nich a akci zopakuj."
            ),
        )

    def skills_for_path(self, path: Path, extra_text: str = "") -> list[Skill]:
        """Skilly, jejichž spouštěče odpovídají cestě."""
        found = [
            s
            for s in self.skills
            if any(path_rule_matches(r, path, self.root, extra_text) for r in s.paths)
        ]
        rel = real_rel(path, self.root)
        own = SKILL_DIR.match(rel or "")
        if own and not (rel or "").endswith("/SKILL.md"):
            found += [s for s in self.skills if s.name == own.group(1)]
        return found

    # události před akcí ----------------------------------------------------

    def pre_edit(self, path: Path, new_text: str) -> Decision:
        """Úprava souboru nástrojem (Edit, Write…)."""
        return self._require(
            self.skills_for_path(path, new_text), f"úprava {rel_to_root(path, self.root) or path}"
        )

    def pre_bash(self, command: str, cwd: Path, tool_use_id: str) -> Decision:
        """Příkaz v shellu: spouštěče příkazů a akce do cizích repozitářů."""
        self.state["snapshots"][tool_use_id] = snapshot(self.root)
        matched = [s for s in self.skills if any(p.search(command) for p in s.commands)]
        decision = self._require(matched, f"příkaz `{command[:120]}`")
        if decision.action != "allow":
            return decision
        decision = self.check_isolate(command)
        if decision.action != "allow":
            return decision
        return self.check_foreign(command, cwd)

    def check_isolate(self, command: str) -> Decision:
        """Náročný příkaz musí běžet přes obal s limity (pravidlo `isolate`)."""
        for skill in self.skills:
            rule = skill.isolate
            if (
                rule
                and any(p.search(command) for p in rule.commands)
                and not rule.wrapper.search(command)
            ):
                return Decision(
                    "deny",
                    (
                        f"Příkaz musí běžet přes obal podle {skill.rel_path}"
                        f"{': ' + rule.message if rule.message else ''}"
                    ),
                )
        return Decision()

    def check_foreign(self, command: str, cwd: Path) -> Decision:
        """Commit, push, PR či komentář do cizího repozitáře."""
        rules = [s for s in self.skills if s.foreign]
        if not rules:
            return Decision()
        own = frozenset().union(*(s.foreign.own_owners for s in rules if s.foreign))
        targets = outgoing_targets(command, cwd, own)
        if not targets:
            return Decision()
        decision = self._require(rules, f"akce do cizího repozitáře ({', '.join(targets)})")
        if decision.action != "allow":
            return decision
        problem = self.forbidden_text(command, cwd, rules)
        if problem:
            return Decision("deny", problem)
        if publishes(command) and any(s.foreign and s.foreign.confirm for s in rules):
            return Decision(
                "ask",
                (
                    f"Odesílá se do cizího projektu ({', '.join(targets)}). Uživatel musí "
                    "schválit text a příkaz (skill prispivani-do-cizich-projektu, krok 3)."
                ),
            )
        return Decision()

    @staticmethod
    def forbidden_text(command: str, cwd: Path, rules: list[Skill]) -> str:
        """Důvod zamítnutí, pokud odesílaný text nejde ověřit nebo obsahuje zakázané."""
        texts, unresolved = outgoing_texts(command, cwd)
        if unresolved:
            return (
                "Text odesílaný do cizího repozitáře nejde zkontrolovat, soubor "
                f"{', '.join(unresolved)} nejde najít. Uveď cestu bez shellových "
                "proměnných (absolutní nebo relativní k pracovnímu adresáři)."
            )
        for skill in rules:
            patterns = skill.foreign.forbid if skill.foreign else ()
            for pattern in patterns:
                for text in texts:
                    hit = pattern.search(text)
                    if hit:
                        return (
                            f"Text pro cizí repozitář obsahuje zakázané `{hit.group(0)}` "
                            f"(pravidlo {skill.rel_path}). Odstraň ho, včetně textu, "
                            "který přidává nástroj automaticky."
                        )
        return ""

    # události po akci ------------------------------------------------------

    def post_read(self, path: Path) -> None:
        """Agent přečetl soubor."""
        seq = next_seq(self.state)
        name = skill_md_name(path, self.root)
        if name and any(s.name == name for s in self.skills):
            self._reads()[name] = seq
        self._file_reads()[os.path.realpath(path)] = seq
        log = self.state["read_log"]
        log.append([path.as_posix(), seq])
        del log[:-200]

    def post_skill(self, name: str) -> None:
        """Agent úspěšně načetl skill nativním mechanismem (nástroj Skill)."""
        seq = next_seq(self.state)
        if any(s.name == name for s in self.skills):
            self._reads()[name] = seq

    def post_edit(self, path: Path) -> None:
        """Soubor byl upraven nástrojem."""
        self.state["edits"][path.as_posix()] = next_seq(self.state)
        self.state["stop_blocks"] = 0

    def post_bash(self, command: str, tool_use_id: str, cwd: Path | None = None) -> Decision:
        """Úspěšně doběhlý příkaz: čtení skillu, ověření, push, změněné soubory."""
        seq = next_seq(self.state)
        self.state["stop_blocks"] = 0
        self._note_command(command, seq)
        push_note = self.record_push(command, cwd or self.root)
        decision = self._changed_by_command(tool_use_id, seq)
        if push_note:
            reason = f"{decision.reason} {push_note}" if decision.reason else push_note
            return Decision("feedback", reason)
        return decision

    def _note_command(self, command: str, seq: int) -> None:
        """Zaznamená načtení skillů a povinných souborů a proběhlá ověření."""
        if READ_VERBS.search(command):
            for name in SKILL_PATH.findall(command):
                if any(s.name == name for s in self.skills):
                    self._reads()[name] = seq
            for skill in self.skills:
                for raw in skill.requires:
                    if raw in command:
                        self._file_reads()[required_path(raw, self.root)] = seq
        for skill in self.skills:
            for rule in skill.verify:
                if any(p.search(command) for p in rule.commands):
                    self.state["verify_runs"][rule.rule_id] = seq

    def _changed_by_command(self, tool_use_id: str, seq: int) -> Decision:
        """Soubory změněné příkazem; zpětná vazba, spadají-li pod nenačtený skill."""
        before = self.state["snapshots"].pop(tool_use_id, None)
        if before is None:
            return Decision()
        changed = changed_files(before, snapshot(self.root))
        need: list[Skill] = []
        for rel in changed:
            path = self.root / rel
            self.state["edits"][path.as_posix()] = seq
            need += [s for s in self.skills_for_path(path) if not self.has_read(s)]
        if not need:
            return Decision()
        decision = self._require(need, f"příkaz změnil {', '.join(changed)}")
        return Decision(
            "feedback",
            decision.reason + " Změna už proběhla: po načtení skillu ji zkontroluj a oprav.",
        )

    def ci_rule(self) -> CiRule | None:
        """Pravidlo čekání na CI, má-li ho některý skill projektu."""
        return next((s.ci for s in self.skills if s.ci), None)

    def record_push(self, command: str, cwd: Path) -> str:
        """Zapíše pushnutý commit; vrátí upozornění, když push nejde sledovat."""
        if not GIT_PUSH.search(command) or self.ci_rule() is None:
            return ""
        pushes = self.state.setdefault("pushes", {}).setdefault(self.agent, {})
        found = False
        notes = []
        for directory in effective_dirs(command, cwd):
            top = git_output(directory, "rev-parse", "--show-toplevel")
            head = git_output(directory, "rev-parse", "HEAD")
            if top is None or head is None:
                continue
            found = True
            if not has_github_remote(directory):
                continue
            top, head = top.strip(), head.strip()
            if has_workflows(Path(top), head) is False:
                notes.append(
                    f"Repozitář {top} nemá v commitu {head[:7]} žádný workflow "
                    f"v .github/workflows, CI se nespustí. Na nic nečekej a uživateli "
                    f"ohlas, že repozitář CI nemá."
                )
                continue
            pushes[top] = {"sha": head, "time": time.time()}
        if found:
            return " ".join(notes)
        return (
            "Strážce nepozná, do kterého repozitáře push šel (cesta v proměnné nebo "
            "ve skriptu), a CI za tebe nepohlídá. Počkej na výsledek CI každého "
            "pushnutého commitu sám: gh run list --commit <sha>, gh run watch <id> "
            "--exit-status."
        )

    def ci_problems(self, rule: CiRule) -> list[str]:
        """Pushe, jejichž CI ještě běží nebo selhalo; hotové z evidence odebere."""
        pushes: dict[str, dict[str, Any]] = self.state.get("pushes", {}).get(self.agent, {})
        if not pushes:
            return []
        items = sorted(pushes.items())
        with ThreadPoolExecutor(max_workers=len(items)) as pool:
            results = list(
                pool.map(lambda item: ci_status(Path(item[0]), item[1], rule.settle_seconds), items)
            )
        problems = []
        for (top, _), result in zip(items, results, strict=True):
            if result:
                problems.append(f"- {top}: {result}")
            else:
                del pushes[top]
        return problems

    def compacted(self) -> Decision:
        """Zhuštění kontextu: načtené skilly už v kontextu nejsou."""
        self.state["reads"] = {}
        self.state["file_reads"] = {}
        return Decision(
            context=(
                "Kontext byl zhuštěn, obsah dříve načtených skillů v něm už není. "
                "Strážce (scripts/agent_guard) bude před akcemi vyžadovat jejich nové načtení."
            )
        )

    def stop(self, stop_hook_active: bool) -> Decision:
        """Konec práce: proběhla předepsaná ověření a doběhlo CI pushnutých commitů?"""
        missing = self.unverified()
        rule = self.ci_rule()
        ci = self.ci_problems(rule) if rule else []
        if ci and rule:
            missing.append(
                "- CI pushnutých commitů ještě neskončilo úspěchem"
                + (f" ({rule.message})" if rule.message else "")
                + ":"
            )
            missing += [f"  {line}" for line in ci]
        if not missing:
            self.state["stop_blocks"] = 0
            return Decision()
        text = "\n".join(missing)
        if stop_hook_active and self.state["stop_blocks"] >= STOP_BLOCK_LIMIT:
            self.state["stop_blocks"] = 0
            self.state.get("pushes", {}).pop(self.agent, None)
            return Decision(
                user_message=(
                    "agent-guard: práce skončila bez ověření předepsaného skilly:\n" + text
                )
            )
        self.state["stop_blocks"] += 1
        return Decision(
            "block_stop",
            (
                "Po posledních úpravách chybí ověření předepsané skillem. Proveď ho, "
                "nebo uživateli výslovně napiš, proč ho provést nejde:\n" + text
            ),
        )

    def unverified(self) -> list[str]:
        """Seznam nesplněných ověření."""
        result = []
        for skill in self.skills:
            for rule in skill.verify:
                edited = [
                    (Path(p), s)
                    for p, s in self.state["edits"].items()
                    if any(path_rule_matches(r, Path(p), self.root) for r in rule.paths)
                ]
                if not edited:
                    continue
                last_edit = max(s for _, s in edited)
                done = self.state["verify_runs"].get(rule.rule_id, 0)
                done = max(
                    [done]
                    + [
                        s
                        for p, s in self.state["read_log"]
                        if any(
                            PurePosixPath(p).full_match(os.path.expanduser(g)) for g in rule.reads
                        )
                    ]
                )
                if done < last_edit:
                    files = ", ".join(
                        sorted({rel_to_root(p, self.root) or str(p) for p, _ in edited})
                    )
                    result.append(f"- {skill.rel_path}: {rule.message} (upraveno: {files})")
        return result


# --- napojení na agenty (adaptéry v guard_agents.py) ------------------------


def apply_event(guard: Guard, event: Event, cwd: Path) -> Decision:
    """Normalizovaná událost → volání jádra. Shodné pro všechny agenty."""
    path = to_abs(event.path, cwd) if event.path else None
    decision = Decision()
    if event.kind == "pre_edit" and path:
        decision = guard.pre_edit(path, event.text)
    elif event.kind == "pre_bash":
        decision = guard.pre_bash(event.command, cwd, event.call_id)
    elif event.kind == "post_read" and path:
        guard.post_read(path)
    elif event.kind == "post_skill":
        guard.post_skill(event.text)
    elif event.kind == "post_edit" and path:
        guard.post_edit(path)
    elif event.kind == "post_bash":
        decision = guard.post_bash(event.command, event.call_id, cwd)
    elif event.kind == "bash_failed":
        guard.state["snapshots"].pop(event.call_id, None)
    elif event.kind == "bash_pending":
        item = {"command": event.command, "call_id": event.call_id, "ref": event.ref}
        guard.state.setdefault("pending", []).append({**item, "cwd": str(cwd)})
    elif event.kind == "compacted":
        decision = guard.compacted()
    elif event.kind == "stop":
        cleanup_states()
        decision = guard.stop(event.stop_active)
    return decision


def resolve_pending(guard: Guard, parsed: Parsed) -> list[tuple[Event, Path]]:
    """Odložené příkazy, jejichž výsledek už agent zná, jako post_bash/bash_failed.

    Na konci práce (final) se nevyřešený výsledek bere jako úspěch, stejně
    jako u agentů, kteří exit kód nepředají vůbec.
    """
    final = any(e.kind == "stop" for e in parsed.events)
    resolved: list[tuple[Event, Path]] = []
    keep: list[dict[str, str]] = []
    for item in guard.state.get("pending", []):
        code = parsed.exit_code(item["ref"]) if parsed.exit_code else None
        if code is None and not final:
            keep.append(item)
            continue
        kind = "post_bash" if code in (0, None) else "bash_failed"
        event = Event(kind, command=item["command"], call_id=item["call_id"])
        resolved.append((event, Path(item["cwd"])))
    guard.state["pending"] = keep
    return resolved


def apply_events(guard: Guard, adapter: Adapter, parsed: Parsed, cwd: Path) -> Decision:
    """Všechny události jednoho hooku; první zamítnutí rozhoduje.

    Nejdřív se dořeší odložené příkazy z dřívějších hooků (bash_pending).
    Zpětnou vazbu po nástroji, kterou agent neumí předat, jádro odloží
    a předá před dalším voláním modelu (událost before_model).
    """
    events = resolve_pending(guard, parsed)
    events += [(e, cwd) for e in parsed.events]
    decision = Decision()
    for event, event_cwd in events:
        if event.kind == "before_model":
            deferred = guard.state.pop("deferred", [])
            if deferred:
                decision = Decision(context="agent-guard:\n" + "\n\n".join(deferred))
            continue
        result = apply_event(guard, event, event_cwd)
        if result.action == "feedback" and not adapter.post_feedback:
            guard.state.setdefault("deferred", []).append(result.reason)
            result = Decision(user_message=result.user_message, context=result.context)
        if decision.action == "allow":
            decision = result
    return decision


def run(agent: str, raw: str, root: Path, event: str = "") -> dict[str, Any]:
    """Zpracuje jednu událost hooku agenta; při vnitřní chybě akci propustí."""
    adapter = ADAPTERS[agent]
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict):
        return {}
    parsed = adapter.parse(payload, event)
    try:
        skills = load_skills(root)
        with session_state(parsed.session) as state:
            guard = Guard(root, skills, state, parsed.agent or MAIN_AGENT)
            decision = apply_events(guard, adapter, parsed, Path(parsed.cwd or root))
    except (GuardConfigError, re.error, yaml.YAMLError, OSError) as exc:
        decision = Decision(user_message=f"agent-guard nefunguje, akce prošla bez kontroly: {exc}")
    return adapter.render(parsed.event, decision)


def main(argv: list[str]) -> int:
    """Vstupní bod: `guard.py <agent> [událost]` čte událost hooku ze stdin."""
    agent, *event = argv[1:] or [""]
    if agent not in ADAPTERS or len(event) > 1:
        agents = "|".join(ADAPTERS)
        print(f"použití: guard.py {{{agents}}} [událost] < událost.json", file=sys.stderr)
        return 2
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path(__file__).resolve().parents[2])
    out = run(agent, sys.stdin.read(), root, "".join(event))
    if out:
        print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
