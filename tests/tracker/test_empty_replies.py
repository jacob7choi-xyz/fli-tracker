"""How a sweep counts Google replies that carry no fares.

Only the HTTP call is faked, so the real parsing and unit accounting run.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from fli.search.client import Client
from fli.tracker.models import Route
from fli.tracker.scanner import ScanStats, scan_route

# The shape of a reply captured on 2027-01-02: HTTP 200, no payload, error 13.
ERROR_STATUS = [13, None, [["type.googleapis.com/travel.frontend.flights.ErrorResponse", []]]]


def _scan(row: list) -> ScanStats:
    """Scan one search whose reply is a single ``wrb.fr`` row."""
    reply = MagicMock(text=")]}'\n\n" + json.dumps([row, ["di", 56]]))
    stats = ScanStats(expected_units=1)
    route = Route(id=1, origin="DFW", destination="MIA", durations=[3], look_ahead=45)
    with patch.object(Client, "post", return_value=reply):
        assert scan_route(route, stats=stats) == []
    return stats


def test_an_error_reply_is_a_failed_search(caplog):
    stats = _scan(["wrb.fr", None, None, None, None, ERROR_STATUS])
    assert stats.complete is False
    assert "Google returned error 13" in caplog.text


@pytest.mark.parametrize(
    "row",
    [
        ["wrb.fr", None, None, None, None, None, "generic"],
        ["wrb.fr", None, None],
        ["wrb.fr", None, json.dumps([None, []])],
    ],
    ids=["no payload, no error", "short row", "payload without fares"],
)
def test_a_reply_without_fares_or_error_is_an_observation(row):
    assert _scan(row).complete is True
