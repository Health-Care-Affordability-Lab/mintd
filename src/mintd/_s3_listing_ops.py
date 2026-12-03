"""Read-only S3 listing for `mintd data ls`.

Its client comes from `mintd._s3`.
Md5-keyed support is deferred for v1.
"""
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, List, Optional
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
    code = e.response["Error"]["Code"]
    if code in ("NoSuchBucket", "404"):
        return BucketNotFound(f"bucket {bucket!r} not found")
    if code in ("AccessDenied", "403"):
        return BucketAccessError(f"access denied for bucket {bucket!r}")
    return BucketAccessError(str(e))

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
            for page in paginator.paginate(**kwargs):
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
            for page in paginator.paginate(**kwargs):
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

    # Lexicographic sort: directories first then files (existing UX).
    listing.sort(key=lambda o: (not o.is_dir, o.key))
    return S3ListingResult(
        bucket=bucket, prefix=effective_prefix, endpoint=endpoint,
        objects=listing, truncated_to_prefix=sub_path,
    )
