"""Scope tests for scripts/check-windows-footguns.py.

The audit is only as good as its file selection, and its selection had two
holes that made a clean report meaningless:

* ``EXCLUDED_DIRS`` held a multi-segment entry (``apps/docs/out``) but is
  compared against single path components, so it excluded nothing and the
  checker walked the docs static export anyway.
* Any path passed explicitly from outside the repo crashed with
  ``ValueError: ... is not in the subpath of ...`` instead of being audited,
  which is exactly the case for auditing lane scripts living in C:/Viper.

These tests pin the fixed behaviour and keep the gate set honest.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-windows-footguns.py"


def _load_checker():
    spec = importlib.util.spec_from_file_location("check_windows_footguns_scope", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def checker():
    return _load_checker()


def test_multi_segment_exclusion_is_not_in_component_set(checker):
    """apps/docs/out must not be compared as a single path component."""
    assert "apps/docs/out" not in checker.EXCLUDED_DIRS
    assert "apps/docs/out" in checker.EXCLUDED_PATH_PREFIXES


@pytest.mark.parametrize(
    "rel, expected",
    [
        ("apps/docs/out/index.py", True),
        ("apps/docs/out", True),
        ("apps/docs/out_backup/keep.py", False),
        ("apps/docs/app/page.py", False),
        ("tools/results.py", False),
    ],
)
def test_excluded_relpath_matches_whole_segments(checker, rel, expected):
    assert checker._excluded_relpath(rel) is expected


def test_scan_accepts_a_file_outside_the_repo(checker, tmp_path):
    """An explicit path outside REPO_ROOT is audited, not a ValueError."""
    outside = tmp_path / "lane_thing.py"
    outside.write_text('open("x")  # no encoding\n', encoding="utf-8")

    assert checker.should_scan_file(outside) is True

    rc, output = checker._scan_and_format([outside], root=checker.REPO_ROOT)
    assert rc == 1, output
    assert "open() without encoding=" in output
    assert "lane_thing.py" in output


def test_gate_roots_are_explicit_and_skip_the_tests_tree(checker):
    """Scope is explicit roots, not blanket name exclusion.

    tests/ holds deliberately bad fixtures, so the product gate must never
    *name* it -- and every root it does name must exist (a stale root silently
    audits nothing).
    """
    roots = [r.rstrip("/") for r in checker.ALL_ROOTS]
    assert "tests" not in roots
    for rel in roots:
        assert (checker.REPO_ROOT / rel).is_dir(), f"stale ALL_ROOTS entry: {rel}"


@pytest.mark.parametrize(
    "line, expected",
    [
        # First argument is itself a call: the mode literal is past a ')'.
        ('lock_fd = open(_jobs_lock_file(), "a+", encoding="utf-8")', "a+"),
        ('open(os.path.join(STATE, repo + ".json"), "w", encoding="utf-8")', "w"),
        ('open(os.path.join(d, name), "wb")', "wb"),
        ('with open(p, "w", encoding="utf-8", newline="\\n") as f:', "w"),
        ('fh = open(path, mode="r", encoding="utf-8")', "r"),
        ('data = Path(p).open("rb")', "rb"),
        ('raw = (d / "ticker_last_error").read_text(encoding="utf-8-sig")', None),
    ],
)
def test_extract_mode_sees_through_nested_first_arguments(checker, line, expected):
    assert checker._extract_mode(line) == expected


def test_bom_writing_append_is_reported(checker, tmp_path):
    """open(..., "a+", encoding="utf-8-sig") emits a BOM: it is a write."""
    hit = tmp_path / "writer.py"
    hit.write_text(
        'handle = open(os.path.join(root, "lock"), "a+", encoding="utf-8-sig")\n',
        encoding="utf-8",
    )
    rc, output = checker._scan_and_format([hit], root=checker.REPO_ROOT)
    assert rc == 1, output
    assert "emits a BOM" in output
    assert "writer.py:1:" in output


def test_plain_utf8_read_is_not_reported_as_a_write(checker):
    """A BOM-tolerant read must stay silent -- only writes may not emit a BOM."""
    assert checker._is_write_shaped('open(p, "a+", encoding="utf-8-sig")') is True
    assert checker._is_write_shaped('open(p, "r", encoding="utf-8-sig")') is False
