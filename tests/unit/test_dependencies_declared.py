"""F5: orjson was declared but never used, and carries open advisories."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_orjson_not_declared() -> None:
    assert "orjson" not in (ROOT / "pyproject.toml").read_text()
    assert "orjson" not in (ROOT / "Dockerfile").read_text()


def test_nothing_in_app_or_cli_imports_orjson() -> None:
    pat = re.compile(r"\b(import|from)\s+orjson\b|ORJSONResponse")
    offenders = [
        str(p.relative_to(ROOT))
        for d in ("app", "plynth_cli")
        for p in (ROOT / d).rglob("*.py")
        if pat.search(p.read_text())
    ]
    assert offenders == []
