"""uv draws a box gutter around long diagnostics; PM's messages must not inherit the wrap.

uv 0.13 wraps a long package spec inside the backticks it quotes it in, so a bare
``found.group(1)`` carries a newline and a ``│`` glyph into the user-facing sentence
("downloading slowwheel @\\n  │ http://… kept timing out").  uv also wraps prose, so a
retry marker such as "failed to connect to" can straddle two lines — and then a
connection-refused fetch looks like a permanent failure and is never retried.
"""

from __future__ import annotations

from pm.environment import download_timed_out, git_fetch_failure

_WRAPPED = (
    "failed to download `slowwheel @\n"
    "  \u2502 http://127.0.0.1:58675/slowwheel-1.0-py3-none-any.whl` due to network timeout"
)

# Verbatim shape of `uv lock` against a repository whose host refuses the connection:
# the diagnostic box wraps "Failed to connect to" across two lines.
_GIT_REFUSED = (
    "  \u00d7 Failed to download and build `psutil @ git+http://127.0.0.1:9/psutil.git`\n"
    "  \u251c\u2500\u25b6 Git operation failed\n"
    "  \u251c\u2500\u25b6 failed to clone into:\n"
    "  \u2502   C:\\uv\\cache\\git-v0\\db\\5bf4108a9c95811d\n"
    "  \u2570\u2500\u25b6 process didn't exit successfully:\n"
    "      `git.exe\n"
    "      fetch --force --update-head-ok 'http://127.0.0.1:9/psutil.git'\n"
    "      '+HEAD:refs/remotes/origin/HEAD'` (exit code: 128)\n"
    "      --- stderr\n"
    "      fatal: unable to access 'http://127.0.0.1:9/psutil.git/': Failed to\n"
    "      connect to 127.0.0.1:9 after 1 ms: Could not connect to server"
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


def test_a_wrapped_connection_refusal_is_retried() -> None:
    """The marker is what makes the fetch retryable; the wrap must not hide it."""
    assert git_fetch_failure(_GIT_REFUSED) == "http://127.0.0.1:9/psutil.git"


def test_a_missing_repository_is_still_permanent() -> None:
    missing = _GIT_REFUSED.replace("Could not connect to server", "repository not found")
    assert git_fetch_failure(missing) is None
