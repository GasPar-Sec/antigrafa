"""Web interface: certificate, private files, backup manager, pages and API, HTTPS server."""

import io
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import urllib.request
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from antigrafa import cli
from antigrafa.config import Config, ConfigError, InstanceConfig, Tuning, WebConfig
from antigrafa.platforms.base import AccessDenied, Guest, PlatformError
from antigrafa.runlock import locks_dir
from antigrafa.targets import Repository, TargetConfig
from antigrafa.web import certs, files, manager as manager_module, server, settings as web_settings, views
from antigrafa.web.manager import BackupManager, Busy
from test_jobs import FakeStream, MemoryDisk, MemoryPlatform

PASSWORD = "correct-horse-battery-42"


# --------------------------------------------------------------------------- private files


class Done:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def test_windows_rights_go_to_system_administrators_and_the_account(tmp_path):
    calls = []
    ok = files.restrict(
        tmp_path, directory=True, platform="win32", run=lambda argv, **kw: calls.append(argv) or Done(),
        environ={"USERDOMAIN": "LAB"},
    )
    assert ok
    [argv] = calls
    assert argv[:3] == ["icacls", str(tmp_path), "/inheritance:r"]
    grants = [argv[i + 1] for i, a in enumerate(argv) if a == "/grant:r"]
    assert grants[:2] == ["*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"]
    assert grants[2].startswith("LAB\\") and grants[2].endswith(":(OI)(CI)F")
    assert "/T" not in argv  # children inherit; /T would empty the rights of existing files


def test_windows_file_rights_and_failures_are_only_warnings(tmp_path, caplog):
    path = tmp_path / "key"
    calls = []
    assert files.restrict(path, platform="win32", run=lambda argv, **kw: calls.append(argv) or Done(), environ={})
    assert calls[0][-1].endswith(":F") and "\\" not in calls[0][-1]  # no domain: the account alone

    assert not files.restrict(path, platform="win32", run=lambda argv, **kw: Done(5, "", "Access is denied."))
    assert "Access is denied." in caplog.text

    def missing(argv, **kw):
        raise FileNotFoundError("icacls")

    assert not files.restrict(path, platform="win32", run=missing)
    assert "could not restrict access (icacls)" in caplog.text


def test_linux_rights_are_0700_and_0600(tmp_path, monkeypatch):
    modes = {}
    monkeypatch.setattr(os, "chmod", lambda path, mode: modes.__setitem__(Path(path).name, mode))
    files.restrict(tmp_path / "dir", directory=True, platform="linux")
    files.restrict(tmp_path / "file", platform="linux")
    assert modes == {"dir": 0o700, "file": 0o600}


def test_linux_rights_failure_is_a_warning(tmp_path, caplog):
    assert not files.restrict(tmp_path / "absent", platform="linux")
    assert "could not restrict access" in caplog.text


def test_write_private_replaces_the_file(tmp_path):
    path = tmp_path / "sub" / "secret"
    files.write_private(path, b"one")
    files.write_private(path, b"two")
    assert path.read_bytes() == b"two"


# --------------------------------------------------------------------------- certificate


def test_self_signed_certificate_created_when_missing(tmp_path):
    cert, key = tmp_path / "tls" / "cert.pem", tmp_path / "tls" / "key.pem"
    assert certs.ensure_certificate(cert, key, ["backup.lab", "10.0.0.5", "backup.lab"]) == "missing"
    info = certs.describe(cert)
    assert info.self_signed
    assert info.names == ["backup.lab", "10.0.0.5"]  # duplicates removed, addresses as IP entries
    assert len(info.fingerprint.split(":")) == 32
    loaded = x509.load_pem_x509_certificate(cert.read_bytes())
    assert loaded.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "backup.lab"
    assert loaded.not_valid_after_utc - loaded.not_valid_before_utc > timedelta(days=390)
    private = serialization.load_pem_private_key(key.read_bytes(), None)
    assert private.public_key().public_numbers() == loaded.public_key().public_numbers()

    assert certs.ensure_certificate(cert, key, ["backup.lab"]) is None  # kept as is
    assert certs.describe(cert).fingerprint == info.fingerprint


def test_self_signed_certificate_renewed_before_it_expires(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    long_ago = datetime.now(timezone.utc) - timedelta(days=380)
    certs.create_self_signed(cert, key, ["backup.lab"], now=long_ago)
    old = certs.describe(cert).fingerprint
    assert certs.ensure_certificate(cert, key, ["backup.lab"]) == "expiring"
    assert certs.describe(cert).fingerprint != old


def _foreign_certificate(cert: Path, key: Path, days: int) -> None:
    private = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "backup.example.com")])
    now = datetime.now(timezone.utc)
    built = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(private.public_key())
        .serial_number(1).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=days))
        .sign(private, hashes.SHA256())
    )
    cert.write_bytes(built.public_bytes(serialization.Encoding.PEM))
    key.write_bytes(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))


def test_a_certificate_antigrafa_did_not_make_is_never_replaced(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    _foreign_certificate(cert, key, days=3)  # about to expire: still the admin's business
    before = cert.read_bytes()
    assert certs.ensure_certificate(cert, key, ["backup.lab"]) is None
    assert cert.read_bytes() == before
    info = certs.describe(cert)
    assert not info.self_signed and info.names == []


def test_certificate_without_its_key_is_an_error(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert.write_text("x")
    with pytest.raises(certs.CertificateError, match="key.pem is missing"):
        certs.ensure_certificate(cert, key, ["a"])
    cert.unlink()
    key.write_text("x")
    with pytest.raises(certs.CertificateError, match="cert.pem is missing"):
        certs.ensure_certificate(cert, key, ["a"])


def test_invalid_certificate_and_no_host_name(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert.write_text("not a certificate")
    key.write_text("x")
    with pytest.raises(certs.CertificateError, match="not a PEM certificate"):
        certs.ensure_certificate(cert, key, ["a"])
    with pytest.raises(certs.CertificateError, match="at least one host name"):
        certs.create_self_signed(tmp_path / "c", tmp_path / "k", [])


# --------------------------------------------------------------------------- settings


def test_the_certificate_names_are_those_of_this_machine(monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "Backup")
    monkeypatch.setattr(socket, "getfqdn", lambda host: "backup.lab")
    monkeypatch.setattr(socket, "gethostbyname_ex", lambda host: ("backup", [], ["10.0.0.5", "127.0.0.1"]))
    assert web_settings.local_names("0.0.0.0") == ["backup.lab", "backup", "localhost", "127.0.0.1", "::1", "10.0.0.5"]
    assert web_settings.local_names("10.0.0.9")[2] == "10.0.0.9"

    def unresolved(host):
        raise OSError("no DNS")

    monkeypatch.setattr(socket, "gethostbyname_ex", unresolved)
    assert web_settings.local_names("::") == ["backup.lab", "backup", "localhost", "127.0.0.1", "::1"]


def test_settings_are_https_only(tmp_path):
    web = WebConfig(data_dir=str(tmp_path / "web"), allowed_hosts=["backup.lab"])
    built = web_settings.build(web, "/etc/antigrafa/antigrafa.toml")
    assert built["DEBUG"] is False
    assert built["ALLOWED_HOSTS"] == ["backup.lab"]
    assert built["SESSION_COOKIE_SECURE"] and built["CSRF_COOKIE_SECURE"]
    assert built["DATABASES"]["default"]["NAME"] == str(tmp_path / "web" / "web.sqlite3")
    assert built["ANTIGRAFA_CONFIG"] == "/etc/antigrafa/antigrafa.toml"
    # The secret key is made once and kept
    assert web_settings.build(web, "x")["SECRET_KEY"] == built["SECRET_KEY"]
    assert len(built["SECRET_KEY"]) > 50


# --------------------------------------------------------------------------- backup manager


class Gate:
    """Holds the read of a disk until the test lets it go."""

    def __init__(self):
        self.reading = threading.Event()
        self.go = threading.Event()


class HeldDisk(MemoryDisk):
    def __init__(self, key, data, gate):
        super().__init__(key, data)
        self.gate = gate

    def open_stream(self):
        gate = self.gate

        class Held(io.BytesIO):
            def read(self, n=-1):
                gate.reading.set()
                gate.go.wait(10)
                return super().read(n)

        stream = FakeStream(b"")
        stream.stdout = Held(self.data)
        return stream


class LabPlatform(MemoryPlatform):
    def __init__(self, guests, disks, denied=False):
        super().__init__(guests, disks)
        self.denied = denied
        self.checked = []

    def check_access(self, guests):
        self.checked.append([g.id for g in guests])
        if self.denied:
            raise AccessDenied("the token lacks VM.Snapshot on /vms/1")


GUESTS = [Guest("1", "vm", "web", "h1", "running"), Guest("2", "ct", "dns", "h2", "stopped")]


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """A manager over an in-memory platform and a real repository."""
    (tmp_path / "repo").mkdir()
    gate = Gate()
    platform = LabPlatform(
        GUESTS, {"1": [HeldDisk("disk0", os.urandom(300_000), gate)], "2": [MemoryDisk("rootfs", b"r" * 5000)]}
    )
    cfg = Config(
        sources={"lab": SimpleNamespace(name="lab")},
        targets={"local": TargetConfig(name="local", path=str(tmp_path / "repo"))},
        tuning=Tuning(chunk_size_mib=1, max_parallel_guests=2),
    )
    opened = []
    monkeypatch.setattr(manager_module, "open_platform", lambda c, name: opened.append(name) or platform)
    monkeypatch.setattr(manager_module, "LOCK_POLL", 0.05)  # a waiting run tries again every 50 ms, not 2 s
    m = BackupManager("antigrafa.toml", load=lambda path: cfg)
    yield SimpleNamespace(manager=m, platform=platform, gate=gate, cfg=cfg, opened=opened)
    gate.go.set()
    m.shutdown(timeout=10)


def _wait(condition, timeout=10.0):
    end = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        time.sleep(0.01)


def test_manager_runs_a_backup_and_reports_it(lab, caplog):
    caplog.set_level(logging.INFO)  # as the server does: the page shows the main steps
    m = lab.manager
    assert m.choices() == {"sources": ["lab"], "targets": ["local"]}
    assert [g["label"] for g in m.guests("lab")] == ["VM 1 (web)", "CT 2 (dns)"]

    run = m.start(source="lab", target=None, every=True, user="alice")
    assert lab.platform.checked == [["1", "2"]]  # rights checked before anything
    lab.gate.reading.wait(10)
    busy = m.status()
    assert busy["busy"] and busy["runs"][0]["state"] == "running"
    details = run.details()
    assert details["user"] == "alice" and details["source"] == "lab" and details["target"] == "local"
    assert "1/disk0" in [t["name"] for t in details["progress"]["tasks"]]  # held: still being read

    # One run slot (max_parallel_jobs = 1): a second backup is accepted, and waits for it
    second = m.start(source="lab", target=None, every=True, user="bob")
    assert second.state == "waiting" and second.details()["progress"] is None
    assert second.details()["waiting"] == ("for a free run slot (1 at once, [tuning] max_parallel_jobs): "
                                           "backup #1 of the web interface")
    assert [r["state"] for r in m.status()["runs"]] == ["waiting", "running"]

    _wait(lambda: len(run.results) == 1)  # the container ends while the VM is held
    lab.gate.go.set()
    _wait(lambda: not run.active)
    assert run.state == "ok"
    _wait(lambda: not second.active)  # then the second one ran
    assert second.state == "ok" and second.details()["waiting"] == ""
    assert any("waits for a free run slot" in line for line in second.logs)
    assert not any("waits for a free run slot" in line for line in run.logs)  # each run its own log
    details = run.details()
    assert details["progress"] is None
    # In the order the guests ended: the small container first
    assert [r["guest"]["id"] for r in details["results"]] == ["2", "1"]
    assert all(r["ok"] for r in details["results"])
    assert details["results"][0]["disks"][0]["key"] in ("disk0", "rootfs")
    assert any(line.startswith("Total: 2 guest(s), 2 OK") for line in details["report"])
    assert any("New data" in line for line in details["report"])
    assert any("backup complete" in line for line in details["logs"])
    assert not m.status()["busy"]
    assert m.run(run.id) is run and m.run(999) is None


def test_manager_selection_exclusion_and_errors(lab):
    m = lab.manager
    run = m.start(source="lab", target="local", every=True, exclude=["1"], user="alice")
    _wait(lambda: not run.active)
    assert [g.id for g in run.guests] == ["2"] and run.state == "ok"

    run = m.start(source="lab", target="local", guests=["2"], user="alice")
    _wait(lambda: not run.active)
    assert [g.id for g in run.guests] == ["2"]

    with pytest.raises(ConfigError, match="guests not found: 9"):
        m.start(source="lab", target="local", guests=["9"])
    with pytest.raises(ConfigError, match="no guest to back up"):
        m.start(source="lab", target="local", every=True, exclude=["1", "2"])
    with pytest.raises(ConfigError, match="unknown target"):
        m.start(source="lab", target="nope", every=True)
    lab.platform.denied = True
    with pytest.raises(AccessDenied):
        m.start(source="lab", target="local", every=True)
    assert not m.status()["busy"]  # a refused start never blocks the next one


def test_a_running_backup_is_cancelled_once_by_its_id(lab):
    m = lab.manager
    run = m.start(source="lab", target=None, guests=["1"], user="alice")
    lab.gate.reading.wait(10)
    assert not m.cancel(run.id + 1, "bob")  # not that one
    assert m.cancel(run.id, "bob")
    assert run.state == "cancelling" and not m.cancel(run.id, "bob")  # already asked
    lab.gate.go.set()
    _wait(lambda: not run.active)
    assert run.state == "cancelled" and run.cancelled_by == "bob"
    assert run.results[0].error == "cancelled"
    assert lab.platform.snapshots == set()
    assert any("cancel requested by bob" in line for line in run.logs)


def test_manager_failed_guest_and_engine_failure(lab):
    m = lab.manager
    lab.platform.disks["2"] = []  # no disk: that guest fails
    run = m.start(source="lab", target=None, guests=["2"])
    _wait(lambda: not run.active)
    assert run.state == "failed" and run.results[0].error == "no disk to back up"

    class Broken:
        def __init__(self, *args, **kwargs):
            self.controller = SimpleNamespace(stats=lambda: {"raw_bytes": 0})

        def run(self, guests):
            raise RuntimeError("engine exploded")

        def close(self):
            pass

    m._runner_class = Broken
    run = m.start(source="lab", target=None, guests=["2"])
    _wait(lambda: not run.active)
    assert run.state == "failed" and run.error == "engine exploded"


def test_manager_log_paging_survives_the_line_limit(monkeypatch):
    monkeypatch.setattr(manager_module, "LOG_LINES", 3)
    run = manager_module.Run(1, "alice", "lab", "local", [])
    for n in range(5):
        run.add_log(f"line {n}")
    assert run.details()["logs"] == ["line 2", "line 3", "line 4"]
    assert run.details(4)["logs"] == ["line 4"]
    assert run.details(5)["logs"] == []
    assert run.details(1)["logs"] == ["line 2", "line 3", "line 4"]  # older lines are gone
    assert run.details(99)["logs"] == ["line 2", "line 3", "line 4"]  # another run's count: everything


def test_manager_log_ignores_the_web_server_itself(lab):
    from antigrafa import logscope

    run = manager_module.Run(1, "alice", "lab", "local", [])
    lab.manager._runs.appendleft(run)
    with logscope.within(run.uid):
        logging.getLogger("antigrafa.jobs").warning("engine")
        logging.getLogger("antigrafa.web.views").warning("web")
    logging.getLogger("antigrafa.jobs").warning("no-run")  # a line of no run goes in no run's log
    assert [line.split()[-1] for line in run.logs] == ["engine"]


def test_each_run_of_the_page_logs_its_own_lines_also_from_the_threads_it_starts(lab):
    from antigrafa import logscope

    m = lab.manager
    first, second = (manager_module.Run(n, "alice", "lab", "local", []) for n in (1, 2))
    m._runs.extendleft([first, second])

    def work(name):
        logging.getLogger("antigrafa.jobs").warning("line of %s", name)

    for run in (first, second):
        with logscope.within(run.uid), logscope.Pool(2) as pool:
            list(pool.map(work, [run.uid] * 3))
        thread = None
        with logscope.within(run.uid):
            thread = logscope.thread(work, args=(run.uid,))
        thread.start()
        thread.join()
    for run in (first, second):
        assert [line.split()[-1] for line in run.logs] == [run.uid] * 4


def test_manager_guests_checks_rights_when_nothing_is_visible(lab):
    lab.platform._guests = []
    lab.platform.denied = True
    with pytest.raises(AccessDenied):
        lab.manager.guests("lab")


def test_manager_waits_for_the_scheduler_to_free_a_run_slot(lab):
    from antigrafa.runlock import RunLock

    m = lab.manager
    scheduler = RunLock(lab.cfg.scheduler.directory)
    assert scheduler.try_acquire({"by": "scheduler", "job": "nightly", "what": "backup"})
    try:
        status = m.status()
        assert status["busy"] and status["external"]["label"] == "job nightly (started by the scheduler)"
        with pytest.raises(ConfigError, match="no backup x"):  # checked at once, even when it would wait
            m.start_restore(target=None, backup="x", user="alice")
        run = m.start(source="lab", target=None, every=True, user="alice")
        assert run.state == "waiting" and run.lock is None
        assert run.details()["waiting"] == ("for a free run slot (1 at once, [tuning] max_parallel_jobs): "
                                            "job nightly (started by the scheduler)")
        time.sleep(0.2)
        assert run.state == "waiting" and run.results == []  # nothing done while it waits
    finally:
        scheduler.release()
    lab.gate.go.set()
    _wait(lambda: not run.active)
    assert run.state == "ok" and len(run.results) == 2
    assert m.status()["busy"] is False and m.status()["external"] is None


def test_manager_holds_the_run_lock_while_it_runs(lab):
    from antigrafa.runlock import RunLock

    m = lab.manager
    run = m.start(source="lab", target=None, guests=["1"], user="alice")
    lab.gate.reading.wait(10)
    holder = RunLock(lab.cfg.scheduler.directory).holder()
    assert holder["by"] == "web" and holder["what"] == "backup" and holder["user"] == "alice"
    assert m.status()["external"] is None  # its own run: not "external"
    lab.gate.go.set()
    _wait(lambda: not run.active)
    assert RunLock(lab.cfg.scheduler.directory).holder() is None
    with pytest.raises(ConfigError, match="no guest to back up"):
        m.start(source="lab", target=None, every=True, exclude=["1", "2"])
    assert RunLock(lab.cfg.scheduler.directory).holder() is None  # refused: released


def test_manager_unwritable_lock_directory(lab, tmp_path):
    from antigrafa.config import SchedulerConfig

    (tmp_path / "file").write_text("x")
    lab.cfg.scheduler = SchedulerConfig(data_dir=str(tmp_path / "file" / "s"))
    with pytest.raises(ConfigError, match="cannot take the run lock in .*\\[scheduler\\] data_dir"):
        lab.manager.start(source="lab", target=None, every=True)
    assert not lab.manager.status()["busy"]


def test_manager_runs_a_job_now_and_records_it(lab):
    from antigrafa import scheduler as sched
    from antigrafa.config import JobConfig

    lab.cfg.jobs["nightly"] = JobConfig(name="nightly", all=True, exclude=["1"], schedule="0 2 * * *")
    data = lab.manager.jobs()
    assert data["scheduler"]["alive"] is False
    [job] = data["jobs"]
    assert job["name"] == "nightly" and job["schedule"] == "cron 0 2 * * *" and job["last"] is None
    run = lab.manager.start_job("nightly", user="alice")
    assert run.job == "nightly" and run.summary()["job"] == "nightly" and [g.id for g in run.guests] == ["2"]
    _wait(lambda: not run.active)
    state = sched.read_job_state(lab.cfg.scheduler.directory, "nightly")
    assert state["last_start"] >= run.started.isoformat()  # when its turn came
    assert state["last"]["state"] == "ok" and state["last"]["by"] == "web" and state["last"]["user"] == "alice"
    assert lab.manager.jobs()["jobs"][0]["last"]["guests_ok"] == 1
    with pytest.raises(ConfigError, match="unknown job nope"):
        lab.manager.start_job("nope")


def test_manager_waiting_runs_start_in_the_order_they_were_started(lab, monkeypatch):
    from antigrafa.runlock import RunLock

    m = lab.manager
    monkeypatch.setattr(manager_module, "LOCK_POLL", 30)  # woken when a slot is freed, not by the poll
    order = []
    execute = m._execute
    monkeypatch.setattr(m, "_execute", lambda run, *more: order.append(run.id) or execute(run, *more))
    scheduler = RunLock(lab.cfg.scheduler.directory)
    assert scheduler.try_acquire({"by": "scheduler", "job": "nightly", "what": "backup"})
    try:
        first, second, dropped = (m.start(source="lab", target=None, guests=["2"], user=u) for u in "abc")
        assert [r.state for r in (first, second, dropped)] == ["waiting"] * 3
        assert second.details()["waiting"] == \
            f"in the queue, 1 run before it (next: backup #{first.id} of the web interface)"
        assert m.cancel(dropped.id, "c")
        _wait(lambda: dropped.state == "cancelled")
    finally:
        scheduler.release()
    # A slot freed: the oldest waiting run takes it, not the one started at that moment
    last = m.start(source="lab", target=None, guests=["2"], user="d")
    for run in (first, second, last):
        _wait(lambda: not run.active)
        assert run.state == "ok"
    assert order == [first.id, second.id, last.id]


def test_manager_waits_after_an_older_run_of_this_process_started_elsewhere(lab):
    """A run queued by ``RunLock.acquire`` in the same process (not one of the page's runs)."""
    from antigrafa.runlock import RunLock

    m = lab.manager
    holder = RunLock(lab.cfg.scheduler.directory)
    assert holder.try_acquire({"by": "cli", "what": "backup"})
    stop, waiting, got = threading.Event(), threading.Event(), []
    older = threading.Thread(target=lambda: got.append(RunLock(lab.cfg.scheduler.directory).acquire(
        {"by": "cli", "what": "backup"}, stop, poll=30, on_wait=lambda h: waiting.set())))
    older.start()
    try:
        assert waiting.wait(10)
        run = m.start(source="lab", target=None, guests=["2"], user="alice")
        assert run.state == "waiting" and run.details()["waiting"] == "in the queue, 1 run before it (next: backup)"
    finally:
        stop.set()
        older.join(10)
        holder.release()
    assert got == [False]
    _wait(lambda: not run.active)
    assert run.state == "ok"


def _external_waiter(directory, job, out):
    """A run of another kind of process (the scheduler) that waits in the queue."""
    from antigrafa.runlock import RunCancelled, RunLock

    waiting = threading.Event()

    def take():
        lock = RunLock(directory)
        try:
            if lock.acquire({"by": "scheduler", "job": job, "what": "backup"}, threading.Event(), poll=30,
                            on_wait=lambda holder: waiting.set()):
                out.append(job)
                lock.release()
        except RunCancelled as exc:
            out.append(f"{job}: {exc}")

    thread = threading.Thread(target=take)
    thread.start()
    assert waiting.wait(10)
    return thread


def test_manager_shows_one_queue_for_every_process_and_reorders_it(lab, monkeypatch):
    from antigrafa.runlock import RunLock

    m = lab.manager
    monkeypatch.setattr(manager_module, "LOCK_POLL", 0.05)
    directory = lab.cfg.scheduler.directory
    holder = RunLock(directory)
    assert holder.try_acquire({"by": "cli", "what": "restore"})
    order = []
    execute = m._execute
    monkeypatch.setattr(m, "_execute", lambda run, *more: order.append(f"#{run.id}") or execute(run, *more))
    try:
        run = m.start(source="lab", target=None, guests=["2"], user="alice")
        thread = _external_waiter(directory, "nightly", order)
        queue = m.queue()
        assert [(q["position"], q["label"], q["run"], q["by"], q["user"]) for q in queue] == [
            (1, f"backup #{run.id} of the web interface", run.id, "web", "alice"),
            (2, "job nightly (started by the scheduler)", None, "scheduler", ""),
        ]
        assert m.status()["queue"] == queue
        with pytest.raises(ConfigError, match="one place up or down"):
            m.move_queued(queue[1]["id"], -2)
        assert m.move_queued(queue[1]["id"], -1, "bob")  # the scheduler's job first
        assert not m.move_queued(queue[1]["id"], -1, "bob")  # already first
        assert m.queue()[0]["label"] == "job nightly (started by the scheduler)"
        _wait(lambda: "in the queue, 1 run before it (next: job nightly" in run.details()["waiting"])
    finally:
        holder.release()
    thread.join(10)
    _wait(lambda: not run.active)
    assert order == ["nightly", f"#{run.id}"] and run.state == "ok" and m.queue() == []


def test_manager_cancels_a_queued_run_of_the_page_or_of_another_process(lab, monkeypatch):
    from antigrafa.runlock import RunLock

    m = lab.manager
    monkeypatch.setattr(manager_module, "LOCK_POLL", 0.05)
    directory = lab.cfg.scheduler.directory
    holder = RunLock(directory)
    assert holder.try_acquire({"by": "cli", "what": "restore"})
    out = []
    try:
        run = m.start(source="lab", target=None, guests=["2"], user="alice")
        thread = _external_waiter(directory, "nightly", out)
        mine, theirs = m.queue()
        assert m.cancel_queued(mine["id"], "carol")  # as its cancel button does
        _wait(lambda: run.state == "cancelled")
        assert run.cancelled_by == "carol" and run.results == []
        assert m.cancel_queued(theirs["id"], "carol")  # in its own process
        thread.join(10)
        assert out == ["nightly: cancelled from the web page before it started (by carol)"]
        assert not m.cancel_queued(theirs["id"], "carol") and m.queue() == []
        assert not m.move_queued(theirs["id"], 1)
    finally:
        holder.release()


def test_manager_refuses_to_run_a_job_already_running_or_waiting(lab, monkeypatch):
    from antigrafa.config import JobConfig
    from antigrafa.runlock import RunLock

    lab.cfg.jobs["dns"] = JobConfig(name="dns", guests=["2"], schedule="0 2 * * *")
    m = lab.manager
    scheduler = RunLock(lab.cfg.scheduler.directory)
    assert scheduler.try_acquire({"by": "scheduler", "job": "other", "what": "backup"})
    try:
        run = m.start_job("dns", user="alice")
        assert run.state == "waiting"
        with pytest.raises(Busy, match=rf"job dns is already waiting \(#{run.id}\): it runs once at a time"):
            m.start_job("dns", user="bob")
    finally:
        scheduler.release()
    _wait(lambda: not run.active)
    # Run by the scheduler at this moment: refused as well
    running = manager_module.ExternalRun(99, "elsewhere", {"job": "dns", "state": "running"})
    monkeypatch.setattr(m, "_external_runs", lambda directory=None: [running])
    with pytest.raises(Busy, match=r"job dns is already running \(#99\)"):
        m.start_job("dns")
    monkeypatch.setattr(m, "_external_runs", lambda directory=None: [])
    again = m.start_job("dns")  # ended: it runs again
    _wait(lambda: not again.active)
    assert again.state == "ok"


def test_a_backup_job_run_from_the_page_deletes_nothing_its_prune_job_does(lab, tmp_path):
    from test_cleanup import _backup

    from antigrafa import scheduler as sched
    from antigrafa.config import JobConfig, SchedulerConfig

    lab.cfg.scheduler = SchedulerConfig(data_dir=str(tmp_path / "sched"))
    repo = Repository(lab.cfg.targets["local"])
    repo.open()
    old = [_backup(repo, datetime(2026, 11, d, 22, 30, tzinfo=timezone.utc), guest="2", source="lab", kind="ct")
           for d in (1, 2, 3)]
    lab.cfg.jobs["dns"] = JobConfig(name="dns", guests=["2"], schedule="0 2 * * *", keep_last=2)
    lab.cfg.jobs["cleanup"] = JobConfig(name="cleanup", type="prune", every="1d")
    run = lab.manager.start_job("dns", user="alice")
    _wait(lambda: not run.active)
    assert run.state == "ok" and not any(line.startswith("Retention") for line in run.report)
    assert len(lab.manager.backups("local")) == 4  # the 3 old ones and the new one
    assert "pruned" not in sched.read_job_state(lab.cfg.scheduler.directory, "dns")["last"]
    run = lab.manager.start_job("cleanup", user="alice")
    _wait(lambda: not run.active)
    left = [b["path"] for b in lab.manager.backups("local")]
    assert len(left) == 2 and old[2] in left and not set(old[:2]) & set(left)


def test_a_backup_job_run_from_the_page_never_runs_the_retention(lab, tmp_path, monkeypatch):
    from antigrafa import scheduler as sched
    from antigrafa.config import JobConfig, SchedulerConfig

    lab.cfg.scheduler = SchedulerConfig(data_dir=str(tmp_path / "sched"))
    lab.cfg.jobs["dns"] = JobConfig(name="dns", guests=["2"], schedule="0 2 * * *", keep_last=2)

    def broken(*args, **kwargs):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(sched.prune, "prune", broken)  # never called by a backup job
    run = lab.manager.start_job("dns", user="alice")
    _wait(lambda: not run.active)
    assert run.state == "ok" and run.error == ""
    assert sched.read_job_state(lab.cfg.scheduler.directory, "dns")["last"]["state"] == "ok"


def _scheduled(lab, tmp_path):
    from antigrafa.config import SchedulerConfig

    lab.cfg.scheduler = SchedulerConfig(data_dir=str(tmp_path / "sched"))
    repo = Repository(lab.cfg.targets["local"])
    repo.open()
    return repo


def test_a_prune_job_runs_from_the_page_and_is_followed_like_a_backup(lab, tmp_path, caplog):
    from test_cleanup import _backup

    from antigrafa import scheduler as sched
    from antigrafa.config import JobConfig

    caplog.set_level(logging.INFO)
    repo = _scheduled(lab, tmp_path)
    old = [_backup(repo, datetime(2026, 11, d, 22, 30, tzinfo=timezone.utc), guest="2", source="lab", kind="ct")
           for d in (1, 2, 3)]
    lab.cfg.jobs["dns"] = JobConfig(name="dns", guests=["2"], schedule="0 2 * * *", keep_last=1)
    lab.cfg.jobs["cleanup"] = JobConfig(name="cleanup", type="prune", target="local", schedule="0 3 * * *")
    run = lab.manager.start_job("cleanup", user="alice")
    assert run.kind == "prune" and run.job == "cleanup" and run.target == "local" and run.guests == []
    _wait(lambda: not run.active)
    assert run.state == "ok" and run.error == ""
    assert [b["path"] for b in lab.manager.backups("local")] == [old[2]]
    assert "Retention on local: 2 backup(s) deleted, 1 kept, 1 guest(s)" in run.report
    details = run.details()
    assert details["kind"] == "prune" and details["outcome"]["deleted"] == 2 and details["guests_total"] == 0
    assert any("deleted" in line for line in details["logs"])  # the engine's log, on the page
    state = sched.read_job_state(lab.cfg.scheduler.directory, "cleanup")
    assert state["last_start"] and state["last"]["kind"] == "prune"
    assert state["last"]["by"] == "web" and state["last"]["user"] == "alice" and state["last"]["deleted"] == 2
    assert [r["kind"] for r in lab.manager.status()["runs"]] == ["prune"]
    assert not lab.manager.status()["busy"]


def test_a_gc_job_runs_from_the_page(lab, tmp_path):
    from test_cleanup import _backup, _chunks

    from antigrafa import scheduler as sched
    from antigrafa.config import JobConfig

    repo = _scheduled(lab, tmp_path)
    old = _backup(repo, datetime(2026, 11, 1, 22, 30, tzinfo=timezone.utc), guest="2", source="lab", kind="ct")
    kept = _backup(repo, datetime(2026, 11, 2, 22, 30, tzinfo=timezone.utc), guest="2", source="lab", kind="ct")
    repo.delete_backup(old)
    before = _chunks(repo)
    lab.cfg.jobs["gc"] = JobConfig(name="gc", type="gc", schedule="0 3 * * 0")
    run = lab.manager.start_job("gc", user="bob")
    assert run.kind == "gc" and run.target == "every target"
    _wait(lambda: not run.active)
    assert run.state == "ok" and len(_chunks(repo)) == len(before) - 1  # the deleted backup's own chunk
    assert run.outcome["removed"] == 1 and run.report[0].startswith("Garbage collection on local: 1 chunk(s) removed")
    assert [b["path"] for b in lab.manager.backups("local")] == [kept]
    last = sched.read_job_state(lab.cfg.scheduler.directory, "gc")["last"]
    assert last["kind"] == "gc" and last["removed"] == 1 and last["by"] == "web" and last["user"] == "bob"


def test_a_gc_job_that_fails_fails_its_run(lab, tmp_path):
    from test_cleanup import _backup

    from antigrafa.config import JobConfig

    repo = _scheduled(lab, tmp_path)
    path = _backup(repo, datetime(2026, 11, 1, 22, 30, tzinfo=timezone.utc), guest="2", source="lab", kind="ct")
    (repo.root / path / "scsi0.img.fidx").write_bytes(b"not an index")
    lab.cfg.jobs["gc"] = JobConfig(name="gc", type="gc", target="local", schedule="0 3 * * 0")
    run = lab.manager.start_job("gc")
    _wait(lambda: not run.active)
    assert run.state == "failed" and "stopped, nothing removed" in run.error
    assert run.details()["error"] == run.error


def test_a_prune_or_gc_job_holds_the_run_lock_and_can_be_cancelled(lab, tmp_path, monkeypatch):
    from antigrafa import scheduler as sched
    from antigrafa.config import JobConfig
    from antigrafa.runlock import RunLock

    _, paths = _three(lab, tmp_path)
    started, go = threading.Event(), threading.Event()

    def held(cfg, job, *, by, user="", cancel=None, live=None, progress=None):
        started.set()
        go.wait(10)
        state = "cancelled" if cancel.is_set() else "ok"
        return {"kind": "gc", "state": state, "removed": 0, "removed_bytes": 0, "kept": 0, "error": ""}, ["done"]

    monkeypatch.setattr(sched, "execute_gc", held)
    lab.cfg.jobs["gc"] = JobConfig(name="gc", type="gc", schedule="0 3 * * 0")
    run = lab.manager.start_job("gc", user="bob")
    assert started.wait(10)
    holder = RunLock(lab.cfg.scheduler.directory).holder()
    assert holder["what"] == "gc" and holder["job"] == "gc" and holder["by"] == "web"
    # What starts meanwhile waits for it: a backup, a deletion
    backup = lab.manager.start(source="lab", target=None, every=True)
    deletion = lab.manager.run(lab.manager.delete("local", [paths[0]])["run"])
    assert backup.state == deletion.state == "waiting"
    assert backup.details()["waiting"].endswith("job gc (started by the web interface)")
    # One queue: the deletion waits behind the backup started before it
    assert deletion.details()["waiting"] == \
        f"in the queue, 1 run before it (next: backup #{backup.id} of the web interface)"
    for waiting in (backup, deletion):
        assert lab.manager.cancel(waiting.id, "carol")
    assert lab.manager.cancel(run.id, "carol")
    go.set()
    _wait(lambda: not run.active and not backup.active and not deletion.active)
    assert backup.state == deletion.state == "cancelled" and backup.results == []
    assert run.state == "cancelled" and run.cancelled_by == "carol" and run.report == ["done"]
    assert not lab.manager.status()["busy"] and len(lab.manager.catalog("local")) == 3  # nothing deleted


def test_a_prune_or_gc_job_on_an_unknown_target_is_refused_at_once(lab, tmp_path):
    from antigrafa.config import JobConfig

    _scheduled(lab, tmp_path)
    lab.cfg.jobs["gc"] = JobConfig(name="gc", type="gc", target="nope", schedule="0 3 * * 0")
    with pytest.raises(ConfigError, match="unknown target"):
        lab.manager.start_job("gc")
    assert not lab.manager.status()["busy"] and lab.manager.status()["runs"] == []


def test_the_garbage_collection_of_a_target_counted_then_run_from_the_page(lab, tmp_path):
    from test_cleanup import _backup, _chunks

    from antigrafa import scheduler as sched

    repo = _scheduled(lab, tmp_path)
    old = _backup(repo, datetime(2026, 11, 1, 22, 30, tzinfo=timezone.utc), guest="2", source="lab", kind="ct")
    kept = _backup(repo, datetime(2026, 11, 2, 22, 30, tzinfo=timezone.utc), guest="2", source="lab", kind="ct")
    repo.delete_backup(old)
    unfinished = repo.root / "lab" / "ct" / "2" / "2026-11-03T22-30-00Z"
    unfinished.mkdir()
    before = _chunks(repo)
    count = lab.manager.start_gc("local", user="bob", dry_run=True)
    assert count.kind == "gc" and count.job == "" and count.target == "local" and count.guests == []
    assert count.message == "Dry run: it only counts what it would remove; nothing is removed."
    _wait(lambda: not count.active)
    assert count.state == "ok" and _chunks(repo) == before and unfinished.exists()  # nothing removed
    assert count.outcome["dry_run"] and count.outcome["removed"] == 1 and count.outcome["user"] == "bob"
    assert count.report[0].startswith("Garbage collection on local: 1 chunk(s) would be removed (")
    assert count.report[0].endswith(
        f"), {len(before) - 1} kept for 1 backup(s); 1 unfinished backup(s) would be removed")
    assert count.report[1] == "unfinished backup to remove: lab/ct/2/2026-11-03T22-30-00Z"
    assert re.fullmatch(r"Took \d+s on local: 1 backup\(s\) read in \d+s, \d+ chunk folder\(s\) swept in \d+s",
                        count.report[2]) and len(count.report) == 3
    run = lab.manager.start_gc("local", user="bob")
    assert run.message == "" and run.id == count.id + 1
    _wait(lambda: not run.active)
    assert run.state == "ok" and run.error == "" and len(_chunks(repo)) == len(before) - 1 and not unfinished.exists()
    assert run.outcome["removed"] == 1 and not run.outcome["dry_run"]
    assert run.report[0].startswith("Garbage collection on local: 1 chunk(s) removed")
    assert run.report[1] == "unfinished backup removed: lab/ct/2/2026-11-03T22-30-00Z"
    assert run.details()["outcome"] == run.outcome
    assert [b["path"] for b in lab.manager.backups("local")] == [kept]
    assert sched.read_job_state(lab.cfg.scheduler.directory, "gc") in (None, {})  # no job: no job state
    assert [r["kind"] for r in lab.manager.status()["runs"]] == ["gc", "gc"]
    assert not lab.manager.status()["busy"]


def test_the_garbage_collection_from_the_page_needs_a_known_target_and_a_free_lock(lab, tmp_path):
    from antigrafa.runlock import RunLock

    _scheduled(lab, tmp_path)
    with pytest.raises(ConfigError, match="choose the destination"):
        lab.manager.start_gc(None)
    with pytest.raises(ConfigError, match="unknown target"):
        lab.manager.start_gc("nope", dry_run=True)
    lock = RunLock(lab.cfg.scheduler.directory)
    assert lock.try_acquire({"by": "scheduler", "job": "nightly", "what": "backup"})
    try:
        for dry_run in (True, False):  # a count too: it reads what a collection now would
            run = lab.manager.start_gc("local", dry_run=dry_run)
            assert run.state == "waiting"
            assert run.details()["waiting"] == "until nothing else runs: job nightly (started by the scheduler)"
            assert lab.manager.cancel(run.id, "bob")
            _wait(lambda: not run.active)
            assert run.state == "cancelled" and run.outcome is None  # it never started
    finally:
        lock.release()
    assert not lab.manager.status()["busy"]


def test_the_garbage_collection_from_the_page_fails_when_a_backup_cannot_be_read(lab, tmp_path):
    from test_cleanup import _backup

    repo = _scheduled(lab, tmp_path)
    path = _backup(repo, datetime(2026, 11, 1, 22, 30, tzinfo=timezone.utc), guest="2", source="lab", kind="ct")
    (repo.root / path / "scsi0.img.fidx").write_bytes(b"not an index")
    run = lab.manager.start_gc("local")
    _wait(lambda: not run.active)
    assert run.state == "failed" and "stopped, nothing removed" in run.error and run.outcome["state"] == "failed"


def test_the_garbage_collection_from_the_page_holds_the_lock_and_can_be_cancelled(lab, tmp_path, monkeypatch):
    from antigrafa import garbage
    from antigrafa.runlock import RunLock

    _scheduled(lab, tmp_path)
    started, go = threading.Event(), threading.Event()

    def held(cfg, targets, *, dry_run=False, cancel=None, progress=None):
        started.set()
        go.wait(10)
        return [garbage.GcResult(targets[0], cancelled=cancel.is_set())]

    monkeypatch.setattr(garbage, "collect_targets", held)
    run = lab.manager.start_gc("local", user="bob")
    assert started.wait(10)
    holder = RunLock(lab.cfg.scheduler.directory).holder()
    assert holder["what"] == "gc" and holder["job"] == "" and holder["user"] == "bob"
    count = lab.manager.start_gc("local", dry_run=True)
    assert count.state == "waiting"
    assert count.details()["waiting"] == f"until nothing else runs: garbage collection #{run.id} of the web interface"
    assert lab.manager.cancel(count.id, "carol")
    assert lab.manager.cancel(run.id, "carol")
    go.set()
    # The waiting one ends when its thread wakes up ("cancelling" until then): both waited for
    _wait(lambda: not run.active and not count.active)
    assert run.state == "cancelled" and run.cancelled_by == "carol"
    assert count.state == "cancelled" and count.cancelled_by == "carol"
    assert run.report == ["Garbage collection on local: 0 chunk(s) removed (0 B), 0 kept for 0 backup(s) "
                          "(cancelled before the end)"]
    assert not lab.manager.status()["busy"]


def test_the_garbage_collection_from_the_page_that_breaks_fails_its_run(lab, tmp_path, monkeypatch, caplog):
    from antigrafa import garbage

    _scheduled(lab, tmp_path)

    def broken(cfg, targets, *, dry_run=False, cancel=None, progress=None):
        raise RuntimeError("out of memory")

    monkeypatch.setattr(garbage, "collect_targets", broken)
    run = lab.manager.start_gc("local")
    _wait(lambda: not run.active)
    assert run.state == "failed" and run.error == "out of memory" and run.outcome is None
    assert f"gc {run.id} failed: out of memory" in caplog.text
    assert not lab.manager.status()["busy"]


def _three(lab, tmp_path):
    """Three backups of the container in the lab target, oldest first."""
    from test_cleanup import _backup

    repo = _scheduled(lab, tmp_path)
    return repo, [_backup(repo, datetime(2026, 11, d, 22, 30, tzinfo=timezone.utc), guest="2", source="lab",
                          kind="ct", name="dns") for d in (1, 2, 3)]


def test_the_manage_page_lists_every_backup_protected_or_unreadable(lab, tmp_path):
    repo, paths = _three(lab, tmp_path)
    repo.protect(paths[0])
    (repo.root / paths[1] / "manifest.json").write_bytes(b"{")
    listed = lab.manager.catalog("local")
    assert [b["path"] for b in listed] == paths[::-1]  # the most recent first
    newest, broken, oldest = listed
    assert {k: newest[k] for k in ("source", "kind", "id", "name", "protected", "unreadable", "latest")} == {
        "source": "lab", "kind": "ct", "id": "2", "name": "dns", "protected": False, "unreadable": "", "latest": True}
    assert newest["time"] == "2026-11-03T22:30:00+00:00" and newest["size"] > 0 and newest["uuid"]
    assert broken["unreadable"] and not broken["latest"] and broken["size"] == 0
    assert oldest["protected"] and not oldest["latest"]
    assert [b["path"] for b in lab.manager.backups("local")] == [paths[2], paths[0]]  # restore: readable only
    with pytest.raises(ConfigError, match="unknown target"):
        lab.manager.catalog("nope")


def test_the_manage_page_says_what_the_retention_decides_for_each_backup(lab, tmp_path):
    from antigrafa.config import JobConfig

    repo, paths = _three(lab, tmp_path)
    assert all(b["retention"] is None for b in lab.manager.catalog("local"))  # no job: every backup kept
    lab.cfg.jobs = {"nightly": JobConfig(name="nightly", all=True, keep_last=2, schedule="0 2 * * *")}
    repo.protect(paths[0])
    rows = {b["path"]: b["retention"] for b in lab.manager.catalog("local")}
    assert rows == {paths[2]: {"keep": True, "why": "latest"}, paths[1]: {"keep": True, "why": "last (nightly)"},
                    paths[0]: {"keep": True, "why": "protected"}}
    repo.protect(paths[0], False)
    assert lab.manager.catalog("local")[-1]["retention"] == {"keep": False, "why": ""}  # the oldest: deleted
    lab.cfg.jobs["nightly"].keep_last = 0  # a job without a retention: nothing to plan
    lab.cfg.jobs["nightly"].keep_daily = 0
    assert all(b["retention"] is None for b in lab.manager.catalog("local"))


def test_the_manage_page_says_when_the_retention_runs_next(lab, tmp_path):
    from antigrafa.config import JobConfig

    _scheduled(lab, tmp_path)
    info = lab.manager.target_info("local")
    assert info == {"lock_days": 0, "next_retention": None, "last_gc": None}
    lab.cfg.jobs = {
        "nightly": JobConfig(name="nightly", all=True, keep_last=2, every="1h"),  # a backup job deletes nothing
        "weekly": JobConfig(name="weekly", type="prune", every="7d"),
        "off": JobConfig(name="off", type="prune", every="1h", enabled=False),  # never runs
        "gc": JobConfig(name="gc", type="gc", every="1h"),  # not a retention
    }
    nxt = lab.manager.target_info("local")["next_retention"]
    due = datetime.fromisoformat(nxt["time"]) - datetime.now(timezone.utc)
    assert nxt["job"] == "weekly" and abs(due.total_seconds()) < 60  # never run: due now
    del lab.cfg.jobs["nightly"]
    assert lab.manager.target_info("local")["next_retention"]["job"] == "weekly"
    lab.cfg.jobs["weekly"].target = "elsewhere"  # a prune job of another target
    assert lab.manager.target_info("local")["next_retention"] is None


def test_the_manage_page_shows_the_last_garbage_collection_of_the_target(lab, tmp_path):
    from test_cleanup import _backup

    from antigrafa import garbage

    repo = _scheduled(lab, tmp_path)
    repo.delete_backup(_backup(repo, datetime(2026, 11, 1, tzinfo=timezone.utc), source="lab"))
    garbage.collect_targets(lab.cfg, ["local"], dry_run=True)  # a count is not a collection
    assert lab.manager.target_info("local")["last_gc"] is None
    garbage.collect_targets(lab.cfg, ["local"])
    last = lab.manager.target_info("local")["last_gc"]
    assert last["removed"] == 2 and last["removed_bytes"] > 0 and last["backups"] == 0
    assert not last["cancelled"] and last["error"] == "" and datetime.fromisoformat(last["finished"])


def test_backups_protected_and_unprotected_from_the_page(lab, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    repo, paths = _three(lab, tmp_path)
    uuid = next(b["uuid"] for b in lab.manager.catalog("local") if b["path"] == paths[1])
    assert lab.manager.protect("local", [paths[0], uuid]) == [paths[0], paths[1]]  # a name or a UUID
    assert lab.manager.protect("local", [paths[0]]) == []  # already
    assert [b["protected"] for b in lab.manager.catalog("local")] == [False, True, True]
    assert f"local: backup {paths[0]} protected" in caplog.text
    assert lab.manager.protect("local", [paths[1]], protected=False) == [paths[1]]
    with pytest.raises(ConfigError, match="no backup"):  # one unknown: nothing changed
        lab.manager.protect("local", [paths[2], "lab/ct/2/2026-01-01T00-00-00Z"])
    assert not repo.is_protected(repo.root / paths[2])
    with pytest.raises(ConfigError, match="choose the backups to unprotect"):
        lab.manager.protect("local", [], protected=False)


def test_backups_deleted_from_the_page_after_a_dry_run(lab, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    repo, paths = _three(lab, tmp_path)
    plan = lab.manager.delete("local", [paths[2], paths[0]], user="alice", dry_run=True)
    assert plan["target"] == "local" and plan["backups"] == [paths[2], paths[0]] and plan["size"] > 0
    assert plan["warnings"] == [f"CT 2 (dns) from lab: its latest backup deleted; the next one starts from {paths[1]}"]
    assert len(lab.manager.catalog("local")) == 3  # nothing done
    done = lab.manager.delete("local", [paths[2], paths[0]], user="alice")
    assert done["deleted"] == [paths[2], paths[0]] and done["failed"] == [] and done["warnings"] == plan["warnings"]
    assert [b["path"] for b in lab.manager.catalog("local")] == [paths[1]]
    assert f"backup {paths[0]} deleted (CT 2 (dns), by the web page, alice)" in caplog.text
    assert (repo.root / ".instance.json").exists()  # the folder made this machine's first
    assert not lab.manager.status()["busy"]  # the run lock given back


def test_backups_deleted_from_the_page_with_their_space_freed(lab, tmp_path, caplog):
    from test_cleanup import _chunks

    caplog.set_level(logging.INFO)
    repo, paths = _three(lab, tmp_path)
    before = _chunks(repo)
    started = lab.manager.delete("local", [paths[0], paths[1]], user="alice", free=True)
    run = lab.manager.run(started["run"])
    assert run.kind == "delete" and run.target == "local" and run.user == "alice"
    _wait(lambda: not run.active)
    assert run.state == "ok" and run.error == ""
    assert [b["path"] for b in lab.manager.catalog("local")] == [paths[2]]
    assert len(_chunks(repo)) == len(before) - 2  # their own chunks; the shared one stays
    assert run.outcome["deleted"] == 2 and run.outcome["removed"] == 2 and run.outcome["failed"] == 0
    assert run.report[0] == "2 backup(s) deleted" and run.report[1].startswith(
        "Space freed on local: 2 chunk(s) removed (") and run.report[1].endswith("1 still used by other backups")
    progress = run.details()["progress"] or run.progress.snapshot()
    assert progress["unit"] == "items" and progress["done"] == progress["total"] == 1 + 3  # 1 backup left, 3 chunks
    assert f"backup {paths[0]} deleted (CT 2 (dns), by the web page, alice)" in caplog.text
    assert (repo.root / ".instance.json").exists() and not lab.manager.status()["busy"]


def test_a_deletion_that_cannot_free_the_space_fails_but_deletes(lab, tmp_path):
    repo, paths = _three(lab, tmp_path)
    (repo.root / paths[2] / "manifest.json").write_bytes(b"{")
    run = lab.manager.run(lab.manager.delete("local", [paths[0]], free=True)["run"])
    _wait(lambda: not run.active)
    assert run.state == "failed" and run.error.startswith("no chunk removed, a backup left cannot be read")
    assert len(lab.manager.catalog("local")) == 2 and run.report[0] == "1 backup(s) deleted"


def test_a_deletion_with_free_is_checked_at_once_then_waits_for_its_turn(lab, tmp_path):
    from antigrafa.runlock import RunLock

    repo, paths = _three(lab, tmp_path)
    repo.protect(paths[0])
    with pytest.raises(ConfigError, match=f"{paths[0]} is protected"):
        lab.manager.delete("local", [paths[0]], free=True)
    with pytest.raises(ConfigError, match="unknown target"):
        lab.manager.delete("nope", [paths[1]], free=True)
    assert lab.manager.status()["runs"] == []
    lock = RunLock(lab.cfg.scheduler.directory)
    assert lock.try_acquire({"by": "scheduler", "job": "nightly", "what": "backup"})
    try:
        run = lab.manager.run(lab.manager.delete("local", [paths[1]], free=True)["run"])
        assert run.state == "waiting"
        assert run.details()["waiting"] == "until nothing else runs: job nightly (started by the scheduler)"
        time.sleep(0.2)
        assert len(lab.manager.catalog("local")) == 3  # nothing deleted while it waits
    finally:
        lock.release()
    _wait(lambda: not run.active)
    assert run.state == "ok" and len(lab.manager.catalog("local")) == 2


def test_a_deletion_with_free_holds_the_lock_and_can_be_cancelled(lab, tmp_path, monkeypatch):
    from antigrafa import garbage

    _, paths = _three(lab, tmp_path)
    started, go = threading.Event(), threading.Event()
    real = garbage.delete_and_free

    def held(repo, chosen, **kwargs):
        started.set()
        go.wait(10)
        return real(repo, chosen, **kwargs)

    monkeypatch.setattr(garbage, "delete_and_free", held)
    run = lab.manager.run(lab.manager.delete("local", [paths[0]], user="bob", free=True)["run"])
    assert started.wait(10)
    gc = lab.manager.start_gc("local")  # waits for the deletion
    assert gc.state == "waiting"
    assert gc.details()["waiting"] == f"until nothing else runs: deletion #{run.id} of the web interface"
    assert lab.manager.cancel(gc.id, "carol")
    assert lab.manager.cancel(run.id, "carol")
    go.set()
    _wait(lambda: not run.active and not gc.active)
    assert gc.state == "cancelled" and gc.report == []
    assert run.state == "cancelled" and run.cancelled_by == "carol" and len(lab.manager.catalog("local")) == 3
    assert run.report == ["0 backup(s) deleted",
                          "Space on local not freed: cancelled: the space is freed by the next garbage collection"]


def test_a_backup_not_deleted_with_free_is_reported(lab, tmp_path, monkeypatch):
    _, paths = _three(lab, tmp_path)
    real = Repository.delete_backup

    def flaky(self, name):
        if name == paths[0]:
            raise OSError("device busy")
        real(self, name)

    monkeypatch.setattr(Repository, "delete_backup", flaky)
    run = lab.manager.run(lab.manager.delete("local", [paths[0], paths[1]], free=True)["run"])
    _wait(lambda: not run.active)
    assert run.state == "failed" and run.error == "1 backup(s) not deleted"
    assert run.report[:2] == ["1 backup(s) deleted, 1 failed", f"{paths[0]}: not deleted: device busy"]


def test_the_page_never_deletes_a_protected_backup_and_says_why(lab, tmp_path):
    repo, paths = _three(lab, tmp_path)
    repo.protect(paths[0])
    for dry_run in (True, False):
        with pytest.raises(ConfigError, match=f"{paths[0]} is protected: antigrafa unprotect"):
            lab.manager.delete("local", [paths[1], paths[0]], dry_run=dry_run)
    assert len(lab.manager.catalog("local")) == 3 and not lab.manager.status()["busy"]
    with pytest.raises(ConfigError, match="choose the backups to delete"):
        lab.manager.delete("local", [])


def test_a_deletion_that_fails_is_reported_and_the_others_still_deleted(lab, tmp_path, monkeypatch):
    repo, paths = _three(lab, tmp_path)
    real = Repository.delete_backup

    def flaky(self, name):
        if name == paths[0]:
            raise OSError("device busy")
        real(self, name)

    monkeypatch.setattr(Repository, "delete_backup", flaky)
    done = lab.manager.delete("local", [paths[0], paths[1]])
    assert done["deleted"] == [paths[1]] and done["failed"] == [{"path": paths[0], "error": "device busy"}]


def test_a_backup_started_while_the_page_deletes_waits_for_the_deletion(lab, tmp_path, monkeypatch):
    _, paths = _three(lab, tmp_path)
    deleting, go = threading.Event(), threading.Event()
    real = Repository.delete_backup

    def slow(self, name):
        deleting.set()
        go.wait(10)
        real(self, name)

    monkeypatch.setattr(Repository, "delete_backup", slow)
    worker = threading.Thread(target=lab.manager.delete, args=("local", [paths[0]]))
    worker.start()
    try:
        assert deleting.wait(10)
        run = lab.manager.start(source="lab", target=None, every=True)
        assert run.state == "waiting" and run.details()["waiting"].startswith("for a free run slot")
        time.sleep(0.2)
        assert run.state == "waiting"
    finally:
        go.set()
        worker.join(10)
    lab.gate.go.set()
    _wait(lambda: not run.active)
    assert run.state == "ok" and not lab.manager.status()["busy"]
    assert len(lab.manager.catalog("local")) == 2 + 2  # one deleted, then a backup of each guest


def test_a_deletion_from_the_page_waits_while_the_scheduler_runs(lab, tmp_path):
    from antigrafa.runlock import RunLock

    _, paths = _three(lab, tmp_path)
    lock = RunLock(lab.cfg.scheduler.directory)
    assert lock.try_acquire({"by": "scheduler", "job": "nightly", "what": "backup"})
    try:
        assert lab.manager.delete("local", [paths[0]], dry_run=True)["backups"] == [paths[0]]  # no lock needed
        answer = lab.manager.delete("local", [paths[0]], user="bob")
        run = lab.manager.run(answer["run"])  # it cannot delete at once: a run that waits
        assert run.kind == "delete" and run.state == "waiting"
        time.sleep(0.2)
        assert len(lab.manager.catalog("local")) == 3
    finally:
        lock.release()
    _wait(lambda: not run.active)
    assert run.state == "ok" and run.report == ["1 backup(s) deleted"]
    assert len(lab.manager.catalog("local")) == 2


def _retention(lab, tmp_path, **keys):
    """_three, and a backup job of the container on lab's target with a retention."""
    from antigrafa.config import JobConfig

    repo, paths = _three(lab, tmp_path)
    keys.setdefault("keep_last", 1)
    lab.cfg.jobs["dns"] = JobConfig(name="dns", guests=["2"], target="local", schedule="0 2 * * *", **keys)
    return repo, paths


def test_the_retention_previewed_then_applied_from_the_page(lab, tmp_path, caplog):
    from antigrafa import scheduler as sched

    caplog.set_level(logging.INFO)
    repo, paths = _retention(lab, tmp_path)
    repo.protect(paths[0])
    plan = lab.manager.retention_preview("local")
    assert plan["target"] == "local" and plan["jobs"] == ["dns"] and plan["error"] == ""
    assert plan["delete"] == 1 and plan["kept"] == 2 and plan["size"] > 0
    [guest] = plan["guests"]
    assert guest["label"] == "CT 2 (dns) from lab" and guest["jobs"] == ["dns"]
    assert [(b["path"], b["why"]) for b in guest["keep"]] == [(paths[2], "latest"), (paths[0], "protected")]
    assert [b["path"] for b in guest["remove"]] == [paths[1]]
    assert guest["remove"][0]["time"] == "2026-11-02T22:30:00+00:00"
    assert len(lab.manager.catalog("local")) == 3  # nothing done
    run = lab.manager.start_prune("local", [paths[1]], user="alice")
    assert run.kind == "prune" and run.job == "" and run.target == "local"
    _wait(lambda: not run.active)
    assert run.state == "ok" and run.error == ""
    assert [b["path"] for b in lab.manager.catalog("local")] == [paths[2], paths[0]]
    assert run.outcome["deleted"] == 1 and run.outcome["kept"] == 2 and run.outcome["user"] == "alice"
    assert run.report == ["Retention on local: 1 backup(s) deleted, 2 kept, 1 guest(s)"]
    assert f"backup {paths[1]} deleted (CT 2 (dns), by the web page, alice)" in caplog.text
    assert sched.read_job_state(lab.cfg.scheduler.directory, "dns") in (None, {})  # no job run
    assert not lab.manager.status()["busy"]


def test_the_retention_deletes_only_what_the_preview_showed(lab, tmp_path):
    _, paths = _retention(lab, tmp_path)
    [guest] = lab.manager.retention_preview("local")["guests"]
    assert [b["path"] for b in guest["remove"]] == [paths[1], paths[0]]
    run = lab.manager.start_prune("local", [paths[0]])  # the preview was before paths[1] was due
    _wait(lambda: not run.active)
    assert run.state == "ok" and [b["path"] for b in lab.manager.catalog("local")] == [paths[2], paths[1]]
    assert run.report[-1] == "1 backup(s) due since the preview kept: deleted next time"


def test_the_retention_preview_without_a_job_or_a_target(lab, tmp_path):
    _, paths = _three(lab, tmp_path)
    assert lab.manager.retention_preview("local") == {"target": "local", "jobs": [], "guests": [], "delete": 0,
                                                       "size": 0, "kept": 0, "error": ""}
    with pytest.raises(ConfigError, match="choose the destination"):
        lab.manager.retention_preview(None)
    with pytest.raises(ConfigError, match="unknown target"):
        lab.manager.retention_preview("nope")
    with pytest.raises(ConfigError, match="choose the destination"):
        lab.manager.start_prune("", [paths[0]])
    with pytest.raises(ConfigError, match="the preview deletes nothing: nothing to apply"):
        lab.manager.start_prune("local", [])
    with pytest.raises(ConfigError, match="unknown target"):
        lab.manager.start_prune("nope", [paths[0]])
    assert not lab.manager.status()["busy"] and lab.manager.status()["runs"] == []


def test_the_retention_waits_while_the_scheduler_runs_but_is_previewed(lab, tmp_path):
    from antigrafa.runlock import RunLock

    _, paths = _retention(lab, tmp_path)
    lock = RunLock(lab.cfg.scheduler.directory)
    assert lock.try_acquire({"by": "scheduler", "job": "nightly", "what": "backup"})
    try:
        assert lab.manager.retention_preview("local")["delete"] == 2  # no lock needed
        run = lab.manager.start_prune("local", paths[:2])
        assert run.state == "waiting"
        time.sleep(0.2)
        assert len(lab.manager.catalog("local")) == 3
    finally:
        lock.release()
    _wait(lambda: not run.active)
    assert run.state == "ok" and len(lab.manager.catalog("local")) == 1


def test_the_retention_from_the_page_reports_a_failed_deletion(lab, tmp_path, monkeypatch):
    _, paths = _retention(lab, tmp_path)
    real = Repository.delete_backup

    def flaky(self, name):
        if name == paths[0]:
            raise OSError("device busy")
        real(self, name)

    monkeypatch.setattr(Repository, "delete_backup", flaky)
    run = lab.manager.start_prune("local", paths[:2])
    _wait(lambda: not run.active)
    assert run.state == "failed" and run.error == "1 backup(s) not deleted"
    assert run.outcome["deleted"] == 1 and run.outcome["failed"] == 1
    assert run.report == ["Retention on local: 1 backup(s) deleted, 1 failed, 1 kept, 1 guest(s)"]


def _backed_up(lab):
    """A backup of the container in the lab repository; its listing entry."""
    run = lab.manager.start(source="lab", target=None, guests=["2"], user="alice")
    _wait(lambda: not run.active)
    [backup] = lab.manager.backups("local")
    return backup


class FakeRestore:
    """Stands for the engine's restore_guest: holds until the test lets it go."""

    def __init__(self, error=None):
        self.calls, self.error = [], error
        self.started, self.go = threading.Event(), threading.Event()

    def __call__(self, platform, repo, backup, request, progress, cancel, locks=None):
        self.calls.append((platform, backup, request))
        self.locks = locks
        with progress.task(100, name="rootfs") as task:
            task.advance(40)
            self.started.set()
            self.go.wait(10)
        if cancel.is_set():
            raise PlatformError("cancelled")
        if self.error:
            raise self.error
        return f"CT {request.guest_id} restored on h2 (1 disk(s)); not started"


def test_manager_lists_the_backups_of_a_target(lab):
    backup = _backed_up(lab)
    assert backup["path"].startswith("lab/ct/2/") and "\\" not in backup["path"]
    assert {k: backup[k] for k in ("source", "kind", "id", "name", "host", "size")} == {
        "source": "lab", "kind": "ct", "id": "2", "name": "dns", "host": "h2", "size": 5000}
    assert backup["time"] and backup["disks"] == [{"key": "rootfs", "volume": "memory:rootfs", "size": 5000}]
    with pytest.raises(ConfigError, match="unknown target"):
        lab.manager.backups("nope")


def test_manager_restores_a_backup_named_by_its_uuid(lab, monkeypatch):
    backup = _backed_up(lab)
    import uuid

    assert uuid.UUID(backup["uuid"]).version == 4  # from its manifest
    fake = FakeRestore()
    fake.go.set()
    monkeypatch.setattr(manager_module, "restore_guest", fake)
    run = lab.manager.start_restore(target=None, backup=backup["uuid"], user="bob")
    _wait(lambda: not run.active)
    assert fake.calls[0][1] == backup["path"]  # the engine gets its name
    # The locks shared with the backups: a backup of the guest it replaces runs first
    assert fake.locks == locks_dir(lab.cfg.scheduler.directory)
    assert run.details()["backup"] == backup["path"]
    with pytest.raises(ConfigError, match="no backup 00000000-0000-4000-8000-000000000000 in target local"):
        lab.manager.start_restore(target=None, backup="00000000-0000-4000-8000-000000000000", user="bob")


def test_manager_skips_a_backup_whose_manifest_cannot_be_read(lab, tmp_path, monkeypatch):
    backup = _backed_up(lab)
    (tmp_path / "repo" / "testhost" / backup["path"] / "manifest.json").write_bytes(b"{")
    assert lab.manager.backups("local") == []  # never a page that fails for one backup
    monkeypatch.setattr(manager_module, "restore_guest", lambda *a: pytest.fail("never started"))
    with pytest.raises(ConfigError, match=f"{backup['path']}: manifest unreadable"):
        lab.manager.start_restore(target=None, backup=backup["path"], user="bob")
    assert not lab.manager.status()["busy"]


def test_manager_restores_a_backup_and_reports_it(lab, monkeypatch):
    backup = _backed_up(lab)
    fake = FakeRestore()
    monkeypatch.setattr(manager_module, "restore_guest", fake)
    m = lab.manager
    run = m.start_restore(target=None, backup=backup["path"], user="bob")  # no id: the original one
    fake.started.wait(10)
    status = m.status()
    assert status["busy"] and status["runs"][0]["kind"] == "restore" and status["runs"][0]["guest"] == "CT 2 (dns)"
    # One run slot: a backup started now waits for the restore; cancelled, it never starts
    waiting = m.start(source="lab", target=None, every=True, user="carol")
    assert waiting.state == "waiting" and f"restore #{run.id} of the web interface" in waiting.details()["waiting"]
    assert m.cancel(waiting.id, "carol")
    _wait(lambda: not waiting.active)
    assert waiting.state == "cancelled" and waiting.results == [] and lab.platform.snapshots == set()
    assert any("backup %d: cancel requested by carol" % waiting.id in line for line in waiting.logs)
    details = run.details()
    assert details["backup"] == backup["path"] and details["user"] == "bob"
    assert details["restore"] == {"guest_id": "2", "host": "", "storage": "", "mode": "new", "stop": "",
                                  "start": False}
    assert details["progress"]["tasks"][0]["name"] == "rootfs"
    fake.go.set()
    _wait(lambda: not run.active)
    assert run.state == "ok" and run.message == "CT 2 restored on h2 (1 disk(s)); not started"
    assert run.summary()["guests_ok"] == 1 and not m.status()["busy"]
    platform, path, request = fake.calls[0]
    assert platform is lab.platform and path == backup["path"] and lab.opened[-1] == "lab"  # its own source

    fake.go.clear()
    fake.started.clear()
    run = m.start_restore(target="local", backup=backup["path"], guest_id="902", host="h1", storage="ZFS",
                          mode="overwrite", stop="force-stop", start=True, user="bob")
    fake.go.set()
    _wait(lambda: not run.active)
    request = fake.calls[-1][2]
    assert (request.guest_id, request.host, request.storage, request.overwrite, request.disk_only,
            request.stop, request.start) == ("902", "h1", "ZFS", True, False, "force-stop", True)
    assert run.guests[0].host == "h1"


def test_manager_restore_cancel_and_failure(lab, monkeypatch):
    backup = _backed_up(lab)
    fake = FakeRestore()
    monkeypatch.setattr(manager_module, "restore_guest", fake)
    m = lab.manager
    run = m.start_restore(target=None, backup=backup["path"], mode="disk-only", user="bob")
    fake.started.wait(10)
    assert m.cancel(run.id, "carol")
    fake.go.set()
    _wait(lambda: not run.active)
    assert run.state == "cancelled" and run.cancelled_by == "carol" and run.error == "cancelled"
    assert any("restore %d: cancel requested by carol" % run.id in line for line in run.logs)

    fake = FakeRestore(PlatformError("id 2 is taken"))
    fake.go.set()
    monkeypatch.setattr(manager_module, "restore_guest", fake)
    run = m.start_restore(target=None, backup=backup["path"], user="bob")
    _wait(lambda: not run.active)
    assert run.state == "failed" and run.error == "id 2 is taken" and run.summary()["guests_failed"] == 1
    assert any("restore %d failed: id 2 is taken" % run.id in line for line in run.logs)


def test_manager_runs_stay_listed_after_a_restart(lab, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="antigrafa")  # as the server does: the run's log is kept
    backup = _backed_up(lab)  # a backup by alice
    fake = FakeRestore(PlatformError("id 2 is taken"))
    fake.go.set()
    monkeypatch.setattr(manager_module, "restore_guest", fake)
    run = lab.manager.start_restore(target=None, backup=backup["path"], user="bob")
    _wait(lambda: not run.active)
    before = lab.manager.status()["runs"]
    assert [(r["kind"], r["state"]) for r in before] == [("restore", "failed"), ("backup", "ok")]

    restarted = BackupManager("antigrafa.toml", load=lambda path: lab.cfg)  # the server started again
    try:
        after = restarted.status()["runs"]
        keys = ("kind", "user", "source", "target", "state", "started", "finished", "guests_ok", "guests_failed")
        assert [{k: r[k] for k in keys} for r in after] == [{k: r[k] for k in keys} for r in before]
        details = restarted.run(after[1]["id"]).details()
        assert details["results"][0]["guest"]["id"] == "2" and details["progress"] is None
        assert any(line.startswith("Total: 1 guest(s), 1 OK") for line in details["report"])
        assert details["logs"]  # the log of the run, too
        details = restarted.run(after[0]["id"]).details()
        assert details["error"] == "id 2 is taken" and details["backup"] == backup["path"]
        assert details["restore"]["guest_id"] == "2"
    finally:
        restarted.close()


def test_manager_run_cut_by_a_crash_shows_as_failed_after_a_restart(lab):
    run = lab.manager.start(source="lab", target=None, every=True, user="alice")
    lab.gate.reading.wait(10)
    [own] = lab.manager.status()["runs"]  # its file is there, but this server shows its own run
    assert own["state"] == "running" and own["id"] == run.id and "external" not in own

    # The machine stops: the file still says "running", and nothing writes it any more
    path = lab.cfg.scheduler.directory / "runs" / f"{run.uid}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["heartbeat"] = (datetime.now().astimezone() - timedelta(minutes=5)).isoformat()
    restarted = BackupManager("antigrafa.toml", load=lambda p: lab.cfg)
    try:
        path.write_text(json.dumps(data), encoding="utf-8")
        [shown] = restarted.status()["runs"]
        assert shown["state"] == "failed" and shown["user"] == "alice"
        assert "stopped before the end" in restarted.run(shown["id"]).details()["error"]
    finally:
        restarted.close()


def test_manager_cannot_write_its_runs_but_still_runs(lab, tmp_path, caplog):
    from antigrafa.config import SchedulerConfig

    blocker = tmp_path / "s"
    blocker.mkdir()
    (blocker / "runs").write_text("not a directory")
    lab.cfg.scheduler = SchedulerConfig(data_dir=str(blocker))
    lab.gate.go.set()
    run = lab.manager.start(source="lab", target=None, every=True, user="alice")
    _wait(lambda: not run.active)
    assert run.state == "ok"
    assert "not listed after a restart" in caplog.text


def test_the_manager_lists_restore_locations_of_a_source(lab, monkeypatch):
    with pytest.raises(PlatformError, match="not supported on memory"):  # the base platform
        lab.manager.restore_locations("lab", "vm")
    monkeypatch.setattr(lab.platform, "restore_locations", lambda kind: [{"host": "h1", "kind": kind}], raising=False)
    assert lab.manager.restore_locations("lab", "ct") == [{"host": "h1", "kind": "ct"}]
    assert lab.opened[-1] == "lab"
    with pytest.raises(ConfigError, match="unknown guest kind"):
        lab.manager.restore_locations("lab", "")


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"mode": "replace"}, "unknown restore mode"),
        ({"mode": "overwrite", "stop": "now"}, "unknown stop mode"),
        ({"stop": "stop"}, "only applies when replacing it"),
        ({"mode": "disk-only", "start": True}, "nothing to start"),
        ({"guest_id": "abc"}, "is not a guest id"),
        ({"backup": "../outside"}, "invalid backup path"),
        ({"backup": "lab/ct/2/2000-01-01T00-00-00Z"}, "no backup lab/ct/2/2000-01-01T00-00-00Z in target local"),
        ({"target": "nope"}, "unknown target"),
    ],
)
def test_manager_restore_refused_before_it_starts(lab, monkeypatch, options, message):
    backup = _backed_up(lab)
    monkeypatch.setattr(manager_module, "restore_guest", lambda *a: pytest.fail("never started"))
    with pytest.raises(ConfigError, match=message):
        lab.manager.start_restore(**{"target": None, "backup": backup["path"], **options})
    assert not lab.manager.status()["busy"]  # a refused restore never blocks the next run


# --------------------------------------------------------------------------- pages and API


@pytest.fixture(scope="session")
def web_config(tmp_path_factory):
    base = tmp_path_factory.mktemp("web")
    cfg = Config(
        sources={},
        targets={"local": TargetConfig(name="local", path=str(base / "repo"))},
        tuning=Tuning(),
        web=WebConfig(listen="127.0.0.1", port=1, data_dir=str(base / "data"),
                      allowed_hosts=["testserver", "127.0.0.1", "localhost"]),
    )
    server.setup(cfg, str(base / "antigrafa.toml"))  # Django: once per process
    from django.test import override_settings

    # Password hashing is slow on purpose; the tests do not need it to be
    fast = override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
    fast.enable()
    yield cfg
    fast.disable()


class FakeManager:
    def __init__(self):
        self.started = []
        self.cancelled = []
        self.error = None
        self.run_obj = manager_module.Run(7, "alice", "lab", "local", [GUESTS[0]])
        self.waiting = [{"id": "q1", "position": 1, "label": "backup #8 of the web interface", "run": 8},
                        {"id": "q2", "position": 2, "label": "job nightly (started by the scheduler)", "run": None}]
        self.moved = []

    def choices(self):
        if self.error:
            raise self.error
        return {"sources": ["lab"], "targets": ["local", "nas"]}

    def guests(self, source):
        if self.error:
            raise self.error
        return [manager_module.guest_dict(g) for g in GUESTS]

    def status(self):
        return {"busy": True, "runs": [self.run_obj.summary()], "queue": self.waiting}

    def queue(self):
        return self.waiting

    def move_queued(self, entry_id, offset, user=""):
        self.moved.append((entry_id, offset, user))
        return entry_id == "q2"

    def cancel_queued(self, entry_id, user=""):
        self.moved.append((entry_id, "cancel", user))
        return entry_id == "q1"

    def running(self):
        return [{**self.run_obj.summary(), "progress": None}]

    def overview(self):
        if self.error:
            raise self.error
        return {"machine": {"hostname": "pbs"}, "backups": {"runs": 0}, "sources": [], "disks": []}

    def run(self, run_id):
        return self.run_obj if run_id == 7 else None

    def start(self, **kwargs):
        if self.error:
            raise self.error
        self.started.append(kwargs)
        return self.run_obj

    def cancel(self, run_id, user):
        self.cancelled.append((run_id, user))
        return run_id == 7

    def backups(self, target):
        if self.error:
            raise self.error
        self.listed = target
        return [{"path": "lab/ct/2/2026-11-21T20-40-09Z", "source": "lab", "kind": "ct", "id": "2"}]

    def restore_locations(self, source, kind):
        if self.error:
            raise self.error
        return [{"host": "h1", "online": True, "storages": [], "source": source, "kind": kind}]

    def start_restore(self, **kwargs):
        if self.error:
            raise self.error
        self.restores = getattr(self, "restores", []) + [kwargs]
        return self.run_obj

    def jobs(self):
        if self.error:
            raise self.error
        return {"scheduler": {"alive": False, "queue": [], "running": None},
                "jobs": [{"name": "nightly", "what": "every guest of lab -> local", "schedule": "cron 0 2 * * *"}]}

    def start_job(self, name, user=""):
        if self.error:
            raise self.error
        self.jobs_run = getattr(self, "jobs_run", []) + [(name, user)]
        return self.run_obj

    def catalog(self, target):
        if self.error:
            raise self.error
        return [{"path": "lab/ct/2/2026-11-21T20-40-09Z", "target": target, "protected": True}]

    def target_info(self, target):
        return {"lock_days": 180 if target == "locked" else 0, "next_retention": None, "last_gc": None}

    def protect(self, target, names, protected=True):
        if self.error:
            raise self.error
        self.protected = getattr(self, "protected", []) + [(target, names, protected)]
        return names

    def delete(self, target, names, user="", dry_run=False, free=False):
        if self.error:
            raise self.error
        self.deleted = getattr(self, "deleted", []) + [(target, names, user, dry_run)]
        if free and not dry_run:
            return {"run": 7}
        if dry_run:
            return {"target": target or "local", "backups": names, "size": 1, "warnings": []}
        return {"target": target or "local", "deleted": names, "failed": [], "warnings": []}

    def retention_preview(self, target):
        if self.error:
            raise self.error
        return {"target": target, "jobs": ["dns"], "guests": [], "delete": 0, "size": 0, "kept": 0, "error": ""}

    def start_prune(self, target, backups, user=""):
        if self.error:
            raise self.error
        self.pruned = getattr(self, "pruned", []) + [(target, backups, user)]
        return self.run_obj

    def start_gc(self, target, user="", dry_run=False):
        if self.error:
            raise self.error
        self.collected = getattr(self, "collected", []) + [(target, user, dry_run)]
        return self.run_obj


@pytest.fixture
def client(web_config):
    from django.contrib.auth import get_user_model
    from django.test import Client

    model = get_user_model()
    if not model.objects.filter(username="alice").exists():
        server.add_user(web_config, "x", "alice", PASSWORD)
    fake = FakeManager()
    views.set_manager(fake)
    c = Client()
    c.fake = fake
    yield c
    views.set_manager(None)


def _login(c):
    assert c.login(username="alice", password=PASSWORD)


def test_pages_require_a_login(client):
    response = client.get("/")
    assert response.status_code == 302 and response["Location"].startswith("/login/")
    assert client.get("/login/").status_code == 200
    for url in ("/api/status", "/api/guests"):
        response = client.get(url)
        assert response.status_code == 401 and response.json() == {"error": "not logged in"}
    assert client.post("/api/backups", "{}", content_type="application/json").status_code == 401


def test_index_page_lists_sources_and_targets(client):
    _login(client)
    page = client.get("/jobs/").content.decode()
    assert "<option>lab</option>" in page and "<option>nas</option>" in page
    assert 'name="csrf-token"' in page
    client.fake.error = ConfigError("bad config")
    assert "Configuration: bad config" in client.get("/jobs/").content.decode()


def test_the_status_and_guests_apis_answer_a_logged_in_user(client):
    _login(client)
    client.fake.run_obj.add_log("hello")
    data = client.get("/api/status").json()
    assert data["busy"] and data["run"]["id"] == 7 and data["run"]["logs"] == ["hello"]
    assert client.get("/api/status?run=7&logs_after=1").json()["run"]["logs"] == []
    assert client.get("/api/status?run=bad").json()["run"]["id"] == 7  # unknown: the latest
    assert [g["id"] for g in client.get("/api/guests?source=lab").json()["guests"]] == ["1", "2"]
    client.fake.error = AccessDenied("no right")
    assert client.get("/api/guests").status_code == 403


def test_a_backup_is_started_and_cancelled_through_the_api(client):
    _login(client)
    body = {"source": "lab", "target": "", "all": True, "exclude": ["2"]}
    response = client.post("/api/backups", json.dumps(body), content_type="application/json")
    assert response.status_code == 202 and response.json() == {"run": 7}
    assert client.fake.started == [
        {"source": "lab", "target": None, "guests": [], "every": True, "exclude": ["2"], "user": "alice"}
    ]
    assert client.post("/api/backups/7/cancel").json() == {"run": 7, "state": "cancelling"}
    assert client.post("/api/backups/8/cancel").status_code == 409
    assert client.fake.cancelled == [(7, "alice"), (8, "alice")]
    assert client.get("/api/backups/7/cancel").status_code == 405  # never by a simple link


def test_the_queue_api_lists_moves_and_cancels(client):
    _login(client)
    client.fake.moved = []
    assert [q["id"] for q in client.get("/api/queue").json()["queue"]] == ["q1", "q2"]
    assert client.get("/api/status").json()["queue"][0]["run"] == 8
    up = client.post("/api/queue/q2/move", json.dumps({"direction": "up"}), content_type="application/json")
    assert up.status_code == 200 and up.json()["queue"][0]["id"] == "q1"
    down = client.post("/api/queue/q1/move", json.dumps({"direction": "down"}), content_type="application/json")
    assert down.status_code == 409 and "no longer waits" in down.json()["error"]
    bad = client.post("/api/queue/q1/move", json.dumps({"direction": "top"}), content_type="application/json")
    assert bad.status_code == 400 and "up" in bad.json()["error"]
    assert client.post("/api/queue/q1/cancel").status_code == 200
    assert client.post("/api/queue/q2/cancel").status_code == 409
    assert client.fake.moved == [("q2", -1, "alice"), ("q1", 1, "alice"), ("q1", "cancel", "alice"),
                                 ("q2", "cancel", "alice")]
    assert client.get("/api/queue/q1/cancel").status_code == 405  # never by a simple link


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ("not json", 400),
        ("[1]", 400),
        (json.dumps({"source": 3}), 400),
        (json.dumps({"guests": "1"}), 400),
    ],
)
def test_start_rejects_bad_requests(client, body, status):
    _login(client)
    assert client.post("/api/backups", body, content_type="application/json").status_code == status
    assert client.fake.started == []


@pytest.mark.parametrize(
    ("error", "status"),
    [(Busy("running"), 409), (AccessDenied("rights"), 403), (ConfigError("config"), 400), (OSError("nfs"), 502)],
)
def test_start_errors_become_json(client, error, status):
    _login(client)
    client.fake.error = error
    response = client.post("/api/backups", "{}", content_type="application/json")
    assert response.status_code == status and response.json() == {"error": str(error)}


def test_backups_listed_for_the_restore(client):
    assert client.get("/api/backups?target=nas").status_code == 401
    _login(client)
    data = client.get("/api/backups?target=nas").json()
    assert data["backups"][0]["path"] == "lab/ct/2/2026-11-21T20-40-09Z" and client.fake.listed == "nas"
    client.get("/api/backups")
    assert client.fake.listed is None  # the default target
    assert client.put("/api/backups").status_code == 405
    client.fake.error = OSError("nas gone")
    assert client.get("/api/backups").status_code == 502


def test_the_restore_locations_api_lists_nodes_and_storages(client):
    assert client.get("/api/restore-locations?source=lab&kind=ct").status_code == 401
    _login(client)
    [location] = client.get("/api/restore-locations?source=lab&kind=ct").json()["locations"]
    assert (location["host"], location["source"], location["kind"]) == ("h1", "lab", "ct")
    assert client.get("/api/restore-locations?kind=vm").json()["locations"][0]["source"] is None  # default source
    assert client.post("/api/restore-locations").status_code == 405
    client.fake.error = PlatformError("pve unreachable")
    assert client.get("/api/restore-locations?kind=vm").status_code == 502


def test_restore_has_its_own_page(client):
    response = client.get("/restore/")
    assert response.status_code == 302 and response["Location"].startswith("/login/")
    _login(client)
    page = client.get("/restore/").content.decode()
    assert "Restore a guest" in page and 'id="restore-target"' in page and "/api/restores" in page
    assert "<option>nas</option>" in page and 'const PAGE = "restore"' in page
    assert "Start a backup" not in page and "Recent restores" in page
    assert '<a href="/restore/" aria-current="page">Restore</a>' in page
    backup = client.get("/jobs/").content.decode()
    assert "Start a backup" in backup and 'const PAGE = "jobs"' in backup and "Recent backups" in backup
    assert "Restore a guest" not in backup and 'id="restore-target"' not in backup
    assert '<a href="/jobs/" aria-current="page">Jobs</a>' in backup and 'href="/restore/"' in backup
    assert "<title>Jobs · Antigrafa</title>" in backup and ">Backup</a>" not in backup
    assert 'const PAGE_RUN = PAGE === "restore" ? "restore" : "backup"' in backup  # "A backup started now..."
    old = client.get("/backup/")  # its former address, in a bookmark
    assert old.status_code == 301 and old["Location"] == "/jobs/"
    client.fake.error = ConfigError("bad config")
    assert "Configuration: bad config" in client.get("/restore/").content.decode()
    assert client.post("/restore/").status_code == 405


def test_status_of_one_kind_of_run(client):
    _login(client)
    restore = manager_module.Run(8, "bob", "lab", "local", [GUESTS[1]], kind="restore", state="failed")
    backup = client.fake.run_obj  # 7, running
    client.fake.status = lambda: {"busy": True, "runs": [restore.summary(), backup.summary()]}
    client.fake.run = lambda run_id: {7: backup, 8: restore}.get(run_id)
    data = client.get("/api/status").json()
    assert [r["id"] for r in data["runs"]] == [8, 7] and data["run"]["id"] == 8
    data = client.get("/api/status?kind=backup").json()
    assert [r["id"] for r in data["runs"]] == [7] and data["run"]["id"] == 7
    data = client.get("/api/status?kind=restore").json()
    # Its own runs, and the most recent of them; the running backup is pointed to
    assert [r["id"] for r in data["runs"]] == [8] and data["run"]["id"] == 8
    assert data["active"]["id"] == 7 and data["active"]["kind"] == "backup"
    backup.state = "cancelling"  # still running
    assert client.get("/api/status?kind=restore").json()["active"]["id"] == 7
    backup.state = "failed"
    assert client.get("/api/status?kind=restore").json()["active"] is None
    assert client.get("/api/status?kind=restore&run=7").json()["run"]["id"] == 7  # asked for: shown
    assert client.get("/api/status?kind=other").status_code == 400
    assert client.get("/api/status?kind=backup,other").status_code == 400
    gc = manager_module.Run(9, "carol", "", "local", [], kind="gc", job="gc", state="ok")
    client.fake.status = lambda: {"busy": False, "runs": [gc.summary(), restore.summary(), backup.summary()]}
    client.fake.run = lambda run_id: {7: backup, 8: restore, 9: gc}.get(run_id)
    data = client.get("/api/status?kind=backup,prune,gc").json()  # the Jobs page: backups and jobs
    assert [r["id"] for r in data["runs"]] == [9, 7] and data["run"]["kind"] == "gc"
    assert data["run"]["outcome"] is None and data["run"]["job"] == "gc"


def test_a_restore_is_started_through_the_api(client):
    body = {"target": "local", "backup": "lab/ct/2/2026-11-21T20-40-09Z", "guest_id": " 902 ", "mode": "overwrite",
            "stop": "stop", "start": True}
    assert client.post("/api/restores", json.dumps(body), content_type="application/json").status_code == 401
    _login(client)
    response = client.post("/api/restores", json.dumps(body), content_type="application/json")
    assert response.status_code == 202 and response.json() == {"run": 7}
    assert client.fake.restores == [{
        "target": "local", "backup": "lab/ct/2/2026-11-21T20-40-09Z", "guest_id": "902", "host": "", "storage": "",
        "mode": "overwrite", "stop": "stop", "start": True, "user": "alice"}]
    # The defaults: the original id, node and storages, a new guest
    client.post("/api/restores", json.dumps({"backup": "x"}), content_type="application/json")
    assert client.fake.restores[-1] == {"target": None, "backup": "x", "guest_id": "", "host": "", "storage": "",
                                        "mode": "new", "stop": "", "start": False, "user": "alice"}
    assert client.get("/api/restores").status_code == 405


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"backup": ""},
        {"backup": 3},
        {"backup": "x", "guest_id": 902},
        {"backup": "x", "mode": ["new"]},
        {"backup": "x", "start": "yes"},
        {"backup": "x", "target": 1},
    ],
)
def test_restore_rejects_bad_requests(client, body):
    _login(client)
    response = client.post("/api/restores", json.dumps(body), content_type="application/json")
    assert response.status_code == 400
    assert getattr(client.fake, "restores", []) == []


@pytest.mark.parametrize(
    ("error", "status"),
    [(Busy("running"), 409), (ConfigError("config"), 400), (PlatformError("pve"), 502)],
)
def test_restore_errors_become_json(client, error, status):
    _login(client)
    client.fake.error = error
    response = client.post("/api/restores", json.dumps({"backup": "x"}), content_type="application/json")
    assert response.status_code == status and response.json() == {"error": str(error)}


def test_jobs_listed_and_run_now(client):
    assert client.get("/api/jobs").status_code == 401
    assert client.post("/api/jobs/nightly/run").status_code == 401
    _login(client)
    data = client.get("/api/jobs").json()
    assert data["jobs"][0]["name"] == "nightly" and data["scheduler"]["alive"] is False
    response = client.post("/api/jobs/nightly/run")
    assert response.status_code == 202 and response.json() == {"run": 7}
    assert client.fake.jobs_run == [("nightly", "alice")]
    assert client.get("/api/jobs/nightly/run").status_code == 405  # never by a simple link
    assert client.post("/api/jobs").status_code == 405
    client.fake.error = Busy("job nightly (started by the scheduler) is running")
    response = client.post("/api/jobs/nightly/run")
    assert response.status_code == 409 and "started by the scheduler" in response.json()["error"]
    client.fake.error = ConfigError("unknown job x")
    assert client.post("/api/jobs/x/run").status_code == 400
    assert client.get("/api/jobs").status_code == 400


def test_manage_page_lists_protects_and_deletes(client):
    for url in ("/manage/", "/api/catalog"):
        assert client.get(url).status_code in (302, 401)
    for url in ("/api/catalog/protect", "/api/catalog/delete"):
        assert client.post(url, "{}", content_type="application/json").status_code == 401
    _login(client)
    page = client.get("/manage/").content.decode()
    assert '<a href="/manage/" aria-current="page">Manage</a>' in page
    assert 'id="catalog-target"' in page and "<option>nas</option>" in page and "/api/catalog/delete" in page
    assert 'href="/manage/"' in client.get("/restore/").content.decode()  # the tab on every page
    assert client.post("/manage/").status_code == 405
    old = client.get("/backups/")  # its former address, in a bookmark
    assert old.status_code == 301 and old["Location"] == "/manage/"
    assert client.get("/api/catalog?target=nas").json() == {
        "backups": [{"path": "lab/ct/2/2026-11-21T20-40-09Z", "target": "nas", "protected": True}],
        "lock_days": 0, "next_retention": None, "last_gc": None}
    assert client.get("/api/catalog?target=locked").json()["lock_days"] == 180
    names = ["lab/ct/2/2026-11-21T20-40-09Z"]

    def post(url, body):
        return client.post(url, json.dumps(body), content_type="application/json")

    response = post("/api/catalog/protect", {"target": "nas", "backups": names, "protected": False})
    assert response.status_code == 200 and response.json() == {"changed": names}
    assert client.fake.protected == [("nas", names, False)]
    response = post("/api/catalog/delete", {"target": "nas", "backups": names, "dry_run": True})
    assert response.json() == {"target": "nas", "backups": names, "size": 1, "warnings": []}
    response = post("/api/catalog/delete", {"backups": names})
    assert response.status_code == 200 and response.json()["deleted"] == names
    assert client.fake.deleted == [("nas", names, "alice", True), (None, names, "alice", False)]
    assert client.get("/api/catalog/delete").status_code == 405  # never by a simple link
    response = post("/api/catalog/delete", {"target": "nas", "backups": names, "free": True})
    assert response.status_code == 202 and response.json() == {"run": 7}  # followed like a backup
    assert 'id="free-space"' in page


def test_manage_page_previews_and_applies_the_retention(client):
    assert client.get("/api/catalog/retention?target=nas").status_code == 401
    assert client.post("/api/catalog/prune", "{}", content_type="application/json").status_code == 401
    _login(client)
    page = client.get("/manage/").content.decode()
    assert 'id="preview-button"' in page and 'id="prune-button"' in page
    assert "/api/catalog/retention" in page and "/api/catalog/prune" in page
    assert client.get("/api/catalog/retention?target=nas").json()["target"] == "nas"
    names = ["lab/ct/2/2026-11-21T20-40-09Z"]
    response = client.post("/api/catalog/prune", json.dumps({"target": "nas", "backups": names}),
                           content_type="application/json")
    assert response.status_code == 202 and response.json() == {"run": 7}
    assert client.fake.pruned == [("nas", names, "alice")]
    assert client.get("/api/catalog/prune").status_code == 405
    assert client.post("/api/catalog/retention").status_code == 405
    for body in ({"target": "nas"}, {"target": "nas", "backups": []}, {"target": 3, "backups": names}):
        response = client.post("/api/catalog/prune", json.dumps(body), content_type="application/json")
        assert response.status_code == 400 and response.json()["error"]
    assert len(client.fake.pruned) == 1
    client.fake.error = ConfigError("unknown target: nope")
    assert client.get("/api/catalog/retention?target=nope").status_code == 400


def test_manage_page_runs_the_garbage_collection(client):
    assert client.post("/api/catalog/gc", "{}", content_type="application/json").status_code == 401
    _login(client)
    page = client.get("/manage/").content.decode()
    assert 'id="gc-button"' in page and 'id="gc-count-button"' in page and "/api/catalog/gc" in page
    for body in ({"target": "nas", "dry_run": True}, {"target": "local"}):
        response = client.post("/api/catalog/gc", json.dumps(body), content_type="application/json")
        assert response.status_code == 202 and response.json() == {"run": 7}
    assert client.fake.collected == [("nas", "alice", True), ("local", "alice", False)]
    assert client.get("/api/catalog/gc").status_code == 405
    for body in ({"target": "nas", "dry_run": "yes"}, {"target": 3}):
        response = client.post("/api/catalog/gc", json.dumps(body), content_type="application/json")
        assert response.status_code == 400 and response.json()["error"]
    client.fake.error = Busy("a backup is already running: wait for it to end")
    response = client.post("/api/catalog/gc", json.dumps({"target": "nas"}), content_type="application/json")
    assert response.status_code == 409
    assert response.json() == {"error": "a backup is already running: wait for it to end"}
    assert len(client.fake.collected) == 2


@pytest.mark.parametrize("url, body", [
    ("/api/catalog/protect", {"backups": ["x"]}),
    ("/api/catalog/protect", {"backups": ["x"], "protected": "yes"}),
    ("/api/catalog/protect", {"backups": [], "protected": True}),
    ("/api/catalog/delete", {"backups": "x"}),
    ("/api/catalog/delete", {"backups": [1]}),
    ("/api/catalog/delete", {"backups": [""]}),
    ("/api/catalog/delete", {"backups": ["x"], "dry_run": "no"}),
    ("/api/catalog/delete", {"backups": ["x"], "free": 1}),
    ("/api/catalog/delete", {"backups": ["x"], "target": 3}),
])
def test_manage_page_rejects_bad_requests(client, url, body):
    _login(client)
    response = client.post(url, json.dumps(body), content_type="application/json")
    assert response.status_code == 400 and response.json()["error"]
    assert not hasattr(client.fake, "deleted") and not hasattr(client.fake, "protected")


@pytest.mark.parametrize("error, status", [
    (Busy("a backup is already running: wait for it to end"), 409),
    (ConfigError("x.y is protected"), 400),
    (OSError("NFS gone"), 502),
])
def test_manage_page_errors_become_json(client, error, status):
    _login(client)
    client.fake.error = error
    response = client.post("/api/catalog/delete", json.dumps({"backups": ["x"]}), content_type="application/json")
    assert response.status_code == status and response.json() == {"error": str(error)}
    assert client.get("/api/catalog").status_code == status


def test_jobs_page_has_the_jobs(client):
    _login(client)
    page = client.get("/jobs/").content.decode()
    assert "Scheduled jobs" in page and "/api/jobs" in page and 'id="jobs"' in page
    assert "Scheduled jobs" not in client.get("/restore/").content.decode()


def test_status_says_what_runs_in_the_scheduler(client):
    _login(client)
    external = {"by": "scheduler", "job": "nightly", "label": "job nightly (started by the scheduler)"}
    client.fake.status = lambda: {"busy": True, "runs": [], "external": external}
    data = client.get("/api/status?kind=restore").json()
    assert data["external"] == external and data["busy"] and data["run"] is None and data["active"] is None


def test_posts_need_the_csrf_token(client):
    from django.test import Client

    strict = Client(enforce_csrf_checks=True)
    assert strict.login(username="alice", password=PASSWORD)
    assert strict.post("/api/backups", "{}", content_type="application/json").status_code == 403
    page = strict.get("/").content.decode()
    token = page.split('name="csrf-token" content="')[1].split('"')[0]
    # Over HTTPS, Django also wants the request to come from this site (browsers send Origin)
    headers = {"X-CSRFToken": token, "Origin": "https://testserver"}
    response = strict.post("/api/backups", "{}", content_type="application/json", headers=headers, secure=True)
    assert response.status_code == 202


def test_unknown_host_is_refused(client):
    assert client.get("/login/", headers={"Host": "evil.example"}).status_code == 400


def test_default_manager_reads_the_configured_file(client, web_config):
    views.set_manager(None)
    m = views.get_manager()
    try:
        assert m.config_path.endswith("antigrafa.toml") and views.get_manager() is m
    finally:
        m.close()


# --------------------------------------------------------------------------- users


def test_add_change_and_remove_a_user(web_config):
    assert server.add_user(web_config, "x", "carol", PASSWORD)
    assert not server.add_user(web_config, "x", "carol", PASSWORD + "!")  # new password
    with pytest.raises(ConfigError, match="password refused: This password is too short"):
        server.add_user(web_config, "x", "carol", "short")
    with pytest.raises(ConfigError, match="password refused"):
        server.add_user(web_config, "x", "dave", "481516234200")  # digits only
    assert server.remove_user(web_config, "x", "carol")
    assert not server.remove_user(web_config, "x", "carol")


def test_web_users_are_added_and_deleted_from_the_command_line(web_config, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda path: web_config)
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\r\n"))
    assert cli.main(["web", "adduser", "erin", "--password-stdin"]) == 0
    assert "user erin created" in capsys.readouterr().out
    answers = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr("getpass.getpass", lambda prompt: next(answers))
    assert cli.main(["web", "adduser", "erin"]) == 0
    assert "updated (new password)" in capsys.readouterr().out
    answers = iter([PASSWORD, "other"])
    assert cli.main(["web", "adduser", "erin"]) == 2  # typed twice, differently
    assert cli.main(["web", "deluser", "erin"]) == 0
    assert cli.main(["web", "deluser", "erin"]) == 2


def test_cli_web_without_its_dependencies(monkeypatch):
    import importlib

    def missing(name):
        raise ModuleNotFoundError("No module named 'django'", name="django")

    monkeypatch.setattr(importlib, "import_module", missing)
    with pytest.raises(ConfigError, match=r"pip install 'antigrafa\[web\]'"):
        cli._web("server")

    def broken(name):
        raise ImportError("something else", name="antigrafa.web.server")

    monkeypatch.setattr(importlib, "import_module", broken)
    with pytest.raises(ImportError, match="something else"):
        cli._web("server")


# --------------------------------------------------------------------------- HTTPS server


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_server_refuses_to_start_without_a_user(web_config, monkeypatch):
    from django.contrib.auth import get_user_model

    monkeypatch.setattr(get_user_model().objects, "exists", lambda: False)
    with pytest.raises(ConfigError, match="antigrafa web adduser"):
        server.make_server(web_config, "x")


def test_https_end_to_end(web_config, tmp_path, caplog):
    """A real server: self-signed certificate created, TLS 1.2+, login page served."""
    import dataclasses

    from django.contrib.auth import get_user_model

    if not get_user_model().objects.filter(username="alice").exists():
        server.add_user(web_config, "x", "alice", PASSWORD)
    web = dataclasses.replace(web_config.web, port=_free_port(), data_dir=str(tmp_path / "tls-test"))
    cfg = dataclasses.replace(web_config, web=web)
    caplog.set_level(logging.INFO)
    httpd = server.make_server(cfg, "x")
    assert "self-signed certificate created" in caplog.text
    fingerprint = certs.describe(web.certificate).fingerprint
    assert fingerprint in caplog.text

    views.set_manager(FakeManager())
    httpd.prepare()
    thread = threading.Thread(target=httpd.serve, daemon=True)
    thread.start()
    try:
        context = ssl.create_default_context(cafile=str(web.certificate))  # trusts only this certificate
        context.check_hostname = False
        with urllib.request.urlopen(f"https://127.0.0.1:{web.port}/login/", context=context, timeout=10) as r:
            assert r.status == 200 and b"Sign in" in r.read()
        old = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        old.check_hostname, old.verify_mode = False, ssl.CERT_NONE
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # TLS 1.1: deprecated, which is the point
            old.maximum_version = ssl.TLSVersion.TLSv1_1
        with pytest.raises((ssl.SSLError, OSError)):
            urllib.request.urlopen(f"https://127.0.0.1:{web.port}/login/", context=old, timeout=10)
    finally:
        httpd.stop()
        thread.join(10)
        views.set_manager(None)


def test_serve_stops_cleanly_and_cancels_the_backup(web_config, caplog):
    stopped = []

    class Interrupted:
        def start(self):
            raise KeyboardInterrupt

        def stop(self):
            stopped.append(True)

    shut = []
    fake = SimpleNamespace(shutdown=lambda: shut.append(True))
    views.set_manager(fake)
    try:
        caplog.set_level(logging.INFO)
        assert server.serve(web_config, "x", server=Interrupted()) == 0
    finally:
        views.set_manager(None)
    assert stopped == [True] and shut == [True]
    assert "web interface: https://127.0.0.1:1/" in caplog.text
    with pytest.raises(KeyboardInterrupt):
        server._interrupt(15, None)  # SIGTERM stops like Ctrl+C


def test_manager_shutdown_waits_for_the_cleanup(lab):
    run = lab.manager.start(source="lab", target=None, guests=["1"], user="alice")
    lab.gate.reading.wait(10)
    threading.Timer(0.2, lab.gate.go.set).start()
    lab.manager.shutdown(timeout=10)
    assert run.state == "cancelled" and run.cancelled_by == "server shutdown"
    assert lab.platform.snapshots == set()


@pytest.mark.parametrize(
    ("listen", "expected"),
    [("10.0.0.5", "https://10.0.0.5:8443/"), ("fd00::5", "https://[fd00::5]:8443/")],
)
def test_the_address_shown_puts_an_ipv6_address_in_brackets(listen, expected):
    cfg = SimpleNamespace(web=WebConfig(listen=listen))
    assert server.address(cfg) == expected


def test_address_with_every_interface(monkeypatch):
    monkeypatch.setattr(server, "local_names", lambda: ["backup.lab"])
    assert server.address(SimpleNamespace(web=WebConfig())) == "https://backup.lab:8443/"
    monkeypatch.setattr(server, "local_names", lambda: [])
    assert server.address(SimpleNamespace(web=WebConfig())) == "https://localhost:8443/"


def test_certificate_errors_name_the_section(web_config, tmp_path):
    import dataclasses

    cert = tmp_path / "c.pem"
    cert.write_text("x")
    web = dataclasses.replace(web_config.web, cert_file=str(cert), key_file=str(tmp_path / "missing.pem"))
    with pytest.raises(ConfigError, match=r"^\[web\]: .*missing.pem is missing"):
        server.certificate(dataclasses.replace(web_config, web=web))


def test_expiring_self_signed_certificate_is_renewed_at_start(web_config, tmp_path, caplog):
    import dataclasses

    web = dataclasses.replace(web_config.web, data_dir=str(tmp_path))
    certs.create_self_signed(web.certificate, web.private_key, ["a"],
                             now=datetime.now(timezone.utc) - timedelta(days=390))
    server.certificate(dataclasses.replace(web_config, web=web))
    assert "self-signed certificate renewed" in caplog.text


def test_foreign_certificate_is_used_as_is(web_config, tmp_path, caplog):
    import dataclasses

    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    _foreign_certificate(cert, key, days=200)
    web = dataclasses.replace(web_config.web, cert_file=str(cert), key_file=str(key))
    caplog.set_level(logging.INFO)
    server.certificate(dataclasses.replace(web_config, web=web))
    assert "self-signed" not in caplog.text and "valid until" in caplog.text


# --------------------------------------------------------------------------- home page


def test_home_page_shows_what_runs_and_the_machine(client):
    response = client.get("/")
    assert response.status_code == 302 and response["Location"].startswith("/login/")
    response = client.post("/login/", {"username": "alice", "password": PASSWORD})
    assert response.status_code == 302 and response["Location"] == "/"  # signed in: the home page
    page = client.get("/").content.decode()
    assert "Running now" in page and "/api/running" in page and "/api/overview" in page
    # The Home tab is a house icon, named for screen readers
    assert 'href="/" class="home-tab" aria-label="Home" title="Home" aria-current="page"' in page
    assert "<svg" in page and 'href="/jobs/"' in page
    # Each run leads to the page of its kind, opened on that run
    assert ('const RUN_PAGES = {backup: "/jobs/", restore: "/restore/",\n  prune: "/jobs/", gc: "/jobs/", '
            'delete: "/jobs/"}' in page and "?run=" in page)  # prune, gc, delete: on the Jobs page
    assert "Start a backup" not in page and 'id="run"' not in page


def test_running_and_overview_api(client):
    for url in ("/api/running", "/api/overview"):
        assert client.get(url).status_code == 401
    _login(client)
    [run] = client.get("/api/running").json()["running"]
    assert run["id"] == 7 and run["progress"] is None
    assert client.get("/api/overview").json()["machine"] == {"hostname": "pbs"}
    client.fake.error = ConfigError("bad config")
    assert client.get("/api/overview").status_code == 400


def test_manager_running_backup_and_overview(lab):
    m = lab.manager
    assert m.running() == []
    run = m.start(source="lab", target=None, guests=["1"], user="alice")
    lab.gate.reading.wait(10)
    [shown] = m.running()
    assert shown["id"] == run.id and shown["guests_total"] == 1 and shown["progress"]["total"] == 300_000
    lab.gate.go.set()
    _wait(lambda: not run.active)
    assert m.running() == []

    data = m.overview()
    assert data["machine"]["hostname"] and data["machine"]["version"]
    assert data["backups"]["guests_ok"] == 1 and data["backups"]["guests_failed"] == 0
    assert data["backups"]["runs_ok"] == 1 and data["backups"]["last_ok"]
    assert data["sources"] == [{"name": "lab", "type": "", "hosts": [], "error": ""}]
    system = data["disks"][0]
    assert system["system"] and system["total"] >= system["used"] > 0
    m._sizes.wait(10)  # the space of the destination, measured in the background
    disk = next(d for d in m.overview()["disks"] if any(t["name"] == "local" for t in d["targets"]))
    [target] = [t for t in disk["targets"] if t["name"] == "local"]
    assert target["bytes"] > 0 and target["backups"] == 1 and disk["antigrafa"] >= target["bytes"]
    assert disk["error"] == "" and disk["free"] > 0


def test_manager_overview_unreachable_destinations(lab, tmp_path):
    (tmp_path / "plain").mkdir()
    lab.cfg.targets["gone"] = TargetConfig(name="gone", path=str(tmp_path / "missing"))
    lab.cfg.targets["share"] = TargetConfig(name="share", path=str(tmp_path / "plain"), kind="nfs")
    disks = {d["targets"][0]["name"]: d for d in lab.manager.overview()["disks"] if d["error"]}
    assert disks["gone"]["error"].endswith("missing does not exist")
    assert "not on an NFS mount" in disks["share"]["error"]  # never the local disk under it


def test_manager_overview_reports_a_source_it_cannot_reach(lab, monkeypatch):
    def unreachable(cfg, name):
        raise PlatformError("pve1: connection refused")

    monkeypatch.setattr(manager_module, "open_platform", unreachable)
    [source] = lab.manager.overview()["sources"]
    assert source["error"] == "pve1: connection refused" and source["hosts"] == []


def test_run_pages_scroll_to_the_run_they_are_opened_on(client):
    _login(client)
    for url in ("/jobs/", "/restore/"):
        page = client.get(url).content.decode()
        assert "scrollToRun = true" in page and '$("run").scrollIntoView' in page


def test_manager_running_lists_every_kind(lab, monkeypatch):
    backup = _backed_up(lab)
    fake = FakeRestore()  # held until the test lets it go
    monkeypatch.setattr(manager_module, "restore_guest", fake)
    run = lab.manager.start_restore(target=None, backup=backup["path"], user="bob")
    fake.started.wait(10)
    [shown] = lab.manager.running()
    assert shown["kind"] == "restore" and shown["id"] == run.id and shown["guest"]
    fake.go.set()
    _wait(lambda: not run.active)
    assert lab.manager.running() == []


# --------------------------------------------------------------------------- account


def test_account_page_from_the_user_name(client):
    assert client.get("/account/").status_code == 302  # signed in only
    _login(client)
    home = client.get("/").content.decode()
    assert 'href="/account/" class="account-link"' in home and ">alice</a>" in home
    page = client.get("/account/").content.decode()
    assert "Your details" in page and 'name="first_name"' in page and 'name="email"' in page
    assert 'name="old_password"' in page and 'name="new_password2"' in page
    assert "at least 12 characters" in page  # the password rules, shown before typing
    # Each form brings the page back to itself, errors included
    assert 'action="/account/#details"' in page and 'action="/account/#password"' in page
    assert 'href="/account/" class="account-link" title="Your details and password" aria-current="page"' in page


def test_account_details_are_saved(client):
    from django.contrib.auth import get_user_model

    _login(client)
    response = client.post("/account/", {"form": "profile", "first_name": "Alice", "last_name": "Martin",
                                         "email": "alice@example.org"})
    assert response.status_code == 302 and response["Location"] == "/account/?saved=profile#details"
    user = get_user_model().objects.get(username="alice")
    assert (user.first_name, user.last_name, user.email) == ("Alice", "Martin", "alice@example.org")
    page = client.get(response["Location"]).content.decode()
    # The confirmation shows in the section the page scrolls to (#details), under its title
    assert '<section id="details">' in page
    assert page.index("Your details are saved.") < page.index('<section id="password">')
    assert ">Alice Martin</a>" in client.get("/").content.decode()  # the header shows the name

    page = client.post("/account/", {"form": "profile", "first_name": "A", "last_name": "", "email": "not-an-email"})
    assert page.status_code == 200 and "Enter a valid email address." in page.content.decode()
    assert get_user_model().objects.get(username="alice").email == "alice@example.org"  # unchanged
    client.post("/account/", {"form": "profile", "first_name": "", "last_name": "", "email": ""})  # back


def test_a_password_change_checks_the_old_one_and_signs_out_other_sessions(client):
    from django.contrib.auth import get_user_model
    from django.test import Client

    _login(client)
    other = Client()
    assert other.login(username="alice", password=PASSWORD)  # another session of the same user
    new = "a-much-longer-pass-phrase-42"
    wrong = client.post("/account/", {"form": "password", "old_password": "nope",
                                      "new_password1": new, "new_password2": new})
    assert "Your old password was entered incorrectly" in wrong.content.decode()
    short = client.post("/account/", {"form": "password", "old_password": PASSWORD,
                                      "new_password1": "short", "new_password2": "short"})
    assert "too short" in short.content.decode()
    response = client.post("/account/", {"form": "password", "old_password": PASSWORD,
                                         "new_password1": new, "new_password2": new})
    assert response["Location"] == "/account/?saved=password#password"
    page = client.get(response["Location"]).content.decode()
    assert page.index('<section id="password">') < page.index("Your password is changed.")
    assert client.get("/").status_code == 200  # this session stays signed in
    assert other.get("/").status_code == 302  # the other one is signed out
    assert get_user_model().objects.get(username="alice").check_password(new)
    user = get_user_model().objects.get(username="alice")
    user.set_password(PASSWORD)  # back, for the other tests
    user.save()


def test_account_ignores_an_unknown_form(client):
    _login(client)
    assert client.post("/account/", {"form": "other"}).status_code == 200
    assert "is changed" not in client.get("/account/?saved=nonsense").content.decode()
    assert client.delete("/account/").status_code == 405


def test_the_older_backups_get_a_uuid_when_the_web_interface_starts(tmp_path, caplog):
    from datetime import datetime, timezone

    from antigrafa.index import read_manifest, write_manifest

    repo = Repository(TargetConfig(name="nas", path=str(tmp_path / "repo")))
    repo.open()
    snap = repo.create_snapshot_dir("lab", "ct", "2", datetime(2026, 11, 1, tzinfo=timezone.utc))
    write_manifest(snap, {"disks": []})  # made before backups had a UUID
    cfg = SimpleNamespace(targets={"nas": repo.cfg,
                                   "usb": TargetConfig(name="usb", path=str(tmp_path / "unplugged" / "repo"))},
                          instance=InstanceConfig())
    with caplog.at_level(logging.INFO):
        server.assign_uuids(cfg)
    assert read_manifest(snap)["uuid"]
    assert "nas: a UUID written for 1 older backup(s)" in caplog.text
    assert "target usb: UUIDs of older backups not written" in caplog.text  # the others still done


def test_serve_writes_the_missing_uuids_first(web_config, monkeypatch):
    called = []
    monkeypatch.setattr(server, "assign_uuids", called.append)

    class Interrupted:
        def start(self):
            assert called == [web_config]  # before it listens
            raise KeyboardInterrupt

        def stop(self):
            pass

    views.set_manager(SimpleNamespace(shutdown=lambda: None))
    try:
        assert server.serve(web_config, "x", server=Interrupted()) == 0
    finally:
        views.set_manager(None)


def test_a_deletion_from_the_page_never_runs_beside_a_backup_even_with_free_slots(lab, tmp_path):
    # Two run slots: two backups could run at once, but a deletion (which may remove chunks)
    # waits until no backup runs
    from antigrafa.runlock import RunLock

    _, paths = _three(lab, tmp_path)
    lab.cfg.tuning.max_parallel_jobs = 2
    backup = RunLock(lab.cfg.scheduler.directory, slots=2)
    assert backup.try_acquire({"by": "scheduler", "job": "nightly", "what": "backup"})
    try:
        for free in (False, True):
            run = lab.manager.run(lab.manager.delete("local", [paths[0]], free=free)["run"])
            assert run.state == "waiting" and run.details()["waiting"].startswith("until nothing else runs")
            assert lab.manager.cancel(run.id, "bob")
            _wait(lambda: not run.active)
        other = lab.manager.start(source="lab", target=None, guests=["2"])  # a second backup: the free slot
        _wait(lambda: not other.active)
        assert other.state == "ok"
    finally:
        backup.release()
    assert len(lab.manager.catalog("local")) == 4


def test_a_run_whose_lock_breaks_while_it_waits_fails_without_starting(lab, monkeypatch):
    from antigrafa.runlock import RunLock

    scheduler = RunLock(lab.cfg.scheduler.directory)
    assert scheduler.try_acquire({"by": "scheduler", "job": "nightly", "what": "backup"})
    try:
        run = lab.manager.start(source="lab", target=None, every=True, user="alice")
        assert run.state == "waiting"

        def broken(self, info):
            raise OSError("disk gone")

        monkeypatch.setattr(RunLock, "try_acquire", broken)
        _wait(lambda: not run.active)
    finally:
        monkeypatch.undo()
        scheduler.release()
    assert run.state == "failed" and "cannot take the run lock" in run.error and "disk gone" in run.error
    assert run.results == [] and lab.platform.snapshots == set()


def test_what_a_run_waits_for_when_the_holders_cannot_be_read(lab, monkeypatch):
    from antigrafa.runlock import RunLock

    monkeypatch.setattr(RunLock, "holders", lambda self: (_ for _ in ()).throw(OSError("unreadable")))
    waits = manager_module.BackupManager._waits_for
    assert waits(RunLock(lab.cfg.scheduler.directory, slots=3)) == ("for a free run slot (3 at once, [tuning] "
                                                                    "max_parallel_jobs)")
    assert waits(RunLock(lab.cfg.scheduler.directory, exclusive=True)) == "until nothing else runs"


def test_a_run_whose_thread_cannot_start_frees_its_slot(lab, monkeypatch):
    from antigrafa.runlock import RunLock

    def no_thread(self):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as m:  # undo() would also lift what keeps the tests off the system folders
        m.setattr(threading.Thread, "start", no_thread)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            lab.manager.start(source="lab", target=None, every=True)
    assert RunLock(lab.cfg.scheduler.directory).holder() is None  # the slot it took is free again
    assert lab.manager._threads == {}


# --------------------------------------------------------------------------- tables sorted by column

@pytest.mark.parametrize(("url", "tables"), [
    ("/jobs/", {"guests", "jobs", "results", "runs"}),
    ("/restore/", {"backups", "results", "runs"}),
    ("/manage/", {"catalog-table"}),
    ("/snapshots/", {"table"}),
])
def test_every_header_that_sorts_has_what_sorts_its_column(client, url, tables):
    _login(client)
    page = client.get(url).content.decode()
    headers = {}
    for table, head in re.findall(r'<table id="([\w-]+)".*?<thead>(.*?)</thead>', page, re.S):
        names = re.findall(r'<th data-sort="(\w+)"', head)
        if names:
            headers[table] = names
    assert set(headers) == tables
    for table, names in headers.items():
        keys = page.split(f'sortable("{table}", {{', 1)[1].split(");", 1)[0]
        assert [n for n in names if not re.search(rf"(^|[{{,]\s*){n}: ", keys)] == [], table
