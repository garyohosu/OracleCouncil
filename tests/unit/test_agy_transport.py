from types import SimpleNamespace

import pytest

from oracle_council.adapters.agy import (
    AgyAdapter,
    _WINDOWS_SAFE_COMMAND_LINE_LIMIT,
    _command_line_utf16_units,
)
from oracle_council.models import AgentFailure, AgentRequest


def _file_not_found(winerror):
    exc = FileNotFoundError(2, "The system cannot find the file specified")
    if winerror is not None:
        exc.winerror = winerror
    return exc


def _cmd_for(prompt: str, model: str | None = None) -> list[str]:
    """Mirrors AgyAdapter.execute()'s cmd construction exactly, for tests
    that need to reason about the real command line independently of
    _build_prompt's schema-hint boilerplate."""
    cmd = ["agy", "--print", prompt]
    if model:
        cmd.extend(["--model", model])
    cmd.append("--dangerously-skip-permissions")
    return cmd


def _prompt_for_total_units(target_units: int, model: str | None = None) -> str:
    """Binary-searches a plain-ASCII (no spaces/quotes, so list2cmdline never
    needs to quote it) prompt whose resulting command line is exactly
    `target_units` UTF-16 code units -- lets boundary tests assert on an
    exact limit rather than an approximate one."""
    lo, hi = 0, target_units + 10
    while lo < hi:
        mid = (lo + hi) // 2
        if _command_line_utf16_units(_cmd_for("a" * mid, model)) < target_units:
            lo = mid + 1
        else:
            hi = mid
    prompt = "a" * lo
    assert _command_line_utf16_units(_cmd_for(prompt, model)) == target_units
    return prompt


def test_agy_reclassifies_winerror_206_as_execution_error_not_command_not_found(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            return SimpleNamespace(returncode=0, stdout="1.1.6", stderr="")
        raise _file_not_found(206)

    monkeypatch.setattr("oracle_council.adapters.agy.subprocess.run", fake_run)
    request = AgentRequest("run-1", "exec-1", "criticize", {"question": "q"})

    with pytest.raises(AgentFailure) as excinfo:
        AgyAdapter("agy-test").execute(request)

    # winerror=206 ("filename or extension is too long") is Windows'
    # CreateProcess signal that the argv was too long, not that agy is
    # missing -- must not be reported as COMMAND_NOT_FOUND.
    assert excinfo.value.error_code == "EXECUTION_ERROR"
    assert excinfo.value.public_summary == "criticize process could not be started."


def test_agy_keeps_command_not_found_for_genuinely_missing_binary(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            return SimpleNamespace(returncode=0, stdout="1.1.6", stderr="")
        raise _file_not_found(2)  # ERROR_FILE_NOT_FOUND: genuinely absent

    monkeypatch.setattr("oracle_council.adapters.agy.subprocess.run", fake_run)
    request = AgentRequest("run-1", "exec-1", "respond", {"question": "q"})

    with pytest.raises(AgentFailure) as excinfo:
        AgyAdapter("agy-test").execute(request)

    assert excinfo.value.error_code == "COMMAND_NOT_FOUND"


def test_agy_keeps_command_not_found_when_winerror_is_absent(monkeypatch):
    # POSIX FileNotFoundError has no `winerror` attribute at all; the
    # reclassification must not misfire there (getattr(..., None) guards it).
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            return SimpleNamespace(returncode=0, stdout="1.1.6", stderr="")
        raise _file_not_found(None)

    monkeypatch.setattr("oracle_council.adapters.agy.subprocess.run", fake_run)
    request = AgentRequest("run-1", "exec-1", "respond", {"question": "q"})

    with pytest.raises(AgentFailure) as excinfo:
        AgyAdapter("agy-test").execute(request)

    assert excinfo.value.error_code == "COMMAND_NOT_FOUND"


def test_agy_execution_error_summary_does_not_leak_prompt_on_winerror_206(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            return SimpleNamespace(returncode=0, stdout="1.1.6", stderr="")
        raise _file_not_found(206)

    monkeypatch.setattr("oracle_council.adapters.agy.subprocess.run", fake_run)
    request = AgentRequest("run-1", "exec-1", "criticize", {"question": "SECRET-MARKER-123"})

    with pytest.raises(AgentFailure) as excinfo:
        AgyAdapter("agy-test").execute(request)

    assert "SECRET-MARKER" not in (excinfo.value.public_summary or "")


# ---------------------------------------------------------------------------
# _command_line_utf16_units: direct unit tests on the length calculation
# ---------------------------------------------------------------------------

def test_command_line_utf16_units_accounts_for_quoting_overhead():
    # A prompt containing a space forces subprocess.list2cmdline() to wrap
    # it in quotes; the measured length must reflect that, not just
    # len(prompt) plus the fixed flags.
    plain = _command_line_utf16_units(_cmd_for("a" * 100))
    with_space = _command_line_utf16_units(_cmd_for("a" * 99 + " "))
    assert with_space > plain  # the added quote characters must be counted


def test_command_line_utf16_units_handles_quotes_backslashes_and_newlines():
    tricky = 'value with "quotes", a \\backslash\\ and\na newline'
    units = _command_line_utf16_units(_cmd_for(tricky))
    assert units > 0
    # Escaping a quote/backslash costs extra characters in the real command
    # line, so this must measure strictly more than the raw prompt length.
    assert units > len(tricky)


def test_command_line_utf16_units_counts_japanese_by_utf16_length():
    prompt = "日本語のテストプロンプトです。" * 50
    cmd = _cmd_for(prompt)
    units = _command_line_utf16_units(cmd)
    # No quoting is needed (no spaces/quotes in this text), so the only
    # overhead beyond the raw UTF-16 length is the fixed flags/spaces.
    expected_min = len(prompt.encode("utf-16-le")) // 2
    assert units >= expected_min


def test_command_line_utf16_units_counts_surrogate_pairs_as_two_units():
    # U+1F389 (party popper emoji) is outside the Basic Multilingual Plane:
    # one Python `str` character, but two UTF-16 code units. A naive
    # len(prompt)-based check would undercount it.
    emoji_prompt = "\U0001F389" * 1000
    units = _command_line_utf16_units(_cmd_for(emoji_prompt))
    assert units >= 2000  # 2 UTF-16 units each, not 1
    assert units > len(emoji_prompt)


# ---------------------------------------------------------------------------
# AgyAdapter.execute(): pre-flight PROMPT_TOO_LARGE integration behaviour
# ---------------------------------------------------------------------------

def test_agy_short_prompt_still_executes_normally(monkeypatch):
    monkeypatch.setattr("oracle_council.adapters.agy.os.name", "nt")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            return SimpleNamespace(returncode=0, stdout="1.1.6", stderr="")
        return SimpleNamespace(returncode=0, stdout='{"critique": "ok"}', stderr="")

    monkeypatch.setattr("oracle_council.adapters.agy.subprocess.run", fake_run)
    request = AgentRequest("run-1", "exec-1", "criticize", {"question": "a short question"})

    result = AgyAdapter("agy-test").execute(request)

    assert result.output["critique"] == "ok"
    assert len(calls) == 2  # probe + the actual call -- subprocess.run WAS invoked


def test_agy_oversized_prompt_skips_process_launch_entirely(monkeypatch):
    monkeypatch.setattr("oracle_council.adapters.agy.os.name", "nt")
    huge_prompt = "x" * 50_000
    monkeypatch.setattr("oracle_council.adapters.agy._build_prompt", lambda *a, **k: huge_prompt)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="1.1.6", stderr="")

    monkeypatch.setattr("oracle_council.adapters.agy.subprocess.run", fake_run)
    request = AgentRequest("run-1", "exec-1", "criticize", {"question": "irrelevant"})

    with pytest.raises(AgentFailure) as excinfo:
        AgyAdapter("agy-test").execute(request)

    assert excinfo.value.error_code == "PROMPT_TOO_LARGE"
    assert len(calls) == 1  # only the --version probe ran; the real call never launched
    assert "process was not started" in (excinfo.value.public_summary or "")


def test_agy_prompt_exceeding_limit_message_excludes_prompt_text(monkeypatch):
    monkeypatch.setattr("oracle_council.adapters.agy.os.name", "nt")
    huge_prompt = "SECRET-MARKER-" + "x" * 50_000
    monkeypatch.setattr("oracle_council.adapters.agy._build_prompt", lambda *a, **k: huge_prompt)
    monkeypatch.setattr(
        "oracle_council.adapters.agy.subprocess.run",
        lambda cmd, **kwargs: SimpleNamespace(returncode=0, stdout="1.1.6", stderr=""),
    )
    request = AgentRequest("run-1", "exec-1", "criticize", {"question": "irrelevant"})

    with pytest.raises(AgentFailure) as excinfo:
        AgyAdapter("agy-test").execute(request)

    assert excinfo.value.error_code == "PROMPT_TOO_LARGE"
    assert "SECRET-MARKER" not in str(excinfo.value)
    assert "SECRET-MARKER" not in (excinfo.value.public_summary or "")


def test_agy_prompt_at_exact_safe_limit_still_executes(monkeypatch):
    monkeypatch.setattr("oracle_council.adapters.agy.os.name", "nt")
    prompt = _prompt_for_total_units(_WINDOWS_SAFE_COMMAND_LINE_LIMIT)
    monkeypatch.setattr("oracle_council.adapters.agy._build_prompt", lambda *a, **k: prompt)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            return SimpleNamespace(returncode=0, stdout="1.1.6", stderr="")
        return SimpleNamespace(returncode=0, stdout='{"critique": "ok"}', stderr="")

    monkeypatch.setattr("oracle_council.adapters.agy.subprocess.run", fake_run)
    request = AgentRequest("run-1", "exec-1", "criticize", {"question": "q"})

    # A command line exactly at the safe limit is still allowed (the check
    # is `> limit`, not `>= limit`): the configured limit already includes
    # a safety margin below Windows' real ~32,767-unit ceiling.
    result = AgyAdapter("agy-test").execute(request)

    assert result.output["critique"] == "ok"
    assert len(calls) == 2


def test_agy_prompt_one_unit_over_safe_limit_skips(monkeypatch):
    monkeypatch.setattr("oracle_council.adapters.agy.os.name", "nt")
    prompt = _prompt_for_total_units(_WINDOWS_SAFE_COMMAND_LINE_LIMIT + 1)
    monkeypatch.setattr("oracle_council.adapters.agy._build_prompt", lambda *a, **k: prompt)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="1.1.6", stderr="")

    monkeypatch.setattr("oracle_council.adapters.agy.subprocess.run", fake_run)
    request = AgentRequest("run-1", "exec-1", "criticize", {"question": "q"})

    with pytest.raises(AgentFailure) as excinfo:
        AgyAdapter("agy-test").execute(request)

    assert excinfo.value.error_code == "PROMPT_TOO_LARGE"
    assert len(calls) == 1  # only probe ran


def test_agy_posix_does_not_apply_windows_command_line_limit(monkeypatch):
    monkeypatch.setattr("oracle_council.adapters.agy.os.name", "posix")
    huge_prompt = "x" * 50_000  # well past _WINDOWS_SAFE_COMMAND_LINE_LIMIT
    monkeypatch.setattr("oracle_council.adapters.agy._build_prompt", lambda *a, **k: huge_prompt)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            return SimpleNamespace(returncode=0, stdout="1.1.6", stderr="")
        return SimpleNamespace(returncode=0, stdout='{"critique": "ok"}', stderr="")

    monkeypatch.setattr("oracle_council.adapters.agy.subprocess.run", fake_run)
    request = AgentRequest("run-1", "exec-1", "criticize", {"question": "q"})

    result = AgyAdapter("agy-test").execute(request)

    assert result.output["critique"] == "ok"
    assert len(calls) == 2  # the Windows-specific pre-flight check did not fire on POSIX
