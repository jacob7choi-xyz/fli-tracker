"""HTTP client implementation with impersonation, rate limiting and retry functionality.

This module provides a robust HTTP client that handles:
- User agent impersonation (to mimic a browser)
- Rate limiting (10 requests per second)
- Automatic retries with exponential backoff, except for HTTP 429
- Session management
- Error handling
"""

from typing import Any

from curl_cffi import requests
from ratelimit import limits, sleep_and_retry
from tenacity import (
    retry,
    retry_if_not_exception_type,
    stop_after_attempt,
    wait_exponential,
)

client = None


class RateLimitedError(Exception):
    """The server refused the request with HTTP 429 (too many requests).

    Not retried here: an immediate retry adds to the load being refused.
    Callers decide how long to wait.
    """


def _request_error(method: str, error: Exception) -> Exception:
    """Describe a failed request, keeping a 429 distinguishable from the rest."""
    message = f"{method} request failed: {error}"
    response = getattr(error, "response", None)
    if response is not None and response.status_code == 429:
        return RateLimitedError(message)
    return Exception(message)


class Client:
    """HTTP client with built-in rate limiting, retry and user agent impersonation functionality."""

    DEFAULT_HEADERS = {
        "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
    }

    # Request timeout in seconds (connect + read)
    DEFAULT_TIMEOUT = 30

    def __init__(self):
        """Initialize a new client session with default headers."""
        self._client = requests.Session()
        self._client.headers.update(self.DEFAULT_HEADERS)

    def __del__(self):
        """Clean up client session on deletion."""
        if hasattr(self, "_client"):
            self._client.close()

    @sleep_and_retry
    @limits(calls=10, period=1)
    @retry(
        retry=retry_if_not_exception_type(RateLimitedError),
        stop=stop_after_attempt(3),
        wait=wait_exponential(),
        reraise=True,
    )
    def get(self, url: str, **kwargs: Any) -> requests.Response:
        """Make a rate-limited GET request with automatic retries.

        Args:
            url: Target URL for the request
            **kwargs: Additional arguments passed to requests.get()

        Returns:
            Response object from the server

        Raises:
            RateLimitedError: If the server answers HTTP 429 (not retried)
            Exception: If request fails after all retries

        """
        try:
            kwargs.setdefault("timeout", self.DEFAULT_TIMEOUT)
            response = self._client.get(url, **kwargs)
            response.raise_for_status()
            return response
        except Exception as e:
            raise _request_error("GET", e) from e

    @sleep_and_retry
    @limits(calls=10, period=1)
    @retry(
        retry=retry_if_not_exception_type(RateLimitedError),
        stop=stop_after_attempt(3),
        wait=wait_exponential(),
        reraise=True,
    )
    def post(self, url: str, **kwargs: Any) -> requests.Response:
        """Make a rate-limited POST request with automatic retries.

        Args:
            url: Target URL for the request
            **kwargs: Additional arguments passed to requests.post()

        Returns:
            Response object from the server

        Raises:
            RateLimitedError: If the server answers HTTP 429 (not retried)
            Exception: If request fails after all retries

        """
        try:
            kwargs.setdefault("timeout", self.DEFAULT_TIMEOUT)
            response = self._client.post(url, **kwargs)
            response.raise_for_status()
            return response
        except Exception as e:
            raise _request_error("POST", e) from e


def get_client() -> Client:
    """Get or create a shared HTTP client instance.

    Returns:
        Singleton instance of the HTTP client

    """
    global client
    if not client:
        client = Client()
    return client
