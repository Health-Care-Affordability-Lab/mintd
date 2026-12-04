# vocab

The shared language of mintd. Read this first if a term in the code or commit messages is unfamiliar. New concepts go in here as they land.

Each entry is **definition → why it exists**. If a term has a stronger meaning than ordinary English would suggest, that's where the "why" lives. An entry with no "why" is one the code gives no reason for.

---

## Core roles: Producer and Consumer

Most other terms make sense only against one split: **who originated a piece of data, and who depends on it**. These are roles, not project types. A `data_` project that imports another `data_`'s outputs to derive its own is both, and `check_project` gives every project a producer section and a consumer section. In code the split is `CheckFinding.section` (`producer`, `consumer` or `environment`), set by which artifact a finding reads; `environment` is declared but nothing emits it.

### Producer

A project whose `metadata.json` and DVC-tracked outputs other projects depend on. Any project type can be registered and released. The producer owns:

- Its own `metadata.json` (validated by `Metadata`, below).
- The data products themselves: DVC-tracked files at the paths declared in `data_products.outputs[].path`, each a relative posix path inside the repo (`Metadata` refuses an absolute or drive path, `..`, a backslash, an empty path or a leading `-`). `data_products.primary` names one of them and is required only when `project.type` is `data`. It must equal that output's `path` character for character (`data/final` doesn't match `data/final/`), and it is what `mintd import <name>` brings. Each `outputs[]` entry needs `path`, `description` and `primary` (true or false), though mintd reads nothing from `outputs[].primary`: `data_products.primary` decides. `last_published` may be left out: it reads as empty, and nothing writes it now.
- Its catalog entry (see Catalog projection), added once by `mintd register` as a registry PR. From then on the registry's catalog job (`mintd registry rebuild`) keeps it up to date from the product's default branch.

The catalog keys a producer by `project.name`; consumers use that name on the CLI and in an enclave's `approved_products[].repo`. `project.full_name` names the folder its imports land in. A consumer's `.dvc` pointer records the producer's git URL, not its name. Producer findings read the project's own `metadata.json`, `.dvc/config`, DVC pointers, `dvc.yaml` and `dvc.lock`.

Why: the producer section of `mintd check` is what a project owner is responsible for getting right before registering or releasing.

### Consumer

A project that **depends on** another project's data products. Its dependency list is what DVC already records: `.dvc` files under `data/imports/` (written by `mintd import`, the same command as `mintd data import`, which runs `dvc import`) and `dvc.lock` stage deps that carry a `repo:` block. `scan_imports` reads both. An enclave project also records subscriptions in `enclave_manifest.yaml`. Under `--upgrades`, consumer findings compare these against the producer at the pin and at `HEAD`; plain `check` reports each import (and refuses an empty pin) without reading the producer. Producers can keep changing; consumers see a stable view until they explicitly bump the pin (`mintd import <name> --bump`, `mintd enclave bump`). `mintd check --upgrades` reads the producer at `HEAD`, but only to compare.

Why: the consumer section of `mintd check` is what a project owner is responsible for keeping current as upstreams move.

### Producer↔consumer contract (two layers of authority)

- **Catalog**: how a consumer turns a name into a producer. Consumers read `repository.github_url` (required; one starting with `-` is refused before any git or dvc runs, in `_registry_git_ops.urls_git_uses`, which every git seam's access check calls first, since git would read it as an option; so is one on git's `fd::` transport, which git would wait on until the call's timeout; `push_to` and `remote_default_branch` refuse such a remote name the same way), `project.type` (where `data clone` puts the repo), `project.full_name` (the import folder) and `data_products` (default path selection for `data import` and `data clone`). Consumer code never reads `ownership.*` or `governance.*`. `mintd data ls` reads the entry's `storage` block to list S3 objects.
- **Producer at a pinned commit**: `ProducerView`, read only for `data_products` (primary and outputs). Drift compares the producer's DVC pointer md5 at the pin and at `HEAD`, not its metadata. The storage location for fetching comes from the producer's `.dvc/config` at the pin, read by DVC itself and by the import-rescue lane; no consumer reads `storage.*` from metadata at the pin.

`data import`, `data clone`, `enclave add`/`pull`/`bump` and the enclave-manifest checks find the producer through the catalog. `data import --bump` and the `.dvc`-lane checks use the git URL recorded in the `.dvc` file, so an import on disk stays bumpable after its catalog entry is gone.

Why: the catalog is canonical for identity and the producer-at-pin for pipeline correctness. The catalog also carries the latest release (`status.*`), which a rebuild derives from the product's `mint.version` and the marker `mintd release` writes beside it.

---

## Metadata and validation

### `Metadata` ([src/mintd/model.py](src/mintd/model.py))

The typed Pydantic representation of a project's `metadata.json`. `Metadata` is **one class**, not a discriminated union by `project.type`: every field is shared across the four types (`data`, `code`, `project`, `enclave`), `schema_version` must be `"2.0"`, `storage` is optional and `data_products` defaults to empty. The optional `schema` key (`SchemaRef`, attribute `schema_`) names where the product's column schema is committed: `location` is a repo-relative path, and other keys (`standard`, `version`) pass through. `mintd init data` writes `schemas/v1/schema.json`, which `dvc.yaml` keeps `cache: false` so git holds it. It lists column names and types, not data, so the lab catalog can show them; check its names are real ones, not a first row of data, before committing it. Every dump writes the key as `schema` (`serialize_by_alias`), and leaves it out, never `null`, when it is unset. The top level is `extra="allow"`, so unknown top-level keys parse; sub-models silently drop unknown keys. `project.type` still changes behaviour: only `data` must declare `data_products.primary`, and the catalog files each entry under `catalog/<type>/`.

Reading has no single seam. `Metadata.from_json_file(path)` is used by a catalog rebuild and by `check`'s output reader; elsewhere `check`, the registry verbs and `ProducerView` call `model_validate_json` on bytes they read themselves, and some sites read the file as a plain dict. Writers emit `model_dump_json(by_alias=True, exclude_none=False, indent=2)`, except `mintd release`, which sets `mint.version` and `status.last_published_version` in the raw JSON and writes the rest back as it read it.

Why release edits the raw JSON: because sub-models drop unknown keys, writing a model dump back would permanently delete keys a user added (e.g. `ownership.slack`).

### `Owner` (enum) and `field_metadata`

Names the **role expected to write** a given field, attached to every `Metadata` field as `Annotated[T, Owner.X]`:

- `USER`: humans edit it (`metadata.*`, `ownership.*`, `status.state`).
- `MINTD`: written by `mintd init` or `mintd release` (which sets `mint.version`). Covers `schema_version`, `mint.*`, `project.created_at`, `project.created_by` and `schema_.location`.
- `PIPELINE`: the declared outputs, `data_products.primary` and each output's `path`, `description` and `primary`. Nothing derives them from DVC, so they're edited by hand.
- `REGISTRY`: the catalog registry's, set when a product joins and changed only by a reviewed registry change: `project.name`, `project.type` and `project.full_name`, and all of `repository.*`, `access_control.*`, `storage.*` and `governance.*`. Also `status.last_updated` and `status.last_published_version`, which a catalog rebuild derives from the product's commit and from its `mint.version` once `mintd release` has marked it (the product's own `status.last_published_version` is that marker, and the rebuild never copies it), and `outputs[].last_published`, which nothing writes any more. A catalog rebuild copies only USER and PIPELINE leaves.

`field_metadata(model_class, "dotted.path")` → `Owner` walks a dotted path (e.g. `"storage.dvc.remote_name"`) through nested models, unwrapping `Optional[...]` and `list[...]`, and raises `KeyError` for an unknown segment, a non-model intermediate, or a leaf with no Owner. It is Owner's only reader, and only tests call it: Owner is documentation, not enforcement, and no `mintd check` finding looks at it.

Why: it tells someone reading the model what to expect of a field's lifecycle.

### `CheckFinding` and finding `kind` ([src/mintd/check.py](src/mintd/check.py))

The shape of every validation result: a frozen dataclass with `severity` (`error` / `warning` / `info`), `section`, `message`, `field_path`, `source` (the file it came from), `kind` and `hint` (a repair suggestion). `mintd check --json` prints all seven fields per finding. Any error makes `mintd check` exit 1 and blocks `mintd register`. `mintd release` refuses on any error `mintd check --remote --all` reports. Warnings and infos never change the exit code.

`kind` is the machine-readable discriminator. Producer kinds: `metadata_missing`, `metadata_invalid`, `storage_<state>`, `data_products_primary_missing` / `_mismatch`, `data_products_output_<state>`, `dvc_state_unreadable`, `repository_github_url_missing`. Consumer kinds: `drift`, `drift_unknown`, `up_to_date`, `unreachable`, `schema_too_old`, `pin_missing`, `metadata_missing`, `metadata_invalid`, `invalid_manifest`, `catalog_unresolved`, `dvc_state_unreadable`. Summary info findings have kind `None`. Both bump verbs act on kind alone: `up_to_date` does nothing, `drift` re-pins, anything else (including `None`) raises `BumpBlocked`, except that `data import --bump` also re-pins a `schema_too_old` import when the producer's `HEAD` reads.

Why `kind`: `message` is only human text. Hint and exit-code dispatch both read `kind`, so no caller parses messages.

### `check_project(path, *, upgrades=False, remote=False, all_outs=False, ...)` → `list[CheckFinding]`

The unified validation entry point, used by `mintd check`, `register`, `release` (with `remote=True` and `all_outs=True`), a catalog rebuild and both bump verbs. Takes a **project directory**. An empty list means clean, but a healthy consumer still gets one info finding per import.

- Producer section: `metadata.json` missing, malformed or not a JSON object (check stops there); one `metadata_invalid` per Pydantic error; storage drift (runs even if validation failed); then, for valid metadata, the primary, `repository.github_url`, and each file in HEAD's git tree, what a clone checks out, that a Windows clone can't (`windows_name_refused`, an error, for a name with `<>:"\|?*` or a control character, ending in a dot or space, or a device name such as `CON`, `nul.txt`, `aux .txt`, `COM¹` or `CONIN$`, though not `COM0` or `LPT0`, which Microsoft doesn't list; `windows_path_long`, a warning, for a path over 240 characters in a clone at `C:\Users\x\<full name>\`, counted from the repository's root, so the folders above a project count and are checked; nothing before the first commit); and, when `.dvc/` exists, unreadable DVC files, a root `dvc.lock` dep recorded with no hash (`dvc_lock_dep_unhashed`, a warning), a `dvc.yaml` dep holding files git ignores and DVC doesn't track (`pipeline_input_untracked`, a warning, also for a dep outside the project; `pipeline_input_unchecked`, a warning, for what it can't read: a nested `dvc.yaml` or `dvc.lock`, a templated dep, git failing), and the delivery gate.
- `remote=True` (`mintd check` and `release`, both with `all_outs`): `_check_remote` asks S3, read-only, whether every pinned file version the working tree and HEAD record is there. The remote is read through `_push_verify.pinned_remote`, push's own test, which reads `version_aware` as dvc does (`_storage_state.remote_is_version_aware`: quotes stripped, and a `worktree = true` remote is version-aware; a `version_aware` or `worktree` dvc reads as neither true nor false, or `version_aware = false` on a worktree remote, is refused, naming the file it is in, and not said again when the offline check already said it): not a version-aware S3 remote is `remote_not_checked` (info); a remote with its own keys, or an out with a remote of its own, is a `remote_unreadable` error, as push refuses both. HEAD covers every `.dvc` file it tracks outside a subrepo, including one deleted from the working tree; no `.gitignore` hides one, as git never ignores a tracked file (the hint for one `.gitignore` excludes says to stop ignoring it or `git rm` it, as push skips it). That covers the declared outputs' publishable outs, or all of them with `all_outs`, as the identity DVC pushes with (the remote's profile, then mintd's `aws_profile`). It probes through `prove_pins`, with no memo, once per pin and recorded md5, so each tree is judged by its own bytes. The findings are `remote_pin_missing`, `remote_pin_wrong_bytes` and `remote_pin_unpinned` as errors; `remote_unchecked` as an error where S3 gave no clear answer (a pin with no verdict is unproven, never fine), and `remote_multipart_unchecked`, a warning, for a multipart upload the cache can't prove (the pin's version ID fixes the object, so `mintd release` lets it through); and, per pin (`_ask_s3`, through `probe_versions(per_pin=True)`), a 403 (`refused`; also how S3 answers a missing file to an identity that can't list the bucket) or no answer (`unanswered`) is a `remote_unchecked` error, so every answer S3 did give is reported. Only when every request was refused, or none was answered, is it one `remote_unreadable` error, as no credentials or a missing profile are; a refused pin among unanswered ones is S3 answering, and is named. Push keeps `probe_versions`' default, where a 403 raises for the whole call. Check's client asks once (`create_client(ask_once=True)`: 5 s to connect or for a reply, no botocore retry), a connection error isn't retried, and the first round of requests goes out alone and, when none of it had an answer, the rest aren't sent, so a computer with no network is told in about one connect timeout. An entry with no version ID is left to the offline unpinned finding where that covers it, a declared out in the working tree. Otherwise it is a `remote_pin_unpinned` error: at HEAD, which nothing offline reads, when the working tree's copy of the file has its ID (a committed `dvc commit -f`, the working tree since re-pinned; also for a folder out written back as a bare tree hash); and with `all_outs`, for an undeclared out in either tree. So nothing is reported twice. A HEAD pointer dvc couldn't read is a `dvc_state_unreadable` error. A file the pin readers refuse in either tree (a file list naming a path twice, in a pointer or in a lock with no `dvc.yaml` beside it) leaves that tree's pins unread: a `remote_unchecked` error naming the file. Only the root `dvc.lock` is read, as push verification reads it; a nested one, in either tree, is a `remote_unchecked` warning naming it. Git is read relative to the project (`HEAD:./<path>`, `ls-tree` from the project), so a project below its repository's root reads the same; before the first commit only the working tree is checked (`has_commit`: a branch with no ref at all), and any other git failure, a broken HEAD ref included, raises. `_handle_check` asks S3 unless `--local`. Without `--remote` it drops `remote_not_checked` and turns a `remote_unreadable` (no credentials, a missing profile, every request refused, none answered) or a git failure into one `remote_not_checked` info note, with the error's hint, so the local result stands; `--remote` keeps them as errors, and any other pin refused or unanswered is an error either way. `--all` is a hidden no-op through v0.19.x.
- `check_staged(path)` (`mintd check --staged`, offline): refuses (`staged_drops_version_ids`) a commit whose staged `.dvc` files or root `dvc.lock` drop S3 version IDs from files whose md5 it leaves unchanged, as `dvc commit -f <stage>` does to a stage's folder out. It compares against HEAD's copies of every pointer the commit changes, deleted ones included, and HEAD's root `dvc.lock` whenever a pointer changes (an out can move from an unchanged lock into a new `.dvc` file), each tree read with its own `dvc.yaml` (HEAD's only beside a lock HEAD has) through `publishable_scope`. A file is matched by its S3 identity, its path, so renaming the pointer or the stage, or moving an out between a `.dvc` file and a stage, still compares. Its ID is dropped only when no staged entry for the same bytes at that key still records one, since two pointers can record one key. A folder out written back as a bare `.dir` md5 whose tree isn't in the local cache is compared by the tree hash of HEAD's file list. A changed md5, added IDs, a removed out or pointer, a new file and the first commit pass, and so do this project's readable pointers on a remote that isn't version-aware (`pinned_remote`: nothing is pinned there). HEAD's copies are read only when the commit records a file with no ID (otherwise it drops none, whatever they say), and screened first: one dvc couldn't read is `staged_unchecked`, since read as no outs it would hide every ID it records. A file the pin readers refuse past the screens (a file list naming a path twice in a lock with no `dvc.yaml` beside it) is `staged_unchecked` too, in either tree. The remote's own refusals (its own keys, an out with its own remote) are `staged_unchecked`. The index is read relative to the project (`git diff --cached --relative`, `:./<path>`), so a project below its repository's root reads the same and another project's staged pointers elsewhere in the repository are not its business. Staged pointers it doesn't read are `staged_unchecked`, naming them: a subrepo's (another DVC project inside this one, whatever this project's remote is), an error; and a nested `dvc.lock` the commit changes or deletes, a warning, as in `--remote`, since re-running a nested pipeline is everyday work. A nested lock's pins are named but not checked. When git can't read the repository the command fails rather than pass; and a staged pointer dvc couldn't read (`_unreadable_dvc_files`, which parses as dvc does, so a duplicated key counts, and runs before the remote is read) is `dvc_state_unreadable`. `read12` reads an impossible date (ruamel's bare `ValueError`) as unparseable, as it does any YAML error, for every caller. The path need not be the project's root: the project is found as dvc finds it, at the nearest folder up from the path that holds `.dvc/`, never past the repository's top level (found by its `.git`), so `proj/code` checks `proj`. With no DVC project there, the whole commit's staged list is read: a staged `.dvc` or `dvc.lock` is `staged_unchecked`, naming them; none means nothing to check (an enclave repo). A missing path, or one outside a git repository, is `staged_unchecked` before any git call. `--staged` takes neither `--all` nor `--upgrades`. The scratch trees are written by `_atomic.write_tree`, which writes git's bytes back as they were, so a pointer that isn't UTF-8 is named rather than a traceback. No hook runs it: run it before committing.
- Consumer section: every import from `scan_imports` plus `enclave_manifest.yaml` subscriptions. An empty pin, or one that isn't a plain rev (`_producer_git_ops.is_plain_rev`: a leading `-`, which git would read as an option, a `:`, a space or a control character), is always a `pin_missing` error, read from its `.dvc` file or manifest row before any git runs; every producer git call (`_producer_git_ops._run`) refuses such a pin too, and `dvc import` (`SubprocessDvcOps.import_`, `DvcImportRevRefused`) such a rev, since its `--rev` takes an optional value and dvc would read a leading `-` as a flag of its own. Without `upgrades` no producer is read: the `.dvc` lane is fully offline, but the enclave-manifest lane still resolves each approved product through the catalog, which refreshes the registry clone. With `upgrades` it resolves each producer at the pin and at `HEAD` and reports drift or the producer error.

Why: other modules query `check_project` instead of re-implementing checks.

### Storage drift (`StorageState` / `inspect_storage`)

A pure classifier comparing the `metadata.json` `storage` block with the `.dvc/config` remote: `fresh` (neither present), `partial_meta_only`, `partial_dvc_only`, `bucket_empty`, `name_mismatch`, `url_mismatch`, `initialized`. Anything other than `fresh` or `initialized` is an error `storage drift detected: <state>` with a repair hint. A committed remote's `version_aware` or `worktree` that dvc refuses is a `dvc_state_unreadable` error: on any remote, one dvc reads as neither true nor false (a trailing comma, `true,`, makes it a list, which dvc refuses too); on the default remote, `version_aware = false` beside `worktree = true`, which dvc refuses when it opens the remote. That is reported (`dvc_refused`) instead, never read as version-aware: a clone carries only `.dvc/config`, so it is refused even where `.dvc/config.local` overrides it.

Why it runs even when validation failed: drift is independent of metadata-schema validity.

### Delivery gate (`Delivery` / `DeliveryState`)

`_dvc_state.delivery` answers, offline from a tree's pointers and `dvc.lock`, whether `mintd import <name> --path <path>` would land bytes. States: `pinned`, `via_parent` (under a pinned `.dir` out), `untracked`, `not_pullable` (only `cache: false` or `dvc import` outs), `unpinned` / `partial` (on a version-aware remote, no / some files carry an S3 version ID), `missing_from_manifest`. Only `pinned` and `via_parent` are deliverable. `check` runs it on the primary and every `outputs[].path` and emits one `data_products_output_<state>` error per undeliverable path (`partial` reports as `unpinned`). When an import with a recorded pin lands no file, `data import` runs the same function on the producer's tree at that pin; if the tree cannot deliver the path, or cannot be read, it fails (`UndeliverableImport`) instead of reporting success.

Why: `metadata.json` holds a human's claim about outputs and DVC holds the truth. Without the gate, a product could declare a path DVC tracks nowhere, or one with no S3 version IDs, pass `check`, be released, and hand every consumer an empty directory at exit 0.

---

## Catalog and registry

### Catalog projection (`CATALOG_EXCLUDED_PATHS` / `CatalogEntry`)

The catalog entry is `Metadata.model_dump(mode="json")` with the top-level keys in `CATALOG_EXCLUDED_PATHS` (`schema_version`, `mint`) removed. Everything else ships, including `storage`, `data_products`, `ownership`, `governance`, `status`, `schema` (where the column schema is committed), and any unknown top-level key (a strict-xfail test pins that leak). There is no per-field filter. `CatalogEntry` is a Pydantic model with `extra="allow"` and no declared fields; `to_catalog_entry()` builds it on write and `_catalog_serializer.deserialize()` builds it from registry YAML on read. Properties `name`, `project_type`, `description`, `repo_url` return `''` when a key is missing.

Why: the excluded fields describe the `metadata.json` file itself, not the project. Deriving the shape from `Metadata` instead of a hand-defined class keeps the model and the catalog from drifting apart.

### `CatalogClient` (`Protocol`) ([src/mintd/catalog.py](src/mintd/catalog.py))

The interface for every catalog read and write, five methods: `register(metadata, *, dry_run=False, reporter=None)` → `RegisterResult` (raises `CatalogAlreadyExists` on a duplicate name); `fetch(name)` → `CatalogEntry` (`CatalogNotFound` if missing, `CatalogEntryInvalid` if the file exists but is broken); `list(filter=None)`, whose only narrowing is `CatalogFilter(project_type=...)` (`mintd data list --type`); `status(name)` → `RegistrationStatus`; `sync()` → entry count, after a refresh.

Two implementations: `InMemoryCatalogClient` (a dict, used only in tests) and `GitCatalogClient` (production; the CLI always builds it, and `registry_url` must be set in config).

Why: callers depend only on the shape, and the shared contract tests in `tests/test_catalog.py` run against both implementations through one parametrized `client` fixture.

### `GitCatalogClient` and the catalog cache (`CatalogCache`)

The registry repo is cloned to `<cache_dir>/registry` (default `~/.cache/mintd/registry`) with layout `catalog/<type>/<name>.yaml`. Before every read and write, `ensure_fresh()` clones it, or runs `git checkout -f main`, `git fetch origin`, `git reset --hard origin/main`. `mintd registry sync` is that refresh plus a count. `register` branches `register/<name>` off main, writes the YAML, commits, pushes and opens a PR with `gh pr create`. It refuses when the entry is on main or a local pending record exists.

Why checkout before `reset --hard`: an interrupted register can leave the clone on `register/<name>`, and resetting that branch to `origin/main` would silently corrupt it.

### `RegistrationStatus` and pending registrations (`.mintd_pending.json`)

`RegistrationStatus` is a frozen dataclass: `state` is `"registered"`, `"pending"` or `"not_found"`, plus `pr_number`. `GitCatalogClient.status` returns `registered` if the entry is on main, `pending` if the local pending file has a record, otherwise `not_found`; it never queries `gh`. The pending file, `<registry work dir>/.mintd_pending.json`, holds one `PendingRegistration(name, pr_number, kind, created_at)` per name and is written atomically after every non-dry-run register. `mintd registry status` with no name lists it. Nothing removes entries once a PR merges; `status` still reports `registered` because main is checked first.

Why: lets `status` and `register` know about a PR that has not merged yet. The file is per-machine: a PR opened from a laptop is invisible on the cluster.

### `mintd register`

`mintd register [path]` loads `metadata.json`, refuses one whose `schema_version` is not `"2.0"` (a 1.x one with the hint below, under v1 → v2 migration), refuses on any `check_project` error, refuses a project with any uncommitted change, an untracked file git doesn't ignore included (whatever `git config status.showUntrackedFiles` says), then opens the registration PR. It runs once per product: an entry already in the catalog is kept up to date by the catalog job (`rebuild`, below), and the refusal's hint says so. A git or `gh` failure while opening the PR is an error with a hint, and nothing in the project changes.

Why register refuses uncommitted changes: importers read the commit on the git remote, not your disk.

### `mintd registry` verbs

`status [name]` and `sync` are described above. `CatalogEntryInvalid` (a registry YAML that does not parse or validate) is caught once for every verb, with a hint to fix the entry and run `mintd registry sync`. `registry update`, and the top-level `publish`, were removed, and `registry register` became `mintd register`: each old spelling prints what replaces it and exits 64 before config loads.

`rebuild [--check] [--registry PATH]` runs in a checkout of the registry. Each entry under `catalog/` is rebuilt from its product: the repository the entry names is cloned at its default branch's HEAD (one commit, no DVC data), and only the product's own fields are copied, those the model tags `Owner.USER` or `Owner.PIPELINE` (description, tags, team, maintainers, the declared outputs and `status.state`). The entry records the commit as `source.commit` and its date as `status.last_updated`. When the product's `mint.version` is above the entry's `status.last_published_version` and the product's own `status.last_published_version` holds the same value (the marker `mintd release` writes), that version becomes the entry's `status.last_published_version`, and the commit its `source.version_commit`, where the catalog first showed it; the version is never lowered or blanked. A product whose `metadata.json` is missing or invalid, declares an output path a consumer can't import, or fails offline `mintd check` keeps its entry as it was, with `source.held` (since, commit, why); its next good commit clears it. Differences in name, storage, classification or schema, and a credential in the product's own URL, are reported, never copied. `--check` writes nothing and exits 1 when any entry would change or is held; `--json` gives each entry's verdict.

Why only those fields: the registry's own workflows act on the rest (repository permissions from `access_control`, bucket policies from `storage`, a public mirror from `repository.mirror.url`), so a product must not be able to set them by editing its own file. The entries are the join record: a product with no entry gets none.

---

## Producer side: releasing

### Release (`mintd release`) ([src/mintd/release.py](src/mintd/release.py))

`mintd release [patch|minor|major|X.Y.Z] [--dry-run]` sets a version on a branch. It writes the version into metadata.json's `mint.version` and `status.last_published_version` (the **marker**), commits that file alone as `release vX.Y.Z`, pushes the branch with its upstream set and no tag, whatever `push.followTags` says (`push_to(..., set_upstream=True)`, which passes `--no-follow-tags`), and prints the link that opens a pull request into origin's default branch: GitHub's compare page, or, for another host, "open a PR from <branch> into <default>". It never tags and never pushes the default branch: run there, it first makes `release-X.Y.Z` with `git switch -c` (`switch_new_branch`), which never resets a branch. It writes nothing to the catalog: a rebuild shows the version once the pull request merges. Every check runs before anything is written:
- a clean tree (`uncommitted_files`, as register), a branch (not a detached HEAD), GitHub push access to origin, origin's default branch readable (`remote_head`), and origin's tip HEAD or an ancestor of it;
- the version above the one at origin's tip (below);
- on a `release-X.Y.Z` branch, the version X.Y.Z: when another X.Y.Z merged first, a plain release there would give the next version on a branch named for this one, so it asks to start again from the default branch;
- no tag `v<version>` on origin (peeled; None only for "no such tag", a git failure refuses), so a v-tag an older mintd pushed never names another version;
- run on the default branch, no `release-X.Y.Z` here or on origin (`branch_exists`; a git failure refuses);
- the data: what `mintd check --remote --all` proves, with the catalog client so an enclave's approved products resolve. A project that tracks no pointer, in the working tree or at HEAD, has nothing to prove. One that tracks data needs a DVC remote, no `.dvc/config.local` redirect (`_local_redirect`), and a version-aware remote. Any error refuses, and so does `remote_unchecked` (a nested `dvc.lock`'s pins, never read; an inconclusive answer); `remote_multipart_unchecked` passes with a line, since the version ID fixes the object.

**Version semantics** (`mint.version`), with B the `mint.version` at origin's tip (read there with `commit_text`) and V the branch's own. Plain `mintd release` on a branch whose V is above B, with the marker at V, means V. Otherwise `patch` (the default), `minor` or `major` raises that part of B, or of V when B isn't plain semver `MAJOR.MINOR.PATCH`; V then must be, or `InvalidCurrentVersion` names the release segment to write back. An explicit version must be plain semver. Whatever was asked, the result must be above B (`VersionNotIncreasing`), so `release <B>` and a release that lost a race to the default branch are refused. Lowering an unmerged branch's version, still above B, is allowed: it never reached the default branch. `mintd init` writes the scaffolding mintd's own release as `mint.version` with no marker, so a new product's first release is the next patch after it.

States (`--json`'s `state`): `committed`, a version commit, then the push; `re-proved`, the result equal to V with the marker at V, so the push alone, which finishes a release whose push was refused and checks the data again; `dry_run`, every check and nothing written. A failed commit puts metadata.json back; a release commit holding more than metadata.json (a hook) goes no further. After the push it says how many commits the pull request carries (a warning above one) and that commits added later aren't checked on S3 until a rerun. When the local default branch is ahead of origin's and the branch holds its commits, it prints the `git branch -f <default> <tip>` that puts it back. `--json` gives `project`, `version`, `state`, `branch`, `pr_url` and `commit`.

Why the data check: the catalog shows the version from the default branch, and consumers import from it, so the branch must not carry data that isn't on S3 where they read it. Why a branch: a protected default branch takes changes only through a pull request. Why the marker: a scaffold's `mint.version`, or a hand edit of it, carries none, so the catalog never shows it as released.

## Consumer side: imports, pins, producer view

### `DataDependency` / `scan_imports()` ([src/mintd/imports.py](src/mintd/imports.py))

`DataDependency` is a frozen record of one import: `source`, `kind` (`dvc_file` or `dvc_lock_stage`), `producer_repo` (`repo.url`), `contract_pin`, `output_path` (producer-side; empty for `dvc.lock` deps), `local_path`, optional `artifact_md5` and `stage_name`. `scan_imports(repo_root, under="data/imports")` reads every `*.dvc` under `data/imports/` that has a `repo` block (plain `dvc add` pointers are skipped) and every `dvc.lock` stage dep with `repo:`. It dedups on `(producer_repo, local_path, contract_pin)`, preferring the `.dvc` row. Read by `mintd check` and `mintd data list --imported`, which names each import by its folder under `data/imports/` (import names it `data_<name>`, or `prj_<name>` for a project) less that prefix, else by its producer repository's name less the same prefix (as when that folder has no prefix but one inside it has), and shows where it landed.

Two `.dvc` files are never merged: each is its own import, even when both record one output at one pin. The dedup only drops a `dvc.lock` stage dep that records the same import as a `.dvc` file, or as an earlier stage.

Why: it unifies the two ways DVC records imports on the consumer side.

### Import namespace (`data/imports/<full_name>/<producer path>`)

`mintd import` (or `mintd data import`) writes each output to `<dest_root>/<namespace>/<the producer's own output path>`, relative to the folder it runs in. `--dest-root` defaults to `data/imports`; the namespace is the producer's `project.full_name` (falling back to the catalog name) and must be a single plain folder name. The import writer and the bump reader share one definition. Import, `--bump` included, runs from any folder inside a project (a `.dvc/` there or above, found as dvc finds it, by `dvc_root`); outside one it stops before reading the catalog or running dvc, and points at `mintd clone` for the product's code and primary, or `mintd init` for a new project.

**An import in an old place**: one made by hand or by an older mintd can sit outside `data/imports/<full_name>/`, at `data/external/rainfall/final.dvc` say. `--bump` and `mintd check --upgrades` don't look there, and a plain import adds a second copy under `data/imports/`. To move it, stop tracking the old pointer with `mintd data remove` (it names what it left on disk), delete that folder, import again and commit.

Why: without the namespace, two products that both publish `data/final/` would collide. Mirroring the full producer path, not just the basename, keeps `data/final/` and `archive/final/` apart under `--all`.

### Pin (`contract_pin` / `artifact_pin`)

A consumer's record of which producer commit it imported and, where recorded, which exact bytes it got. There is no `Pin` type; pins are plain strings, and the names differ by lane:

- `.dvc` import: `contract_pin` is the pointer's `repo.rev_lock` (the commit `dvc import --rev` resolved), next to an optional `artifact_md5` (`outs[0].md5`). A missing, null or non-string `rev_lock` becomes `""`, which `mintd check` reports as a `pin_missing` error even without `--upgrades`.
- Enclave: an `approved_products[]` row holds a single `pin` (a commit), shared by every row of the same repo. `downloaded[]`, `transferred[]` and the transfer manifest carry `contract_pin` + `artifact_pin` (the md5 from the imported `.dvc`).

`mintd check` never lets an empty pin mean `HEAD` (it reports `pin_missing`), and a bump records the resolved SHA, never the string `HEAD`. `enclave pull` does not check: a `source_path` row with an empty `pin` is imported without `--rev`, that is, at `HEAD`.

Why the non-string refusal: YAML 1.1 reads an unquoted `rev_lock: 0123456` as octal, so `str()` would mint a different, valid-looking pin. Refusing gives a loud `pin_missing` instead of a quiet wrong comparison.

### `ProducerView` / `ProducerError` / `Fetcher` ([src/mintd/producer.py](src/mintd/producer.py))

`ProducerView` is a frozen dataclass `(repo, pin, metadata)`: a producer's `metadata.json` at one commit. `ProducerView.at(repo, pin)` is strict and raises `ProducerError`; `at_head(repo)` resolves the remote `HEAD` and returns `(view, sha)`; `try_at(repo, pin)` returns the error instead of raising, with `pin == ""` meaning `HEAD`. Bytes are cached on disk under `~/.cache/mintd/producers/`, keyed by `(repo, pin)`, and re-validated on every read. Helpers: `outputs()`, `output_paths()`, `primary_or_raise()`. Used by `check --upgrades`, `data import --rev`, `data import --bump`, `enclave add`, `enclave bump` and `enclave pull`.

`ProducerError.Reason` has five values: `unreachable`, `pin_missing`, `metadata_missing` (translated from the fetcher's `FetchError`), and `metadata_invalid`, `schema_too_old` (from validation; any `schema_version` other than `"2.0"`). Consumer findings reuse these names as their `kind`. A clone that fails on this computer, not at the producer (a full disk, or a name in the producer's tree git won't check out here), is none of them: it raises `CloneFailedHere` (`DvcImportCloneFailedHere` from `dvc import`), whose hint says what to do, so the producer is never called unreachable for it. `Fetcher` ([src/mintd/_producer_git_ops.py](src/mintd/_producer_git_ops.py)) is the Protocol that reads one file from a producer repo at a commit; `GitArchiveFetcher` uses `git archive --remote` and falls back to a shallow clone.

Why: `ProducerView` is the runtime object that *is* "producer at pin", with a typed failure taxonomy at the construction boundary: fetchers raise transport errors and views raise typed view errors. `fetch_metadata_at_head` returns the resolved SHA because the consumer records it; the clone fallback exists because GitHub disables `upload-archive` by default.

### Resolver

How a consumer turns a product name into the paths to fetch. There are two:

- `data._resolve_paths`, shared by `data import` and `data clone`: `--path` (repeatable) → exactly those; else `data_products.primary`, refused when it isn't a string. Import reads the **catalog entry**, or with `--rev R` and no `--path` the primary from `ProducerView.at(repo, R)`. Clone's default reads the **cloned `metadata.json`** at the clone's rev (`data._primary_target`). Clone checks `--path` against the catalog at the default rev, or against the cloned `metadata.json` when `--rev` is given.
- `--all`, on both verbs, means everything DVC tracks in the product, raw and intermediate data included, read from the **producer's tree**, not the catalog: `data import --all` lists the outs at the pin (`data._tracked_at`, a checkout of the producer's git), skipping a `dvc.lock` entry for a stage `dvc.yaml` no longer declares as pull does, and imports each; `data clone --all` pulls every out of the clone. Both verbs refuse `--path` beside `--all` before anything runs (exit 64). A clone with no flags pulls the primary, or nothing but the code when there's none, or when git keeps the primary and the clone already holds it.
- After a plain clone or import (no `--path`, no `--all`), mintd names what it didn't download and how to get it. A clone lists every out it didn't pull, as `mintd data pull` lists them (no `cache: false` outs, none of a `dvc.yaml` below its root), by the path each pointer records (`data._say_what_clone_left`), and points at `mintd data pull` inside it. An import names the catalog's other declared outputs, then commands that run as printed in that project, with the user's `--rev` and `--dest-root`: `--path` for each of those outputs, and for everything the producer tracks `import --all --force` (replacing the user's copy of the primary) or, with no `--rev`, `clone --all` (`data._say_what_import_left`). Listing everything would take a checkout of the producer, which a plain import doesn't make.
- `enclave._resolve_outputs`, used by `enclave pull`, reads the **producer at the pin**: `source_path` → that path; `all` → every output at the pin; else the primary at the pin.

Why one resolver for both data verbs, `--path` and the primary alike: their selection semantics cannot drift.

### Drift (`mintd check --upgrades`)

An import has drifted when the producer's DVC pointer md5 for the imported path (the recorded output path or enclave `source_path`, else the primary at the pin) differs between the pinned commit and `HEAD`; for an `all` subscription the whole path→md5 map is compared. Kinds: `drift` (warning; bump re-pins), `up_to_date` (info; bump is a no-op), `drift_unknown` (warning; the comparison could not be made: a pointer or `HEAD` was unreadable, an `all` producer lists no outputs, there is no recorded path and no primary, or the path is absent at `HEAD`; bump refuses). Producer problems at the pin surface as `unreachable` / `schema_too_old` (warning) or `pin_missing` / `metadata_missing` / `metadata_invalid` (error).

Why: producer metadata has no per-output content identity (`last_published` was a per-publish stamp, and a release only sets a version), so bytes committed without a release still count and the pointer is the ground truth. An unreadable pointer is never `up_to_date`: silent degradation to "up to date" is the bug class this lane exists to kill.

### `mintd import --bump` (`bump_import`)

Re-pins one existing import to the producer's current `HEAD` SHA, selecting it by the same `(name, --path)` pair a plain import uses. It reads the import's consumer finding from `check_project(upgrades=True)`: `up_to_date` changes nothing, `drift` rewrites the same `.dvc` via `dvc import --rev <head_sha> --force` on the path the import recorded (or `HEAD`'s primary if it recorded none). `schema_too_old` re-pins the same way when `HEAD` reads (check judges the schema at the pin only); when `HEAD` is too old as well it raises `BumpBlocked` with that finding, and when `HEAD` cannot be read, with a `drift_unknown` one. Any other kind raises `BumpBlocked` with the finding attached. That decision is `head_to_bump_to`, the one bump step `enclave bump` takes too.

**Payload backup** (`<dest>.mintd-bump-backup`): `--bump`, and `data import --force` when this product's import of that output already sits there, rename the existing payload aside before `dvc import`. It is restored if the transfer raises (including Ctrl-C) and deleted on success. If a backup is already there, the last transfer was interrupted: the command refuses with `StaleBackupExists` and names two ways back, `dvc checkout --force <pointer>` or restoring the backup.

Why: `check_project` is the one place that finds drift and `bump_import` the one place that acts on it, so detection is not duplicated. The concrete SHA, not the symbolic `HEAD`, keeps pin semantics. Why the backup: dvc treats an existing directory destination as a container, so the payload has to move first; a same-directory rename is atomic and costs no extra disk. Refusing on a stale backup keeps a retry from deleting what may be the last complete working copy. `--force` never replaces another pointer (another product's import, this product's import of another output, or one `dvc add` wrote): it refuses, with or without the flag, since that payload is not this import's to restore.

---

## Moving data

### File lanes: data vs cache vs share

mintd moves files to S3 three separate ways. `mintd data push`: DVC-tracked, versioned outputs that can be pinned and cited. `mintd cache push|pull|ls`: untracked working-tree files mirrored to the project's own prefix, durable but unpinned. `mintd share put|get`: a one-off handoff of a single file to `share/<user>/…`, not catalogued, not pinned, not tied to a repo. `cache push` refuses DVC-tracked paths and points one-offs at `mintd share put`.

Why: the CLI's own messages keep the lanes apart: "the repo file cache (S3) is durable but unpinned — for versioned, citable outputs use: mintd data push".

### Pointer and out

A **pointer** is a git-tracked DVC file that records data by hash: a `.dvc` file or a `dvc.lock` (`_POINTER_PATHSPEC`). DVC never reads a `.dvc` file that `.gitignore` rules exclude, tracked or not, so `data push`, `data pull` and `check` leave it out too, `data push` names the ones it skipped, and a target that names one is refused. A pointer is **cut short** when it isn't whole (`check_dvc_file`, `check_lock`): no YAML; a null or wrong type where DVC writes a mapping or list (outs, an out, `files`, a file entry, `cloud`, `stages`, a stage, a stage's outs); a count that isn't a number, or a hash or version ID that is a mapping or list; or an out with no path or (outside a `dvc import`) no hash. A `dvc.lock` out with `hash` but no md5 isn't cut: a push to a version-aware remote writes a declared stage that never ran that way, and readers skip it. DVC reads many such files as tracking nothing, or less than they record, and exits 0. Both parsers raise `PointerCutShort`, a `MintdError` naming the file, so pull, clone, `check`, import and the delivery verdict stop on it; a `dvc.lock` is checked only beside a `dvc.yaml`. A folder pointer cut between two file entries reads as a smaller folder, since DVC writes no file count beside the list, and so does one recorded before files were added, or a folder with a file placed in it since. The folder on disk is the only reference: `unlisted_on_disk` names the files it holds that its pointer doesn't list, whatever the list: a version-aware `files:` list, a `.dir` list read from the cache (as `dvc add` writes on any remote until a version-aware push rewrites a non-empty one as a `files:` list), or an empty folder (`nfiles: 0`, as `dvc add` writes for one and a push leaves it), whose list its md5 names, so a clone with no cache compares it too. Any other `.dir` list that isn't cached can't be compared. Only a `files:` list can have been cut, so only then does the message say so. It compares them as DVC would hash them (`.dvcignore` above it, its built-in ignores, subrepos), leaving OS junk (`.DS_Store`, `._*`, `Thumbs.db`, `desktop.ini`) out of the comparison. `data push` refuses before upload and `check` reports an error (so `release` refuses), whether or not the pointer is committed or its shorter tree cached, for `.dvc` files and every `dvc.lock` a push reads, nested pipelines included. A `.dvc` file or folder at the top of a tracked folder makes DVC record it as empty, and the message says so. With the folder not on disk, only the push's commit step's tree check is left. Before any upload, `data push` refuses a pointer in its scope that is cut short (`does_not_parse`); a push naming a path reads every pointer to find it, so any cut pointer stops it. It also refuses, on every remote type, a stage behind its `dvc.yaml` (`stages_behind`): a stage `dvc stage list` names (foreach and matrix instances, as dvc expands them) with no hashed lock entry, or no `dvc.lock` at all (the refusal then says the pipeline hasn't run yet), or one recording fewer hashed outs than it declares. The stage hasn't run, or the lock was cut. A `dvc.yaml` dvc can't read refuses the push with dvc's message. mintd reads pointers, `dvc.yaml` and `dvc.lock` as DVC does, as YAML 1.2 (`load12`), so a stage named `on` or `no` keeps its name. Only the stages a push includes count: a push naming other stages (a nested pipeline's by `sub/dvc.yaml:<stage>` or its out's path) or `.dvc` files goes ahead. A full push's refusal spells out, shell-quoted, the `dvc repro` command and the command that pushes the rest. The lockfiles in scope are those DVC reads: beside a `dvc.yaml` that `.gitignore` doesn't exclude, outside any subrepo. An **out** (`DvcOut`) is one output a pointer records: a file, a `.dir` directory, or a files-format directory with per-file entries; outs in `dvc.lock` are stage outs. On a version-aware remote, `dvc push` also writes S3 version IDs into the pointers. So after uploading, `mintd data push` lists every pointer that differs from `HEAD` (`uncommitted_pointers` under `--json`, `null` if git could not answer). It then commits those pointer files by path and pushes them to the branch's upstream of the same name (`commit_pushed_pointers`), and the result is under `git` in `--json`. It never pulls, rebases, forces or sends a tag (`--no-follow-tags`). It leaves the commit to the user, says why and exits 1 in any of these cases:
- a changed pointer records something importers couldn't pull (`judge_pointers`): missing version IDs under the default remote, or a folder list that is empty or names a tree the cache never held;
- another tracked file also differs from `HEAD`;
- the push went to a remote importers don't read;
- the project isn't its git repository's top level.

A target inside a tracked output pushes the whole output. `--no-commit` uploads only. With no pointer to commit, it commits and pushes nothing, and says when the branch has commits its upstream lacks, for a `git push`. On a branch with no upstream (one just made with `git switch -c`) it pushes to origin under the branch's name and sets the upstream, as `git push -u` would.

Why: importers read the producer's pushed commit, never its working tree, so a pointer that is not committed and pushed is one no importer can see yet.

### Reading DVC's own files

The shared readers of the files DVC itself writes or reads live in one module, `_dvc_state`: `.dvc` pointers, `dvc.lock`, `dvc.yaml`, `.dvc/config` (with `config.local` on top) and the cache's layout, each read the way dvc reads it. The cache's folder (`dvc_cache_dir`) is `cache.dir` from the first of dvc's config files that sets it: `config.local`, `.dvc/config`, then dvc's global and system files, found as dvc finds them (its `DVC_GLOBAL_CONFIG_DIR` and `DVC_SYSTEM_CONFIG_DIR`, then platformdirs' user and site config folders for app `dvc` by `iterative`; not by importing dvc, whose logger setup replaces `sys.stdout` and `sys.stderr`). Pull, push, check, pin proof and import rescue all read and fill that one folder. They parse YAML with `load12` (YAML 1.2, so `on` and `no` stay names; a value its type can't hold is invalid YAML, so a pointer with one is cut short). They refuse what dvc never writes: a file list naming a path twice (`refuse_a_path_listed_twice`, which every reader of a file list calls, `_pin_proof`, import rescue and check's producer read included), and a cached folder list whose bytes don't hash to its name counts as not cached. check reads a producer's pointer at a pin with `load12` too. A few older call sites still parse DVC files with their own `yaml.safe_load`, in `check` (the local `dvc.yaml`), import rescue, `enclave`, `imports` and one CLI handler; moving them onto the shared readers is a follow-up. `.dvc/config` is read once by every caller, with quoting and inline comments as dvc treats them. `_fast_sync_ops` keeps the S3 code and the cache writers and imports what it reads from `_dvc_state`; `_dvc_state` imports no other mintd module but `mintd.errors`. What a push records, and the folder comparison built on it (`unlisted_on_disk`), live in `_pin_proof`, which talks to S3.

Why: when five places parsed `.dvc/config` each its own way, a quoted value, an inline comment or a remote set in `config.local` meant different things to fast sync, the push check and release.

### `mintd data remove`: stop tracking, keep the data

`mintd data remove <pointer>` runs `dvc remove` without `--outs`: the pointer and its `.gitignore` line go, and the data stays on disk. The command names what stayed (never its contents), for a `.dvc` pointer or a root stage, and warns about the outs whose files git now sees as untracked (neither tracked by HEAD nor ignored), so a `git add` would commit them: delete them, or add them to `.gitignore`. Under the scaffold's `/data/**` rule git still ignores files under `data/`.

Why: the name reads as "delete", so the command says plainly what it did and didn't do.

### Version-aware remote / out

A DVC remote with `version_aware = true`, which `mintd init` always sets. Its S3 key is the file's real path (`<prefix>/<dvc file's dir>/<out path>`), and pulling it needs the per-file S3 `version_id` the producer's push recorded in the pointer or `dvc.lock`. An md5-keyed out instead lives at `<prefix>/files/md5/XX/…`. Without version IDs, a pointer on a version-aware remote pulls nothing at exit 0.

Why `init` sets it: the S3 key is then the file's real path, which is mintd's mental model and matches `metadata.storage.versioning = True`.

### Pin repair and the push check ([src/mintd/_push_verify.py](src/mintd/_push_verify.py), [src/mintd/_pin_proof.py](src/mintd/_pin_proof.py))

On a version-aware remote, `mintd data push` doesn't trust `dvc push`'s report. An **entry** is one file version a pointer records (`publishable_scope`: what a `dvc push` uploads, so not repo imports, `cache: false` or `push: false` outs, nor a `.dvc` file DVC skips because of `.gitignore`). A pin **proves** its file (`prove`) when S3, asked for that version at the file's key, returns a single-part ETag equal to the md5, or a multipart ETag equal to the one recomputed from the cache file. A multipart pin with no cache file passes on size alone, but only when this command didn't set it and the commit leaves its record as the last commit has it.

- **Before the upload** (`prepare`), push refuses a `--remote` other than the default, a remote with its own access keys, and outs with their own remote. For each pin that doesn't prove its file (`plan_repair`):
  - **re-attach**: the object at the key proves it, so its ID goes back into the pointer and nothing is uploaded;
  - **strip**: the cache holds it, so the ID is removed and DVC uploads it;
  - otherwise push stops, writing nothing.

  `write_repair` changes only `cloud.<remote>`, with one exception: a folder in the `.dir` form (what `dvc commit -f` and `dvc repro` write) with a file re-attached is rewritten as the per-file list DVC writes after a push, and only if that list hashes to the folder's tree. It re-reads each file it wrote. Every `dvc push` of the command runs with one throwaway `DVC_SITE_CACHE_DIR`.
- **After the upload**, `restore` puts back records DVC wasn't asked to change. If the upload fails or is interrupted, `uploading` instead puts every pointer file back byte for byte as it was before `prepare` wrote anything: DVC rewrites a pushed out's pointer even then, listing only the files that reached S3, and the rerun re-attaches those and uploads the rest. `judge` then proves every pin this push set, or whose record differs from HEAD's. When it refuses the push, or the check doesn't finish (S3 refuses its HEADs, Ctrl-C, any error), `put_back_unverified` puts every pointer file the push rewrote back byte for byte as well, so nothing the push wrote is committed by mistake. Records that verified go back too; the rerun re-attaches what reached S3. A file whose bytes changed after the uploads, or that is gone, is someone else's doing and stays as it is. A file it can't write is named, and the verdict still prints. The error's hint names each kind. Only its verdict prints the ✓ line and the `verify` counts. The commit carries exactly the pointer files it judged, byte for byte.

`ProofMemo` (`proven-versions.sqlite` under `cache_dir`) remembers full proofs, so a later push HEADs only a sample of 16 of them.

Why: on a version-aware remote `dvc push` can print "Everything is up to date" and upload nothing (a stale site cache, or a version check that a denied ListObjectVersions empties). Its post-push rebuild also pins whatever object is at a path without checking its bytes. A ✓ from DVC's report shipped pins that pointed nowhere.

### Fast-sync (`try_fast_pull`) ([src/mintd/_fast_sync_ops.py](src/mintd/_fast_sync_ops.py))

mintd's own pull path for every non-import DVC out on an S3 remote: each object is downloaded straight into `.dvc/cache` (version-aware outs at their pinned S3 version, md5-keyed outs at `<prefix>/files/md5/…`) via temp file, md5 check, fsync, rename, without `dvc pull`. It needs bundled dvc ≥ 3.66 and < 4.0, an S3 remote, boto3, AWS credentials and bucket versioning; if any is missing every target is degraded with a named reason. A spot-check HEADs the pinned versions of up to 5 outs, and an out that has drifted is blocked. `--dvc-arg` is ignored on fast-sync paths.

Why: plain `dvc pull` is documented broken on version-aware outs (rehash-on-pull re-downloads, StorageKeyError tuple crashes), so those outs must be served directly or fail loudly.

### Pull lanes: `fallback` / `blocked` / `incomplete`, and `PullSummary`

`try_fast_pull` sorts every target it could not fully serve into one of three lists on `FastPullResult`; `data_pull` then routes each list. `dvc_pull_can_serve(out)` (true for an import or a non-version-aware out) decides fallback vs blocked.

- **fallback**: plain `dvc pull` *can* genuinely serve it: dvc-imports, md5-keyed outs fast-sync could not serve, targets with no `.dvc` file (including bare stage-out paths), and pointers that parse to no outs. Fully-cached fallback targets are checked out; the rest get a scoped `dvc pull <targets>`, never `targets=None`. Non-imports are pulled in batches per argv shape, each import alone with the import-rescue lane behind it. Before that pull, each non-import target is read to the outs dvc would check out: its own `.dvc`; a `dvc.yaml`, a stage or a `foreach`/`matrix` group from that pipeline's `dvc.lock`; any other path as push reads it; and a target read to no out as every out, so a spelling mintd misreads fails closed; with a dvc arg `mintd data pull` itself refuses (`--with-deps`, a target of its own: `mintd clone` passes its `--dvc-arg`s unread), every target counts as every out. One that reaches a folder out recorded by a `.dir` hash whose list isn't cached gets `dvc fetch` first (`DvcOps.fetch`, the pull's `--remote` and `--jobs`), and if the list still isn't there it never reaches dvc: dvc's checkout would read the folder as empty and delete the files in it. It is reported once, naming each folder, who to ask to push, and how to record the folder again, and then no target reaches `dvc pull`: each other is reported as not pulled. A folder whose pointer lists each file (no `.dir`, as on a version-aware remote) and a single file are not guarded: when their new version wasn't pushed, the pull still removes them.
- **blocked**: a version-aware out fast-sync could not serve (guard fired, spot-check drift, fetch failed). Never handed to plain `dvc pull`. Fully-cached ones are checked out and count as pulled; the rest are reported as `cannot pull <t>: <reason>` with a `mintd data pull <t>` retry hint and count as errors. `blocked_reasons` names why, per target.
- **incomplete**: a version-aware out whose per-file downloads failed after retries, so the cache holds partial blobs (md5-keyed outs with failures go to fallback instead). Never checked out, never pulled; reported with the failed-file count and counted as an error.

`data_pull` returns a `PullSummary`: `targets_pulled` counts targets that landed, not files; `error_count` and `failed_targets` cover every target left absent (hard-blocked, incomplete, still missing after the checkout retry, failed pulls, imports whose rescue failed), each reported individually first. A non-zero `error_count` makes `mintd data pull` exit 1; `data clone` reports it in its result.

Why: `dvc_pull_can_serve` is the single fallback-vs-blocked split, so the policy cannot diverge, and an out plain `dvc pull` cannot serve fails loudly instead of quietly landing nothing. `data_pull` never lets a per-target pull error escape, so `error_count` is the only signal that keeps scripts and CI from mistaking a partial pull for success.

### Import-rescue lane (`rescue_import_pull`) ([src/mintd/_import_rescue_ops.py](src/mintd/_import_rescue_ops.py))

A per-import fallback inside `data pull`, run only after the import's own `dvc pull` failed or exited 0 without materializing it. It reads the producer's `.dvc/config` at the pinned rev via git, downloads each object from the producer's bucket, verifies its md5 against the pinned manifest, seeds the consumer's DVC cache, then runs `dvc checkout` and confirms the out landed. It is not part of fast-sync.

Why: when a producer's version-aware bucket holds the objects but its committed lock recorded no `version_id`, no dvc invocation can materialize the import, even though the bytes on S3 are fine and md5-verifiable.

### Verify-after-checkout

`dvc checkout` exit 0 is not trusted: after every checkout, mintd stats each target's workspace outcome (shape-aware — file vs dir vs files-format dir vs provably-empty dir; a folder must hold every file its list names, `out.files` or the cached `.dir` list, at its recorded size, with files the list doesn't name logged, up to 5 by name; a cached list that's there but can't be used, which dvc never leaves after a good pull, means the folder hasn't landed, and the warning names the file to delete before pulling again; so does a hashed folder whose list isn't in the cache at all, since dvc keeps it there once it has pulled the folder; only a folder with no hash is checked for being non-empty, which is logged), retries missing outs once single-target, and reports still-missing ones as errors. The same check follows a zero-exit `dvc pull` and the rescue lane's checkout. Companion: `_shape_groups` / `_checkout_grouped` ([src/mintd/data_ops.py](src/mintd/data_ops.py)) never mix `.dvc` paths and bare paths (stage outs, suffix-less targets) in one argv; the same split applies to `dvc pull` and `dvc push`. The principle generalizes: **verify outcomes, don't trust exit codes.**

Why: in dvc 3.67.1, `index_from_targets` on a mixed argv keeps the last `.dvc` target's index when a later bare target raises StageNotFound, so the checkout exits 0 having materialized almost nothing. Homogeneous argvs are safe.

### Share lane (`mintd share put` / `get`) ([src/mintd/_share_ops.py](src/mintd/_share_ops.py))

`share put <file> [--as SUBPATH]` uploads one file to `share/<user>/<name>` in the bucket named by config `storage_bucket_prefix`; a `--as` ending in `/` is a folder, otherwise a rename. `share get <ref> [--out PATH]` downloads it, needs no sender identity and refuses to overwrite. A **share ref** is the key without its leading `share/` (`<user>/<sub>/<file>`); `parse_share_ref` refuses anything that could normalise outside `share/<user>/`. Folders are not supported. mintd sets no expiry on share objects.

**`share_user`** is the `<user>` segment: config `share_user` if set (a slug, not `.` or `..`), else the slugified config `author`. If neither works, `ShareError` points to `mintd config setup`.

**Stratum T / Stratum P** are the two layers of `_share_ops.py`. Stratum T is verb-agnostic S3 transport (`head_remote_object`, `upload_object`, `download_object`, `file_sha256`, `TransferError`), forbidden from referencing Config, Reporter, `SHARE_PREFIX` or the ref grammar; uploads always send `ChecksumAlgorithm="SHA256"` and downloads `ChecksumMode="ENABLED"`. Stratum P is the share policy on top. `_cache_ops` reuses Stratum T unchanged for all its bytes.

Why: `get` stays zero-identity because the author is already in the ref. `share_user` is never taken from the AWS identity, because the shared `[mintd]` profile is the same for every lab member. Keeping transport free of share policy lets the repo file cache be a second policy skin over the same bytes path.

### Repo file cache (S3) (`mintd cache push|pull|ls`) ([src/mintd/_cache_ops.py](src/mintd/_cache_ops.py))

Mirrors untracked working-tree files to `s3://<bucket>/<prefix>/cache/<repo-relative-path>`, with bucket and prefix read from the project's DVC remote in `.dvc/config`, never recomputed. `push` refuses DVC-tracked paths, anything under `.git/` or `.dvc/`, paths outside the project, and a path whose first name Windows reads as a drive (`q:notes.txt`), which a pull there would write outside it; `pull` refuses a key of that shape by name. `pull [PATH …]` restores objects to their repo paths (`ls [PATH …]` lists them; a path means that file or folder, mapped as push maps it, and one that matches nothing is an error), never overwrites a DVC-tracked out, and skips a local file with different content unless `--force`. Both refuse to run if any DVC out's S3 key falls under `cache/`.

**Skip-compare** (`decide_push` / `decide_pull`): push skips a file only when the remote object exists, its size matches, and its `mintd-sha256` user metadata equals the local SHA256; a missing object, size difference, missing metadata (e.g. uploaded with `aws s3 cp`) or mismatch all upload. Pull skips only when a local file has the same size and SHA256.

**`mintd-lane=cache` tag**: every `cache push` upload carries this S3 object tag. After a real push to a versioned bucket, mintd reads (never writes) the bucket lifecycle configuration and warns if no enabled `NoncurrentVersionExpiration` rule filters on the tag.

Why the name: every user-facing string says "repo file cache (S3)" to avoid confusion with DVC's `.dvc/cache` and mintd's `config.cache_dir`. Pull refuses silent overwrites because a pull can land anywhere in the tree. Only a verified match skips; anything unverifiable transfers. The tag exists for an admin's lifecycle rule; without one, overwrites on a versioned bucket are billed forever.

---

## Enclave

### Enclave project: outside copy and inside copy

An `enclave` project is a consumer whose data must reach an air-gapped machine. The repo exists twice, each copy with its own `enclave_manifest.yaml`. The **outside** copy, on a networked machine, subscribes (`enclave add`), fetches (`enclave pull`) and bundles (`enclave package`). The **inside** copy, on the air-gapped box, receives the archive and lands it with `python3 land.py` (stdlib only, Python 3.8-compatible, no network, DVC or mintd) or `mintd enclave verify`. Only the transfer archive crosses, one way. CLI messages also say "inside the enclave" for the enclave repo directory: `enclave pull` must run from the manifest's directory. Every enclave verb but `add`, which writes the manifest, first checks there is one (`_require_enclave`), before it reads the catalog: run where there is none, it says `not inside an enclave project (no enclave_manifest.yaml at <folder>)` and exits 1, as the project verbs do outside a mintd project.

Why: a shipped transfer cannot be recalled and the inside box cannot fetch anything, so everything about what to bundle is decided outside.

### `EnclaveManifest` ([src/mintd/enclave.py](src/mintd/enclave.py))

Typed Pydantic view over `enclave_manifest.yaml`, the default `--manifest` of every `mintd enclave` verb. Fields: `schema_version` (`"2.0"`), `enclave_name`, and three lists of row types:

- `approved_products` (`ApprovedProduct`: `repo` (the catalog name), `registry_entry`, `pin`, optional `source_path` or `all`): the active subscriptions.
- `downloaded` (`DownloadedItem`: `repo`, `output`, `contract_pin`, `artifact_pin`, `fetch_strategy` (only `dvc-import` is ever written), `downloaded_at`, `local_path`): outside-enclave staging, written by `enclave pull`.
- `transferred` (`TransferredItem`, `frozen=True`: `repo`, `contract_pin`, `artifact_pin`, `transfer_date`, `transfer_id`, `local_path`): the audit trail. `enclave package` appends to it on the outside manifest ("bundled"); `enclave verify` or the shipped `land.py` append to it inside the enclave ("landed").

When the file already exists, `EnclaveManifest.save()` diffs `transferred[]` against the on-disk version and raises `AppendOnlyViolation` (carrying `path` and `changed_indices`) if any entry was modified, removed, or reordered; appending is allowed. Saves are atomic, and keys the model does not declare are dropped. The guard covers only writes through `save()`: hand edits and `land.py`'s text append bypass it.

Why: `transferred[]` is provenance that cannot be re-derived, so a crashed write must never truncate it, and a wrong row can only be removed by hand-editing.

### Subscription

One `approved_products[]` row. `enclave add --source-path X` subscribes to one output, `--all` to every `data_products.outputs[]` (re-resolved on each pull), and a bare add to the primary. A repo holds **one pin**: a second add inherits it, a disagreeing `--pin` is refused, and `bump` moves every row of the repo at once. `enclave remove` takes `--source-path X`, `--primary`, or `--all` (every row of the repo; not the meaning `--all` has on `add`), and also drops the matching `downloaded[]` rows.

Why one pin per repo: `check` keys consumer findings on the repo alone and `enclave bump` takes a repo, not a row. Remove drops `downloaded[]` rows because `enclave package` selects from `downloaded[]`, and a revoked row left there would ship across a one-way transfer.

### `enclave_bump` (`mintd enclave bump <repo> [--force]`)

Re-pins every row of one repo to the producer's `HEAD` SHA (via `ProducerView.at_head`, validating the primary when a row needs it), using `EnclaveManifest.apply_pin_bump` and saving through the append-only seam. Without `--force` it reads the repo's findings from `check_project(upgrades=True)` and decides on `kind` through the same bump step as `--bump` (`head_to_bump_to`), so an old-schema pin moves to a `HEAD` that reads here too, and an unreadable `HEAD`'s hint names `mintd enclave bump <repo>`. `--force` skips that gate. Only pins change; `downloaded[]` rows at the old pin are pruned by the next `enclave pull`.

Why a blocked row blocks the whole repo: a repo holds one pin, so a partial bump is not possible.

### `enclave_pull` (`mintd enclave pull [repo] [--force]`)

Outside-enclave fetch. For each resolved output it runs `dvc import --rev <pin>` into staging, then moves the result to `downloads/<repo>/<artifact_pin[:7]>-<pull date>/` and appends a `DownloadedItem`. Outputs already recorded are skipped unless `--force`. When every subscription succeeds, `downloaded[]` rows whose pin is no longer approved are pruned; recorded downloads missing on disk are reported by name, never re-fetched unasked. The CLI must run from the manifest's directory.

Why: dvc runs with the enclave directory (the manifest's parent) as its working directory; run from an enclosing repo, it would cache the producer's restricted bytes into that repo and still exit 0. Superseded rows are pruned because `enclave package` would otherwise ship both old and new bytes.

### Transfer archive (`enclave package` → `land.py` / `enclave verify`)

`mintd enclave package [repo] [--resend]` bundles the selected `downloaded[]` folders into `transfers/<transfer_id>.tar.gz` (`transfer-YYYY-MM-DD-NNNNNN`) with `_transfer_manifest.yaml`/`.json`, a generated `README.md` and `land.py` ([src/mintd/files/land.py.txt](src/mintd/files/land.py.txt)). Rows whose `(repo, artifact_pin)` already appear in `transferred[]` are skipped unless `--resend`. Inside the enclave, `python3 land.py` (stdlib only) or `mintd enclave verify <extracted_dir>` moves each product to `data/<repo>/<version_folder>/` and appends `transferred[]` rows; verify refuses a wrong `enclave_name` or an existing destination and is idempotent on `(repo, contract_pin, artifact_pin)`. With nothing new, package says so and exits 0 without building an archive. A bundle counts as transferred when it is built, not when it arrives, so a lost archive is re-shipped with `--resend <repo>`. Neither landing path checks the delivered files against the recorded `artifact_pin`, so corruption in transit goes undetected: `transferred[]` records provenance, not integrity.

Why: the archive is the only artifact guaranteed to cross the gap, so the lander and instructions travel inside it. Package keys on `(repo, artifact_pin)`, "have these bytes already crossed?", so a metadata-only pin bump does not re-ship identical bytes.

---

## Config and plumbing

### Config (`~/.config/mintd/config.yaml`) ([src/mintd/_config.py](src/mintd/_config.py))

A frozen Pydantic `Config` (`extra="forbid"`) loaded from `$MINTD_CONFIG_DIR/config.yaml` (a `~` or variable in it expanded) or `~/.config/mintd/config.yaml`; a missing file means all defaults. Fields include `registry_url`, `cache_dir` (default `~/.cache/mintd`; an absolute path or one starting with `~`, with variables such as `$HOME` expanded when it is used; a relative path is refused), `timeouts`, `author`, `share_user`, `storage_endpoint`, `storage_bucket_prefix`. Managed with `mintd config show | setup | validate`. **Timeout tiers** are wall-clock caps for spawned dvc/git commands: `timeouts.fast` (default 30 s) for quick calls, `timeouts.transfer` (default unbounded) for add, status, remove, import, push, pull, checkout and git transfers. `mintd import` and `mintd clone` take `--timeout SECONDS` for one run, in place of the transfer cap; `0` lifts it.

The CLI loads config and passes values down. The exception is the scaffold renderer (`_templates/_render.py`), which calls `Config.load()` itself to fill template fields such as `author` and `organization`, falling back to defaults if loading fails.

**Timeouts cap calls, not commands**: `timeouts.transfer`, and `--timeout` in its place, cap each slow git or dvc call (the list above) on its own, not the whole command. Other git and dvc calls keep their own limits, which `--timeout 0` doesn't lift: `timeouts.fast` for quick calls, a fixed 60 s for each read of a producer's repository, a fixed 10 or 15 s for the access checks. Neither limits mintd's own S3 transfers (fast-sync, the cache and share lanes, the import rescue, push's S3 proof).

**AWS profile (`[mintd]`)**: `Config.aws_profile_name` is `"mintd"` when the shared credentials file (`$AWS_SHARED_CREDENTIALS_FILE`, else `~/.aws/credentials`) has a `[mintd]` section, otherwise `None`. Every S3 client mintd opens (`mintd._s3.create_client`) picks its profile in the order dvc does: the remote's `profile` (`.dvc/config`, or a per-machine override in `.dvc/config.local`; every other remote key stays the committed one), else an exported `AWS_DEFAULT_PROFILE` or `AWS_PROFILE` (botocore's order), else `[mintd]`. The import-rescue lane reads a producer's bucket with the consumer's own credentials, because the producer's `profile` names a profile on the producer's machine. With none named it uses boto3's default chain, on purpose, so CI and sandboxes work. `create_client` loads the credentials before it connects (`_s3.load_credentials`): none, a blank key or secret, or a failed load is `CredentialsUnavailable` ("no AWS credentials were found", or "AWS credentials could not be loaded (<type>)", which names only the error's type). That stops a command before any work, except a pull or a clone, which falls back to `dvc pull`, since dvc also reads a remote's own keys and anonymous remotes. A named profile that doesn't exist stops the command with `error: AWS profile 'X' (named in .dvc/config) isn't in <credentials file>` and a hint, never a silent fallback to other credentials; plain `dvc` fails on it too. `data ls` and share take their storage from the catalog or the config, not from a DVC remote, so only the environment's profile and `[mintd]` apply there. dvc gets `[mintd]` as `AWS_PROFILE` via `setdefault`, so an exported `AWS_PROFILE` wins there too; `mintd init` writes it as the DVC remote's `profile`. `mintd config setup` offers to write the section (mode 0600, atomic, `[default]` untouched), and `mintd config validate` runs the same load, reports the profile it used and where its name came from, and checks the configured bucket.

**What `mintd config validate` can't prove**: it exits 1 with no AWS credentials, credentials that can't be loaded, or a bucket that doesn't answer, but a bucket that answers can be listed, not necessarily written to or read. It reads only this config, not a project's `.dvc/config`, which can name another bucket, endpoint, region or AWS profile. With `AWS_ACCESS_KEY_ID` exported and a profile named (by `AWS_PROFILE` or a `[mintd]` section), it checks the profile, while a `dvc push` in a project whose `.dvc/config` names no profile uses the exported keys. On AWS a wrong region is followed to the bucket's own, so it isn't caught; with no bucket to check, neither is a wrong `storage_endpoint`, and ✓ on `aws_profile` means only that the keys loaded.

Why checkout is a transfer: it materializes cache blobs, which can mean minutes of copying on non-reflink filesystems, longer than the 30 s fast cap allows.

Why add, status and remove are transfers: add hashes every byte, status hashes every file it has not hashed yet, and remove copies hardlinked or symlinked files out of the cache, so on a large folder each can outlast the 30 s fast cap.

**The config file is private**: every write (`setup`, `--set`, `--from`) leaves `config.yaml` 0600, one an older mintd left 644 included, and makes its folder 0700 when it makes it, as a `registry_url` can carry a token. A folder that was there keeps its mode. The registry clone, `<cache_dir>/registry`, is 0700 as well, as git keeps the URL as given in its `.git/config`; a wider one is narrowed on its next refresh, and `cache_dir` keeps its mode. `init enclave` writes `registry_url` into the new project's `enclave_manifest.yaml`, which the project commits, with its credentials taken out. Windows has no such modes: there the file takes its folder's access rules.

### Update check (`mintd --version`) ([src/mintd/_release_check.py](src/mintd/_release_check.py))

`mintd --version` and bare `mintd` say on stderr when a newer release is out, with the line that updates. A version newer than the newest release says whether it is a prerelease not yet promoted, withdrawn or not released, and only a withdrawn one gets the line, back to the newest release. They look it up at most once a day (every 10 minutes on a version newer than the newest release), give up after 2 seconds, and say nothing offline, under `--json` or `-q`. `MINTD_NO_UPDATE_CHECK=1` turns the lookup off, and so does a CI run (any value in `CI`).

Why: the lookup reads where `releases/latest` redirects, which needs no token and never names a prerelease, so "newest" is the newest release the maintainer promoted. Only a withdrawn version gets the line because going back is the fix there; anywhere else it would be a downgrade.

### Subprocess seams (`DvcOps`, `RegistryGitOps`, `Fetcher`, `InitOps`)

External commands are spawned behind Protocols that tests replace with fakes: `DvcOps` (dvc); `RegistryGitOps` ([src/mintd/_registry_git_ops.py](src/mintd/_registry_git_ops.py)), git and gh for the catalog client, the catalog cache, and the project-side git calls of `check`, `release`, `register`, `data push`, `data remove` and `import`, plus the producer clone in `clone`; `Fetcher` (the other git reads against producers); `InitOps` (`git init`, `dvc init`, remote setup). `RegistryGitOps` failures become typed exceptions: `GitOpError` (with `RegistryBranchExists`), `GhAuthError`, `GhNotInstalled`, `PRConflictError`. Only five modules are exempt from the lint ban on spawning through `subprocess` directly (`_subprocess`, `_registry_git_ops`, `_init_ops`, `_fast_sync_ops`, `_producer_git_ops`), a list `tests/test_substrate_rules.py` pins. Every dvc spawn uses `dvc_cmd()` (`sys.executable -m dvc`, the dvc in mintd's own env) and `dvc_env()` (`DVC_NO_ANALYTICS=1`); every git spawn uses `git_env()`, which pins git's messages to English.

In a plain run dvc's output streams as it comes, except its error: `SubprocessDvcOps._spawn` runs each dvc call inside `Reporter.dvc_error_held`, which holds back dvc's lines from its first `ERROR:` on. They show at the next line mintd prints, unless that line already quotes them, as the error from a failed dvc call does: dvc's reason shows once, and still shows where mintd words the failure its own way. `-v` streams all of it; `--json` shows none.

Why: one seam normalizes subprocess failures into typed exceptions and lets implementations be swapped without touching callers. mintd parses git's stderr, so a translated `fatal:` line would silently stop matching. dvc telemetry is off because an unannounced outbound request on project creation is a governance question for enclave and lab-only projects.

`git_env()` and `dvc_env()` both set `GIT_ALLOW_PROTOCOL` (`_git_invoke.allowed_protocols`: file, git, http, https and ssh, or an exported list narrowed to those). It outranks any git config, so a catalog or producer URL on `ext::`, which runs the command it names, is refused even where the machine's git allows ext; a custom remote helper's `<name>::` URL is refused too.

### Terminal output (`Reporter`, `for_terminal`) ([src/mintd/_console.py](src/mintd/_console.py))

Every message line (info, success, warning, error, hint, debug, a logged line), a result's text, the spinner label and the progress description go through `for_terminal`. It drops a URL's credentials, and writes each character a terminal acts on or can't print (`unprintable`: a control, a format character such as a right-to-left override, a lone surrogate, a line or paragraph separator), but a newline and a tab, as Python writes it (`\x1b`, `\u202e`). `--json` output is left to `json.dumps`, which writes those as `\u001b`, so a reader decodes them back. Not covered: what `cli.py` and `config_ops.py` write with `print()`, and a child's own output (git, dvc), which passes through as the child wrote it.

### `mintd init`: project types, classification tier, resume sentinel

**Project types and scaffold names**: `mintd init <type> <name>` takes `data`, `code`, `project` or `enclave`. The folder and `full_name` are `data_<name>`, `prj_<name>`, `enclave_<name>`, or the bare name for `code`. `dvc init` runs for every type except `enclave`.

**The data scaffold's pipeline**: `dvc repro` builds `data/final/` from `data/raw/`. The pipeline owns `data/final/`, so a rerun deletes anything placed there by hand. Nothing uploads `data/raw/` on its own: git ignores it, and `dvc repro` records it as an input without caching it, so a teammate's clone can't rerun the pipeline until `mintd data add data/raw` tracks it; `mintd check` warns (`pipeline_input_untracked`) while a pipeline input is tracked by neither. The scaffold's `.gitignore` keeps `data/` out of git, so a data file `git status` lists anywhere else goes to `mintd data add` or `.gitignore` before a commit. Under `results/`, which the scaffold commits with git, `mintd data add` stops (dvc won't write a pointer git ignores), and its hint gives the `git add` line.

**Classification tier** (`labonly` / `public` / `licensed`): chosen at an interactive prompt (non-enclave types; fails without a TTY). It sets the S3 prefix: `lab/<project>/`, `pub/<project>/`, or `<slug>/<project>/` for licensed data, and metadata.json's `governance.classification` (an enclave, which has no prompt, keeps `private`). The cache code reads that prefix from `.dvc/config` and never looks at the tier.

**Resume sentinel** (`.mintd-init-incomplete`): written before the first scaffold file and removed only after a fully successful init. If a later run without `--force` finds it next to a `metadata.json` with the same `full_name`, and every scaffold file is present, init resumes the storage steps instead of refusing on file collisions. A partially rendered tree is still refused (`--force` re-renders it).

Why only `data` must declare a primary: a code/project repo publishes no consumable data product, and an enclave resolves upstream producers' primaries rather than publishing its own. Why a prompt for the tier: the choice is governance-critical and must not be flag-driven. Why a sentinel: its presence makes "this directory is init's own half-finished output" provable rather than inferred.

### v1 → v2 migration (removed)

This mintd doesn't convert v1. `mintd update metadata` and `mintd config setup --migrate-v1` were removed: each prints one line naming mintd 0.18.0, the last release with it, and the `uvx` command that runs that release once from its wheel, and exits 64 before config loads. `register` and `release` refuse a schema-1.x `metadata.json` (a bare `1` or `"1"` included) with the same pointer; another schema that isn't `"2.0"` is refused with no hint. `config setup --set` and `--from` refuse a v1 config with it too, beside the interactive setup, which drops a v1 config's keys. 0.18.0 predates the private config file, so the config it writes is readable by other accounts until this mintd next writes it.

Why removed: the lab's repos and configs are on v2, and 0.18.0's converter refuses some older v1 shapes anyway; a v1 project that is left is moved to v2 by hand.
