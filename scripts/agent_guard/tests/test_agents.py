"""Testy adaptérů agentů (scripts/agent_guard/guard_agents.py).

Stejné scénáře se posílají ve formátu každého agenta (Claude Code, Codex,
Antigravity, Copilot CLI) a musí vést ke stejnému rozhodnutí jádra. Tím se
hlídá, že strážce funguje ve všech agentech stejně a adaptéry se nerozjedou.
Formáty odpovídají událostem zachyceným z reálných běhů (README strážce).
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any

from guard_module import guard, guard_agents
from test_guard import GuardCase


class Driver:
    """Posílá normalizované akce ve formátu jednoho agenta a čte jeho výstup."""

    agent = ""

    def __init__(self, root: Path, tmp: Path) -> None:
        self.root = root
        self.tmp = tmp
        self.step = 0

    def send(self, payload: dict[str, Any], event: str = "") -> dict[str, Any]:
        """Pošle událost hooku přes vstup jádra `guard.run`."""
        result: dict[str, Any] = guard.run(self.agent, json.dumps(payload), self.root, event)
        return result

    def bash(self, command: str, ok: bool = True) -> tuple[dict[str, Any], dict[str, Any]]:
        """Příkaz v shellu: výstup hooku před ním a po něm."""
        self.step += 1
        return self.pre_bash(command), self.post_bash(command, ok)

    # Vlastní formát agenta -------------------------------------------------

    def pre_bash(self, command: str) -> dict[str, Any]:
        """Hook před příkazem."""
        raise NotImplementedError

    def post_bash(self, command: str, ok: bool) -> dict[str, Any]:
        """Hook po příkazu."""
        raise NotImplementedError

    def edit(self, rel: str, text: str) -> dict[str, Any]:
        """Hook před úpravou souboru nástrojem agenta (a po ní)."""
        raise NotImplementedError

    def read(self, rel: str) -> None:
        """Agent přečetl soubor nástrojem pro čtení (nebo shellem, nemá-li ho)."""
        raise NotImplementedError

    def stop(self, active: bool = False) -> dict[str, Any]:
        """Hook konce práce."""
        raise NotImplementedError

    def denied(self, out: dict[str, Any]) -> bool:
        """Zamítl hook akci?"""
        raise NotImplementedError

    def stop_blocked(self, out: dict[str, Any]) -> bool:
        """Zablokoval hook konec práce?"""
        raise NotImplementedError

    def feedback(self, out: dict[str, Any]) -> str:
        """Zpětná vazba modelu po nástroji (u Antigravity až před voláním modelu)."""
        raise NotImplementedError


class ClaudeDriver(Driver):
    """Formát Claude Code."""

    agent = "claude"

    def base(self, event: str, **fields: Any) -> dict[str, Any]:
        """Společná pole události."""
        return {"hook_event_name": event, "session_id": "s", "cwd": str(self.root), **fields}

    def pre_bash(self, command: str) -> dict[str, Any]:
        """Hook před příkazem."""
        tool = {"tool_name": "Bash", "tool_input": {"command": command}}
        return self.send(self.base("PreToolUse", tool_use_id=f"t{self.step}", **tool))

    def post_bash(self, command: str, ok: bool) -> dict[str, Any]:
        """Hook po příkazu."""
        event = "PostToolUse" if ok else "PostToolUseFailure"
        tool = {"tool_name": "Bash", "tool_input": {"command": command}}
        return self.send(self.base(event, tool_use_id=f"t{self.step}", **tool))

    def edit(self, rel: str, text: str) -> dict[str, Any]:
        """Edit před a po."""
        tool_input = {"file_path": str(self.root / rel), "old_string": "x", "new_string": text}
        tool = {"tool_name": "Edit", "tool_input": tool_input}
        out = self.send(self.base("PreToolUse", **tool))
        if not self.denied(out):
            self.send(self.base("PostToolUse", **tool))
        return out

    def read(self, rel: str) -> None:
        """Nástroj Read."""
        tool = {"tool_name": "Read", "tool_input": {"file_path": str(self.root / rel)}}
        self.send(self.base("PostToolUse", **tool))

    def stop(self, active: bool = False) -> dict[str, Any]:
        """Událost Stop."""
        return self.send(self.base("Stop", stop_hook_active=active))

    def denied(self, out: dict[str, Any]) -> bool:
        """permissionDecision deny."""
        return bool(out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny")

    def stop_blocked(self, out: dict[str, Any]) -> bool:
        """decision block."""
        return out.get("decision") == "block"

    def feedback(self, out: dict[str, Any]) -> str:
        """reason u decision block."""
        return str(out.get("reason", ""))


class CodexDriver(ClaudeDriver):
    """Formát Codex CLI: Bash, apply_patch, exit kód jen v transcriptu."""

    agent = "codex"

    def __init__(self, root: Path, tmp: Path) -> None:
        super().__init__(root, tmp)
        self.transcript = tmp / "rollout.jsonl"
        self.transcript.write_text("", encoding="utf-8")

    def base(self, event: str, **fields: Any) -> dict[str, Any]:
        """Společná pole události Codexu."""
        return {
            "session_id": "c",
            "turn_id": "turn",
            "transcript_path": str(self.transcript),
            "cwd": str(self.root),
            "hook_event_name": event,
            "model": "m",
            "permission_mode": "bypassPermissions",
            **fields,
        }

    def post_bash(self, command: str, ok: bool) -> dict[str, Any]:
        """Codex zapíše exit kód do transcriptu, PostToolUse přijde i po selhání."""
        item = {"type": "CommandExecution", "id": f"t{self.step}", "exit_code": 0 if ok else 2}
        record = {"type": "event_msg", "payload": {"type": "item_completed", "item": item}}
        with self.transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        tool = {"tool_name": "Bash", "tool_input": {"command": command}, "tool_response": "x\n"}
        return self.send(self.base("PostToolUse", tool_use_id=f"t{self.step}", **tool))

    def edit(self, rel: str, text: str) -> dict[str, Any]:
        """apply_patch před a po."""
        patch = f"*** Begin Patch\n*** Update File: {rel}\n@@\n-x\n+{text}\n*** End Patch"
        tool = {"tool_name": "apply_patch", "tool_input": {"command": patch}}
        out = self.send(self.base("PreToolUse", tool_use_id="p", **tool))
        if not self.denied(out):
            self.send(self.base("PostToolUse", tool_use_id="p", **tool))
        return out

    def read(self, rel: str) -> None:
        """Codex nemá nástroj pro čtení, čte shellem."""
        self.bash(f"cat {rel}")

    def feedback(self, out: dict[str, Any]) -> str:
        """additionalContext (decision block by v Codexu nahradil výstup příkazu)."""
        return str(out.get("hookSpecificOutput", {}).get("additionalContext", ""))


class AntigravityDriver(Driver):
    """Formát Antigravity CLI (agy)."""

    agent = "antigravity"
    stops = 0  # executionNum: kolikátý Stop v jednom tahu (po blokacích)

    def base(self, event: str, **fields: Any) -> dict[str, Any]:
        """Společná pole události."""
        return {
            "conversationId": "a",
            "cwd": str(self.root),
            "error": "",
            "hookEventName": event,
            "transcriptPath": str(self.transcript),
            "workspacePaths": [str(self.root)],
            "modelName": "m",
            **fields,
        }

    @property
    def transcript(self) -> Path:
        """transcript_full.jsonl konverzace."""
        return self.tmp / "agy-transcript.jsonl"

    def tool(self, event: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Událost nástroje."""
        call = {"name": name, "args": args, "id": f"call_{self.step}"}
        return self.send(self.base(event, toolCall=call, stepIdx=self.step))

    def pre_bash(self, command: str) -> dict[str, Any]:
        """run_command před."""
        return self.tool("PreToolUse", "run_command", {"CommandLine": command})

    def post_bash(self, command: str, ok: bool) -> dict[str, Any]:
        """run_command po: `error` je prázdné i při selhání, exit kód zapíše
        agy do transcriptu až po PostToolUse (jako agy 1.5.19)."""
        self.tool("PostToolUse", "run_command", {"CommandLine": command})
        result = {
            "step_index": self.step,
            "type": "GENERIC",
            "status": "DONE",
            "content": f"Command exited with code {0 if ok else 1}.\n\nNo output.",
        }
        with self.transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(result) + "\n")
        return self.send(self.base("PreInvocation", invocationNum=self.step))

    def edit(self, rel: str, text: str) -> dict[str, Any]:
        """edit_file před a po."""
        self.step += 1
        args = {"Path": str(self.root / rel), "Target": "x", "Replacement": text}
        out = self.tool("PreToolUse", "edit_file", args)
        if not self.denied(out):
            self.tool("PostToolUse", "edit_file", args)
        return out

    def read(self, rel: str) -> None:
        """read_file."""
        self.step += 1
        self.tool("PostToolUse", "read_file", {"Path": str(self.root / rel)})

    def stop(self, active: bool = False) -> dict[str, Any]:
        """Stop."""
        if not active:
            self.stops = 0
        fields = {"continuationActive": False, "executionNum": self.stops, "fullyIdle": True}
        self.stops += 1
        return self.send(self.base("Stop", **fields))

    def denied(self, out: dict[str, Any]) -> bool:
        """decision deny."""
        return out.get("decision") == "deny"

    def stop_blocked(self, out: dict[str, Any]) -> bool:
        """decision continue."""
        return out.get("decision") == "continue"

    def feedback(self, out: dict[str, Any]) -> str:
        """Odložená zpráva v injectSteps před dalším voláním modelu."""
        steps = out.get("injectSteps") or [{}]
        return str(steps[0].get("systemMessage", {}).get("systemMessage", ""))


class CopilotDriver(Driver):
    """Formát GitHub Copilot CLI (camelCase, událost z příkazové řádky)."""

    agent = "copilot"

    def base(self, **fields: Any) -> dict[str, Any]:
        """Společná pole události."""
        return {"sessionId": "p", "timestamp": 1, "cwd": str(self.root), **fields}

    def pre_bash(self, command: str) -> dict[str, Any]:
        """bash před; toolArgs přichází jako řetězec JSON."""
        args = json.dumps({"command": command, "step": self.step})
        return self.send(self.base(toolName="bash", toolArgs=args), "preToolUse")

    def post_bash(self, command: str, ok: bool) -> dict[str, Any]:
        """bash po; selhání je samostatná událost."""
        args = json.dumps({"command": command, "step": self.step})
        event = "postToolUse" if ok else "postToolUseFailure"
        return self.send(self.base(toolName="bash", toolArgs=args), event)

    def edit(self, rel: str, text: str) -> dict[str, Any]:
        """edit před a po."""
        args = {"path": str(self.root / rel), "old_str": "x", "new_str": text}
        out = self.send(self.base(toolName="edit", toolArgs=args), "preToolUse")
        if not self.denied(out):
            self.send(self.base(toolName="edit", toolArgs=args), "postToolUse")
        return out

    def read(self, rel: str) -> None:
        """view."""
        args = {"path": str(self.root / rel)}
        self.send(self.base(toolName="view", toolArgs=args), "postToolUse")

    def stop(self, active: bool = False) -> dict[str, Any]:
        """agentStop."""
        return self.send(self.base(stopReason="end_turn", stop_hook_active=active), "agentStop")

    def denied(self, out: dict[str, Any]) -> bool:
        """permissionDecision deny."""
        return out.get("permissionDecision") == "deny"

    def stop_blocked(self, out: dict[str, Any]) -> bool:
        """decision block."""
        return out.get("decision") == "block"

    def feedback(self, out: dict[str, Any]) -> str:
        """additionalContext."""
        return str(out.get("additionalContext", ""))


def guard_state(tmp: Path) -> dict[str, Any]:
    """Stav strážce jediné session v testu."""
    (path,) = (tmp / "state" / "agent-guard").glob("*.json")
    state: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return state


DRIVERS: tuple[type[Driver], ...] = (ClaudeDriver, CodexDriver, AntigravityDriver, CopilotDriver)


class AgentParityTest(GuardCase):
    """Stejné scénáře ve všech agentech vedou ke stejnému výsledku."""

    def drivers(self) -> list[Driver]:
        """Ovladač každého agenta s vlastní session."""
        return [cls(self.project, self.tmp) for cls in DRIVERS]

    def test_every_adapter_has_driver(self) -> None:
        """Každý adaptér strážce je pokrytý testy shody."""
        self.assertEqual(set(guard_agents.ADAPTERS), {cls.agent for cls in DRIVERS})

    def test_edit_requires_skill(self) -> None:
        """Úprava pod skillem se zamítne, dokud agent skill nenačte."""
        for driver in self.drivers():
            with self.subTest(agent=driver.agent):
                self.assertTrue(driver.denied(driver.edit("conf/a.conf", "y")))
                driver.read("skills/edit-skill/SKILL.md")
                self.assertFalse(driver.denied(driver.edit("conf/a.conf", "y")))

    def test_command_trigger(self) -> None:
        """Příkaz, který spouští skill, se zamítne, dokud agent skill nenačte."""
        for driver in self.drivers():
            with self.subTest(agent=driver.agent):
                self.assertTrue(driver.denied(driver.pre_bash("deploy-tool run")))
                driver.read("skills/edit-skill/SKILL.md")
                self.assertFalse(driver.denied(driver.pre_bash("deploy-tool run")))

    def test_stop_requires_successful_verification(self) -> None:
        """Konec práce bez ověření se zablokuje; neúspěšné ověření se nepočítá."""
        for driver in self.drivers():
            with self.subTest(agent=driver.agent):
                driver.read("skills/edit-skill/SKILL.md")
                driver.edit("conf/a.conf", "y")
                self.assertTrue(driver.stop_blocked(driver.stop()))
                driver.bash("./check_conf.sh", ok=False)
                self.assertTrue(driver.stop_blocked(driver.stop(active=True)))
                driver.bash("./check_conf.sh")
                self.assertFalse(driver.stop_blocked(driver.stop(active=True)))

    def test_stop_block_limit(self) -> None:
        """Opakovaná blokace konce práce má ve všech agentech stejný strop."""
        for driver in self.drivers():
            with self.subTest(agent=driver.agent):
                driver.read("skills/edit-skill/SKILL.md")
                driver.edit("conf/a.conf", "y")
                self.assertTrue(driver.stop_blocked(driver.stop()))
                for _ in range(guard.STOP_BLOCK_LIMIT - 1):
                    self.assertTrue(driver.stop_blocked(driver.stop(active=True)))
                self.assertFalse(driver.stop_blocked(driver.stop(active=True)))

    def test_shell_edit_gives_feedback(self) -> None:
        """Úprava souboru shellem pod nenačteným skillem vrátí modelu zpětnou vazbu."""
        for driver in self.drivers():
            with self.subTest(agent=driver.agent):
                driver.step += 1
                command = "echo z >> conf/a.conf"
                driver.pre_bash(command)
                with (self.project / "conf" / "a.conf").open("a", encoding="utf-8") as handle:
                    handle.write("z\n")
                out = driver.post_bash(command, True)
                self.assertIn("skills/edit-skill/SKILL.md", driver.feedback(out))


class AdapterFormatTest(GuardCase):
    """Podrobnosti formátů, které testy shody nepokryjí."""

    def test_codex_patch_with_several_files(self) -> None:
        """apply_patch s více soubory: rozhoduje soubor pod skillem."""
        patch = (
            "*** Begin Patch\n*** Add File: notes.txt\n+a\n"
            "*** Update File: conf/a.conf\n@@\n-x\n+y\n*** End Patch"
        )
        self.assertEqual(
            guard_agents.patch_files(patch), [("notes.txt", "a"), ("conf/a.conf", "y")]
        )
        payload = {
            "session_id": "c2",
            "hook_event_name": "PreToolUse",
            "cwd": str(self.project),
            "tool_name": "apply_patch",
            "tool_input": {"command": patch},
        }
        out = guard.run("codex", json.dumps(payload), self.project)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_codex_compaction(self) -> None:
        """SessionStart se zdrojem compact dá modelu kontext o zhuštění."""
        payload = {"session_id": "c3", "hook_event_name": "SessionStart", "source": "compact"}
        out = guard.run("codex", json.dumps(payload), self.project)
        self.assertIn("zhuštěn", out["hookSpecificOutput"]["additionalContext"])

    def test_antigravity_allows_by_default(self) -> None:
        """PreToolUse i Stop v Antigravity vždy vrací povinné pole decision."""
        driver = AntigravityDriver(self.project, self.tmp)
        self.assertEqual(driver.pre_bash("ls"), {"decision": "allow"})
        self.assertEqual(driver.stop(), {"decision": "stop"})

    def test_antigravity_result_resolved_later(self) -> None:
        """Exit kód run_command se dořeší při dalším hooku, až je v transcriptu.

        Selhané ověření, po kterém agy rovnou skončí (Stop bez PreInvocation),
        konec práce nepustí.
        """
        driver = AntigravityDriver(self.project, self.tmp)
        driver.read("skills/edit-skill/SKILL.md")
        driver.edit("conf/a.conf", "y")
        driver.step += 1
        driver.pre_bash("./check_conf.sh")
        driver.tool("PostToolUse", "run_command", {"CommandLine": "./check_conf.sh"})
        self.assertEqual(len(guard_state(self.tmp)["pending"]), 1)
        driver.send(driver.base("PreInvocation"))
        self.assertEqual(len(guard_state(self.tmp)["pending"]), 1)
        result = {"step_index": driver.step, "content": "Command exited with code 2."}
        driver.transcript.write_text(json.dumps(result) + "\n", encoding="utf-8")
        self.assertTrue(driver.stop_blocked(driver.stop()))
        self.assertEqual(guard_state(self.tmp)["pending"], [])

    def test_internal_error_reaches_every_agent(self) -> None:
        """Rozbitý skill: akce projde a chybu uvidí uživatel nebo model.

        Copilot CLI nemá u preToolUse kanál pro zprávu, chybu tam jen propustí.
        """
        (self.project / "skills" / "edit-skill" / "SKILL.md").write_text(
            "---\nname: [\n---\n", encoding="utf-8"
        )
        for driver in [cls(self.project, self.tmp) for cls in DRIVERS]:
            with self.subTest(agent=driver.agent):
                out = driver.pre_bash("ls")
                self.assertFalse(driver.denied(out))
                if driver.agent != "copilot":
                    self.assertIn("agent-guard nefunguje", json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
