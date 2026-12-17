"""The deduplication factor of each target, on the home page."""

import json
import time

import pytest
from test_web import _wait, lab  # noqa: F401 - fixture

from antigrafa.overview import SizeCache, backed_up_size


def _backup(root, name, *sizes):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({"disks": [{"key": f"d{i}", "size": s} for i, s in enumerate(sizes)]}))
    return folder


def test_the_backups_are_counted_whole_whatever_the_machine_and_the_layout(tmp_path):
    _backup(tmp_path, "pbs/lab/vm/100/2026-12-01T10-00-00Z", 1000, 50)
    _backup(tmp_path, "pbs/lab/vm/100/2026-12-02T10-00-00Z", 1000, 50)
    _backup(tmp_path, "other/lab/ct/7/2026-12-02T10-00-00Z", 300)
    _backup(tmp_path, "lab/ct/7/2026-12-02T10-00-00Z", 4)  # the older layout
    assert backed_up_size(tmp_path) == 2404


def test_deleted_unfinished_and_unreadable_backups_count_for_nothing(tmp_path):
    _backup(tmp_path, "pbs/lab/vm/100/2026-12-01T10-00-00Z", 1000)
    _backup(tmp_path, "pbs/.trash/lab-vm-100", 1000)
    (tmp_path / "pbs/lab/vm/100/2026-12-02T10-00-00Z").mkdir()
    for i, text in enumerate(("{", "[]", "{}", '{"disks": null}', '{"disks": [{}]}', '{"disks": [{"size": "9"}]}')):
        (_backup(tmp_path, f"pbs/lab/vm/{i}/2026-12-01T10-00-00Z") / "manifest.json").write_text(text)
    assert backed_up_size(tmp_path) == 1000
    assert backed_up_size(tmp_path / "missing") == 0


def test_the_size_of_the_backups_is_kept_with_the_space_they_take(tmp_path):
    target, file = tmp_path / "nas", tmp_path / "sizes.json"
    _backup(target, "pbs/lab/vm/100/2026-12-01T10-00-00Z", 5000)
    first = SizeCache(measure=lambda path: (1000, 1))
    first.keep_in(file)
    assert "backed_up" not in first.get(str(target))  # not measured yet
    first.wait(5)
    restarted = SizeCache(measure=lambda path: pytest.fail("measured again"))
    restarted.keep_in(file)
    known = restarted.get(str(target))
    assert (known["bytes"], known["backed_up"], known["measuring"]) == (1000, 5000, False)


def test_a_measure_kept_by_an_older_version_is_completed_at_once(tmp_path):
    target, file = tmp_path / "nas", tmp_path / "sizes.json"
    _backup(target, "pbs/lab/vm/100/2026-12-01T10-00-00Z", 5000)
    file.write_text(json.dumps({str(target): {"bytes": 900, "backups": 1, "at": time.time()}}))
    cache = SizeCache(measure=lambda path: (1000, 1))
    cache.keep_in(file)
    known = cache.get(str(target), busy=True)
    assert known["bytes"] == 900 and not known["measuring"] and "backed_up" not in known  # not during a backup
    assert cache.get(str(target))["measuring"]
    cache.wait(5)
    assert cache.get(str(target))["backed_up"] == 5000


def _target(lab):  # noqa: F811
    [target] = [t for d in lab.manager.overview()["disks"] for t in d["targets"]]
    return target


def test_the_overview_gives_the_factor_of_each_target(lab):  # noqa: F811
    assert _target(lab)["deduplication"] is None  # nothing measured
    lab.manager._sizes.wait(10)
    assert _target(lab)["deduplication"] is None  # no backup

    lab.gate.go.set()
    run = lab.manager.start(source="lab", target=None, guests=["1"], user="alice")
    _wait(lambda: not run.active)
    lab.manager.overview(measure=True)
    lab.manager._sizes.wait(10)
    target = _target(lab)
    assert target["backed_up"] == 300_000
    assert target["deduplication"] == pytest.approx(300_000 / target["bytes"])
