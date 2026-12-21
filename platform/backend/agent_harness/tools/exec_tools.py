"""Allowlisted subprocess execution (`make` and read-only `git`) and rlimit helpers."""

import asyncio
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
from typing import Any

from models.booksim_git import get_user_booksim_lock

from .common import ToolContext, _build_safe_env, _err, _is_within, _resolve_path, _truncate_text

_SHELL_META_RE = re.compile(r"[;&|`><\n\r]|\$\(")
_SAFE_MAKE_TARGETS = frozenset({"all", "clean", "booksim"})
_SAFE_MAKE_FLAGS = frozenset({"-B", "-s", "-n", "--silent", "--always-make", "--dry-run"})
_SAFE_GIT_SUBCOMMANDS = frozenset({"status", "diff", "log", "branch", "show"})
_BLOCKED_GIT_FLAGS = (
    "--output",
    "--ext-diff",
    "--textconv",
    "--exec",
    "-c",
    "--git-dir",
    "--work-tree",
    "-D",
    "-d",
    "-m",
    "-M",
    "-f",
    "--delete",
    "--move",
    "--copy",
    "--force",
)
MAX_MAKE_JOBS = max(1, min(os.cpu_count() or 2, 4))


def _wrap_with_rlimits(
    argv: list[str],
    *,
    max_as_bytes: int,
    max_fsize_bytes: int,
    max_cpu_sec: int,
) -> list[str]:
    """Wrap argv with OS resource limits via prlimit when available."""
    prlimit_bin = shutil.which("prlimit")
    if not prlimit_bin:
        return argv
    return [
        prlimit_bin,
        f"--as={max_as_bytes}",
        f"--fsize={max_fsize_bytes}",
        f"--cpu={max_cpu_sec}",
        "--core=0",
        "--",
        *argv,
    ]


def _validate_exec_cmd(
    command: str, cwd_arg: str, ctx: ToolContext
) -> tuple[list[str] | None, str | None, str | None]:
    """Validate and parse an allowlisted exec_cmd invocation without a shell."""
    if _SHELL_META_RE.search(command):
        return None, None, "Shell operators and command chaining are not permitted."

    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return None, None, f"Invalid command syntax: {exc}"

    if not argv:
        return None, None, "Missing required parameter: command"

    prog = argv[0]
    if prog not in {"make", "git"}:
        return None, None, f"Command '{prog}' is not permitted. Only 'make' and read-only 'git' are allowed."

    if prog == "make":
        default_cwd = os.path.join(ctx.user_booksim_dir, "src")
        if not os.path.isdir(default_cwd):
            default_cwd = ctx.user_booksim_dir
        cwd = _resolve_path(cwd_arg, ctx, for_write=True) if cwd_arg else default_cwd
        if not cwd or not _is_within(cwd, ctx.user_booksim_dir) or not os.path.isdir(cwd):
            return None, None, "cwd outside your booksim workspace is not permitted for make."

        for arg in argv[1:]:
            if "=" in arg:
                return None, None, f"Makefile variable overrides ('{arg}') are not permitted."
            if arg in _SAFE_MAKE_FLAGS or arg in _SAFE_MAKE_TARGETS:
                continue
            if arg == "-j":
                return (
                    None,
                    None,
                    f"Unbounded 'make -j' is not permitted; specify -j1 through -j{MAX_MAKE_JOBS}.",
                )
            j_match = re.fullmatch(r"-j(\d+)", arg)
            if j_match:
                jobs = int(j_match.group(1))
                if jobs < 1 or jobs > MAX_MAKE_JOBS:
                    return (
                        None,
                        None,
                        f"make parallelism '-j{jobs}' is not permitted; allowed range is 1..{MAX_MAKE_JOBS}.",
                    )
                continue
            return None, None, f"make argument '{arg}' is not permitted."
        return argv, cwd, None

    # prog == "git"
    cwd = _resolve_path(cwd_arg, ctx, for_write=True) if cwd_arg else ctx.user_booksim_dir
    if not cwd or not _is_within(cwd, ctx.user_booksim_dir) or not os.path.isdir(cwd):
        return None, None, "cwd outside your booksim workspace is not permitted for git."
    if len(argv) < 2 or argv[1] not in _SAFE_GIT_SUBCOMMANDS:
        return None, None, "git subcommand is not permitted; only status, diff, log, branch, show are allowed."
    for arg in argv[2:]:
        if any(arg == flag or arg.startswith(f"{flag}=") for flag in _BLOCKED_GIT_FLAGS):
            return None, None, f"git flag '{arg}' is not permitted."
    return argv, cwd, None


def _terminate_process_group(proc: Any) -> None:
    """Terminate an entire subprocess group so grandchildren do not outlive timeout/cancel."""
    pid = getattr(proc, "pid", None)
    if pid:
        try:
            os.killpg(pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


async def _read_capped_stream(stream: asyncio.StreamReader | None, max_bytes: int = 262_144) -> bytes:
    if stream is None:
        return b""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(16_384)
        if not chunk:
            break
        if total < max_bytes:
            chunks.append(chunk[: max_bytes - total])
        total += len(chunk)
    return b"".join(chunks)


def _read_capped_stream_sync(stream: Any, bucket: list[bytes], max_bytes: int = 262_144) -> None:
    if stream is None:
        return
    total = 0
    try:
        while True:
            chunk = stream.read(16_384)
            if not chunk:
                break
            if total < max_bytes:
                bucket.append(chunk[: max_bytes - total])
            total += len(chunk)
    finally:
        stream.close()


async def _tool_exec_cmd(args: dict, ctx: ToolContext) -> str:
    command = str(args.get("command", "")).strip()
    if not command:
        return _err("Missing required parameter: command")

    cwd_arg = str(args.get("cwd", "")).strip()
    argv, cwd, err = _validate_exec_cmd(command, cwd_arg, ctx)
    if err or not argv or not cwd:
        return _err(err or "Command is not permitted.", include_success=True)

    safe_env = await asyncio.to_thread(_build_safe_env, ctx)
    timeout = min(180, max(5, int(args.get("timeout_sec") or 60)))

    if argv[0] == "make":
        wrapped_argv = _wrap_with_rlimits(
            argv,
            max_as_bytes=4 * 1024**3,
            max_fsize_bytes=256 * 1024**2,
            max_cpu_sec=timeout,
        )
        cancel_evt = threading.Event()
        proc_guard = threading.Lock()
        proc_holder: dict[str, subprocess.Popen | None] = {"proc": None}

        def _run_make_locked() -> tuple[int, bytes, bytes] | None:
            with get_user_booksim_lock(ctx.username):
                if cancel_evt.is_set():
                    return None
                p = subprocess.Popen(
                    wrapped_argv,
                    cwd=cwd,
                    env=safe_env,
                    start_new_session=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                with proc_guard:
                    proc_holder["proc"] = p
                    cancelled = cancel_evt.is_set()
                if cancelled:
                    _terminate_process_group(p)
                out_chunks: list[bytes] = []
                err_chunks: list[bytes] = []
                t_out = threading.Thread(target=_read_capped_stream_sync, args=(p.stdout, out_chunks))
                t_err = threading.Thread(target=_read_capped_stream_sync, args=(p.stderr, err_chunks))
                t_out.start()
                t_err.start()
                rc = p.wait()
                t_out.join()
                t_err.join()
                return rc, b"".join(out_chunks), b"".join(err_chunks)

        def _abort_make() -> None:
            cancel_evt.set()
            with proc_guard:
                p = proc_holder["proc"]
            if p is not None:
                _terminate_process_group(p)

        try:
            res = await asyncio.wait_for(asyncio.to_thread(_run_make_locked), timeout=timeout)
        except asyncio.TimeoutError:
            _abort_make()
            return _err(f"Command timed out after {timeout}s", include_success=True)
        except asyncio.CancelledError:
            _abort_make()
            raise

        if res is None:
            return _err("Command cancelled before execution.", include_success=True)
        returncode, stdout_b, stderr_b = res
    else:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=safe_env,
            start_new_session=True,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b, _ = await asyncio.wait_for(
                asyncio.gather(
                    _read_capped_stream(proc.stdout),
                    _read_capped_stream(proc.stderr),
                    proc.wait(),
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            _terminate_process_group(proc)
            await proc.wait()
            return _err(f"Command timed out after {timeout}s", include_success=True)
        except asyncio.CancelledError:
            _terminate_process_group(proc)
            await proc.wait()
            raise
        returncode = proc.returncode

    stdout = _truncate_text(stdout_b.decode("utf-8", errors="replace"), 14_000)
    stderr = _truncate_text(stderr_b.decode("utf-8", errors="replace"), 6_000)
    return json.dumps({
        "success": returncode == 0,
        "exit_code": returncode,
        "stdout": stdout,
        "stderr": stderr,
    }, indent=2)

