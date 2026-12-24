#!/usr/bin/env python3
"""Build one pinned sample of a published study whose files anybody can download.

Kang, Maynard, Papalexi and Wu are each one study's public files turned into a
Cellucid-ready store. What a reader below takes from a study's files, and what
it leaves out, is written in ``sources/<id>.json`` (``ownership``); the rest is
the same for all:

1. take the study's files from ``--source-dir/<id>/``, or download the ones not
   there, and refuse any whose byte count or SHA-256 is not the recorded one;
2. read them (:data:`READERS`) and check the cells, the genes and the counts
   against the record's ``input_contract``, and the published fields against its
   ``obs_contract``;
3. publish the raw counts of the genes counted in at least one of the cells
   (where the record asks for a selection, the most variable ones and the ones
   it names), with each cell's ``total_counts`` and ``n_genes``
   over every gene of the source, and the map and the tissue picture the
   authors published. A study whose files hold no map gets the UMAP of
   Scanpy's standard workflow (``standard_workflow.py``), and its card says
   that the map is not the authors';
4. where the source names a gene by its Ensembl accession, name it as the
   atlases' builds do (``gene_symbols.py``), the accession beside it as
   ``var['ensembl_gene_id']``; a source that holds symbols alone keeps them;
5. call ``cellucid.prepare(format="zarr")`` and validate the staged store
   against every pin before it replaces ``anndata/<id>.zarr``.

    python scripts/build_study.py --dataset kang --source-dir ../.anndatas --force

``--source-dir`` also holds the naming releases (``gene_symbols.py fetch``
places them). ``--record`` writes what the build derives and the measured
store into ``sources/<id>.json`` instead of comparing them with the recorded
ones; a rebuild without it must then reproduce the store byte for byte.
``--output`` writes the store elsewhere, a node's own disk for one, and
``pinned_build.py place`` then copies it in.
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import tarfile
import tempfile
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import fetch_source_file as fetch
import gene_symbols
import pinned_build as pb
import receptors
import standard_workflow

DEFAULT_SOURCE_DIR = pb.REPOSITORY_ROOT.parent / ".anndatas"


@dataclass
class Study:
    """What a reader takes from a study's files."""

    #: The published fields but the totals, indexed by the cells' names.
    obs: Any
    #: The raw counts, cells by genes, every gene of the source.
    counts: Any
    #: The source's name of each gene: its Ensembl accession, or its symbol.
    genes: list[str]
    #: The authors' maps by obsm key.
    maps: dict[str, Any] = field(default_factory=dict)
    #: The tissue sections as Scanpy keeps them (``uns['spatial']``).
    tissue: dict[str, Any] | None = None
    #: Counts of other modalities of the same cells, by name: the matrix and its features' names.
    beside: dict[str, tuple[Any, list[str]]] = field(default_factory=dict)
    #: What the reader derived, which ``analysis_contract`` records.
    census: dict[str, dict[str, int]] = field(default_factory=dict)


def _counts(data: Any, indices: Any, indptr: Any, shape: tuple[int, int]) -> Any:
    """A matrix stored a cell after the other, as cells by genes."""
    import numpy as np
    from scipy import sparse

    return sparse.csr_matrix((np.asarray(data, dtype=np.float32), indices, indptr), shape=shape)


def _numbered(values: Any) -> Any:
    """Labels that are numbers, as categories in their numbers' order."""
    import pandas as pd

    return pd.Categorical(values.astype(str), [str(number) for number in sorted(values.unique())])


def _read_h5ad(path: Path) -> tuple[Any, Any, list[str]]:
    """An AnnData's obs, its counts as cells by genes, and its genes' names."""
    import h5py
    import numpy as np
    from anndata.io import read_elem
    from scipy import sparse

    with h5py.File(path, "r") as handle:
        obs, var = read_elem(handle["obs"]), read_elem(handle["var"])
        counts = sparse.csr_matrix(read_elem(handle["X"]), dtype=np.float32)
    return obs, counts, [str(name) for name in var.index]


def read_kang(files: dict[str, Path]) -> Study:
    """Two droplet runs of one pool of patients, control and stimulated, and the authors' table of their cells.

    The table lists the control run's barcodes, then the stimulated run's, in
    the order of the two matrices. Published are the cells it calls singlets
    and gives a cell type.
    """
    import numpy as np
    import pandas as pd
    from scipy import sparse
    from scipy.io import mmread

    cells = pd.read_csv(files["GSE96583_batch2.total.tsne.df.tsv.gz"], sep="\t", index_col=0)
    genes = pd.read_csv(files["GSE96583_batch2.genes.tsv.gz"], sep="\t", header=None)
    runs, barcodes, conditions = [], [], []
    with tarfile.open(files["GSE96583_RAW.tar"]) as archive:

        def member(name: str) -> bytes:
            return gzip.decompress(archive.extractfile(name).read())

        for sample, run, condition in (("GSM2560248", "2.1", "ctrl"), ("GSM2560249", "2.2", "stim")):
            runs.append(sparse.csr_matrix(mmread(io.BytesIO(member(f"{sample}_{run}.mtx.gz"))).T, dtype=np.float32))
            names = member(f"{sample}_barcodes.tsv.gz").decode("utf-8").split()
            barcodes += names
            conditions += [condition] * len(names)
    pb.require_equal("the table's runs", cells["stim"].tolist(), conditions)
    # A barcode met in both runs carries one digit more in the table.
    pb.require_equal(
        "table rows that name another barcode than the matrices",
        [name for name, barcode in zip(cells.index.astype(str), barcodes, strict=True) if not name.startswith(barcode)],
        [],
    )
    kept = ((cells["multiplets"] == "singlet") & cells["cell"].notna()).to_numpy()
    cells = cells[kept]
    names = [f"{barcode}_{condition}" for barcode, condition in zip(np.asarray(barcodes)[kept], cells["stim"], strict=True)]
    obs = pd.DataFrame(
        {
            "cell_type": pd.Categorical(cells["cell"]),
            "condition": pd.Categorical(
                cells["stim"].map({"ctrl": "control", "stim": "IFN-beta"}), ["control", "IFN-beta"]
            ),
            "patient": _numbered(cells["ind"]),
            "cluster": _numbered(cells["cluster"]),
        },
        index=pd.Index(names),
    )
    return Study(
        obs=obs,
        counts=sparse.vstack(runs, format="csr")[kept],
        genes=genes[0].astype(str).tolist(),
        maps={"X_tsne": cells[["tsne1", "tsne2"]].to_numpy(np.float32)},
    )


def read_maynard(files: dict[str, Path]) -> Study:
    """One Visium section: its spots' counts, places and layers, and the picture of the tissue."""
    import h5py
    import numpy as np
    import pandas as pd
    from PIL import Image

    section = "151673"
    with h5py.File(files["151673_filtered_feature_bc_matrix.h5"], "r") as handle:
        matrix = handle["matrix"]
        n_genes, n_spots = (int(value) for value in matrix["shape"][()])
        # Cell Ranger's layout: one column a spot, whose rows are the genes.
        counts = _counts(matrix["data"][()], matrix["indices"][()], matrix["indptr"][()], (n_spots, n_genes))
        spots = [value.decode("utf-8") for value in matrix["barcodes"][()]]
        genes = [value.decode("utf-8") for value in matrix["features"]["id"][()]]
    # Space Ranger's list: barcode, in tissue, array row and column, pixel row and column of the full picture.
    places = pd.read_csv(files["tissue_positions_list.txt"], header=None, index_col=0).loc[spots]
    layers = pd.read_csv(files["barcode_level_layer_map.tsv"], sep="\t", header=None, dtype=str)
    layers = layers[layers[1] == section].set_index(0)[2].reindex(spots)
    words = {**{f"L{number}": f"Layer {number}" for number in range(1, 7)}, "WM": "White matter"}
    pb.require_equal("the section's layers", sorted(layers.dropna().unique()), sorted(words))
    with Image.open(files["tissue_hires_image.png"]) as picture:
        # As the file holds the colors, without its opacity, which is whole everywhere.
        if "A" in picture.getbands():
            pb.require_equal("the picture's opacity", picture.getchannel("A").getextrema(), (255, 255))
        pixels = np.asarray(picture.convert("RGB"))
    return Study(
        obs=pd.DataFrame({"layer": pd.Categorical(layers.map(words), list(words.values()))}, index=pd.Index(spots)),
        counts=counts,
        genes=genes,
        maps={"spatial": places[[5, 4]].to_numpy(np.float32)},
        tissue={
            section: {
                "images": {"hires": pixels},
                "scalefactors": json.loads(files["scalefactors_json.json"].read_text(encoding="utf-8")),
            }
        },
    )


def read_papalexi(files: dict[str, Path]) -> Study:
    """The pooled screen as scPerturb publishes it: the RNA and the antibody counts of the same cells."""
    import numpy as np
    import pandas as pd

    cells, counts, genes = _read_h5ad(files["PapalexiSatija2021_eccite_RNA.h5ad"])
    other, proteins, antibodies = _read_h5ad(files["PapalexiSatija2021_eccite_protein.h5ad"])
    pb.require_equal("the cells of the two files", other.index.tolist(), cells.index.tolist())
    guides = cells["guide_id"].astype(str)
    # A guide is its target's name and a number (STAT1g2); scPerturb's `perturbation` tells the controls.
    targets = guides.str.replace(r"g\d+$", "", regex=True)
    targets = np.where(cells["perturbation"].astype(str) == "control", "control", targets)
    obs = pd.DataFrame(
        {
            "target": pd.Categorical(targets, ["control", *sorted(set(targets) - {"control"})]),
            "guide": pd.Categorical(guides),
            "replicate": pd.Categorical(cells["hto"].astype(str)),
            "percent_mito": cells["percent_mito"].to_numpy(np.float64),
        },
        index=pd.Index(cells.index.astype(str)),
    )
    return Study(obs=obs, counts=counts, genes=genes, beside={"prot": (proteins, antibodies)})


def read_wu(files: dict[str, Path]) -> Study:
    """The kidney cancer patients of the study: their T cells' counts, clusters and map, and their receptors."""
    import h5py
    import numpy as np
    import pandas as pd
    from anndata.io import read_elem
    from scipy import sparse

    with h5py.File(files["wu2020.h5mu"], "r") as handle:
        expression, airr = handle["mod"]["gex"], handle["mod"]["airr"]
        cells = read_elem(expression["obs"])
        counts = sparse.csr_matrix(read_elem(expression["X"]), dtype=np.float32)
        genes = [str(name) for name in read_elem(expression["var"]).index]
        umap = np.asarray(read_elem(expression["obsm"]["X_umap_orig"]))
        bearers = read_elem(airr["obs"])
        chains = receptors.read_airr_chains(airr["obsm"]["airr"])
    read = (bearers["is_cell"].astype(bool) & bearers["high_confidence"].astype(bool)).to_numpy()
    receptor_of = {name: held for name, held, sure in zip(bearers.index, chains, read, strict=True) if sure}
    kept = cells["patient"].astype(str).str.startswith("Renal").to_numpy()
    cells = cells[kept]
    tissues = {"Tumor": "Tumor", "NAT": "Normal adjacent tissue", "Blood": "Blood"}
    obs = pd.DataFrame(
        {
            "patient": pd.Categorical(cells["patient"].astype(str)),
            "tissue": pd.Categorical(cells["source"].astype(str).map(tissues), list(tissues.values())),
            "sample": pd.Categorical(cells["sample"].astype(str)),
            "cluster": cells["cluster_orig"].cat.remove_unused_categories(),
        },
        index=pd.Index(cells.index.astype(str)),
    )
    pb.require_equal("cells of no tissue", int(obs["tissue"].isna().sum()), 0)
    columns, census = receptors.clone_columns(
        [receptor_of.get(name, []) for name in cells.index], obs["sample"].tolist(), obs["patient"].tolist()
    )
    columns.index = obs.index
    return Study(
        obs=pd.concat([obs, columns], axis=1),
        counts=counts[kept],
        genes=genes,
        maps={"X_umap": umap[kept].astype(np.float32)},
        census={"receptors": census},
    )


READERS: dict[str, Callable[[dict[str, Path]], Study]] = {
    "kang": read_kang,
    "maynard": read_maynard,
    "papalexi": read_papalexi,
    "wu": read_wu,
}


def source_files(source: dict[str, Any], held: Path, downloads: Path) -> dict[str, Path]:
    """The study's files by name, each the recorded bytes: from ``held``, else downloaded into ``downloads``."""
    files = {}
    for entry in source["files"]:
        path = held / entry["file"]
        if not path.exists():
            path = downloads / entry["file"]
            print(f"Downloading {entry['url']} ({entry['size_bytes']:,} bytes).", flush=True)
            with fetch.open_source(entry, None) as stream:
                fetch.copy_measured(stream, path)
        pb.verify_input_file(path, entry, label=entry["file"])
        files[entry["file"]] = path
    return files


def _validate_source(study: Study, contract: dict[str, Any]) -> None:
    matrices = {"": (study.counts, study.genes), **study.beside}
    pb.require_equal("cells", len(study.obs), contract["n_cells"])
    pb.require_equal("cell-name digest", pb.hash_strings(study.obs.index.tolist()), contract["obs_names_json_sha256"])
    if not study.obs.index.is_unique:
        raise ValueError("The cells' names must be unique.")
    for name, (counts, genes) in matrices.items():
        expected = contract["modalities"][name] if name else contract
        where = f"{name} " if name else ""
        pb.require_equal(f"{where}shape", list(counts.shape), [contract["n_cells"], expected["n_genes"]])
        digest, nnz = pb.hash_sparse(counts)
        pb.require_equal(f"{where}nnz", nnz, expected["nnz"])
        pb.require_equal(f"{where}count digest", digest, expected["X_canonical_csr_sha256"])
        pb.require_equal(f"{where}gene digest", pb.hash_strings(genes), expected["genes_json_sha256"])


def _published_genes(study: Study, work: Any | None, analysis: dict[str, Any], derivation: pb.Derivation) -> list[int]:
    """The columns published: the genes counted in at least one published cell.

    Where the record names a ``gene_selection``, as many of the most variable
    ones as it asks, with the ones it requires.
    """
    import numpy as np

    counted = np.flatnonzero(np.bincount(study.counts.indices, minlength=len(study.genes)))
    selection = analysis.get("gene_selection")
    if selection is None:
        derivation.value("published genes", int(counted.size), analysis["counted_genes"], "published")
        return counted.tolist()
    column = {study.genes[at]: at for at in counted.tolist()}
    chosen = set(standard_workflow.variable_genes(work, selection, derivation).tolist())
    chosen.update(column[name] for name in selection["required"])
    derivation.value("published genes", len(chosen), selection, "published")
    return sorted(chosen)


def _named(
    upstream: list[str], source_dir: Path, naming: dict[str, Any] | None, analysis: dict[str, Any], derivation: pb.Derivation
) -> Any:
    """The published genes' ``var``: by the two releases' names where the source holds accessions, else as it names them."""
    import pandas as pd

    if naming is None:
        return pd.DataFrame(index=pd.Index(upstream))
    approved, release = gene_symbols.read_releases(source_dir, gene_symbols.load_record())
    names, census = gene_symbols.name_genes(upstream, approved, release)
    derived = analysis["gene_naming"]
    derivation.value("gene naming census", census, derived, "census")
    derivation.value("published gene-name digest", pb.hash_strings(names), derived, "published_names_json_sha256")
    return pd.DataFrame({naming["accession_name_column"]: upstream}, index=pd.Index(names))


def _build(
    dataset_id: str,
    files: dict[str, Path],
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
    import scanpy as sc
    from threadpoolctl import threadpool_limits

    analysis = provenance["analysis_contract"]
    contract = provenance["anndata_contract"]
    derivation = pb.Derivation(record=record)
    sc.settings.n_jobs = 1
    with warnings.catch_warnings(record=True) as captured, threadpool_limits(limits=1):
        warnings.simplefilter("always")
        study = READERS[dataset_id](files)
        _validate_source(study, provenance["input_contract"])
        for name, census in study.census.items():
            for key, value in census.items():
                derivation.value(f"{name}: {key}", value, analysis[name], key)
        obs = study.obs
        obs[pb.TOTAL_COUNTS_FIELD] = pb.cell_totals(study.counts)
        obs["n_genes"] = np.diff(pb.canonical_sparse(study.counts).indptr).astype(np.float64)
        maps = dict(study.maps)
        work = None
        if "umap" in analysis:
            work = standard_workflow.normalized(study.counts, obs.index, analysis["normalize_total"])
        columns = _published_genes(study, work, analysis, derivation)
        if work is not None:
            maps["X_umap"] = standard_workflow.run(work, analysis, derivation).umaps[2]
        var = _named(
            [study.genes[at] for at in columns], source_dir, provenance.get("gene_naming"), analysis, derivation
        )
    pb.require_equal(
        "warnings emitted while deriving",
        sorted({f"{item.category.__name__}: {item.message}" for item in captured}),
        provenance["warning_contract"],
    )
    pb.require_equal("published obs fields", list(obs.columns), provenance["obs_contract"]["published_fields"])
    pb.require_equal(
        "published obs column digests", pb.obs_frame_digests(obs), provenance["obs_contract"]["published_digests"]
    )
    pb.require_equal("published maps", sorted(maps), sorted(contract["obsm"]))

    genes = {"X": study.counts[:, columns].tocsc(), "var": var}
    modalities = {
        name: {"X": counts.tocsc(), "var": pd.DataFrame(index=pd.Index(features))}
        for name, (counts, features) in study.beside.items()
    }
    uns = contract["uns_cellucid"]
    totals = uns["totalCounts"]
    if modalities:
        import anndata as ad
        import mudata

        modalities = {"rna": genes, **modalities}
        data = mudata.MuData(
            {name: ad.AnnData(X=part["X"], obs=pd.DataFrame(index=obs.index), var=part["var"]) for name, part in modalities.items()}
        )
        data.obs = obs
        held = {"data": data}
    else:
        held = {"obs": obs, "var": var, "gene_expression": genes["X"], "spatial": study.tissue}

    def write_stage(stage: Path) -> None:
        cellucid.prepare(
            stage,
            format="zarr",
            zarr_format=contract["zarr_format"],
            **held,
            embeddings=maps,
            dataset_id=uns["id"],
            dataset_name=uns["name"],
            dataset_description=uns["description"],
            citation_text=uns["citation"]["text"],
            citation_url=uns["citation"]["url"],
            source_name=uns["source"]["name"],
            source_url=uns["source"]["url"],
            embedding_defaults=pb.embedding_defaults(uns["defaults"]),
            centroid_min_points=uns["defaults"]["centroidMinPoints"],
            total_counts={"rna": pb.TOTAL_COUNTS_FIELD} if modalities else totals["field"],
            total_counts_over={"rna": totals["rna"]["over"]} if modalities else totals["over"],
            force=False,
        )

    def written(part: dict[str, Any]) -> dict[str, Any]:
        return {
            "var_names": part["var"].index.tolist(),
            "var_columns": {column: part["var"][column].tolist() for column in part["var"].columns},
            "X": part["X"],
        }

    expected = {"obs_names": obs.index.tolist(), "obs": obs, "obsm": maps, "spatial": study.tissue}
    if modalities:
        expected["modalities"] = {name: written(part) for name, part in modalities.items()}
    else:
        expected.update(written(genes))

    def validate(stage: Path) -> dict[str, Any]:
        measured = pb.validate_store(stage, contract=contract, expected=expected)
        if not record:
            pb.require_recorded(dataset_id, contract, measured)
        return measured

    measured = pb.stage_validate_publish(output_path, force=force, writer=write_stage, validator=validate)
    if record:
        pb.record_measurement(dataset_id, provenance, measured)


def main() -> None:
    environment = pb.load_environment()
    pb.configure_process(environment)
    parser = argparse.ArgumentParser(description="Build one pinned sample of a published study from its public files.")
    parser.add_argument("--dataset", required=True, choices=sorted(READERS))
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=Path(os.environ.get("CELLUCID_ANNDATA_DIR", DEFAULT_SOURCE_DIR)),
        help=(
            "Directory holding the study's files in a folder of its id, where they are not to be downloaded, and the "
            "naming releases gene_symbols.py fetch places (default: $CELLUCID_ANNDATA_DIR, else ../.anndatas beside "
            "this repository)."
        ),
    )
    parser.add_argument("--output", type=Path, help="Zarr store folder to write (default: anndata/<dataset>.zarr).")
    parser.add_argument("--force", action="store_true", help="Atomically replace an existing store.")
    parser.add_argument(
        "--record",
        action="store_true",
        help="Record what the build derives and the measured store in sources/<dataset>.json.",
    )
    args = parser.parse_args()
    provenance = pb.load_provenance(args.dataset)
    output = args.output if args.output is not None else pb.store_path(args.dataset)
    output_path = Path(os.path.abspath(os.fspath(output)))

    # Producer and runtime preflights deliberately precede network and output writes.
    cellucid = pb.preflight_runtime(environment)
    pb.preflight_output(output_path, force=args.force)
    source_dir = args.source_dir.resolve()
    with tempfile.TemporaryDirectory(prefix=f"cellucid-{args.dataset}-") as downloads:
        _build(
            args.dataset,
            source_files(provenance["source"], source_dir / args.dataset, Path(downloads)),
            source_dir,
            output_path,
            force=args.force,
            record=args.record,
            provenance=provenance,
            cellucid=cellucid,
        )


if __name__ == "__main__":
    main()
