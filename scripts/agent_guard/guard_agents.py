"""Adaptéry agentů pro strážce skillů.

Každý agent posílá události hooků ve vlastním formátu. Adaptér ho převede na
normalizované události `Event` a rozhodnutí jádra `Decision` zpět na výstup,
kterému agent rozumí. Politika (co se smí, co chybí) je jen v jádru
(`guard.py`), adaptér jen překládá formát. Přidání agenta = nová třída
s `parse` a `render` a záznam v `ADAPTERS`.

Ověřené formáty (zachycené z reálného běhu): Claude Code, Codex CLI 0.172,
Antigravity CLI 1.5 (SessionStart, PreInvocation, Stop). Události nástrojů
Antigravity a celé Copilot CLI jsou podle dokumentace (README strážce).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Protocol

TRANSCRIPT_TAIL = 4 * 1024 * 1024
PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$|^\*\*\* Move to: (.+)$")


@dataclass
class Decision:
    """Výsledek vyhodnocení události, nezávislý na agentovi."""

    action: str = "allow"  # allow | deny | ask | feedback | block_stop
    reason: str = ""
    user_message: str = ""
    context: str = ""


@dataclass(frozen=True)
class Event:
    """Normalizovaná událost agenta.

    kind: pre_edit, pre_bash, post_read, post_skill, post_edit, post_bash,
    bash_failed, bash_pending, compacted, stop, before_model.
    bash_pending: příkaz doběhl, ale agent jeho výsledek zná až později
    (ref = odkaz pro `Parsed.exit_code` některého z dalších hooků).
    """

    kind: str
    path: str = ""
    text: str = ""
    command: str = ""
    call_id: str = ""
    stop_active: bool = False
    ref: str = ""


@dataclass(frozen=True)
class Parsed:
    """Událost hooku převedená adaptérem."""

    session: str
    agent: str
    event: str
    cwd: str
    events: tuple[Event, ...]
    # Exit kód odloženého příkazu podle ref (bash_pending), zná-li ho agent
    # v této události; None = agent odložené příkazy nemá.
    exit_code: Callable[[str], int | None] | None = None


class Adapter(Protocol):
    """Překlad formátu jednoho agenta."""

    name: str
    # Umí agent po nástroji předat modelu zpětnou vazbu? Když ne, jádro ji
    # odloží a předá před dalším voláním modelu (událost before_model).
    post_feedback: bool
    # Soubor s hooky v repozitáři; prázdný = spravuje se jinak (Claude Code).
    config_path: str

    def config(self) -> dict[str, Any]:
        """Obsah `config_path`: hooky, které volají strážce s tímto adaptérem."""

    def parse(self, payload: dict[str, Any], event: str) -> Parsed:
        """Převede událost agenta (event z příkazové řádky, je-li) na normalizované."""

    def render(self, event: str, decision: Decision) -> dict[str, Any]:
        """Převede rozhodnutí jádra na výstup hooku agenta."""


# Příkaz hooku: strážce z kořene gitu (hooky se spouští v pracovním adresáři agenta).
GUARD_COMMAND = 'python3 "$(git rev-parse --show-toplevel)/scripts/agent_guard/guard.py"'
HOOK_TIMEOUT = 20
STOP_TIMEOUT = 60


def command_hook(agent: str, timeout: int = HOOK_TIMEOUT) -> dict[str, Any]:
    """Obsluha hooku ve formátu Codexu a Antigravity."""
    return {"type": "command", "command": f"{GUARD_COMMAND} {agent}", "timeout": timeout}


def as_dict(value: Any) -> dict[str, Any]:
    """Slovník z hodnoty, která může být i JSON v řetězci."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    return value if isinstance(value, dict) else {}


def first_text(data: dict[str, Any], *keys: str) -> str:
    """Hodnota prvního neprázdného klíče jako text."""
    return next((str(data[k]) for k in keys if data.get(k)), "")


# --- Claude Code -----------------------------------------------------------

CLAUDE_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def claude_edit_target(tool_input: dict[str, Any]) -> tuple[str, str]:
    """Cesta a nový text z parametrů nástroje pro úpravy."""
    path = first_text(tool_input, "file_path", "notebook_path")
    parts = [str(tool_input.get(k, "")) for k in ("new_string", "content", "new_source")]
    parts += [
        str(e.get("new_string", "")) for e in tool_input.get("edits") or [] if isinstance(e, dict)
    ]
    return path, "\n".join(parts)


class ClaudeAdapter:
    """Claude Code (hooky v `.claude/settings.json`)."""

    name = "claude"
    post_feedback = True
    config_path = ""  # hooky v .claude/settings.json slučuje rozvoz.py s cizími

    def config(self) -> dict[str, Any]:
        """Claude Code nemá vlastní soubor strážce."""
        return {}

    def parse(self, payload: dict[str, Any], event: str) -> Parsed:
        """Události nástrojů Edit/Write/Read/Skill/Bash, zhuštění a konec."""
        event = str(payload.get("hook_event_name") or event)
        tool = str(payload.get("tool_name", ""))
        tool_input = as_dict(payload.get("tool_input"))
        call_id = str(payload.get("tool_use_id", ""))
        command = str(tool_input.get("command", ""))
        events: list[Event] = []
        if tool in CLAUDE_EDIT_TOOLS:
            path, text = claude_edit_target(tool_input)
            kind = {"PreToolUse": "pre_edit", "PostToolUse": "post_edit"}.get(event)
            if kind and path:
                events.append(Event(kind, path=path, text=text))
        elif tool == "Bash":
            kind = {
                "PreToolUse": "pre_bash",
                "PostToolUse": "post_bash",
                "PostToolUseFailure": "bash_failed",
            }.get(event)
            if kind:
                events.append(Event(kind, command=command, call_id=call_id))
        elif event == "PostToolUse" and tool == "Read":
            events.append(Event("post_read", path=str(tool_input.get("file_path", ""))))
        elif event == "PostToolUse" and tool == "Skill":
            response = payload.get("tool_response")
            if not (isinstance(response, dict) and response.get("success") is False):
                events.append(Event("post_skill", text=str(tool_input.get("skill", ""))))
        elif event == "SessionStart" and payload.get("source") == "compact":
            events.append(Event("compacted"))
        elif event == "Stop":
            events.append(Event("stop", stop_active=bool(payload.get("stop_hook_active"))))
        return Parsed(
            str(payload.get("session_id", "")),
            str(payload.get("agent_id") or ""),
            event,
            str(payload.get("cwd") or ""),
            tuple(events),
        )

    def render(self, event: str, decision: Decision) -> dict[str, Any]:
        """Výstup hooku Claude Code."""
        out: dict[str, Any] = {}
        if decision.action in ("deny", "ask"):
            out["hookSpecificOutput"] = {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision.action,
                "permissionDecisionReason": decision.reason,
            }
        elif decision.action in ("feedback", "block_stop"):
            out["decision"] = "block"
            out["reason"] = decision.reason
        if decision.context:
            out["hookSpecificOutput"] = {
                "hookEventName": event,
                "additionalContext": decision.context,
            }
        if decision.user_message:
            out["systemMessage"] = decision.user_message
        return out


# --- Codex CLI -------------------------------------------------------------


def patch_files(patch: str) -> list[tuple[str, str]]:
    """Soubory z patche apply_patch a přidané řádky každého z nich."""
    files: list[tuple[str, list[str]]] = []
    for line in patch.splitlines():
        match = PATCH_FILE.match(line)
        if match:
            files.append((match.group(1) or match.group(2), []))
        elif files and line.startswith("+"):
            files[-1][1].append(line[1:])
    return [(path, "\n".join(lines)) for path, lines in files]


def transcript_tail(transcript: str) -> list[str]:
    """Řádky z konce transcriptu agenta (celý se nečte)."""
    try:
        with Path(transcript).open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - TRANSCRIPT_TAIL))
            return handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def codex_exit_code(transcript: str, call_id: str) -> int | None:
    """Exit kód příkazu z transcriptu Codexu (PostToolUse ho neobsahuje).

    Codex zapíše `item_completed` s položkou CommandExecution (id = tool_use_id)
    před spuštěním PostToolUse. Čte se jen konec souboru.
    """
    for line in reversed(transcript_tail(transcript)):
        if call_id not in line:
            continue
        try:
            item = json.loads(line).get("payload", {}).get("item", {})
        except (json.JSONDecodeError, AttributeError):
            continue
        if isinstance(item, dict) and item.get("id") == call_id and "exit_code" in item:
            code = item["exit_code"]
            return code if isinstance(code, int) else None
    return None


class CodexAdapter:
    """Codex CLI (hooky v `.codex/hooks.json`, formát podobný Claude Code)."""

    name = "codex"
    post_feedback = True
    config_path = ".codex/hooks.json"

    def config(self) -> dict[str, Any]:
        """`.codex/hooks.json`; projektové hooky musí uživatel v Codexu schválit (/hooks)."""
        tools = "^(Bash|apply_patch)$"
        return {
            "description": "Strážce skillů (scripts/agent_guard/README.md), stejný pro agenty.",
            "hooks": {
                "PreToolUse": [{"matcher": tools, "hooks": [command_hook(self.name)]}],
                "PostToolUse": [{"matcher": tools, "hooks": [command_hook(self.name)]}],
                "SessionStart": [{"hooks": [command_hook(self.name)]}],
                "Stop": [{"hooks": [command_hook(self.name, STOP_TIMEOUT)]}],
            },
        }

    def parse(self, payload: dict[str, Any], event: str) -> Parsed:
        """Bash a apply_patch; čtení skillů jde přes shell (cat, sed)."""
        event = str(payload.get("hook_event_name") or event)
        tool = str(payload.get("tool_name", ""))
        tool_input = as_dict(payload.get("tool_input"))
        command = str(tool_input.get("command", ""))
        call_id = str(payload.get("tool_use_id", ""))
        events: list[Event] = []
        if tool == "apply_patch" and event in ("PreToolUse", "PostToolUse"):
            kind = "pre_edit" if event == "PreToolUse" else "post_edit"
            events += [Event(kind, path=p, text=t) for p, t in patch_files(command)]
        elif tool == "Bash" and event == "PreToolUse":
            events.append(Event("pre_bash", command=command, call_id=call_id))
        elif tool == "Bash" and event == "PostToolUse":
            code = codex_exit_code(str(payload.get("transcript_path") or ""), call_id)
            kind = "bash_failed" if code not in (0, None) else "post_bash"
            events.append(Event(kind, command=command, call_id=call_id))
        elif event == "SessionStart" and payload.get("source") == "compact":
            events.append(Event("compacted"))
        elif event == "Stop":
            events.append(Event("stop", stop_active=bool(payload.get("stop_hook_active"))))
        return Parsed(
            str(payload.get("session_id", "")),
            "",
            event,
            str(payload.get("cwd") or ""),
            tuple(events),
        )

    def render(self, event: str, decision: Decision) -> dict[str, Any]:
        """Výstup hooku Codexu; `ask` Codex nepodporuje, proto se zamítne."""
        out: dict[str, Any] = {}
        if decision.action in ("deny", "ask"):
            reason = decision.reason
            if decision.action == "ask":
                reason = "Akce vyžaduje souhlas uživatele; zeptej se ho. " + reason
            out["hookSpecificOutput"] = {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        elif decision.action == "feedback":
            out["hookSpecificOutput"] = {
                "hookEventName": "PostToolUse",
                "additionalContext": decision.reason,
            }
        elif decision.action == "block_stop":
            out = {"decision": "block", "reason": decision.reason}
        if decision.context:
            out["hookSpecificOutput"] = {
                "hookEventName": event,
                "additionalContext": decision.context,
            }
        if decision.user_message:
            out["systemMessage"] = decision.user_message
        return out


# --- Antigravity CLI (agy) -------------------------------------------------

# Nástroje agy CLI 1.5.19 (ověřeno živě): read_file a edit_file/write_file
# s parametrem Path. Dokumentace Antigravity (IDE) uvádí view_file
# a *_file_content s AbsolutePath/TargetFile; ty se přijímají také.
AGY_READ_TOOLS = {"read_file", "view_file"}
AGY_EDIT_TOOLS = {
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}
AGY_SHELL_TOOLS = {"run_command"}
AGY_EXIT = re.compile(r"Command exited with code (-?\d+)")


def agy_exit_code(transcript: str, step: int) -> int | None:
    """Exit kód příkazu z transcriptu agy (PostToolUse má `error` prázdné i při selhání).

    Krok s výsledkem nástroje (`step_index` = `stepIdx` z PostToolUse, obsah
    „Command exited with code N“) agy zapíše až po PostToolUse, takže se čte
    při dalším hooku (PreInvocation, Stop). Ověřeno na agy 1.5.19.
    """
    for line in reversed(transcript_tail(transcript)):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("step_index") != step:
            continue
        match = AGY_EXIT.search(str(record.get("content", "")))
        if match:
            return int(match.group(1))
        return 1 if record.get("status") == "ERROR" else None
    return None


def agy_path(args: dict[str, Any]) -> str:
    """Cesta k souboru z parametrů nástroje agy."""
    for key in ("Path", "TargetFile", "AbsolutePath"):
        if args.get(key):
            return str(args[key])
    return ""


def agy_edit_text(args: dict[str, Any]) -> str:
    """Nový text z parametrů nástrojů pro úpravy Antigravity."""
    keys = ("Content", "Replacement", "CodeContent", "ReplacementContent")
    parts = [str(args[k]) for k in keys if k in args]
    parts += [
        str(c.get("ReplacementContent", ""))
        for c in args.get("ReplacementChunks") or []
        if isinstance(c, dict)
    ]
    return "\n".join(parts)


def agy_ref_exit_code(transcript: str, ref: str) -> int | None:
    """Exit kód odloženého run_command (ref = stepIdx z PostToolUse)."""
    return agy_exit_code(transcript, int(ref)) if ref.isdigit() else None


class AntigravityAdapter:
    """Antigravity CLI `agy` (hooky v `.agents/hooks.json`)."""

    name = "antigravity"
    post_feedback = False
    config_path = ".agents/hooks.json"

    def config(self) -> dict[str, Any]:
        """`.agents/hooks.json` (pojmenovaná skupina hooků)."""
        pre = "|".join(sorted(AGY_SHELL_TOOLS | AGY_EDIT_TOOLS))
        post = "|".join(sorted(AGY_SHELL_TOOLS | AGY_EDIT_TOOLS | AGY_READ_TOOLS))
        return {
            "agent-guard": {
                "PreToolUse": [{"matcher": pre, "hooks": [command_hook(self.name)]}],
                "PostToolUse": [{"matcher": post, "hooks": [command_hook(self.name)]}],
                "PreInvocation": [command_hook(self.name)],
                "Stop": [command_hook(self.name, STOP_TIMEOUT)],
            }
        }

    def parse(self, payload: dict[str, Any], event: str) -> Parsed:
        """run_command, read_file, nástroje pro úpravy, PreInvocation a Stop."""
        event = str(payload.get("hookEventName") or event)
        call = as_dict(payload.get("toolCall"))
        tool = str(call.get("name", ""))
        args = as_dict(call.get("args"))
        failed = bool(payload.get("error"))
        call_id = str(call.get("id") or f"step-{payload.get('stepIdx', '')}")
        command = str(args.get("CommandLine", ""))
        events: list[Event] = []
        if tool in AGY_SHELL_TOOLS and event == "PreToolUse":
            events.append(Event("pre_bash", command=command, call_id=call_id))
        elif tool in AGY_SHELL_TOOLS and event == "PostToolUse" and failed:
            events.append(Event("bash_failed", command=command, call_id=call_id))
        elif tool in AGY_SHELL_TOOLS and event == "PostToolUse":
            # Výsledek kroku agy zapíše do transcriptu až po tomto hooku.
            ref = str(payload.get("stepIdx", ""))
            events.append(Event("bash_pending", command=command, call_id=call_id, ref=ref))
        elif tool in AGY_EDIT_TOOLS and event == "PreToolUse":
            events.append(Event("pre_edit", path=agy_path(args), text=agy_edit_text(args)))
        elif tool in AGY_EDIT_TOOLS and event == "PostToolUse" and not failed:
            events.append(Event("post_edit", path=agy_path(args)))
        elif tool in AGY_READ_TOOLS and event == "PostToolUse" and not failed:
            events.append(Event("post_read", path=agy_path(args)))
        elif event == "PreInvocation":
            events.append(Event("before_model"))
        elif event == "Stop":
            # agy 1.5.19 posílá continuationActive vždy false; opakovaný Stop
            # po blokaci pozná podle executionNum (0, 1, 2 …).
            events.append(
                Event(
                    "stop",
                    stop_active=bool(
                        payload.get("continuationActive") or payload.get("executionNum")
                    ),
                )
            )
        workspaces = payload.get("workspacePaths") or [""]
        cwd = str(args.get("Cwd") or payload.get("cwd") or workspaces[0])
        resolver = partial(agy_ref_exit_code, str(payload.get("transcriptPath") or ""))
        session = str(payload.get("conversationId", ""))
        return Parsed(session, "", event, cwd, tuple(events), resolver)

    def render(self, event: str, decision: Decision) -> dict[str, Any]:
        """Výstup hooku Antigravity (PreToolUse a Stop vyžadují `decision`)."""
        if event == "PreToolUse":
            action = decision.action if decision.action in ("deny", "ask") else "allow"
            out: dict[str, Any] = {"decision": action}
            reason = "\n".join(t for t in (decision.reason, decision.user_message) if t)
            if reason:
                out["reason"] = reason
            return out
        if event == "Stop":
            if decision.action == "block_stop":
                return {"decision": "continue", "reason": decision.reason}
            return {"decision": "stop"}
        text = "\n".join(t for t in (decision.context, decision.user_message) if t)
        if event in ("PreInvocation", "SessionStart") and text:
            return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
        return {}


# --- GitHub Copilot CLI ----------------------------------------------------

COPILOT_EDIT_TOOLS = {"edit", "create", "str_replace_editor", "apply_patch"}


class CopilotAdapter:
    """GitHub Copilot CLI (`.github/hooks/agent-guard.json`, události v camelCase).

    Payload neobsahuje název události ani id volání: název předává příkaz
    hooku (`guard.py copilot preToolUse`), id se odvodí z parametrů nástroje.
    """

    name = "copilot"
    post_feedback = True
    config_path = ".github/hooks/agent-guard.json"
    events = ("preToolUse", "postToolUse", "postToolUseFailure", "preCompact", "agentStop")

    def config(self) -> dict[str, Any]:
        """`.github/hooks/agent-guard.json`; událost se předá v příkazu."""
        return {
            "version": 1,
            "hooks": {
                event: [
                    {
                        "type": "command",
                        "bash": f"{GUARD_COMMAND} {self.name} {event}",
                        "timeoutSec": STOP_TIMEOUT if event == "agentStop" else HOOK_TIMEOUT,
                    }
                ]
                for event in self.events
            },
        }

    def parse(self, payload: dict[str, Any], event: str) -> Parsed:
        """bash, view, nástroje pro úpravy, preCompact a agentStop."""
        tool = str(payload.get("toolName", ""))
        raw_args = payload.get("toolArgs")
        args = as_dict(raw_args)
        call_id = "copilot-" + hashlib.sha256(f"{tool}:{raw_args}".encode()).hexdigest()[:16]
        command = str(args.get("command", ""))
        path = first_text(args, "path", "file_path", "filePath")
        events: list[Event] = []
        if tool == "bash":
            kind = {
                "preToolUse": "pre_bash",
                "postToolUse": "post_bash",
                "postToolUseFailure": "bash_failed",
            }.get(event)
            if kind:
                events.append(Event(kind, command=command, call_id=call_id))
        elif tool in COPILOT_EDIT_TOOLS and path:
            text = "\n".join(str(args.get(k, "")) for k in ("new_str", "file_text", "content"))
            kind = {"preToolUse": "pre_edit", "postToolUse": "post_edit"}.get(event)
            if kind:
                events.append(Event(kind, path=path, text=text))
        elif tool == "view" and event == "postToolUse" and path:
            events.append(Event("post_read", path=path))
        elif event == "preCompact":
            events.append(Event("compacted"))
        elif event == "agentStop":
            events.append(Event("stop", stop_active=bool(payload.get("stop_hook_active"))))
        return Parsed(
            str(payload.get("sessionId", "")),
            str(payload.get("agentId") or ""),
            event,
            str(payload.get("cwd") or ""),
            tuple(events),
        )

    def render(self, event: str, decision: Decision) -> dict[str, Any]:
        """Výstup hooku Copilot CLI (jeden objekt JSON)."""
        out: dict[str, Any] = {}
        if decision.action in ("deny", "ask"):
            out = {
                "permissionDecision": decision.action,
                "permissionDecisionReason": decision.reason,
            }
        elif decision.action == "feedback":
            out = {"additionalContext": decision.reason}
        elif decision.action == "block_stop":
            out = {"decision": "block", "reason": decision.reason}
        if decision.context and event != "preCompact":
            out["additionalContext"] = decision.context
        return out


ADAPTERS: dict[str, Adapter] = {
    a.name: a for a in (ClaudeAdapter(), CodexAdapter(), AntigravityAdapter(), CopilotAdapter())
}


def config_text(adapter: Adapter) -> str:
    """Obsah souboru s hooky adaptéru, jak leží v repozitáři (generuje rozvoz.py)."""
    return json.dumps(adapter.config(), ensure_ascii=False, indent=2) + "\n"
