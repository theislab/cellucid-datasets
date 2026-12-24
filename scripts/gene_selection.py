#!/usr/bin/env python3
"""Choose the genes a sample publishes: its most variable ones.

Suo is built from its public CELLxGENE release, which holds every gene the
study measured. Its store publishes the genes Scanpy selects as highly
variable in it, as many as keep the sample site within GitHub Pages' size
limit beside the other samples; the method, its parameters, the count and the
genes that must be among them are pinned in ``sources/suo.json``
(``gene_selection``), and the build runs the selection on every build:
nothing is kept by hand.

The method is analytic Pearson residuals (Lause, Berens & Kobak 2021, Genome
Biology 22:258) as Scanpy implements them,
``scanpy.experimental.pp.highly_variable_genes(flavor="pearson_residuals",
batch_key=..., theta=..., clip=None)``, on the raw integer counts, one batch
per donor. Scanpy ranks the genes within each batch by their residual
variance, then orders them by the number of batches in whose top
``n_top_genes`` a gene ranks (more first), then by its median rank among
those batches (lower first). ``n_top_genes`` is therefore the count published:
the first genes of an order made for a larger count are the ones every batch
ranks among many, and the marker of a cell type some donors lack falls behind
them. :func:`ranked_order` is that order, made total by the gene's column
position, and :func:`rank_by_pearson_residuals` checks that its first
``n_top_genes`` are exactly the genes Scanpy selects. The sample publishes
those, in the source's column order, and a build whose selection leaves out a
gene the record requires (a marker of the sample's cell types) is refused
(:func:`select_published`). There is no random step.

Like ``pinned_build.py``, the module imports nothing outside the standard
library at import time.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any


def ranked_order(batch_counts: Sequence[int], median_ranks: Sequence[float]) -> list[int]:
    """Every gene's column position, the most variable first.

    ``batch_counts[i]`` is the number of batches whose top genes gene ``i`` is
    among, ``median_ranks[i]`` its median rank in those batches (NaN when it
    is in none). More batches come first, then the lower median rank, then
    the lower column position; a gene in no batch comes after every ranked one.
    """
    if len(batch_counts) != len(median_ranks):
        raise ValueError("Every gene needs both its batch count and its median rank.")

    def key(position: int) -> tuple[int, float, int]:
        rank = float(median_ranks[position])
        return (-int(batch_counts[position]), math.inf if math.isnan(rank) else rank, position)

    return sorted(range(len(batch_counts)), key=key)


def select_published(
    order: Sequence[int],
    names: Sequence[str],
    n_top_genes: int,
    required: Sequence[str],
) -> tuple[list[int], dict[str, int]]:
    """The first ``n_top_genes`` genes of ``order``, in column order.

    Returns the published genes' column positions and each required gene's
    place, its 1-based position in ``order``. A required gene that is not
    among the published ones, or that ``names`` does not name exactly once, is
    refused.
    """
    if not 0 < n_top_genes <= len(order):
        raise ValueError(f"Cannot publish {n_top_genes} of {len(order)} ranked genes.")
    place = {position: index + 1 for index, position in enumerate(order)}
    places: dict[str, int] = {}
    for name in required:
        matches = [position for position, gene in enumerate(names) if gene == name]
        if len(matches) != 1:
            raise ValueError(f"Required gene {name!r} names {len(matches)} genes of the source, not one.")
        places[name] = place[matches[0]]
    left_out = {name: place for name, place in places.items() if place > n_top_genes}
    if left_out:
        raise ValueError(f"The {n_top_genes} most variable genes leave out required genes, by their place: {left_out}.")
    return sorted(order[:n_top_genes]), places


def rank_by_pearson_residuals(counts: Any, batches: Sequence[str], contract: Mapping[str, Any]) -> list[int]:
    """:func:`ranked_order` of ``counts`` (cells by genes, raw integer counts) by Pearson residuals.

    ``contract`` is the record's ``gene_selection``: ``n_top_genes`` and
    ``theta`` are Scanpy's parameters. The first ``n_top_genes`` of the order
    must be Scanpy's own selection.
    """
    import anndata as ad
    import numpy as np
    import pandas as pd
    import scanpy as sc

    adata = ad.AnnData(
        X=counts,
        obs=pd.DataFrame({"batch": np.asarray(batches, dtype=str)}, index=pd.RangeIndex(counts.shape[0]).astype(str)),
        var=pd.DataFrame(index=pd.RangeIndex(counts.shape[1]).astype(str)),
    )
    sc.experimental.pp.highly_variable_genes(
        adata,
        flavor="pearson_residuals",
        n_top_genes=contract["n_top_genes"],
        batch_key="batch",
        theta=contract["theta"],
        clip=None,
        subset=False,
    )
    var = adata.var
    order = ranked_order(
        var["highly_variable_nbatches"].to_numpy().tolist(),
        var["highly_variable_rank"].to_numpy(dtype=np.float64).tolist(),
    )
    selected = np.flatnonzero(var["highly_variable"].to_numpy()).tolist()
    if sorted(order[: contract["n_top_genes"]]) != selected:
        raise ValueError("The ranked order's top genes are not the ones Scanpy selects.")
    return order
