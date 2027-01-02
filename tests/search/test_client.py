"""Tests for how the HTTP client treats refused and failed requests.

A local server stands in for Google, so the real curl_cffi errors are
exercised without touching the network.
"""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest

from fli.models import (
    Airport,
    DateSearchFilters,
    FlightSegment,
    PassengerInfo,
)
from fli.search import SearchDates
from fli.search.client import Client


@pytest.fixture()
def serve():
    """Start a server that always answers with one status; return its URL and hits."""
    servers = []

    def start(status: int):
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                hits.append(self.command)
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST = answer

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}/", hits

    yield start
    for server, thread in servers:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.fixture()
def no_backoff():
    """Skip the real waits between retries."""
    with (
        patch.object(Client.get.retry, "sleep", lambda seconds: None),
        patch.object(Client.post.retry, "sleep", lambda seconds: None),
    ):
        yield


@pytest.mark.parametrize("method", ["get", "post"])
def test_a_429_is_named_and_not_retried(serve, no_backoff, method):
    url, hits = serve(429)

    with pytest.raises(Exception) as caught:
        getattr(Client(), method)(url)

    assert type(caught.value).__name__ == "RateLimitedError"
    assert len(hits) == 1


@pytest.mark.parametrize("method", ["get", "post"])
def test_other_errors_are_still_tried_three_times(serve, no_backoff, method):
    url, hits = serve(503)

    with pytest.raises(Exception, match="HTTP Error 503") as caught:
        getattr(Client(), method)(url)

    assert type(caught.value) is Exception
    assert len(hits) == 3


def test_a_date_search_reports_a_429_as_such(serve, no_backoff):
    url, _ = serve(429)
    filters = DateSearchFilters(
        passenger_info=PassengerInfo(adults=1),
        flight_segments=[
            FlightSegment(
                departure_airport=[[Airport.DFW, 0]],
                arrival_airport=[[Airport.MIA, 0]],
                travel_date="2099-01-01",
            )
        ],
        from_date="2099-01-01",
        to_date="2099-01-10",
    )

    with patch.object(SearchDates, "BASE_URL", url), pytest.raises(Exception) as caught:
        SearchDates().search(filters)

    assert type(caught.value).__name__ == "RateLimitedError"
