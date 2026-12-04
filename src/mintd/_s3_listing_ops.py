"""Read-only S3 listing for `mintd data ls`.

Its client comes from `mintd._s3`.
Md5-keyed support is deferred for v1.
"""
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, List, Optional
from ._s3 import NETWORK_ERRORS, ClientError, create_client as _create_s3_client
from ._paths import inside
from .errors import MintdError

@dataclass(frozen=True)
class S3Object:
    key: str
    size: int
    last_modified: Optional[datetime]
    version_count: int
    is_dir: bool = False

@dataclass(frozen=True)
class S3ListingResult:
    bucket: str
    prefix: str
    endpoint: str
    objects: List[S3Object]
    truncated_to_prefix: Optional[str]

class S3ListingError(MintdError):
    pass

class BucketNotFound(S3ListingError):
    pass

class BucketAccessError(S3ListingError):
    hint = "check AWS credentials (aws configure list / aws_profile_name)"

class EndpointUnreachable(S3ListingError):
    pass

class NoS3Listing(S3ListingError):
    """The endpoint answered, but not with a listing: a page that isn't S3's,
    a redirect away from S3, or a server error. Its hint says where to look."""

_NOT_S3 = "sign in to the network if it asks, or check the endpoint"

#: How S3's own XML opens, with or without its declaration.
_S3_XML = (b"<?xml", b"<Error", b"<ListBucketResult", b"<ListVersionsResult")

def _not_a_listing(headers: Any, *, bucket: str, endpoint: str) -> NoS3Listing:
    kind = (headers.get("content-type") or "").strip() or "no content type"
    return NoS3Listing(f"the S3 endpoint {endpoint} answered the listing of bucket {bucket!r} with something "
                       f"that isn't an S3 listing ({kind})", hint=_NOT_S3)

def _redirected(headers: Any, *, bucket: str, endpoint: str) -> NoS3Listing:
    where = headers.get("location") or "an address it didn't give"
    return NoS3Listing(f"the S3 endpoint {endpoint} redirected the listing of bucket {bucket!r} to {where}",
                       hint=_NOT_S3)

def _normalise_sub_path(sub_path: Optional[str]) -> str:
    if sub_path is None:
        return ""
    # Any `..`, even inside a name, as before; a leading `/`, a `\` or a drive: a recorded path that isn't inside.
    if ".." in sub_path or inside(Path("."), sub_path, read="recorded", root_ok=True) is None:
        raise ValueError(f"invalid sub_path: {sub_path!r}")
    return sub_path.strip("/") + "/" if sub_path.strip("/") else ""

#: What a listing fails with that its callers handle: S3's refusal, or no answer.
_LISTING_FAILURES: tuple[type[Exception], ...] = (ClientError, *NETWORK_ERRORS)

def _listing_error(e: Exception, *, bucket: str, endpoint: str) -> S3ListingError:
    """The listing's failure as the error its callers handle: no answer from
    the endpoint (``_s3.NETWORK_ERRORS``; its class says which), or S3's
    refusal by its code."""
    if not isinstance(e, ClientError):
        return EndpointUnreachable(
            f"the S3 endpoint {endpoint} did not answer when listing bucket {bucket!r} ({type(e).__name__})")
    code = e.response.get("Error", {}).get("Code")  # a 300 has no error, an <Error> may have no code
    status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
    if 300 <= status < 400:  # one botocore didn't follow, as it follows S3's region redirect
        return _redirected(e.response["ResponseMetadata"].get("HTTPHeaders", {}), bucket=bucket, endpoint=endpoint)
    if status >= 500:
        said = f"HTTP {status}" + ("" if not code or code == str(status) else f" {code}")
        return NoS3Listing(f"the S3 endpoint {endpoint} answered the listing of bucket {bucket!r} with an error ({said})",
                           hint="the fault is on storage's side: try again later, or ask who runs it")
    if code in ("NoSuchBucket", "404"):
        return BucketNotFound(f"bucket {bucket!r} not found")
    if code in ("AccessDenied", "403"):
        return BucketAccessError(f"access denied for bucket {bucket!r}")
    return BucketAccessError(str(e))

def _pages(paginator: Any, kwargs: dict[str, Any], *, bucket: str, endpoint: str) -> Iterator[dict[str, Any]]:
    """The listing's pages, each one S3's: every S3 listing names its bucket
    (``Name``). botocore reads any other 200 (a captive portal's sign-in page,
    a wrong host's) as an empty listing."""
    for page in paginator.paginate(**kwargs):
        if "Name" not in page:
            raise _not_a_listing(page.get("ResponseMetadata", {}).get("HTTPHeaders", {}), bucket=bucket,
                                 endpoint=endpoint)
        yield page

def _refuse_a_page(*, bucket: str, endpoint: str) -> Callable[..., None]:
    """A ``needs-retry`` handler for the listing calls. botocore turns a 200
    it can't read as XML into a 500 and retries it, for S3's cut-off replies,
    so a sign-in page in HTML read as storage's fault. The raw reply keeps its
    200: one that doesn't open as S3's XML is a page, and a real 5xx is left."""
    def refuse(response: Any = None, **_: Any) -> None:
        http = response[0] if response else None
        if (http is not None and getattr(http.raw, "status", None) == 200 and http.status_code != 200
                and not http.content.lstrip().startswith(_S3_XML)):
            raise _not_a_listing(http.headers, bucket=bucket, endpoint=endpoint)
    return refuse

def _refuse_a_chased_redirect(*, bucket: str, endpoint: str) -> Callable[..., None]:
    """A ``needs-retry`` handler for HeadBucket. botocore follows S3's region
    redirect by asking HeadBucket for the bucket's region. A redirect away
    from S3 answers that HEAD with another redirect and no region, and botocore
    asks again until Python's RecursionError. Every redirect botocore can
    finish is left to it."""
    def refuse(response: Any = None, **_: Any) -> None:
        http = response[0] if response else None
        if http is not None and 300 <= http.status_code < 400 and "x-amz-bucket-region" not in http.headers:
            raise _redirected(http.headers, bucket=bucket, endpoint=endpoint)
    return refuse

def _refusing(s3: Any, *, bucket: str, endpoint: str) -> Callable[[], None]:
    """Puts the listing's handlers on ``s3`` and returns what takes them off: the
    client may be the caller's, lent again."""
    page = _refuse_a_page(bucket=bucket, endpoint=endpoint)
    handlers = [("needs-retry.s3.HeadBucket", _refuse_a_chased_redirect(bucket=bucket, endpoint=endpoint)),
                ("needs-retry.s3.ListObjectsV2", page), ("needs-retry.s3.ListObjectVersions", page)]
    for event, handler in handlers:
        s3.meta.events.register_first(event, handler)

    def off() -> None:
        for event, handler in handlers:
            s3.meta.events.unregister(event, handler)
    return off

def list_product_objects(
    *,
    bucket: str,
    prefix: str,
    endpoint: str,
    sub_path: Optional[str],
    recursive: bool,
    include_versions: bool,
    aws_profile_name: Optional[str],
    s3_client_factory: Callable[[dict[str, str], Optional[str]], Any] = _create_s3_client,
) -> S3ListingResult:
    normalised_sub_path = _normalise_sub_path(sub_path)
    parts = [p.strip("/") for p in [prefix, normalised_sub_path] if p and p.strip("/")]
    effective_prefix = "/".join(parts) + "/" if parts else ""

    remote_cfg = {"endpoint": endpoint}
    s3 = s3_client_factory(remote_cfg, aws_profile_name)
    off = _refusing(s3, bucket=bucket, endpoint=endpoint)

    listing: List[S3Object] = []
    kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": effective_prefix}
    if not recursive:
        kwargs["Delimiter"] = "/"

    try:
        if include_versions:
            # Plan reviewer P1: harvest both Versions[] and DeleteMarkers[],
            # track which key has IsLatest. Skip keys whose latest entry is
            # a DeleteMarker (logically deleted). version_count counts live
            # versions only.
            paginator = s3.get_paginator("list_object_versions")
            latest_by_key: dict[str, dict[str, Any]] = {}
            latest_is_delete: dict[str, bool] = {}
            version_count_by_key: dict[str, int] = {}
            directories: set[str] = set()
            for page in _pages(paginator, kwargs, bucket=bucket, endpoint=endpoint):
                for p in page.get("CommonPrefixes", []):
                    directories.add(p["Prefix"][len(effective_prefix):])
                for v in page.get("Versions", []):
                    key = v["Key"]
                    version_count_by_key[key] = version_count_by_key.get(key, 0) + 1
                    if v.get("IsLatest"):
                        latest_by_key[key] = v
                        latest_is_delete[key] = False
                for d in page.get("DeleteMarkers", []):
                    key = d["Key"]
                    if d.get("IsLatest"):
                        latest_by_key[key] = d
                        latest_is_delete[key] = True
            for d in sorted(directories):
                listing.append(S3Object(
                    key=d, size=0, last_modified=None, version_count=0, is_dir=True,
                ))
            for key in sorted(latest_by_key):
                if latest_is_delete.get(key):
                    continue
                latest = latest_by_key[key]
                rel = key[len(effective_prefix):]
                listing.append(S3Object(
                    key=rel,
                    size=latest.get("Size", 0),
                    last_modified=latest.get("LastModified"),
                    version_count=version_count_by_key.get(key, 1),
                    is_dir=False,
                ))
        else:
            paginator = s3.get_paginator("list_objects_v2")
            for page in _pages(paginator, kwargs, bucket=bucket, endpoint=endpoint):
                for p in page.get("CommonPrefixes", []):
                    rel_key = p["Prefix"][len(effective_prefix):]
                    listing.append(S3Object(
                        key=rel_key, size=0, last_modified=None,
                        version_count=0, is_dir=True,
                    ))
                for o in page.get("Contents", []):
                    rel_key = o["Key"][len(effective_prefix):]
                    if not rel_key:
                        # Skip placeholder "folder" key equal to the prefix.
                        continue
                    listing.append(S3Object(
                        key=rel_key, size=o["Size"],
                        last_modified=o["LastModified"],
                        version_count=1, is_dir=False,
                    ))
    except _LISTING_FAILURES as e:
        raise _listing_error(e, bucket=bucket, endpoint=endpoint) from e
    finally:
        off()

    # Lexicographic sort: directories first then files (existing UX).
    listing.sort(key=lambda o: (not o.is_dir, o.key))
    return S3ListingResult(
        bucket=bucket, prefix=effective_prefix, endpoint=endpoint,
        objects=listing, truncated_to_prefix=sub_path,
    )
