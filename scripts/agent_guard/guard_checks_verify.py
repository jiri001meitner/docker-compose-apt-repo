"""Ověření předepsaná skilly po úpravě souborů (pravidlo `verify`)."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath

from guard_core import GuardBase
from guard_git import rel_to_root
from guard_paths import path_rule_matches
from guard_rules import VerifyRule


class VerifyChecks(GuardBase):
    """Proběhlo po posledních úpravách předepsané ověření?"""

    def note_verify(self, command: str, seq: int) -> None:
        """Zaznamená úspěšný příkaz, který splňuje některé ověření."""
        for skill in self.skills:
            for rule in skill.verify:
                if any(p.search(command) for p in rule.commands):
                    self.state["verify_runs"][rule.rule_id] = seq

    def _last_done(self, rule: VerifyRule) -> int:
        done = int(self.state["verify_runs"].get(rule.rule_id, 0))
        reads: list[int] = [
            s
            for p, s in self.state["read_log"]
            if any(PurePosixPath(p).full_match(os.path.expanduser(g)) for g in rule.reads)
        ]
        return max([done, *reads])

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
                if not edited or self._last_done(rule) >= max(s for _, s in edited):
                    continue
                files = ", ".join(sorted({rel_to_root(p, self.root) or str(p) for p, _ in edited}))
                result.append(f"- {skill.rel_path}: {rule.message} (upraveno: {files})")
        return result
