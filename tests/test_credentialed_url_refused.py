"""A URL that holds a credential is refused where mintd reads it: the config, a catalog entry, a project's
metadata.json and an import pointer. Each refusal is one line that names the file and the field, says how to fix
it, and prints no part of the URL. Nothing is stripped and used.

The token-never-shown side, form by form and path by path, is `test_redaction_matrix.py`; here are the rule itself
and what each read point says and leaves behind."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mintd import cli
from mintd.catalog import CatalogEntryRefused
from mintd.errors import CREDENTIAL_FIX, URL_REFUSED, MintdError, url_refusal
from tests._fakes.init_ops import _FakeInitOps
from tests._harness.git import _git
from tests.test_cli import _register_with_storage, patched_clients  # noqa: F401 - a fixture
from tests.test_pre_units_journey import (  # noqa: F401 - payload_journey is a fixture
    PRIMARY_OUT, PRODUCT, _imported_bytes, _pins_of, _set_version_aware, payload_journey,
)
from tests.test_redaction_matrix import _AS, _BY_ID, FIXTURES, MINIMAL, Env, _importing_project

TOKEN = _BY_ID["query"].token
QUERY = _BY_ID["query"].url("demo")  # https://example.invalid/lab/demo.git?access_token=<TOKEN>


@pytest.fixture
def env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], request: pytest.FixtureRequest,
) -> Env:
    return Env(tmp_path, monkeypatch, capsys, request)


def _said(env: Env, *argv: str, exits: int) -> str:
    """What the command printed, as one line, once it has exited with ``exits``."""
    assert cli.main(list(argv)) == exits
    out = env.capsys.readouterr()
    return " ".join((out.out + out.err).split())


_FIX = CREDENTIAL_FIX.splitlines()[0]
_FIX_IN_REGISTRY = CatalogEntryRefused.hint.splitlines()[0]


def _refusal(said: str, *named: str, fix: str = _FIX) -> None:
    """``said`` refuses, names each of ``named``, gives ``fix`` once and no other fix, and shows no part of the URL."""
    assert URL_REFUSED in said and said.count(fix) == 1, said
    assert not any(other in said for other in {_FIX, _FIX_IN_REGISTRY} - {fix}), said
    for name in named:
        assert name in said, (name, said)
    assert TOKEN not in said and "example.invalid" not in said and "access_token" not in said, said


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "https://someone:made-up-token@host/r.git",
    "https://made-up-token@host/r.git",  # a login on a URL that isn't ssh
    "HTTPS://made-up-token@host/r.git",
    "  https://someone:made-up-token@host/r.git  ",
    "https://someone:made@up-token@host/r.git",
    "https://someone:made#up-token@host/r.git",
    "https://someone:made/up-token@host/r.git",
    "https://someone:12,made/up-token@host/r.git",  # a raw "/" in a password that starts like a port
    "https://someone:/up@host/r.git",
    "https://someone:12?a/b@host/r.git",
    "https://someone:12/up-token@host/r.git",  # reads as host `someone`, port 12: an "@" after a port is refused
    "https://host/r.git?access_token=made-up-token",
    "https://host/r.git#made-up-token",
    "https://host:port/r.git",
    "https:///someone:made-up-token@host/r.git",  # no host: git takes the login from what follows
    "ssh:///someone:made-up-token@host/r.git",
    "ssh://git:made-up-token@host/o/r.git",
    "ssh://git%3Amade-up-token@host/o/r.git",  # an encoded ":" in the login
    "ssh://git@host/o/r.git?t=made-up-token",
    "someone:made-up-token@host:o/r.git",  # scp-like, with a password
    "someone:/made-up-token@host:o/r.git",
    "git@host:o/r.git?t=made-up-token",
    "git@host:o/r.git#made-up-token",
    ":made-up-token@host:o/r.git",  # scp-like with no user
    ":made-up-token@host",
    ":made-up-token@host:o/r?access_token=x",
    "host?token=made-up-token",  # no scheme, a query on the host
    "s3.example.com#made-up-token",
    "http://user:pass@127.0.0.1:9000",
    "user:pass@s3.example.com",
    "https:/someone:made-up-token@host/r.git",  # one slash: curl reads the login all the same
    "http:/\\someone:made-up-token@host/r.git",
    "https:\\\\someone:made-up-token@host/r.git",
    "https:\\\\someone:made/up-token@host/r.git",  # a raw "/" too, so nothing but the backslash gives it away
    "git+https:/someone:made-up-token@host/r.git",
    "https::https:/someone:made-up-token@host/r.git",  # git's `helper::address`
    "ext::sh -c made-up-token",
    "git@host:o/r\n?token=made-up-token",
    "http:/\n/someone:made-up-token@host:8080/r.git",  # Python's urlsplit drops the newline
    "https://host/r.git\r\nmade-up-token",
    "https://host/o\tr.git",
    "https://host/o\u2028r.git",
    "https://someone:made-up-token@host/my lab",  # a plain space hides nothing
    "git@host:o/my repo?token=made-up-token",
    "https://host/o\x7fr.git",
    "a:/made-up-token@host:o/r",  # one letter and a slash, but a Windows path holds no second ":" and no "?"
    "a:\\made-up-token@host:o/r",
    "x:/repo?token=made-up-token",
])
def test_a_url_holding_a_credential_is_refused_and_the_reason_quotes_none_of_it(url: str) -> None:
    """Mutations: allow userinfo on https -> red; allow "?" or "#" -> red; allow an "@" after a port -> red;
    drop the scp pattern -> red; return the URL in the reason -> red; drop the control check -> red;
    judge only "://" as a scheme -> red; judge a scheme with one slash but not a backslash -> red; leave every
    one-letter "x:/" alone, as a Windows path -> red."""
    assert url_refusal(url) == URL_REFUSED
    assert "made-up-token" not in URL_REFUSED and "host" not in URL_REFUSED


@pytest.mark.parametrize("url", [
    "https://github.com/example-org/demo",
    "https://host:8443/o/r.git",
    "  https://host/o/r.git  ",  # spaces around it, as a paste leaves them
    "https://[::1]:8443/o/r.git",
    "https://host/lab/r@v1",  # an "@" in the path, no port
    "https://host:8443/lab/r%40v1",
    "http://127.0.0.1:9000",
    "git://host/o/r.git",
    "ssh://git@host/o/r.git",
    "ssh://git@host:22/o/r.git",
    "git+ssh://git@host/o/r.git",
    "git@host:o/r.git",
    "s3.example.com",
    "host:9000",
    "file:///srv/git/r.git",
    "/srv/git/r@v1.git",
    "C:\\repos\\a@b",
    "C:/repos/a@b",
    "C:\\repos\\c#\\r",  # "#" is a letter like any other in a Windows path
    "D:\\",
    "nas:/srv/git/r.git",  # scp-like with no user: a host, not a scheme
    "s3://lab-bucket/lab/demo",
    "s3://bucket/my lab",  # dvc takes a space, so mintd does
    "/Volumes/My Drive/cache",
    "C:\\Users\\First Last\\cache",
    "../dvc-storage",
    "x",
    "",
])
def test_an_ordinary_address_is_not_refused(url: str) -> None:
    """Mutations: refuse every "@" -> the ssh and path rows red; drop the Windows-path lookahead -> red;
    refuse a plain space -> red; keep the spaces around a URL -> red."""
    assert url_refusal(url) is None


@pytest.mark.parametrize("url", [
    "https://host/made-up-token/lab/r.git",  # a token in the path reads as a folder
    "ssh://made-up-token@host/o/r.git",  # a token as an ssh login reads as a login
    "made-up-token@host:o/r.git",
    "https://made/up-token@host/r.git",  # a login with a raw "/" and no colon: host `made`, as git reads it
    "someone:12,made/up-token@host",  # no scheme, and its first ":" before any "@": git reads host `someone`
    "made-up-token@host/r.git",  # no scheme and no colon: a local path to git
])
def test_the_forms_the_rule_does_not_judge(url: str) -> None:
    """Gaps, stated: each of these reads as an ordinary address, so refusing it would refuse real ones."""
    assert url_refusal(url) is None


def test_a_value_too_long_to_be_a_url_is_refused_at_once() -> None:
    """The scp pattern is quadratic on a long run of "@", and a pointer or catalog entry is its producer's to
    write. Mutation: drop the length check -> this takes minutes."""
    assert url_refusal("a:/" + "@" * 100_000) == URL_REFUSED


# ---------------------------------------------------------------------------
# The config
# ---------------------------------------------------------------------------


def _config(env: Env, text: str) -> Path:
    env.configure("x")
    path = env.tmp / "config" / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("field", ["registry_url", "storage_endpoint"])
def test_a_config_holding_one_is_refused_by_the_command_that_loads_it(env: Env, field: str) -> None:
    """Mutation: drop the field from Config's validator -> shown, exit 0, red."""
    path = _config(env, f"{field}: {json.dumps(QUERY)}\n")
    _refusal(_said(env, "config", "show", exits=1), str(path), field)


@pytest.mark.parametrize("address", ["ssh://git@example.invalid/lab/registry.git", "git@example.invalid:lab/r.git"])
def test_a_config_with_an_ssh_address_loads_as_written(env: Env, address: str) -> None:
    _config(env, f"registry_url: {json.dumps(address)}\n")
    assert address in _said(env, "config", "show", exits=0)


@pytest.mark.parametrize(("kind", "field"), [("enclave", "registry_url"), ("data", "storage_endpoint")])
def test_init_refuses_a_config_whose_url_it_would_write(env: Env, kind: str, field: str) -> None:
    """Before any question, and nothing is made. Mutation: fall back to the defaults on every config error, as
    before -> a project is scaffolded, red."""
    path = _config(env, f"{field}: {json.dumps(QUERY)}\n")
    _refusal(_said(env, "init", kind, "vault", "--path", str(env.tmp / "made"), exits=1), str(path), field)
    assert not (env.tmp / "made").exists()


def test_two_refused_settings_are_named_and_the_fix_is_given_once(env: Env) -> None:
    """Each hint line is short enough to read in a terminal. Mutation: join the fix to each field's reason -> twice,
    red."""
    path = _config(env, f"registry_url: {json.dumps(QUERY)}\nstorage_endpoint: {json.dumps(QUERY)}\n")
    _refusal(_said(env, "config", "show", exits=1), str(path), "registry_url", "storage_endpoint")
    assert all(len(line) < 70 for line in CREDENTIAL_FIX.splitlines())


def test_init_still_scaffolds_on_a_config_invalid_for_another_reason(env: Env) -> None:
    """Only a URL init would write stops it. Mutation: re-raise every config error -> red."""
    _config(env, "timeouts:\n  fast: -1\n")
    _said(env, "init", "enclave", "vault", "--path", str(env.tmp / "made"), exits=0)
    assert (env.tmp / "made" / "enclave_vault" / "enclave_manifest.yaml").is_file()


# ---------------------------------------------------------------------------
# Catalog entries
# ---------------------------------------------------------------------------


def _entry(checkout: Path, name: str, github_url: str) -> None:
    (checkout / "catalog" / "data" / f"{name}.yaml").write_text(
        f"project:\n  name: {name}\n  type: data\n  full_name: data_{name}\n"
        "metadata:\n  description: a made-up product\n  tags: []\n"
        f"repository:\n  github_url: {json.dumps(github_url)}\n  default_branch: main\n", encoding="utf-8")


def _registry_of_three(env: Env, demo: str = "") -> None:
    """A registry holding `alpha`, `demo` and `omega`; `demo`'s URL holds a token unless ``demo`` gives its text."""
    checkout = env.catalog_entry(QUERY)
    _entry(checkout, "alpha", "https://example.invalid/lab/alpha.git")
    _entry(checkout, "omega", "ssh://git@example.invalid/lab/omega.git")
    if demo:
        (checkout / "catalog" / "data" / "demo.yaml").write_text(demo, encoding="utf-8")
    _git(["add", "-A"], cwd=checkout)
    _git([*_AS, "commit", "-q", "-m", "two more"], cwd=checkout)
    _git(["push", "-q", "origin", "main"], cwd=checkout)
    env.configure(str(env.registry))


def test_a_catalog_entry_holding_one_is_refused_by_clone(env: Env) -> None:
    """The file it names is in the registry cache, which the next sync resets, so the fix is made in the registry.
    Mutations: drop the guard in `deserialize` -> git is handed the URL, red; say "edit the URL in that file" -> red."""
    env.catalog_entry(QUERY)
    env.configure(str(env.registry), redirects={QUERY: env.tmp / "no-producer"})
    env.monkeypatch.chdir(env.tmp)
    said = _said(env, "data", "clone", "demo", exits=1)
    _refusal(said, "demo.yaml", "repository.github_url", "mintd registry sync", fix=_FIX_IN_REGISTRY)


def test_data_list_leaves_out_the_one_entry_names_it_and_lists_the_rest(env: Env) -> None:
    """One entry in the shared registry must not stop the listing for everyone. Mutations: stop catching the
    refusal in `list_entries` -> nothing listed, red; return 0 after the error line -> red."""
    _registry_of_three(env)
    said = _said(env, "data", "list", exits=1)
    assert "alpha" in said and "omega" in said
    _refusal(said, "demo.yaml", "repository.github_url", fix=_FIX_IN_REGISTRY)

    assert cli.main(["--json", "data", "list"]) == 1
    out = env.capsys.readouterr()
    assert [e["name"] for e in json.loads(out.out)] == ["alpha", "omega"]
    _refusal(" ".join(out.err.split()), "demo.yaml", "repository.github_url", fix=_FIX_IN_REGISTRY)


def test_a_second_listing_on_one_client_names_the_entry_once(env: Env) -> None:
    """Mutation: don't empty the refused list at each listing -> named twice, red."""
    from mintd.catalog import GitCatalogClient

    _registry_of_three(env)
    client = GitCatalogClient(registry_repo_url=str(env.registry), work_dir=env.tmp / "cache" / "registry")
    assert (len(client.list()), len(client.list()), len(client.refused)) == (2, 2, 1)


def test_an_entry_whose_url_is_not_text_is_no_url_to_clone(env: Env) -> None:
    """A list where the URL should be: one plain error, not a traceback. Mutation: take any non-empty value."""
    checkout = env.catalog_entry("x")
    entry = checkout / "catalog" / "data" / "demo.yaml"
    entry.write_text(entry.read_text(encoding="utf-8").replace('github_url: "x"', "github_url: [a, b]"), encoding="utf-8")
    _git(["add", "-A"], cwd=checkout)
    _git([*_AS, "commit", "-q", "-m", "a list"], cwd=checkout)
    _git(["push", "-q", "origin", "main"], cwd=checkout)
    env.configure(str(env.registry))
    env.monkeypatch.chdir(env.tmp)
    said = _said(env, "data", "clone", "demo", exits=1)
    assert "has no repository.github_url" in said and "Traceback" not in said


def test_data_ls_refuses_an_entry_whose_storage_endpoint_holds_one(
    env: Env, patched_clients,  # noqa: F811
) -> None:
    """Before S3 is asked. Mutation: drop the check in `_handle_data_ls` -> the endpoint is handed on, red."""
    client, _ = patched_clients
    _register_with_storage(client, endpoint=QUERY)
    said = _said(env, "data", "ls", "demo-map", exits=1)
    _refusal(said, "demo-map", "storage.endpoint", fix=_FIX_IN_REGISTRY)


def test_registry_sync_counts_the_rest_and_names_the_one_entry(env: Env) -> None:
    """Mutation: return 0 from sync whatever was refused -> red."""
    _registry_of_three(env)
    said = _said(env, "registry", "sync", exits=1)
    assert "synced (2 entries)" in said
    _refusal(said, "demo.yaml", "repository.github_url", fix=_FIX_IN_REGISTRY)


def test_an_entry_that_cannot_be_read_still_stops_the_listing(env: Env) -> None:
    """Only the credential refusal is left out and carried on from; a damaged entry is the error it was.
    Mutation: catch every unreadable entry in `list_entries` -> the others are listed, red."""
    _registry_of_three(env, demo="project: [cut short\n")
    said = _said(env, "data", "list", exits=1)
    assert "catalog entry is unreadable" in said and "alpha" not in said and "omega" not in said


def test_a_rebuild_skips_the_entry_says_which_field_and_goes_on_to_the_next(env: Env) -> None:
    """Mutations: drop the guard in `deserialize` -> the rebuild asks git for the URL, red; let the refusal out
    of `_rebuild_entry` -> the entry after it is never reached, red; give the cache's fix here, where the file
    is the user's own checkout -> red."""
    checkout = env.catalog_entry(QUERY)
    _entry(checkout, "omega", "https://example.invalid/lab/omega.git")
    env.configure(str(env.registry), redirects={QUERY: env.tmp / "no-producer"})
    env.monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{(env.tmp / 'no-producer').as_uri()}.insteadOf")
    env.monkeypatch.setenv("GIT_CONFIG_VALUE_1", "https://example.invalid/lab/omega.git")
    env.monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    said = _said(env, "registry", "rebuild", "--registry", str(checkout), "--check", exits=1)
    assert "catalog/data/omega.yaml" in said.replace("example.invalid/lab/omega.git", "")
    said = said.replace("example.invalid/lab/omega.git", "")  # the next entry's own plain URL
    assert "catalog/data/demo.yaml" in said and "skipped" in said
    assert "repository.github_url holds a credential" in said and _FIX in said and _FIX_IN_REGISTRY not in said
    assert TOKEN not in said and "example.invalid" not in said


# ---------------------------------------------------------------------------
# A project's metadata.json
# ---------------------------------------------------------------------------


def _project(env: Env, field: str) -> Path:
    """A committed project whose metadata.json holds the token URL at ``field``."""
    project = env.project()
    meta = json.loads(MINIMAL.read_text(encoding="utf-8"))
    if field == "storage.endpoint":
        meta["storage"] = {"provider": "s3", "bucket": "lab-bucket", "prefix": "lab/demo/", "endpoint": QUERY,
                           "versioning": True, "dvc": {"remote_name": "demo"}}
    else:
        block, key = (meta["repository"], "github_url") if field.endswith("github_url") else (
            meta["repository"].setdefault("mirror", {}), "url")
        block[key] = QUERY
    (project / "metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    _git(["add", "-A"], cwd=project)
    _git([*_AS, "commit", "-q", "-m", "a url"], cwd=project)
    return project


@pytest.mark.parametrize("field", ["repository.github_url", "repository.mirror.url", "storage.endpoint"])
def test_register_refuses_each_url_it_would_send_to_the_registry(env: Env, field: str) -> None:
    """`register` copies these three into the catalog the whole lab reads. Mutation: drop the field from the
    check's three -> it is pushed, red."""
    env.configure(str(env.registry))
    env.stub_gh()
    project = _project(env, field)
    before = _git(["for-each-ref"], cwd=env.registry)
    _refusal(_said(env, "register", str(project), exits=1), "metadata.json", field)
    assert _git(["for-each-ref"], cwd=env.registry) == before


def test_metadata_at_an_old_pin_is_still_read(tmp_path: Path) -> None:
    """A producer's metadata.json at a pinned commit can't be edited, and consumers take its URL from the catalog,
    so reading it at a pin still works. Mutations: refuse it in a validator on the model's Repository -> red;
    refuse it where the producer's metadata is read -> red."""
    from mintd.producer import ProducerView
    from tests._fakes.producer import StaticFetcher

    meta = json.loads(MINIMAL.read_text(encoding="utf-8"))
    meta["repository"]["github_url"] = QUERY
    repo, pin = "https://example.invalid/lab/demo.git", "a" * 40
    view = ProducerView.at(repo, pin, fetcher=StaticFetcher({(repo, pin): json.dumps(meta).encode()}),
                           cache_dir=tmp_path)
    assert view.metadata.repository.github_url == QUERY


def test_check_of_an_enclave_gives_one_finding_for_the_refused_product_and_goes_on(tmp_path: Path) -> None:
    """An enclave approves several products; one refused catalog entry is one finding, not the end of check.
    Mutation: stop catching the refusal in the enclave lane -> it escapes `check_project`, red."""
    from mintd.check import check_project
    from tests.test_check import _stage_enclave_manifest, _write_metadata

    class _Refusing:
        def fetch(self, name: str):
            raise CatalogEntryRefused(f"catalog/data/{name}.yaml: repository.github_url {URL_REFUSED}")

    _write_metadata(tmp_path)
    _stage_enclave_manifest(tmp_path)
    found = [f for f in check_project(tmp_path, client=_Refusing()) if f.section == "consumer"]
    assert [f.kind for f in found] == ["catalog_unresolved"]
    assert URL_REFUSED in found[0].message and found[0].hint == CatalogEntryRefused.hint


@pytest.mark.parametrize("field", ["github_url", "mirror"])
def test_a_resumed_init_refuses_a_metadata_json_holding_one(tmp_path: Path, field: str) -> None:
    """A resume reads the metadata.json a cut-short init left, which the user may have edited, and writes it
    back. Mutation: drop that field from the resume's guard -> written back, red."""
    from mintd._init_ops import InitOpError
    from mintd.init import init_project

    kwargs = dict(project_type="data", name="foo", target_dir=tmp_path, classification="labonly",
                  bucket="lab-bucket", endpoint="")
    with pytest.raises(InitOpError, match="dvc_remote_add"):
        init_project(ops=_FakeInitOps(fail_on={"dvc_remote_add"}), **kwargs)  # type: ignore[arg-type]
    path = tmp_path / "data_foo" / "metadata.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    if field == "mirror":
        raw["repository"]["mirror"]["url"] = QUERY
    else:
        raw["repository"]["github_url"] = QUERY
    path.write_text(json.dumps(raw), encoding="utf-8")
    before = path.read_bytes()

    with pytest.raises(InitOpError) as refused:
        init_project(ops=_FakeInitOps(), **kwargs)  # type: ignore[arg-type]

    named = "repository.mirror.url" if field == "mirror" else "repository.github_url"
    _refusal(f"{refused.value} {refused.value.hint}", str(path), named)
    assert path.read_bytes() == before


def test_init_does_not_suggest_a_git_origin_holding_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The warning about an empty repository.github_url suggests the repo's git origin, unless `check` would refuse
    it. Mutation: suggest any origin -> the token is printed, red."""
    from mintd.init import init_project
    from tests._fakes.reporter import RecordingReporter
    from tests.test_init import _isolated_config

    _isolated_config(monkeypatch, tmp_path, registry_org=None)
    fake, reporter = _FakeInitOps(), RecordingReporter()
    fake.origin_url = QUERY
    init_project(project_type="data", name="foo", target_dir=tmp_path, classification="labonly", bucket="lab-bucket",
                 endpoint="", ops=fake, reporter=reporter)
    warned = "\n".join(event[1] for event in reporter.events if event[0] == "warn")
    assert "repository.github_url is empty" in warned
    assert "origin" not in warned and TOKEN not in warned


# ---------------------------------------------------------------------------
# A project's DVC remote
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["config", "config.local"])
@pytest.mark.parametrize("key", ["url", "endpointurl", "endpoint"])
def test_a_dvc_remote_holding_one_is_refused_by_the_reader_every_lane_shares(tmp_path: Path, key: str, name: str) -> None:
    """The file is named, and the fix. Mutation: drop the key from `read_dvc_config_text`'s three -> red."""
    from mintd._dvc_state import default_remote_name

    (tmp_path / ".dvc").mkdir()
    path = tmp_path / ".dvc" / name
    path.write_text(f"['remote \"demo\"']\n    {key} = \"{QUERY}\"\n", encoding="utf-8")
    with pytest.raises(MintdError) as refused:
        default_remote_name(tmp_path)
    _refusal(f"{refused.value} {refused.value.hint}", str(path), f"{key} of remote 'demo'")


def _add_a_mirror(project: Path) -> Path:
    """A second remote, one nothing uses, whose URL holds a token. Returns the config it is in."""
    config = project / ".dvc" / "config"
    with config.open("a", encoding="utf-8") as fh:
        fh.write(f"['remote \"mirror\"']\n    url = \"{QUERY}\"\n")
    return config


def test_check_says_a_refused_remote_once_and_checks_the_rest(tmp_path: Path) -> None:
    """In a finding of its own, beside the others: `register` and `check --json` read the list. Mutation: raise the
    refusal out of the storage reader -> check ends there, red."""
    from mintd.check import check_project
    from tests._dvc_fixtures import stage_dvc_project

    stage_dvc_project(tmp_path)
    config = _add_a_mirror(tmp_path)
    found = check_project(tmp_path)
    [said] = [f for f in found if URL_REFUSED in f.message]
    _refusal(f"{said.source}: {said.message} {said.hint}", str(config), "url of remote 'mirror'")
    assert "data_products_output_untracked" in {f.kind for f in found}


@pytest.mark.parametrize("broken", ["nothing-else", "metadata", "a-pointer"])
@pytest.mark.parametrize("cache_dir", [False, True], ids=["default-cache", "cache-dir-in-config.local"])
@pytest.mark.parametrize("storage", [True, False], ids=["storage-block", "no-storage-block"])
def test_an_offline_check_names_a_login_in_dvc_config_once_and_no_drift(
    env: Env, storage: bool, cache_dir: bool, broken: str,
) -> None:
    """A config mintd refuses reads as having no remote, which is no drift from a storage block. And check may never
    read the folder lists, the other place that opens it: not when metadata.json or a pointer is broken, nor, once
    config.local sets the cache's folder, with .dvc/config. Mutations: report it only there -> not named, or the drift
    alone, red; keep the drift -> beside it, red; report it there as well -> twice, red."""
    from tests._dvc_fixtures import stage_dvc_project, write_pointer

    login = _BY_ID["password"]
    metadata = stage_dvc_project(env.tmp)
    write_pointer(env.tmp, "data/final", is_dir=True)
    meta = json.loads(metadata.read_text(encoding="utf-8"))
    if not storage:
        del meta["storage"]
    if broken == "metadata":
        del meta["project"]
    metadata.write_text(json.dumps(meta), encoding="utf-8")
    if broken == "a-pointer":
        (env.tmp / "data" / "raw.dvc").write_text("<<<<<<< HEAD\n", encoding="utf-8")
    config = env.tmp / ".dvc" / "config"
    with config.open("a", encoding="utf-8") as fh:  # the section left open is the default remote's
        fh.write(f'    endpointurl = "{login.url("demo")}"\n')
    if cache_dir:
        config.with_name("config.local").write_text("[cache]\n    dir = elsewhere\n", encoding="utf-8")

    said = _said(env, "check", "--local", str(env.tmp), exits=1)

    _refusal(said, str(config), ".dvc/config: endpointurl of remote 'storage'")
    assert login.token not in said and "storage drift" not in said, said
    assert said.count("[error]") == (1 if broken == "nothing-else" else 2), said


def test_check_names_each_dvc_config_that_holds_one(tmp_path: Path) -> None:
    """.dvc/config, which a clone carries, and config.local, which it doesn't: two files to edit, each named once.
    Mutation: once .dvc/config is named, drop whatever the folder lists' read refuses -> config.local is lost, red."""
    from mintd.check import check_project
    from tests._dvc_fixtures import stage_dvc_project

    stage_dvc_project(tmp_path)
    local = _add_a_mirror(tmp_path).with_name("config.local")
    local.write_text(f"['remote \"mirror\"']\n    url = \"{QUERY}\"\n", encoding="utf-8")
    said = [f.message for f in check_project(tmp_path) if URL_REFUSED in f.message]
    assert [message.partition(": ")[0] for message in said] == [".dvc/config", str(local)]


# ---------------------------------------------------------------------------
# A producer's DVC remote, when an import lands nothing
# ---------------------------------------------------------------------------


def _refuses_the_producer(said: str) -> None:
    """The producer's file, its remote and the key, never the scratch checkout mintd read them in, and whose fix it is."""
    _refusal(said, "the producer's .dvc/config: url of remote 'mirror'", fix="this is the producer's to fix")
    assert said.count(".dvc/config") == 1 and "\u2713" not in said, said


@pytest.mark.journey
def test_an_import_that_lands_nothing_from_a_producer_holding_one_fails(
    env: Env, payload_journey,  # noqa: F811
) -> None:
    """Real dvc: the producer's folder has no S3 version ID on a version-aware remote, so dvc exits 0 and lands
    nothing. mintd refuses the producer's config, so it can't tell that this is why, and must not pass it. Mutations:
    drop the refusal's own type, or swallow it in the storage reader, or ignore it in the import -> a tick and exit 0,
    red; name the file by the path it was read at -> red."""
    producer, consumer, register = payload_journey
    producer.publish({PRIMARY_OUT: {"part.csv": b"v1\n"}})
    _add_a_mirror(producer.work)
    _set_version_aware(producer, True)
    register()
    _refuses_the_producer(_said(env, "data", "import", PRODUCT, exits=1))
    assert not (consumer / "data").exists()


@pytest.mark.journey
def test_a_forced_import_that_lands_nothing_from_a_producer_holding_one_keeps_the_old_copy(
    env: Env, payload_journey,  # noqa: F811
) -> None:
    """Files that land are taken whatever the producer's other remotes hold, `--all` included, which reads that config
    for its default remote. Then a commit that lands nothing: exit 1, and the old files and pin are back. Mutations:
    the four above; raise the refusal out of the storage reader -> `--all` stops, red."""
    producer, consumer, register = payload_journey
    producer.publish({PRIMARY_OUT: {"part.csv": b"v1\n"}})
    _add_a_mirror(producer.work)
    producer.commit_more("a second remote")
    register()
    _said(env, "data", "import", PRODUCT, "--all", exits=0)
    pins = _pins_of(consumer)
    producer.publish({PRIMARY_OUT: {"part.csv": b"v2\n"}}, message="v2")
    _set_version_aware(producer, True)

    said = _said(env, "data", "import", PRODUCT, "--force", exits=1)

    _refuses_the_producer(said)
    assert "re-run this import with --force" in said
    assert _imported_bytes(consumer, PRIMARY_OUT) == b"v1\n" and _pins_of(consumer) == pins
    assert not list(consumer.rglob("*.mintd-bump-backup"))


# ---------------------------------------------------------------------------
# Import pointers
# ---------------------------------------------------------------------------


def test_an_import_pointer_holding_one_is_refused_by_check_and_the_import_list(env: Env) -> None:
    """Mutation: drop `_url` from `from_dvc_file` -> the URL is read and used, red."""
    project = _importing_project(env, _BY_ID["query"])
    _refusal(_said(env, "check", str(project), exits=1), "demo.dvc", "the import's repo url")
    env.monkeypatch.chdir(project)
    _refusal(_said(env, "data", "list", "--imported", exits=1), "demo.dvc", "the import's repo url")


def test_a_dvc_lock_stage_holding_one_is_refused_by_check(env: Env) -> None:
    """Mutation: drop `_url` from `from_dvc_lock_stage` -> red."""
    env.configure(str(env.registry))
    project = env.project()
    (project / "dvc.lock").write_text((FIXTURES / "dvc_files" / "dvc.lock").read_text(encoding="utf-8").replace(
        "https://github.com/example-org/provider-yy", QUERY), encoding="utf-8")
    _refusal(_said(env, "check", str(project), exits=1), "dvc.lock", "the import's repo url")


def test_a_pull_stops_at_such_a_pointer_before_dvc_is_asked(env: Env) -> None:
    """The pull lane reads each pointer's URL before dvc runs and skips a pointer it can't parse, leaving dvc to
    say so. A refused URL is not one of those. Mutation: raise the refusal as a ValueError -> skipped, and dvc
    would be handed the URL, red."""
    from mintd._dvc_ops import _import_urls

    project = _importing_project(env, _BY_ID["query"])
    (project / ".dvc").mkdir()
    with pytest.raises(MintdError) as refused:
        _import_urls(project, None)
    assert not isinstance(refused.value, ValueError)
    _refusal(f"{refused.value} {refused.value.hint}", "demo.dvc", "the import's repo url")
