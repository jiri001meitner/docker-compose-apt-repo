# Výjimky z linterů

Jediné výjimky z kontrol kódu v tomto repozitáři. Pylint žádnou nemá
(10/10 bez `disable`). Každá další výjimka potřebuje souhlas uživatele; CI (`06_pylint.yml`)
odmítne `noqa` kdekoli jinde (`scripts/check.sh suppressions`).

| Kde | Pravidlo | Proč nejde opravit v kódu | Stav |
|---|---|---|---|
| `repo_common/proc.py`, jediné volání `subprocess.run` | ruff `S603` | Pravidlo hlásí *každé* volání `subprocess` s neliterálními argumenty (cesta ke klíči, název snapshotu) a ruff nepozná, že vstup je ověřený. Riziko, které hlídá, řeší kód: absolutní cesta programu, seznam argumentů, žádný shell. Všechna volání programů jdou přes tuto jednu funkci. | schváleno uživatelem 2026-11-17 |
| `scripts/agent_guard/guard_git.py`, jediné volání `subprocess.run` ve funkci `run_tool` | ruff `S603` | Totéž jako u `repo_common/proc.py`: strážce skillů (kopie z linuxadm) spouští git s cestami projektu a ruff nepozná ověřený vstup. Program se hledá v `PATH` a spouští absolutní cestou, seznam argumentů, žádný shell; všechna volání strážce jdou přes tuto funkci. | schváleno uživatelem 2026-11-27 |
| `pyproject.toml`, `pep8-naming.extend-ignore-names` | ruff `N815` pro `do_GET`, `do_HEAD` | Názvy předepisuje `http.server` (`do_<METODA>`); jiný název server nezavolá. Pylint je jako atributy třídy přijímá. | schváleno uživatelem 2026-11-17 |

Ověření: `scripts/check.sh suppressions` (`git grep -nE 'noqa|type: *ignore|pylint: *disable' -- '*.py'`
vrací jen řádky v `repo_common/proc.py` a `scripts/agent_guard/guard_git.py`).

## Gitleaks

| Kde | Nález | Proč to není tajemství | Stav |
|---|---|---|---|
| `.gitleaksignore`, commit `25b5406`, `config/mirrors.json.example:2` | `generic-api-key` | Ukázkový otisk (`0123…`) veřejného podpisového klíče. Od dalšího commitu je tam nehexový zástupný text, který gitleaks nehlásí a validace odmítne. | schváleno uživatelem 2026-11-17 |

Do `.gitleaksignore` patří jen prověřené falešné nálezy s odůvodněním zde.
Skutečné tajemství se nikdy neignoruje: vymění se (viz `skills/` v linuxadm,
`zakladani-repozitare`).
