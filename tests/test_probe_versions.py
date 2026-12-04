"""probe_versions: one HEAD per (key, version), classified, in a thread pool.

Every case runs against moto. Failures moto can't produce on its own (429, 5xx,
403, a worker raising) are injected with a botocore ``before-send`` hook, so the
real client still parses the response.
"""

from __future__ import annotations

import pytest
from botocore.awsrequest import AWSResponse

from mintd._s3 import S3AccessDenied, probe_versions


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """botocore and mintd sleep between retries; these tests count the tries."""
    import time

    monkeypatch.setattr(time, "sleep", lambda _s: None)


class _RawBody:
    def __init__(self, data: bytes = b"") -> None:
        self._data = data

    def stream(self, **_kw):
        yield self._data

    def read(self, *_a):
        return self._data


def _respond(client, status: int, *, key: str | None = None, times: int | None = None) -> list[int]:
    """Answer HEADs (of ``key``, or every key) with ``status``, ``times`` times."""
    seen: list[int] = []

    def hook(request, **_kw):
        if key is not None and not request.url.split("?")[0].endswith("/" + key):
            return None
        if times is not None and len(seen) >= times:
            return None
        seen.append(status)
        return AWSResponse(request.url, status, {}, _RawBody())

    client.meta.events.register_first("before-send.s3.HeadObject", hook)
    return seen


def test_found_returns_version_etag_and_size(s3_versioned) -> None:
    s3, bucket = s3_versioned
    vid = s3.put_object(Bucket=bucket, Key="p/a.csv", Body=b"hello")["VersionId"]
    got = probe_versions(s3, bucket, [("p/a.csv", vid), ("p/a.csv", None)])
    assert got[("p/a.csv", vid)].kind == "found"
    assert got[("p/a.csv", vid)].version_id == vid
    assert got[("p/a.csv", vid)].etag == "5d41402abc4b2a76b9719d911017c592"  # md5("hello"), no quotes
    assert got[("p/a.csv", vid)].size == 5
    assert got[("p/a.csv", None)].version_id == vid  # the current object


def test_missing_key_missing_version_and_delete_marker(s3_versioned) -> None:
    s3, bucket = s3_versioned
    vid = s3.put_object(Bucket=bucket, Key="p/a.csv", Body=b"x")["VersionId"]
    marker = s3.delete_object(Bucket=bucket, Key="p/a.csv")["VersionId"]
    got = probe_versions(s3, bucket, [
        ("p/nope.csv", None), ("p/nope.csv", vid), ("p/a.csv", "not-a-version"), ("p/a.csv", marker),
    ])
    assert {v.kind for v in got.values()} == {"missing"}
    # The pinned version under the marker still resolves.
    assert probe_versions(s3, bucket, [("p/a.csv", vid)])[("p/a.csv", vid)].kind == "found"


def test_suspended_versioning_is_unpinned(s3_versioned) -> None:
    s3, bucket = s3_versioned
    s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Suspended"})
    s3.put_object(Bucket=bucket, Key="p/s.csv", Body=b"x")
    assert probe_versions(s3, bucket, [("p/s.csv", None)])[("p/s.csv", None)].kind == "unpinned"


def test_the_literal_null_version_real_s3_reports_is_unpinned(s3_versioned) -> None:
    """Real S3 and Wasabi answer a suspended bucket's object with
    `x-amz-version-id: null`; moto leaves the header out."""
    s3, bucket = s3_versioned
    s3.meta.events.register_first("before-send.s3.HeadObject", lambda request, **_: AWSResponse(
        request.url, 200, {"x-amz-version-id": "null", "ETag": '"e"', "Content-Length": "1"}, _RawBody()))
    assert probe_versions(s3, bucket, [("p/s.csv", None)])[("p/s.csv", None)].kind == "unpinned"


def test_429_outlasting_botocores_retries_is_retried_by_mintd(s3_versioned) -> None:
    s3, bucket = s3_versioned
    vid = s3.put_object(Bucket=bucket, Key="p/a.csv", Body=b"x")["VersionId"]
    # botocore retries a 429 itself, up to its own attempt limit. Throttle for
    # all of those, so only mintd's retry can reach the success that follows.
    botocore_attempts = (s3.meta.config.retries or {}).get("total_max_attempts", 5)
    seen = _respond(s3, 429, times=botocore_attempts)
    assert probe_versions(s3, bucket, [("p/a.csv", vid)])[("p/a.csv", vid)].kind == "found"
    assert len(seen) == botocore_attempts


def test_5xx_after_retries_is_inconclusive(s3_versioned) -> None:
    s3, bucket = s3_versioned
    vid = s3.put_object(Bucket=bucket, Key="p/a.csv", Body=b"x")["VersionId"]
    seen = _respond(s3, 503)
    verdict = probe_versions(s3, bucket, [("p/a.csv", vid)])[("p/a.csv", vid)]
    assert verdict.kind == "inconclusive"
    # botocore retries a 5xx itself under each of mintd's three attempts.
    assert len(seen) >= 3


def test_403_raises_for_the_whole_probe(s3_versioned) -> None:
    s3, bucket = s3_versioned
    vid = s3.put_object(Bucket=bucket, Key="p/a.csv", Body=b"x")["VersionId"]
    s3.put_object(Bucket=bucket, Key="p/b.csv", Body=b"y")
    _respond(s3, 403, key="p/a.csv")
    with pytest.raises(S3AccessDenied):
        probe_versions(s3, bucket, [("p/a.csv", vid), ("p/b.csv", None)])


def test_a_worker_that_raises_is_inconclusive_and_keeps_every_other_outcome(s3_versioned) -> None:
    s3, bucket = s3_versioned
    keys = [f"p/{i}.csv" for i in range(6)]
    vids = {k: s3.put_object(Bucket=bucket, Key=k, Body=k.encode())["VersionId"] for k in keys}

    def boom(request, **_kw):
        if request.url.split("?")[0].endswith("/p/3.csv"):
            raise RuntimeError("botocore blew up")

    s3.meta.events.register_first("before-send.s3.HeadObject", boom)
    got = probe_versions(s3, bucket, [(k, vids[k]) for k in keys], jobs=3)
    assert got[("p/3.csv", vids["p/3.csv"])].kind == "inconclusive"
    assert "RuntimeError" in (got[("p/3.csv", vids["p/3.csv"])].reason or "")
    assert {k for (k, _), v in got.items() if v.kind == "found"} == set(keys) - {"p/3.csv"}


@pytest.mark.parametrize("status", [409, 412, 501])
def test_an_unmapped_error_is_inconclusive_never_found(s3_versioned, status: int) -> None:
    s3, bucket = s3_versioned
    vid = s3.put_object(Bucket=bucket, Key="p/a.csv", Body=b"x")["VersionId"]
    _respond(s3, status)
    assert probe_versions(s3, bucket, [("p/a.csv", vid)])[("p/a.csv", vid)].kind == "inconclusive"


def test_per_pin_a_403_is_that_pins_verdict_and_the_rest_are_answered(s3_versioned) -> None:
    """`mintd check`'s mode: a 403 is that pin's own `refused`, and every
    other pin still gets its answer; the default mode raises (above), as
    push needs.

    Mutation: per-pin mode raising on a 403 -> red."""
    s3, bucket = s3_versioned
    vid = s3.put_object(Bucket=bucket, Key="p/a.csv", Body=b"x")["VersionId"]
    s3.put_object(Bucket=bucket, Key="p/b.csv", Body=b"y")
    _respond(s3, 403, key="p/a.csv")
    got = probe_versions(s3, bucket, [("p/a.csv", vid), ("p/b.csv", None)], per_pin=True)
    assert (got[("p/a.csv", vid)].kind, got[("p/b.csv", None)].kind) == ("refused", "found")


class _Down:
    """A client whose every HEAD waits a moment, then can't connect."""

    def __init__(self, error: Exception) -> None:
        import threading

        self.keys: list[str] = []
        self._error, self._lock = error, threading.Lock()

    def head_object(self, **kw):
        import threading

        with self._lock:
            self.keys.append(kw["Key"])
        threading.Event().wait(0.05)
        raise self._error


def test_per_pin_no_answer_is_unanswered_asked_once_and_stops_after_a_round() -> None:
    """A connection error is that pin's `unanswered`, not retried; the first
    round of requests goes out alone, and when none of it had an answer the
    rest aren't sent, so no network costs one connect timeout.

    Mutations: retry a connection error -> a key asked three times, red;
    no early stop -> all 48 asked, red; the rest queued behind the first
    round -> workers start them as the first round fails, red."""
    from botocore.exceptions import EndpointConnectionError

    down = _Down(EndpointConnectionError(endpoint_url="https://s3.example"))
    requests = [(f"p/{i}.csv", "v") for i in range(48)]
    got = probe_versions(down, "b", requests, jobs=16, per_pin=True)
    assert {v.kind for v in got.values()} == {"unanswered"} and len(got) == 48
    assert len(down.keys) == len(set(down.keys)), "a key asked twice"
    assert sorted(down.keys) == sorted(k for k, _ in requests[:16]), "more than the first round sent"


def test_per_pin_missing_credentials_still_raise() -> None:
    """No credentials can't be one pin's verdict: the whole call raises.

    Mutation: per-pin mode taking it as a verdict -> red."""
    from botocore.exceptions import NoCredentialsError

    with pytest.raises(S3AccessDenied):
        probe_versions(_Down(NoCredentialsError()), "b", [("p/a.csv", "v")], per_pin=True)
