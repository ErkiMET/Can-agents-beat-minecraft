"""Minecraft server and mine-ai-mcp host process managers, plus stdlib RCON (tasks 2.3, 2.4)."""

import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Self

from mcteam.roles import BOTS, FIRST_PORT
from mcteam.world import DEFAULT_RCON_PORT, PINNED_COMMIT

_SERVERDATA_AUTH = 3
_SERVERDATA_AUTH_RESPONSE = 2
_SERVERDATA_EXECCOMMAND = 2
_SERVERDATA_RESPONSE_VALUE = 0


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError("RCON connection closed unexpectedly")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class RconClient:
    """Minimal stdlib Source RCON client over TCP sockets."""

    def __init__(
        self,
        host: str,
        port: int,
        password: str,
        timeout: float = 10.0,
        socket_factory: Callable[..., Any] = socket.create_connection,
    ) -> None:
        self.host = host
        self.port = port
        self._password = password
        self.timeout = timeout
        self._socket_factory = socket_factory
        self._sock: socket.socket | None = None
        self._next_id = 1

    def connect(self) -> None:
        """Open the TCP connection and authenticate with the RCON password."""
        sock = self._socket_factory((self.host, self.port), self.timeout)
        self._sock = sock
        try:
            auth_id = self._send_packet(_SERVERDATA_AUTH, self._password)
            resp_id, resp_type, _ = self._read_packet()
            if resp_type == _SERVERDATA_RESPONSE_VALUE:
                resp_id, resp_type, _ = self._read_packet()
            if resp_id == -1 or resp_id != auth_id or resp_type != _SERVERDATA_AUTH_RESPONSE:
                raise RuntimeError("RCON authentication failed")
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        """Close the RCON socket if open."""
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def command(self, cmd: str) -> str:
        """Send an RCON command and return its response text."""
        if self._sock is None:
            self.connect()
        req_id = self._send_packet(_SERVERDATA_EXECCOMMAND, cmd)
        resp_id, _, body = self._read_packet()
        if resp_id != req_id:
            raise RuntimeError(f"RCON response id mismatch: expected {req_id}, got {resp_id}")
        return body

    def _send_packet(self, pkt_type: int, body: str) -> int:
        assert self._sock is not None
        req_id = self._next_id
        self._next_id += 1
        payload = body.encode("utf-8") + b"\x00\x00"
        packet = struct.pack("<iii", len(payload) + 8, req_id, pkt_type) + payload
        self._sock.sendall(packet)
        return req_id

    def _read_packet(self) -> tuple[int, int, str]:
        assert self._sock is not None
        (size,) = struct.unpack("<i", _recv_exact(self._sock, 4))
        frame = _recv_exact(self._sock, size)
        req_id, pkt_type = struct.unpack("<ii", frame[:8])
        body = frame[8:-2].decode("utf-8", errors="replace")
        return req_id, pkt_type, body


def _parse_properties(path: Path) -> dict[str, str]:
    props: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        props[k.strip()] = v.strip()
    return props


def _terminate_proc(proc: Any) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class ServerManager:
    """Manages the vanilla Minecraft Java server process and RCON access."""

    def __init__(
        self,
        server_dir: Path,
        popen: Callable[..., Any] = subprocess.Popen,
        rcon_factory: Callable[[str, int, str], Any] = RconClient,
        stop_timeout: float = 30.0,
        startup_timeout: float = 120.0,
    ) -> None:
        self.server_dir = server_dir
        self._popen = popen
        self._rcon_factory = rcon_factory
        self.stop_timeout = stop_timeout
        self.startup_timeout = startup_timeout
        self.proc: Any = None
        self._props: dict[str, str] = {}

    def start(self) -> None:
        """Validate `server.properties`, start the Java server, and wait for `Done`."""
        props_path = self.server_dir / "server.properties"
        self._props = _parse_properties(props_path)
        if self._props.get("difficulty", "").strip().lower() in {"peaceful", "0"}:
            raise ValueError(
                "Refusing to start with difficulty=peaceful: blazes and endermen do not spawn on Peaceful"
            )
        proc = self._popen(
            ["java", "-Xmx2G", "-jar", "server.jar", "--nogui"],
            cwd=self.server_dir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.proc = proc
        assert proc.stdout is not None
        need_rcon = self._props.get("enable-rcon", "").strip().lower() == "true"
        ready = threading.Event()
        saw_done = False
        rcon_ready = not need_rcon

        def _read_stdout() -> None:
            nonlocal saw_done, rcon_ready
            try:
                for line in proc.stdout:
                    if not saw_done and "Done" in line:
                        saw_done = True
                    if not rcon_ready and "RCON running on" in line:
                        rcon_ready = True
                    if saw_done and rcon_ready:
                        ready.set()
            except (OSError, ValueError):
                pass
            finally:
                ready.set()

        threading.Thread(target=_read_stdout, daemon=True).start()
        try:
            ready_ok = ready.wait(timeout=self.startup_timeout)
        except BaseException:
            self.stop()
            raise
        if not ready_ok:
            self.stop()
            missing = "Done" if not saw_done else "RCON listener"
            raise TimeoutError(
                f"Minecraft server did not report {missing} within {self.startup_timeout}s"
            )
        if not saw_done:
            self.stop()
            raise RuntimeError("Minecraft server exited before reporting Done")
        if not rcon_ready:
            self.stop()
            raise RuntimeError("Minecraft server exited before RCON listener started")

    def rcon(self, cmd: str) -> str:
        """Send an RCON command to the running server."""
        port = int(self._props.get("rcon.port", DEFAULT_RCON_PORT))
        password = self._props.get("rcon.password", "")
        if not password:
            raise ValueError("rcon.password is not configured in server.properties")
        with self._rcon_factory("127.0.0.1", port, password) as client:
            return client.command(cmd)

    def stop(self) -> None:
        """Stop the server cleanly with `stop`, falling back to terminate then kill."""
        proc = self.proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                if proc.stdin is not None:
                    try:
                        proc.stdin.write("stop\n")
                        proc.stdin.flush()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=self.stop_timeout)
                    return
                except subprocess.TimeoutExpired:
                    _terminate_proc(proc)
        finally:
            self.proc = None

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()


def _default_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=True, text=True, **kwargs)


def health_url(port: int) -> str:
    """Return the local `/health` URL for a host listening on `port`."""
    return f"http://127.0.0.1:{port}/health"


def default_health_check(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1.0) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError):
        return False


HOST_START_ATTEMPTS = 3


class HostManager:
    """Manages per-player mine-ai-mcp host processes."""

    def __init__(
        self,
        mine_ai_mcp_dir: Path,
        data_root: Path,
        pinned_commit: str = PINNED_COMMIT,
        runner: Callable[..., Any] = _default_run,
        popen: Callable[..., Any] = subprocess.Popen,
        health_check: Callable[[str], bool] = default_health_check,
        startup_timeout: float = 30.0,
        poll_interval: float = 0.2,
        minecraft_port: int = 25565,
        retry_backoff_s: float = 5.0,
    ) -> None:
        self.mine_ai_mcp_dir = mine_ai_mcp_dir
        self.data_root = data_root
        self.pinned_commit = pinned_commit
        self._runner = runner
        self._popen = popen
        self._health_check = health_check
        self.startup_timeout = startup_timeout
        self.poll_interval = poll_interval
        self.minecraft_port = minecraft_port
        self.retry_backoff_s = retry_backoff_s
        self.procs: list[tuple[str, Any]] = []
        # Set by stop(): a mid-run restart runs in a thread that teardown cannot cancel.
        self._stopping = threading.Event()
        # Serialize host restarts so concurrent bun startups don't trip the 5 s heartbeat watchdog.
        self._restart_lock = threading.Lock()

    def verify_commit(self) -> str:
        """Verify `mine-ai-mcp` HEAD matches `pinned_commit`."""
        res = self._runner(
            ["git", "-C", str(self.mine_ai_mcp_dir), "rev-parse", "HEAD"],
            capture_output=True,
        )
        actual = res.stdout.strip()
        if actual != self.pinned_commit:
            raise RuntimeError(
                f"mine-ai-mcp HEAD {actual!r} does not match expected pinned commit {self.pinned_commit!r}"
            )
        return actual

    def _start_one(self, bot: str, port: int) -> Any:
        host_entry = str(self.mine_ai_mcp_dir / "src" / "server" / "host.ts")
        cmd = [
            "bun",
            host_entry,
            "--listen-port",
            str(port),
            "--minecraft-port",
            str(self.minecraft_port),
            "--data-root",
            str(self.data_root),
            "--username",
            bot,
        ]
        proc = self._popen(cmd)
        self.procs.append((bot, proc))
        return proc

    def _start_and_wait(self, bot: str, port: int) -> None:
        # Retried because mine-ai-mcp's fixed 5 s heartbeat watchdog can kill a slow cold start.
        for attempt in range(1, HOST_START_ATTEMPTS + 1):
            if self._stopping.is_set():
                break
            proc = self._start_one(bot, port)
            if self._wait_healthy(proc, port):
                return
            _terminate_proc(proc)
            self.procs = [(n, p) for n, p in self.procs if p is not proc]
            print(
                f"Host for bot {bot!r} on port {port}: start attempt {attempt}/{HOST_START_ATTEMPTS} failed",
                file=sys.stderr,
            )
            if attempt < HOST_START_ATTEMPTS:
                self._stopping.wait(self.retry_backoff_s * attempt)
        if self._stopping.is_set():
            raise RuntimeError(f"Host for bot {bot!r} not started: host manager stopped")
        raise RuntimeError(
            f"Host for bot {bot!r} on port {port} failed health check after {HOST_START_ATTEMPTS} attempts"
        )

    def start(self, bots: Sequence[tuple[str, int]] | None = None) -> None:
        """Verify commit, start all host processes, and wait for `/health` on each."""
        self.verify_commit()
        self._stopping.clear()
        targets = list(bots) if bots is not None else [
            (bot, FIRST_PORT + i) for i, bot in enumerate(BOTS.values())
        ]
        self.data_root.mkdir(parents=True, exist_ok=True)

        try:
            for bot, port in targets:
                self._start_and_wait(bot, port)
        except BaseException:
            self.stop()
            raise

    def restart_host(self, bot: str, port: int) -> None:
        """Stop any existing host process for `bot` and start a new one with the same `--data-root`."""
        with self._restart_lock:
            remaining: list[tuple[str, Any]] = []
            for name, proc in self.procs:
                if name == bot:
                    _terminate_proc(proc)
                else:
                    remaining.append((name, proc))
            self.procs = remaining

            self.data_root.mkdir(parents=True, exist_ok=True)
            self._start_and_wait(bot, port)

    def _wait_healthy(self, proc: Any, port: int) -> bool:
        url = health_url(port)
        deadline = time.monotonic() + self.startup_timeout
        while not self._stopping.is_set() and time.monotonic() < deadline:
            if proc.poll() is not None:
                return False
            if self._health_check(url):
                return True
            time.sleep(self.poll_interval)
        return False

    def stop(self) -> None:
        """Stop all started host processes cleanly."""
        self._stopping.set()
        for _, proc in reversed(self.procs):
            _terminate_proc(proc)
        self.procs.clear()

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()


def check_no_orphans() -> None:
    """Raise if any `server.jar` or `host.ts` process outlived its manager (live checks only)."""
    try:
        res = subprocess.run(
            ["pgrep", "-af", r"server\.jar|host\.ts"],
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return
    if res.returncode == 0 and res.stdout.strip():
        raise RuntimeError(f"Orphan processes remain after shutdown:\n{res.stdout.strip()}")
