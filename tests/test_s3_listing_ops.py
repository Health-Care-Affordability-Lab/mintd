import pytest
from moto import mock_aws
import boto3
from mintd._s3_listing_ops import NoS3Listing, list_product_objects
from tests._http_fixtures import PAGE, answering  # noqa: F401

@pytest.fixture
def s3():
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="test-bucket")
        yield s3

def test_list_objects_non_recursive_returns_top_level_only(s3):
    s3.put_object(Bucket="test-bucket", Key="prefix/a.csv", Body="data")
    s3.put_object(Bucket="test-bucket", Key="prefix/sub/b.csv", Body="data")
    
    result = list_product_objects(
        bucket="test-bucket",
        prefix="prefix/",
        endpoint="https://s3.us-east-1.amazonaws.com",
        sub_path=None,
        recursive=False,
        include_versions=False,
        aws_profile_name=None,
        s3_client_factory=lambda cfg, prof: s3
    )
    
    keys = [o.key for o in result.objects]
    assert "a.csv" in keys
    assert "sub/" in keys
    assert "sub/b.csv" not in keys

def test_list_objects_recursive_includes_subdirs(s3):
    s3.put_object(Bucket="test-bucket", Key="prefix/a.csv", Body="data")
    s3.put_object(Bucket="test-bucket", Key="prefix/sub/b.csv", Body="data")
    
    result = list_product_objects(
        bucket="test-bucket",
        prefix="prefix/",
        endpoint="https://s3.us-east-1.amazonaws.com",
        sub_path=None,
        recursive=True,
        include_versions=False,
        aws_profile_name=None,
        s3_client_factory=lambda cfg, prof: s3
    )
    
    keys = [o.key for o in result.objects]
    assert "a.csv" in keys
    assert "sub/b.csv" in keys

def test_invalid_sub_path_rejected(s3):
    with pytest.raises(ValueError, match="invalid sub_path"):
        list_product_objects(
            bucket="test-bucket",
            prefix="prefix/",
            endpoint="https://s3.us-east-1.amazonaws.com",
            sub_path="..",
            recursive=True,
            include_versions=False,
            aws_profile_name=None,
            s3_client_factory=lambda cfg, prof: s3
        )


@pytest.mark.parametrize("sub_path", ["c:dir/", "q:notes.txt", "a..b", "a\x00b"],
                         ids=["drive", "drive-file", "dots-inside-a-name", "nul"])
def test_a_drive_dots_or_a_nul_is_no_sub_path(sub_path):
    """A first name Windows reads as a drive is outside, as for any recorded path;
    `..` is refused anywhere, even inside a name, as before; a NUL is refused.

    Mutations: drop the drive rule -> `c:dir/` passes, red; test `..` only as a
    segment -> `a..b` passes, red."""
    from mintd._s3_listing_ops import _normalise_sub_path

    with pytest.raises(ValueError, match="invalid sub_path"):
        _normalise_sub_path(sub_path)


def test_a_missing_bucket_is_bucket_not_found(s3):
    """S3's refusal keeps its meaning after the listing's errors moved into
    `_listing_error`: moto answers NoSuchBucket. Mutation: read it as any
    other refusal -> BucketAccessError, red."""
    from mintd._s3_listing_ops import BucketNotFound

    with pytest.raises(BucketNotFound, match="bucket 'no-such-bucket' not found"):
        list_product_objects(
            bucket="no-such-bucket", prefix="prefix/", endpoint="https://s3.us-east-1.amazonaws.com",
            sub_path=None, recursive=True, include_versions=False, aws_profile_name=None,
            s3_client_factory=lambda cfg, prof: s3,
        )


_ENDPOINT = "http://127.0.0.1:9"


def _listing_that_raises(error: Exception):
    """``list_product_objects`` through a real boto3 client whose request
    raises ``error`` from botocore's before-send hook, where botocore's own
    network errors come from a real socket."""
    from botocore.config import Config

    def factory(cfg, prof):
        client = boto3.client("s3", endpoint_url=_ENDPOINT, region_name="us-east-1", aws_access_key_id="test",
                              aws_secret_access_key="test", config=Config(retries={"total_max_attempts": 1}))

        def fail(**_):
            raise error

        client.meta.events.register("before-send.s3.ListObjectsV2", fail)
        return client

    return list_product_objects(
        bucket="test-bucket", prefix="prefix/", endpoint=_ENDPOINT, sub_path=None, recursive=True,
        include_versions=False, aws_profile_name=None, s3_client_factory=factory,
    )


@pytest.mark.parametrize("failure", [
    "EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError",
    "SSLError", "ConnectionClosedError", "ProxyConnectionError",
])
def test_an_endpoint_that_does_not_answer_is_one_error_naming_it(failure):
    """Each way botocore says the endpoint didn't answer: a refused
    connection, a connect timeout (a laptop off the VPN), a read timeout, a
    TLS failure, a closed connection, a proxy that is down. All but the first
    ended `data ls` in a traceback.
    Mutations: catch botocore's ConnectionError or HTTPClientError alone ->
    the other's rows red."""
    from botocore import exceptions
    from mintd._s3_listing_ops import EndpointUnreachable

    error = getattr(exceptions, failure)(endpoint_url=_ENDPOINT, proxy_url="http://127.0.0.1:8", error="x")
    with pytest.raises(EndpointUnreachable) as raised:
        _listing_that_raises(error)
    assert str(raised.value) == (
        f"the S3 endpoint {_ENDPOINT} did not answer when listing bucket 'test-bucket' ({failure})")


def test_a_botocore_error_that_is_no_network_failure_leaves_the_listing_as_itself():
    """botocore's other errors share the network ones' base, BotoCoreError,
    and say nothing about the endpoint: here no credentials. It leaves the
    listing as itself, never as an endpoint that did not answer. Mutation:
    catch BotoCoreError in place of the two network bases -> red."""
    from botocore.exceptions import NoCredentialsError

    with pytest.raises(NoCredentialsError):
        _listing_that_raises(NoCredentialsError())


# --- an endpoint that answers, but not as S3 does: a local HTTP server -----------------------------------------------

def _list_at(endpoint: str, *, include_versions: bool = False):
    """``list_product_objects`` through a real boto3 client at ``endpoint``, one attempt per request."""
    from botocore.config import Config

    def factory(cfg, prof):
        return boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1", aws_access_key_id="test",
                            aws_secret_access_key="test", config=Config(retries={"total_max_attempts": 1}))

    return list_product_objects(
        bucket="test-bucket", prefix="prefix/", endpoint=endpoint, sub_path=None, recursive=True,
        include_versions=include_versions, aws_profile_name=None, s3_client_factory=factory,
    )


@pytest.mark.parametrize("include_versions", [False, True], ids=["latest", "versions"])
def test_a_page_that_isnt_an_s3_listing_is_refused_naming_the_endpoint(answering, include_versions):  # noqa: F811
    """A 200 with a web page: botocore reads it as an empty listing, and `data ls` said "(no objects)", exit 0.
    Mutation: drop the check in `_pages` -> an empty listing, red."""
    endpoint = answering(PAGE)
    with pytest.raises(NoS3Listing) as raised:
        _list_at(endpoint, include_versions=include_versions)
    assert str(raised.value) == (f"the S3 endpoint {endpoint} answered the listing of bucket 'test-bucket' with "
                                 "something that isn't an S3 listing (text/html)")
    assert raised.value.hint == "sign in to the network if it asks, or check the endpoint"


_INTERNAL = b"<?xml version='1.0'?><Error><Code>InternalError</Code><Message>We hit a fault.</Message></Error>"


@pytest.mark.parametrize("reply, said", [
    ((503, {"Content-Type": "text/html"}, b"<html>Service Unavailable</html>"), "HTTP 503"),
    ((500, {"Content-Type": "application/xml"}, _INTERNAL), "HTTP 500 InternalError"),
], ids=["page", "s3-error"])
def test_a_server_error_says_storage_answered_with_one_not_credentials(answering, reply, said):  # noqa: F811
    """It was "check AWS credentials". Mutations: drop the 5xx branch -> that hint, red; leave out S3's code ->
    the second row, red."""
    endpoint = answering(reply)
    with pytest.raises(NoS3Listing) as raised:
        _list_at(endpoint)
    assert str(raised.value) == (
        f"the S3 endpoint {endpoint} answered the listing of bucket 'test-bucket' with an error ({said})")
    assert raised.value.hint == "the fault is on storage's side: try again later, or ask who runs it"


@pytest.mark.parametrize("headers, where", [
    ({"Location": "http://portal.example.net/login"}, "http://portal.example.net/login"),
    ({}, "an address it didn't give"),
], ids=["location", "none"])
def test_a_redirect_away_from_s3_names_where_it_pointed(answering, headers, where):  # noqa: F811
    """It redirects every request, the HEAD botocore sends for the bucket's region too, and botocore asked again
    until Python's RecursionError. Mutation: don't register the handler -> RecursionError, red."""
    endpoint = answering((301, headers, b""))
    with pytest.raises(NoS3Listing) as raised:
        _list_at(endpoint)
    assert str(raised.value) == f"the S3 endpoint {endpoint} redirected the listing of bucket 'test-bucket' to {where}"
    assert raised.value.hint == "sign in to the network if it asks, or check the endpoint"


_REGION_REDIRECT = b"<?xml version='1.0'?><Error><Code>PermanentRedirect</Code><Message>Use the bucket's region.</Message></Error>"
_LISTING = (b"<?xml version='1.0'?><ListBucketResult xmlns='http://s3.amazonaws.com/doc/2006-03-01/'>"
            b"<Name>test-bucket</Name><Prefix>prefix/</Prefix><KeyCount>1</KeyCount><MaxKeys>1000</MaxKeys>"
            b"<IsTruncated>false</IsTruncated><Contents><Key>prefix/a.csv</Key>"
            b"<LastModified>2026-01-01T00:00:00.000Z</LastModified><Size>3</Size></Contents></ListBucketResult>")


def test_s3s_own_region_redirect_is_still_followed(answering):  # noqa: F811
    """S3 answers a request signed for the wrong region with a 301 naming the bucket's region, and botocore sends
    it again there. Mutation: refuse every 3xx on any request -> refused, red."""
    xml = {"Content-Type": "application/xml"}
    endpoint = answering((301, {**xml, "x-amz-bucket-region": "eu-west-1"}, _REGION_REDIRECT), (200, xml, _LISTING))
    assert [(o.key, o.size) for o in _list_at(endpoint).objects] == [("a.csv", 3)]
