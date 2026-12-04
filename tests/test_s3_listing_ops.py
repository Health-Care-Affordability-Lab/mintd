import pytest
from moto import mock_aws
import boto3
from botocore.exceptions import ClientError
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

def _client(endpoint: str):
    """A real boto3 client at ``endpoint``, one attempt per request."""
    from botocore.config import Config

    return boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1", aws_access_key_id="test",
                        aws_secret_access_key="test", config=Config(retries={"total_max_attempts": 1}))


def _list_at(endpoint: str, *, include_versions: bool = False, client=None):
    """``list_product_objects`` at ``endpoint``, through ``client`` if one is lent, else a new ``_client``."""
    return list_product_objects(
        bucket="test-bucket", prefix="prefix/", endpoint=endpoint, sub_path=None, recursive=True,
        include_versions=include_versions, aws_profile_name=None,
        s3_client_factory=lambda cfg, prof: client or _client(endpoint),
    )


#: A real sign-in page: HTML5, which isn't XML.
_HTML5 = (200, {"Content-Type": "text/html; charset=utf-8"},
          b"<!DOCTYPE html><html><head><meta charset='utf-8'></head><body>Sign in<br><input name='user'></body></html>")


@pytest.mark.parametrize("include_versions", [False, True], ids=["latest", "versions"])
@pytest.mark.parametrize("reply, kind", [
    (PAGE, "text/html"),
    (_HTML5, "text/html; charset=utf-8"),
    ((200, {"Content-Type": "application/json"}, b'{"signed_in": false}'), "application/json"),
    ((200, {"Content-Type": "text/plain"}, b"Sign in to the network"), "text/plain"),
    ((200, {"Content-Type": ""}, PAGE[2]), "no content type"),
], ids=["xhtml", "html5", "json", "text", "no-type"])
def test_a_page_that_isnt_an_s3_listing_is_refused_naming_the_endpoint(answering, reply, kind,  # noqa: F811
                                                                       include_versions):
    """A 200 with a web page. botocore reads one that is XML as an empty listing, and `data ls` said "(no objects)",
    exit 0; any other it turns into a 500, which read as storage's fault. Mutations: drop the check in `_pages` ->
    the xhtml and no-type rows list nothing, red; don't register `_refuse_a_page` -> the html5, json and text rows
    say HTTP 500, red; name an empty content type as it is -> "()", red."""
    endpoint = answering(reply)
    with pytest.raises(NoS3Listing) as raised:
        _list_at(endpoint, include_versions=include_versions)
    assert str(raised.value) == (f"the S3 endpoint {endpoint} answered the listing of bucket 'test-bucket' with "
                                 f"something that isn't an S3 listing ({kind})")
    assert raised.value.hint == "sign in to the network if it asks, or check the endpoint"


_INTERNAL = b"<?xml version='1.0'?><Error><Code>InternalError</Code><Message>We hit a fault.</Message></Error>"
#: The same error with no XML declaration, as S3 may send it in a 200.
_INTERNAL_BARE = b"<Error><Code>InternalError</Code><Message>We hit a fault.</Message></Error>"
_REGION_REDIRECT = b"<?xml version='1.0'?><Error><Code>PermanentRedirect</Code><Message>Use the bucket's region.</Message></Error>"
_LISTING = (b"<?xml version='1.0'?><ListBucketResult xmlns='http://s3.amazonaws.com/doc/2006-03-01/'>"
            b"<Name>test-bucket</Name><Prefix>prefix/</Prefix><KeyCount>1</KeyCount><MaxKeys>1000</MaxKeys>"
            b"<IsTruncated>false</IsTruncated><Contents><Key>prefix/a.csv</Key>"
            b"<LastModified>2026-01-01T00:00:00.000Z</LastModified><Size>3</Size></Contents></ListBucketResult>")


@pytest.mark.parametrize("reply, said", [
    ((503, {"Content-Type": "text/html"}, b"<html>Service Unavailable</html>"), "HTTP 503"),
    ((500, _HTML5[1], _HTML5[2]), "HTTP 500"),
    ((500, {"Content-Type": "application/xml"}, _INTERNAL), "HTTP 500 InternalError"),
    ((200, {"Content-Type": "application/xml"}, _LISTING[:120]), "HTTP 500"),  # cut off mid-element
    ((200, {"Content-Type": "application/xml"}, _INTERNAL_BARE), "HTTP 500 InternalError"),
    ((503, {"Content-Type": "application/xml"}, b"<Maintenance/>"), "HTTP 503"),
    ((503, {"Content-Type": "application/xml"}, b"<Error><Code/></Error>"), "HTTP 503"),
    ((503, {"Content-Type": "application/xml"}, b"<Error><Message>Maintenance</Message></Error>"), "HTTP 503"),
], ids=["page", "html5-page", "s3-error", "s3-cut-off", "s3-error-in-200", "xml-no-code", "empty-code", "no-code-element"])
def test_a_server_error_says_storage_answered_with_one_not_credentials(answering, reply, said):  # noqa: F811
    """It was "check AWS credentials". S3's own 200 that botocore can't read, cut off or an error, is a 500 that
    botocore retries, as before. Mutations: drop the 5xx branch -> that hint, red; leave out S3's code -> the
    InternalError rows, red; refuse a page by its 500 alone -> html5-page, red; refuse every 200 botocore can't
    read -> the s3 rows, red; take any code but the status as S3's -> "HTTP 503 " and "HTTP 503 None", red; read the
    code by key -> no-code-element, KeyError, red."""
    endpoint = answering(reply)
    with pytest.raises(NoS3Listing) as raised:
        _list_at(endpoint)
    assert str(raised.value) == (
        f"the S3 endpoint {endpoint} answered the listing of bucket 'test-bucket' with an error ({said})")
    assert raised.value.hint == "the fault is on storage's side: try again later, or ask who runs it"


_PORTAL = {"Location": "http://portal.example.net/login"}


@pytest.mark.parametrize("replies, where", [
    ([(301, _PORTAL, b"")], "http://portal.example.net/login"),
    ([(301, {}, b"")], "an address it didn't give"),
    ([(308, _PORTAL, b"")], "http://portal.example.net/login"),
    ([(301, _PORTAL, b""), (405, {}, b"")], "http://portal.example.net/login"),
    ([(302, _PORTAL, b""), (200, {}, b"")], "http://portal.example.net/login"),
    ([(307, _PORTAL, b""), (404, {}, b"")], "http://portal.example.net/login"),
    ([(300, _PORTAL, b"")], "http://portal.example.net/login"),
], ids=["chased", "chased-no-location", "308", "head-405", "head-200", "head-404", "300"])
def test_a_redirect_away_from_s3_names_where_it_pointed(answering, replies, where):  # noqa: F811
    """botocore asks HeadBucket for the bucket's region after a 301, 302 or 307 with none. Redirecting that HEAD
    too, and botocore asked again until Python's RecursionError (chased); a 308, or a HEAD answered with no
    redirect, left a redirect that said "check AWS credentials". Mutations: don't register
    `_refuse_a_chased_redirect` -> RecursionError, red; drop `_listing_error`'s 3xx branch -> the 308 and head
    rows get that hint, red; read the error's code by key -> 300, which botocore gives no error, KeyError, red."""
    endpoint = answering(*replies)
    with pytest.raises(NoS3Listing) as raised:
        _list_at(endpoint)
    assert str(raised.value) == f"the S3 endpoint {endpoint} redirected the listing of bucket 'test-bucket' to {where}"
    assert raised.value.hint == "sign in to the network if it asks, or check the endpoint"


_REGION = {"x-amz-bucket-region": "eu-west-1"}
_XML = {"Content-Type": "application/xml"}


@pytest.mark.parametrize("replies", [
    [(301, {**_XML, **_REGION}, _REGION_REDIRECT), (200, _XML, _LISTING)],
    [(301, _XML, _REGION_REDIRECT), (301, _REGION, b""), (200, _REGION, b""), (200, _XML, _LISTING)],
], ids=["in-the-301", "from-head-bucket"])
def test_s3s_own_region_redirect_is_still_followed(answering, replies):  # noqa: F811
    """S3 answers a request signed for the wrong region with a 301. When it names the bucket's region, botocore
    sends the request again there; when it doesn't, botocore asks HeadBucket, whose 301 names it. Mutations:
    refuse every 3xx on any request -> both refused, red; refuse HeadBucket's 301 whether or not it names a region
    -> from-head-bucket refused, red."""
    endpoint = answering(*replies)
    assert [(o.key, o.size) for o in _list_at(endpoint).objects] == [("a.csv", 3)]


def test_a_lent_client_keeps_none_of_the_listings_handlers(answering):  # noqa: F811
    """The client comes from the caller's factory, which may lend it again. Mutation: leave the handlers on it ->
    its next listing of a page is refused as this listing's, red."""
    endpoint = answering((200, _XML, _LISTING), _HTML5)
    client = _client(endpoint)
    _list_at(endpoint, client=client)
    with pytest.raises(ClientError):  # botocore's own error for the page, not mintd's NoS3Listing
        client.list_objects_v2(Bucket="test-bucket")
