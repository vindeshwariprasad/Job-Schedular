"""Static checks on the Alembic migration graph (no database needed).

These catch broken revision chains in plain ``pytest`` runs, before CI
ever tries ``alembic upgrade head`` against a real database:

* exactly one head (two heads make ``upgrade head`` fail at deploy time)
* no revision ID declared by more than one file (Alembic silently keeps
  only one of them, which is how two heads appeared previously)
* every ``down_revision`` points at a revision that exists
* exactly one base (root) revision
"""

import ast
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "app" / "db" / "migrations"
VERSIONS_DIR = MIGRATIONS_DIR / "versions"


def _read_revision_ids() -> dict[Path, tuple[str, str | tuple | None]]:
    """Parse ``revision`` / ``down_revision`` from each migration file's AST.

    Parsing (instead of importing) sees every file, even when two declare
    the same ID, and never runs migration code.
    """
    found: dict[Path, tuple[str, str | tuple | None]] = {}
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        values: dict[str, object] = {}
        for node in tree.body:
            target = None
            value = None
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign):
                target, value = node.target, node.value
            if isinstance(target, ast.Name) and target.id in ("revision", "down_revision") and value is not None:
                values[target.id] = ast.literal_eval(value)
        assert "revision" in values, f"{path.name} does not declare a revision"
        found[path] = (values["revision"], values.get("down_revision"))
    return found


@pytest.fixture(scope="module")
def script() -> ScriptDirectory:
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    return ScriptDirectory.from_config(cfg)


def test_migration_files_exist():
    assert _read_revision_ids(), "no migration files found"


def test_revision_ids_are_unique():
    seen: dict[str, Path] = {}
    duplicates = []
    for path, (rev, _) in _read_revision_ids().items():
        if rev in seen:
            duplicates.append(f"{rev}: {seen[rev].name} and {path.name}")
        seen[rev] = path
    assert not duplicates, "duplicate revision IDs: " + "; ".join(duplicates)


def test_every_down_revision_exists():
    revisions = _read_revision_ids()
    known = {rev for rev, _ in revisions.values()}
    missing = []
    for path, (_, down) in revisions.items():
        parents = down if isinstance(down, tuple) else (down,)
        missing.extend(f"{path.name} -> {p}" for p in parents if p is not None and p not in known)
    assert not missing, "down_revision points to unknown revision: " + "; ".join(missing)


def test_single_base():
    bases = [path.name for path, (_, down) in _read_revision_ids().items() if down is None]
    assert len(bases) == 1, f"expected exactly one base migration, found {bases}"


def test_single_head(script: ScriptDirectory):
    heads = script.get_heads()
    assert len(heads) == 1, f"expected exactly one head, found {heads}; merge them with 'alembic merge'"


def test_chain_is_walkable_from_head_to_base(script: ScriptDirectory):
    walked = [rev.revision for rev in script.walk_revisions()]
    assert len(walked) == len(_read_revision_ids())
