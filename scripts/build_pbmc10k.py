#!/usr/bin/env python3
"""Build the 10k PBMC sample's store for Cellucid: its counts with a UMAP and Leiden clusters.

The 10k PBMC sample ships two ways. ``pbmc10k`` is 10x Genomics' own Cell
Ranger file, published byte for byte (``fetch_source_file.py``), which opens
as counts alone. ``pbmc10k-umap`` is this store, built from that same file:

1. read the published Cell Ranger file, refusing any byte count or SHA-256
   other than the one ``sources/pbmc10k-umap.json`` pins, and check its
   matrix against the record: the cells, the genes, the nonzeros and their
   digest, every feature a gene;
2. publish every cell and every gene with the raw counts as X, and each
   cell's ``total_counts`` and ``n_genes`` over every gene;
3. name every gene as the atlases' builds do (``gene_symbols.py``: HGNC's
   approved symbol, then the name Ensembl release 109 gives it, else its
   accession), the Cell Ranger accession beside it as
   ``var['ensembl_gene_id']``;
4. on a working copy only (the published X stays the raw counts), Scanpy's
   standard workflow: ``normalize_total(target_sum=1e4)``, ``log1p``, 2,000
   highly variable genes (``flavor="seurat"``), a 50-component PCA on them
   (``svd_solver="arpack"``), one 15-nearest-neighbor graph on that PCA, its
   2D UMAP (``standard_workflow.py``), and Leiden clusters of it (igraph's
   Leiden, ``n_iterations=2``, resolution 1), seeded and single-threaded, so
   every derived value is a pure function of the pinned file and environment;
5. call ``cellucid.prepare(format="zarr")`` and validate the staged store
   against every pin before it replaces ``anndata/pbmc10k-umap.zarr``.

    python scripts/build_pbmc10k.py --source-dir ../.anndatas --force

``--source-dir`` holds the naming releases (``gene_symbols.py fetch`` places
them). ``--record`` writes what the build derives and the measured store
into ``sources/pbmc10k-umap.json`` instead of comparing them with the
recorded ones; a rebuild without it must then reproduce the store byte for
byte. ``--output`` writes the store elsewhere, a node's own disk for one,
and ``pinned_build.py place`` then copies it in.
"""

from __future__ import annotations

import argparse
import os
import warnings
from pathlib import Path
from typing import Any

import gene_symbols
import pinned_build as pb
import standard_workflow

DATASET_ID = "pbmc10k-umap"
DEFAULT_SOURCE_DIR = pb.REPOSITORY_ROOT.parent / ".anndatas"


def _read_cell_ranger(path: Path, contract: dict[str, Any]) -> dict[str, Any]:
    """The Cell Ranger matrix as cells by genes, with its barcodes and features, checked against the record."""
    import h5py
    import numpy as np
    from scipy import sparse

    with h5py.File(path, "r") as handle:
        matrix = handle["matrix"]
        n_genes, n_cells = (int(value) for value in matrix["shape"][()])
        # Cell Ranger stores genes by cells, one column a cell: its transpose is cells by genes.
        counts = sparse.csc_matrix(
            (matrix["data"][()], matrix["indices"][()], matrix["indptr"][()]), shape=(n_genes, n_cells)
        ).T.tocsr()
        barcodes = [value.decode("utf-8") for value in matrix["barcodes"][()]]
        features = matrix["features"]
        accessions = [value.decode("utf-8") for value in features["id"][()]]
        feature_types = [value.decode("utf-8") for value in features["feature_type"][()]]
    pb.require_equal("source shape", [n_cells, n_genes], [contract["n_cells"], contract["n_genes"]])
    pb.require_equal("source feature types", sorted(set(feature_types)), ["Gene Expression"])
    if not np.issubdtype(counts.dtype, np.integer) or counts.data.min() < 0:
        raise ValueError("The Cell Ranger matrix must hold counts.")
    counts = counts.astype(np.float32)
    digest, nnz = pb.hash_sparse(counts)
    pb.require_equal("source nnz", nnz, contract["nnz"])
    pb.require_equal("source X canonical digest", digest, contract["X_canonical_csr_sha256"])
    pb.require_equal("source barcode digest", pb.hash_strings(barcodes), contract["barcodes_json_sha256"])
    pb.require_equal("source accession digest", pb.hash_strings(accessions), contract["accessions_json_sha256"])
    return {"X": counts, "barcodes": barcodes, "accessions": accessions}


def _name_genes(
    accessions: list[str], source_dir: Path, derived: dict[str, Any], derivation: pb.Derivation
) -> Any:
    import pandas as pd

    approved, release = gene_symbols.read_releases(source_dir, gene_symbols.load_record())
    names, census = gene_symbols.name_genes(accessions, approved, release)
    derivation.value("gene naming census", census, derived, "census")
    derivation.value("published gene-name digest", pb.hash_strings(names), derived, "published_names_json_sha256")
    return pd.DataFrame({"ensembl_gene_id": accessions}, index=pd.Index(names))


def _derive_analysis(
    counts: Any, cells: Any, contract: dict[str, Any], derivation: pb.Derivation
) -> tuple[standard_workflow.Workflow, Any]:
    """Scanpy's standard workflow on the counts, and the Leiden clusters of its graph."""
    import scanpy as sc
    from threadpoolctl import threadpool_limits

    sc.settings.n_jobs = 1
    leiden = contract["leiden"]
    with threadpool_limits(limits=1):
        work = standard_workflow.normalized(counts, cells, contract["normalize_total"])
        found = standard_workflow.run(work, contract, derivation)
        sc.tl.leiden(
            found.graph,
            flavor="igraph",
            n_iterations=leiden["n_iterations"],
            resolution=leiden["resolution"],
            random_state=leiden["random_state"],
            directed=False,
            key_added="leiden",
        )
    clusters = found.graph.obs["leiden"]
    digests = pb.obs_frame_digests(found.graph.obs[["leiden"]])["leiden"]
    derivation.value("Leiden cluster count", int(clusters.cat.categories.size), leiden, "n_clusters")
    derivation.value("Leiden categories", digests["categories_json_sha256"], leiden, "categories_json_sha256")
    derivation.value("Leiden codes", digests["codes_i32_sha256"], leiden, "codes_i32_sha256")
    return found, clusters


def _build(
    source_path: Path,
    source_dir: Path,
    output_path: Path,
    *,
    force: bool,
    record: bool,
    provenance: dict[str, Any],
    cellucid: Any,
) -> None:
    import numpy as np
    import pandas as pd

    pb.verify_input_file(source_path, provenance["source"], label="PBMC 10k source")
    print(f"Verified source {provenance['source']['sha256']} ({provenance['source']['size_bytes']:,} bytes).")
    analysis = provenance["analysis_contract"]
    contract = provenance["anndata_contract"]
    derivation = pb.Derivation(record=record)
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        source = _read_cell_ranger(source_path, provenance["input_contract"])
        cells = pd.Index(source["barcodes"])
        obs = pd.DataFrame(index=cells)
        obs[pb.TOTAL_COUNTS_FIELD] = pb.cell_totals(source["X"])
        obs["n_genes"] = np.diff(source["X"].indptr).astype(np.float64)
        var = _name_genes(source["accessions"], source_dir, analysis["gene_naming"], derivation)
        found, clusters = _derive_analysis(source["X"], cells, analysis, derivation)
        obs["leiden"] = clusters.to_numpy()
        obs["leiden"] = obs["leiden"].astype(clusters.dtype)
    pb.require_equal(
        "warnings emitted while deriving",
        sorted({f"{item.category.__name__}: {item.message}" for item in captured}),
        provenance["warning_contract"],
    )
    pb.require_equal("published obs fields", list(obs.columns), provenance["obs_contract"]["published_fields"])
    expression = source["X"].tocsc()
    uns = contract["uns_cellucid"]
    defaults = uns["defaults"]
    computed = {"pca": found.pca, "umap": found.umaps[2]}
    obsm = {key: computed[spec["origin"]] for key, spec in contract["obsm"].items()}

    def write_stage(stage: Path) -> None:
        cellucid.prepare(
            stage,
            format="zarr",
            zarr_format=contract["zarr_format"],
            embeddings=obsm,
            dataset_id=uns["id"],
            dataset_name=uns["name"],
            dataset_description=uns["description"],
            citation_text=uns["citation"]["text"],
            citation_url=uns["citation"]["url"],
            source_name=uns["source"]["name"],
            source_url=uns["source"]["url"],
            obs=obs,
            var=var,
            gene_expression=expression,
            connectivities=found.connectivities,
            neighbors=dict(found.graph.uns["neighbors"]),
            embedding_defaults=pb.embedding_defaults(defaults),
            latent_key=defaults["latentKey"],
            centroid_min_points=defaults["centroidMinPoints"],
            total_counts=uns["totalCounts"]["field"],
            total_counts_over=uns["totalCounts"]["over"],
            force=False,
        )

    expected = {
        "obs_names": obs.index.tolist(),
        "var_names": var.index.tolist(),
        "obs": obs,
        "var_columns": {column: var[column].tolist() for column in var.columns},
        "X": expression,
        "obsm": obsm,
        "connectivities": found.connectivities,
    }

    def validate(stage: Path) -> dict[str, Any]:
        measured = pb.validate_store(stage, contract=contract, expected=expected)
        if not record:
            pb.require_recorded(DATASET_ID, contract, measured)
        return measured

    measured = pb.stage_validate_publish(output_path, force=force, writer=write_stage, validator=validate)
    if record:
        pb.record_measurement(DATASET_ID, provenance, measured)


def main() -> None:
    environment = pb.load_environment()
    pb.configure_process(environment)
    parser = argparse.ArgumentParser(
        description="Build the 10k PBMC store (raw counts, a UMAP and Leiden clusters) from its pinned Cell Ranger file."
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=Path(os.environ.get("CELLUCID_ANNDATA_DIR", DEFAULT_SOURCE_DIR)),
        help=(
            "Directory holding the naming releases gene_symbols.py fetch places (default: "
            "$CELLUCID_ANNDATA_DIR, else ../.anndatas beside this repository)."
        ),
    )
    parser.add_argument("--output", type=Path, help="Zarr store folder to write (default: anndata/pbmc10k-umap.zarr).")
    parser.add_argument("--force", action="store_true", help="Atomically replace an existing store.")
    parser.add_argument(
        "--record",
        action="store_true",
        help="Record what the build derives and the measured store in sources/pbmc10k-umap.json.",
    )
    args = parser.parse_args()
    provenance = pb.load_provenance(DATASET_ID)
    output = args.output if args.output is not None else pb.store_path(DATASET_ID)
    output_path = Path(os.path.abspath(os.fspath(output)))

    # Producer and runtime preflights deliberately precede any read or write.
    cellucid = pb.preflight_runtime(environment)
    pb.preflight_output(output_path, force=args.force)
    _build(
        pb.REPOSITORY_ROOT / provenance["source"]["published_file"],
        args.source_dir.resolve(),
        output_path,
        force=args.force,
        record=args.record,
        provenance=provenance,
        cellucid=cellucid,
    )


if __name__ == "__main__":
    main()
