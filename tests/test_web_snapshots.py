"""The Snapshots page: the manager over a fake source, then its page and API."""

import json
import logging
import os
import threading
from types import SimpleNamespace

import pytest

from antigrafa.config import ConfigError, load_config
from antigrafa.platforms.base import PlatformError
from antigrafa.web import manager as manager_module
from antigrafa.web.manager import BackupManager
from test_jobs import MemoryDisk, MemoryPlatform, _run
from test_snapshots import A, B, C, MACHINE, OLD, OTHER, WEB, _snap, lab  # noqa: F401  # lab: a fixture
from test_web import _login, _wait, client, web_config  # noqa: F401  # fixtures


@pytest.fixture
def page(lab, monkeypatch, caplog):  # noqa: F811
    """A manager over the configuration, target and node of test_snapshots."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(manager_module, "open_platform", lambda cfg, name: lab.platform)
    m = BackupManager(str(lab.toml), load=load_config)
    yield SimpleNamespace(manager=m, platform=lab.platform, lab=lab)
    m.shutdown(timeout=10)


def _ended(run):
    _wait(lambda: not run.active)
    return run


def test_the_page_lists_the_snapshots_and_says_which_it_may_delete(page):
    page.platform.found += [_snap(OTHER, "7"), _snap(C, "3", lock="backup"), _snap(C, "5", guest=None)]
    page.platform.problems = ["node pve3: offline, not looked at"]
    data = page.manager.snapshots("cluster1")
    assert (data["source"], data["server"]) == ("cluster1", MACHINE.replace("-", "")[:12])
    assert data["problems"] == ["node pve3: offline, not looked at"]
    rows = {tuple(s["key"])[2]: s for s in data["snapshots"]}
    assert {uid: (s["state"], s["ours"], s["deletable"]) for uid, s in rows.items()} == {
        "111": ("leftover", True, True), "222": ("base", True, True), "7": ("other-server", False, False),
        "3": ("leftover", True, False), "5": ("unknown", True, True),
    }
    assert rows["111"]["guest"] == "VM 100 (web)" and rows["5"]["guest"] == "guest 999"
    assert rows["111"]["taken"] == "2026-12-01T02:00:00+00:00"
    json.dumps(data)


def test_the_snapshots_ticked_are_deleted_and_the_run_followed(page):
    key = list(next(s["key"] for s in page.manager.snapshots(None)["snapshots"] if s["state"] == "leftover"))
    run = _ended(page.manager.delete_snapshots("cluster1", [key], user="alice"))
    assert (run.state, run.kind, run.target, run.report) == (
        "ok", "snapshots", "the nodes of cluster1", ["1 snapshot(s) deleted"])
    assert page.platform.deleted == [A] and run.outcome["deleted"] == 1
    assert any(f"{A} deleted" in line for line in run.logs)
    again = _ended(page.manager.delete_snapshots("cluster1", [key]))
    assert again.state == "ok" and "1 already gone or replaced" in again.report[0]


def test_the_snapshot_of_another_server_is_refused_even_when_asked_for(page):
    other = _snap(OTHER, "7")
    page.platform.found.append(other)
    run = _ended(page.manager.delete_snapshots("cluster1", [[other.host, other.path, other.uid]]))
    assert run.state == "failed" and run.error == "1 snapshot(s) not deleted" and page.platform.deleted == []
    assert "of another Antigrafa server" in run.report[1]


def test_every_snapshot_goes_before_the_server_is_retired(page):
    other, old = _snap(OTHER, "7"), _snap(OLD, "8")
    page.platform.found += [other, old]
    run = _ended(page.manager.delete_snapshots("cluster1", every=True))
    assert run.state == "ok" and page.platform.found == [other, old]
    assert run.report[:2] == ["2 snapshot(s) deleted", "cluster1: no snapshot of this server is left"]
    [told] = run.report[2:]  # whose it is, nobody knows: said, not deleted
    assert OLD in told and "made by an older version" in told


def test_a_cleanup_not_complete_fails_its_run(page):
    page.platform.fail = (B,)
    run = _ended(page.manager.delete_snapshots("cluster1", every=True))
    assert run.state == "failed" and run.error == "cleanup not complete: see the report"
    assert "dataset is busy" in run.report[1] and page.platform.deleted == [A]


def test_the_deletion_of_snapshots_can_be_cancelled(page, monkeypatch):
    reached, go = threading.Event(), threading.Event()
    real = page.platform.delete_storage_snapshot

    def held(s):
        reached.set()
        go.wait(10)
        real(s)

    monkeypatch.setattr(page.platform, "delete_storage_snapshot", held)
    run = page.manager.delete_snapshots("cluster1", every=True)
    assert reached.wait(10)
    assert page.manager.cancel(run.id, "alice")
    go.set()
    assert _ended(run).state == "cancelled" and page.platform.deleted == [A]


def test_a_source_that_does_not_answer_fails_the_run(page, monkeypatch):
    def broken(prefix):
        raise PlatformError("cluster unreachable")

    monkeypatch.setattr(page.platform, "storage_snapshots", broken)
    run = _ended(page.manager.delete_snapshots("cluster1", every=True))
    assert run.state == "failed" and run.error == "cluster unreachable"


@pytest.mark.parametrize("keys, every", [(None, False), ([], False), ([["pve1", "x@y", "1"]], True)])
def test_what_to_delete_must_be_said(page, keys, every):
    with pytest.raises(ConfigError, match="choose the snapshots to delete"):
        page.manager.delete_snapshots("cluster1", keys, every=every)
    with pytest.raises(ConfigError):
        page.manager.delete_snapshots("nope", every=True)


# --------------------------------------------------------------------------- page and API


def test_the_snapshots_page_and_its_api(client):  # noqa: F811
    assert client.get("/snapshots/").status_code == 302 and client.get("/api/snapshots").status_code == 401
    assert client.post("/api/snapshots/delete", "{}", content_type="application/json").status_code == 401
    _login(client)
    html = client.get("/snapshots/").content.decode()
    assert '<a href="/snapshots/" aria-current="page">Snapshots</a>' in html and "<option>lab</option>" in html
    assert 'href="/snapshots/"' in client.get("/manage/").content.decode()  # the tab on every page
    asked = []
    client.fake.snapshots = lambda source: {"source": source, "snapshots": []}
    client.fake.delete_snapshots = lambda source, keys, every, user: (
        asked.append((source, keys, every, user)) or client.fake.run_obj)
    assert client.get("/api/snapshots?source=lab").json() == {"source": "lab", "snapshots": []}

    def post(body):
        return client.post("/api/snapshots/delete", json.dumps(body), content_type="application/json")

    key = ["pve1", "rpool/data/vm-1-disk-0@x", "1"]
    assert post({"source": "lab", "snapshots": [key]}).json() == {"run": 7}
    assert post({"source": "lab", "all": True}).status_code == 202
    assert asked == [("lab", [key], False, "alice"), ("lab", [], True, "alice")]
    for body in ({"all": "yes"}, {"snapshots": "x"}, {"snapshots": [["a", "b"]]}, {"snapshots": [["a", "b", 1]]},
                 {"source": 3, "all": True}):
        assert post(body).status_code == 400
    assert len(asked) == 2 and client.get("/api/snapshots/delete").status_code == 405
    assert client.get("/api/status?kind=snapshots").status_code == 200


# --------------------------------------------------------------------------- the names a backup writes


def test_a_backup_names_its_snapshot_after_the_server_that_claimed_the_target(tmp_path, caplog):
    from antigrafa.targets import Repository, TargetConfig

    (tmp_path / "repo").mkdir()
    repo = Repository(TargetConfig(name="local", path=str(tmp_path / "repo")))
    repo.open()
    assert repo.owner() is None
    repo.claim(MACHINE)
    assert repo.owner() == MACHINE
    asked, left = [], [A, OTHER, "antigrafa_20261101T020000"]

    class Platform(MemoryPlatform):
        def leftover_snapshots(self, guest, prefix):
            return left

        def drop_previous_bases(self, guest, snapshot, prefix):
            asked.append((snapshot, prefix))

    [result] = _run(Platform([WEB], {"100": [MemoryDisk("disk0", os.urandom(1000))]}), repo, [WEB])
    assert result.ok, result.error
    [(snapshot, prefix)] = asked  # only its own go after the backup
    assert prefix == "antigrafa_6f1c2a9b04de_" and snapshot.startswith(prefix)
    warned = next(r.getMessage() for r in caplog.records if "left over" in r.getMessage())
    assert A in warned and "antigrafa_20261101T020000" in warned and OTHER not in warned


def test_the_source_chosen_is_apart_from_what_acts_on_it_and_named_by_each(client):  # noqa: F811
    """The choice was in the first box only: nothing said the second one obeyed it too."""
    _login(client)
    html = client.get("/snapshots/").content.decode()
    boxes = {part.split('"', 1)[0]: part.split("</section>")[0] for part in html.split('<section id="')[1:]}
    assert 'id="source"' in boxes["source-box"]
    for name in ("snapshots", "retire"):
        assert 'id="source"' not in boxes[name] and '<span class="source-name">' in boxes[name]


def test_a_deletion_is_followed_on_the_page_that_started_it(client):  # noqa: F811
    """It led to the Jobs page: the way back to the snapshots was by hand."""
    _login(client)
    html = client.get("/snapshots/").content.decode()
    script = html.split("const STATES")[1]
    assert "window.location" not in script and "/api/status?kind=snapshots&run=" in script
    boxes = {part.split('"', 1)[0]: part.split("</section>")[0] for part in html.split('<section id="')[1:]}
    assert 'id="delete-state"' in boxes["snapshots"] and 'id="retire-state"' in boxes["retire"]
