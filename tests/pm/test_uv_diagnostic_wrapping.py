"""uv draws a box gutter around long diagnostics; PM's messages must not inherit the wrap.

uv 0.13 wraps a long package spec inside the backticks it quotes it in, so a bare
``found.group(1)`` carries a newline and a ``│`` glyph into the user-facing sentence
("downloading slowwheel @\\n  │ http://… kept timing out").
"""

from __future__ import annotations

from pm.environment import download_timed_out

_WRAPPED = (
    "failed to download `slowwheel @\n"
    "  \u2502 http://127.0.0.1:58675/slowwheel-1.0-py3-none-any.whl` due to network timeout"
)


def test_wrapped_package_spec_is_unwrapped() -> None:
    assert (
        download_timed_out(_WRAPPED)
        == "slowwheel @ http://127.0.0.1:58675/slowwheel-1.0-py3-none-any.whl"
    )


def test_plain_package_spec_is_unchanged() -> None:
    plain = "failed to download `slowwheel-1.0-py3-none-any.whl` due to network timeout"
    assert download_timed_out(plain) == "slowwheel-1.0-py3-none-any.whl"


def test_unrelated_output_stays_unclassified() -> None:
    assert download_timed_out("Resolved 3 packages in 12ms") is None
