"""Enforce Home Assistant's line coverage rules against a pytest-cov run."""

from pathlib import Path

from coverage import Coverage

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "custom_components" / "thermia_genesis"
DATA_FILE = ROOT / ".coverage"


def main() -> None:
    """Require full config-flow coverage and more than 95% for every module."""
    if not DATA_FILE.is_file():
        raise SystemExit(f"Coverage data file not found: {DATA_FILE}")
    coverage = Coverage(data_file=str(DATA_FILE))
    coverage.load()
    sources = sorted(INTEGRATION.rglob("*.py"))
    if not sources:
        raise SystemExit(f"No source files found under {INTEGRATION}")
    failures = []
    for source in sources:
        _, statements, _, missing, _ = coverage.analysis2(str(source))
        if not statements:
            continue
        if (source.name == "config_flow.py" and missing) or (
            len(missing) * 100 >= len(statements) * 5
        ):
            requirement = "100%" if source.name == "config_flow.py" else ">95%"
            covered = 1 - len(missing) / len(statements)
            failures.append(f"{source}: {covered:.2%}, requires {requirement}")
    if failures:
        raise SystemExit("\n".join(failures))
    print("Coverage requirements met for every integration module.")


if __name__ == "__main__":
    main()
