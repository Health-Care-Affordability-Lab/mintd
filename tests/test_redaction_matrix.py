"""A made-up token, planted in each place a URL can hold one, is sent down each path that prints, logs or writes a
URL. It must never come out: not on the screen, not in `-v`'s log, not in `--json`, not in a file mintd writes.

Each form holds its own token, so a hit names the form, and any 12 characters of it count as shown. A cell that
shows the token on main is a strict xfail whose reason says what a user would see; it turns into a plain pass when
the path is fixed, and the marker goes then. A cell only counts if the URL got as far as the path's output, so each
also checks for the URL's host, unless its `Sink` says why that path names no URL today.

Not here: a token in the URL's path. `https://host/TOKEN/lab/repo.git` reads the same as a repository in a nested
group, so no rule could keep it out without refusing real URLs."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
from pathlib import Path
from typing import Callable, NamedTuple

import pytest

from mintd import cli
from tests._harness.git import _git

FIXTURES = Path(__file__).parent / "fixtures"
MINIMAL = FIXTURES / "metadata_v2_minimal.json"
_AS = ["-c", "user.email=test@mintd", "-c", "user.name=test"]


class Form(NamedTuple):
    """One place in a URL a token can sit."""

    id: str
    where: str  # for an xfail's reason
    template: str

    @property
    def token(self) -> str:
        return f"{self.id}Tok9zQ7wLm4Xp2"

    def url(self, repo: str = "registry") -> str:
        return self.template.format(t=self.token, repo=repo)


FORMS = [
    Form("password", "as its password", "https://someone:{t}@example.invalid/lab/{repo}.git"),
    Form("user", "as its user", "https://{t}@example.invalid/lab/{repo}.git"),
    Form("at", "in a password with a raw @", "https://someone:{t}@{t}@example.invalid/lab/{repo}.git"),
    Form("hash", "in a password with a raw #", "https://someone:{t}#{t}@example.invalid/lab/{repo}.git"),
    Form("slash", "in a password with a raw /", "https://someone:{t}/{t}@example.invalid/lab/{repo}.git"),
    Form("port_like", "in a password with a raw / that starts like a port (digits, then a comma)",
         "https://someone:12,{t}/{t}@example.invalid/lab/{repo}.git"),
    Form("query", "in its query", "https://example.invalid/lab/{repo}.git?access_token={t}"),
    Form("fragment", "in its fragment", "https://example.invalid/lab/{repo}.git#token={t}"),
]
_BY_ID = {f.id: f for f in FORMS}


# ---------------------------------------------------------------------------
# The functions every printed line goes through, and the messages built from a URL
# ---------------------------------------------------------------------------


def _printed(text: object) -> str:
    """``text`` as the terminal gets it: through the filter the reporter and `cli.main` put every line through."""
    from mintd._console import for_terminal

    return for_terminal(str(text))


def _strip_userinfo(url: str) -> str:
    from mintd.errors import strip_userinfo

    return strip_userinfo(f"fatal: unable to access {url} today\nerror: could not reach '{url}': refused")


def _credentials_out(url: str) -> str:
    from mintd._registry_git_ops import _credentials_out as out

    return out(url)


def _shown(url: str) -> str:
    from mintd import config_ops

    return config_ops.shown(url)


def _json_result(url: str) -> str:
    """`--json` output, as the reporter writes it: the payload in one line, the URL closed by a quote."""
    from mintd._console import Reporter

    with contextlib.redirect_stdout(io.StringIO()) as out:
        Reporter(json_mode=True).result({"url": url, "why": f"can't read {url}"})
    return out.getvalue()


def _git_error(url: str) -> str:
    from mintd._registry_git_ops import GitOpError

    return _printed(GitOpError(["git", "clone", "--quiet", url, "registry"], "fatal: repository not found"))


def _git_error_summary(url: str) -> str:
    from mintd._registry_git_ops import GitOpError
    from mintd.check import _git_error_summary as summary

    return _printed(summary(GitOpError(["git", "remote", "set-url", "origin", url], "")))


def _unreachable_hint(url: str) -> str:
    from mintd.errors import unreachable_repo_hint

    return _printed(unreachable_repo_hint(url))


def _fetch_error(url: str) -> str:
    from mintd._producer_git_ops import FetchError

    return _printed(FetchError(FetchError.Reason.UNREACHABLE, url, "a" * 40, "refused"))


def _producer_error(url: str) -> str:
    from mintd.producer import ProducerError

    return _printed(ProducerError(ProducerError.Reason.UNREACHABLE, url, "a" * 40, "refused"))


def _rescue_reasons(url: str) -> str:
    from mintd._import_rescue_ops import _fetch_error_reason
    from mintd._producer_git_ops import FetchError

    return _printed("\n".join(
        part for reason in FetchError.Reason for part in _fetch_error_reason(FetchError(reason, url, "a" * 40), url)
    ))


def _check_summary_line(url: str) -> str:
    from mintd.check import _summary_finding
    from mintd.imports import DataDependency

    dep = DataDependency(source=Path("x.dvc"), kind="dvc_file", producer_repo=url, contract_pin="a" * 40,
                         output_path="data/final", local_path="final")
    return _printed(_summary_finding(dep).message)


def _pin_missing_finding(url: str) -> str:
    from mintd.check import _error_finding_for
    from mintd.producer import ProducerError

    finding = _error_finding_for(Path("x.dvc"), None, ProducerError(ProducerError.Reason.PIN_MISSING, url, "a" * 40))
    return _printed(f"{finding.message}\n{finding.hint or ''}")


def _producer_cache_folder(url: str) -> str:
    """The producer cache keeps each repository's metadata in a folder named after its URL."""
    from mintd.producer import _ProducerCache

    with tempfile.TemporaryDirectory() as tmp:
        _ProducerCache(Path(tmp)).write(url, "a" * 40, b"{}")
        return _files(Path(tmp))


def _init_writes_the_endpoint(url: str) -> str:
    """`init` with a `storage_endpoint` from the config: the files it writes and the remote it hands to dvc."""
    from mintd.init import init_project
    from tests._fakes.init_ops import _FakeInitOps

    ops = _FakeInitOps()
    with tempfile.TemporaryDirectory() as tmp:
        init_project(project_type="data", name="demo", target_dir=Path(tmp), classification="public",
                     bucket="lab-bucket", endpoint=url, ops=ops)
        return f"{ops.remote_add_calls}\n{_files(Path(tmp))}"


# ---------------------------------------------------------------------------
# Commands, run in process on a config and a registry of their own
# ---------------------------------------------------------------------------


class Env(NamedTuple):
    tmp: Path
    monkeypatch: pytest.MonkeyPatch
    capsys: pytest.CaptureFixture[str]
    request: pytest.FixtureRequest

    @property
    def registry(self) -> Path:
        """A bare registry on disk, made when a command first needs one."""
        return self.request.getfixturevalue("remote_registry_empty")

    def configure(self, registry_url: str, *, redirects: dict[str, Path] | None = None) -> Path:
        """A config naming ``registry_url``, and git sent to a local folder for each URL in ``redirects``, as a
        user's own `insteadOf` would. Returns the cache folder."""
        config_dir = self.tmp / "config"
        config_dir.mkdir(exist_ok=True)
        cache = self.tmp / "cache"
        (config_dir / "config.yaml").write_text(
            f"registry_url: {json.dumps(registry_url)}\ncache_dir: {json.dumps(str(cache))}\n", encoding="utf-8")
        self.monkeypatch.setenv("MINTD_CONFIG_DIR", str(config_dir))
        redirects = redirects or {}
        self.monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(redirects)))
        for n, (url, folder) in enumerate(redirects.items()):
            self.monkeypatch.setenv(f"GIT_CONFIG_KEY_{n}", f"url.{folder.as_uri()}.insteadOf")
            self.monkeypatch.setenv(f"GIT_CONFIG_VALUE_{n}", url)
        return cache

    def stub_gh(self) -> None:
        """A `gh` that only fails, first on PATH: no cell's result depends on gh, and none should reach the real one."""
        stubs = self.tmp / "stubs"
        stubs.mkdir()
        (stubs / "gh").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (stubs / "gh").chmod(0o755)
        self.monkeypatch.setenv("PATH", f"{stubs}{os.pathsep}{os.environ['PATH']}")

    def run(self, *argv: str) -> str:
        """What the command printed, on both streams."""
        cli.main(list(argv))
        out = self.capsys.readouterr()
        return out.out + out.err

    def project(self, github_url: str | None = None) -> Path:
        """A committed project holding the minimal metadata.json, with ``github_url`` as its repository."""
        project = self.tmp / "project"
        project.mkdir()
        meta = json.loads(MINIMAL.read_text(encoding="utf-8"))
        if github_url is not None:
            meta["repository"]["github_url"] = github_url
        (project / "metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        _git(["init", "-q", "-b", "main"], cwd=project)
        _git(["add", "-A"], cwd=project)
        _git([*_AS, "commit", "-q", "-m", "project"], cwd=project)
        return project

    def catalog_entry(self, github_url: str) -> Path:
        """The registry gains an entry `demo` whose repository is ``github_url``. Returns a checkout holding it."""
        checkout = self.tmp / "registry-checkout"
        _git(["clone", "-q", str(self.registry), str(checkout)])
        (checkout / "catalog" / "data").mkdir(parents=True, exist_ok=True)
        (checkout / "catalog" / "data" / "demo.yaml").write_text(
            "project:\n  name: demo\n  type: data\n  full_name: data_demo\n"
            "metadata:\n  description: a made-up product\n  tags: []\n"
            "data_products:\n  primary: data/final/\n  outputs:\n  - path: data/final/\n    primary: true\n"
            f"repository:\n  github_url: {json.dumps(github_url)}\n  default_branch: main\n", encoding="utf-8")
        _git(["add", "-A"], cwd=checkout)
        _git([*_AS, "commit", "-q", "-m", "demo"], cwd=checkout)
        _git(["push", "-q", "origin", "main"], cwd=checkout)
        return checkout


def _files(folder: Path) -> str:
    """Every file under ``folder``, path and text, but git's own folder."""
    return "\n".join(
        f"{p}\n{p.read_text(encoding='utf-8', errors='replace')}"
        for p in sorted(folder.rglob("*")) if p.is_file() and ".git" not in p.relative_to(folder).parts
    )


# -- the registry's URL holds the token --


def _verbose_registry_clone_fails(env: Env, form: Form) -> str:
    env.configure(form.url(), redirects={form.url(): env.tmp / "no-registry"})
    return env.run("-v", "data", "clone", "demo")


def _verbose_registry_clone_works(env: Env, form: Form) -> str:
    env.configure(form.url(), redirects={form.url(): env.registry})
    return env.run("-v", "data", "clone", "no-such-product")


def _register_branch_taken(env: Env, form: Form) -> str:
    env.configure(form.url(), redirects={form.url(): env.registry})
    env.stub_gh()
    taken = env.tmp / "taken"
    _git(["clone", "-q", str(env.registry), str(taken)])
    _git(["checkout", "-q", "-b", "register/test_project"], cwd=taken)
    _git([*_AS, "commit", "-q", "--allow-empty", "-m", "an earlier one"], cwd=taken)
    _git(["push", "-q", "origin", "register/test_project"], cwd=taken)
    return env.run("register", str(env.project()))


def _config_show(env: Env, form: Form) -> str:
    env.configure(form.url())
    return env.run("config", "show") + env.run("--json", "config", "show")


def _init_enclave(env: Env, form: Form) -> str:
    env.configure(form.url())
    printed = env.run("init", "enclave", "vault", "--path", str(env.tmp / "made"))
    return printed + _files(env.tmp / "made")


# -- a product's repository URL holds the token --


def _clone_producer_unreachable(env: Env, form: Form) -> str:
    url = form.url("demo")
    env.catalog_entry(url)
    env.configure(str(env.registry), redirects={url: env.tmp / "no-producer"})
    env.monkeypatch.chdir(env.tmp)
    return env.run("-v", "data", "clone", "demo")


def _import_producer_unreachable(env: Env, form: Form) -> str:
    url = form.url("demo")
    env.catalog_entry(url)
    env.configure(str(env.registry), redirects={url: env.tmp / "no-producer"})
    consumer = env.project()
    (consumer / ".dvc").mkdir()
    (consumer / ".dvc" / "config").write_text("", encoding="utf-8")
    env.monkeypatch.chdir(consumer)
    # A --rev makes mintd read the product's repository itself, with git, before dvc is asked to.
    return env.run("-v", "data", "import", "demo", "--rev", "v1") + _files(consumer)


def _rebuild_unreachable(env: Env, form: Form) -> str:
    url = form.url("demo")
    checkout = env.catalog_entry(url)
    env.configure(str(env.registry), redirects={url: env.tmp / "no-producer"})
    return env.run("-v", "registry", "rebuild", "--registry", str(checkout), "--check")


def _register_sends_to_the_registry(env: Env, form: Form) -> str:
    """What `register` prints, and every line it adds to the registry: the catalog is read by the whole lab."""
    env.configure(str(env.registry))
    env.stub_gh()
    printed = env.run("register", str(env.project(form.url("data_test_project"))))
    return printed + _git(["log", "--all", "-p", "--format=%s"], cwd=env.registry)


def _importing_project(env: Env, form: Form) -> Path:
    """A project whose import pointer names the product's repository."""
    env.configure(str(env.registry))
    project = env.project()
    pointer = project / "data" / "imports" / "demo.dvc"
    pointer.parent.mkdir(parents=True)
    pointer.write_text((FIXTURES / "dvc_files" / "standalone_import.dvc").read_text(encoding="utf-8").replace(
        "https://github.com/example-org/demo-map", form.url("demo")), encoding="utf-8")
    return project


def _check_an_import(env: Env, form: Form) -> str:
    project = str(_importing_project(env, form))
    return env.run("-v", "check", project) + env.run("--json", "check", project)


def _list_imports(env: Env, form: Form) -> str:
    env.monkeypatch.chdir(_importing_project(env, form))
    return env.run("data", "list", "--imported") + env.run("--json", "data", "list", "--imported")


def _enclave_add(env: Env, form: Form) -> str:
    """`enclave add` of a product that can't be reached: what it prints, and every file it leaves in the enclave."""
    url = form.url("demo")
    env.catalog_entry(url)
    # A file:// URL: `init enclave` copies the address into quoted YAML, where a Windows path's `\U` can't be read back.
    env.configure(env.registry.as_uri(), redirects={url: env.tmp / "no-producer"})
    env.run("init", "enclave", "vault", "--path", str(env.tmp / "made"))
    enclave = env.tmp / "made" / "enclave_vault"
    env.monkeypatch.chdir(enclave)
    return env.run("-v", "enclave", "add", "demo") + _files(enclave)


class Sink(NamedTuple):
    """A path a URL can come out of. ``leaks`` names the forms whose token it shows on main."""

    what: str  # reads after "… shows a token held …" in an xfail's reason
    run: Callable[..., str]
    leaks: str = ""
    silent: str = ""  # why this path names no URL on main, for a path kept as a placeholder


ALL = "password user at hash slash port_like query fragment"

PURE = [
    Sink("the last-step filter over free text", _strip_userinfo, "at hash slash port_like query fragment"),
    Sink("a URL value with its credentials taken out", _credentials_out, "slash port_like query fragment"),
    Sink("a config value as shown", _shown, "slash port_like query fragment"),
    Sink("--json output", _json_result, "at hash slash port_like query fragment"),
    Sink("a failed git command's error", _git_error, "slash port_like query fragment"),
    Sink("check's line for a git command that failed silently", _git_error_summary, "slash port_like query fragment"),
    Sink("the hint for a producer that can't be reached", _unreachable_hint, "slash port_like query fragment"),
    Sink("a failed producer fetch's error", _fetch_error, "slash port_like query fragment"),
    Sink("a producer error", _producer_error, "slash port_like query fragment"),
    Sink("the import rescue's reasons and hints", _rescue_reasons, "slash port_like query fragment"),
    Sink("check's line for an import", _check_summary_line, "slash port_like query fragment"),
    Sink("check's finding for a pin that's gone", _pin_missing_finding, "slash port_like query fragment"),
    Sink("the producer cache's folder name", _producer_cache_folder, ALL),
    Sink("init, in the files it writes and the remote it gives dvc", _init_writes_the_endpoint, ALL),
]

COMMANDS = [
    Sink("-v on a registry clone that fails", _verbose_registry_clone_fails, "slash port_like query fragment"),
    Sink("-v on a registry clone that works", _verbose_registry_clone_works, "slash port_like query fragment"),
    Sink("register's hint when the branch is taken", _register_branch_taken,
         silent="the hint names no URL today; the cells are here for the day it names the registry"),
    Sink("config show", _config_show, "slash port_like query fragment"),
    Sink("init enclave, in what it prints and writes", _init_enclave, "slash port_like query fragment"),
    Sink("data clone of a product that can't be reached", _clone_producer_unreachable,
         "slash port_like query fragment"),
    Sink("data import of a product that can't be reached", _import_producer_unreachable,
         "slash port_like query fragment"),
    Sink("registry rebuild on a product that can't be reached", _rebuild_unreachable, "slash port_like query fragment"),
    Sink("register, in what it prints or sends to the registry", _register_sends_to_the_registry,
         ALL),
    Sink("check's line for an import, plain and --json", _check_an_import, "slash port_like query fragment"),
    Sink("enclave add of a product that can't be reached", _enclave_add, "slash port_like query fragment"),
    Sink("data list --imported, plain and --json", _list_imports, "at hash slash port_like query fragment"),
]


def _cells(sinks: list[Sink], forms: list[Form]) -> list[object]:
    cells: list[object] = []
    for sink in sinks:
        leaks = sink.leaks.split()
        assert set(leaks) <= set(_BY_ID), sink
        for form in forms:
            marks = [pytest.mark.xfail(strict=True, reason=f"{sink.what} shows a token held in a URL {form.where}")
                     ] if form.id in leaks else []
            cells.append(pytest.param(sink, form, id=f"{sink.run.__name__.strip('_')}-{form.id}", marks=marks))
    return cells


def _token_lines(token: str, out: str) -> str:
    """The lines of ``out`` holding any 12 characters of ``token``: a token cut short is still a token shown."""
    runs = {token[i:i + 12] for i in range(len(token) - 11)}
    return "\n".join(line for line in out.splitlines() if any(run in line for run in runs))


def _check(sink: Sink, form: Form, out: str) -> None:
    assert not _token_lines(form.token, out), _token_lines(form.token, out)
    assert "Traceback" not in out, out
    assert sink.silent or "example.invalid" in out, f"the URL never reached this path:\n{out}"


@pytest.mark.parametrize(("sink", "form"), _cells(PURE, FORMS))
def test_no_function_that_prints_or_writes_a_url_shows_its_token(sink: Sink, form: Form) -> None:
    _check(sink, form, sink.run(form.url()))


@pytest.mark.parametrize(("sink", "form"), _cells(COMMANDS, FORMS))
def test_no_command_prints_or_writes_a_urls_token(
    sink: Sink, form: Form, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    request: pytest.FixtureRequest,
) -> None:
    _check(sink, form, sink.run(Env(tmp_path, monkeypatch, capsys, request), form))


def test_a_token_taken_out_of_registry_url_leaves_the_registry_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], request: pytest.FixtureRequest,
) -> None:
    """A token is retired by giving `registry_url` a new one. git keeps the clone's URL in the clone's own config, so
    the next command has to put the new URL there: the new token is the one in use, and the old one is gone."""
    env = Env(tmp_path, monkeypatch, capsys, request)
    old, new = _BY_ID["password"].url(), _BY_ID["user"].url()
    redirects = {old: env.registry, new: env.registry}
    cache = env.configure(old, redirects=redirects)
    assert "synced" in env.run("registry", "sync")

    env.configure(new, redirects=redirects)
    assert "synced" in env.run("registry", "sync")

    assert _git(["config", "--get", "remote.origin.url"], cwd=cache / "registry").strip() == new
    assert _BY_ID["password"].token not in (cache / "registry" / ".git" / "config").read_text(encoding="utf-8")
