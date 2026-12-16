# Výjimky z linterů

Jediné výjimky z kontrol kódu v tomto repozitáři. Pylint žádnou nemá
(10/10 bez `disable`) a v kódu není žádné `noqa`. Každá další výjimka potřebuje
souhlas uživatele; CI (`06_pylint.yml`) odmítne kód, který bez `noqa`
neprojde (`scripts/check.sh suppressions`, `ruff check --ignore-noqa`).

Ruff stojí na společném základu z linuxadm (`scripts/agent_guard/ruff_zaklad.toml`,
skill `zakladani-repozitare`). Základ nekontroluje `S603` (spuštění procesu
bez shellu, rozhodl uživatel), proto dřívější `noqa: S603` v `repo_common/proc.py`
a `scripts/agent_guard/guard_git.py` odpadly. Riziko dál řeší kód:
`repo_common/proc.py` spouští jen absolutní cestu se seznamem argumentů, bez shellu.

| Kde | Pravidlo | Proč nejde opravit v kódu | Stav |
|---|---|---|---|
| `pyproject.toml`, `extend-select` bez `N802` a `N815` | ruff `N802`, `N815` pro `do_GET`, `do_HEAD` | Názvy předepisuje `http.server` (`do_<METODA>`); jiný název server nezavolá. Pylint je jako atributy třídy přijímá. | schváleno uživatelem 2026-11-17 (dříve `pep8-naming.extend-ignore-names`) |

Ověření: `scripts/check.sh suppressions` (žádné `pylint: disable` ani
`type: ignore`, ruff projde s `--ignore-noqa`).

## Gitleaks

| Kde | Nález | Proč to není tajemství | Stav |
|---|---|---|---|
| `.gitleaksignore`, commit `25b5406`, `config/mirrors.json.example:2` | `generic-api-key` | Ukázkový otisk (`0123…`) veřejného podpisového klíče. Od dalšího commitu je tam nehexový zástupný text, který gitleaks nehlásí a validace odmítne. | schváleno uživatelem 2026-11-17 |

Do `.gitleaksignore` patří jen prověřené falešné nálezy s odůvodněním zde.
Skutečné tajemství se nikdy neignoruje: vymění se (viz `skills/` v linuxadm,
`zakladani-repozitare`).
