#!/usr/bin/env bash
# Povinné kontroly kódu (AGENTS.md, kapitola 4). Jediný zdroj pravdy pro
# .githooks/pre-commit i CI workflowy, aby lokální kontrola a CI hlásily totéž.
#
#   scripts/check.sh                    # všechny kroky
#   scripts/check.sh ruff mypy          # jen vybrané kroky
#   scripts/check.sh --root DIR [kroky] # kontrola kopie stromu (pre-commit)
#
# Kroky: shellcheck ruff mypy pylint suppressions unit.
# Nástroje Pythonu se berou z .venv v repozitáři (je-li; jinde ho určí
# CHECK_VENV), jinak z PATH, a jejich verze musí odpovídat requirements-dev.txt.
# Lokální prostředí:
#   python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
set -Eeuo pipefail

readonly ALL_STEPS=(shellcheck ruff mypy pylint suppressions unit)
# Jediná schválená výjimka z linterů (knowledge/linter-vyjimky.md).
script_dir="$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")"
repo_root="$(dirname -- "${script_dir}")"
readonly script_dir repo_root

# Soubory stromu podle vzoru: v gitu sledované, v kopii (bez .git) všechny.
tree_files() {
  local pattern="$1"
  if [[ -e .git ]]; then
    git ls-files -- "${pattern}"
  else
    find . -path ./.venv -prune -o -path '*/__pycache__' -prune -o -type f \
      -name "${pattern}" -print | sed 's|^\./||' | sort
  fi
}

shell_files() {
  local file
  while IFS= read -r file; do
    [[ -f "${file}" && ! -L "${file}" ]] || continue
    if [[ "${file}" == *.sh ]] \
        || head -n1 -- "${file}" | grep -Eq '^#!.*/(env +)?(ba|da|k|z)?sh( |$)'; then
      printf '%s\n' "${file}"
    fi
  done < <(tree_files '*')
}

step_shellcheck() {
  local -a files
  mapfile -t files < <(shell_files)
  shellcheck -x "${files[@]}"
}

step_ruff() {
  ruff check --no-cache .
  ruff format --no-cache --check .
}

step_mypy() {
  mypy --no-incremental --cache-dir=/dev/null
}

step_pylint() {
  local -a files
  mapfile -t files < <(tree_files '*.py')
  pylint --score=n "${files[@]}"
}

step_suppressions() {
  local -a files
  mapfile -t files < <(tree_files '*.py')
  if grep -nE 'pylint: *disable|type: *ignore' -- "${files[@]}"; then
    echo "check: suppression comments are not allowed" >&2
    return 1
  fi
  # Ruff sám rozpozná, co je výjimka: kód musí projít i bez všech noqa
  # (nepoužité noqa hlásí RUF100 v kroku ruff). Text o noqa v docstringu
  # nebo regulárním výrazu není výjimka.
  if ! ruff check --no-cache --ignore-noqa --quiet .; then
    echo "check: noqa is not allowed (knowledge/linter-vyjimky.md)" >&2
    return 1
  fi
}

step_unit() {
  python3 -m pytest -q -p no:cacheprovider
}

# Verze nástrojů Pythonu musí odpovídat requirements-dev.txt.
check_versions() {
  python3 - "${repo_root}/requirements-dev.txt" <<'PY'
import sys
from importlib import metadata
from pathlib import Path

bad = []
for raw in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    line = raw.split("#", 1)[0].strip()
    if not line:
        continue
    name, wanted = line.split("==")
    try:
        have = metadata.version(name)
    except metadata.PackageNotFoundError:
        have = "chybí"
    if have != wanted:
        bad.append(f"{name}: {have}, požadováno {wanted}")
if bad:
    print("check: nástroje neodpovídají requirements-dev.txt:", *bad, sep="\n  ", file=sys.stderr)
    print("  python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt",
          file=sys.stderr)
    sys.exit(1)
PY
}

main() {
  local root="${repo_root}"
  if [[ "${1:-}" == "--root" ]]; then
    root="$2"
    shift 2
  fi
  local -a steps=("$@")
  ((${#steps[@]})) || steps=("${ALL_STEPS[@]}")
  local venv="${CHECK_VENV:-${repo_root}/.venv}"
  if [[ -x "${venv}/bin/python" ]]; then
    PATH="${venv}/bin:${PATH}"
  fi
  cd -- "${root}"
  local step versions_checked=0
  for step in "${steps[@]}"; do
    case "${step}" in
      shellcheck) ;;
      ruff | mypy | pylint | suppressions | unit)
        ((versions_checked)) || check_versions
        versions_checked=1
        ;;
      *)
        echo "check: unknown step ${step} (${ALL_STEPS[*]})" >&2
        return 2
        ;;
    esac
    echo "check: ${step}" >&2
    "step_${step}"
  done
}

main "$@"
