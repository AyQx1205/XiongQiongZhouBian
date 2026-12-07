"""依赖清单一致性：`requirements*.txt` 必须与 `pyproject.toml` 完全同步。

两套清单曾经分叉过（fastapi 下限 0.115 vs 0.135、redis 少一个 `[asyncio]`
extra），本机装出什么取决于哪份文件先被 `pip install`。这个测试把「两份
清单」变成「一份事实」，CI 与本地安装的结果因此可复现。
"""

import tomllib
from pathlib import Path

from packaging.requirements import Requirement

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _dependency_key(spec: str) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """归一化成 (包名, extras, 版本约束)，忽略书写顺序与空格。"""
    requirement = Requirement(spec)
    return (
        requirement.name.lower(),
        tuple(sorted(requirement.extras)),
        tuple(sorted(str(item) for item in requirement.specifier)),
    )


def _read_requirements(path: Path) -> list[str]:
    specs: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        specs.append(line)
    return specs


def test_runtime_requirements_match_pyproject() -> None:
    project = tomllib.loads((BACKEND_DIR / "pyproject.toml").read_text("utf-8"))

    declared = {_dependency_key(spec) for spec in project["project"]["dependencies"]}
    installed = {
        _dependency_key(spec)
        for spec in _read_requirements(BACKEND_DIR / "requirements.txt")
    }

    assert installed == declared, (
        "requirements.txt 与 pyproject.toml 的 [project].dependencies 不一致：\n"
        f"仅在 requirements: {installed - declared}\n"
        f"仅在 pyproject:    {declared - installed}"
    )


def test_dev_requirements_match_pyproject() -> None:
    project = tomllib.loads((BACKEND_DIR / "pyproject.toml").read_text("utf-8"))

    declared = {_dependency_key(spec) for spec in project["dependency-groups"]["dev"]}
    installed = {
        _dependency_key(spec)
        for spec in _read_requirements(BACKEND_DIR / "requirements-dev.txt")
    }

    assert installed == declared, (
        "requirements-dev.txt 与 pyproject.toml 的 dev 组不一致：\n"
        f"仅在 requirements-dev: {installed - declared}\n"
        f"仅在 pyproject:        {declared - installed}"
    )
