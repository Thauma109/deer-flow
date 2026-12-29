"""Run the launcher and real port-wait loop without starting application services."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from support.shell import require_script_bash

REPO_ROOT = Path(__file__).resolve().parents[2]

# Stub process launches and readiness/time, retaining serve.sh's admission,
# timeout forwarding, failure diagnostics and cleanup, plus the real wait loop.
_PRELUDE = r"""
git() { return 1; }
pgrep() { return 1; }
nginx() { return 0; }
ss() { return 1; }
netstat() { return 1; }
powershell.exe() { return 1; }
_keep_stub_alive() {
    local ticks=0
    while [ ! -f "$TEST_STOP_STUBS" ] && [ "$ticks" -lt 400 ]; do
        command sleep 0.05
        ticks=$((ticks + 1))
    done
}
lsof() {
    case "$*" in
        *-iTCP:8001*)
            if [ -f "$TEST_STARTED" ] && [ "$(cat "$TEST_CLOCK")" -ge "$TEST_READY_AT" ]; then
                echo 12345
                return 0
            fi
            ;;
        *-iTCP:3000*)
            if [ -f "$TEST_FRONTEND_STARTED" ] && [ "$(cat "$TEST_CLOCK")" -ge "$TEST_FRONTEND_READY_AT" ]; then
                if [ -n "${TEST_FRONTEND_EXIT:-}" ]; then
                    # Ensure the exiting stub has finished terminating before simulating an unrelated listener.
                    command sleep 0.05
                fi
                echo 23456
                return 0
            fi
            ;;
    esac
    return 1
}
sleep() { printf '%s\n' "$(( $(cat "$TEST_CLOCK") + 1 ))" > "$TEST_CLOCK"; }
python3() { "$TEST_PYTHON" "$@"; }
env() {
    if [ "$1" = python3 ]; then shift; python3 "$@"; else command env "$@"; fi
}
sh() {
    case "$*" in
        *uvicorn*)
            printf 'Gateway is still initializing\n' > logs/gateway.log
            touch "$TEST_STARTED"
            if [ -n "${TEST_GATEWAY_EXIT:-}" ]; then
                exit "$TEST_GATEWAY_EXIT"
            fi
            _keep_stub_alive
            ;;
        *PORT=3000*)
            if [ -n "${TEST_FRONTEND_EXIT:-}" ]; then
                printf 'Error: DEER_FLOW_DEV_BUNDLER must be either "turbo" or "webpack"\nError: pnpm command failed with exit status 1.\n' > logs/frontend.log
                touch "$TEST_FRONTEND_STARTED"
                exit "$TEST_FRONTEND_EXIT"
            fi
            printf 'Frontend is building\n' > logs/frontend.log
            touch "$TEST_FRONTEND_STARTED"
            _keep_stub_alive
            ;;
    esac
}
nohup() { sh "$@"; }
wait() {
    touch "$TEST_STOP_STUBS"
    command wait "$@"
}
bash() {
    if [ "$1" = ./scripts/wait-for-port.sh ]; then
        if [ "$2" = 3000 ] && [ "${TEST_WATCH_FRONTEND:-0}" != "1" ]; then
            return 0
        fi
        if [ "$2" != 8001 ] && [ "$2" != 3000 ]; then
            return 0
        fi
    fi
    command "$TEST_BASH" "$@"
}
export -f lsof sleep ss netstat powershell.exe
source "$@"
"""


def _run_launcher(
    tmp_path: Path,
    *,
    timeout: str | None,
    ready_at: int = 145,
    args: tuple[str, ...] = ("--dev",),
    dotenv: bool = False,
    gateway_exit: int | None = None,
    watch_frontend: bool = False,
    frontend_ready_at: int = 0,
    frontend_exit: int | None = None,
) -> subprocess.CompletedProcess[str]:
    checkout = tmp_path / "checkout"
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True)
    (checkout / "backend").mkdir()
    for name in ("serve.sh", "dotenv_exports.py", "wait-for-port.sh", "detect_uv_extras.py"):
        shutil.copy2(REPO_ROOT / "scripts" / name, scripts / name)
    (scripts / "nginx-local-conf.sh").write_text("printf 'test-nginx.conf\\n'\n", encoding="utf-8", newline="\n")
    (scripts / "config-upgrade.sh").write_text("exit 0\n", encoding="utf-8", newline="\n")
    (scripts / "cleanup-containers.sh").write_text('[ -f "$TEST_STARTED" ] && touch "$TEST_STOP_STUBS"\nprintf "cleanup\\n" >> "$TEST_CLEANUP"\n', encoding="utf-8", newline="\n")
    (checkout / "config.yaml").write_text("models: []\n", encoding="utf-8", newline="\n")
    (tmp_path / "clock").write_text("0\n", encoding="utf-8", newline="\n")
    stop_stubs = tmp_path / "stop_stubs"
    bash = require_script_bash()
    env = {key: value for key, value in os.environ.items() if key not in {"BASH_ENV", "ENV", "DEER_FLOW_GATEWAY_STARTUP_TIMEOUT", "DEER_FLOW_ENV_FILE"}}
    env.update(
        TEST_BASH=bash,
        TEST_PYTHON=Path(sys.executable).as_posix(),
        TEST_CLOCK=(tmp_path / "clock").as_posix(),
        TEST_STARTED=(tmp_path / "started").as_posix(),
        TEST_FRONTEND_STARTED=(tmp_path / "frontend_started").as_posix(),
        TEST_STOP_STUBS=stop_stubs.as_posix(),
        TEST_CLEANUP=(tmp_path / "cleanup").as_posix(),
        TEST_READY_AT=str(ready_at),
        TEST_WATCH_FRONTEND="1" if watch_frontend else "0",
        TEST_FRONTEND_READY_AT=str(frontend_ready_at),
        DEER_FLOW_HOME=(tmp_path / "runtime").as_posix(),
        DEER_FLOW_PROJECT_ROOT=checkout.as_posix(),
        DEER_FLOW_CONFIG_PATH=(checkout / "config.yaml").as_posix(),
    )
    if gateway_exit is not None:
        env["TEST_GATEWAY_EXIT"] = str(gateway_exit)
    if frontend_exit is not None:
        env["TEST_FRONTEND_EXIT"] = str(frontend_exit)
    if timeout is not None:
        if dotenv:
            (checkout / ".env").write_text(f"DEER_FLOW_GATEWAY_STARTUP_TIMEOUT={timeout}\n", encoding="utf-8", newline="\n")
        else:
            env["DEER_FLOW_GATEWAY_STARTUP_TIMEOUT"] = timeout
    try:
        return subprocess.run(
            [bash, "-c", _PRELUDE, "startup-timeout-test", (scripts / "serve.sh").as_posix(), "--skip-install", *args],
            cwd=checkout,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    finally:
        stop_stubs.touch()


@pytest.mark.parametrize("args", [("--dev",), ("--prod",), ("--dev", "--daemon")])
def test_configured_gateway_timeout_allows_slow_startup(tmp_path: Path, args: tuple[str, ...]) -> None:
    result = _run_launcher(tmp_path, timeout="240", args=args)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Gateway started on localhost:8001" in result.stdout


def test_gateway_timeout_can_be_loaded_from_dotenv(tmp_path: Path) -> None:
    result = _run_launcher(tmp_path, timeout="240", dotenv=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_default_gateway_timeout_accepts_a_fast_startup(tmp_path: Path) -> None:
    result = _run_launcher(tmp_path, timeout=None, ready_at=5)
    assert result.returncode == 0, result.stdout + result.stderr


def test_default_gateway_timeout_remains_bounded(tmp_path: Path) -> None:
    result = _run_launcher(tmp_path, timeout=None)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "after 30s" in result.stdout
    assert "Gateway is still initializing" in result.stdout
    assert "DEER_FLOW_GATEWAY_STARTUP_TIMEOUT" in result.stdout
    assert (tmp_path / "cleanup").read_text(encoding="utf-8").splitlines() == ["cleanup", "cleanup"]


def test_configured_gateway_timeout_still_times_out_and_cleans_up(tmp_path: Path) -> None:
    result = _run_launcher(tmp_path, timeout="40")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "after 40s" in result.stdout
    assert (tmp_path / "cleanup").read_text(encoding="utf-8").splitlines() == ["cleanup", "cleanup"]


@pytest.mark.parametrize("value", ["", "0", "-1", "1.5", "abc", "9999999999999999999999999999999"])
@pytest.mark.parametrize("action", ["--dev", "--restart"])
def test_invalid_gateway_timeout_does_not_stop_services(tmp_path: Path, value: str, action: str) -> None:
    result = _run_launcher(tmp_path, timeout=value, args=(action,))
    assert result.returncode == 1, result.stdout + result.stderr
    assert "DEER_FLOW_GATEWAY_STARTUP_TIMEOUT must be a positive integer" in result.stdout + result.stderr
    assert not (tmp_path / "cleanup").exists()
    assert not (tmp_path / "started").exists()


def test_invalid_gateway_timeout_does_not_block_stop(tmp_path: Path) -> None:
    result = _run_launcher(tmp_path, timeout="invalid", args=("--stop",))
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "cleanup").exists()
    assert not (tmp_path / "started").exists()


@pytest.mark.parametrize("args", [("--dev",), ("--dev", "--daemon")])
def test_frontend_early_exit_fails_even_when_unrelated_process_opens_port_3000(tmp_path: Path, args: tuple[str, ...]) -> None:
    """Reproduce #10004: an unrelated listener on port 3000 must not mask an exited frontend."""
    result = _run_launcher(
        tmp_path,
        timeout=None,
        ready_at=0,
        args=args,
        watch_frontend=True,
        frontend_ready_at=0,
        frontend_exit=1,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Frontend exited before listening on port 3000" in result.stdout
    assert "DEER_FLOW_DEV_BUNDLER" in result.stdout
    assert "Frontend started on localhost:3000" not in result.stdout
    assert "DeerFlow is running!" not in result.stdout
    assert int((tmp_path / "clock").read_text(encoding="utf-8").strip()) < 5
    assert (tmp_path / "cleanup").read_text(encoding="utf-8").splitlines() == ["cleanup", "cleanup"]


def test_frontend_slow_build_retains_startup_allowance(tmp_path: Path) -> None:
    """A live frontend process that takes time to build must keep its startup allowance."""
    result = _run_launcher(
        tmp_path,
        timeout=None,
        ready_at=0,
        args=("--dev", "--daemon"),
        watch_frontend=True,
        frontend_ready_at=25,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Waiting for Frontend on port 3000" in result.stdout
    assert "Frontend started on localhost:3000" in result.stdout


def test_gateway_early_exit_fails_promptly_without_timeout_hint(tmp_path: Path) -> None:
    result = _run_launcher(tmp_path, timeout="240", ready_at=145, gateway_exit=1)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Gateway exited before listening on port 8001" in result.stdout
    assert "Gateway is still initializing" in result.stdout
    assert "after 240s" not in result.stdout
    assert "DEER_FLOW_GATEWAY_STARTUP_TIMEOUT" not in result.stdout
    assert int((tmp_path / "clock").read_text(encoding="utf-8").strip()) < 5
    assert (tmp_path / "cleanup").read_text(encoding="utf-8").splitlines() == ["cleanup", "cleanup"]


def test_wait_for_port_rejects_exited_child_even_when_unrelated_socket_is_listening() -> None:
    """Real wait-for-port.sh with a real TCP listener must fail (exit 2) once child_pid exits."""
    bash = require_script_bash()
    wait_script = (REPO_ROOT / "scripts" / "wait-for-port.sh").as_posix()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        # Exited child + real unrelated listener on the target port -> exit 2
        dead_cmd = '"$TEST_PYTHON" -c "raise SystemExit(1)" &\ndead_pid=$!\nwait "$dead_pid" || true\nbash "$WAIT_SCRIPT" "$TARGET_PORT" 10 Frontend "$dead_pid"\n'
        env = os.environ.copy()
        env.update(TEST_PYTHON=Path(sys.executable).as_posix(), WAIT_SCRIPT=wait_script, TARGET_PORT=str(port))
        dead_res = subprocess.run([bash, "-c", dead_cmd], env=env, capture_output=True, text=True, timeout=20, check=False)
        assert dead_res.returncode == 2, dead_res.stdout + dead_res.stderr

        # Live child + real listener on the target port -> exit 0
        live_cmd = '"$TEST_PYTHON" -c "import time; time.sleep(30)" &\nlive_pid=$!\ntrap \'kill "$live_pid" 2>/dev/null || true\' EXIT\nbash "$WAIT_SCRIPT" "$TARGET_PORT" 10 Frontend "$live_pid"\n'
        live_res = subprocess.run([bash, "-c", live_cmd], env=env, capture_output=True, text=True, timeout=20, check=False)
        assert live_res.returncode == 0, live_res.stdout + live_res.stderr

        # Invalid child_pid -> exit 1 with diagnostic
        bad_res = subprocess.run([bash, wait_script, str(port), "5", "Frontend", "not-a-pid"], capture_output=True, text=True, timeout=20, check=False)
        assert bad_res.returncode == 1
        assert "PID" in bad_res.stderr


@pytest.mark.skipif(os.name != "posix", reason="POSIX zombie process state")
def test_wait_for_port_rejects_unreaped_zombie_child_even_when_port_is_listening() -> None:
    """An unreaped zombie child still answers `kill -0`; wait-for-port.sh must treat it as dead."""
    bash = require_script_bash()
    wait_script = (REPO_ROOT / "scripts" / "wait-for-port.sh").as_posix()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(1)"])
        try:
            # Wait until the exited child enters zombie (Z) state without reaping it.
            deadline = time.monotonic() + 5.0
            proc_stat = Path(f"/proc/{proc.pid}/stat")
            while time.monotonic() < deadline:
                if proc_stat.exists():
                    state = proc_stat.read_text(encoding="utf-8").rsplit(") ", 1)[-1].split(" ", 1)[0]
                    if state == "Z":
                        break
                else:
                    ps_out = subprocess.run(["ps", "-o", "stat=", "-p", str(proc.pid)], capture_output=True, text=True, check=False)
                    if ps_out.stdout.strip().startswith("Z"):
                        break
                time.sleep(0.02)

            res = subprocess.run(
                [bash, wait_script, str(port), "10", "Frontend", str(proc.pid)],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            assert res.returncode == 2, res.stdout + res.stderr
        finally:
            proc.wait(timeout=5)
