# Skilly

Závazné postupy pro opakované úkoly, jeden úkol = `skills/<nazev>/SKILL.md`.
Odpovídá-li zadání řádku, načti `SKILL.md` dřív, než začneš měnit soubory.
Fakta patří do `knowledge/`.

| Skill | Kdy |
|---|---|
| [pridani-zrcadla/](pridani-zrcadla/SKILL.md) | Přidáváš, měníš nebo odebíráš zrcadlo v `config/mirrors.json`; report hlásí „never synced“ nebo „No public key“. |
| [novy-zakaznik/](novy-zakaznik/SKILL.md) | Zakládáš účet nebo token, prodlužuješ, blokuješ, rotuješ; automatizace `account ensure` / `token sync`. |
| [cekani-na-ci/](cekani-na-ci/SKILL.md) | Chystáš `git push` (i do jiného projektu, rozvoz strážce) nebo čekáš na výsledek CI. Před pushem kontroly cíle (`scripts/check.sh`), push s doslovnou cestou, po pushi `gh run watch <id> --exit-status` každého běhu; strážce nepustí konec práce, dokud CI neskončí úspěchem („CI commitu … běží“, „… selhalo“). |
