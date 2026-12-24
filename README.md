# mintd

mintd is a command-line tool for sharing datasets between research projects.
One project publishes a cleaned dataset as a **data product**; other projects
import it at a pinned git commit, so every analysis records exactly which
version it ran on. mintd drives **git** for code and metadata and **DVC** for
the data, which lives on S3, and keeps a **catalog** of every product.

> Status: under active development, and in day-to-day use in the lab.

## Concepts in one minute

- **Producer**: a project that publishes a data product. It owns its
  `metadata.json` and its data on S3.
- **Consumer**: a project that imports another project's data product at a
  specific producer commit, so its analysis can be rerun.
- **Catalog** (the registry): a git repo holding every producer's
  `metadata.json`, so consumers find products without searching S3.
- **Pin**: the producer commit a consumer imported at, recorded in its own
  `.dvc` files. It moves only when you run `mintd import <name> --bump`.
- **Project types**: `data`, `code`, `project` and `enclave` (`mintd init --help`).

[`vocab.md`](vocab.md) has the long version of each.

## Install

macOS / Linux:

```bash
curl -fsSL https://github.com/Health-Care-Affordability-Lab/mintd/releases/latest/download/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://github.com/Health-Care-Affordability-Lab/mintd/releases/latest/download/install.ps1 | iex
```

This installs the newest release with its own `dvc`. The scripts
install `uv` 0.13.9 if it is missing, then mintd on its own Python, with
`uv tool install --python 3.13 --with-executables-from dvc`. Run the same line
again to update (`uv tool upgrade mintd` doesn't apply). For one particular
release, put `releases/download/vX.Y.Z/` in place of `releases/latest/download/`.
`mintd --version` shows it worked, and says when a newer release is out.
The install also adds `mx`, short for `mintd`: `mx data pull` is `mintd data pull`.
[`RELEASING.md`](RELEASING.md) says what the install line checks.

## First-time setup

mintd reaches GitHub through [gh](https://cli.github.com) only. Log in, and let
git use gh for GitHub:

```bash
gh auth login
gh auth setup-git
```

If your clones use SSH (`git@github.com:` or `ssh://git@github.com/`), point
them at https once:

```bash
git config --global --add url."https://github.com/".insteadOf git@github.com:
git config --global --add url."https://github.com/".insteadOf ssh://git@github.com/
```

Then point mintd at your lab's catalog and S3 storage:

```bash
mintd config setup      # asks for each setting, and offers to save your S3 keys
mintd config validate   # checks the config, your credentials and that the bucket answers
```

The config lives at `~/.config/mintd/config.yaml`. Knobs include
`registry_url`, `storage_bucket_prefix`, `storage_endpoint` and `timeouts`.

`mintd config setup` offers to save your S3 keys in a `[mintd]` profile in
`~/.aws/credentials`; they never go in the config. vocab.md's Config entry lists
every setting, and what `config validate` can't check.

## Example: produce a dataset

```bash
# Scaffold a data project. It asks how the data is classified: labonly, public or licensed.
mintd init data my-cleaned-survey
cd data_my-cleaned-survey

# A Python environment for the pipeline (uv comes with mintd's installer):
uv venv
uv pip install --python .venv -r requirements.txt

# Fill in metadata.json (below), put the source files in data/raw/, and build data/final/:
uv run --python .venv dvc repro

# Commit what dvc repro and the default Python scaffold wrote, by path (--lang r
# or stata writes other files in place of requirements.txt). `git add -A` would
# also take any data file outside data/, which .gitignore doesn't cover.
git status
git add .gitignore .dvcignore .dvc README.md requirements.txt metadata.json dvc.yaml dvc_vars.yaml dvc.lock code schemas
git commit -m "Produce the cleaned survey"
# First time only: create the GitHub repo metadata.json names (repository.github_url), then
# git remote add origin <that url> && git push -u origin main

# Upload the data, then commit and push its pointer files:
mintd data push

# Check metadata.json, that importers can get every declared output, and that S3 holds every pinned version:
mintd check

# Add the product to the catalog once (this opens a PR); later, set a version (it pushes a branch to merge):
mintd register
mintd release
```

The commit takes `schemas/v1/schema.json`, which lists the data's column names
and types so the catalog can show them: check they're real names, not a first
row of data.

### What metadata.json needs

Fill in `metadata.description`, `ownership.team` and `ownership.maintainers`,
and declare each output as a `data_products.outputs[]` entry by hand, since
nothing derives them from DVC:

```json
{
  "data_products": {
    "primary": "data/final/",
    "outputs": [
      {"path": "data/final/", "description": "Survey responses, one row per respondent", "primary": true}
    ]
  }
}
```

`data_products.primary` must equal one output's `path` exactly (`data/final`
doesn't match `data/final/`); it is what `mintd import <name>` brings.
vocab.md's `Owner` entry says who writes each of the other fields.

## Example: consume someone else's dataset

**Bring a product's data into your project** with `mintd import`. It lands
under `data/imports/<full_name>/`, beside a `.dvc` file that pins the producer
commit it came from (`--rev`; default: the producer's HEAD).

| Command | Brings |
|---|---|
| `mintd import <name>` | the primary output |
| `mintd import <name> --path <path>` | only that dataset or folder, declared as an output or not (repeatable) |
| `mintd import <name> --all` | everything the product's DVC tracks, raw and intermediate data included |

**Get a product's whole project, its code and primary output, to read** with
`mintd clone`. A data product's clone lands in `./data_<name>/`. To rerun its
pipeline (`dvc repro`), which needs the raw and intermediate data too, clone
with `--all`, or run `mintd data pull` in the clone.

| Command | Brings |
|---|---|
| `mintd clone <name>` | a full git clone of the producer's repo, with its primary output pulled |
| `mintd clone <name> --all` | the same clone, with everything DVC tracks pulled, raw and intermediate data included |

`mintd data import` and `mintd data clone` are the same commands.

```bash
mintd data list                          # what the catalog holds
mintd import my-cleaned-survey           # its primary output, pinned
mintd check --upgrades                   # has anything you import moved?
mintd import my-cleaned-survey --bump    # move the pin when you're ready
```

## Enclaves, and files that aren't data products

- **Enclave**, for data that must reach an air-gapped machine: outside it,
  `mintd init enclave`, then `mintd enclave add`, `pull` and `package` build a
  transfer archive; inside, the archive's own `land.py` puts the data in place
  with nothing but Python. vocab.md's Enclave section has the details.
- **Files that aren't data products**: `mintd cache push|pull|ls` keeps
  untracked project files on the project's S3 prefix, durable but not pinned,
  and `mintd share put|get` hands one file to someone. Versioned, citable
  outputs go through `mintd data push`. vocab.md's File lanes entry has the
  details.

## Command reference

```
mintd init     {data|code|project|enclave} NAME   Scaffold a new project
mintd import   NAME [--all | --path P…] [--rev R] Bring a product's primary output into this project, pinned
mintd clone    NAME [--all | --path P…] [--rev R] Get a product's whole project in its own folder
mintd check    [path] [--upgrades] [--remote | --local]
                                                  Validate metadata, output delivery and, on S3, every pinned version;
                                                  without S3 access it notes so, --remote fails, --local skips S3
mintd data     import|clone|pull|push|add|verify|remove|schema|list|ls
mintd cache    push|pull|ls                        Durable file cache for untracked repo files
mintd share    put|get                             Ephemeral per-user file handoff
mintd enclave  add|remove|bump|pull|package|verify|list   package: incremental, --resend re-ships
mintd register [path]                             Add this project to the catalog (opens a pull request)
mintd registry status|sync|rebuild                Catalog operations; rebuild: each entry from its product
mintd release  [patch|minor|major|X.Y.Z] [--dry-run]   Set a version on a branch, push it, print the PR link
mintd config   show|setup|validate
```

Global flags worth knowing:

- `-v` — also show debug lines.
- `-q` — hide info lines and progress; warnings, errors and results still show.
- `--json` — machine-readable output on read-side commands.
- `--no-color` — disable color (also respects `NO_COLOR`).

Every subcommand has `--help`.

### Coming from mintd v0.18.0

These v0.18.0 commands are gone or do something else now. What to run instead:

- Four old names still run in v0.20.0, each with one warning on stderr, and
  stop in v0.21.0: `clone --primary`, `check --all`, `check --staged` and
  `registry update`.
- `mintd clone NAME --primary` (the same under `mintd data clone`): drop
  `--primary`. A plain clone now brings the primary output, and `--all` brings
  what a plain v0.18.0 clone did, every tracked output.
- `mintd check --all`: drop `--all`. Check covers every output dvc pushes.
- `mintd check --staged`: run `mintd check` before you commit.
- `mintd import NAME --all` now brings everything the product's DVC tracks, raw
  and intermediate data included. For declared outputs only, name each with
  `--path`; `--all` and `--path` can't be combined.
- `mintd import NAME --force` over a `.dvc` that isn't this import (another
  product's import, this product's import of another output, or data added
  with `dvc add`): refused now, with or without `--force`. The message names
  what is there and what to run.
- `mintd publish` and `mintd registry update`: push the data with
  `mintd data push` and merge to the default branch, and the registry's catalog
  job updates the entry. `mintd release` sets a numbered version on a branch you
  merge. `publish`'s `-y` and `-m` have no replacement: release asks nothing, and
  its commit message is always `release vX.Y.Z`. `mintd registry update`
  warns that the catalog job does this and exits 0. `mintd publish` stops with
  an error naming what to run.
- `mintd registry register [path]`: run `mintd register [path]`.
- A version's `v<version>` tag: `mintd release` makes none, so pin an import to
  a version by its full commit (`mintd import NAME --rev COMMIT`), as the
  catalog's `source.version_commit` records it; a short commit isn't found.
  `mintd clone --rev` takes a branch or tag only. Tags from older releases
  still work.
- `mintd check --remote --all`: still runs, and `--all` changes nothing. Plain
  `mintd check` asks S3 already; `--remote` fails when S3 can't be asked.
- `mintd data pull --dvc-arg`: only `-v`, `-j N` and `-r NAME` reach dvc, and
  anything else, `--force` included, is refused.
- A relative `cache_dir` in the config (`cache_dir: mintd-cache`): refused now.
  Write an absolute path or one starting with `~`; `$HOME` and other variables
  in it are expanded.
- `mintd update metadata` and `mintd config setup --migrate-v1`: this mintd
  doesn't migrate v1. Each prints the `uvx` line that runs mintd 0.18.0 once to
  do it.

### `--json` output contract

Unversioned — payloads carry no `schema_version`, and a breaking change needs
a documented deprecation. Numbers are JSON numbers (`elapsed_s: 14.3`, not
`"14.3"`), missing values are explicit `null` rather than `""` or an omitted
key, and arrays are always present, possibly empty, never null.

- `data list` — array of entries sorted by `project_type`, then `name`;
  each has `name`, `project_type`, `description` (str or null).
- `data list --imported` — array of entries; each has `name` (its folder
  under `data/imports/` less the `data_` or `prj_` prefix, else its producer
  repository's name less the same prefix), `landed` (where it landed),
  `local_path`, `producer_repo`, `contract_pin`, `output_path`.
- `clone` / `data clone` — object: `dest` (absolute), `primary` (str or null),
  `elapsed_s` (two decimals), `files`, `bytes`, `rev` (str or null),
  `remote_bucket` (str or null).

## Where to look next

- [`vocab.md`](vocab.md): what each term means, and how each command behaves
  at the edges.
- `mintd <command> --help`: every flag, always current.
- Lab members: the lab handbook walks through setup and each workflow, step by
  step.

## Development

```bash
uv sync --locked --extra dev
uv run ruff check src tests scripts
uv run ruff check src --ignore-noqa --select TID251,TID253
uv run mypy src/mintd
uv run pytest -q -n auto
```

These are CI's commands, in its order (`.github/workflows/test.yml`); `--locked` stops
when `uv.lock` is out of date with `pyproject.toml`.

Conventions:

- A design decision and its reasons live in the pull request that makes it,
  and in the docstring of the code it shapes — not in a separate log.
- `README.md` and `vocab.md` describe the code as it is today. A change that
  adds, renames or removes a command, flag or term updates them in the same
  PR; `tests/test_docs.py` checks both against the code.
- A known, unfixed defect is a `pytest.mark.xfail(strict=True)` test whose
  docstring is the spec. `grep -rn 'strict=True' tests/` lists them, and one
  that starts passing turns CI red, so the list cannot go stale.
- A test file whose every test builds a real git and DVC project is marked
  `pytestmark = pytest.mark.journey`. `uv run pytest -q -n auto -m 'not journey'`
  skips those files for a fast local loop; CI runs every test.
- Plans live in pull request descriptions.
- `notes/` is gitignored scratch. Nothing tracked may reference it —
  `tests/test_docs.py` enforces that.
