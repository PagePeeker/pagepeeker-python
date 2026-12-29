"""PagePeeker screenshot API client. Docs: https://pagepeeker.com/docs/v3/"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

__all__ = ["PagePeeker", "PagePeekerError", "__version__"]
__version__ = "1.1.0"

BASE_URL = "https://api.pagepeeker.com/v3"
MAX_WAIT = 60  # seconds
REQUEST_TIMEOUT = 30  # seconds, on top of a request's wait
NOT_IN_SIGNED_LINKS = ("wait", "fresh", "inline")
USER_AGENT = f"pagepeeker-python/{__version__}"


class PagePeekerError(Exception):
    """An API error, a failed render, or one of timeout, network_error, invalid_response, missing_key,
    missing_signing_secret."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int | None = None,
        fields: dict[str, str] | None = None,
        reason_url: str | None = None,
        id: str | None = None,
        retry_after: int | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.fields = fields
        self.reason_url = reason_url
        self.id = id
        self.retry_after = retry_after

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


class PagePeeker:
    """A client for the PagePeeker API.

    api_key and signing_secret default to the PAGEPEEKER_API_KEY and PAGEPEEKER_SIGNING_SECRET environment variables.
    timeout is how long screenshot() waits for a render, and poll_interval how often it checks, both in seconds.
    """

    def __init__(
        self,
        api_key: str | None = None,
        signing_secret: str | None = None,
        *,
        timeout: float = 120,
        poll_interval: float = 10,
        base_url: str = BASE_URL,
    ):
        self.api_key = api_key if api_key is not None else os.environ.get("PAGEPEEKER_API_KEY")
        self.signing_secret = (
            signing_secret if signing_secret is not None else os.environ.get("PAGEPEEKER_SIGNING_SECRET")
        )
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.base_url = base_url.rstrip("/")

    def screenshot(self, url: str, *, timeout: float | None = None, **options: Any) -> dict[str, Any]:
        """Takes a screenshot and waits until it is done. Raises PagePeekerError if the render fails.

        Options: https://pagepeeker.com/docs/v3/options/
        """
        timeout = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + timeout
        wait = _seconds_until(deadline)
        shot = self._request("POST", "/shot", body={"url": url, **options, "wait": wait}, wait=wait, deadline=deadline)

        while shot["status"] == "queued":
            left = deadline - time.monotonic()
            if left <= 0:
                raise PagePeekerError("timeout", f"Not rendered within {timeout:g} seconds.", id=shot["id"])
            time.sleep(min(self.poll_interval, left))
            shot = self._request("GET", _shot_path(shot["id"], options.get("inline")), deadline=deadline)

        if shot["status"] == "failed":
            raise PagePeekerError(
                shot.get("reason", "failed"),
                shot.get("message", "The render failed."),
                reason_url=shot.get("reason_url"),
                id=shot["id"],
            )
        return shot

    def create_shot(self, url: str, **options: Any) -> dict[str, Any]:
        """Requests a screenshot and returns the response without waiting: done, queued or failed."""
        return self._request("POST", "/shot", body={"url": url, **options}, wait=options.get("wait") or 0)

    def get_shot(self, shot_id: str, *, inline: bool = False) -> dict[str, Any]:
        """Returns a render by its id: done, queued or failed."""
        return self._request("GET", _shot_path(shot_id, inline))

    def download(self, shot: dict[str, Any]) -> bytes:
        """Returns the bytes of the image or PDF."""
        if isinstance(shot.get("image_base64"), str):
            return base64.b64decode(shot["image_base64"])
        if not shot.get("url"):
            message = f"Render {shot.get('id')} has no file (status: {shot.get('status')})."
            raise PagePeekerError("invalid_response", message, id=shot.get("id"))

        request = urllib.request.Request(shot["url"], headers={"User-Agent": USER_AGENT})
        try:
            with _open(request, REQUEST_TIMEOUT) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            error.close()
            code = "not_found" if error.code == 404 else "invalid_response"
            message = f"GET {shot['url']}: HTTP {error.code}."
            raise PagePeekerError(code, message, status=error.code, id=shot.get("id")) from None

    def usage(self) -> dict[str, Any]:
        """Returns this period's usage and the plan's limits."""
        return self._request("GET", "/usage")

    def reasons(self) -> list[dict[str, Any]]:
        """Returns every reason a render can fail."""
        return self._request("GET", "/reasons", auth=False)["reasons"]

    def reason(self, code: str) -> dict[str, Any]:
        """Returns one reason a render can fail."""
        return self._request("GET", f"/reasons/{urllib.parse.quote(code, safe='')}", auth=False)

    def ips(self) -> list[str]:
        """Returns the IP addresses PagePeeker's browsers use."""
        return self._request("GET", "/ips", auth=False)["ips"]

    def signed_url(self, url: str, **options: Any) -> str:
        """Returns a signed link to a screenshot, for use in an <img> tag. Create it on your server."""
        if not self.api_key:
            raise PagePeekerError("missing_key", "No API key: pass api_key or set PAGEPEEKER_API_KEY.")
        if not self.signing_secret:
            raise PagePeekerError(
                "missing_signing_secret", "No signing secret: pass signing_secret or set PAGEPEEKER_SIGNING_SECRET."
            )
        refused = [name for name in NOT_IN_SIGNED_LINKS if options.get(name) is not None]
        if refused:
            raise PagePeekerError(
                "unknown_option",
                f"Signed links don't take {', '.join(refused)}.",
                fields={name: "Not allowed in signed links." for name in refused},
            )

        query = f"{_to_query({'url': url, **options})}&key_id={_encode(self.api_key[:8])}"
        signature = hmac.new(self.signing_secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        return f"{self.base_url}/shot?{query}&signature={signature}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        auth: bool = True,
        wait: int = 0,
        deadline: float | None = None,
    ) -> Any:
        if deadline is None:
            deadline = time.monotonic() + self.timeout
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if auth:
            if not self.api_key:
                raise PagePeekerError("missing_key", "No API key: pass api_key or set PAGEPEEKER_API_KEY.")
            headers["Authorization"] = f"Bearer {self.api_key}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        url = self.base_url + path

        while True:
            request = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with _open(request, wait + REQUEST_TIMEOUT) as response:
                    return _parse(method, url, response.status, response.read())
            except urllib.error.HTTPError as error:
                with error:
                    answer = _parse(method, url, error.code, error.read())
                retry_after = _int_or_none(error.headers.get("Retry-After"))
                if error.code == 429 and retry_after is not None and time.monotonic() + retry_after < deadline:
                    time.sleep(retry_after)
                    continue
                details = answer.get("error") if isinstance(answer, dict) else None
                details = details if isinstance(details, dict) else {}
                raise PagePeekerError(
                    details.get("code", "invalid_response"),
                    details.get("message", f"{method} {url}: HTTP {error.code}."),
                    status=error.code,
                    fields=details.get("fields"),
                    retry_after=retry_after,
                ) from None


def _open(request: urllib.request.Request, timeout: float):
    description = f"{request.get_method()} {request.full_url}"
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError as error:
        if isinstance(error.reason, socket.timeout):
            raise PagePeekerError("timeout", f"{description}: no response within {timeout:g} seconds.") from None
        raise PagePeekerError("network_error", f"{description}: {error.reason}") from None
    except socket.timeout:
        raise PagePeekerError("timeout", f"{description}: no response within {timeout:g} seconds.") from None
    except OSError as error:
        raise PagePeekerError("network_error", f"{description}: {error}") from None


def _parse(method: str, url: str, status: int, raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        raise PagePeekerError("invalid_response", f"{method} {url}: HTTP {status}, not JSON.", status=status) from None


def _shot_path(shot_id: str, inline: bool | None) -> str:
    return f"/shot/{urllib.parse.quote(shot_id, safe='')}" + ("?inline=true" if inline else "")


def _encode(value: str) -> str:
    # Same as JavaScript's encodeURIComponent.
    return urllib.parse.quote(value, safe="-_.!~*'()")


def _to_query(options: dict[str, Any]) -> str:
    parts = []
    for name, value in options.items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        parts.append(f"{_encode(name)}={_encode(str(value))}")
    return "&".join(parts)


def _seconds_until(deadline: float) -> int:
    return max(0, min(MAX_WAIT, int(deadline - time.monotonic())))


def _int_or_none(value: str | None) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
        return None
