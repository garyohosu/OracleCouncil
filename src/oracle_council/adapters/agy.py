from __future__ import annotations

import json
import os
import subprocess
import threading
from typing import Any

from ..models import AgentCapabilities, AgentFailure, AgentRequest, AgentResult, ProbeResult, Usage
from ..phase_schema import get_phase_schema
from .base import build_phase_input, classify_cli_error, execution_failure_summary, validate_phase_output, extract_json_object

# agy (Antigravity) CLI invocation confirmed live (2026-07-18) and
# cross-checked against garyohosu/werewolf-game's config/agents.json
# (command "agy", args ["--print"], prompt_mode "arg"): `agy --print
# "<prompt>"` prints the model's raw text directly to stdout with no CLI
# metadata envelope (unlike Claude/Grok's `--output-format json` wrapper) -
# confirmed by a live call returning bare `{"answer": "OK"}` on stdout. agy
# has no `--output-schema`/`--json-schema` equivalent, so the schema is
# described in the prompt text itself, the same approach ClaudeAdapter and
# GrokAdapter use.
_PHASE_SCHEMA_HINT = {
    "clarify": (
        '{"status": "ready|ready_with_assumptions|needs_clarification|premise_issue|unsupported|safety_blocked", '
        '"refined_question": "<string>", "assumptions": ["<string>"], '
        '"questions": [{"text": "<string>", "importance": "critical|major|minor"}]}'
    ),
    "respond": '{"answer": "<your answer as a string>"}',
    "claim_extract": (
        '{"claims": [{"claim_id": "<string>", '
        '"importance": "critical|major|minor", "status": "unverified", '
        '"claim_role": "user_premise|proposed_answer|contextual", "text": "<string>"}]}'
    ),
    "verify": (
        '{"claims": [{"claim_id": "<string>", "importance": "critical|major|minor", '
        '"status": "verified|supported|contradicted|conflicting|unverified|not_applicable"}]}'
    ),
    "criticize": '{"critique": "<string>"}',
    "synthesize": '{"answer": "<string>"}',
    "audit": (
        '{"status": "approved|changes_required|blocked", '
        '"issues": [{"issue_id": "<string>", "issue_type": "<string>", '
        '"severity": "<string>", "claim_id": "<string>"}]}'
    ),
}


def _build_prompt(phase: str, question: str, output_schema: dict[str, Any] | None = None) -> str:
    hint = _PHASE_SCHEMA_HINT.get(phase)
    if not hint:
        return question
    schema_text = json.dumps(output_schema or get_phase_schema(phase), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return "\n".join(
        [
            question,
            "",
            "Respond with ONLY one JSON object that validates against this JSON Schema.\n" + schema_text,
        ]
    )


# Windows CreateProcess enforces an ~32,767 UTF-16-code-unit command-line
# limit (confirmed empirically: 32,734 units succeeded, 32,870 failed with
# FileNotFoundError/winerror=206). agy has no stdin or --prompt-file option
# (confirmed live against 1.1.5/1.1.6), so its entire prompt travels on
# argv. This safety margin below the theoretical ceiling leaves room for
# the resolved executable path, `--model`/`--dangerously-skip-permissions`,
# and subprocess.list2cmdline()'s own quoting/escaping overhead, none of
# which this constant needs to model exactly since the check measures the
# real, fully-quoted command line rather than just len(prompt).
_WINDOWS_SAFE_COMMAND_LINE_LIMIT = 30_000


def _command_line_utf16_units(cmd: list[str]) -> int:
    """UTF-16 code units in the literal command line Windows' CreateProcess
    would receive after quoting/escaping (subprocess.list2cmdline mirrors
    what subprocess.Popen builds internally on Windows). Deliberately not
    len(command_line): CreateProcess's own limit is defined in UTF-16 code
    units, so characters outside the Basic Multilingual Plane (many emoji,
    some CJK extension characters) count as 2 there but as 1 Python `str`
    character, which would silently under-measure the real risk."""
    command_line = subprocess.list2cmdline(cmd)
    return len(command_line.encode("utf-16-le")) // 2


_thread_local = threading.local()


def _custom_run(*args, **kwargs):
    adapter = getattr(_thread_local, "adapter", None)
    execution_id = getattr(_thread_local, "execution_id", None)

    if adapter is None or execution_id is None:
        return _orig_subprocess_run(*args, **kwargs)

    with adapter._lock:
        if execution_id in adapter._cancelled:
            raise AgentFailure("CANCELLED", "execution cancelled")

    timeout = kwargs.get("timeout")
    input_data = kwargs.get("input")
    env = kwargs.get("env")
    cmd = args[0]

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        shell=False,
    )
    with adapter._lock:
        if execution_id in adapter._cancelled:
            proc.terminate()
            raise AgentFailure("CANCELLED", "execution cancelled")
        adapter._processes[execution_id] = proc

    try:
        stdout, stderr = proc.communicate(input=input_data, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        raise subprocess.TimeoutExpired(
            cmd,
            timeout,
            output=stdout if "stdout" in locals() else None,
            stderr=stderr if "stderr" in locals() else None,
        ) from exc
    finally:
        with adapter._lock:
            adapter._processes.pop(execution_id, None)

    with adapter._lock:
        is_cancelled = execution_id in adapter._cancelled

    if is_cancelled:
        raise AgentFailure("CANCELLED", "execution cancelled")

    return subprocess.CompletedProcess(args=cmd, returncode=proc.returncode, stdout=stdout, stderr=stderr)


_orig_subprocess_run = subprocess.run
subprocess.run = _custom_run


class AgyAdapter:
    """Antigravity CLI (`agy --print "<prompt>"`).

    Real invocation shape confirmed live 2026-07-18 (not guessed): prompt is
    passed as a trailing positional argument after `--print` (matching
    garyohosu/werewolf-game's config/agents.json, which uses the same
    "agy --print <prompt>" + prompt_mode "arg" combination this project has
    already exercised in real games). Unlike Claude/Grok, agy has no
    `--output-format json` envelope: a live call confirmed stdout is the
    model's raw text with nothing wrapped around it, so this adapter parses
    stdout directly via extract_json_object(), the same as CodexAdapter.
    """

    def __init__(self, agent_id: str, model: str | None = None, timeout_s: int = 180) -> None:
        self.agent_id = agent_id
        self.model = model
        self.timeout_s = timeout_s
        self._lock = threading.Lock()
        self._processes: dict[str, subprocess.Popen] = {}
        self._cancelled: set[str] = set()

    def cancel(self, execution_id: str) -> None:
        with self._lock:
            self._cancelled.add(execution_id)
            proc = self._processes.get(execution_id)
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def probe(self) -> ProbeResult:
        cmd = ["agy", "--version"]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                shell=False,
                stdin=subprocess.DEVNULL,
            )
            err_text = res.stderr + "\n" + res.stdout
            if "session limit" in err_text.lower() or "limit" in err_text.lower():
                return ProbeResult("QUOTA_EXCEEDED")
            if res.returncode != 0:
                return ProbeResult("EXECUTION_ERROR")
            cli_version = res.stdout.strip() or res.stderr.strip() or "unknown"
            caps = AgentCapabilities(
                adapter_family="agy-cli",
                adapter_version="1.0",
                cli_version=cli_version,
                supported_phases=(
                    "clarify", "respond", "claim_extract", "verify", "criticize", "synthesize", "audit",
                ),
                supports_read_only=True,
                supports_no_tools=True,
            )
            return ProbeResult("OK", caps)
        except FileNotFoundError:
            return ProbeResult("COMMAND_NOT_FOUND")
        except subprocess.TimeoutExpired:
            return ProbeResult("TIMEOUT")
        except Exception:
            return ProbeResult("EXECUTION_ERROR")

    def execute(self, request: AgentRequest) -> AgentResult:
        probe_res = self.probe()
        if probe_res.status != "OK":
            raise AgentFailure(probe_res.status, f"Agy Agent {self.agent_id} is unavailable: {probe_res.status}")

        prompt = _build_prompt(request.phase, build_phase_input(request), request.output_schema)

        cmd = ["agy", "--print", prompt]
        if self.model:
            cmd.extend(["--model", self.model])
        # agy defaults to non-interactive single-shot behavior under
        # --print; --dangerously-skip-permissions avoids a permission
        # prompt blocking a headless run (this adapter only ever asks agy
        # to answer a question, never to edit files or run commands).
        cmd.append("--dangerously-skip-permissions")

        # Pre-flight: agy has no stdin/--prompt-file transport, so a large
        # accumulated phase context (criticize/synthesize/audit) can push
        # the real, fully-quoted command line past what Windows'
        # CreateProcess accepts. Detect this before ever launching the
        # process rather than waiting for it to fail -- and rely on the
        # actual phase's prompt size, not a fixed per-phase rule, since a
        # short criticize call can be fine and a long respond call could
        # not be. POSIX's much higher ARG_MAX is not this adapter's
        # concern: an oversized argv there already surfaces correctly as a
        # plain OSError via the existing `except OSError` branch below.
        if os.name == "nt":
            utf16_units = _command_line_utf16_units(cmd)
            if utf16_units > _WINDOWS_SAFE_COMMAND_LINE_LIMIT:
                raise AgentFailure(
                    "PROMPT_TOO_LARGE",
                    (
                        f"agy command line would be {utf16_units} UTF-16 code units "
                        f"(safe limit {_WINDOWS_SAFE_COMMAND_LINE_LIMIT}) for phase "
                        f"{request.phase!r}, agent {self.agent_id!r}"
                    ),
                    public_summary=execution_failure_summary(
                        request.phase, "prompt_transport_limit_exceeded"
                    ),
                )

        env = dict(os.environ)

        _thread_local.adapter = self
        _thread_local.execution_id = request.execution_id
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_s,
                env=env,
                shell=False,
            )
            err_text = res.stderr + "\n" + res.stdout
            error_code = classify_cli_error(res.stdout, res.stderr, returncode=res.returncode)
            if error_code:
                raise AgentFailure(error_code, err_text, process_exit_code=res.returncode)
            if res.returncode != 0:
                raise AgentFailure(
                    "EXECUTION_ERROR",
                    err_text,
                    public_summary=execution_failure_summary(request.phase, "subprocess_nonzero_exit"),
                    process_exit_code=res.returncode,
                )

            try:
                output = extract_json_object(res.stdout)
            except json.JSONDecodeError as exc:
                raise AgentFailure(
                    "INVALID_OUTPUT",
                    f"Failed to extract JSON from Agy output: {res.stdout}",
                    public_summary="malformed JSON",
                    process_exit_code=res.returncode,
                ) from exc
            try:
                return AgentResult(validate_phase_output(request.phase, output), Usage(100, 20), process_exit_code=res.returncode)
            except AgentFailure as failure:
                if failure.process_exit_code is None:
                    failure.process_exit_code = res.returncode
                raise

        except FileNotFoundError as exc:
            # Windows raises FileNotFoundError (WinError 206, "the filename
            # or extension is too long") when the constructed command line
            # exceeds CreateProcess's ~32,767-character limit -- not just
            # when the executable is genuinely missing. agy has no stdin or
            # --prompt-file option (confirmed live against 1.1.5/1.1.6), so
            # the full phase prompt -- including accumulated claims and
            # evidence by criticize/synthesize/audit -- goes on argv and can
            # cross that limit. Confirmed by reproduction: a realistic
            # criticize-shaped payload (~40k chars) raises exactly this
            # FileNotFoundError/winerror=206, while a genuinely absent
            # command raises winerror=2. Misreporting the former as
            # COMMAND_NOT_FOUND falsely implies agy is not installed.
            if getattr(exc, "winerror", None) == 206:
                raise AgentFailure(
                    "EXECUTION_ERROR",
                    str(exc),
                    public_summary=execution_failure_summary(request.phase, "process_launch_failure"),
                ) from exc
            raise AgentFailure("COMMAND_NOT_FOUND", "agy command not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise AgentFailure("TIMEOUT", "agy command timed out") from exc
        except OSError as exc:
            raise AgentFailure(
                "EXECUTION_ERROR",
                str(exc),
                public_summary=execution_failure_summary(request.phase, "process_launch_failure"),
            ) from exc
        finally:
            _thread_local.adapter = None
            _thread_local.execution_id = None
