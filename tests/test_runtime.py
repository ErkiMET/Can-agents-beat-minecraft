import io
import socket
import struct
import subprocess
import threading

import pytest

from mcteam.runtime import HostManager, RconClient, ServerManager
from mcteam.world import PINNED_COMMIT


def _pack_rcon(req_id: int, pkt_type: int, body: str) -> bytes:
    payload = body.encode("utf-8") + b"\x00\x00"
    return struct.pack("<iii", len(payload) + 8, req_id, pkt_type) + payload


def _unpack_rcon(buf: bytes) -> tuple[int, int, str, bytes]:
    (size,) = struct.unpack("<i", buf[:4])
    frame = buf[4 : 4 + size]
    req_id, pkt_type = struct.unpack("<ii", frame[:8])
    body = frame[8:-2].decode("utf-8")
    return req_id, pkt_type, body, buf[4 + size :]


def test_rcon_client_authenticates_and_executes_command():
    client_sock, server_sock = socket.socketpair()
    try:
        # Pre-load server responses: auth ok (id=1, type=2), then command response (id=2, type=0)
        server_sock.sendall(_pack_rcon(1, 2, "") + _pack_rcon(2, 0, "Saved the game"))

        client = RconClient("127.0.0.1", 25585, "secret", socket_factory=lambda *_: client_sock)
        with client:
            result = client.command("save-all")

        assert result == "Saved the game"

        sent = server_sock.recv(4096)
        auth_id, auth_type, auth_body, rest = _unpack_rcon(sent)
        assert (auth_id, auth_type, auth_body) == (1, 3, "secret")
        cmd_id, cmd_type, cmd_body, tail = _unpack_rcon(rest)
        assert (cmd_id, cmd_type, cmd_body, tail) == (2, 2, "save-all", b"")
    finally:
        server_sock.close()


def test_rcon_client_rejects_bad_auth_and_handles_empty_value_packet():
    client_sock, server_sock = socket.socketpair()
    try:
        # Source RCON servers may send an empty RESPONSE_VALUE (type=0) before AUTH_RESPONSE (id=-1)
        server_sock.sendall(_pack_rcon(1, 0, "") + _pack_rcon(-1, 2, ""))
        client = RconClient("127.0.0.1", 25585, "wrong", socket_factory=lambda *_: client_sock)
        with pytest.raises(RuntimeError, match="authentication failed"):
            client.connect()
    finally:
        server_sock.close()


@pytest.mark.parametrize("difficulty", ["peaceful", "0"])
def test_server_manager_refuses_peaceful_difficulty(tmp_path, difficulty):
    (tmp_path / "server.properties").write_text(
        f"difficulty={difficulty}\nrcon.port=25585\nrcon.password=pw\n"
    )
    called = False

    def fake_popen(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("Popen should not be called")

    mgr = ServerManager(tmp_path, popen=fake_popen)
    with pytest.raises(ValueError, match=r"(?i)blazes.*endermen"):
        mgr.start()
    assert not called


class _FakeProc:
    def __init__(self, lines=None, exit_code=0, wait_side_effects=None):
        self.stdout = io.StringIO("".join(f"{line}\n" for line in (lines or [])))
        self.stdin = io.StringIO()
        self.returncode = None
        self._exit_code = exit_code
        self._wait_side_effects = list(wait_side_effects or [])
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self._wait_side_effects:
            effect = self._wait_side_effects.pop(0)
            if isinstance(effect, BaseException):
                raise effect
        self.returncode = self._exit_code
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True
        self.returncode = -9


def test_server_manager_start_rcon_and_clean_stop(tmp_path):
    (tmp_path / "server.properties").write_text(
        "difficulty=easy\nrcon.port=25590\nrcon.password=topsecret\n"
    )
    proc = _FakeProc(lines=[
        "[Server thread/INFO]: Starting minecraft server version 1.21.4",
        "[Server thread/INFO]: Done (3.210s)! For help, type \"help\"",
    ])
    popen_calls = []

    def fake_popen(cmd, **kwargs):
        popen_calls.append((cmd, kwargs))
        return proc

    rcon_calls = []

    class _FakeRcon:
        def __init__(self, host, port, password):
            rcon_calls.append(("init", host, port, password))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def command(self, cmd):
            rcon_calls.append(("cmd", cmd))
            return "Saved the game"

    mgr = ServerManager(tmp_path, popen=fake_popen, rcon_factory=_FakeRcon)
    mgr.start()

    assert popen_calls[0][0] == ["java", "-Xmx2G", "-jar", "server.jar", "--nogui"]
    assert popen_calls[0][1]["cwd"] == tmp_path
    assert mgr.rcon("save-all") == "Saved the game"
    assert rcon_calls == [
        ("init", "127.0.0.1", 25590, "topsecret"),
        ("cmd", "save-all"),
    ]

    mgr.stop()
    assert proc.stdin.getvalue() == "stop\n"
    assert not proc.terminated
    assert not proc.killed


def test_server_manager_stop_falls_back_to_terminate_and_kill(tmp_path):
    (tmp_path / "server.properties").write_text("difficulty=easy\n")
    proc = _FakeProc(
        lines=["Done (1.0s)!"],
        wait_side_effects=[
            subprocess.TimeoutExpired("java", 30),
            subprocess.TimeoutExpired("java", 5),
            0,
        ],
    )
    mgr = ServerManager(tmp_path, popen=lambda *a, **kw: proc)
    mgr.start()
    mgr.stop()

    assert proc.terminated
    assert proc.killed


def test_server_manager_raises_if_server_exits_before_done(tmp_path):
    (tmp_path / "server.properties").write_text("difficulty=easy\n")
    proc = _FakeProc(lines=["Error: Could not bind port"])
    mgr = ServerManager(tmp_path, popen=lambda *a, **kw: proc)
    with pytest.raises(RuntimeError, match="Done"):
        mgr.start()


def test_server_manager_times_out_before_done(tmp_path):
    (tmp_path / "server.properties").write_text("difficulty=easy\n")
    unblock = threading.Event()

    def _blocking_stdout():
        yield "[Server thread/INFO]: Starting minecraft server\n"
        unblock.wait(timeout=5.0)

    proc = _FakeProc(
        lines=[],
        wait_side_effects=[subprocess.TimeoutExpired("java", 30), 0],
    )
    proc.stdout = _blocking_stdout()
    mgr = ServerManager(tmp_path, popen=lambda *a, **kw: proc, startup_timeout=0.05)
    try:
        with pytest.raises(TimeoutError, match="Done"):
            mgr.start()
        assert proc.terminated is True
        assert mgr.proc is None
    finally:
        unblock.set()


def test_server_manager_drains_stdout_after_done(tmp_path):
    (tmp_path / "server.properties").write_text("difficulty=easy\n")
    remaining = ["[Server thread/INFO]: Done (1.0s)!\n", "line-1\n", "line-2\n"]
    drained: list[str] = []

    def _gen():
        for line in remaining:
            if line != remaining[0]:
                drained.append(line)
            yield line

    proc = _FakeProc(lines=[])
    proc.stdout = _gen()
    mgr = ServerManager(tmp_path, popen=lambda *a, **kw: proc)
    mgr.start()
    import time
    for _ in range(20):
        if len(drained) == 2:
            break
        time.sleep(0.01)
    assert drained == ["line-1\n", "line-2\n"]


def test_server_manager_waits_for_rcon_when_enabled(tmp_path):
    (tmp_path / "server.properties").write_text("difficulty=easy\nenable-rcon=true\n")
    allow_rcon = threading.Event()
    rcon_emitted = threading.Event()

    def _gen():
        yield "[Server thread/INFO]: Done (1.0s)! For help, type \"help\"\n"
        allow_rcon.wait(timeout=5.0)
        rcon_emitted.set()
        yield "[Server thread/INFO]: RCON running on 0.0.0.0:25585\n"

    proc = _FakeProc(lines=[])
    proc.stdout = _gen()
    mgr = ServerManager(tmp_path, popen=lambda *a, **kw: proc, startup_timeout=2.0)

    started = threading.Event()

    def _run():
        mgr.start()
        started.set()

    t = threading.Thread(target=_run)
    t.start()
    try:
        assert not started.wait(timeout=0.05)
        allow_rcon.set()
        assert started.wait(timeout=2.0)
        assert rcon_emitted.is_set()
    finally:
        allow_rcon.set()
        t.join(timeout=2.0)


def test_server_manager_raises_if_server_exits_before_rcon_starts(tmp_path):
    (tmp_path / "server.properties").write_text("difficulty=easy\nenable-rcon=true\n")
    proc = _FakeProc(lines=["[Server thread/INFO]: Done (1.0s)!"])
    mgr = ServerManager(tmp_path, popen=lambda *a, **kw: proc)
    with pytest.raises(RuntimeError, match="RCON"):
        mgr.start()


def test_host_manager_refuses_wrong_commit(tmp_path):
    mcp_dir = tmp_path / "mine-ai-mcp"
    mcp_dir.mkdir()
    wrong = "0" * 40

    def fake_runner(cmd, **kwargs):
        return type("Res", (), {"stdout": f"{wrong}\n", "returncode": 0})()

    mgr = HostManager(
        mcp_dir,
        data_root=tmp_path / "data",
        runner=fake_runner,
        popen=lambda *a, **kw: pytest.fail("Popen should not be called"),
    )
    with pytest.raises(RuntimeError, match=f"{wrong}.*{PINNED_COMMIT}|{PINNED_COMMIT}.*{wrong}"):
        mgr.start([("Gunther", 25575)])


def test_host_manager_starts_hosts_polls_health_and_stops(tmp_path):
    mcp_dir = tmp_path / "mine-ai-mcp"
    data_root = tmp_path / "run-data"
    procs = []
    cmds = []

    def fake_runner(cmd, **kwargs):
        return type("Res", (), {"stdout": f"{PINNED_COMMIT}\n", "returncode": 0})()

    def fake_popen(cmd, **kwargs):
        cmds.append(cmd)
        p = _FakeProc()
        procs.append(p)
        return p

    health_calls = []

    def fake_health(url):
        health_calls.append(url)
        # First poll on 25575 returns False, then True
        return len(health_calls) >= 2

    mgr = HostManager(
        mcp_dir,
        data_root=data_root,
        runner=fake_runner,
        popen=fake_popen,
        health_check=fake_health,
        startup_timeout=2.0,
        poll_interval=0.0,
    )
    mgr.start()

    assert len(cmds) == 3
    assert cmds[0] == [
        "bun",
        str(mcp_dir / "src" / "server" / "host.ts"),
        "--listen-port",
        "25575",
        "--minecraft-port",
        "25565",
        "--data-root",
        str(data_root),
        "--username",
        "Fireboy",
    ]
    assert cmds[2][-2:] == ["--username", "Vihreakuula"]
    assert all("--bot-data-persistence" not in cmd for cmd in cmds)
    assert "http://127.0.0.1:25575/health" in health_calls
    assert "http://127.0.0.1:25577/health" in health_calls

    mgr.stop()
    assert all(p.terminated for p in procs)


def test_host_manager_stops_all_started_hosts_when_one_fails(tmp_path):
    mcp_dir = tmp_path / "mine-ai-mcp"
    data_root = tmp_path / "run-data"
    procs = []

    def fake_runner(cmd, **kwargs):
        return type("Res", (), {"stdout": f"{PINNED_COMMIT}\n", "returncode": 0})()

    def fake_popen(cmd, **kwargs):
        p = _FakeProc()
        # 2nd host (WillSmith) crashes immediately
        if "WillSmith" in cmd:
            p.returncode = 1
        procs.append(p)
        return p

    mgr = HostManager(
        mcp_dir,
        data_root=data_root,
        runner=fake_runner,
        popen=fake_popen,
        health_check=lambda url: True,
        startup_timeout=1.0,
        poll_interval=0.0,
        retry_backoff_s=0.0,
    )
    with pytest.raises(RuntimeError, match="WillSmith.*3 attempts"):
        mgr.start([("Gunther", 25575), ("WillSmith", 25576), ("Fireboy", 25577)])

    assert len(procs) == 4  # Gunther once, WillSmith three times; Fireboy never
    assert procs[0].terminated
    assert mgr.procs == []


def test_host_manager_retries_a_host_that_fails_to_start(tmp_path, capsys):
    procs = []

    def fake_runner(cmd, **kwargs):
        return type("Res", (), {"stdout": f"{PINNED_COMMIT}\n", "returncode": 0})()

    def fake_popen(cmd, **kwargs):
        p = _FakeProc()
        if not procs:
            p.returncode = 1
        procs.append(p)
        return p

    mgr = HostManager(
        tmp_path / "mine-ai-mcp",
        data_root=tmp_path / "run-data",
        runner=fake_runner,
        popen=fake_popen,
        health_check=lambda url: True,
        startup_timeout=1.0,
        poll_interval=0.0,
        retry_backoff_s=0.0,
    )
    mgr.start([("Gunther", 25575)])

    assert mgr.procs == [("Gunther", procs[1])]
    assert "attempt 1/3" in capsys.readouterr().err


def test_host_manager_stop_ends_a_retry_in_progress(tmp_path):
    procs = []

    def fake_popen(cmd, **kwargs):
        p = _FakeProc()
        procs.append(p)
        mgr.stop()  # teardown arriving while a restart thread is still starting a host
        return p

    mgr = HostManager(
        tmp_path / "mine-ai-mcp",
        data_root=tmp_path / "run-data",
        popen=fake_popen,
        health_check=lambda url: True,
        retry_backoff_s=0.0,
    )
    with pytest.raises(RuntimeError, match="stopped"):
        mgr.restart_host("Gunther", 25575)

    assert len(procs) == 1
    assert procs[0].terminated
    assert mgr.procs == []


def test_host_manager_stops_started_hosts_when_popen_raises(tmp_path):
    mcp_dir = tmp_path / "mine-ai-mcp"
    data_root = tmp_path / "run-data"
    procs = []

    def fake_runner(cmd, **kwargs):
        return type("Res", (), {"stdout": f"{PINNED_COMMIT}\n", "returncode": 0})()

    def fake_popen(cmd, **kwargs):
        if "WillSmith" in cmd:
            raise OSError("spawn failed")
        p = _FakeProc()
        procs.append(p)
        return p

    mgr = HostManager(
        mcp_dir,
        data_root=data_root,
        runner=fake_runner,
        popen=fake_popen,
        health_check=lambda url: True,
        startup_timeout=1.0,
        poll_interval=0.0,
    )
    with pytest.raises(OSError, match="spawn failed"):
        mgr.start([("Gunther", 25575), ("WillSmith", 25576), ("Fireboy", 25577)])

    assert len(procs) == 1
    assert procs[0].terminated
    assert mgr.procs == []


def test_host_manager_restart_host(tmp_path):
    mcp_dir = tmp_path / "mine-ai-mcp"
    data_root = tmp_path / "run-data"
    procs = []
    cmds = []

    def fake_runner(cmd, **kwargs):
        return type("Res", (), {"stdout": f"{PINNED_COMMIT}\n", "returncode": 0})()

    def fake_popen(cmd, **kwargs):
        cmds.append(cmd)
        p = _FakeProc()
        procs.append(p)
        return p

    mgr = HostManager(
        mcp_dir,
        data_root=data_root,
        runner=fake_runner,
        popen=fake_popen,
        health_check=lambda url: True,
        startup_timeout=1.0,
        poll_interval=0.0,
        minecraft_port=25599,
    )
    mgr.start([("Gunther", 25575), ("WillSmith", 25576)])
    mgr.restart_host("Gunther", 25575)

    assert len(procs) == 3
    assert procs[0].terminated is True
    assert procs[1].terminated is False
    assert procs[2].terminated is False
    assert mgr.procs == [("WillSmith", procs[1]), ("Gunther", procs[2])]
    assert cmds[2] == [
        "bun",
        str(mcp_dir / "src" / "server" / "host.ts"),
        "--listen-port",
        "25575",
        "--minecraft-port",
        "25599",
        "--data-root",
        str(data_root),
        "--username",
        "Gunther",
    ]
