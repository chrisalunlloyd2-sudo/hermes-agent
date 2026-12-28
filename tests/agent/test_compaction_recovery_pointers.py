"""Compaction recovery pointers (summary footer, demoted-tail stub) name a session_search call that
reaches the compacted rows."""


class TestRecoveryFooterRoleScope:
    """Recovery pointers must include tool output.

    Search defaults to user/assistant rows, so the tool demotion path needs a
    tool-only search while the general footer needs all roles and full result
    hydration.
    """

    def test_recovery_footer_searches_all_roles_with_full_detail(self):
        from agent.context_compressor import _build_recovery_footer

        footer = _build_recovery_footer("sess-123", region_len=10)
        assert (
            "session_search(query='<keywords>', session_id='sess-123', "
            "role_filter='user,assistant,tool', detail='full')"
        ) in footer

    def test_recovery_footer_empty_without_session(self):
        from agent.context_compressor import _build_recovery_footer

        assert _build_recovery_footer("", region_len=10) == ""

    def test_lean_recovery_stub_searches_tool_output_with_full_detail(self):
        from agent.context_compressor_tail import _lean_recovery_stub

        stub = _lean_recovery_stub("web_extract", 2500, "sess-123")
        assert (
            "session_search(query=..., session_id='sess-123', role_filter='tool', detail='full')"
        ) in stub


class TestDemotedStubKeepsAPreview:
    """A demoted result keeps its head: a bare pointer costs a recovery round-trip
    for information the model had already read, while the preview is a fraction of
    a percent of the window."""

    def test_preview_is_single_line_and_short(self):
        from agent.context_compressor_tail import _lean_stub_preview

        preview = _lean_stub_preview("line one\n\tline two\r\n" + "x" * 5_000)
        assert "\n" not in preview and "\t" not in preview
        assert preview.endswith("…")
        assert len(preview) <= 241

    def test_preview_keeps_short_output_whole(self):
        from agent.context_compressor_tail import _lean_stub_preview

        assert _lean_stub_preview("  a b \n c  ") == "a b c"
        assert _lean_stub_preview("") == ""

    def test_stub_still_reads_as_demoted_and_under_the_floor(self):
        from agent.context_compressor_tail import _lean_recovery_stub, _lean_stub_preview, is_demoted_stub

        content = "FAILED tests/x.py::t - assert 1 == 2\n" + "trace\n" * 400
        stub = _lean_recovery_stub("terminal", len(content), "sess-9", _lean_stub_preview(content))
        assert stub.startswith("[terminal output demoted at compaction — ")
        assert "FAILED tests/x.py::t" in stub
        assert is_demoted_stub(stub)

    def test_demote_carries_the_preview(self):
        from agent.context_compressor_tail import demote_stale_tail_tools

        messages = [{"role": "tool", "tool_name": "terminal", "tool_call_id": "c1",
                     "content": "cmd: pytest -q\n" + "z" * 4_000}]
        for _ in range(8):  # more rounds than the protected window keeps
            messages.append({"role": "assistant", "content": "step"})
            messages.append({"role": "tool", "tool_name": "terminal", "tool_call_id": "c2", "content": "ok"})
        out, demoted = demote_stale_tail_tools(messages, tail_start=0, session_id="sess-1")
        assert demoted == 1
        assert "Starts: cmd: pytest -q zzz" in out[0]["content"]
