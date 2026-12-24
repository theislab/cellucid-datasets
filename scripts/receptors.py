"""T cell receptors as columns of the cells: each cell's clone, and its chains.

A sample with receptors publishes the columns Cellucid itself makes of a table
of receptors (Cell Ranger's ``filtered_contig_annotations.csv``, an AIRR
table), under the same names and by the same rule, so the sample looks as a
person's own data does:

- a chain is a productive one with a locus and a CDR3;
- a clone is the cells of one donor whose every chain has the same V gene and
  the same CDR3, by its nucleotides;
- a receptor without a beta or delta chain names no clone: cells that share an
  alpha chain alone may be of several;
- a receptor with two beta or delta chains, or with three alpha or gamma
  chains, is two cells in one droplet, unless another cell of the sample has
  the very same;
- ``clone_size`` counts the clone's cells in the cell's own sample.

Like ``pinned_build.py``, the module imports nothing outside the standard
library at import time.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from typing import Any, NamedTuple

LOCI = ("TRA", "TRB", "TRG", "TRD")
#: The loci whose chain tells a clone: one in a cell.
TELLING = frozenset({"TRB", "TRD"})


class Chain(NamedTuple):
    locus: str
    v: str
    cdr3: str
    cdr3_nt: str
    #: How much of the chain was read: molecules, then reads.
    weight: tuple[int, int]

    @property
    def same(self) -> tuple[str, str, str]:
        """What another chain must have to be the same."""
        return (self.locus, self.v, self.cdr3_nt)


def read_airr_chains(group: Any) -> list[list[Chain]]:
    """Every cell's productive chains from ``obsm['airr']``, an awkward array of AIRR records.

    ``group`` is its HDF5 group: a list of records a cell, whose form names
    the buffers of each field. The strings of a field are one run of bytes
    with their offsets, and an index of them that is -1 for a missing one.
    """
    form = json.loads(group.attrs["form"])
    records = form["content"]
    contents = dict(zip(records["fields"], records["contents"], strict=True))

    def numbers(field: str) -> Any:
        return group[f"{contents[field]['form_key']}-data"][()]

    def strings(field: str) -> list[str]:
        option = contents[field]
        text = option["content"]
        index = group[f"{option['form_key']}-index"][()]
        offsets = group[f"{text['form_key']}-offsets"][()]
        data = group[f"{text['content']['form_key']}-data"][()].tobytes()
        return ["" if at < 0 else data[offsets[at] : offsets[at + 1]].decode("utf-8") for at in index.tolist()]

    offsets = group[f"{form['form_key']}-offsets"][()].tolist()
    productive = numbers("productive")
    molecules, reads = numbers("duplicate_count"), numbers("consensus_count")
    locus, v_call, junction, junction_aa = (strings(field) for field in ("locus", "v_call", "junction", "junction_aa"))
    chains = [
        Chain(locus[at], v_call[at].split(",")[0].split("*")[0], junction_aa[at], junction[at], (int(molecules[at]), int(reads[at])))
        if productive[at] and locus[at] in LOCI and junction[at]
        else None
        for at in range(len(locus))
    ]
    if len(chains) != offsets[-1]:
        raise ValueError(f"The cells name {offsets[-1]} chains, and the file holds {len(chains)}.")
    cells = []
    for start, stop in zip(offsets, offsets[1:], strict=False):
        kept = {chain.same: chain for chain in reversed(chains[start:stop]) if chain is not None}
        cells.append(sorted(kept.values(), key=lambda chain: (LOCI.index(chain.locus), [-count for count in chain.weight], chain.same)))
    return cells


def clone_columns(cells: Sequence[Sequence[Chain]], samples: Sequence[str], donors: Sequence[str]) -> tuple[Any, dict[str, int]]:
    """The receptor columns of the cells, and how many cells and clones each rule gave."""
    import numpy as np
    import pandas as pd

    receptors = [tuple(sorted(chain.same for chain in chains)) for chains in cells]
    alike = Counter(zip(samples, receptors, strict=True))
    clone_of: list[tuple[str, Any] | None] = []
    one_chain = two_cells = 0
    for receptor, sample, donor in zip(receptors, samples, donors, strict=True):
        telling = sum(locus in TELLING for locus, _, _ in receptor)
        # Of the chains that tell a clone one is read of a cell, of the others up to two.
        several = telling > 1 or len(receptor) - telling > 2
        if several and alike[sample, receptor] < 2:
            two_cells += 1
            clone_of.append(None)
        elif telling == 0:
            one_chain += bool(receptor)
            clone_of.append(None)
        else:
            clone_of.append((donor, receptor))

    # A donor's clones are numbered from its largest, the one met first before its equals.
    sizes = Counter(clone for clone in clone_of if clone is not None)
    first = {clone: row for row, clone in reversed(list(enumerate(clone_of)))}
    ordered = sorted(sizes, key=lambda clone: (clone[0], -sizes[clone], first[clone]))
    rank: Counter[str] = Counter()
    names = {}
    for clone in ordered:
        rank[clone[0]] += 1
        names[clone] = f"{clone[0]} clone {rank[clone[0]]}"
    in_sample = Counter((sample, clone) for sample, clone in zip(samples, clone_of, strict=True))

    def said(chains: Sequence[Chain]) -> str | None:
        counts = Counter(chain.locus for chain in chains)
        return " + ".join(locus if counts[locus] == 1 else f"{counts[locus]} {locus}" for locus in LOCI if counts[locus]) or None

    def main(locus: str, field: str) -> list[str | None]:
        return [next((getattr(chain, field) or None for chain in chains if chain.locus == locus), None) for chains in cells]

    columns: dict[str, Any] = {
        "clone": pd.Categorical([names.get(clone) for clone in clone_of], [names[clone] for clone in ordered]),
        "clone_size": np.asarray(
            [np.nan if clone is None else in_sample[sample, clone] for sample, clone in zip(samples, clone_of, strict=True)],
            dtype=np.float64,
        ),
        "chains": pd.Categorical([said(chains) for chains in cells]),
    }
    for locus in LOCI:
        if any(chain.locus == locus for chains in cells for chain in chains):
            columns[f"{locus}_cdr3"] = pd.Categorical(main(locus, "cdr3"))
            columns[f"{locus}_v"] = pd.Categorical(main(locus, "v"))
    held_in = {clone: set() for clone in ordered}
    for sample, clone in zip(samples, clone_of, strict=True):
        if clone is not None:
            held_in[clone].add(sample)
    census = {
        "cells_with_a_receptor": sum(bool(receptor) for receptor in receptors),
        "cells_with_a_clone": sum(sizes.values()),
        "cells_of_one_chain": one_chain,
        "cells_of_two_cells": two_cells,
        "clones": len(sizes),
        "clones_of_two_cells_or_more": sum(size > 1 for size in sizes.values()),
        "clones_in_two_samples_or_more": sum(len(held) > 1 for held in held_in.values()),
    }
    return pd.DataFrame(columns), census
