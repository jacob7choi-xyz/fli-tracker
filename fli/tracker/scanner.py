"""Scanner that sweeps tracked routes and stores price snapshots.

For each active route, builds DateSearchFilters using the same parsers
and builders that the CLI and MCP server use, calls SearchDates, and
stores the results in the tracker database.
"""

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from fli.core.builders import build_date_search_segments
from fli.core.parsers import parse_cabin_class, parse_max_stops, resolve_airport
from fli.models import DateSearchFilters, PassengerInfo, TripType
from fli.models.airport import Airport
from fli.models.google_flights.base import MaxStops, SeatType
from fli.search import SearchDates
from fli.search.client import RateLimitedError
from fli.tracker.db import TrackerDB
from fli.tracker.models import PriceSnapshot, Route
from fli.tracker.regions import RouteGroup, route_group

logger = logging.getLogger(__name__)

# In the sweeps of 2026-12-30 to 2027-01-01, Google refused long runs of
# searches and often answered again later in the same sweep, so a sweep pauses
# before giving up. Two pauses leave most of the workflow's 20-minute limit
# for searching. The values are a starting point, not measured optima.
REFUSALS_BEFORE_PAUSE = 5
PAUSE_SECONDS = 180
MAX_PAUSES = 2


@dataclass
class ScanStats:
    """Collection-completeness accounting for one sweep.

    A unit is one SearchDates call: route x duration for round trips, one
    per route for one-way. A unit is COMPLETED when its search returned,
    including a legitimate zero-fare result (that is an observation); a
    network/API/parser failure is not completed. expected_units is set by
    the caller from intent, so units the scanner never reached still count
    as expected. These counts are the explicit collection result
    (2026-07 incident); `fli watch` exits non-zero when they differ.
    """

    expected_units: int = 0
    completed_units: int = 0

    @property
    def complete(self) -> bool:
        """Whether every intended collection unit completed."""
        return self.expected_units == self.completed_units


@dataclass
class RefusalPacer:
    """Decides when one sweep should pause or stop because searches are refused.

    Share one pacer across a sweep's routes: the refusals apply to the caller,
    not to a route.
    """

    refused_in_a_row: int = 0
    pauses: int = 0
    stopped: bool = False

    def ready(self) -> bool:
        """Return whether to run another search, pausing first if one is due."""
        if self.stopped:
            return False
        if self.refused_in_a_row < REFUSALS_BEFORE_PAUSE:
            return True
        if self.pauses == MAX_PAUSES:
            logger.error("Searches still refused after %d pauses; stopping", self.pauses)
            self.stopped = True
            return False
        self.pauses += 1
        self.refused_in_a_row = 0
        logger.warning(
            "%d searches refused in a row; pausing %d seconds (%d of %d)",
            REFUSALS_BEFORE_PAUSE,
            PAUSE_SECONDS,
            self.pauses,
            MAX_PAUSES,
        )
        time.sleep(PAUSE_SECONDS)
        return True

    def refused(self) -> None:
        """Record a search the server refused with HTTP 429."""
        self.refused_in_a_row += 1

    def answered(self) -> None:
        """Record a search the server answered."""
        self.refused_in_a_row = 0


def route_units(route: Route) -> int:
    """Count the collection units this route's scan intends to attempt."""
    return 1 if not route.is_round_trip else len(route.durations)


def _search_duration(
    route: Route,
    duration: int,
    origin: Airport,
    destination: Airport,
    seat_type: SeatType,
    stops: MaxStops,
    start_date: date,
    end_date: date,
    pacer: RefusalPacer,
) -> list[PriceSnapshot] | None:
    """Run a single SearchDates call for one duration.

    Returns the snapshots (possibly an empty list: a search that returned
    zero fares is still a completed observation), or None when the search
    itself failed. Callers use the None/list distinction for completeness
    accounting; the two must never be conflated.
    """
    segments, trip_type = build_date_search_segments(
        origin=origin,
        destination=destination,
        start_date=start_date.strftime("%Y-%m-%d"),
        trip_duration=duration if route.is_round_trip else None,
        is_round_trip=route.is_round_trip,
    )

    filters = DateSearchFilters(
        trip_type=trip_type,
        passenger_info=PassengerInfo(adults=1),
        flight_segments=segments,
        stops=stops,
        seat_type=seat_type,
        from_date=start_date.strftime("%Y-%m-%d"),
        to_date=end_date.strftime("%Y-%m-%d"),
        duration=duration if trip_type == TripType.ROUND_TRIP else None,
    )

    search_client = SearchDates()

    try:
        results = search_client.search(filters)
    except RateLimitedError:
        pacer.refused()
        logger.error(
            "Search refused (HTTP 429) for route %s -> %s (duration=%d)",
            route.origin,
            route.destination,
            duration,
        )
        return None
    except Exception:
        logger.exception(
            "Search failed for route %s -> %s (duration=%d)",
            route.origin,
            route.destination,
            duration,
        )
        return None

    pacer.answered()
    if not results:
        return []

    snapshots = []
    for date_price in results:
        departure_date = date_price.date[0].strftime("%Y-%m-%d")
        return_date = date_price.date[1].strftime("%Y-%m-%d") if len(date_price.date) > 1 else None
        snapshots.append(
            PriceSnapshot(
                route_id=route.id,
                departure_date=departure_date,
                return_date=return_date,
                price=date_price.price,
                currency=date_price.currency or "USD",
            )
        )
    return snapshots


def scan_route(
    route: Route, stats: ScanStats | None = None, pacer: RefusalPacer | None = None
) -> list[PriceSnapshot]:
    """Run date searches across all configured durations and return deduplicated snapshots.

    For each duration in route.durations, runs a separate SearchDates call.
    Results are deduplicated by (departure_date, return_date, price) to
    avoid storing identical itineraries found across different duration searches.

    Args:
        route: The tracked route to scan. Must have an assigned id.
        stats: Optional completeness accounting; completed_units is
            incremented for each search that returned (expected_units is
            the caller's responsibility, counted from intent).
        pacer: Shared across a sweep's routes so refusals are counted
            together. A new one is used when omitted.

    Returns:
        List of PriceSnapshot objects. Empty list if no results
        or if the search fails. Searches are skipped once the pacer stops.

    """
    if route.id is None:
        raise ValueError("Route must have an assigned id before scanning")
    if pacer is None:
        pacer = RefusalPacer()

    origin = resolve_airport(route.origin)
    destination = resolve_airport(route.destination)
    seat_type = parse_cabin_class(route.cabin_class)
    stops = parse_max_stops(route.max_stops)

    start_date = datetime.now().date() + timedelta(days=1)
    end_date = start_date + timedelta(days=route.look_ahead)

    # For one-way routes, duration doesn't matter -- search once
    if not route.is_round_trip:
        if not pacer.ready():
            return []
        result = _search_duration(
            route,
            route.durations[0],
            origin,
            destination,
            seat_type,
            stops,
            start_date,
            end_date,
            pacer,
        )
        if result is not None and stats is not None:
            stats.completed_units += 1
        return result or []

    # Search each duration and dedup by (departure_date, return_date, price)
    seen: set[tuple[str, str | None, float]] = set()
    all_snapshots: list[PriceSnapshot] = []

    for duration in route.durations:
        if not pacer.ready():
            break
        result = _search_duration(
            route,
            duration,
            origin,
            destination,
            seat_type,
            stops,
            start_date,
            end_date,
            pacer,
        )
        if result is None:
            continue
        if stats is not None:
            stats.completed_units += 1
        for snap in result:
            key = (snap.departure_date, snap.return_date, snap.price)
            if key not in seen:
                seen.add(key)
                all_snapshots.append(snap)

    logger.info(
        "Found %d prices for route %s -> %s (%d duration(s))",
        len(all_snapshots),
        route.origin,
        route.destination,
        len(route.durations),
    )
    return all_snapshots


def sweep(db: TrackerDB, group: RouteGroup | None = None) -> int:
    """Scan active routes and store price snapshots.

    Args:
        db: The tracker database to read routes from and write snapshots to.
        group: Optional route group filter ('domestic', 'coastal', or 'longhaul').
            When None, scans all active routes.

    Returns:
        Total number of price snapshots stored across all routes.

    """
    routes = db.list_routes(active_only=True)
    if group is not None:
        routes = [r for r in routes if route_group(r.origin, r.destination) == group]
    if not routes:
        logger.info("No active routes to scan")
        return 0

    total = 0
    for route in routes:
        logger.info("Scanning route %d: %s -> %s", route.id, route.origin, route.destination)
        try:
            snapshots = scan_route(route)
        except Exception:
            logger.exception(
                "Failed to scan route %d: %s -> %s",
                route.id,
                route.origin,
                route.destination,
            )
            continue
        if snapshots:
            count = db.add_snapshots(snapshots)
            total += count
            logger.info("Stored %d snapshots for route %d", count, route.id)

    logger.info("Sweep complete: %d total snapshots stored", total)
    return total
