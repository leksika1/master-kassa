import re
import tomllib
from pathlib import Path


def test_container_and_ci_use_audited_exact_production_pins():
    root = Path(__file__).resolve().parents[2]
    lock = (root / "requirements.lock").read_text(encoding="utf-8")
    pins = {}
    for line in lock.splitlines():
        if line.strip() and not line.startswith("#"):
            match = re.fullmatch(r"([\w.-]+)==([\w.!+-]+)(?:\s*;\s*.+)?", line)
            assert match, line
            name, version = match.groups()
            assert name not in pins
            pins[name] = version
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = (
        *project["project"]["dependencies"], *project["project"]["optional-dependencies"]["stt-local"],
        *project["build-system"]["requires"], "pip",
    )
    assert {re.match(r"[\w.-]+", spec)[0].lower() for spec in requirements} <= pins.keys()
    for name, minimum in {"mcp": (1, 30, 0), "aiohttp": (3, 14, 3), "pillow": (13, 0, 0), "pip": (26, 1)}.items():
        assert tuple(map(int, pins[name].split("."))) >= minimum
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    ci = (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "-r requirements.lock" in dockerfile and "requirements.lock" in ci
    assert ".[stt-local]" in dockerfile
    assert "pip-audit" in ci and "pip list --format=freeze" in ci
