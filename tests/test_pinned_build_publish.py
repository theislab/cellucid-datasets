"""Failure-preservation tests for the publishers every sample goes through.

The staged publisher every store build uses (``pinned_build.py``), with the
recording of what a build derives and the placing of a store built elsewhere;
the host check every build starts with; and the fetch that places a sample
published as its source file (``fetch_source_file.py``), which publishes
through the same lock; the naming of the atlases' genes by HGNC, then by one
Ensembl release (``gene_symbols.py``), which publishes every gene; and the
choice of Suo's published genes, its most variable ones
(``gene_selection.py``).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT / "scripts"))

import fetch_source_file as fetch  # noqa: E402
import gene_selection  # noqa: E402
import gene_symbols  # noqa: E402
import pinned_build as builder  # noqa: E402


class PinnedPublishTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix=".pinned-publish-test-",
            dir=REPOSITORY_ROOT,
        )
        self.parent = Path(self.temporary.name)
        self.target = self.parent / "pancreas.zarr"
        self.target.mkdir()
        (self.target / ".zgroup").write_bytes(b"old-store")
        nested = self.target / "obs"
        nested.mkdir()
        (nested / "0").write_bytes(b"old-chunk")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _assert_no_sidecar_survives(self) -> None:
        """No hidden sibling of the published store may outlive a publication.

        The assertion covers every hidden entry rather than one known name
        shape: a stage, a set-aside store, a publication lock, and the
        ``.<name>.<pid>.partial`` that ``cellucid.prepare()`` writes before it
        moves a store into place.
        """
        self.assertEqual(
            sorted(path.name for path in self.parent.iterdir() if path.name.startswith(".")),
            [],
        )

    def _assert_old_store_intact(self) -> None:
        self.assertEqual((self.target / ".zgroup").read_bytes(), b"old-store")
        self.assertEqual((self.target / "obs" / "0").read_bytes(), b"old-chunk")
        self._assert_no_sidecar_survives()

    @staticmethod
    def _write_candidate(stage: Path) -> None:
        # prepare() creates the store itself and refuses a path that exists.
        stage.mkdir()
        (stage / ".zgroup").write_bytes(b"new-store")
        (stage / "obsm").mkdir()
        (stage / "obsm" / "0.0").write_bytes(b"new-chunk")

    def test_validation_failure_preserves_prior_store_and_cleans_stage(self) -> None:
        def reject_candidate(_stage: Path) -> None:
            raise ValueError("expected store digest mismatch")

        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            builder.stage_validate_publish(
                self.target,
                force=True,
                writer=self._write_candidate,
                validator=reject_candidate,
            )
        self._assert_old_store_intact()

    def test_writer_failure_preserves_prior_store_and_cleans_stage(self) -> None:
        def fail_half_way(stage: Path) -> None:
            stage.mkdir()
            (stage / ".zgroup").write_bytes(b"half-written")
            raise RuntimeError("injected writer failure")

        with self.assertRaisesRegex(RuntimeError, "injected writer failure"):
            builder.stage_validate_publish(
                self.target,
                force=True,
                writer=fail_half_way,
                validator=lambda _stage: None,
            )
        self._assert_old_store_intact()

    def test_a_writer_that_creates_no_stage_publishes_nothing(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "did not create the stage"):
            builder.stage_validate_publish(
                self.target,
                force=True,
                writer=lambda _stage: None,
                validator=lambda _stage: None,
            )
        self._assert_old_store_intact()

    def test_publish_failure_rolls_back_and_cleans_stage_backup_and_lock(self) -> None:
        def fail_stage_swap(source: Path, destination: Path) -> None:
            if source == builder.stage_path(self.target) and destination == self.target:
                raise OSError("injected stage publication failure")
            os.replace(source, destination)

        with self.assertRaisesRegex(OSError, "injected stage publication failure"):
            builder.stage_validate_publish(
                self.target,
                force=True,
                writer=self._write_candidate,
                validator=lambda _stage: None,
                replace=fail_stage_swap,
            )
        self._assert_old_store_intact()

    def test_success_replaces_store_and_returns_the_measurement(self) -> None:
        measured = builder.stage_validate_publish(
            self.target,
            force=True,
            writer=self._write_candidate,
            validator=lambda stage: builder.store_digest(stage),
        )
        self.assertEqual((self.target / ".zgroup").read_bytes(), b"new-store")
        self.assertEqual((self.target / "obsm" / "0.0").read_bytes(), b"new-chunk")
        self.assertFalse((self.target / "obs").exists())
        self.assertEqual(measured, builder.store_digest(self.target))
        self._assert_no_sidecar_survives()

    def test_repeated_publications_stage_under_one_reused_name(self) -> None:
        """Every publication stages under the same fixed sibling name.

        A stage under a fresh random name would leave one more hidden tree
        beside the stores for every run that crashed, under a name nothing
        looks for; a fixed name is found, and refused, by the next run.
        """
        staged: list[Path] = []

        def record_stage(stage: Path) -> None:
            staged.append(stage)
            self._write_candidate(stage)

        for _ in range(3):
            builder.stage_validate_publish(
                self.target,
                force=True,
                writer=record_stage,
                validator=lambda _stage: None,
            )

        expected = self.parent / ".stage.pancreas.zarr"
        self.assertEqual(staged, [expected, expected, expected])
        self.assertEqual(builder.stage_path(self.target), expected)
        self.assertTrue(expected.name.endswith(builder.STORE_SUFFIX))
        self._assert_no_sidecar_survives()

    def test_interrupted_stage_blocks_the_next_publication(self) -> None:
        """A stage left behind is reported, never published into or discarded."""
        abandoned = builder.stage_path(self.target)
        abandoned.mkdir()
        (abandoned / "half-written").write_bytes(b"interrupted")

        with self.assertRaisesRegex(RuntimeError, "interrupted publication"):
            builder.stage_validate_publish(
                self.target,
                force=True,
                writer=self._write_candidate,
                validator=lambda _stage: None,
            )

        self.assertEqual((abandoned / "half-written").read_bytes(), b"interrupted")
        self.assertEqual((self.target / ".zgroup").read_bytes(), b"old-store")

    def test_post_commit_cleanup_failure_never_restores_partial_backup(self) -> None:
        original_remove = builder.safe_remove_sibling_tree
        injected = False

        def fail_backup_cleanup_once(path: Path, *, target: Path, role: str) -> None:
            nonlocal injected
            if role == "backup" and not injected:
                injected = True
                (path / "obs" / "0").unlink()
                raise OSError("injected post-commit backup cleanup failure")
            original_remove(path, target=target, role=role)

        with (
            patch.object(builder, "safe_remove_sibling_tree", side_effect=fail_backup_cleanup_once),
            self.assertRaisesRegex(OSError, "injected post-commit backup cleanup failure"),
        ):
            builder.stage_validate_publish(
                self.target,
                force=True,
                writer=self._write_candidate,
                validator=lambda _stage: None,
            )

        self.assertEqual((self.target / ".zgroup").read_bytes(), b"new-store")
        self.assertEqual((self.target / "obsm" / "0.0").read_bytes(), b"new-chunk")
        self.assertFalse((self.target / "obs").exists())
        self._assert_no_sidecar_survives()

    def test_symlink_and_broken_symlink_targets_are_rejected(self) -> None:
        real_target = self.parent / "real.zarr"
        real_target.mkdir()
        symlink_target = self.parent / "linked.zarr"
        symlink_target.symlink_to(real_target, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            builder.preflight_output(symlink_target, force=True)

        broken_target = self.parent / "broken.zarr"
        broken_target.symlink_to(self.parent / "missing", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            builder.preflight_output(broken_target, force=True)

    def test_output_must_be_a_zarr_store_folder(self) -> None:
        with self.assertRaisesRegex(ValueError, "Zarr store folder"):
            builder.preflight_output(self.parent / "pancreas", force=True)
        with self.assertRaisesRegex(ValueError, "Zarr store folder"):
            builder.preflight_output(self.parent / ".zarr", force=True)

    def test_store_digest_covers_every_file_path_and_size(self) -> None:
        baseline = builder.store_digest(self.target)
        self.assertEqual(baseline["file_count"], 2)
        self.assertEqual(baseline["total_bytes"], len(b"old-store") + len(b"old-chunk"))
        (self.target / "obs" / "0").rename(self.target / "obs" / "1")
        renamed = builder.store_digest(self.target)
        self.assertEqual(renamed["total_bytes"], baseline["total_bytes"])
        self.assertNotEqual(renamed["sha256"], baseline["sha256"])

    def test_store_digest_refuses_a_file_github_cannot_hold(self) -> None:
        with (self.target / "obs" / "0").open("wb") as handle:
            handle.truncate(builder.GITHUB_MAX_FILE_BYTES)
        builder.store_digest(self.target)
        with (self.target / "obs" / "0").open("wb") as handle:
            handle.truncate(builder.GITHUB_MAX_FILE_BYTES + 1)
        with self.assertRaisesRegex(ValueError, "GitHub refuses a file larger than"):
            builder.store_digest(self.target)

    def test_store_digest_refuses_a_symbolic_link(self) -> None:
        (self.target / "linked").symlink_to(self.target / ".zgroup")
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            builder.store_digest(self.target)

    def test_consolidated_metadata_must_state_every_document(self) -> None:
        store = self.parent / "consolidated.zarr"
        (store / "obs").mkdir(parents=True)
        documents = {
            ".zgroup": {"zarr_format": 2},
            ".zattrs": {"encoding-type": "anndata", "encoding-version": "0.1.0"},
            "obs/.zgroup": {"zarr_format": 2},
        }
        for relative, document in documents.items():
            (store / relative).write_text(json.dumps(document), encoding="utf-8")

        def consolidate(metadata: dict) -> None:
            (store / ".zmetadata").write_text(
                json.dumps({"zarr_consolidated_format": 1, "metadata": metadata}), encoding="utf-8"
            )

        consolidate(documents)
        builder.require_consolidated_metadata(store)
        consolidate({key: value for key, value in documents.items() if key != "obs/.zgroup"})
        with self.assertRaisesRegex(ValueError, "consolidated metadata documents"):
            builder.require_consolidated_metadata(store)
        consolidate({**documents, ".zattrs": {"encoding-type": "anndata"}})
        with self.assertRaisesRegex(ValueError, "consolidated .zattrs"):
            builder.require_consolidated_metadata(store)

    def _catalog(self) -> Path:
        """A catalog of one store and one file, as the published one lists them."""
        path = self.parent / "datasets.json"
        catalog = {
            "schema": 2,
            "datasets": [
                {"id": "pancreas", "name": "Pancreas", "path": "pancreas.zarr/", "session": {"path": "pancreas.cellucid-session", "bytes": 1, "sha256": "b" * 64}},
                {"id": "pbmc10k", "name": "PBMC", "path": "pbmc.h5"},
            ],
        }
        path.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
        return path

    @staticmethod
    def _record(sha256: str = "c" * 64, *, maps: tuple[int, ...] = (2,), cells: int = 7) -> dict:
        """What a store's record says that the catalog repeats."""
        measured = {"expression": {"shape": [cells, 3]}, "store": {"file_count": 2, "total_bytes": 18, "sha256": sha256}}
        defaults = {f"embedding{dimension}d": f"X_{dimension}" for dimension in maps}
        return {"anndata_contract": {"uns_cellucid": {"defaults": defaults}, "recorded": measured}}

    def test_record_measurement_is_only_ever_compared_once_recorded(self) -> None:
        catalog = self._catalog()
        with self.assertRaisesRegex(ValueError, "records no store yet"):
            builder.require_recorded("pancreas", {"recorded": None}, {"store": {}}, catalog_path=catalog)
        contract = self._record()["anndata_contract"]
        recorded = contract["recorded"]
        # A store whose catalog names no version, or another, is not the one recorded there.
        with self.assertRaisesRegex(ValueError, "pancreas version in datasets.json"):
            builder.require_recorded("pancreas", contract, recorded, catalog_path=catalog)
        for key, stated in (("cells", self._record(cells=8)), ("dimensions", self._record(maps=(2, 3)))):
            builder.write_catalog_facts("pancreas", stated, catalog_path=catalog)
            with self.assertRaisesRegex(ValueError, f"pancreas {key} in datasets.json"):
                builder.require_recorded("pancreas", contract, recorded, catalog_path=catalog)
        builder.write_catalog_facts("pancreas", self._record(), catalog_path=catalog)
        builder.require_recorded("pancreas", contract, recorded, catalog_path=catalog)
        with self.assertRaisesRegex(ValueError, "store measurement"):
            builder.require_recorded("pancreas", contract, {"store": {"sha256": "d" * 64}}, catalog_path=catalog)

    def test_the_catalog_states_a_sample_after_its_path(self) -> None:
        catalog = self._catalog()
        builder.write_catalog_facts("pancreas", self._record(maps=(1, 2, 3)), catalog_path=catalog)
        builder.write_catalog_facts("pancreas", self._record("e" * 64), catalog_path=catalog)
        # A file as its publisher serves it has no version of ours, and no map.
        builder.write_catalog_facts("pbmc10k", {"input_contract": {"n_cells": 5}}, catalog_path=catalog)
        written = json.loads(catalog.read_text(encoding="utf-8"))
        self.assertEqual(
            list(written["datasets"][0]), ["id", "name", "path", "version", "cells", "dimensions", "session"]
        )
        self.assertEqual([written["datasets"][0][key] for key in ("version", "cells", "dimensions")], ["e" * 64, 7, [2]])
        self.assertEqual(
            written["datasets"][1], {"id": "pbmc10k", "name": "PBMC", "path": "pbmc.h5", "cells": 5, "dimensions": []}
        )
        # A MuData's modalities hold the same cells: the first one's count is the sample's.
        several = self._record()
        recorded = several["anndata_contract"]["recorded"]
        recorded["modalities"] = {"rna": {"expression": recorded.pop("expression")}, "prot": {"expression": {"shape": [7, 4]}}}
        self.assertEqual(builder.catalog_facts(several), {"cells": 7, "dimensions": [2]})
        # Two-space JSON and one trailing newline, as the catalog's other writer writes it.
        self.assertEqual(catalog.read_text(encoding="utf-8"), json.dumps(written, indent=2) + "\n")
        with self.assertRaisesRegex(ValueError, "a file's version is its host's"):
            builder.write_catalog_facts("pbmc10k", self._record(), catalog_path=catalog)
        with self.assertRaisesRegex(ValueError, "64 lowercase hexadecimal"):
            builder.write_catalog_facts("pancreas", self._record("C" * 64), catalog_path=catalog)
        with self.assertRaisesRegex(ValueError, "lists no dataset 'garcia'"):
            builder.write_catalog_facts("garcia", self._record(), catalog_path=catalog)

    def test_catalog_writers_wait_for_each_other(self) -> None:
        """Builds of several stores write one catalog: each waits while another holds it."""
        catalog = self._catalog()
        lock = self.parent / ".datasets.json.lock"
        lock.write_bytes(b"")
        with (
            patch.object(builder, "CATALOG_LOCK_WAIT_SECONDS", 0.5),
            self.assertRaisesRegex(TimeoutError, str(lock)),
        ):
            builder.write_catalog_facts("pancreas", self._record(), catalog_path=catalog)
        self.assertNotIn("version", json.loads(catalog.read_text(encoding="utf-8"))["datasets"][0])
        released = threading.Timer(0.3, lock.unlink)
        released.start()
        builder.write_catalog_facts("pancreas", self._record(), catalog_path=catalog)
        released.join()
        self.assertEqual(json.loads(catalog.read_text(encoding="utf-8"))["datasets"][0]["version"], "c" * 64)
        self._assert_no_sidecar_survives()

    def _provenance(self, sources: Path) -> dict:
        """A build record: its source, what the build derives, a warning per derived gene, the store's contract."""
        provenance = {
            "schema_version": builder.PROVENANCE_SCHEMA_VERSION,
            "dataset_id": "pancreas",
            "source": {"sha256": "a" * 64},
            "analysis_contract": {"graph": {"n_neighbors": 15, "nnz": 10}},
            "warning_contract": {"fit": {"count": 3}},
            "anndata_contract": {
                "store": "anndata/pancreas.zarr", "uns_cellucid": {"defaults": {"embedding2d": "X_umap"}}, "recorded": None,
            },
        }
        (sources / "pancreas.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
        return provenance

    def test_a_recording_writes_what_the_build_derived_and_nothing_else(self) -> None:
        sources = self.parent / "sources"
        sources.mkdir()
        catalog = self._catalog()
        provenance = self._provenance(sources)
        recording = builder.Derivation(record=True)
        recording.value("graph nnz", 12, provenance["analysis_contract"]["graph"], "nnz")
        recording.value("fit warnings", 4, provenance["warning_contract"]["fit"], "count")
        measured = self._record()["anndata_contract"]["recorded"]
        with redirect_stdout(io.StringIO()):
            builder.record_measurement("pancreas", provenance, measured, catalog_path=catalog, sources_root=sources)

        written = json.loads((sources / "pancreas.json").read_text(encoding="utf-8"))
        self.assertEqual(written["analysis_contract"]["graph"], {"n_neighbors": 15, "nnz": 12})
        self.assertEqual(written["warning_contract"]["fit"], {"count": 4})
        self.assertEqual(written["anndata_contract"]["recorded"], measured)
        stated = json.loads(catalog.read_text(encoding="utf-8"))["datasets"][0]
        self.assertEqual([stated[key] for key in ("version", "cells", "dimensions")], ["c" * 64, 7, [2]])

        # A rebuild requires every derived value exactly as recorded.
        rebuild = builder.Derivation(record=False)
        rebuild.value("graph nnz", 12, written["analysis_contract"]["graph"], "nnz")
        with self.assertRaises(ValueError):
            rebuild.value("graph nnz", 13, written["analysis_contract"]["graph"], "nnz")

        # The rest of the record is the source's and the store contract's, which a build reads and never changes.
        for section, change in (
            ("source", {"sha256": "d" * 64}),
            ("anndata_contract", {**written["anndata_contract"], "store": "anndata/elsewhere.zarr"}),
        ):
            changed = json.loads(json.dumps(written))
            changed[section] = change
            with self.subTest(section=section), self.assertRaisesRegex(ValueError, section):
                builder.record_measurement("pancreas", changed, measured, catalog_path=catalog, sources_root=sources)
            self.assertEqual(json.loads((sources / "pancreas.json").read_text(encoding="utf-8")), written)
        self._assert_no_sidecar_survives()

    def _built_store(self) -> Path:
        """A store a build wrote elsewhere (a node's own disk), published files' modes and all."""
        built = self.parent / "elsewhere" / "pancreas.zarr"
        (built / "obsm").mkdir(parents=True)
        (built / ".zgroup").write_bytes(b"built-store")
        (built / "obsm" / "0.0").write_bytes(b"built-chunk")
        for path in (built / ".zgroup", built / "obsm" / "0.0"):
            path.chmod(0o644)
        return built

    def test_a_store_built_elsewhere_is_placed_only_as_the_recorded_one(self) -> None:
        built = self._built_store()
        recorded = builder.store_digest(built)
        for record, version in (
            ({**recorded, "sha256": "d" * 64}, "d" * 64),
            (recorded, "e" * 64),
            (recorded, None),
        ):
            with self.subTest(record=record["sha256"], version=version), self.assertRaises(ValueError):
                builder.place_store(built, self.target, recorded=record, version=version)
            self._assert_old_store_intact()

        measured = builder.place_store(built, self.target, recorded=recorded, version=recorded["sha256"])
        self.assertEqual(measured, recorded)
        self.assertEqual(builder.store_digest(self.target), recorded)
        self.assertEqual((self.target / "obsm" / "0.0").read_bytes(), b"built-chunk")
        self.assertFalse((self.target / "obs").exists())
        self.assertEqual(builder.store_digest(built), recorded, "the built store is copied, not moved")
        self._assert_no_sidecar_survives()


class BuildHostTests(unittest.TestCase):
    """The one host every store is built on: recorded by what it is, refused by every way another differs."""

    RECORDED = {
        "platform_system": "Linux",
        "platform_machine": "x86_64",
        "libc": "glibc 2.43",
        "cpu_model": "AMD EPYC 9745 128-Core Processor",
        "image": {"name": "cellucid-dev", "base_digest": "sha256:" + "a" * 64, "ubuntu_snapshot": "20261219T000000Z"},
        "conda_packages": ["libzlib 1.3.2 h0", "python 3.12.13 h1_cpython"],
    }

    def test_the_recorded_host_builds(self) -> None:
        builder.require_host(dict(self.RECORDED), {**self.RECORDED, "zlib_runtime_version": "1.3.2"})

    def test_another_host_is_refused_naming_every_way_it_differs(self) -> None:
        here = {
            **self.RECORDED,
            "cpu_model": "Intel(R) Xeon(R) Gold 6248R CPU @ 3.00GHz",
            "image": None,
            "conda_packages": ["libzlib 1.3.1 h0", "python 3.12.13 h1_cpython"],
        }
        with self.assertRaises(RuntimeError) as raised:
            builder.require_host(here, self.RECORDED)
        message = str(raised.exception)
        for named in (here["cpu_model"], self.RECORDED["cpu_model"], "libzlib 1.3.1 h0", "libzlib 1.3.2 h0", "cellucid-dev"):
            self.assertIn(named, message)
        for unchanged in (self.RECORDED["libc"], "python 3.12.13 h1_cpython"):
            self.assertNotIn(unchanged, message)

    def test_the_host_is_measured_by_its_image_labels_and_conda_records(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            labels = root / "labels.json"
            self.assertIsNone(builder.image_identity(labels), "outside an image")
            # An image built again from the same definition differs only in its build date.
            for build_date in ("one day", "another day"):
                labels.write_text(json.dumps({
                    "org.cellucid.image": "cellucid-dev",
                    "org.cellucid.base.digest": self.RECORDED["image"]["base_digest"],
                    "org.cellucid.ubuntu-snapshot": "20261219T000000Z",
                    "org.label-schema.build-date": build_date,
                }), encoding="utf-8")
                self.assertEqual(builder.image_identity(labels), self.RECORDED["image"])

            self.assertEqual(builder.conda_packages(root), [], "outside a conda environment")
            meta = root / "conda-meta"
            meta.mkdir()
            for name, version, build in (("python", "3.12.13", "h1_cpython"), ("libzlib", "1.3.2", "h0")):
                (meta / f"{name}-{version}-{build}.json").write_text(
                    json.dumps({"name": name, "version": version, "build": build, "files": []}), encoding="utf-8"
                )
            (meta / "history").write_text("==> 2026-12-19 <==\n", encoding="utf-8")
            self.assertEqual(builder.conda_packages(root), self.RECORDED["conda_packages"])

    def test_the_environment_record_holds_everything_the_host_is_checked_by(self) -> None:
        environment = builder.load_environment()
        self.assertLessEqual(set(builder.HOST_FIELDS), set(environment))
        self.assertTrue(environment["blas"])
        for pool in environment["blas"]:
            self.assertEqual(sorted(pool), sorted(builder.BLAS_KEYS))


class SourceFilePublishTests(unittest.TestCase):
    """A sample that is its source file: placed unchanged, or not at all."""

    SOURCE = b"\x89HDF\r\n\x1a\nthe publisher's bytes"

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix=".pinned-publish-test-",
            dir=REPOSITORY_ROOT,
        )
        self.parent = Path(self.temporary.name)
        upstream = self.parent / "upstream"
        upstream.mkdir()
        self.upstream = upstream / "counts.h5"
        self.upstream.write_bytes(self.SOURCE)
        self.published = self.parent / "anndata"
        self.published.mkdir()
        self.target = self.published / "sample.h5"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _record(self, *, source: bytes | None = None) -> dict:
        pinned = self.SOURCE if source is None else source
        return {
            "source": {
                "url": self.upstream.as_uri(),
                "size_bytes": len(pinned),
                "sha256": hashlib.sha256(pinned).hexdigest(),
            },
            "published_file": {"path": "anndata/sample.h5"},
        }

    def _assert_no_sidecar_survives(self) -> None:
        self.assertEqual(
            sorted(path.name for path in self.published.iterdir() if path.name.startswith(".")),
            [],
        )

    def test_the_recorded_source_is_placed_unchanged_once(self) -> None:
        record = self._record()
        self.assertEqual(fetch.published_path(record, root=self.parent), self.target)
        self.assertEqual(fetch.publish_source_file(record, self.target), "placed")
        self.assertEqual(self.target.read_bytes(), self.SOURCE)
        self._assert_no_sidecar_survives()
        fetch.check_published_file(record, self.target)
        self.assertEqual(fetch.publish_source_file(record, self.target), "in place")
        self._assert_no_sidecar_survives()

    def test_a_local_copy_is_placed_as_the_download_would_be(self) -> None:
        record = self._record()
        record["source"]["url"] = "https://unreachable.invalid/counts.h5"
        self.assertEqual(fetch.publish_source_file(record, self.target, local=self.upstream), "placed")
        self.assertEqual(self.target.read_bytes(), self.SOURCE)
        self._assert_no_sidecar_survives()

    def test_other_bytes_never_replace_the_published_file(self) -> None:
        self.target.write_bytes(b"the published file")
        for pinned in (self.SOURCE + b"!", self.SOURCE[:-1] + b"?"):
            with self.subTest(pinned=pinned), self.assertRaisesRegex(ValueError, "byte count|SHA-256"):
                fetch.publish_source_file(self._record(source=pinned), self.target, force=True)
            self.assertEqual(self.target.read_bytes(), b"the published file")
            self._assert_no_sidecar_survives()

    def test_a_published_file_with_other_bytes_is_replaced_only_when_forced(self) -> None:
        self.target.write_bytes(b"an older copy")
        with self.assertRaisesRegex(FileExistsError, "--force"):
            fetch.publish_source_file(self._record(), self.target)
        self.assertEqual(self.target.read_bytes(), b"an older copy")
        self.assertEqual(fetch.publish_source_file(self._record(), self.target, force=True), "placed")
        self.assertEqual(self.target.read_bytes(), self.SOURCE)
        self._assert_no_sidecar_survives()

    def test_an_interrupted_download_blocks_the_next_one(self) -> None:
        fetch.partial_path(self.target).write_bytes(b"half")
        with self.assertRaisesRegex(RuntimeError, "interrupted run"):
            fetch.publish_source_file(self._record(), self.target)
        self.assertFalse(self.target.exists())

    def test_the_check_refuses_a_published_file_that_changed(self) -> None:
        record = self._record()
        fetch.publish_source_file(record, self.target)
        self.target.write_bytes(self.SOURCE[:-1] + b"X")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            fetch.check_published_file(record, self.target)

    def test_the_record_publishes_a_plain_file_directly_in_anndata(self) -> None:
        for path in ("sample.h5", "anndata/nested/sample.h5", "anndata/.hidden.h5", "/anndata/sample.h5"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "directly in anndata"):
                fetch.published_path({"published_file": {"path": path}}, root=self.parent)


def _gtf_gene(accession: str, version: int, name: str | None) -> str:
    attributes = f'gene_id "{accession}"; gene_version "{version}"; '
    if name is not None:
        attributes += f'gene_name "{name}"; '
    attributes += 'gene_source "ensembl_havana"; gene_biotype "protein_coding";'
    return "\t".join(["6", "ensembl_havana", "gene", "1", "100", ".", "+", ".", attributes]) + "\n"


def _hgnc_set(*rows: tuple[str, str]) -> list[str]:
    lines = ["hgnc_id\tsymbol\tstatus\tensembl_gene_id\n"]
    lines += [f"HGNC:{index}\t{symbol}\tApproved\t{gene}\n" for index, (symbol, gene) in enumerate(rows, 1)]
    return lines


class GeneSymbolTests(unittest.TestCase):
    """The atlases' genes, named by HGNC, then by one Ensembl release: every gene published."""

    RELEASE = (
        "#!genome-build GRCh38.p13\n",
        _gtf_gene("ENSG00000156738", 18, "MS4A1"),
        "6\tensembl_havana\ttranscript\t1\t100\t.\t+\t.\tgene_id \"ENSG00000156738\"; gene_version \"18\";\n",
        _gtf_gene("ENSG00000198851", 10, "CD3E"),
        _gtf_gene("ENSG00000000460", 17, "C1orf112"),
        _gtf_gene("ENSG00000230001", 2, None),
        _gtf_gene("ENSG00000201001", 1, "Y_RNA"),
        _gtf_gene("ENSG00000201002", 1, "Y_RNA"),
        _gtf_gene("ENSG00000230002", 1, "ENSG00000230002"),
    )
    APPROVED = _hgnc_set(
        ("MS4A1", "ENSG00000156738"),
        ("FIRRM", "ENSG00000000460"),  # renamed since the Ensembl release
        ("LINC03068", "ENSG00000234311"),  # named after the Ensembl release
        ("TWO", "ENSG00000240001"),  # one gene, two approved symbols: neither
        ("SYMBOLS", "ENSG00000240001"),
        ("NOGENE", ""),
    )

    def test_every_gene_is_published_by_its_symbol_or_its_accession(self) -> None:
        approved = gene_symbols.read_approved_symbols(self.APPROVED)
        release = gene_symbols.read_gene_names(self.RELEASE)
        upstream = [
            "ENSG00000156738.18",  # both name it
            "ENSG00000000460.17",  # HGNC's symbol of today wins
            "ENSG00000234311.1",  # only HGNC names it
            "ENSG00000198851.9",  # only Ensembl names it, at version 10
            "ENSG00000240001.3",  # two HGNC symbols, not in the Ensembl release
            "ENSG00000230001.2",  # a gene neither names
            "ENSG00000201001.1",  # two genes the release names alike
            "ENSG00000201002.1",
            "ENSG00000230002.1",  # named after itself: no symbol
            "ENSG00000299999.1",  # in neither release
            "AC058791.1",  # already a name
        ]
        names, census = gene_symbols.name_genes(upstream, approved, release)
        self.assertEqual(
            names,
            [
                "MS4A1",
                "FIRRM",
                "LINC03068",
                "CD3E",
                "ENSG00000240001.3",
                "ENSG00000230001.2",
                "ENSG00000201001.1",
                "ENSG00000201002.1",
                "ENSG00000230002.1",
                "ENSG00000299999.1",
                "AC058791.1",
            ],
        )
        self.assertEqual(
            census,
            {
                "passed_through": 1,
                "named_by_hgnc": 3,
                "named_by_ensembl": 1,
                "unnamed": 2,
                "absent_from_both": 2,
                "shared_symbol": 2,
                "published": len(upstream),
            },
        )

    def test_a_symbol_that_is_already_a_gene_name_is_not_given_twice(self) -> None:
        approved = gene_symbols.read_approved_symbols(_hgnc_set(("FCGR1B", "ENSG00000203747")))
        names, census = gene_symbols.name_genes(["FCGR1B", "ENSG00000203747.3"], approved, {})
        self.assertEqual(names, ["FCGR1B", "ENSG00000203747.3"])
        self.assertEqual(census["shared_symbol"], 1)

    def test_a_release_that_names_one_gene_twice_or_withdraws_one_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "names ENSG00000156738.18 twice"):
            gene_symbols.read_gene_names(
                [_gtf_gene("ENSG00000156738", 18, "MS4A1"), _gtf_gene("ENSG00000156738", 18, "CD20")]
            )
        with self.assertRaisesRegex(ValueError, "no gene"):
            gene_symbols.read_gene_names(["#!genome-build GRCh38.p13\n"])
        withdrawn = [*_hgnc_set(("MS4A1", "ENSG00000156738")), "HGNC:9\tOLD\tEntry Withdrawn\t\n"]
        with self.assertRaisesRegex(ValueError, "HGNC status of OLD"):
            gene_symbols.read_approved_symbols(withdrawn)

    def test_the_releases_are_read_only_from_their_recorded_bytes(self) -> None:
        record = gene_symbols.load_record()
        with tempfile.TemporaryDirectory() as directory:
            source_dir = Path(directory)
            for key in ("hgnc", "ensembl"):
                (source_dir / record[key]["file"]).write_bytes(b"other bytes")
            with self.assertRaisesRegex(ValueError, "byte count|SHA-256"):
                gene_symbols.read_releases(source_dir, record)
            moved = source_dir / "gene-symbols.json"
            for key, field in (("ensembl", "release"), ("hgnc", "date")):
                other = json.loads(gene_symbols.RECORD_PATH.read_text(encoding="utf-8"))
                other[key][field] = 110 if key == "ensembl" else "2025-11-04"
                moved.write_text(json.dumps(other), encoding="utf-8")
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, "URL"):
                    gene_symbols.load_record(moved)


class GeneSelectionTests(unittest.TestCase):
    """Suo's published genes: its most variable ones, its required markers among them."""

    NAN = float("nan")

    def test_genes_rank_by_batches_then_median_rank_then_column(self) -> None:
        batch_counts = [3, 5, 5, 0, 3, 5]
        median_ranks = [1.0, 7.5, 2.0, self.NAN, 1.0, 2.0]
        # Gene 1 is in more batches than gene 0 though its median rank is worse; genes 2 and 5 tie and keep
        # their column order; gene 3 is in no batch's top genes.
        self.assertEqual(gene_selection.ranked_order(batch_counts, median_ranks), [2, 5, 1, 0, 4, 3])
        with self.assertRaisesRegex(ValueError, "both"):
            gene_selection.ranked_order([1, 2], [1.0])

    def test_the_top_genes_are_published_in_column_order_with_the_required_markers_places(self) -> None:
        names = ["LYZ", "MS4A1", "GAPDH", "CD14", "NKG7", "ACTB"]
        order = [4, 0, 3, 5, 2, 1]
        published, places = gene_selection.select_published(order, names, 3, ["CD14", "NKG7"])
        self.assertEqual(published, [0, 3, 4])
        self.assertEqual(places, {"CD14": 3, "NKG7": 1})
        self.assertEqual(gene_selection.select_published(order, names, 2, [])[0], [0, 4])

    def test_a_selection_that_leaves_out_a_required_marker_is_refused(self) -> None:
        names = ["LYZ", "MS4A1", "GAPDH", "CD14", "NKG7", "ACTB"]
        with self.assertRaisesRegex(ValueError, "'MS4A1': 6"):
            gene_selection.select_published([4, 0, 3, 5, 2, 1], names, 3, ["CD14", "MS4A1"])

    def test_a_required_marker_the_source_does_not_name_once_and_an_impossible_count_are_refused(self) -> None:
        names = ["LYZ", "CD3E", "CD3E"]
        with self.assertRaisesRegex(ValueError, "'PTPRC' names 0 genes"):
            gene_selection.select_published([0, 1, 2], names, 1, ["PTPRC"])
        with self.assertRaisesRegex(ValueError, "'CD3E' names 2 genes"):
            gene_selection.select_published([0, 1, 2], names, 1, ["CD3E"])
        for count in (0, 4):
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, "Cannot publish"):
                gene_selection.select_published([0, 1, 2], names, count, [])


if __name__ == "__main__":
    unittest.main()
