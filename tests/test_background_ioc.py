from threading import Event

from gigamoney.diagnostics import command_context
from . import test_api_trading as fixtures


def test_next_ioc_can_submit_before_cancel_and_recovery_skips_owned_ticket():
    h = fixtures.TradingTests()
    h.setUp()
    waiting, release = Event(), Event()
    api = h.api

    def hold(seconds):
        if seconds > 0:
            waiting.set()
            assert release.wait(5)

    api.sleeper = hold
    try:
        first = api.limit_order("BIYA", "2.28", "2", "Buy", kill=True, background_ioc=True)
        assert first["completion_pending"] and waiting.wait(2)
        assert api.recover_pending()["recovered"] == 0
        again = api.limit_order("BIYA", "2.28", "2", "Buy", kill=True, background_ioc=True)
        assert again["orderId"] == first["orderId"]
        token = command_context.set("second")
        try:
            second = api.limit_order("BIYA", "2.28", "2", "Buy", kill=True, background_ioc=True)
        finally:
            command_context.reset(token)
        assert second["orderId"] != first["orderId"]
        assert len(h.broker.writes("submit")) == 2
        assert not h.broker.writes("withdraw")
        release.set()
        api.drain_iocs()
        assert len(h.broker.writes("withdraw")) == 2
        assert api.recover_pending()["recovered"] == 0
    finally:
        release.set()
        api.drain_iocs()
        h.doCleanups()

def test_new_instance_recovers_deferred_cancel_without_resubmitting(monkeypatch):
    h = fixtures.TradingTests()
    h.setUp()
    api = h.api
    try:
        monkeypatch.setattr(api, "_queue_ioc", lambda record, row: api._pending_receipt(record))
        receipt = api.limit_order("BIYA", "2.28", "2", "Buy", kill=True, background_ioc=True)
        key = "test-command"
        due = api.journal.read(key)["ioc_cancel_due_at"]
        resumed = type(api)(h.settings, client=h.broker, price_books=h.price_books, sleeper=h.sleeps.append)
        assert resumed.recover_pending()["recovered"] == 1
        assert resumed.journal.read(key)["ioc_cancel_due_at"] == due
        assert resumed.recover_pending()["recovered"] == 0
        assert len(h.broker.writes("submit")) == 1
        assert len(h.broker.writes("withdraw")) == 1
        assert h.broker.writes("withdraw")[0][2]["order_id_str"] == receipt["orderId"]
    finally:
        h.doCleanups()


def test_ten_active_timers_and_eleventh_waits_for_one(monkeypatch):
    from concurrent.futures import FIRST_COMPLETED, wait
    from threading import Barrier
    from gigamoney import api_trading

    h = fixtures.TradingTests()
    h.setUp()
    api = h.api
    started = Barrier(11, timeout=5)
    release, release_first = Event(), Event()

    def hold_first_check(self, record):
        if record.get("first_check_done"):
            return
        record["first_check_done"] = True
        if record["command_id"] == "10":
            return
        started.wait()
        gate = release_first if record["command_id"] == "0" else release
        assert gate.wait(5)

    def capacity_wait(jobs, *, return_when):
        assert len(jobs) == 10 and return_when == FIRST_COMPLETED
        assert len(h.broker.writes("submit")) == 10
        release_first.set()
        return wait(jobs, timeout=3, return_when=return_when)

    monkeypatch.setattr(type(api), "_wait_ioc_deadline", hold_first_check)
    monkeypatch.setattr(api_trading, "wait", capacity_wait)
    try:
        for index in range(11):
            if index == 10:
                started.wait()
                assert len(api._managed()) == 10
            token = command_context.set(str(index))
            try:
                api.limit_order("BIYA", "2.28", "2", "Buy", kill=True, background_ioc=True)
            finally:
                command_context.reset(token)
        assert release_first.is_set()
        assert len(h.broker.writes("submit")) == 11
    finally:
        release.set()
        release_first.set()
        api.drain_iocs()
        h.doCleanups()
    assert len({call[2]["order_id_str"] for call in h.broker.writes("withdraw")}) == 11
