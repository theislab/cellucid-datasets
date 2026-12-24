"""Every published sample, opened the way a user opens it.

``catalog-contract.test.mjs`` reads the samples byte by byte with Node alone;
this suite reads each store as AnnData (or MuData), at the versions
``requirements-build.lock`` pins, and checks every element against the science
``sources/<id>.json`` pins: the published cells, genes and obs fields with
their category order, the expression the build recorded, every embedding and
velocity projection by digest, the neighbor graph with Scanpy's record of it
(``uns['neighbors']``), which Scanpy's graph tools read the graph through, the
picture of a tissue section, and ``uns['cellucid']`` with the latent-space
outlier quantiles the build recorded. A sample published as its source file (a
Cell Ranger ``.h5``) is read with h5py, as every 10x reader reads it, and
checked against the count matrix its record describes.

It needs ``anndata`` (with h5py, numpy, scipy and zarr), ``mudata`` and
``scanpy`` installed; CI's ``stores`` job installs them.
"""

from __future__ import annotations

import json
import sys
import unittest
import warnings
from collections import Counter
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT / "scripts"))

import pinned_build as pb  # noqa: E402
import receptors  # noqa: E402

CATALOG = json.loads((REPOSITORY_ROOT / "anndata" / "datasets.json").read_text(encoding="utf-8"))
DATASET_IDS = [entry["id"] for entry in CATALOG["datasets"]]
# A store is a folder (its path ends in "/"); any other entry is one file.
STORE_IDS = [entry["id"] for entry in CATALOG["datasets"] if entry["path"].endswith("/")]
SOURCE_FILE_IDS = [entry["id"] for entry in CATALOG["datasets"] if not entry["path"].endswith("/")]


def _provenance(dataset_id: str) -> dict:
    return json.loads((pb.SOURCES_ROOT / f"{dataset_id}.json").read_text(encoding="utf-8"))


class AnnDataStoreTests(unittest.TestCase):
    def _open(self, dataset_id: str):
        adata, captured = pb.read_store(pb.store_path(dataset_id))
        self.assertEqual(captured, [], f"{dataset_id}.zarr is read without a warning")
        # Stored in priority order (checked as stored), compared in the
        # cells' original order.
        from cellucid import restore_original_order

        pb.validate_priority_order(adata)
        return restore_original_order(adata)

    def test_catalog_lists_the_samples(self) -> None:
        self.assertEqual(
            DATASET_IDS,
            [
                "kang", "suo", "pancreas", "maynard", "papalexi", "wu",
                "pbmc10k", "pbmc10k-umap", "pbmc5k-protein", "garcia", "he", "kanemaru",
            ],
        )
        self.assertEqual(SOURCE_FILE_IDS, ["pbmc10k", "pbmc5k-protein"])

    def test_every_source_file_is_the_count_matrix_its_record_describes(self) -> None:
        import h5py
        import numpy as np

        for dataset_id in SOURCE_FILE_IDS:
            with self.subTest(dataset=dataset_id):
                provenance = _provenance(dataset_id)
                contract = provenance["input_contract"]
                self.assertEqual(contract["format"], "tenx-h5")
                path = REPOSITORY_ROOT / provenance["published_file"]["path"]
                pb.verify_input_file(path, provenance["source"], label=provenance["published_file"]["path"])
                with h5py.File(path, "r") as handle:
                    self.assertEqual(handle.attrs["chemistry_description"], contract["chemistry"])
                    matrix = handle["matrix"]
                    # Cell Ranger stores genes x cells, one CSC column per cell.
                    self.assertEqual(
                        [int(value) for value in matrix["shape"][:]],
                        [sum(contract["feature_types"].values()), contract["n_cells"]],
                    )
                    self.assertEqual(contract["n_genes"], contract["feature_types"]["Gene Expression"])
                    data = matrix["data"][:]
                    indptr = matrix["indptr"][:]
                    self.assertEqual(data.size, contract["nnz"])
                    self.assertTrue(np.issubdtype(data.dtype, np.integer), "the matrix holds counts")
                    self.assertTrue(bool((data > 0).all()), "a stored count is positive")
                    self.assertEqual(indptr.size, contract["n_cells"] + 1)
                    self.assertTrue(bool((np.diff(indptr) >= 0).all()) and int(indptr[-1]) == data.size)
                    barcodes = matrix["barcodes"][:]
                    self.assertEqual(len(set(barcodes.tolist())), contract["n_cells"], "every barcode once")
                    features = matrix["features"]
                    self.assertEqual(
                        dict(Counter(value.decode() for value in features["feature_type"][:])),
                        contract["feature_types"],
                    )
                    # A protein is of no genome.
                    genes = features["feature_type"][:] == b"Gene Expression"
                    self.assertEqual({value.decode() for value in features["genome"][:][genes]}, {contract["genome"]})

    def test_every_store_is_the_pinned_dataset(self) -> None:
        import numpy as np
        from scipy import sparse

        for dataset_id in STORE_IDS:
            with self.subTest(dataset=dataset_id):
                provenance = _provenance(dataset_id)
                contract = provenance["anndata_contract"]
                adata = self._open(dataset_id)

                cellucid = dict(adata.uns["cellucid"])
                outlier_quantiles = cellucid.pop("outlierQuantiles", None)
                self.assertEqual(pb.plain(cellucid), contract["uns_cellucid"])
                self.assertEqual(pb.plain(adata.uns["title"]), contract["uns_cellucid"]["name"])
                self.assertEqual(
                    pb.validate_outlier_quantiles(
                        outlier_quantiles,
                        obs=adata.obs,
                        defaults=contract["uns_cellucid"].get("defaults", {}),
                    ),
                    contract["recorded"]["outlier_quantiles"],
                )

                modalities = pb.modalities_of(adata)
                recorded = contract["recorded"].get("modalities", {"": contract["recorded"]})
                self.assertEqual(list(modalities), list(recorded))
                for name, modality in modalities.items():
                    self.assertIsInstance(modality.X, sparse.csc_matrix | sparse.csc_array)
                    self.assertEqual(modality.X.dtype, np.float32)
                    digest, nnz = pb.hash_sparse(modality.X)
                    self.assertEqual(
                        {"shape": list(modality.shape), "nnz": nnz, "canonical_csr_sha256": digest},
                        recorded[name]["expression"],
                    )
                    self.assertEqual(pb.measured_layers(modality), recorded[name].get("layers", {}))
                    self.assertTrue(modality.obs_names.is_unique and modality.var_names.is_unique)
                    for element in ("varm", "varp"):
                        self.assertEqual(list(getattr(modality, element).keys()), [])

                if "uns_neighbors" in contract:
                    self._check_the_graph(adata, contract["uns_neighbors"])
                else:
                    self.assertEqual(list(adata.obsp.keys()), [])
                for key in contract["obsm"]:
                    self.assertEqual(adata.obsm[key].dtype, np.float32, f"obsm[{key!r}]")
                    self.assertEqual(adata.obsm[key].shape[0], adata.n_obs, f"obsm[{key!r}]")

                if provenance["builder"] == "scripts/build_study.py":
                    self._check_study(adata, provenance)
                elif dataset_id == "pancreas":
                    self._check_pancreas(adata, provenance)
                elif dataset_id == "pbmc10k-umap":
                    self._check_pbmc(adata, provenance)
                else:
                    self._check_atlas(adata, provenance)

    def _check_the_graph(self, adata, record: dict) -> None:
        import numpy as np
        from scipy import sparse

        self.assertEqual(pb.plain(dict(adata.uns["neighbors"])), record)
        self._check_scanpy_reads_the_graph(adata)
        graph = adata.obsp["connectivities"]
        self.assertIsInstance(graph, sparse.csr_matrix | sparse.csr_array)
        self.assertEqual(graph.dtype, np.float32)
        self.assertEqual(abs(graph - graph.T).nnz, 0, "the neighbor graph is symmetric")
        self.assertEqual(float(graph.diagonal().sum()), 0.0)

    def _check_scanpy_reads_the_graph(self, adata) -> None:
        """Scanpy's ``tl.umap``, ``tl.diffmap`` and ``Neighbors`` read the graph
        through its record, on a neighbourhood of the graph: the cells
        reached from the first cell, breadth first, up to 2,000 (connected,
        as each tool's graph must be; the whole of a large store would take
        minutes)."""
        import numpy as np
        import scanpy as sc

        graph = adata.obsp["connectivities"].tocsr()
        reached = [0]
        seen = {0}
        for cell in reached:
            for neighbour in graph.indices[graph.indptr[cell] : graph.indptr[cell + 1]].tolist():
                if neighbour not in seen and len(reached) < 2000:
                    seen.add(neighbour)
                    reached.append(neighbour)
        cells = adata[np.sort(np.asarray(reached))].copy()
        self.assertEqual(sc.Neighbors(cells).connectivities.shape, (cells.n_obs, cells.n_obs))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            sc.tl.umap(cells, random_state=0, maxiter=5)
            sc.tl.diffmap(cells, n_comps=3)
        self.assertEqual(cells.obsm["X_umap"].shape, (cells.n_obs, 2))
        self.assertEqual(cells.obsm["X_diffmap"].shape, (cells.n_obs, 3))

    def _check_human_store(self, adata, provenance: dict) -> None:
        """What every human sample's build derives: its genes' names, its neighbor graph and the graph's UMAPs."""
        analysis = provenance["analysis_contract"]
        self.assertEqual(list(adata.obs.columns), provenance["obs_contract"]["published_fields"])
        self.assertEqual(
            pb.hash_strings(adata.var_names.tolist()), analysis["gene_naming"]["published_names_json_sha256"]
        )
        self.assertEqual(list(adata.var.columns), [provenance["gene_naming"]["accession_name_column"]])
        self.assertEqual(
            pb.hash_sparse(adata.obsp["connectivities"])[0],
            analysis["neighbors"]["connectivities_canonical_csr_sha256"],
        )
        for dimension, layout in analysis["umap"]["embeddings"].items():
            self.assertEqual(pb.hash_array(adata.obsm[f"X_umap_{dimension}"], "<f4"), layout["f32_sha256"])
        self.assertEqual(sorted(adata.obsm.keys()), sorted(provenance["anndata_contract"]["obsm"]))

    def _check_study(self, adata, provenance: dict) -> None:
        """A study's cells, fields and genes as its record has them, and what is particular to it."""
        analysis = provenance["analysis_contract"]
        genes = next(iter(pb.modalities_of(adata).values()))
        self.assertEqual(pb.hash_strings(adata.obs_names.tolist()), provenance["input_contract"]["obs_names_json_sha256"])
        self.assertEqual(list(adata.obs.columns), provenance["obs_contract"]["published_fields"])
        self.assertEqual(
            pb.obs_frame_digests(pb.stored_obs(pb.store_path(provenance["dataset_id"]))),
            provenance["obs_contract"]["published_digests"],
        )
        self.assertEqual(
            list(genes.var.columns),
            [provenance["gene_naming"]["accession_name_column"]] if "gene_naming" in provenance else [],
        )
        if "gene_naming" in provenance:
            self.assertEqual(
                pb.hash_strings(genes.var_names.tolist()), analysis["gene_naming"]["published_names_json_sha256"]
            )
        totals = adata.obs["total_counts"].to_numpy()
        stored = pb.cell_totals(genes.X)
        if "gene_selection" in analysis:
            self.assertEqual(genes.n_vars, analysis["gene_selection"]["published"])
            self.assertLessEqual(set(analysis["gene_selection"]["required"]), set(genes.var_names))
            self.assertTrue(bool((stored <= totals).all()), "the totals count the genes left out as well")
        else:
            self.assertEqual(genes.n_vars, analysis["counted_genes"]["published"])
            self.assertEqual(stored.tolist(), totals.tolist(), "a gene left out has no count")
        if "umap" in analysis:
            self.assertEqual(
                pb.hash_array(adata.obsm["X_umap"], "<f4"), analysis["umap"]["embeddings"]["2d"]["f32_sha256"]
            )
        if "spatial" in adata.uns:
            self._check_section(adata)
        if "receptors" in analysis:
            self._check_clones(adata.obs, analysis["receptors"])

    def _check_section(self, adata) -> None:
        """Every spot lies on the picture of its section, at the scale the section states."""
        ((_, section),) = adata.uns["spatial"].items()
        height, width, colors = section["images"]["hires"].shape
        self.assertEqual(colors, 3)
        places = adata.obsm["spatial"] * float(section["scalefactors"]["tissue_hires_scalef"])
        self.assertTrue(bool((places > 0).all() and (places < [width, height]).all()))

    def _check_clones(self, obs, census: dict) -> None:
        """A clone is one patient's, its size counts the cell's own sample, and the census is the record's."""
        held = obs[obs["clone"].notna()]
        self.assertEqual(int(obs["chains"].notna().sum()), census["cells_with_a_receptor"])
        self.assertEqual(len(held), census["cells_with_a_clone"])
        sizes = Counter(held["clone"])
        self.assertEqual(len(sizes), census["clones"])
        self.assertEqual(sum(size > 1 for size in sizes.values()), census["clones_of_two_cells_or_more"])
        self.assertTrue(all(name.startswith(f"{patient} clone ") for name, patient in zip(held["clone"], held["patient"])))
        in_sample = Counter(zip(held["sample"], held["clone"]))
        self.assertEqual(held["clone_size"].tolist(), [in_sample[pair] for pair in zip(held["sample"], held["clone"])])
        self.assertTrue(bool(obs.loc[obs["clone"].isna(), "clone_size"].isna().all()))

    def _check_atlas(self, adata, provenance: dict) -> None:
        self._check_human_store(adata, provenance)
        self.assertEqual(pb.obs_frame_digests(adata.obs), provenance["obs_contract"]["published_digests"])
        obsm = provenance["anndata_contract"]["obsm"]
        if provenance["selection"] is None:
            for key, spec in obsm.items():
                if spec["origin"] == "source" and spec["columns"] is None:
                    self.assertEqual(
                        pb.hash_array(adata.obsm[key], "<f4"),
                        provenance["input_contract"]["obsm"][spec["source_key"]]["f32_sha256"],
                    )
        self.assertEqual(adata.obsm["X_pca"].shape[1], 2, "the PCA view is its first two components")
        if "gene_selection" in provenance:
            selection = provenance["gene_selection"]
            self.assertEqual(adata.n_vars, selection["n_top_genes"])
            self.assertEqual(
                pb.hash_strings(adata.var["ensembl_gene_id"].tolist()),
                provenance["analysis_contract"]["gene_selection"]["published_ids_json_sha256"],
            )
            for marker in selection["required"]:
                self.assertIn(marker, adata.var_names)

    def _check_pbmc(self, adata, provenance: dict) -> None:
        """Every cell and gene of the Cell Ranger file with its counts unchanged, and what is computed from them."""
        import numpy as np

        self._check_human_store(adata, provenance)
        source = provenance["input_contract"]
        analysis = provenance["analysis_contract"]
        self.assertEqual(pb.hash_strings(adata.obs_names.tolist()), source["barcodes_json_sha256"])
        self.assertEqual(pb.hash_strings(adata.var["ensembl_gene_id"].tolist()), source["accessions_json_sha256"])
        counts = adata.X.tocsr()
        self.assertEqual(pb.hash_sparse(counts), (source["X_canonical_csr_sha256"], source["nnz"]))
        self.assertTrue(np.array_equal(adata.obs["total_counts"].to_numpy(), pb.cell_totals(counts)))
        self.assertTrue(np.array_equal(adata.obs["n_genes"].to_numpy(), np.diff(counts.indptr)))
        self.assertEqual(
            pb.obs_frame_digests(adata.obs[["leiden"]])["leiden"],
            {key: analysis["leiden"][key] for key in ("categories_json_sha256", "codes_i32_sha256")},
        )
        self.assertEqual(adata.obs["leiden"].cat.categories.size, analysis["leiden"]["n_clusters"])
        self.assertEqual(pb.hash_array(adata.obsm["X_pca"], "<f4"), analysis["pca"]["embedding"]["f32_sha256"])

    def _check_pancreas(self, adata, provenance: dict) -> None:
        import numpy as np

        contract = provenance["anndata_contract"]
        digests = provenance["input_contract"]["digests"]
        analysis = provenance["analysis_contract"]
        self.assertEqual(pb.hash_strings(adata.obs_names.tolist()), digests["obs_names_json_sha256"])
        self.assertEqual(
            pb.hash_strings(adata.var_names.tolist()),
            provenance["public_gene_contract"]["ordered_gene_ids_json_sha256"],
        )
        self.assertEqual(
            list(adata.obs.columns),
            [*provenance["input_contract"]["obs_fields"], *contract["derived_obs_fields"]],
        )
        for field in ("clusters_coarse", "clusters"):
            self.assertEqual(
                pb.hash_strings(adata.obs[field].cat.categories.tolist()),
                digests[f"{field}_categories_json_sha256"],
            )
            self.assertEqual(
                pb.hash_array(adata.obs[field].cat.codes, "<i4"), digests[f"{field}_codes_i32_sha256"]
            )
        self.assertTrue(
            np.array_equal(adata.obs["cell_type"].cat.codes, adata.obs["clusters"].cat.codes)
            and adata.obs["cell_type"].cat.categories.equals(adata.obs["clusters"].cat.categories),
            "cell_type is the published alias of clusters",
        )
        for field in ("S_score", "G2M_score"):
            self.assertEqual(pb.hash_array(adata.obs[field].to_numpy(), "<f8"), digests[f"{field}_f64_sha256"])
        self.assertEqual(
            pb.hash_sparse(adata.obsp["connectivities"])[0],
            digests["source_connectivity_canonical_csr_sha256"],
        )
        self.assertEqual(pb.hash_array(adata.obsm["X_pca"], "<f4"), digests["source_pca_f32_sha256"])
        for dimension, key in ((1, "X_umap_1d"), (2, "X_umap"), (3, "X_umap_3d")):
            self.assertEqual(
                pb.hash_array(adata.obsm[key], "<f4"),
                analysis["embeddings"][f"{dimension}d"]["f32_sha256"],
            )
        # scVelo's naming: the field velocity on X_<basis> is obsm['velocity_<basis>'].
        for embedding_key, analysis_key in contract["vector_field_bindings"].items():
            dimension = int(analysis_key[-2])
            self.assertEqual(
                pb.hash_array(adata.obsm[f"velocity_{embedding_key.removeprefix('X_')}"], "<f4"),
                analysis["velocity_vectors"][f"{dimension}d"]["f32_sha256"],
            )


class ReceptorTests(unittest.TestCase):
    """The clone of a cell, and its chains, by the rule Cellucid reads a table of receptors with."""

    @staticmethod
    def _chain(locus: str, cdr3: str, weight: int = 1) -> receptors.Chain:
        return receptors.Chain(locus, f"{locus}V1", cdr3.upper(), cdr3, (weight, 0))

    def test_clones_are_of_one_donor_and_need_one_telling_chain(self) -> None:
        a, b, c = self._chain("TRA", "a"), self._chain("TRB", "b"), self._chain("TRB", "c")
        d, e = self._chain("TRA", "d"), self._chain("TRA", "e")
        cells = [
            ("s1", "P1", [c]),        # one cell of another clone, met first
            ("s1", "P1", [a, b]),
            ("s1", "P1", [b, a]),     # the same receptor, its chains in another order
            ("s2", "P1", [a, b]),     # the same patient's other sample
            ("s3", "P2", [a, b]),     # another patient's clone, whatever its receptor
            ("s1", "P1", [a]),        # an alpha chain alone names no clone
            ("s1", "P1", [b, c]),     # two beta chains met once: two cells in one droplet
            ("s3", "P2", [b, c]),     # met twice in a sample: one clone
            ("s3", "P2", [b, c]),
            ("s1", "P1", []),
            ("s1", "P1", [a, d, e, b]),  # three alpha chains: two cells in one droplet
            ("s1", "P1", [a, d, b]),     # two are read of one cell
        ]
        samples, donors, chains = (list(column) for column in zip(*cells))
        columns, census = receptors.clone_columns(chains, samples, donors)
        clones = [None if value != value else value for value in columns["clone"].tolist()]
        self.assertEqual(
            clones,
            ["P1 clone 2", "P1 clone 1", "P1 clone 1", "P1 clone 1", "P2 clone 2", None, None, "P2 clone 1", "P2 clone 1", None, None, "P1 clone 3"],
        )
        self.assertEqual(columns["clone_size"].fillna(0).tolist(), [1, 2, 2, 1, 1, 0, 0, 2, 2, 0, 0, 1])
        self.assertEqual(columns["chains"].tolist()[1:7:5], ["TRA + TRB", "2 TRB"])
        self.assertEqual(
            census,
            {
                "cells_with_a_receptor": 11, "cells_with_a_clone": 8, "cells_of_one_chain": 1, "cells_of_two_cells": 2,
                "clones": 5, "clones_of_two_cells_or_more": 2, "clones_in_two_samples_or_more": 1,
            },
        )

    def test_the_columns_say_the_chain_read_most(self) -> None:
        few, many = self._chain("TRA", "few", 2), self._chain("TRA", "many", 5)
        columns, _ = receptors.clone_columns([[many, few, self._chain("TRB", "b")]], ["s"], ["P"])
        self.assertEqual(columns["TRA_cdr3"].tolist(), ["MANY"])
        self.assertEqual(columns["TRB_v"].tolist(), ["TRBV1"])
        self.assertEqual(columns["chains"].tolist(), ["2 TRA + TRB"])


if __name__ == "__main__":
    unittest.main()
