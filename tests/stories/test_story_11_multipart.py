"""Story 11: A large file pushes in parts and imports byte for byte (Holds).

First case:

- Given: a producer with a file past the multipart threshold (100 MiB + 7
  bytes of random data).
- When: I run `mintd data push`, then a teammate runs `mintd data import`.
- Then: the file uploads in parts, is verified, and imports byte for byte.
- Pass: storage holds the pinned version, with the ETag of dvc's 50 MiB parts,
  when ✓ prints; the teammate's landed bytes hash to the pointer's md5; exit 0.
  On the emulator, the import is served at most 1.05 × the file's size.
- Catches: version-id or checksum bugs only a multipart object shows, and an
  import that downloads a large file twice. dvc opens a whole-object GET to
  learn a large file's size, closes it, then fetches the file in ranges: the
  closed GET costs a few socket buffers, which the 5% covers.

Second case, the same bytes sent in other parts:

- Given: the producer's cache holds the file, and the object at its path holds
  the same bytes, uploaded in boto3's 8 MiB parts, so its ETag (`-13`) is not
  the one mintd recomputes from the cache (`-3`). Twice: the pointer has no
  version id, and the pointer is pinned to that 8 MiB version.
- When: I run `mintd data push`, then a teammate imports.
- Then: mintd cannot prove the object from its ETag, so it uploads the file
  again before it prints ✓.
- Pass: the version the pointer then pins is a new one, with the 50 MiB-part
  ETag; exit 0; the teammate's landed bytes are the producer's.
- Catches: a push that takes an object with the right bytes but other parts as
  proven, leaving a pin mintd never proved.

Third case, a version of another size:

- Given: git records a 12 MiB file, and the version it names holds the first
  11 MiB, sent in parts.
- When: a teammate, with an empty cache, runs `mintd check --remote`; I, with
  the file in mine, run `mintd release`.
- Then: neither passes it.
- Pass: check's one S3 finding is an error, that the version holds other bytes,
  and it exits 1; release exits 1 for that alone and pushes no branch.
- Catches: a release that gives every project importing it another file, with a
  tick, let through because S3's checksum for a file sent in parts can't be
  compared, when its size can.

Where it runs: on the emulator by default, and in CI. On the lab's test bucket
only by hand:
`MINTD_STORY_BUCKET=<the test bucket> AWS_SHARED_CREDENTIALS_FILE=~/.aws/mintd-test-credentials AWS_CONFIG_FILE=~/.aws/mintd-test-config uv run pytest tests/stories/test_story_11_multipart.py -rA`.
The run's record is that `-rA` output, under pytest's default capture: the
stories' report hook puts `<test-bucket>` where the bucket's name would be.
Output that reaches the terminal outside the report isn't redacted: with `-s`
or `--capture=tee-sys`, with `log_cli = true`, or in a warning. A by-hand run
keeps the default capture.
The key is checked the way the live tier checks its own; only that bucket is
accepted (the harness holds the SHA-256 of its name, not the name); and the
endpoint must be the bucket's service host alone, with no path and no bucket
label in front. The key must be refused
ListObjectVersions, checked before anything is written: with a key that may
list versions, mintd's push in the second case would delete the object it
uploads again, a delete marker on the versioned bucket. Every write goes under
`runs/<run id>/<test>/`, and nothing is ever deleted or cleaned up: the bucket's
lifecycle rule expires `runs/`. One run writes 6 object versions under 4 keys,
535,822,371 bytes, in 37 part uploads.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timezone
from typing import Any

import boto3
import pytest
import yaml

from tests._harness import HarnessError
from tests._harness.expect import assert_landed_match_pointers, md5, s3_state
from tests._harness.git import _git
from tests._harness.live import (
    BUCKET_VAR, TEST_PROFILE, lock_down, profile_endpoint, readonly_credentials, require_no_version_listing,
    story_bucket,
)
from tests._harness.payload import publish_payload
from tests._harness.producer import build_local_producer, register
from tests._harness.s3 import BUCKET, S3Server

NAME = "harness-multipart"  # a made-up product
BIG = "data/final/big.bin"  # a per-file pointer under the default data/final/ primary: the ordinary lab shape
SIZE = 100 * 2**20 + 7  # 50 MiB + 50 MiB + 7 bytes in dvc's parts
DVC_PART, BOTO3_PART = 50 * 2**20, 8 * 2**20
# Read at import, before tests/conftest.py's autouse fixture points AWS_SHARED_CREDENTIALS_FILE at nothing.
_OPERATOR_ENV = dict(os.environ)
RUN_ID = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


@dataclasses.dataclass
class Target:
    bucket: str
    key: str
    client: Any
    remote: dict[str, str]  # the producer's dvc remote
    s3: S3Server | None = None  # the emulator, which counts what it serves; the test bucket doesn't say


def _etag(data: bytes, part: int) -> str:
    """S3's ETag for `data` sent in `part`-byte parts: the md5 of the parts' md5s, then `-<count>`."""
    view = memoryview(data)
    digests = [hashlib.md5(view[i:i + part], usedforsecurity=False).digest() for i in range(0, len(data), part)]
    return f"{hashlib.md5(b''.join(digests), usedforsecurity=False).hexdigest()}-{len(digests)}"


def _send_in_parts(target: Target, data: bytes, part: int) -> dict:
    """Upload `data` in `part`-byte parts by hand: the transfer manager's failure path would send an abort."""
    mpu = target.client.create_multipart_upload(Bucket=target.bucket, Key=target.key)
    parts = [
        {"PartNumber": n, "ETag": target.client.upload_part(
            Bucket=target.bucket, Key=target.key, UploadId=mpu["UploadId"], PartNumber=n,
            Body=data[off:off + part])["ETag"]}
        for n, off in enumerate(range(0, len(data), part), start=1)
    ]
    return target.client.complete_multipart_upload(Bucket=target.bucket, Key=target.key, UploadId=mpu["UploadId"],
                                                   MultipartUpload={"Parts": parts})


def _push(mintd, producer) -> None:
    run = mintd("data", "push", cwd=producer.work, json=False)
    said = "".join(run.stderr.split())  # the console wraps at 80 columns, mid-word too
    assert run.returncode == 0 and "✓1file(s)verified" in said, run.stderr


def _pin(producer) -> dict:
    """The pin a teammate sees: the pointer as pushed to git."""
    return yaml.safe_load(_git(["show", f"main:{BIG}.dvc"], cwd=producer.bare))["outs"][0]["cloud"]["storage"]


def _pin_to(producer, sent: dict) -> None:
    """The pointer, committed and pushed, names the version `sent` made."""
    pointer = producer.work / f"{BIG}.dvc"
    doc = yaml.safe_load(pointer.read_text(encoding="utf-8"))
    doc["outs"][0]["cloud"] = {"storage": {"etag": sent["ETag"].strip('"'), "version_id": sent["VersionId"]}}
    pointer.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    producer._commit_and_push("pin the 8 MiB-part upload")


def _holds_and_imports(target: Target, pin: dict, payload: bytes, mintd, fresh_project) -> None:
    head = target.client.head_object(Bucket=target.bucket, Key=target.key, VersionId=pin["version_id"])
    assert (head["ETag"].strip('"'), head["ContentLength"]) == (_etag(payload, DVC_PART), SIZE)
    prefix = target.key.removesuffix(f"/{BIG}")
    before = s3_state(target.s3, prefix).bytes_served[BIG] if target.s3 else 0
    project = fresh_project()
    run = mintd("data", "import", NAME, cwd=project)
    assert run.returncode == 0, run.stderr
    if target.s3:
        served = s3_state(target.s3, prefix).bytes_served[BIG] - before
        assert served <= 1.05 * SIZE, f"the import was served {served:,} bytes of a {SIZE:,}-byte file"
    landed = assert_landed_match_pointers(project)  # the folder import brings dvc's .gitignore too: not data
    assert {k: v for k, v in landed.items() if not k.endswith(".gitignore")} == {
        f"data/imports/data_{NAME}/{BIG}": md5(payload)}


@pytest.fixture
def payload(request) -> bytes:
    return os.urandom(getattr(request, "param", SIZE))


@pytest.fixture
def target(request, tmp_path, monkeypatch, mintd):
    folder = re.sub(r"\W", "_", request.node.name)  # the whole test id: tmp_path's name is cut to 30 characters
    prefix = f"runs/{RUN_ID}/{folder}"  # one folder per test, each param its own
    bucket = story_bucket(_OPERATOR_ENV.get(BUCKET_VAR))
    if bucket is None:  # the emulator
        s3 = request.getfixturevalue("s3_server")
        require_no_version_listing(s3.client, BUCKET, prefix)  # the emulator refuses it, as the test key must
        yield Target(BUCKET, f"{prefix}/{BIG}", s3.client,
                     {"url": f"s3://{BUCKET}/{prefix}", "endpointurl": s3.endpoint, "version_aware": "true"}, s3)
        # Every object PUT the emulator saw (mintd's, dvc's and the story's, parts included) is in this test's
        # folder. Spelled out again, not via `prefix`, so a mutation of `prefix` cannot also move the check.
        stray = [p for p in s3.puts if not p.startswith(f"/{BUCKET}/runs/{RUN_ID}/{folder}/")]
        if stray:
            raise HarnessError(f"PUTs outside runs/{RUN_ID}/{folder}/: {stray}")
        return
    creds = readonly_credentials(_OPERATOR_ENV, tmp_path / "aws", profile=TEST_PROFILE)
    request.addfinalizer(lambda: creds.unlink(missing_ok=True))
    endpoint = profile_endpoint(creds)
    here = lock_down(os.environ, creds, tmp_path)  # this process too, for the client below
    for k in os.environ.keys() - here.keys():
        monkeypatch.delenv(k)
    for k, v in here.items():
        monkeypatch.setenv(k, v)
    # The fixture's emulator keys and region go; mintd's env inherits nothing, so the operator's certificates are
    # passed on by name (the one variable `lock_down` keeps).
    ca = {"AWS_CA_BUNDLE": _OPERATOR_ENV["AWS_CA_BUNDLE"]} if _OPERATOR_ENV.get("AWS_CA_BUNDLE") else {}
    # Rich wraps at the terminal's width, mid-word too: a wide one keeps the bucket's name whole for the redaction
    mintd.env = lock_down(mintd.env, creds, tmp_path) | ca | {"COLUMNS": "1000"}
    mintd.timeout = None  # a real upload takes as long as the link does; Ctrl-C still stops it
    client = boto3.Session(profile_name="mintd").client("s3", endpoint_url=endpoint)
    require_no_version_listing(client, bucket, prefix)  # before anything is written
    print(f"story 11 writes under {prefix}/ in the test bucket")  # -rA shows it; never the bucket's name
    yield Target(bucket, f"{prefix}/{BIG}", client,
                 {"url": f"s3://{bucket}/{prefix}", "endpointurl": endpoint, "version_aware": "true",
                  "profile": "mintd"})


@pytest.fixture
def producer(target, payload, mintd, remote_registry_empty, tmp_path):
    producer = build_local_producer(tmp_path / "prod", remote=target.remote)
    meta = producer.metadata()
    meta["project"].update(name=NAME, full_name=f"data_{NAME}")
    meta["repository"]["github_url"] = producer.url
    producer._write_metadata(meta)
    publish_payload(producer.work, producer.remote, {BIG: payload}, push=False)  # in dvc's cache; nothing on S3
    producer._commit_and_push(f"track {BIG}")
    register(remote_registry_empty, producer.metadata(), tmp_path / "registry-work")
    mintd.config.write_text(f"registry_url: {remote_registry_empty}\ncache_dir: {tmp_path / 'mintd-cache'}\n",
                            encoding="utf-8")  # a fresh cache_dir: an empty proven-versions memo
    return producer


def test_a_file_past_the_multipart_threshold_pushes_and_imports_byte_for_byte(
        target, producer, payload, mintd, fresh_project) -> None:
    """Mutation that turns it red: `_pin_proof._part_size` returning 8 MiB (the gate can't prove dvc's
    50 MiB-part upload: exit 1, no ✓)."""
    _push(mintd, producer)
    _holds_and_imports(target, _pin(producer), payload, mintd, fresh_project)


@pytest.mark.parametrize("pinned", [False, True], ids=["no-version-id", "pinned-to-8-mib-parts"])
def test_the_same_bytes_in_other_parts_are_uploaded_again_before_the_tick(
        target, producer, payload, mintd, fresh_project, pinned) -> None:
    """Mutation that turns both red: `_pin_proof.prove` returning "ok" for a multipart ETag whenever the
    cache holds the file, without comparing ETags (the 8 MiB version is kept or re-attached; nothing uploads)."""
    sent = _send_in_parts(target, payload, BOTO3_PART)
    if sent["ETag"].strip('"') != _etag(payload, BOTO3_PART) or not sent.get("VersionId"):
        raise HarnessError("the 8 MiB-part upload did not land as a -13 version")  # the harness broke, not mintd
    if pinned:
        _pin_to(producer, sent)
    _push(mintd, producer)
    pin = _pin(producer)
    assert pin["version_id"] != sent["VersionId"], "the push took the 8 MiB-part object as proven"
    _holds_and_imports(target, pin, payload, mintd, fresh_project)


@pytest.mark.parametrize("payload", [12 * 2**20], indirect=True, ids=["12-mib"])
def test_check_and_release_stop_on_a_version_of_another_size(target, producer, payload, mintd, tmp_path) -> None:
    """Mutation that turns it red: `_pin_proof.prove` comparing the size only for a version sent in one piece (check
    warns and exits 0)."""
    meta = producer.metadata()
    meta["storage"] = {  # without it, check and release stop for that instead
        "provider": "s3", "bucket": target.bucket, "prefix": target.key.removesuffix(f"/{BIG}"),
        "endpoint": target.remote["endpointurl"], "versioning": True, "dvc": {"remote_name": "storage"},
    }
    producer._write_metadata(meta)
    _pin_to(producer, _send_in_parts(target, payload[:-2**20], BOTO3_PART))
    clone = tmp_path / "clone"
    _git(["clone", "-q", str(producer.bare), str(clone)])

    check = mintd("check", "--remote", cwd=clone)
    release = mintd("release", cwd=producer.work, json=False)

    found = [f for f in map(json.loads, check.stdout.splitlines()) if f["severity"] == "error"]
    assert [f["kind"] for f in found] == ["remote_pin_wrong_bytes"] and check.returncode == 1, check.stdout
    said = "".join(release.stderr.split())  # the console wraps at 80 columns, mid-word too
    assert release.returncode == 1, release.stderr
    assert "1finding(s)blocktherelease" in said and "holdsotherbytes" in said, release.stderr
    assert _git(["branch", "--format=%(refname:short)"], cwd=producer.bare).split() == ["main"]
