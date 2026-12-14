import threading

from antigrafa.adaptive import MiB, AdjustableLimiter, SourceThrottle, WriteController, WriteTuning


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_limiter_blocks_and_counts_waits():
    lim = AdjustableLimiter(1)
    lim.acquire()
    done = threading.Event()

    def other():
        lim.acquire()
        done.set()

    th = threading.Thread(target=other)
    th.start()
    assert not done.wait(0.1)
    lim.set_limit(2)  # raising the limit releases the waiting producer
    assert done.wait(1)
    th.join()
    assert lim.take_waits() == 1
    assert lim.take_waits() == 0


def _window(ctl, clock, write_s, compress_s, saturated):
    if saturated:
        ctl.limiter._waits += 1
    for _ in range(5):
        ctl.record(compress_s, write_s, 4 * MiB, 2 * MiB)
    clock.t += 3
    ctl.record(compress_s, write_s, 4 * MiB, 2 * MiB)


def test_write_controller_ramps_up_when_destination_is_fast():
    clock = FakeClock()
    ctl = WriteController(WriteTuning(start_concurrency=2, max_concurrency=5, target_latency=0.25), clock=clock)
    for _ in range(10):
        _window(ctl, clock, write_s=0.05, compress_s=0.05, saturated=True)
    assert ctl.concurrency == 5  # capped at the maximum


def test_write_controller_backs_off_and_compresses_more_on_slow_destination():
    clock = FakeClock()
    ctl = WriteController(
        WriteTuning(start_concurrency=8, max_concurrency=8, target_latency=0.25, start_level=3, max_level=9),
        clock=clock,
    )
    _window(ctl, clock, write_s=2.0, compress_s=0.05, saturated=True)
    assert ctl.concurrency == 5  # 8 * 0.7
    assert ctl.level == 4
    for _ in range(20):
        _window(ctl, clock, write_s=2.0, compress_s=0.05, saturated=True)
    assert ctl.concurrency == 1
    assert ctl.level == 9


def test_write_controller_lowers_compression_when_cpu_bound():
    clock = FakeClock()
    ctl = WriteController(WriteTuning(start_level=5, min_level=1), clock=clock)
    for _ in range(10):
        _window(ctl, clock, write_s=0.01, compress_s=0.5, saturated=False)
    assert ctl.level == 1


def test_source_throttle_caps_on_iowait_and_releases():
    clock = FakeClock()
    iowait = {"v": 0.0}
    th = SourceThrottle(
        probe=lambda: iowait["v"], max_rate=None, min_rate=10 * MiB, interval=5, clock=clock, sleep=clock.sleep
    )
    th.consume(MiB)
    assert th.rate is None  # quiet node: no cap

    # 200 MiB/s observed, then the node waits on its disks.
    clock.t += 5
    th._window_bytes = 1000 * MiB
    iowait["v"] = 0.25
    th.consume(MiB)
    assert th.rate == 100 * MiB

    clock.t += 5
    th.consume(MiB)
    assert th.rate == 50 * MiB

    # The token bucket really makes callers wait.
    before = clock.t
    th.consume(100 * MiB)
    assert clock.t - before >= 1.0

    # Back to quiet: the rate climbs, then the cap is lifted.
    iowait["v"] = 0.0
    clock.t += 5
    th._window_bytes = 50 * 5 * MiB
    th.consume(MiB)
    assert th.rate == 62.5 * MiB
    clock.t += 5
    th._window_bytes = 0
    th.consume(MiB)
    assert th.rate is None


def test_source_throttle_respects_floor_and_ceiling():
    clock = FakeClock()
    th = SourceThrottle(probe=lambda: 0.9, max_rate=40 * MiB, min_rate=10 * MiB, interval=1, clock=clock, sleep=clock.sleep)
    for _ in range(10):
        clock.t += 1
        th.consume(1)
    assert th.rate == 10 * MiB
    th._probe = lambda: 0.0
    for _ in range(20):
        clock.t += 1
        th.consume(1)
    assert th.rate == 40 * MiB


def test_source_throttle_survives_probe_errors():
    def boom():
        raise RuntimeError("API unavailable")

    th = SourceThrottle(probe=boom, max_rate=20 * MiB)
    th.consume(1)
    assert th.rate == 20 * MiB


def test_adjustments_are_details_shown_with_v_only(caplog):
    """Concurrency, zstd level and read cap change often: debug (-v), never by default."""
    import logging

    clock = FakeClock()
    ctl = WriteController(WriteTuning(start_concurrency=8, max_concurrency=8, start_level=3), clock=clock)
    iowait = {"v": 0.0}
    th = SourceThrottle(probe=lambda: iowait["v"], max_rate=None, min_rate=MiB, interval=5, clock=clock,
                        sleep=clock.sleep, name="pve1")

    def adjust():
        _window(ctl, clock, write_s=2.0, compress_s=0.05, saturated=True)
        clock.t += 5
        th._window_bytes = 100 * MiB
        iowait["v"] = 0.5 - iowait["v"]  # busy, then quiet: the cap changes every time
        th.consume(MiB)

    caplog.set_level(logging.INFO, logger="antigrafa")
    adjust()
    assert caplog.records == []  # nothing at the default level

    caplog.set_level(logging.DEBUG, logger="antigrafa")
    adjust()
    messages = [r.getMessage() for r in caplog.records]
    assert all(r.levelno == logging.DEBUG for r in caplog.records)
    assert any("parallel writes" in m for m in messages)
    assert any(m.startswith("zstd level") for m in messages)
    assert any(m.startswith("host pve1: iowait") for m in messages)


def test_backups_to_one_destination_share_its_controller_and_keep_their_own_totals():
    from antigrafa.adaptive import Destinations

    places = Destinations()
    tuning = WriteTuning(start_concurrency=3)
    first, second = places.share("/mnt/nfs", tuning), places.share("/mnt/nfs", tuning)
    assert first.controller is second.controller and first.limiter is second.limiter
    assert places.share("/mnt/other", tuning).controller is not first.controller  # another destination
    assert places.share("/mnt/nfs", WriteTuning(start_concurrency=4)).controller is not first.controller

    first.record(0.01, 0.01, 4 * MiB, 2 * MiB)
    second.record(0.01, 0.01, 8 * MiB, 3 * MiB)
    second.record(0.01, 0.01, 8 * MiB, 3 * MiB)
    # The controller saw every write; each backup reports its own
    assert (first.controller.total_raw, first.controller.total_stored) == (20 * MiB, 8 * MiB)
    assert first.stats() == {"concurrency": 3, "level": 3, "latency_ms": 10.0,
                             "raw_bytes": 4 * MiB, "stored_bytes": 2 * MiB}
    assert (second.stats()["raw_bytes"], second.stats()["stored_bytes"]) == (16 * MiB, 6 * MiB)


def test_a_destination_slowing_down_slows_every_backup_that_writes_to_it():
    from antigrafa.adaptive import Destinations

    clock = FakeClock()
    places = Destinations()
    first, second = places.share("/mnt/nfs"), places.share("/mnt/nfs")
    first.controller._clock = clock  # the shared controller, its clock faked
    first.controller._reset_window(clock())
    first.limiter._waits += 1
    for share in (first, second, first, second, first):
        share.record(0.05, 2.0, 4 * MiB, 2 * MiB)  # each backup sees slow writes
    clock.t += 3
    second.record(0.05, 2.0, 4 * MiB, 2 * MiB)
    assert first.concurrency == second.concurrency == 1  # 2 * 0.7: one limit for both
    assert first.level == second.level == 4  # and one compression level


def test_a_destination_controller_lives_as_long_as_a_backup_uses_it():
    import gc
    import weakref

    from antigrafa.adaptive import Destinations

    places = Destinations()
    share = places.share("/mnt/nfs")
    controller = weakref.ref(share.controller)
    assert places.share("/mnt/nfs").controller is controller()  # while one is in use
    del share
    gc.collect()
    assert controller() is None  # no backup left: forgotten
    assert places.share("/mnt/nfs").controller is not None  # the next one starts afresh


def test_the_shared_limit_holds_writes_from_every_backup():
    from antigrafa.adaptive import Destinations

    places = Destinations()
    first, second = places.share("/t", WriteTuning(start_concurrency=1)), places.share("/t", WriteTuning(start_concurrency=1))
    first.limiter.acquire()  # one backup writes
    done = threading.Event()

    def other():
        second.limiter.acquire()  # the other one waits for it
        done.set()

    th = threading.Thread(target=other)
    th.start()
    assert not done.wait(0.1)
    first.limiter.release()
    assert done.wait(1)
    th.join()
    second.limiter.release()
