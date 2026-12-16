"""Bounds how long a send waits for the people it mentions to be added."""

from typing import Awaitable, Callable, TypeVar

from synapse.logging.context import make_deferred_yieldable, run_in_background
from synapse.util.async_helpers import stop_cancellation, timeout_deferred
from twisted.internet.interfaces import IReactorTime

T = TypeVar("T")


async def with_deadline(
    reactor: IReactorTime, seconds: float, work: Callable[[], Awaitable[T]]
) -> T:
    """Wait at most this long for some work, without cancelling it.

    Cancelling a membership change halfway isn't safe, so work that overruns is
    left to finish on its own; only the caller stops waiting.

    Args:
        reactor: The reactor that tells the time.
        seconds: How long to wait.
        work: The work to start.

    Returns:
        Whatever the work returns.
    """
    started = run_in_background(work)
    waiting = timeout_deferred(stop_cancellation(started), seconds, reactor)
    return await make_deferred_yieldable(waiting)
