"""The provisioning queue: every user change goes through here.

Single-user provisioning and the full sync both queue per-user entries, each
stamped with the version CPG took before reading the data. A newer version of
a user replaces the older one, and one worker applies one user at a time.

CPG states every user's condition explicitly (``active``, ``connect_access``).
A user missing from a full sync means nothing: nobody is deactivated for being
absent.

What is waiting to be applied lives in this process's memory. What was applied
is recorded in connect.provisioning_state (a hash and a version per user) and
cached here, so a full sync that changes nothing writes one row: its version.
A restart loses whatever was waiting; CPG sends a full sync whenever Synapse
registers with it at start-up, and that sync is compared against the recorded
state and queues the difference again.
"""

import heapq
import itertools
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

import sentry_sdk
from synapse.logging.context import make_deferred_yieldable, run_in_background
from synapse.types import JsonDict
from synapse.util.async_helpers import timeout_deferred

from ..helpers.request_context import log_event
from .populator import Populator, has_connect_access, is_active
from .provisioning_store import Applied, ProvisioningStore, payload_hash

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)

# How often the worker looks for something to do. Looking is a check of two
# in-memory heaps; it queries nothing.
POLL_SECONDS = 1.0

# Wait after a failed attempt: doubles each time, up to the cap.
RETRY_BASE_MS = 30_000
RETRY_CAP_MS = 60 * 60 * 1000

# Failed attempts on one entry before Sentry hears about it. The worker keeps
# retrying after that, at the capped wait.
ALERT_AFTER_ATTEMPTS = 5

BULK_GUARD_TRIPPED = "Provisioning bulk guard tripped, entries held"
USERS_ABSENT = "Live accounts missing from the full sync"
ENTRY_FAILING = "Provisioning entry keeps failing"


def is_version(value: Any) -> bool:
    """Whether ``value`` is a provisioning version CPG sent: an int, not a bool.

    Args:
        value (Any): The candidate version.

    Returns:
        bool: True for a positive int that is not a bool.
    """
    return type(value) is int and value > 0


def version_or_now(value: Any) -> int:
    """The version CPG sent, or the arrival time for a CPG that sends none.

    An older CPG read its data just before sending, so the arrival time (in
    nanoseconds, the unit of CPG's versions) stands in for it.

    Args:
        value (Any): The version from the request, if any.

    Returns:
        int: The version to queue the payload under.
    """
    return value if is_version(value) else time.time_ns()


def alert(message: str, fingerprint: str, details: dict[str, Any]) -> None:
    """Raises a Sentry issue, grouped by a fixed fingerprint.

    Args:
        message (str): The issue title.
        fingerprint (str): What repeated occurrences group under.
        details (dict[str, Any]): Shown on the issue.
    """
    with sentry_sdk.new_scope() as scope:
        scope.fingerprint = ["populator-provisioning-queue", fingerprint]
        scope.set_context("provisioning_queue", details)
        sentry_sdk.capture_message(message, level="error")


@dataclass(eq=False)
class Pending:
    """One user's newest payload, waiting to be applied.

    Attributes:
        external_id: The user's SCIM id.
        version: The version CPG stamped on the payload.
        payload: The user as CPG sent it.
        payload_hash: The payload's hash.
        not_before_ms: Earliest time the worker may apply it (0: right away).
        seq: Order of arrival, to apply the oldest first.
        attempts: Failed attempts to apply it.
        held: Stopped by the bulk guard; the worker skips it.
    """

    external_id: str
    version: int
    payload: JsonDict
    payload_hash: str
    not_before_ms: int
    seq: int
    attempts: int = 0
    held: bool = False

    @property
    def active(self) -> bool:
        return is_active(self.payload)

    @property
    def connect_access(self) -> bool:
        return has_connect_access(self.payload)

    @property
    def restricts(self) -> bool:
        return not self.active or not self.connect_access


class ProvisioningQueue:
    """Queues incoming user payloads and applies them, one user at a time."""

    def __init__(
        self,
        config: dict[str, Any],
        hs: "HomeServer",
        populator: Populator,
        store: ProvisioningStore,
    ):
        self.api = hs.get_module_api()
        self.clock = hs.get_clock()
        self.reactor = hs.get_reactor()
        self.populator = populator
        self.store = store

        # How long losing Connect access waits before it is applied. Access
        # that comes back within it never reaches Synapse.
        self.grace_ms = int(config.get("access_loss_grace_seconds", 120)) * 1000
        # One full sync may newly deactivate or suspend at most
        # max(floor, fraction x users in the sync) users; beyond that they are
        # held for someone to look at.
        self.guard_floor = int(config.get("max_bulk_restrictions_floor", 15))
        self.guard_fraction = float(config.get("max_bulk_restrictions_fraction", 0.1))
        # How long applying one user may take before the worker gives up on
        # it, schedules a retry and moves on. One stuck user (a registration
        # waiting on an unreachable bridge, say) must not hold up the rest.
        self.apply_timeout_s = float(config.get("apply_timeout_seconds", 120))
        # How often CPG is asked for a full sync, as a backstop for anything
        # lost or missed (0: never).
        self.resync_ms = int(config.get("full_sync_interval_seconds", 900)) * 1000

        # What was applied to each user, by SCIM id: the table, cached. None
        # until loaded.
        self.applied: Optional[dict[str, Applied]] = None
        # What is waiting, by SCIM id. At most one entry per user.
        self.pending: dict[str, Pending] = {}

        # Entries ready to apply: deactivations and suspensions first, then
        # the oldest. An entry replaced since it was pushed is skipped when
        # popped.
        self._ready: list[tuple[bool, int, Pending]] = []
        # Entries waiting for their not_before time, earliest first.
        self._delayed: list[tuple[int, int, Pending]] = []
        self._seq = itertools.count()
        # The entry the worker is applying right now, if any.
        self._in_flight: Optional[Pending] = None

        # The newest full sync version recorded since this process started.
        self._sync_version = 0

        self._last_resync_ms = self.clock.time_msec()
        # The absent accounts last reported, so each set is reported once.
        self._reported_absent: frozenset[str] = frozenset()

    def start(self) -> None:
        self.api.run_as_background_process("provisioning_queue", self._run)

    async def enqueue_single_user(self, user: JsonDict, version: Any = None) -> None:
        """Queues one user from single-user provisioning.

        Args:
            user (JsonDict): A SCIM user from CPG.
            version (Any): When CPG read the data, if it said.
        """
        await self._load()
        self._offer(user, version_or_now(version), self.clock.time_msec())

    async def enqueue_full_sync(
        self, users: list[JsonDict], version: Any = None
    ) -> None:
        """Queues the users of a full sync whose payload changed.

        Users whose payload is unchanged are only noted, in memory, as seen at
        this version; the sync's version is recorded once, so that survives a
        restart. Users missing from the sync are reported, never deactivated.

        Args:
            users (list[JsonDict]): Every user CPG reports on, each explicit.
            version (Any): When CPG read the data, if it said.
        """
        await self._load()
        version = version_or_now(version)
        now_ms = self.clock.time_msec()
        by_id = {user["id"]: user for user in users}

        unrestricted_before = {
            external_id
            for external_id in by_id
            if self._is_known_unrestricted(external_id)
        }
        queued = [
            entry
            for user in by_id.values()
            if (entry := self._offer(user, version, now_ms, quiet=True)) is not None
        ]
        held = self._hold_if_too_many(queued, unrestricted_before, len(by_id))

        log_event(
            logger,
            "Full sync queued",
            user_count=len(by_id),
            queued_count=len(queued),
            held_count=held,
            pending_count=len(self.pending),
            version=version,
        )
        if version > self._sync_version:
            self._sync_version = version
            await self.store.save_sync_version(version, now_ms)
        await self._report_absent(list(by_id.values()), version)

    async def _load(self) -> None:
        if self.applied is None:
            self.applied = await self.store.load_all()

    def _known_version(self, external_id: str) -> int:
        known = self.pending.get(external_id) or self.applied[external_id]
        return known.version

    def _is_known_unrestricted(self, external_id: str) -> bool:
        known = self.pending.get(external_id) or self.applied.get(external_id)
        return known is not None and not known.restricts

    def _offer(
        self, user: JsonDict, version: int, now_ms: int, quiet: bool = False
    ) -> Optional[Pending]:
        """Queues a user's payload unless it is stale or unchanged.

        The payload is compared with what is waiting for the user, or else with
        what was last applied. A version no newer than that one is stale and
        dropped. The same payload at a newer version only raises the version.

        Losing Connect access waits out the grace period. A deactivation
        (``active`` false) does not: that is the user's own flag, not group
        membership. A waiting loss replaced by another payload that also has
        no access keeps its time, so repeated syncs don't extend it.

        Args:
            user (JsonDict): The user as CPG sent it.
            version (int): The payload's version.
            now_ms (int): The current time.
            quiet (bool): Don't log a stale payload (a full sync logs a count).

        Returns:
            Optional[Pending]: The queued entry, or None if nothing was queued.
        """
        external_id = user["id"]
        waiting = self.pending.get(external_id)
        known = waiting or self.applied.get(external_id)
        hashed = payload_hash(user)

        if known is not None:
            if known.version >= version:
                if not quiet:
                    log_event(
                        logger,
                        "Stale provisioning update ignored",
                        user_id=external_id,
                        version=version,
                        known_version=known.version,
                    )
                return None
            if known.payload_hash == hashed:
                known.version = version
                return None

        applied = self.applied.get(external_id)
        if (
            waiting is not None
            and waiting is not self._in_flight
            and applied is not None
            and applied.payload_hash == hashed
        ):
            # Back to what is already applied before the waiting change was
            # ever applied (access lost and restored within the grace period,
            # say): there is nothing left to do for this user.
            del self.pending[external_id]
            applied.version = version
            return None

        not_before_ms = 0
        if is_active(user) and not has_connect_access(user):
            if waiting is not None and not waiting.connect_access:
                not_before_ms = waiting.not_before_ms
            elif known is None or known.connect_access:
                not_before_ms = now_ms + self.grace_ms

        entry = Pending(
            external_id=external_id,
            version=version,
            payload=user,
            payload_hash=hashed,
            not_before_ms=not_before_ms,
            seq=next(self._seq),
        )
        self.pending[external_id] = entry
        self._schedule(entry)
        return entry

    def _schedule(self, entry: Pending) -> None:
        if entry.not_before_ms > self.clock.time_msec():
            heapq.heappush(self._delayed, (entry.not_before_ms, entry.seq, entry))
        else:
            heapq.heappush(self._ready, (not entry.restricts, entry.seq, entry))

    def _hold_if_too_many(
        self, queued: list[Pending], unrestricted_before: set[str], user_count: int
    ) -> int:
        """Holds a full sync's new restrictions when there are too many.

        A sync that would newly deactivate or suspend more users than the limit
        is far more likely a bad payload than a real event. Those entries stay
        queued but the worker skips them until a newer payload for the user
        replaces them. Raising the limit and restarting Synapse releases them:
        the start-up sync queues them again under the new limit.

        Only users known to be unrestricted count. A user seen for the first
        time is not a change this sync caused. Accounts that were live before
        the queue existed are known: the table was seeded with them.

        Args:
            queued (list[Pending]): The entries the sync queued.
            unrestricted_before (set[str]): Users unrestricted before the sync.
            user_count (int): How many users the sync reports on.

        Returns:
            int: How many entries were held.
        """
        newly_restricted = [
            entry
            for entry in queued
            if entry.restricts and entry.external_id in unrestricted_before
        ]
        limit = max(self.guard_floor, int(self.guard_fraction * user_count))
        if len(newly_restricted) <= limit:
            return 0

        for entry in newly_restricted:
            entry.held = True

        details = {
            "newly_restricted": len(newly_restricted),
            "limit": limit,
            "user_count": user_count,
        }
        log_event(logger, BULK_GUARD_TRIPPED, level=logging.ERROR, **details)
        alert(BULK_GUARD_TRIPPED, "bulk-guard", details)
        return len(newly_restricted)

    async def _report_absent(self, users: list[JsonDict], version: int) -> None:
        """Reports live accounts the full sync did not mention.

        Nothing is done to them. CPG reports on every user it knows, so an
        account it stopped mentioning needs a person to look at it.

        A user known at a version newer than the sync's is not missing: the
        sync read its data before that user's newer data existed. A new hire
        registered from their own update just before an older sync arrives is
        the usual case.

        Args:
            users (list[JsonDict]): The users in the full sync.
            version (int): The full sync's version.
        """
        newer = [
            {"id": external_id}
            for external_id in self.applied.keys() | self.pending.keys()
            if self._known_version(external_id) > version
        ]
        absent = frozenset(await self.populator.accounts_missing_from(users + newer))
        if absent == self._reported_absent:
            return

        self._reported_absent = absent
        if not absent:
            return

        details = {"absent_count": len(absent), "sample": sorted(absent)[:20]}
        log_event(logger, USERS_ABSENT, level=logging.WARNING, **details)
        alert(USERS_ABSENT, "absent-users", details)

    async def _run(self) -> None:
        while True:
            try:
                await self.drain()
                await self._resync_if_due()
            except Exception as e:
                log_event(
                    logger,
                    "Provisioning queue worker failed, retrying",
                    level=logging.ERROR,
                    error=str(e),
                )
            await self.api.sleep(POLL_SECONDS)

    async def _resync_if_due(self) -> None:
        now_ms = self.clock.time_msec()
        if not self.resync_ms or now_ms - self._last_resync_ms < self.resync_ms:
            return

        self._last_resync_ms = now_ms
        await self.populator.request_full_sync()

    def _next_due(self) -> Optional[Pending]:
        now_ms = self.clock.time_msec()
        while self._delayed and self._delayed[0][0] <= now_ms:
            _, _, entry = heapq.heappop(self._delayed)
            if self._is_current(entry):
                heapq.heappush(self._ready, (not entry.restricts, entry.seq, entry))

        while self._ready:
            _, _, entry = heapq.heappop(self._ready)
            if self._is_current(entry):
                return entry

        return None

    def _is_current(self, entry: Pending) -> bool:
        return self.pending.get(entry.external_id) is entry and not entry.held

    async def drain(self) -> int:
        """Applies every entry that is due, one user at a time.

        Returns:
            int: How many entries were processed.
        """
        await self._load()
        processed = 0
        reactivated: list[JsonDict] = []
        while (entry := self._next_due()) is not None:
            await self._process(entry, reactivated)
            processed += 1

        # One request for the whole batch, so CPG evaluates each room once.
        await self.populator.request_room_recheck(reactivated)
        return processed

    async def _process(self, entry: Pending, reactivated: list[JsonDict]) -> None:
        # Taken before applying: the same payload seen again meanwhile raises
        # the entry's version, and what is recorded must be what was applied.
        applied = Applied(
            version=entry.version,
            payload_hash=entry.payload_hash,
            active=entry.active,
            connect_access=entry.connect_access,
        )
        self._in_flight = entry
        try:
            if await self._apply(entry.payload):
                reactivated.append(entry.payload)
            await self.store.save(entry.external_id, applied, self.clock.time_msec())
        except Exception as e:
            self._retry_later(entry, e)
            return
        finally:
            self._in_flight = None

        applied.version = max(applied.version, entry.version)
        self.applied[entry.external_id] = applied
        # A newer payload that arrived while this one was being applied is
        # still queued and is applied in its turn.
        if self.pending.get(entry.external_id) is entry:
            del self.pending[entry.external_id]

    async def _apply(self, user: JsonDict) -> bool:
        """Applies one user, giving up after the apply timeout.

        On timeout the apply is cancelled and a TimeoutError is raised, so the
        entry is retried like any other failure. Applying is idempotent: the
        retry picks up from whatever the first attempt got done.

        Args:
            user (JsonDict): The user as CPG sent it.

        Returns:
            bool: True if the account was reactivated.
        """
        return await make_deferred_yieldable(
            timeout_deferred(
                run_in_background(self.populator.apply_user, user),
                self.apply_timeout_s,
                self.reactor,
            )
        )

    def _retry_later(self, entry: Pending, error: Exception) -> None:
        if self.pending.get(entry.external_id) is not entry:
            # Replaced while it was being applied; the newer one is queued.
            return

        entry.attempts += 1
        wait_ms = min(RETRY_BASE_MS * 2 ** (entry.attempts - 1), RETRY_CAP_MS)
        entry.not_before_ms = self.clock.time_msec() + wait_ms
        entry.seq = next(self._seq)
        self._schedule(entry)

        details = {
            "user_id": entry.external_id,
            "version": entry.version,
            "attempts": entry.attempts,
            "error": str(error) or type(error).__name__,
        }
        log_event(
            logger,
            "Could not apply provisioning entry, will retry",
            level=logging.WARNING,
            **details,
        )
        if entry.attempts == ALERT_AFTER_ATTEMPTS:
            alert(ENTRY_FAILING, "entry-failing", details)
