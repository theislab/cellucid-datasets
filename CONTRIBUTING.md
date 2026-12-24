# Contributing to the Cellucid demo datasets

Contributions are welcome — corrections to a published dataset, catalog
metadata fixes, and issues about a sample that will not open.

This file focuses on `cellucid-datasets`, the public datasets behind Cellucid's
built-in sample picker, published as Cellucid-ready AnnData Zarr stores.

By participating, you agree to follow the project’s Code of Conduct:
- `CODE_OF_CONDUCT.md`

If you’re reporting a security issue, please follow:
- `SECURITY.md`

---

## Which repo should I contribute to?

Cellucid is split by responsibility:

| Repo | What it is | Contribute here when you… |
|---|---|---|
| `cellucid` | Web app (UI + state + WebGL rendering) | are fixing how the viewer draws, filters, or exports what it loaded |
| `cellucid-python` | Python package + CLI + Sphinx docs | are fixing `prepare`/`serve`, or any documentation page for any repository |
| `cellucid-r` | R package | are changing `cellucid_prepare()` |
| `cellucid-datasets` (this repo) | The published demo catalog | are correcting a published dataset, its catalog entry, or its starting view |
| `cellucid-library` | Gene sets, networks, ligand and receptor pairs, cell type models, gene names and positions, orthologs | are adding or correcting reference data |
| `cellucid-annotation` | Reference layout for annotation repositories | are changing the annotation schema, validation, or workflows |
| `cellucid-demo-custom-datasets` | Worked example of publishing your own datasets | are changing that tutorial or its synthetic examples |

A sample that renders wrongly is usually a viewer issue, not a data issue.
Before opening one here, open the same store locally (**Open…** ›
**Folder…** in the Session panel, or `cellucid serve anndata/<id>.zarr`) and read it with
`anndata.read_zarr`: if it is wrong there too, it is data; if it is only wrong
in the app, it is the app.

---

## What is authored here, and what is generated

Nothing under `anndata/` is written by hand. Every store is produced by a
pinned build and replaced whole, and a sample published as its source file is
placed by a pinned fetch:

- `scripts/build_atlas.py --dataset <id>` builds Garcia, He, Kanemaru and Suo
  from their integrated source files, which are not redistributable and are
  never committed here. `--source-dir` names the directory that holds them.
- `scripts/build_pancreas.py` builds Pancreas end to end, downloading its
  commit-pinned public source.
- `scripts/build_pbmc10k.py` builds PBMC10k-UMAP from the Cell Ranger file
  published in `anndata/`.
- `scripts/build_study.py --dataset <id>` builds Kang, Maynard, Papalexi and Wu
  from their studies' public files, which it downloads where
  `--source-dir/<id>/` does not hold them. A reader a study turns its files
  into cells, counts, a map and, where there is one, a picture of the tissue;
  everything after that is the same for all.
- `scripts/fetch_source_file.py --dataset <id>` downloads the 10x Genomics
  Cell Ranger file of PBMC10k or PBMC5k-protein, checks its byte count and
  SHA-256 against `sources/<id>.json`, and places it unchanged at the path that
  record names (`--from` places a local copy, `--check` verifies the published
  file).

Every build writes `anndata/<id>.zarr` with `cellucid.prepare(format="zarr")` through
`scripts/pinned_build.py`, which refuses to build unless the host, the
interpreter, the exact package set in `requirements-build.lock`, the BLAS
libraries and the processor kernels they chose, and every Cellucid producer
module `prepare()` executes match `sources/build-environment.json`. Each
dataset's `sources/<id>.json` pins its source file by size and SHA-256, every
intermediate the build derives, the `uns['cellucid']` the store carries, and
the digest of every file it writes; the staged store is read back with anndata
(a store of several modalities with mudata) and checked against all of them
before it replaces `anndata/<id>.zarr`.

The host is one machine type, because what a build derives (its neighbor
graph, its UMAPs, Pancreas's velocity) follows the processor and the thread
count: Linux on x86-64 with glibc 2.43, inside the maintainers' `cellucid-dev`
container image, whose `datasets` environment is CPython 3.12.13 with exactly
`requirements-build.lock` and `cellucid` from the sibling checkout, on an AMD
EPYC 9745 processor; the build runs every numerical library on one thread
itself. Anywhere else a build stops before it reads a source and names each
way the host differs; the suites below still verify every published store. In
that environment:

```bash
python -m pip install --requirement requirements-build.lock
python -m pip install --no-deps -e ../cellucid-python
python scripts/build_atlas.py --dataset he --source-dir ../.anndatas --force
```

`--output <folder>` builds a store into another folder (a machine's own disk,
where its many small files are written fast), and
`python scripts/pinned_build.py place --dataset <id> --from <folder>` copies
it into `anndata/` once it is the store `sources/<id>.json` records.

A build that changes a store on purpose runs once with `--record`, which
writes what the build derives (the graph, the embeddings, the velocity
values) and the store measurement into `sources/<id>.json`, and the store's
digest into its catalog entry (`version`), with its cell count (`cells`) and
the dimensions of its maps (`dimensions`); the rest of the record is the
source's and the store contract's, and a recording leaves it as it is. A
second run without `--record` must then reproduce the store byte for byte,
under that version. After a deliberate change to the producer,
`python scripts/pinned_build.py repin-producer` pins the modules `prepare()`
now executes; rebuild every store without `--record` afterwards to show the
change did not reach the bytes. A new build host is recorded with
`python scripts/pinned_build.py repin-host`, run on it, after which every
store is rebuilt there with `--record` and its starting view captured again
(below).

So a fix to a published dataset is a fix to the build that wrote it, plus its
re-recorded `sources/<id>.json` and the regenerated store — never an edit to a
chunk or a metadata file. A hand-edited store is invisible to review, fails
the store digest, and vanishes at the next rebuild.

The maps a store holds are the ones its record names: `obsm`, and
`embedding1d` to `embedding3d` under `defaults`, the ones the app offers. A map
is added or dropped there and by a rebuild, never in the store.

`anndata/datasets.json` is the catalog the app reads (schema 2), in the order
the app lists the samples: each dataset's id, its name, its store folder (or its
one file), a store's `version` (its digest, which names its content: the app
keeps what it reads and computes of a store across visits only under it), its
`cells` and the `dimensions` of its maps (`[]` for a count matrix), which the app
shows before it reads a sample, and its starting view with the view's exact
byte length and SHA-256; a file that names and cites itself nowhere carries its
`citation` and `license` there.
`python scripts/pinned_build.py catalog --dataset <id>` states a sample's version,
cells and maps from its record. It names no `default`: no sample opens until a
person chooses one. A starting view is a session file (format 5) of one
history of one root: the state the sample opens in, with no step.
`scripts/publish_session_preset.mjs` writes `anndata/<id>.cellucid-session`
from a session file you **Save** in the viewer, and repins the catalog entry
beside it:

```bash
node scripts/publish_session_preset.mjs --dataset suo \
    --from ~/Downloads/cellucid-session-2026-11-03.cellucid-session
```

With `--catalog <folder>` it does the same for a dataset of any other folder
that holds a `datasets.json`: a lab's own catalog. The app makes that file
itself, with the entry to paste (**Save…**, **Keep**: **Starting view**).

A starting view is a capture of the viewer, so it is captured again whenever
the viewer's session format or a sample changes. The starting views are one
review pass: when one is captured, all are, together, with the view each was
reviewed in (its flat map and its coloring; the camera is the viewer's own):

```bash
node scripts/recapture_session_presets.mjs
```

It does for every sample what these two commands do for one.
`scripts/capture_session_preset.mjs` captures a view without anybody clicking:
it serves the viewer checkout beside this repository and this repository on
loopback, opens the sample from the local catalog in headless Chromium (which
puts back the view the catalog names, as the published site does, before the
sample's history starts), and saves it with the viewer's own **Save**:

```bash
node scripts/capture_session_preset.mjs --dataset pancreas \
    --enable X_pca:0,1 --out /tmp/pancreas.cellucid-session
node scripts/publish_session_preset.mjs --dataset pancreas \
    --from /tmp/pancreas.cellucid-session
```

`--enable <obsm key>:<columns>` adds a representation to the data mapping
before saving; the Pancreas view enables the first two components of its PCA,
which is its latent space and is not shown on its own. The publisher accepts a
capture in the store's default data mapping with, at most, further
representations enabled. `--action '{"type": …, "params": …}'` dispatches one
of the viewer's actions before saving (repeatable, in order), so a view can be
changed without clicking — `color.by` to color it, `camera.set` to frame it,
`setting.set` for a render setting:

```bash
node scripts/capture_session_preset.mjs --dataset he --out /tmp/he.cellucid-session \
    --action '{"type":"color.by","params":{"field":{"source":"obs","key":"cell_type"}}}'
```

Each action is a step of the saved history; publishing keeps the state they
lead to. To change the view by hand instead — the camera, the colored field —
open the sample in the app, frame it, choose **Save**, and publish that file.

A starting view records the cell-order digest of the map it was
captured on, so after a rebuild that moved a store's cells the viewer does not
apply it to the new store, and after a change of its session format it cannot
read it. A capture that starts from such a view is refused.
`--from-opening` starts from the viewer's own opening instead, as if the
catalog named no view; restate the reviewed view on top of it with
`--action`: its map (`view.embedding.default`) and its coloring (`color.by`).
That is what `recapture_session_presets.mjs` does, and where a sample's reviewed
view is written down. The camera is left as the viewer opens it, at the distance
that holds the box every map is scaled to: a map computed next is seen whole
too. A setting nobody chose is saved
as `automatic`, not as what the page chose on the machine of the capture.

Then check the whole catalog in the viewer, end to end:

```bash
node scripts/verify_catalog.mjs --screenshots /tmp/cellucid-catalog
```

It opens every sample through the sample picker against the local catalog
(`?sampleCatalog=`), waits for each opening to end as the web suite does (its
gene list read and its history begun), checks that the page read the starting
view the catalog names and that the history begins at its one root, every part
of the state the file holds its value, then the camera, the data mapping and
the colored field, or the empty view of a sample that stores no embedding,
colors by
another field where there is one and by a gene, refuses any failure
notification or page error, and prints how long each step took. Both scripts
need the viewer checked out beside this repository with its dependencies
installed (`npm ci`). Every script here and the preset contract read the
viewer from `../cellucid`, or from the checkout `CELLUCID_WEB_ROOT`
names — a worktree of the viewer whose session format changes before it
lands, so the starting views are captured and checked against it in the same
change:

```bash
CELLUCID_WEB_ROOT=<worktree of cellucid> \
    node --test tests/session-presets-contract.test.mjs
```

A test that needs the viewer or `cellucid-python` skips when that checkout is
absent, unless `CELLUCID_REQUIRE_SIBLINGS=1` is set, which makes its absence a
failure; CI sets it and checks both out at `main`.

Do not rename a save and commit it. A save differs from a published preset in
two ways, and the viewer refuses both while the file still looks perfectly
valid:

- **History.** A save holds everything done with the sample: its histories and
  their steps, the cells it was open on, the person's own layout (panels,
  sidebar, theme). A
  published preset is one history of one root, with no source, no cells and no
  layout. It keeps the page chrome the save carries beside its history (the
  selection tool the view was reviewed in, `chrome`), which the viewer puts
  back once the view is shown. Publishing makes the save's head that root; it refuses a capture
  whose steps made content — highlights, gene sets, a camera path, cells
  hidden by hand, renamed or user-made fields — naming it.
- **Identity.** A save records where it was taken (a local folder, a served
  copy) and the dataset id that source gave it, while the catalog serves the
  store under its own id. The viewer compares both before applying a published
  default, so a save committed as-is is refused on every open.

The script imports both rules from the viewer checkout rather than restating
them (`trimToPublishedDefault`, `assertPublishedDefaultProfile`). It restates
the identity only after re-deriving the store's cell and gene counts, the data
mapping the viewer opens it with, and the cell-order digest of the coordinates
it holds, so a capture taken against different data is refused instead of
relabeled; and it reads its own output back the way the viewer reads a
starting view before writing. The reviewed camera pinned in
`tests/session-presets-contract.test.mjs` stays a manual pin: it records that
somebody looked at the view.

Because this repository is served straight off its default branch, a commit here
is live as soon as it is pushed, before the web app that reads it (which waits
for its tests: [Releasing Cellucid](https://docs.cellucid.com/en/latest/contributing/releasing.html)). A hook checks the published starting views
before the commit exists rather than after it is public — it runs the preset
contract and only when a view or the catalog is staged. Install it once per
clone:

```bash
git config core.hooksPath .githooks
```

---

## Data terms

The datasets in this repository are redistributed from published third-party
studies and stay under the terms of those studies, which `sources/<id>.json`
states with what of a study was taken and what was changed. `LICENSE` sets out the split
between them and this repository's own material, and each store names its
upstream in `uns['cellucid']` under `source` and `citation`. Do not add a
dataset here without recording both.

---

## Testing & validation

Node.js 26 or newer is required, as for the web app (CI runs Node 26 on Linux, macOS and Windows). From the repository root:

```bash
node --test tests/catalog-contract.test.mjs \
  tests/repository-organization-contract.test.mjs \
  tests/session-presets-contract.test.mjs
python -m unittest tests/test_pinned_build_publish.py
python -m pip install --constraint requirements-build.lock anndata mudata zarr numcodecs scanpy
python -m unittest tests/test_anndata_stores.py
```

These are the same commands `.github/workflows/test.yml` runs, so a green local
run is the same check CI applies. `tests/repository-organization-contract.test.mjs`
also asserts that every suite in `tests/` is named by every workflow, so a new
suite has to be added to the workflow command in the same change.

The stores are opened at the versions `requirements-build.lock` pins, the ones
they were built at: the lock is the install's constraint, so the packages named
and those they need come at its versions. The lock is the one place a version
is written; the same suite fails on a `pip install`, in a workflow or a guide
here, that names a version of its own or installs without the lock.

The suites read the repository as it is on disk: they open every store the
catalog lists, compare it byte for byte with the build record in `sources/`,
decode every starting view, and sweep every text artifact for CRLF bytes.

---

## Comments say what the code does

A comment in a script, a test or a workflow says what the code does and why it
must be so, in the present tense: the invariant it keeps, the failure it
prevents, the unit of a number. It holds no CI run number, no finding, audit or
plan id, no date of our own work, no story of what was tried, and no path into a
repository the reader cannot open. That history goes to the build record
(`sources/<id>.json`) or, for the contract itself, to the Cellucid-ready AnnData
specification in `cellucid-python/docs`, in plain words with its date.

---

## PR guidelines

- Keep PRs small and focused (one dataset, or one contract).
- Include what changed, why, and how to verify it in the viewer.
- Regenerate rather than patch: attach the build diff and the re-recorded
  `sources/<id>.json` alongside the changed store.
- If a change alters what the catalog advertises, update `README.md` in the same
  change — a suite checks that the README names every catalogued sample.
