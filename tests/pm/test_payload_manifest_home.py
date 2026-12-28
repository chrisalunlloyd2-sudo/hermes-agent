"""A payload manifest is only read where the active home says the payload is.

A source checkout may sit inside the real installed home (``<home>/hermes-agent``), so the
sibling ``<home>/manifest.json`` probe reached the real install state from every test that
imported the launcher with a temporary ``HERMES_HOME``. A process that named another home
has said the manifest beside the tree is not its own; the in-tree manifest still counts,
because the Docker image assembles the payload in place.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pm.environments import _payload_manifest


MANIFEST = {
    "repo": "hermes-agent",
    "venv": "venv",
    "store": "store",
    "runtime": {"commands": {"hermes": "bin/hermes"}},
}


@pytest.fixture
def layout(tmp_path):
    home = tmp_path / "home"
    tree = home / "hermes-agent"
    tree.mkdir(parents=True)
    return home, tree


def _write(path: Path, manifest: dict) -> None:
    path.write_text(json.dumps(manifest), encoding="utf-8")


def test_sibling_manifest_is_ignored_when_hermes_home_is_elsewhere(layout, monkeypatch):
    home, tree = layout
    _write(home / "manifest.json", MANIFEST)
    other = home.parent / "other-home"
    other.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(other))

    assert _payload_manifest(tree) is None


def test_sibling_manifest_is_read_when_hermes_home_is_that_home(layout, monkeypatch):
    home, tree = layout
    _write(home / "manifest.json", MANIFEST)
    monkeypatch.setenv("HERMES_HOME", str(home))

    payload = _payload_manifest(tree)

    assert payload is not None
    assert payload[1] == home


def test_sibling_manifest_is_read_when_no_home_is_named(layout, monkeypatch):
    home, tree = layout
    _write(home / "manifest.json", MANIFEST)
    monkeypatch.delenv("HERMES_HOME", raising=False)

    assert _payload_manifest(tree) is not None


def test_in_tree_manifest_still_counts_under_a_foreign_home(layout, monkeypatch):
    home, tree = layout
    other = home.parent / "other-home"
    other.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(other))
    _write(tree / "manifest.json", {**MANIFEST, "repo": "."})

    payload = _payload_manifest(tree)

    assert payload is not None
    assert payload[1] == tree


def test_a_manifest_that_names_another_tree_is_not_a_payload(layout, monkeypatch):
    home, tree = layout
    monkeypatch.delenv("HERMES_HOME", raising=False)
    _write(home / "manifest.json", {**MANIFEST, "repo": "some-other-checkout"})

    assert _payload_manifest(tree) is None
