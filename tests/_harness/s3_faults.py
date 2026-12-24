"""Real S3 faults for an in-process moto client: the 5xx botocore mislabels (``serve_5xx``), and one fault
on every request from here on (``serve_fault``).

botocore 1.43.0 wraps a GetObject error body in ``StreamingChecksumBody`` when the
response carries an ``x-amz-checksum-*`` header, then calls ``.strip()`` on it, so
the real client raises ``AttributeError`` instead of a ``ClientError``. Serving
that response from a ``before-send`` hook runs botocore's own code, which a fake
client could not.
"""

from __future__ import annotations

import base64
import zlib

from botocore.awsrequest import AWSResponse


class _RawBody:
    """A response body botocore can read whole (an error) or in parts (a download)."""

    def __init__(self, body: bytes) -> None:
        self._left = body

    def stream(self, *a, **k):
        yield self.read()

    def read(self, amt: int | None = None, **k) -> bytes:
        part, self._left = (self._left, b"") if amt is None else (self._left[:amt], self._left[amt:])
        return part

    def release_conn(self) -> None:
        pass

    close = release_conn


def serve_5xx(client, times: int, status: int = 503) -> list[int]:
    """Answer the first ``times`` GetObject calls with a 5xx that carries an
    ``x-amz-checksum-*`` header, as real S3 sent; later GETs fall through to
    moto. Returns a list that grows by one per GET sent."""
    sent: list[int] = []
    body = b"<Error><Code>SlowDown</Code></Error>"
    crc = base64.b64encode(zlib.crc32(body).to_bytes(4, "big")).decode()

    def hook(request, **_kw):
        sent.append(1)
        if len(sent) <= times:
            return AWSResponse(request.url, status, {"x-amz-checksum-crc32": crc}, _RawBody(body))
        return None

    client.meta.events.register_first("before-send.s3.GetObject", hook)
    return sent


def _error(request, status: int, code: str, message: str) -> AWSResponse:
    """S3's error reply: the XML body, which a HEAD never carries."""
    body = b"" if request.method == "HEAD" else (
        f'<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>{code}</Code><Message>{message}</Message></Error>'
    ).encode()
    return AWSResponse(request.url, status, {}, _RawBody(body))


#: What `serve_fault` serves: the first five on every request, the last two on an object's download only.
S3_FAULTS = ("refused", "connect-timeout", "read-timeout", "403", "5xx", "truncated", "wrong-bytes")


def serve_fault(client, fault: str, *, size: int = 0, downloads_only: bool = False) -> list[str]:
    """From here on ``client`` meets ``fault`` on every request, for good, served from a ``before-send`` hook so
    botocore's own code turns it into the error mintd sees. ``refused``, ``connect-timeout`` and ``read-timeout``
    raise what botocore's HTTP layer raises; ``403`` and ``5xx`` are S3's replies. ``truncated`` answers each
    GetObject with half of the ``size`` bytes its Content-Length promises, and ``wrong-bytes`` with ``size``
    bytes that aren't the object's; every other request then reaches moto, as it does for any fault with
    ``downloads_only``. Returns a list that grows by the operation of each request the fault met."""
    from botocore.exceptions import ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError

    met: list[str] = []

    def hook(request, event_name: str, **_kw):
        met.append(event_name.rsplit(".", 1)[-1])
        if fault == "refused":
            raise EndpointConnectionError(endpoint_url=request.url)
        if fault == "connect-timeout":
            raise ConnectTimeoutError(endpoint_url=request.url)
        if fault == "read-timeout":
            raise ReadTimeoutError(endpoint_url=request.url)
        if fault == "403":
            return _error(request, 403, "AccessDenied", "Access Denied")
        if fault == "5xx":
            return _error(request, 503, "SlowDown", "Please reduce your request rate.")
        body = b"\0" * (size // 2 if fault == "truncated" else size)
        return AWSResponse(request.url, 200, {"Content-Length": str(size)}, _RawBody(body))

    if fault not in S3_FAULTS:
        raise ValueError(f"no such fault: {fault}")
    client.meta.events.register_first(
        "before-send.s3.GetObject" if downloads_only or fault in ("truncated", "wrong-bytes") else "before-send.s3",
        hook)
    return met
