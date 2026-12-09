"""Discover today's orders and follow known tickets through their final report."""
from datetime import datetime, timezone
import json
from zoneinfo import ZoneInfo

from .api import save_session
from .order_status import TERMINAL_STATUSES, state_fields, timestamp


class OrderPollingState:
    def __init__(self, settings, records=()):
        self.account = str(settings.require("gigamoney.accountId"))
        self.zone = ZoneInfo(settings.get("api.orderTimezone", "America/New_York"))
        self.today = datetime.now(timezone.utc).astimezone(self.zone).date()
        self.path = settings.work_dir / "api/order-polling.json"
        self.data = {"version": 2, "account_id": self.account, "date": self.today.isoformat(),
                     "snapshots": {}, "pending": {}}
        saved = {}
        if self.path.exists():
            saved = json.loads(self.path.read_text())
            if not isinstance(saved, dict) or saved.get("version") not in (1, 2) or saved.get("account_id") != self.account:
                raise ValueError("Order polling state belongs to another account or version.")
            if not isinstance(saved.get("snapshots"), dict) or not isinstance(saved.get("pending"), dict):
                raise ValueError("Order polling state is incomplete.")
            for identifier, snapshot in saved["snapshots"].items():
                if (not identifier.isdecimal() or not isinstance(snapshot, dict)
                        or snapshot.get("order_id") != identifier or snapshot.get("account_id") != self.account
                        or self.day(snapshot.get("created_at")) > self.today or not snapshot.get("status")):
                    raise ValueError("Order polling snapshot is invalid; preserve it for recovery.")
            self.data["snapshots"] = saved["snapshots"]
            for identifier, created_at in saved["pending"].items():
                if not identifier.isdecimal() or self.day(created_at) > self.today or self.terminal(identifier):
                    raise ValueError("Pending order polling identity or date is invalid.")
            self.data["pending"] = saved["pending"]
        self._saved = json.dumps(saved, sort_keys=True)
        # A v1 worker may already have dropped yesterday's open IDs from a
        # nonempty cache. Restore them once on upgrade and at each rollover.
        if saved.get("version") != 2 or saved.get("date") != self.data["date"]:
            # Only a saved, nonterminal broker observation can seed a ticket
            # before its first poll. Legacy journals can contain IDs alone.
            for record in records:
                snapshot = record.get("order_snapshot")
                if (snapshot and record.get("intent") and record.get("sent_at")
                        and snapshot.get("account_id") == self.account
                        and snapshot.get("order_id") == record.get("order_id")
                        and snapshot.get("status") and snapshot["status"] not in TERMINAL_STATUSES):
                    self.track(snapshot["order_id"], snapshot["created_at"])
            self._restore_receipts(settings.work_dir / "api/order-status")

    def _restore_receipts(self, directory):
        for path in directory.glob("*.json"):
            receipt = json.loads(path.read_text())
            snapshot = receipt.get("pending") or receipt.get("published")
            if not snapshot or not str(snapshot.get("order_id", "")).isdecimal():
                continue
            identifier = snapshot["order_id"]
            if (receipt.get("account_id") != self.account or snapshot.get("account_id") != self.account
                    or receipt.get("order_id") != identifier):
                raise ValueError("Order polling receipt identity mismatch.")
            created = self.day(snapshot["created_at"])
            if created > self.today:
                continue
            if created < self.today and snapshot["status"] in TERMINAL_STATUSES:
                # The durable publisher owns any pending retry, even across days.
                self.data["snapshots"].pop(identifier, None)
                self.data["pending"].pop(identifier, None)
            elif identifier not in self.data["snapshots"] or snapshot["status"] in TERMINAL_STATUSES:
                self.observe({key: value for key, value in snapshot.items() if key != "sequence"})

    def day(self, value):
        return timestamp(value).astimezone(self.zone).date()

    def accepts(self, identifier, created_at, *, recorded_at=None):
        created = self.day(created_at)
        if created >= self.today:
            return created == self.today
        # A journal confirmation can straddle midnight before the first poll.
        return identifier in self.data["pending"] or (recorded_at is not None and self.day(recorded_at) == self.today)

    def terminal(self, identifier):
        return self.data["snapshots"].get(identifier, {}).get("status") in TERMINAL_STATUSES

    def track(self, identifier, created_at):
        if not isinstance(identifier, str) or not identifier.isdecimal():
            raise ValueError("Order polling requires an exact broker order ID.")
        if self.day(created_at) <= self.today and not self.terminal(identifier):
            self.data["pending"].setdefault(identifier, timestamp(created_at).isoformat())

    def observe(self, snapshot):
        identifier = snapshot["order_id"]
        if snapshot["account_id"] != self.account:
            raise ValueError("Order polling account mismatch.")
        if self.day(snapshot["created_at"]) > self.today:
            return
        previous = self.data["snapshots"].get(identifier)
        if previous and previous["created_at"] != snapshot["created_at"]:
            raise ValueError("Order creation time changed during polling.")
        if previous and previous.get("command_id") and not snapshot.get("command_id"):
            snapshot = dict(snapshot, command_id=previous["command_id"])
        if previous is None or state_fields(previous) != state_fields(snapshot):
            self.data["snapshots"][identifier] = snapshot
        if self.terminal(identifier):
            self.data["pending"].pop(identifier, None)
        else:
            self.track(identifier, snapshot["created_at"])

    def save(self):
        serialized = json.dumps(self.data, sort_keys=True)
        if serialized != self._saved:
            save_session(self.path, self.data)
            self._saved = serialized
