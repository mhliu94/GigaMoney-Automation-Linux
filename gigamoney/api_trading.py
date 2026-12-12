"""Direct order workflows. Financial requests are never retried blindly."""
from __future__ import annotations

from datetime import datetime, timezone
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import hashlib
import json
import logging
import os
import sqlite3
from contextlib import closing
from contextvars import copy_context
from copy import copy
from threading import RLock
from pathlib import Path
import time
import uuid

from .api import ApiClient, ApiError, SessionError, TransportError, save_session
from .diagnostics import read_context, command_context, error_detail, logged_workflow, workflow_attempt, workflow_retry, workflow_step
from .lock import EmulatorLock
from .orders import OrderAutomation

LOG = logging.getLogger("gigamoney")
TERMINAL = {"FilledStatus", "CanceledStatus", "PartialWithdrawal", "RejectedStatus", "ExpiredStatus"}
ACTIVE = {"NotReported", "ReplacedNotReported", "ProtectedNotReported", "VarietiesNotReported",
          "WaitToNew", "NewStatus", "WaitToReplace", "PendingReplaceStatus", "ReplacedStatus",
          "PartialFilledStatus", "WaitToCancel", "PendingCancelStatus"}


class OrderUncertain(RuntimeError):
    def __init__(self, message, *, submitted=False):
        self.submitted = submitted
        super().__init__(message)


class OrderFailed(RuntimeError):
    """A submitted order has a confirmed terminal failure at the broker."""
    def __init__(self, status):
        self.status = status
        self.submitted = True
        super().__init__(f"Broker order ended with {status}.")


def decimal(value, name="number") -> Decimal:
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            raise InvalidOperation
        return number
    except (ValueError, InvalidOperation):
        raise ValueError(f"API returned an invalid {name}.") from None


def order_id(order: dict) -> str:
    value = order.get("order_id_str") or order.get("id")
    if not isinstance(value, str) or not value or not value.isdecimal():
        raise ValueError("API response has no exact order ID.")
    return value


class TradingApiClient(ApiClient):
    """Explicit write routes; the diagnostic ApiClient remains read-only."""
    WRITE_PATHS = {"submit": "/v3/orders/submit", "withdraw": "/v2/orders/withdraw"}

    def _permitted(self, method, path, body):
        return super()._permitted(method, path, body) or (
            method == "POST" and path in self.WRITE_PATHS.values() and isinstance(body, dict))

    def write(self, operation: str, body: dict, *, before_send):
        if operation not in self.WRITE_PATHS:
            raise ValueError("Unsupported order operation.")
        with self._session() as state:
            self.ensure_session(state)
            # Authentication failure happens before the durable send marker.
            before_send()
            result = self._send(state, "POST", self.WRITE_PATHS[operation], body)
            if not result.ok:
                raise ApiError(result)
            return result.payload["data"]


class OrderJournal:
    """Durable per-command intent, acknowledgment and outcome, under a shared lock."""
    def __init__(self, directory: Path, account: str, ioc_wait_seconds=1):
        self.directory = directory
        self.account = account
        self.ioc_wait_seconds = ioc_wait_seconds
        self._ioc_clock = None
        self._submission_headers = {}
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    def path(self, key: str) -> Path:
        digest = hashlib.sha256((self.account + "\0" + key).encode()).hexdigest()
        return self.directory / (digest + ".json")

    def read(self, key: str):
        path = self.path(key)
        if not path.exists():
            return None
        try:
            record = json.loads(path.read_text())
            if not isinstance(record, dict) or record.get("account") != self.account or record.get("command_id") != key:
                raise ValueError
            # Existing journals already timestamp the write that stored the ID.
            # An unnumbered acceptance is never evidence of a known ticket.
            if record.get("order_id") and record.get("intent", {}).get("kill") and "ioc_cancel_due_at" not in record:
                self._stamp_ioc(record, record.get("updated_at") or path.stat().st_mtime)
            return record
        except (ValueError, OSError):
            raise OrderUncertain("Order journal is unreadable; inspect it before trading.") from None

    def _stamp_ioc(self, record, known_at):
        evidence = self.observed_ioc(record["command_id"])
        if evidence is not None:
            if evidence[0] != record["order_id"]:
                raise OrderUncertain("Submission and observation identify different IOC tickets", submitted=True)
            known_at = min(known_at, evidence[1])
        record["ticket_known_at"] = known_at
        # Missing on pre-upgrade intents. An explicit zero is an immediate IOC.
        delay = record["intent"].get("ioc_cancel_after_ms")
        seconds = self.ioc_wait_seconds if delay is None else delay / 1000
        record["ioc_cancel_due_at"] = known_at + seconds

    def observed_ioc(self, command_id):
        path = self.directory.parent / "ioc-observations.sqlite3"
        if not path.is_file():
            return None
        with closing(sqlite3.connect(path, timeout=5)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='tickets'").fetchone():
                return None
            row = db.execute("SELECT ticket,known_at,conflict FROM tickets WHERE account=? AND command=?",
                             (self.account, command_id)).fetchone()
            if row and row[2]:
                raise OrderUncertain("Multiple broker tickets claim the same IOC request", submitted=True)
            return row[:2] if row else None

    def note_ioc(self, command_id, ticket, known_at):
        path = self.directory.parent / "ioc-observations.sqlite3"
        previous = self.observed_ioc(command_id)
        if previous and previous[0] == ticket:
            return
        with closing(sqlite3.connect(path, timeout=5)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS tickets(account TEXT,command TEXT,ticket TEXT,
                known_at REAL,conflict INTEGER DEFAULT 0,PRIMARY KEY(account,command))""")
            db.execute("""INSERT INTO tickets(account,command,ticket,known_at) VALUES(?,?,?,?)
                ON CONFLICT(account,command) DO UPDATE SET conflict=1 WHERE ticket!=excluded.ticket""",
                (self.account,command_id,ticket,known_at))
        (self.directory.parent / "ioc-recovery.wake").touch()

    def ioc_remaining(self, record):
        due = record.get("ioc_cancel_due_at")
        if due is None:
            return 0
        key = (record["command_id"], record["order_id"], due)
        if self._ioc_clock is None or self._ioc_clock[0] != key:
            interval = due - record["ticket_known_at"]
            remaining = min(interval, max(0, due - time.time()))
            self._ioc_clock = key, time.monotonic() + remaining
        return max(0, self._ioc_clock[1] - time.monotonic())

    def save(self, key: str, record: dict):
        now = time.time()
        if record.get("order_id") and record.get("intent", {}).get("kill") and "ioc_cancel_due_at" not in record:
            self._stamp_ioc(record, now)
            self.ioc_remaining(record)
        record["updated_at"] = now
        save_session(self.path(key), record)

    def records(self):
        for path in sorted(self.directory.glob("*.json")):
            try:
                record = json.loads(path.read_text())
                if not isinstance(record, dict):
                    raise ValueError
            except (ValueError, OSError):
                raise OrderUncertain("Order journal is unreadable; inspect it before trading.") from None
            if record.get("account") == self.account:
                yield record

    def submission_headers(self, managed=()):
        """Read the write guard and request-ID fields from one consistent scan.

        The caller holds the account operation lock. Other processes replace
        journal files atomically, so every lookup checks the current inode and
        timestamps before reusing immutable metadata.
        """
        def fingerprint(stat):
            return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

        current = {}
        try:
            with os.scandir(self.directory) as entries:
                for entry in entries:
                    if not entry.name.endswith(".json"):
                        continue
                    info = entry.stat()
                    stamp = fingerprint(info)
                    cached = self._submission_headers.get(entry.name)
                    if not info.st_ino or cached is None or cached[0] != stamp:
                        with open(entry.path, encoding="utf-8") as stream:
                            record = json.load(stream)
                            stamp = fingerprint(os.fstat(stream.fileno()))
                        if not isinstance(record, dict):
                            raise ValueError("Invalid journal entry")
                        header = None
                        if record.get("account") == self.account:
                            pending = bool(record.get("sent_at")) and record.get("phase") not in {"finished", "rejected"}
                            request = record.get("request")
                            reference = request.get("client_request_id", "") if request else None
                            header = (pending, reference)
                        cached = (stamp, header)
                    current[entry.name] = cached
                    if cached[1] is not None:
                        pending, reference = cached[1]
                        yield pending and (entry.name, reference) not in managed, reference
        except (OSError, ValueError, AttributeError) as error:
            raise OrderUncertain("Order journal is unreadable; inspect it before trading.") from error
        self._submission_headers = current


class ApiTrading:
    MAX_PENDING_IOCS = 10

    def __init__(self, settings, *, client=None, price_books=None, sleeper=time.sleep):
        from .price_books import KafkaPriceBooks
        self.settings = settings
        self.client = client or TradingApiClient.from_settings(settings)
        self.price_books = price_books or KafkaPriceBooks(settings)
        self.sleeper = sleeper
        self.directory = settings.work_dir / "api"
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.journal = OrderJournal(self.directory / "orders", str(settings.require("gigamoney.accountId")),
                                    float(settings.get("api.fokWaitSeconds", 1)))

        self._ioc_pool = None
        self._active_iocs = {}
        self._ioc_guard = RLock()

    def _managed(self):
        if not getattr(self, "_active_iocs", None):
            return {}
        with self._ioc_guard:
            return {key: record for key, (record, job) in self._active_iocs.items()
                    if not job.done()}

    def _wait_for_slot(self, background):
        with self._ioc_guard:
            pending = [job for _, job in self._active_iocs.values() if not job.done()]
        if background:
            if len(pending) >= self.MAX_PENDING_IOCS:
                wait(pending, return_when=FIRST_COMPLETED)
        else:
            wait(pending)

    def drain_iocs(self):
        if self._ioc_pool is not None:
            self._ioc_pool.shutdown(wait=True)
            self._ioc_pool = None

    def _completion_lock(self, key):
        name = self.journal.path(key).with_suffix(".lock").name
        return EmulatorLock(self.directory / "ticket-locks" / name,
                            float(self.settings.get("automation.lockTimeoutSeconds", 300)))

    def _queue_ioc(self, record, row):
        # The journal already owns the exact ID and deadline. After a crash,
        # recover_pending resumes the same record without a second placement.
        key = record["command_id"]
        worker = copy(self)
        worker.journal = OrderJournal(self.journal.directory, self.journal.account,
                                      self.journal.ioc_wait_seconds)
        worker.journal._ioc_clock = self.journal._ioc_clock

        def settle():
            try:
                with worker._completion_lock(key):
                    saved = worker.journal.read(key)
                    if not saved or saved.get("order_id") != record["order_id"]:
                        raise OrderUncertain("IOC handoff lost its verified ticket", submitted=True)
                    if saved.get("result") or saved["phase"] == "rejected":
                        return
                    # Leave the session file lock free until the withdraw call.
                    worker._wait_ioc_deadline(saved)
                    worker._finish_order(saved, key, True, row)
            except Exception:
                LOG.exception("IOC follow-up needs reconciliation command_id=%s", key)

        with self._ioc_guard:
            if self._ioc_pool is None:
                self._ioc_pool = ThreadPoolExecutor(max_workers=self.MAX_PENDING_IOCS, thread_name_prefix="giga-ioc")
            self._active_iocs = {k: item for k, item in self._active_iocs.items()
                                 if not item[1].done()}
            job = self._ioc_pool.submit(copy_context().run, settle)
            self._active_iocs[key] = record, job
        return self._pending_receipt(record)

    @staticmethod
    def _pending_receipt(record):
        return {"ok": True, "submitted": True, "kill": True, "completion_pending": True,
                "orderId": record["order_id"]}

    def _lock(self):
        return EmulatorLock(self.directory / "operation.lock", float(self.settings.get("automation.lockTimeoutSeconds", 300)))

    def _order_action_delay(self):
        # Hold the operation lock while waiting so concurrent commands accumulate
        # their own delays. Read current ticket/account data only after the wait.
        delay = float(self.settings.get("api.orderActionDelaySeconds", 0))
        workflow_step("order_action_delay", delaySeconds=delay)
        self.sleeper(delay)

    def _read(self, endpoint, params=None):
        attempts = int(self.settings.get("api.readAttempts", 2))
        for attempt in range(1, attempts + 1):
            try:
                return self.client.read(endpoint, params).payload["data"]
            except (TransportError, ApiError) as error:
                # The broker can temporarily return 602023 for the exact order
                # ID immediately after acknowledging submission. Retry only this
                # detail read; never retry the financial write or other 4xx errors.
                pending_detail = (
                    endpoint == "order_detail" and isinstance(error, ApiError)
                    and error.result.http_status == 400 and error.result.api_code == 602023
                )
                if attempt == attempts or (
                    isinstance(error, ApiError) and error.result.http_status < 500 and not pending_detail
                ):
                    raise
                workflow_retry(error)
                workflow_attempt(attempt + 1)
                workflow_step("read_" + endpoint)
                self.sleeper(float(self.settings.get("api.readRetryDelaySeconds", 0.25)))
        raise AssertionError("unreachable")

    def _orders(self, *, include_terminal=False) -> list[dict]:
        context = self.client.account_context()
        output, seen = [], set()
        maximum = int(self.settings.get("api.maxOrderPages", 100))
        for page in range(1, maximum + 1):
            data = self._read("orders", {"account_channel": context["account_channel"], "status": 0 if include_terminal else 1,
                                         "page": page, "limit": 100})
            rows = data.get("orders")
            if not isinstance(rows, list) or type(data.get("has_more")) is not bool:
                raise ValueError("Order list is incomplete or malformed.")
            for row in rows:
                self._check_account(row, context)
                key = order_id(row)
                if key in seen:
                    raise ValueError("Order pagination repeated an order; refusing an incomplete list.")
                seen.add(key)
                output.append(row)
            if not data["has_more"]:
                if data.get("count") is not None and int(data["count"]) > len(output):
                    raise ValueError("Order list contains fewer orders than the reported count.")
                return output
            if not rows:
                break
        raise ValueError("Order pagination did not finish; refusing an incomplete list.")

    @staticmethod
    def _check_account(row, context):
        if any(str(row.get(k, "")) != value for k, value in context.items()):
            raise ValueError("Order/account routing does not match the selected API account.")

    def _detail(self, identifier: str):
        context = self.client.account_context()
        data = self._read("order_detail", {**context, "order_id": identifier,
                                         "order_id_str": identifier, "is_attached": "false"})
        row = data.get("order")
        if not isinstance(row, dict) or order_id(row) != identifier:
            raise ValueError("Order detail does not match the requested order ID.")
        self._check_account(row, context)
        if row.get("status") not in ACTIVE | TERMINAL:
            raise ValueError("Order detail returned an unknown status.")
        return row

    @staticmethod
    def _positions(data):
        for group in ("us_option", "crypto_hold", "multi_leg", "mmf"):
            if data.get(group, {}).get("holdings"):
                raise ValueError("Non-stock positions require a mapping before publishing this account.")
        rows = data.get("stockhold", {}).get("holdings")
        if not isinstance(rows, list):
            raise ValueError("Portfolio response is missing its stock holdings.")
        return rows

    def _remember_order(self, record, row):
        """Keep the already-read result so fast local fills need no extra poll."""
        from .order_status import order_snapshot
        try:
            record["order_snapshot"] = order_snapshot(row, self.settings, observed_at=datetime.now(timezone.utc),
                command_id=record["command_id"] if record.get("intent") else None)
        except (ValueError, TypeError, KeyError):
            LOG.error("Order result snapshot mapping failed; reporting will retry from known open orders.")

    @staticmethod
    def _matches_request(row, expected):
        return (row.get("counter_id") == expected["counter_id"] and str(row.get("action")) == expected["action"]
                and decimal(row.get("quantity")) == decimal(expected["quantity"]) and row.get("order_type") == expected["order_type"]
                and (expected["order_type"] != "LO" or decimal(row.get("price")) == decimal(expected["price"])))

    def _observe_unnumbered_iocs(self, records, rows, commands):
        pending = [r for r in records if r.get("sent_at") and r.get("intent", {}).get("kill")
                   and not r.get("order_id") and r.get("phase") in {"dispatched","ambiguous"}]
        for record in pending:
            request = record["request"]
            reference = request.get("client_request_id")
            if not reference or sum((r.get("request") or {}).get("client_request_id") == reference for r in records) != 1:
                continue
            matches = [r for r in rows if r.get("client_request_id") == reference]
            if len(matches) != 1:
                continue
            try:
                if not self._matches_request(matches[0], request):
                    continue
                ticket = order_id(matches[0])
            except (ValueError, KeyError, TypeError):
                continue
            if ticket in commands and commands[ticket] != record["command_id"]:
                continue
            self.journal.note_ioc(record["command_id"], ticket, time.time())
            commands[ticket] = record["command_id"]

    def _order_snapshots(self, observed):
        from .order_polling import OrderPollingState
        from .order_status import TERMINAL_STATUSES, order_snapshot

        records = list(self.journal.records())
        tracking = OrderPollingState(self.settings, records)
        commands = tracking.command_bindings(records)
        for record in records:
            snapshot = record.get("order_snapshot")
            if snapshot:
                identifier = snapshot["order_id"]
                if record.get("intent") and identifier not in commands and record.get("order_id"):
                    continue  # A conflicting receipt must not attribute the ticket.
                if tracking.terminal(identifier) or not tracking.accepts(
                        identifier, snapshot["created_at"], recorded_at=record.get("updated_at")):
                    continue
                if identifier not in tracking.data["snapshots"] or snapshot["status"] in TERMINAL_STATUSES:
                    if identifier in commands:
                        snapshot = dict(snapshot, command_id=commands[identifier])
                    tracking.observe(snapshot)
            elif (record.get("order_id") and record.get("sent_at")
                  and record.get("result", {}).get("status") not in TERMINAL
                  and record.get("broker_status") not in TERMINAL
                  and tracking.accepts(record["order_id"], record["sent_at"], recorded_at=record.get("updated_at"))):
                tracking.track(record["order_id"], record["sent_at"])
        tracking.save()
        errors, seen = 0, set()
        try:
            rows = self._orders()
        except (ApiError, TransportError, ValueError) as error:
            rows, errors = [], 1
            LOG.error("Today's open orders query failed error_type=%s; will retry on next holdings refresh.",
                      type(error).__name__)
        self._observe_unnumbered_iocs(records, rows, commands)
        for row in rows:
            identifier = order_id(row)
            if tracking.terminal(identifier):
                continue
            try:
                if not tracking.accepts(identifier, row.get("submitted_at")):
                    continue
                tracking.track(identifier, row["submitted_at"])
                seen.add(identifier)
                tracking.observe(order_snapshot(row, self.settings, observed_at=observed,
                                                command_id=commands.get(identifier)))
            except (ValueError, TypeError, KeyError):
                errors += 1
                LOG.error("Order snapshot mapping failed; will retry on next holdings refresh.")
        tracking.save()
        # Disappearance is not terminal evidence. Query only orders previously
        # known to be nonterminal, and retire each as soon as detail confirms it.
        for identifier in sorted(set(tracking.data["pending"]) - seen):
            try:
                row = self._detail(identifier)
                if not tracking.accepts(identifier, row.get("submitted_at")):
                    raise ValueError("Order detail has a future creation date.")
                tracking.observe(order_snapshot(row, self.settings, observed_at=observed,
                                                command_id=commands.get(identifier)))
                tracking.save()
            except (ApiError, TransportError, ValueError, TypeError, KeyError):
                errors += 1
                LOG.error("Nonterminal order confirmation deferred order_id=%s; will retry next refresh.", identifier)
        snapshots = list(tracking.data["snapshots"].values())
        snapshots.extend(record["rejection_snapshot"] for record in records if record.get("rejection_snapshot"))
        LOG.info("Order polling completed open_observed=%d pending=%d terminal_cached=%d errors=%d.",
                 len(seen), len(tracking.data["pending"]),
                 sum(tracking.terminal(identifier) for identifier in tracking.data["snapshots"]), errors)
        return snapshots, errors

    def poll_order_status(self):
        # Dedicated observation client; no trading operation lock is held.
        with EmulatorLock(self.directory / 'order-polling.lock',
                          float(self.settings.get('automation.lockTimeoutSeconds', 300))):
            snapshots, errors = self._order_snapshots(datetime.now(timezone.utc))
        return {'orders': snapshots, 'orderStatusErrors': errors}

    @logged_workflow
    def query(self, *, include_orders=True) -> dict:
        guard = self._lock() if include_orders else EmulatorLock(self.directory / "holdings-read.lock",
            float(self.settings.get("automation.lockTimeoutSeconds", 300)))
        with guard:
            workflow_attempt(1)
            workflow_step("read_positions")
            context = self.client.account_context()
            data = self._read("positions", {"account_channel": context["account_channel"]})
            positions = []
            cost_mode = self.settings.get("api.positionCost", "diluted")
            if cost_mode not in {"average", "diluted"}:
                raise ValueError("api.positionCost must be average or diluted.")
            for row in self._positions(data):
                parts = str(row.get("counter_id", "")).split("/")
                if len(parts) != 3 or parts[0] != "ST":
                    raise ValueError("Unsupported position identifier; refusing a partial snapshot.")
                quantity = decimal(row.get("quantity"), "position quantity")
                # Closed positions can retain daily P/L but have no diluted cost.
                # The holdings snapshot contains only positions with shares.
                if quantity == 0:
                    continue
                price = decimal(row.get("market_price") or row.get("last_done"), "position price")
                if price <= 0:
                    price = decimal(row.get("last_done"), "position price")
                cost = decimal(row.get("diluted_avg_cost" if cost_mode == "diluted" else "average_cost"), "position cost")
                value = price * quantity
                # These columns are today's P/L, not unrealized P/L. Include
                # realized intraday P/L and the broker's daily investment basis.
                invested = decimal(row.get("stock_invest_of_today"), "daily investment")
                pl = (value - invested + decimal(row.get("today_pl"), "daily realized P/L")).quantize(Decimal(".01"), rounding=ROUND_DOWN)
                denominator = decimal(row.get("sum_invest"), "daily P/L denominator")
                percent = ((pl / abs(denominator) * 100).quantize(Decimal(".01"), rounding=ROUND_DOWN)
                           if denominator else None)
                positions.append({"market": parts[1], "symbol": parts[2], "name": row.get("name", ""),
                                  "quantity": str(quantity), "cost": str(cost),
                                  "marketPrice": str(price), "marketValue": str(value.quantize(Decimal(".01"), rounding=ROUND_DOWN)),
                                  "dailyPL": str(pl), "dailyPLPercent": str(percent) if percent is not None else ""})
            workflow_step("read_cash")
            cash = self._read("cash", {"account_channel": context["account_channel"]})
            rows = cash.get("cash_balance")
            if not isinstance(rows, list) or not rows:
                raise ValueError("Cash response is incomplete.")
            balances = [{"currency": row["currency"], "balance": str(decimal(row["balance"], "cash balance"))}
                        for row in rows]
            if (not cash.get("account_no") or data.get("account", {}).get("account_no") != cash["account_no"]
                    or any(str(part.get("account_channel", "")) != context["account_channel"] for part in (data, cash))
                    or len({row["currency"] for row in balances}) != len(balances)):
                raise ValueError("Cash and positions belong to different accounts.")
            if not include_orders:
                return {"queriedAt": datetime.now(timezone.utc).isoformat(),
                        "cash": {"balances": balances}, "positions": positions, "orders": []}
            workflow_step("read_today_orders")
            observed = datetime.now(timezone.utc)
            try:
                snapshots, errors = self._order_snapshots(observed)
            except (ApiError, TransportError, ValueError, OSError) as error:
                # Account holdings remain useful during an orders-endpoint outage.
                # Authentication errors still propagate and stop runner intake.
                snapshots, errors = [], 1
                LOG.error("Today's open orders query failed error_type=%s; will retry on next holdings refresh.",
                          type(error).__name__)
            return {"queriedAt": observed.isoformat(), "cash": {"balances": balances},
                    "positions": positions, "orders": snapshots, "orderStatusErrors": errors}

    def record_rejection(self, command_id, arguments, reason, *, created_at=None, rejected_at=None):
        """Persist terminal feedback only when this command cannot have an accepted order.

        This never queries or changes broker orders. An unresolved send marker or
        broker ID prevents a local refusal from hiding an uncertain submission.
        """
        from .order_status import rejection_snapshot, timestamp

        intent = {
            "symbol": OrderAutomation.normalize_symbol(arguments["symbol"]),
            "side": OrderAutomation.normalize_side(arguments["side"]),
            "quantity": OrderAutomation.positive_number(arguments["quantity"], "quantity"),
            "price": (OrderAutomation.positive_number(arguments["price"], "price")
                      if arguments.get("price") is not None else None),
            "kill": arguments.get("kill", False),
        }
        if "ioc_cancel_after_ms" in arguments:
            intent["ioc_cancel_after_ms"] = arguments["ioc_cancel_after_ms"]
        fingerprint = hashlib.sha256(json.dumps(intent, sort_keys=True).encode()).hexdigest()
        with self._lock():
            record = self.journal.read(command_id)
            if record:
                if record.get("fingerprint") != fingerprint:
                    raise ValueError("Command ID was already used for a different order.")
                if record.get("rejection_snapshot"):
                    return record["rejection_snapshot"]
                if record.get("order_id") or (record.get("sent_at") and record.get("phase") != "rejected"):
                    return None
            observed = timestamp(rejected_at) if rejected_at else datetime.now(timezone.utc)
            try:
                created = timestamp(created_at) if created_at else observed
            except ValueError:
                created = observed
            prefix = "Broker rejected submission: " if record and record.get("sent_at") else "Not submitted: "
            snapshot = rejection_snapshot(intent, self.settings, command_id=command_id,
                                          created_at=created, rejected_at=observed,
                                          message=prefix + error_detail(reason, self.settings))
            record = record or {"account": self.journal.account, "command_id": command_id,
                                "intent": intent, "fingerprint": fingerprint}
            record.update(phase="rejected", rejection_snapshot=snapshot)
            self.journal.save(command_id, record)
            return snapshot

    def rejection_snapshots(self):
        """Read durable refusals independently of broker/session availability."""
        with self._lock():
            return [record["rejection_snapshot"] for record in self.journal.records()
                    if record.get("rejection_snapshot")]

    def _guard_sell(self, counter, quantity, observations=None):
        if observations is None:
            context = self.client.account_context()
            data = self._read("positions", {"account_channel": context["account_channel"]})
            orders = self._orders()
        else:
            context,data,orders = observations
        if str(data.get("account_channel", "")) != context["account_channel"]:
            raise ValueError("Sell availability belongs to a different account.")
        rows = self._positions(data)
        matches = [row for row in rows if row.get("counter_id") == counter]
        if len(matches) != 1:
            raise ValueError("No unambiguous long holding exists for this sell.")
        row = matches[0]
        owned = decimal(row["quantity"], "owned quantity")
        available = decimal(row["available_quantity"], "available quantity")
        pending = Decimal(0)
        for order in orders:
            if order.get("status") not in ACTIVE | TERMINAL:
                raise ValueError("Unknown order status prevents a reliable sell availability check.")
            if order.get("counter_id") == counter and int(order["action"]) == 2 and order["status"] in ACTIVE:
                pending += max(Decimal(0), decimal(order["quantity"]) - decimal(order["executed_qty"]))
        managed = self._managed()
        reported = {order_id(order) for order in orders if order.get("status") in ACTIVE} if managed else set()
        for record in managed.values():
            request = record["request"]
            if (int(request["action"]) == 2 and request["counter_id"] == counter
                    and record["order_id"] not in reported):
                pending += decimal(request["quantity"])
        sellable = max(Decimal(0), min(available, owned - pending))
        if decimal(quantity) > sellable:
            raise ValueError(f"Sell exceeds available long shares after open sells "
                             f"(requested={quantity}, sellable={sellable}, owned={owned}, "
                             f"available={available}, pending_sells={pending}); short selling is disabled.")

    def _guard_submission(self, *, allocate_reference=False):
        highest = 0
        managed = {(self.journal.path(key).name, record["request"]["client_request_id"])
                   for key, record in self._managed().items()}
        for pending, reference in self.journal.submission_headers(managed):
            if pending:
                raise OrderUncertain("A previous submission is unresolved; reconcile the order journal before placing another order.")
            if allocate_reference and reference is not None:
                highest = max(highest, int(reference))
        return highest

    def _market_session(self):
        # Use the app's non-delayed market status, not delayed quote status or
        # a hardcoded weekday schedule that would miss exchange holidays.
        data = self._read("market_status", {})
        matches = [row for row in data.get("market_time", []) if row.get("market") == "US"]
        if len(matches) != 1:
            raise ValueError("Broker did not return one current US trading session.")
        row = matches[0]
        stamp = decimal(row.get("timestamp"), "market-status timestamp")
        age = decimal(str(time.time())) - stamp
        if not 0 <= age <= decimal(str(self.settings.get("api.marketStatusMaxAgeSeconds", 30))):
            raise ValueError("Broker trading-session status is stale or future-dated.")
        session = {201: "premarket", 202: "regular", 203: "afterhours"}.get(row.get("trade_status"))
        if session is None:
            raise ValueError("The US market is closed or in an unsupported session; market order was not queued.")
        return session

    def _prepare(self, symbol, quantity, side, price):
        counter = "ST/US/" + symbol
        observations = None
        if side == "Sell":
            context = self.client.account_context()
            with ThreadPoolExecutor(max_workers=2,thread_name_prefix="giga-preflight") as reads:
                positions = reads.submit(read_context().run,self._read,"positions",{"account_channel":context["account_channel"]})
                working = reads.submit(read_context().run,self._orders)
                info = self._read("order_info", {"counter_id": counter})
                observations = context,positions.result(),working.result()
        else:
            info = self._read("order_info", {"counter_id": counter})
        if info.get("counter_id") != counter:
            raise ValueError("Order information returned a different security.")
        channel = info["channel_infos"]
        self._check_account(channel, self.client.account_context())
        if not channel.get("support_trade") or channel.get("restricted"):
            raise ValueError("The account cannot trade this security.")
        lot = decimal(info["buy_lot_size" if side == "Buy" else "sell_lot_size"], "lot size")
        if lot <= 0 or decimal(quantity) % lot:
            raise ValueError("Quantity is not a multiple of the supported lot size.")
        if side == "Sell":
            self._guard_sell(counter, quantity, observations)
        pricing = {"requestedOrderType": "LO" if price is not None else "MO"}
        extended_market = False
        if price is None:
            session_name = self._market_session()
            extended_market = session_name != "regular"
            if extended_market and not self.settings.get("api.extendedHoursMarketOrders", True):
                raise ValueError("Premarket/after-hours market-to-limit conversion is disabled.")
            pricing["tradingSession"] = session_name
        kind = "LO" if price is not None or extended_market else "MO"
        config = channel.get("order_type_config", {}).get(kind, {})
        session = 2 if kind == "LO" else 1
        if session not in config.get("support_sessions", []) or 0 not in config.get("support_time_in_forces", []):
            raise ValueError("The original day-order/session settings are unavailable for this security.")
        if "USD" not in channel.get("settlement_currency", []):
            raise ValueError("USD settlement is unavailable for this security.")
        # Match the quick ticket's enabled fee-rebate preferences, with current IDs.
        cards = list(dict.fromkeys(str(channel[k]) for k in
                     ("comm_card_id", "deductions_card_id", "platform_deductions_card_id") if channel.get(k)))
        body = {"action": "1" if side == "Buy" else "2", "counter_id": counter,
                "order_type": kind, "quantity": quantity, "time_in_force": "0",
                "settlement_currency": "USD", "statistics_entry": "classic_quick_mode",
                "commission_free": True, "amount_deducted": True, "platform_amount_deducted": True,
                "card_ids": cards}
        if price is not None:
            # Preserve the original intent/fingerprint; reconcile against this
            # effective request price so old command IDs remain deduplicated.
            body.update(price=OrderAutomation.order_price(price, side), force_only_rth="2")
            pricing.update(priceSource="command", referencePrice=price)
        elif extended_market:
            selected = self.price_books.price(symbol, side, quantity)
            pricing.update(selected.details())
            pricing["priceBookAgeSeconds"] = round(time.time() - selected.timestamp_ns / 1e9, 3)
            effective = OrderAutomation.order_price(selected.price, side, "Kafka book price")
            body.update(price=effective, force_only_rth="2")
        else:
            # A true market order has no client-selected price. Only the
            # extended-hours limit conversion needs a quote/book lookup.
            pricing["priceSource"] = "broker_market_execution"
        pricing["effectiveOrderType"] = kind
        if "price" in body:
            pricing["submittedPrice"] = body["price"]
        workflow_step("prepare_ticket", **pricing)
        reservations = [r["request"] for r in self._managed().values()
                        if int(r["request"]["action"]) == 1]
        if side == "Buy" and reservations:
            context = self.client.account_context()
            cash = self._read("cash", {"account_channel": context["account_channel"]})
            if str(cash.get("account_channel", "")) != context["account_channel"] or not cash.get("account_no"):
                raise ValueError("Cannot verify the account for overlapping IOC buys")
            usd = [decimal(row["balance"]) for row in cash["cash_balance"] if row["currency"] == "USD"]
            held = sum(decimal(r["price"]) * decimal(r["quantity"]) for r in reservations)
            if len(usd) != 1 or held + decimal(body["price"]) * decimal(quantity) > usd[0]:
                raise ValueError("Overlapping IOC buys exceed available USD")
        LOG.info("api_order_pricing command_id=%s %s", command_context.get(), json.dumps(pricing, separators=(",", ":")))
        return body, pricing

    def _reconcile(self, record, key):
        workflow_step("reconcile_submission")
        identifier = record.get("order_id")
        if not identifier and record.get("intent", {}).get("kill"):
            observed = self.journal.observed_ioc(key)
            if observed:
                identifier = observed[0]
        expected = record["request"]
        reference = expected.get("client_request_id")
        if not identifier:
            # Immediate fills can be absent from the open-only poll before
            # a lost submit reply is detected. Expand only this recovery read.
            matches = [row for row in self._orders(include_terminal=True)
                       if reference and row.get("client_request_id") == reference]
            if len(matches) != 1 or not self._matches_request(matches[0], expected):
                raise OrderUncertain("Submission outcome is unknown; it was not resubmitted. Inspect the order journal and broker orders.",
                                     submitted=True)
            identifier = order_id(matches[0])
        row = self._detail(identifier)
        if not self._matches_request(row, expected):
            raise OrderUncertain("Acknowledged order does not match the intended ticket.", submitted=True)
        if not record.get("order_id"):
            if (not reference or row.get("client_request_id") not in (None, "", reference)
                    or any(other.get("intent") and other["command_id"] != key and (
                        other.get("order_id") == identifier or
                        (other.get("request") or {}).get("client_request_id") == reference)
                        for other in self.journal.records())):
                raise OrderUncertain("Broker ticket or client request has conflicting ownership.", submitted=True)
            record.update(order_id=identifier, phase="accepted")
            self.journal.save(key, record)
        return row

    def _wait_ioc_deadline(self, record):
        if record.get("ioc_cancel_due_at") is not None:
            observed = self.journal.observed_ioc(record["command_id"])
            if observed and observed[0] != record["order_id"]:
                raise OrderUncertain("Conflicting exact tickets before IOC cancellation", submitted=True)
            if observed and observed[1] < record["ticket_known_at"]:
                interval = record["ioc_cancel_due_at"] - record["ticket_known_at"]
                record.update(ticket_known_at=observed[1], ioc_cancel_due_at=observed[1] + interval)
                self.journal.save(record["command_id"], record)
        remaining = self.journal.ioc_remaining(record)
        if remaining > 0:
            self.sleeper(remaining)

    def _cancel_one(self, identifier, record, key, *, verified_row=None):
        workflow_step("confirm_cancel", orderId=identifier)
        row = verified_row if verified_row is not None else self._detail(identifier)
        if row["status"] in TERMINAL:
            return row
        if not record.get("cancel_sent_at"):
            body = {**self.client.account_context(), "order_id": identifier, "order_id_str": identifier}
            def sent():
                self._wait_ioc_deadline(record)
                record["cancel_sent_at"] = time.time()
                self.journal.save(key, record)
            try:
                self.client.write("withdraw", body, before_send=sent)
            except (ApiError, SessionError):
                workflow_retry("Cancel response was not confirmed; checking its order status")
        # A cancel acknowledgment is not a terminal status. Never treat absence of a
        # Cancel button or a timeout as successful cancellation.
        for delay in self.settings.get("api.cancelPollDelaysSeconds", [0, 1, 1, 2]):
            if delay:
                self.sleeper(delay)
            row = self._detail(identifier)
            if row["status"] in TERMINAL:
                return row
        raise OrderUncertain("Cancellation is still unconfirmed; no additional cancel was sent.", submitted=bool(record.get("request")))

    def _order(self, symbol, quantity, side, price=None, *, kill=False, ioc_cancel_after_ms=None, background_ioc=False,
               dry_run=False, no_submit=False, recovery=False):
        symbol = OrderAutomation.normalize_symbol(symbol)
        side = OrderAutomation.normalize_side(side)
        quantity = OrderAutomation.positive_number(quantity, "quantity")
        price = OrderAutomation.positive_number(price, "price") if price is not None else None
        intent = {"symbol": symbol, "side": side, "quantity": quantity, "price": price, "kill": kill}
        if ioc_cancel_after_ms is not None:
            if not kill or type(ioc_cancel_after_ms) is not int or not 0 <= ioc_cancel_after_ms <= 300_000:
                raise ValueError("IOC cancellation delay must be an integer from 0 to 300000 ms")
            intent["ioc_cancel_after_ms"] = ioc_cancel_after_ms
        fingerprint = hashlib.sha256(json.dumps(intent, sort_keys=True).encode()).hexdigest()
        key = command_context.get() or "cli:" + uuid.uuid4().hex
        with self._lock():
            workflow_attempt(1)
            if dry_run or no_submit:
                workflow_step("prepare_ticket")
                self._guard_submission()
                body, pricing = self._prepare(symbol, quantity, side, price)
                return {"ok": True, "dryRun": dry_run, "submitted": False, "kill": kill,
                        "ticket": {k: v for k, v in body.items() if k != "card_ids"}, "pricing": pricing}
            self._order_action_delay()
            record = self.journal.read(key)
            if recovery and (not record or not record.get("sent_at") or record.get("phase") == "prepared"):
                raise OrderUncertain("Recovery lost the dispatched journal record. No request was sent.", submitted=True)
            if record:
                if record.get("fingerprint") != fingerprint:
                    raise ValueError("Command ID was already used for a different order.")
                if record.get("result"):
                    return {**record["result"], "deduplicated": True}
                if key in self._managed():
                    return self._pending_receipt(record)
                if record.get("order_id") and kill and record["phase"] != "rejected":
                    # A different process may be completing this same ticket.
                    with self._completion_lock(key):
                        latest = self.journal.read(key)
                        if not latest or latest.get("order_id") != record["order_id"]:
                            raise OrderUncertain("Missing original IOC record", submitted=True)
                        if latest.get("result"):
                            return {**latest["result"], "deduplicated": True}
                        if latest["phase"] == "rejected":
                            raise OrderFailed(latest.get("broker_status", "RejectedStatus"))
                        row = self._reconcile(latest, key)
                        return self._finish_order(latest, key, kill, row)
                if record["phase"] == "rejected":
                    raise ValueError("This command was previously rejected; use a new command ID for a new intent.")
            if not record or record["phase"] == "prepared":
                workflow_step("prepare_ticket")
                previous = self._guard_submission(allocate_reference=True)
                body, pricing = self._prepare(symbol, quantity, side, price)
                # Match the app's millisecond request-ID format, monotonically across
                # this account's journal, including multiple processes in the same ms.
                request_id = str(max(time.time_ns() // 1_000_000, previous + 1))
                body["client_request_id"] = request_id
                record = {"account": self.journal.account, "command_id": key, "fingerprint": fingerprint,
                          "intent": intent, "request": body, "pricing": pricing, "phase": "prepared"}
                self.journal.save(key, record)
                def sent():
                    record.update(phase="dispatched", sent_at=time.time())
                    self.journal.save(key, record)
                workflow_step("submit")
                try:
                    response = self.client.write("submit", body, before_send=sent)
                    record.update(order_id=order_id(response), phase="accepted")
                    self.journal.save(key, record)
                except ApiError as error:
                    # A server-side failure can be ambiguous even with an HTTP reply.
                    record["phase"] = "rejected" if 400 <= error.result.http_status < 500 else "ambiguous"
                    self.journal.save(key, record)
                    if record["phase"] == "rejected":
                        raise
                except (SessionError, ValueError, KeyError, OSError):
                    if record["phase"] == "prepared":
                        raise
                    record["phase"] = "ambiguous"
                    try:
                        self.journal.save(key, record)
                    except (SessionError, OSError) as error:
                        raise OrderUncertain("Submission journal could not be saved; inspect broker orders before continuing.",
                                             submitted=bool(record.get("order_id"))) from error
            if record["phase"] == "ambiguous" or record["phase"] == "dispatched":
                workflow_retry("Submission response is ambiguous; reconciling without resubmission")
                workflow_attempt(2)
            workflow_step("confirm_result")
            try:
                row = self._reconcile(record, key)
                if background_ioc and kill and row["status"] not in TERMINAL:
                    return self._queue_ioc(record, row)
                return self._finish_order(record, key, kill, row)
            except (SessionError, ApiError, ValueError, OSError, KeyError) as error:
                raise OrderUncertain("Order was acknowledged but confirmation failed; inspect its recorded order ID.",
                                     submitted=bool(record.get("order_id"))) from error

    def _finish_order(self, record, key, kill, row):
        if kill and row["status"] not in TERMINAL:
            workflow_step("fok_cancel")
            row = self._cancel_one(record["order_id"], record, key, verified_row=row)
        self._remember_order(record, row)
        if row["status"] in {"RejectedStatus", "ExpiredStatus"}:
            record.update(phase="rejected", broker_status=row["status"])
            self.journal.save(key, record)
            raise OrderFailed(row["status"])
        result = {"ok": True, "submitted": True, "kill": kill, "result": "api_order",
                  "status": row["status"], "filledPrice": row.get("executed_price", ""),
                  "filledQty": row.get("executed_qty", "0"), "orderId": record["order_id"]}
        if record.get("pricing"):
            result["pricing"] = record["pricing"]
        record.update(phase="finished", result=result)
        self.journal.save(key, record)
        return result

    def recover_pending(self):
        """Reconcile interrupted commands before the runner accepts new work.

        Existing requests are only looked up. An acknowledged synthetic FOK may
        still need its one cancellation request after an interrupted process.
        """
        with self._lock():
            managed = self._managed()
            records = [r for r in self.journal.records() if r.get("command_id") not in managed]
        recovered = 0
        deferred = None
        for record in records:
            if not record.get("sent_at") or record.get("phase") in {"finished", "rejected"}:
                continue
            intent = record["intent"]
            token = command_context.set(record["command_id"])
            try:
                try:
                    self._order(intent["symbol"], intent["quantity"], intent["side"], intent["price"],
                                kill=intent["kill"], ioc_cancel_after_ms=intent.get("ioc_cancel_after_ms"), recovery=True)
                except OrderFailed as error:
                    # The exact ticket was reconciled and its terminal failure
                    # saved. It cannot fill later or block startup indefinitely.
                    LOG.warning("api_recovery_terminal_failure command_id=%s status=%s", record["command_id"], error.status)
                recovered += 1
            except OrderUncertain as error:
                # A single ambiguous acceptance must not strand unrelated
                # tickets behind it. Keep the account hold after this pass.
                if deferred is None:
                    deferred = error
            finally:
                command_context.reset(token)
        if deferred is not None:
            raise deferred
        LOG.info("api_recovery_finished recovered_commands=%d", recovered)
        return {"ok": True, "recovered": recovered}

    @logged_workflow
    def market_order(self, symbol, quantity, side, *, dry_run=False, no_submit=False):
        self._wait_for_slot(False)
        return self._order(symbol, quantity, side, dry_run=dry_run, no_submit=no_submit)

    @logged_workflow
    def limit_order(self, symbol, price, quantity, side, *, kill=False, ioc_cancel_after_ms=None, dry_run=False,
                    no_submit=False, background_ioc=False):
        self._wait_for_slot(background_ioc and kill)
        return self._order(symbol, quantity, side, price, kill=kill, ioc_cancel_after_ms=ioc_cancel_after_ms,
                           dry_run=dry_run,
                           no_submit=no_submit, background_ioc=background_ioc)

    @logged_workflow
    def cancel_order(self, identifier, *, dry_run=False):
        if not isinstance(identifier, str) or not identifier or identifier != identifier.strip():
            raise ValueError("An exact broker order ID is required.")
        self._wait_for_slot(False)
        with self._lock():
            row = self._detail(identifier)
            if dry_run:
                return {"dryRun": True, "orderId": identifier, "status": row["status"]}
            self._order_action_delay()
            key = "cancel:" + identifier
            record = self.journal.read(key) or {"account": self.journal.account, "command_id": key,
                                               "phase": "cancel", "order_id": identifier}
            final = self._cancel_one(identifier, record, key)
            self._remember_order(record, final)
            record.update(phase="finished", status=final["status"])
            self.journal.save(key, record)
            return {"orderId": identifier, "status": final["status"],
                    "canceled": final["status"] in {"CanceledStatus", "PartialWithdrawal"}}

    @logged_workflow
    def cancel_all(self, *, dry_run=False):
        self._wait_for_slot(False)
        with self._lock():
            workflow_attempt(1)
            if not dry_run:
                self._order_action_delay()
            rows = self._orders()
            if any(row.get("status") not in ACTIVE | TERMINAL for row in rows):
                raise ValueError("An unknown order status prevents cancel-all.")
            pending = [row for row in rows if row["status"] in ACTIVE]
            if dry_run:
                return {"dryRun": True, "canceledCount": 0, "remainingDetected": len(pending), "canceledOrders": []}
            maximum = int(self.settings.get("automation.maxCancelCount", 50))
            canceled = []
            for row in pending[:maximum]:
                identifier = order_id(row)
                key = "cancel:" + identifier
                record = self.journal.read(key) or {"account": self.journal.account, "command_id": key,
                                                   "phase": "cancel", "order_id": identifier}
                final = self._cancel_one(identifier, record, key)
                self._remember_order(record, final)
                record.update(phase="finished", status=final["status"])
                self.journal.save(key, record)
                if final["status"] in {"CanceledStatus", "PartialWithdrawal"}:
                    canceled.append({"orderId": identifier, "status": final["status"]})
            remaining = [row for row in self._orders() if row["status"] not in TERMINAL]
            if remaining:
                raise OrderUncertain("Cancel-all finished with open orders remaining.")
            return {"completedAt": datetime.now(timezone.utc).isoformat(), "dryRun": False,
                    "canceledCount": len(canceled), "remainingDetected": 0, "canceledOrders": canceled}
