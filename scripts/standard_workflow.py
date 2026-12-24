"""Scanpy's standard workflow, for a sample whose source holds counts and no map.

Counts normalized to a total a cell and ``log1p``, the most variable genes, a
PCA on them, one nearest-neighbor graph on the PCA and the graph's UMAPs:
``build_pbmc10k.py`` and ``build_study.py`` compute them here, on a working
copy (the published ``X`` stays the raw counts), with the parameters
``sources/<id>.json`` pins under ``analysis_contract``. Seeded and on one
thread, every value is a function of the pinned file and environment, and each
is checked against the record or, by a recording build, written into it.

Like ``pinned_build.py``, the module imports nothing outside the standard
library at import time.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pinned_build as pb


@dataclass(frozen=True)
class Workflow:
    """What the workflow computed of the cells."""

    pca: Any
    #: The cells with the graph and Scanpy's record of it (``obsp``, ``uns['neighbors']``) and the PCA.
    graph: Any
    connectivities: Any
    #: The UMAP of each dimension asked for.
    umaps: dict[int, Any]


def normalized(counts: Any, cells: Any, contract: dict[str, Any]) -> Any:
    """A working copy of ``counts`` (cells by genes), each cell scaled to the pinned total, then ``log1p``."""
    import anndata as ad
    import pandas as pd
    import scanpy as sc

    work = ad.AnnData(X=counts.copy(), obs=pd.DataFrame(index=cells.copy()))
    sc.pp.normalize_total(work, target_sum=contract["target_sum"])
    sc.pp.log1p(work)
    return work


def variable_genes(work: Any, contract: dict[str, Any], derivation: pb.Derivation) -> Any:
    """The columns of the most variable genes of a :func:`normalized` copy, in column order."""
    import numpy as np
    import scanpy as sc

    found = sc.pp.highly_variable_genes(
        work, n_top_genes=contract["n_top_genes"], flavor=contract["flavor"], inplace=False
    )
    positions = np.flatnonzero(found["highly_variable"].to_numpy())
    derivation.value(
        "highly variable gene digest", pb.hash_strings(positions.tolist()), contract, "positions_json_sha256"
    )
    return positions


def run(work: Any, contract: dict[str, Any], derivation: pb.Derivation) -> Workflow:
    """The PCA, the graph and the UMAPs of a :func:`normalized` copy.

    ``contract`` is the record's ``analysis_contract``: its
    ``highly_variable_genes``, ``pca``, ``neighbors`` and ``umap``, whose
    ``embeddings`` name the dimensions laid out (``"2d"``).
    """
    import anndata as ad
    import numpy as np
    import pandas as pd
    import scanpy as sc

    pca, graph, layout = contract["pca"], contract["neighbors"], contract["umap"]
    work.var["highly_variable"] = np.isin(
        np.arange(work.n_vars), variable_genes(work, contract["highly_variable_genes"], derivation)
    )
    sc.pp.pca(
        work,
        n_comps=pca["n_comps"],
        svd_solver=pca["svd_solver"],
        random_state=pca["random_state"],
        mask_var="highly_variable",
    )
    latent = derivation.float_array("PCA", np.asarray(work.obsm["X_pca"], dtype=np.float32), pca["embedding"])
    host = ad.AnnData(obs=pd.DataFrame(index=work.obs_names.copy()), obsm={"X_pca": latent})
    sc.pp.neighbors(host, n_neighbors=graph["n_neighbors"], use_rep="X_pca", random_state=graph["random_state"])
    connectivities = host.obsp["connectivities"].tocsr()
    connectivities.eliminate_zeros()
    if (abs(connectivities - connectivities.T) > 0).nnz != 0:
        raise ValueError("The kNN graph must be symmetric.")
    if connectivities.diagonal().sum() != 0:
        raise ValueError("The kNN graph must have a zero diagonal.")
    digest, nnz = pb.hash_sparse(connectivities)
    derivation.value("kNN graph nnz", nnz, graph, "connectivities_nnz")
    derivation.value("kNN graph canonical digest", digest, graph, "connectivities_canonical_csr_sha256")

    umaps: dict[int, Any] = {}
    for name, expected in layout["embeddings"].items():
        # Each layout runs on a throwaway AnnData carrying the same graph,
        # so sc.tl.umap never rebuilds it.
        scratch = ad.AnnData(
            obs=pd.DataFrame(index=host.obs_names.copy()),
            obsp={"connectivities": host.obsp["connectivities"], "distances": host.obsp["distances"]},
            obsm={"X_pca": latent},
            uns={"neighbors": dict(host.uns["neighbors"])},
        )
        dimension = int(name.removesuffix("d"))
        sc.tl.umap(scratch, n_components=dimension, min_dist=layout["min_dist"], random_state=layout["random_state"])
        umaps[dimension] = derivation.float_array(
            f"{dimension}D UMAP", np.asarray(scratch.obsm["X_umap"], dtype=np.float32), expected
        )
    return Workflow(pca=latent, graph=host, connectivities=connectivities, umaps=umaps)
