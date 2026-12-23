import asyncio
import json
from typing import Any

import httpx

from ._json import error_envelope

_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_MAX_RETRIES = 3
_MAX_BACKOFF_SECONDS = 20.0

# One shared connection pool for the process lifetime. No credentials are
# ever stored on it — api_key is passed per-request via headers, so this is
# safe to share across tenants/requests (see server.py's contextvar-based
# credential isolation, which is what actually keeps tenants apart).
_http_client: httpx.AsyncClient | None = None


def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True)
    return _http_client


# status_code -> (error code, retryable). status_code 0 means a network/
# connection-level failure (no response at all).
_STATUS_TO_CODE: dict[int, tuple[str, bool]] = {
    0: ("upstream_error", True),
    400: ("invalid_argument", False),
    401: ("unauthorized", False),
    403: ("unauthorized", False),
    404: ("not_found", False),
    422: ("invalid_argument", False),
    429: ("rate_limited", True),
}


def _classify(status_code: int) -> tuple[str, bool]:
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    if status_code >= 500:
        return "upstream_error", True
    return "invalid_argument", False


class DynuError(Exception):
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        super().__init__(f"Dynu API error {status_code}: {message}")

    def to_envelope(self) -> str:
        code, retryable = _classify(self.status_code)
        return error_envelope(code, self.message, retryable)


class DynuWriteError(DynuError):
    """A change whose outcome the caller must be told exactly: 429 = not executed, anything unclear = may have executed.

    `_code` makes the generated-tool layer return to_envelope() as is."""

    def __init__(self, status_code: int, message: str, code: str, retryable: bool):
        super().__init__(status_code, message)
        self._code = code
        self.retryable = retryable
        self.refused = retryable

    def to_envelope(self) -> str:
        err = {"code": self._code, "message": self.message[:400], "retryable": self.retryable, "http_status": self.status_code}
        return json.dumps({"error": err}, ensure_ascii=False)


UNKNOWN = "The change may have already been made: check the current state before sending it again."


class SpecClient:
    """Adapter the spec-generated tools (tools/generated.py) call: ``request(method, path, params=, json_body=, headers=)``.

    Spec paths (``/dns/{id}``) are relative to the same base the DynuClient already holds. A write
    (any non-GET, and GET-typed state changes flagged ``side_effect``) is sent once and redirects are not followed.
    """

    def __init__(self, client: "DynuClient"):
        self._client = client

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        side_effect: bool = False,
    ) -> Any:
        return await self._client._request(
            method, path, params=params, json_body=json_body,
            extra_headers=headers, write_once=(method != "GET" or side_effect),
        )


class DynuClient:
    """Async httpx client wrapping the Dynu REST API v2.

    Reuses the module-level connection pool (see _get_http_client) across
    every call made through this instance, rather than opening a new
    connection per request.
    """

    def __init__(self, api_key: str, base_url: str):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {
            "API-Key": self._api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _clean_params(self, params: dict | None) -> dict:
        if not params:
            return {}
        return {k: v for k, v in params.items() if v is not None}

    async def get(self, path: str, params: dict | None = None) -> Any:
        return await self._request("GET", path, params=params)

    async def post(self, path: str, params: dict | None = None, json_body: Any = None) -> Any:
        return await self._request("POST", path, params=params, json_body=json_body)

    async def delete(self, path: str, params: dict | None = None) -> Any:
        return await self._request("DELETE", path, params=params)

    async def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        json_body: Any = None,
        *,
        extra_headers: dict[str, str] | None = None,
        only_429: bool = False,
        write_once: bool = False,
    ) -> Any:
        if write_once:
            return await self._write_once(method, path, params, json_body, extra_headers)
        client = _get_http_client()
        url = f"{self._base_url}{path}"
        headers = self._headers()
        for k, v in (extra_headers or {}).items():  # spec-declared headers only; never auth/content headers
            if k.lower() not in ("api-key", "authorization", "accept", "content-type", "content-length", "host"):
                headers[k] = v
        retryable = {429} if only_429 else _RETRYABLE_STATUS  # state-changing calls retry only the refused-before-processing 429
        params = self._clean_params(params)

        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                resp = await client.request(
                    method, url, headers=headers, params=params, json=json_body
                )
            except httpx.RequestError as e:
                last_exc = e
                if attempt < _MAX_RETRIES and not only_429:
                    await asyncio.sleep(min(2**attempt, _MAX_BACKOFF_SECONDS))
                    continue
                raise DynuError(0, f"{e or type(e).__name__} (url={url})") from e

            if resp.status_code in retryable and attempt < _MAX_RETRIES:
                delay = self._retry_delay(resp, attempt)
                await asyncio.sleep(delay)
                continue

            self._raise_for_status(resp)
            return self._parse_body(resp)

        # Unreachable in practice (loop always returns or raises above), but
        # keeps type checkers happy and guards against future edits.
        if last_exc:
            raise DynuError(0, f"{last_exc}") from last_exc
        raise DynuError(0, "request failed with no response")

    async def _write_once(self, method, path, params, json_body, extra_headers) -> Any:
        headers = self._headers()
        for k, v in (extra_headers or {}).items():
            if k.lower() not in ("api-key", "authorization", "accept", "content-type", "content-length", "host"):
                headers[k] = v
        url = f"{self._base_url}{path}"
        try:
            resp = await _get_http_client().request(
                method, url, headers=headers, params=self._clean_params(params), json=json_body, follow_redirects=False
            )
        except httpx.RequestError as e:
            raise DynuWriteError(0, f"No answer from Dynu ({type(e).__name__}). {UNKNOWN}", "upstream_error", False) from e
        st = resp.status_code
        if st == 429:
            raise DynuWriteError(429, "Not executed: Dynu is rate limiting this account. Wait a little and send it again.", "rate_limited", True)
        if 300 <= st < 400:
            raise DynuWriteError(st, f"Dynu answered with a redirect (HTTP {st}, not followed), so the result is unclear. {UNKNOWN}", "upstream_error", False)
        if st >= 500 or st in (408, 425):
            raise DynuWriteError(st, f"Dynu answered HTTP {st}. {UNKNOWN}", "upstream_error", False)
        self._raise_for_status(resp)
        if st != 204 and not resp.content.strip():
            raise DynuWriteError(st, f"Dynu answered HTTP {st} with no content, so the result is unclear. {UNKNOWN}", "upstream_error", False)
        body = self._parse_body(resp)
        if isinstance(body, dict) and set(body) == {"raw_response"}:
            raise DynuWriteError(st, f"Dynu answered HTTP {st} with something that is not JSON, so the result is unclear. {UNKNOWN}", "upstream_error", False)
        return body

    def _retry_delay(self, resp: httpx.Response, attempt: int) -> float:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return min(float(retry_after), _MAX_BACKOFF_SECONDS)
            except ValueError:
                pass
        return min(2**attempt, _MAX_BACKOFF_SECONDS)

    def _parse_body(self, resp: httpx.Response) -> Any:
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return {"raw_response": resp.text}

    def _raise_for_status(self, resp: httpx.Response) -> None:
        if resp.status_code >= 400:
            try:
                detail = resp.json()
                if isinstance(detail, dict):
                    msg = detail.get("exception") or detail.get("message") or str(detail)
                else:
                    msg = str(detail)
            except ValueError:
                msg = resp.text
            raise DynuError(resp.status_code, str(msg))
