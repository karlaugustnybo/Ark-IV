"""Per-stage code and environment fingerprints (identity note §1.3).

A stage's code is the static import closure of its declared entry modules,
hashed per module from the AST, so comments and formatting do not invalidate
and a staleness explanation can name the module that changed. Code reached
without an import (subprocess entry points, non-Python files) must be declared
by the stage; `dynamic_module_references` lets a test find undeclared ones.
"""

from __future__ import annotations

import ast
import hashlib
import platform
import re
import sys
from functools import lru_cache
from importlib import metadata
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
# In-repository packages whose modules count as stage code.
CODE_PACKAGES = ("ark_pipeline", "backend", "scripts")
_REQUIREMENT_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def module_path(name: str, root: Path = REPOSITORY_ROOT) -> Path | None:
    base = root.joinpath(*name.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def module_hash(path: Path) -> str:
    """Hash of the parsed module: stable under comments, blank lines and formatting."""
    return hashlib.sha256(ast.dump(_parse(path)).encode("utf-8")).hexdigest()


def _imports(path: Path, name: str) -> set[str]:
    """Absolute module names a file may import, including lazy nested imports."""
    package = name if path.name == "__init__.py" else name.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(_parse(path)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = package.split(".")[: len(package.split(".")) - node.level + 1] if package else []
                base = ".".join([*parent, base] if base else parent)
            if base:
                found.add(base)
                # `from package import submodule` imports a module, not a name.
                found.update(f"{base}.{alias.name}" for alias in node.names if alias.name != "*")
    return found


def import_closure(entry_modules: tuple[str, ...] | list[str], root: Path = REPOSITORY_ROOT,
                   packages: tuple[str, ...] = CODE_PACKAGES) -> tuple[dict[str, str], set[str]]:
    """Return ({repository-relative module path: AST hash}, third-party top-level names).

    Every ancestor package `__init__` is included because importing a module
    executes it. An entry module that does not resolve is an error: a renamed
    stage must not silently lose its fingerprint.
    """
    pending = list(entry_modules)
    seen: dict[str, Path] = {}
    external: set[str] = set()
    for entry in entry_modules:
        if module_path(entry, root) is None:
            raise ValueError(f"Stage entry module not found: {entry}")
    while pending:
        name = pending.pop()
        top = name.split(".")[0]
        if top not in packages:
            if top not in sys.stdlib_module_names:
                external.add(top)
            continue
        parts = name.split(".")
        for depth in range(1, len(parts) + 1):
            candidate = ".".join(parts[:depth])
            path = module_path(candidate, root)
            if path is None or candidate in seen:
                continue
            seen[candidate] = path
            pending.extend(_imports(path, candidate))
    code = {path.relative_to(root).as_posix(): module_hash(path) for path in seen.values()}
    return dict(sorted(code.items())), external


def file_code(paths: tuple[str, ...] | list[str], root: Path = REPOSITORY_ROOT) -> dict[str, str]:
    """Byte hashes of declared non-Python files that act as code (recipes, SQL)."""
    return {relative: hashlib.sha256((root / relative).read_bytes()).hexdigest() for relative in sorted(paths)}


@lru_cache(maxsize=1)
def _distributions_by_module() -> dict[str, list[str]]:
    return dict(metadata.packages_distributions())


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def environment(external_modules: set[str]) -> dict:
    """Python, machine and the versions of every distribution the closure needs.

    Not the whole lockfile: the API server shares the dependency list, and a
    web-framework bump must not rerun coverage. OS and architecture are part of
    identity because bitwise-equal geometry across architectures is not shown.
    """
    pending = sorted({_normalize(dist) for module in external_modules
                      for dist in _distributions_by_module().get(module, [])})
    dists: dict[str, str] = {}
    while pending:
        name = pending.pop()
        if name in dists:
            continue
        try:
            distribution = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue  # optional or marker-excluded requirement that is not installed
        dists[name] = distribution.version
        for requirement in distribution.requires or []:
            if "extra ==" in requirement:
                continue
            match = _REQUIREMENT_NAME.match(requirement)
            if match:
                pending.append(_normalize(match.group(1)))
    return {"python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "machine": f"{platform.machine()}-{platform.system().lower()}",
            "dists": dict(sorted(dists.items()))}


def dynamic_module_references(path: Path, root: Path = REPOSITORY_ROOT,
                              packages: tuple[str, ...] = CODE_PACKAGES) -> set[str]:
    """In-repository modules a file names in string literals (`-m pkg.mod`, script paths).

    These run code without an import, so the import closure cannot see them.
    """
    found: set[str] = set()
    for node in ast.walk(_parse(path)):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        value = node.value.strip()
        if value.endswith(".py") and "/" in value:
            value = value[:-3].replace("/", ".")
        if value.split(".")[0] in packages and re.fullmatch(r"[A-Za-z_][\w.]*", value) and "." in value:
            if module_path(value, root) is not None:
                found.add(value)
    return found
