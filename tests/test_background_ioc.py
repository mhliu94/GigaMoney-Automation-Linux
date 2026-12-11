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
