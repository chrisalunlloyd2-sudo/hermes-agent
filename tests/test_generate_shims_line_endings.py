"""The shim generator's check must not fail on a Windows checkout's line endings.

`generate_shims.py --check` compares the committed files with what the generator
would write. Git normalises text to LF in the repository and the generator writes
LF, but a Windows checkout with `core.autocrlf` (or a file an editor re-saved)
holds CRLF — so a tree that is committed clean compared unequal and the lefthook
`move shims` gate failed every commit with no real difference to fix.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "move" / "generate_shims.py"


def _load():
    spec = importlib.util.spec_from_file_location("generate_shims_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def shims():
    return _load()


def test_identical_bytes_match(shims):
    assert shims._same_bytes(b"a\nb\n", b"a\nb\n")


def test_crlf_checkout_matches_lf_generated(shims):
    assert shims._same_bytes(b"a\r\nb\r\n", b"a\nb\n")
    assert shims._same_bytes(b"a\nb\n", b"a\r\nb\r\n")


def test_real_text_difference_still_fails(shims):
    assert not shims._same_bytes(b"a\r\nb\r\n", b"a\nc\n")


def test_extra_line_still_fails(shims):
    assert not shims._same_bytes(b"a\r\nb\r\n\r\n", b"a\nb\n")


def test_binary_payload_compares_exactly(shims):
    # A byte copy of a moved file is generated too; a CRLF rewrite of binary
    # data is a real difference and must not be normalised away.
    assert not shims._same_bytes(b"\x00a\r\n", b"\x00a\n")
    assert shims._same_bytes(b"\x00a\n", b"\x00a\n")


def test_attributes_file_is_checked_with_the_same_rule(shims):
    # The gate that failed was `.gitattributes` itself: it is generated, so it
    # must compare with the same normalisation as the shims.
    generated = shims.attributes(["some/shim.py"])
    assert shims._same_bytes(generated.replace(b"\n", b"\r\n"), generated)
