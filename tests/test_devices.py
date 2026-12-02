from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import io
import json
from pathlib import Path
import shutil
import tarfile
import urllib.error
import urllib.request

import pytest

from conftest import config, free_port

from trajevo.core.config import ConfigError
from trajevo.devices import backends
from trajevo.devices.backends import Place
from trajevo.devices.broker import Pool, PoolError
from trajevo.devices.service import Service, token_of

GPUCTL = Path(__file__).resolve().parents[1] / "src/trajevo/resources/devices/gpuctl.py"


@dataclass
class FakeBackend(backends.Backend):
    """A lease that runs nowhere: the pool's contract is about who holds which device and for how
    long, which is testable without a machine that has one."""
    files: dict[str, bytes] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)
    live: bool = False

    async def create(self) -> None:
        self.live = True

    async def destroy(self) -> None:
        self.live = False

    async def reset(self) -> None:
        self.files.clear()

    async def put(self, archive: bytes, path: str) -> None:
        self.files[path] = archive

    async def get(self, path: str) -> bytes:
        return self.files.get(path, b"")

    async def exec(self, argv, cwd, env, timeout) -> tuple[int, str]:
        self.calls.append(argv)
        if argv[:1] == ["fail"]:
            return 3, "no"
        return 0, f"ran {' '.join(argv)} in {cwd} on device {self.index}"


@pytest.fixture
def fake_leases(monkeypatch):
    monkeypatch.setattr(backends, "backend",
                        lambda lease, kind, settings, place: FakeBackend(lease=lease, kind=kind, settings=settings, place=place))
    monkeypatch.setattr(backends, "sweep", lambda: asyncio.sleep(0))


def pool_config(devices=(0, 1), **gpud):
    return config(gpud={"kinds": {"npu": {"devices": list(devices), "visible_env": "ASCEND_RT_VISIBLE_DEVICES",
                                          "image": "cann:test", "workdir": "/work"}}, **gpud})


async def test_one_lease_per_device_and_release_frees_it(fake_leases):
    pool = Pool(pool_config(devices=(3, 7), acquire_timeout_s=0.1).gpud)
    first = await pool.acquire("npu")
    second = await pool.acquire("npu")
    assert {first.index, second.index} == {3, 7}
    assert pool.free["npu"] == []
    with pytest.raises(PoolError, match="came free"):
        await pool.acquire("npu")  # the pool is the machine's size, so asking past it fails
    await pool.release(first)
    again = await pool.acquire("npu")
    assert again.place == first.place
    assert again.token != first.token  # a released lease's token opens nothing
    await pool.release(second)
    await pool.release(again)


async def test_a_waiting_client_gets_the_next_device_released(fake_leases):
    pool = Pool(pool_config(devices=(0,), acquire_timeout_s=30).gpud)
    held = await pool.acquire("npu")
    waiter = asyncio.create_task(pool.acquire("npu"))
    await asyncio.sleep(0.05)
    assert pool.waiting["npu"] == 1
    await pool.release(held)
    got = await asyncio.wait_for(waiter, 5)
    assert got.index == 0
    await pool.release(got)


async def test_an_abandoned_lease_is_reclaimed(fake_leases):
    pool = Pool(pool_config(devices=(0,), lease_ttl_s=0.01).gpud)
    held = await pool.acquire("npu")
    await asyncio.sleep(0.05)
    assert await pool.sweep() == [held.id]
    assert pool.free["npu"] == [Place(index=0)]
    with pytest.raises(PoolError, match="released or reclaimed"):
        pool.lease(held.id, held.token)


async def test_using_a_lease_pushes_its_deadline_back(fake_leases):
    pool = Pool(pool_config(devices=(0,), lease_ttl_s=60).gpud)
    held = await pool.acquire("npu")
    held.deadline = 0
    async with await pool.use(held) as lease:
        assert lease.index == 0
    assert held.deadline > 0  # a lease in use is not reclaimed under its holder
    assert await pool.sweep() == []
    await pool.release(held)


async def test_a_lease_runs_one_command_at_a_time(fake_leases):
    pool = Pool(pool_config(devices=(0,)).gpud)
    held = await pool.acquire("npu")
    async with await pool.use(held):
        with pytest.raises(PoolError, match="already running"):
            await pool.use(held)
    await pool.release(held)


async def test_unknown_kind_names_what_there_is(fake_leases):
    pool = Pool(pool_config().gpud)
    with pytest.raises(PoolError, match="unknown device kind 'gpu'; this broker has: npu"):
        await pool.acquire("gpu")


async def test_a_kind_names_one_way_of_serving_its_devices():
    with pytest.raises(ValueError, match="container leases need the `image`"):
        config(gpud={"kinds": {"npu": {"devices": [0]}}})
    with pytest.raises(ValueError, match="not both and not neither"):
        config(gpud={"kinds": {"npu": {}}})
    with pytest.raises(ValueError, match="not both and not neither"):
        config(gpud={"kinds": {"npu": {"devices": [0], "image": "x", "hosts": [{"host": "a@b"}]}}})


async def test_the_device_is_pinned_by_the_kinds_own_variable():
    settings = pool_config().gpud.kinds["npu"]
    assert backends.device_env("npu", settings, 3) == {
        "TRAJEVO_DEVICE_KIND": "npu", "TRAJEVO_DEVICE_INDEX": "3", "ASCEND_RT_VISIBLE_DEVICES": "3"}
    cuda = config(gpud={"kinds": {"gpu": {"devices": [0], "image": "cuda:test",
                                          "visible_env": "CUDA_VISIBLE_DEVICES",
                                          "docker_args": ["--gpus", "device={index}"]}}}).gpud.kinds["gpu"]
    assert backends.device_env("gpu", cuda, 1)["CUDA_VISIBLE_DEVICES"] == "1"
    assert backends.substitute(cuda.docker_args, 1) == ["--gpus", "device=1"]


class Serving:
    """The broker on a port, as a client reaches it."""

    def __init__(self, cfg, project: Path):
        self.service = Service(Pool(cfg.gpud), token_of(cfg, project))
        self.port = free_port()

    async def __aenter__(self) -> "Serving":
        await self.service.start("127.0.0.1", self.port)
        self.url = f"http://127.0.0.1:{self.port}"
        return self

    async def __aexit__(self, *_) -> None:
        await self.service.stop()


def http(method: str, url: str, token: str, body: object = None, raw: bytes | None = None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Content-Type", "application/gzip" if raw is not None else "application/json")
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = response.read()
        return json.loads(payload) if response.headers.get("Content-Type", "").startswith("application/json") else payload


async def test_the_pool_token_acquires_and_the_lease_token_works_it(fake_leases, tmp_path):
    cfg = pool_config(devices=(2,))
    async with Serving(cfg, tmp_path) as serving:
        token = serving.service.token
        lease = await asyncio.to_thread(http, "POST", f"{serving.url}/leases", token, {"kind": "npu"})
        assert lease["device"] == 2 and lease["token"]
        result = await asyncio.to_thread(http, "POST", f"{serving.url}/leases/{lease['lease']}/exec",
                                         lease["token"], {"argv": ["echo", "hi"], "cwd": "/work"})
        assert result["exit_code"] == 0 and "on device 2" in result["output"]
        released = await asyncio.to_thread(http, "DELETE", f"{serving.url}/leases/{lease['lease']}", lease["token"])
        assert released["released"] == lease["lease"]


async def test_a_lease_token_is_no_pool_token_and_opens_no_other_lease(fake_leases, tmp_path):
    cfg = pool_config(devices=(0, 1))
    async with Serving(cfg, tmp_path) as serving:
        token = serving.service.token
        mine = await asyncio.to_thread(http, "POST", f"{serving.url}/leases", token, {})
        yours = await asyncio.to_thread(http, "POST", f"{serving.url}/leases", token, {})
        with pytest.raises(urllib.error.HTTPError) as refused:
            await asyncio.to_thread(http, "POST", f"{serving.url}/leases", mine["token"], {})
        assert refused.value.code == 401  # a task's token cannot take another device
        with pytest.raises(urllib.error.HTTPError) as wrong:
            await asyncio.to_thread(http, "POST", f"{serving.url}/leases/{yours['lease']}/exec",
                                    mine["token"], {"argv": ["echo"]})
        assert wrong.value.code == 404


async def test_the_broker_keeps_its_token_in_the_project_when_none_is_configured(tmp_path):
    first = token_of(config(), tmp_path)
    assert len(first) > 20 and token_of(config(), tmp_path) == first
    assert (tmp_path / ".trajevo/gpud-token").is_file()
    named = token_of(config(gpud={"token": "written-down"}), tmp_path)
    assert named == "written-down"


async def test_serving_needs_a_configured_kind(tmp_path):
    from trajevo.devices.service import serve
    with pytest.raises(ConfigError, match="no device kinds"):
        await serve(config(), tmp_path)


@pytest.mark.skipif(not shutil.which("python3"), reason="needs python3")
async def test_gpuctl_borrows_sends_runs_and_gives_back(fake_leases, tmp_path, monkeypatch):
    """The client a task container has: standard library only, driven by the environment."""
    cfg = pool_config(devices=(5,))
    work = tmp_path / "task"
    work.mkdir()
    (work / "kernel.cpp").write_text("// written here, built there\n", encoding="utf-8")
    async with Serving(cfg, tmp_path) as serving:
        env = {"GPUD_URL": serving.url, "GPUD_TOKEN": serving.service.token,
               "GPUD_LEASE_FILE": str(tmp_path / "lease.json"), "PATH": "/usr/bin:/bin",
               "HOME": str(tmp_path)}

        async def gpuctl(*argv) -> tuple[int, str]:
            process = await asyncio.create_subprocess_exec(
                "python3", str(GPUCTL), *argv, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await process.communicate()
            return process.returncode or 0, out.decode()

        code, out = await gpuctl("acquire", "--kind", "npu")
        assert code == 0 and json.loads(out)["device"] == 5
        assert "token" not in out  # the lease file holds it; the terminal does not

        code, out = await gpuctl("put", str(work), "/work")
        assert code == 0 and json.loads(out)["bytes"] > 0

        code, out = await gpuctl("exec", "--cwd", "/work", "--", "make", "-j4")
        assert code == 0 and "ran make -j4 in /work on device 5" in out

        code, out = await gpuctl("exec", "--", "fail", "now")
        assert code == 3  # the command's own exit code, so a build failure reads as one

        held = next(iter(serving.service.pool.leases.values()))
        archive = held.backend.files["/work"]
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as sent:
            assert "kernel.cpp" in sent.getnames()

        code, _ = await gpuctl("release")
        assert code == 0 and serving.service.pool.free["npu"] == [Place(index=5)]
        code, out = await gpuctl("info")
        assert code == 125 and "no lease here" in out  # gpuctl's own failure, never a verdict


async def test_gpuctl_says_where_it_cannot_reach(tmp_path):
    process = await asyncio.create_subprocess_exec(
        "python3", str(GPUCTL), "acquire",
        env={"GPUD_URL": "http://127.0.0.1:1", "GPUD_TOKEN": "x", "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await process.communicate()
    assert process.returncode == 125 and "cannot reach the broker" in out.decode()


async def test_a_cancelled_acquire_lets_go_of_its_device(fake_leases, monkeypatch):
    """A job cancelled while its environment comes up must not hold a device until the deadline."""
    pool = Pool(pool_config(devices=(0,), lease_ttl_s=9999).gpud)
    started = asyncio.Event()

    async def slow_create(self):
        started.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(FakeBackend, "create", slow_create)
    taking = asyncio.create_task(pool.acquire("npu"))
    await asyncio.wait_for(started.wait(), 5)
    taking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await taking
    assert pool.free["npu"] == [Place(index=0)] and pool.leases == {}


async def test_a_client_that_stops_waiting_is_no_longer_counted(fake_leases):
    pool = Pool(pool_config(devices=(0,), acquire_timeout_s=30).gpud)
    held = await pool.acquire("npu")
    waiting = asyncio.create_task(pool.acquire("npu"))
    await asyncio.sleep(0.05)
    assert pool.waiting["npu"] == 1
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert pool.waiting["npu"] == 0
    await pool.release(held)


async def test_each_ssh_host_is_one_device_in_the_pool(fake_leases):
    """Machines with one accelerator each: a place is a host, and the pool is as wide as the fleet."""
    cfg = config(gpud={"acquire_timeout_s": 0.1, "kinds": {"ascend": {
        "visible_env": "ASCEND_RT_VISIBLE_DEVICES",
        "hosts": [{"host": "ubuntu@npu-1", "key": "~/.ssh/npu.pem"},
                  {"host": "ubuntu@npu-2", "key": "~/.ssh/npu.pem"}]}}})
    pool = Pool(cfg.gpud)
    assert [place.label for place in pool.free["ascend"]] == ["ubuntu@npu-1:0", "ubuntu@npu-2:0"]
    first, second = await pool.acquire("ascend"), await pool.acquire("ascend")
    assert {first.place.label, second.place.label} == {"ubuntu@npu-1:0", "ubuntu@npu-2:0"}
    assert first.index == second.index == 0  # one card each, so both are device 0 on their own host
    with pytest.raises(PoolError, match="2 in the pool, all held"):
        await pool.acquire("ascend")
    await pool.release(first)
    await pool.release(second)


async def test_a_host_with_several_devices_is_listed_once_per_device(fake_leases):
    cfg = config(gpud={"kinds": {"ascend": {"hosts": [
        {"host": "u@box", "device": 0}, {"host": "u@box", "device": 1}]}}})
    assert [place.label for place in Pool(cfg.gpud).free["ascend"]] == ["u@box:0", "u@box:1"]
    with pytest.raises(ValueError, match="distinct `device` per entry"):
        config(gpud={"kinds": {"ascend": {"hosts": [{"host": "u@box"}, {"host": "u@box"}]}}})


async def test_ssh_reaches_a_host_with_its_key_and_never_asks_a_human():
    from trajevo.core.config import SshTarget
    target = SshTarget(host="ubuntu@npu-1", key="~/.ssh/npu.pem", options=["-p", "2222"])
    argv = target.argv()
    assert argv[:2] == ["-o", "BatchMode=yes"]  # no password prompt can ever block a job
    assert argv[2] == "-i" and argv[3].endswith("/.ssh/npu.pem") and "~" not in argv[3]
    assert argv[4:6] == ["-p", "2222"] and argv[-1] == "ubuntu@npu-1"
    # ssh's own notices share the carried command's error stream, which a client reads to tell a
    # failed build from a working one, so they are quiet unless the operator asks otherwise.
    assert ["-o", "LogLevel=ERROR"] == argv[-3:-1]
    assert SshTarget(host="h", options=["-o", "LogLevel=DEBUG"]).argv().index("LogLevel=DEBUG") < \
        SshTarget(host="h", options=["-o", "LogLevel=DEBUG"]).argv().index("LogLevel=ERROR")


async def test_a_key_others_can_read_is_reported_before_the_first_lease(tmp_path):
    from trajevo.devices.service import check_keys
    key = tmp_path / "npu.pem"
    key.write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    key.chmod(0o644)
    cfg = config(gpud={"kinds": {"ascend": {"hosts": [{"host": "u@box", "key": str(key)}]}}})
    with pytest.raises(ConfigError, match="can be read by others"):
        check_keys(cfg)
    key.chmod(0o600)
    check_keys(cfg)
    missing = config(gpud={"kinds": {"ascend": {"hosts": [{"host": "u@box", "key": str(tmp_path / "gone.pem")}]}}})
    with pytest.raises(ConfigError, match="no private key at"):
        check_keys(missing)


async def test_an_ssh_lease_keeps_a_client_inside_its_own_directory():
    """A client names paths in its own workdir; two leases on one machine never see each other."""
    from trajevo.core.config import SshTarget
    cfg = config(gpud={"kinds": {"ascend": {"workdir": "/work", "hosts": [
        {"host": "u@box", "workdir": "/scratch/leases"}]}}})
    settings = cfg.gpud.kinds["ascend"]
    lease = backends.backend("abc123", "ascend", settings, Place(index=0, host=settings.hosts[0]))
    assert isinstance(lease, backends.SshLease)
    assert lease.root == "/scratch/leases/abc123"
    assert lease._path("/work/kernel") == "/scratch/leases/abc123/kernel"
    assert lease._path("/work") == "/scratch/leases/abc123"
    assert lease._ssh("ls")[:1] == ["ssh"] and "u@box" in lease._ssh("ls")
    assert isinstance(SshTarget(host="u@box"), SshTarget)


async def test_run_there_keeps_its_own_options_out_of_the_command(fake_leases, tmp_path):
    """`--cwd` after a positional argument is gpuctl's, not part of the command it carries."""
    cfg = pool_config(devices=(0,))
    work = tmp_path / "task"
    work.mkdir()
    (work / "build.sh").write_text("echo built\n", encoding="utf-8")
    async with Serving(cfg, tmp_path) as serving:
        env = {"GPUD_URL": serving.url, "GPUD_TOKEN": serving.service.token,
               "GPUD_LEASE_FILE": str(tmp_path / "lease.json"), "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}

        async def gpuctl(*argv) -> tuple[int, str]:
            process = await asyncio.create_subprocess_exec(
                "python3", str(GPUCTL), *argv, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await process.communicate()
            return process.returncode or 0, out.decode()

        await gpuctl("acquire", "--kind", "npu")
        code, out = await gpuctl("run", str(work), "--cwd", "/work", "--", "sh", "build.sh")
        assert code == 0, out
        held = next(iter(serving.service.pool.leases.values()))
        assert held.backend.calls == [["sh", "build.sh"]]  # the command, and only the command
        await gpuctl("release")


def test_a_directory_comes_back_as_its_contents():
    """Returning a directory under its own name would nest it deeper on every round trip."""
    script = backends.archive_script("/work")
    assert "tar -czf - -C /work ." in script
    assert "tar -czf - -C / work" in script  # a plain file gives itself, under its own name
    assert "-C '/a b'" in backends.archive_script("/a b/c.txt")


async def test_every_host_entry_uses_its_own_user_and_key():
    """One machine per environment, each with its own login and its own PEM: a lease must reach its
    own machine with its own key, never the first entry's."""
    cfg = config(gpud={"kinds": {"ascend": {"hosts": [
        {"host": "ubuntu@npu-1", "key": "/keys/one.pem"},
        {"host": "root@npu-2", "key": "/keys/two.pem", "options": ["-p", "2222"]}]}}})
    settings = cfg.gpud.kinds["ascend"]
    first = backends.backend("l1", "ascend", settings, Place(index=0, host=settings.hosts[0]))
    second = backends.backend("l2", "ascend", settings, Place(index=0, host=settings.hosts[1]))
    assert "ubuntu@npu-1" in first._ssh("ls") and "/keys/one.pem" in first._ssh("ls")
    assert "root@npu-2" in second._ssh("ls") and "/keys/two.pem" in second._ssh("ls")
    assert "/keys/one.pem" not in second._ssh("ls")  # no entry borrows another's key
    assert "-p" in second._ssh("ls") and "-p" not in first._ssh("ls")


def test_only_assignments_become_environment():
    """A probe explains itself on the same stream it reports on; prose with an `=` is not a value."""
    assert backends.probed_env("ASCEND_HOME_PATH=/usr/local/Ascend\nPATH=/a:/b\n") == {
        "ASCEND_HOME_PATH": "/usr/local/Ascend", "PATH": "/a:/b"}
    assert backends.probed_env("looked at: a=b, c=d\n") == {}
    assert backends.probed_env("no toolkit found\n") == {}
    assert backends.probed_env("EMPTY=\n") == {"EMPTY": ""}
    assert backends.probed_env("2BAD=x\nnot a name=y\n") == {}


def test_a_named_probe_is_one_trajevo_ships():
    assert "CANN" in backends.probe_script("ascend")
    with pytest.raises(backends.LeaseError, match="TrajEvo ships: ascend"):
        backends.probe_script("nonesuch")


class Probing(FakeBackend):
    """A lease whose machine answers the probe."""
    answer = "ASCEND_HOME_PATH=/found/here\nPATH=/found/here/bin:/usr/bin\n"
    code = 0

    async def exec(self, argv, cwd, env, timeout) -> tuple[int, str]:
        if argv[:2] == ["bash", "-c"]:
            return type(self).code, type(self).answer
        self.calls.append(argv)
        return 0, f"env={json.dumps(self.environment(env))}"


@pytest.fixture
def probing(monkeypatch):
    monkeypatch.setattr(backends, "backend",
                        lambda lease, kind, settings, place: Probing(lease=lease, kind=kind, settings=settings, place=place))
    monkeypatch.setattr(backends, "sweep", lambda: asyncio.sleep(0))


async def test_what_the_probe_finds_is_a_default_the_operator_can_override(probing):
    cfg = config(gpud={"kinds": {"ascend": {
        "devices": [0], "image": "cann:test", "probe": "ascend",
        "visible_env": "ASCEND_RT_VISIBLE_DEVICES",
        "env": {"PATH": "/the/operator/said/so"}}}})
    pool = Pool(cfg.gpud)
    held = await pool.acquire("ascend")
    assert held.backend.discovered["ASCEND_HOME_PATH"] == "/found/here"
    _, output = await held.backend.exec(["make"], "/work", {"CFLAGS": "-O2"}, 10)
    seen = json.loads(output.split("env=", 1)[1])
    assert seen["ASCEND_HOME_PATH"] == "/found/here"          # discovered on the machine
    assert seen["PATH"] == "/the/operator/said/so"            # configuration beats discovery
    assert seen["ASCEND_RT_VISIBLE_DEVICES"] == "0"           # the device it holds
    assert seen["CFLAGS"] == "-O2"                            # this one command
    await pool.release(held)


async def test_a_machine_that_cannot_say_where_its_toolchain_is_gives_the_device_back(probing, monkeypatch):
    cfg = config(gpud={"kinds": {"ascend": {"devices": [0], "image": "cann:test", "probe": "ascend"}}})
    pool = Pool(cfg.gpud)
    monkeypatch.setattr(Probing, "code", 1)
    monkeypatch.setattr(Probing, "answer", "no CANN toolkit found. Looked at: /usr/local/Ascend")
    with pytest.raises(backends.LeaseError, match="found nothing usable"):
        await pool.acquire("ascend")
    assert pool.free["ascend"] == [Place(index=0)] and pool.leases == {}


async def test_a_kind_without_a_probe_asks_the_machine_nothing(fake_leases):
    pool = Pool(pool_config(devices=(0,)).gpud)
    held = await pool.acquire("npu")
    assert held.backend.discovered == {} and held.backend.calls == []
    await pool.release(held)


async def test_run_borrows_a_device_for_the_command_and_hands_it_straight_back(fake_leases, tmp_path):
    """A device is the scarce thing: held while something runs on it, not while a client thinks."""
    cfg = pool_config(devices=(0,))
    work = tmp_path / "task"
    work.mkdir()
    (work / "build.sh").write_text("echo built\n", encoding="utf-8")
    async with Serving(cfg, tmp_path) as serving:
        env = {"GPUD_URL": serving.url, "GPUD_TOKEN": serving.service.token, "GPUD_KIND": "npu",
               "GPUD_LEASE_FILE": str(tmp_path / "lease.json"), "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}

        async def gpuctl(*argv) -> tuple[int, str]:
            process = await asyncio.create_subprocess_exec(
                "python3", str(GPUCTL), *argv, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await process.communicate()
            return process.returncode or 0, out.decode()

        pool = serving.service.pool
        assert pool.free["npu"] == [Place(index=0)]
        code, out = await gpuctl("run", str(work), "--cwd", "/work", "--", "sh", "build.sh")
        assert code == 0, out
        assert pool.free["npu"] == [Place(index=0)] and pool.leases == {}  # given back at once
        # A failing command still hands the device back, and still reports its own code.
        code, _ = await gpuctl("run", str(work), "--", "fail", "now")
        assert code == 3 and pool.free["npu"] == [Place(index=0)] and pool.leases == {}


async def test_a_lease_of_your_own_is_kept_across_commands(fake_leases, tmp_path):
    """Commands that must share state hold one deliberately; `run` then uses that one."""
    cfg = pool_config(devices=(0,))
    work = tmp_path / "task"
    work.mkdir()
    (work / "x").write_text("x\n", encoding="utf-8")
    async with Serving(cfg, tmp_path) as serving:
        env = {"GPUD_URL": serving.url, "GPUD_TOKEN": serving.service.token, "GPUD_KIND": "npu",
               "GPUD_LEASE_FILE": str(tmp_path / "lease.json"), "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}

        async def gpuctl(*argv) -> int:
            process = await asyncio.create_subprocess_exec(
                "python3", str(GPUCTL), *argv, env=env,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await process.communicate()
            return process.returncode or 0

        assert await gpuctl("acquire", "--kind", "npu") == 0
        mine = next(iter(serving.service.pool.leases))
        assert await gpuctl("run", str(work), "--", "make") == 0
        assert list(serving.service.pool.leases) == [mine]  # the same one, still held
        assert await gpuctl("release") == 0
        assert serving.service.pool.leases == {}
