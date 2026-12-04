import pytest
from moto import mock_aws
import boto3
from mintd._s3_listing_ops import list_product_objects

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
