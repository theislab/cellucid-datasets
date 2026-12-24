#!/usr/bin/env python3
"""Name the human samples' genes from two dated public releases.

The sources of Garcia, He and Kanemaru name their genes by versioned Ensembl
accession (``ENSG00000156738.18``), Suo's CELLxGENE release and the 10k PBMCs'
Cell Ranger file by accession without a version. Their builds give each gene
its symbol from the two releases ``sources/gene-symbols.json`` names, each a
file its publisher releases once and never changes, verified by its byte count
and SHA-256 before it is read: HGNC's complete set of approved symbols of one
month, with the Ensembl gene each symbol names, and the gene annotation (GTF)
of the Ensembl release whose accession versions the integration outputs carry.
Nothing is kept by hand: the table is read from the releases' own files on
every build.

The naming rule (:func:`name_genes`):

- an identifier that is not an Ensembl accession is already a name and is
  kept as it is;
- an accession takes the HGNC symbol approved for its gene, else the name the
  Ensembl release gives that accession (at that version, or at the one other
  version it holds the gene at);
- an accession neither release names, or whose name two genes would share,
  keeps the accession as its name.

Every gene is published: none is left out for want of a symbol, and the
accession is always kept beside the name.

    python scripts/gene_symbols.py fetch --source-dir ../.anndatas
    python scripts/gene_symbols.py census --source-dir ../.anndatas

``fetch`` places the recorded releases' files in the source directory;
``census`` prints, for each atlas that publishes every gene of its source, how
its genes are named. Like ``pinned_build.py``, the naming imports nothing
outside the standard library.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_source_file as fetch  # noqa: E402
import pinned_build as pb  # noqa: E402

RECORD_PATH = pb.REPOSITORY_ROOT / "sources" / "gene-symbols.json"
# An Ensembl gene accession, with or without its annotation version.
ENSEMBL_ACCESSION = re.compile(r"^ENSG\d")
_ATTRIBUTE = re.compile(r'(\w+) "([^"]*)"')
ATLAS_IDENTIFIER_FILES = {
    "garcia": "varnames/dataset_complete_Garcia_varnames.pickle",
    "he": "varnames/dataset_complete_He_varnames.pickle",
    "kanemaru": "varnames/dataset_complete_Kanemaru_varnames.pickle",
}


def load_record(path: Path = RECORD_PATH) -> dict[str, Any]:
    """The releases' record: which HGNC set and Ensembl release name the genes, and their files' bytes."""
    record = json.loads(path.read_text(encoding="utf-8"))
    ensembl = record["ensembl"]
    pb.require_equal(
        "the Ensembl release file's URL",
        ensembl["url"],
        f"https://ftp.ensembl.org/pub/release-{ensembl['release']}/gtf/homo_sapiens/{ensembl['file']}",
    )
    hgnc = record["hgnc"]
    pb.require_equal(
        "the HGNC set's URL",
        hgnc["url"],
        "https://storage.googleapis.com/public-download-files/hgnc/archive/archive/monthly/tsv/"
        f"hgnc_complete_set_{hgnc['date']}.txt",
    )
    pb.require_equal("the HGNC set's file", hgnc["file"], f"hgnc_complete_set_{hgnc['date']}.txt")
    return record


def read_approved_symbols(lines: Iterable[str]) -> dict[str, str]:
    """HGNC's approved symbol of every Ensembl gene it names once, by unversioned accession.

    A gene HGNC gives two approved symbols has no one symbol and is left out.
    """
    rows = csv.DictReader(lines, delimiter="\t")
    symbols: dict[str, set[str]] = {}
    for row in rows:
        pb.require_equal(f"the HGNC status of {row['symbol']}", row["status"], "Approved")
        if row["ensembl_gene_id"]:
            symbols.setdefault(row["ensembl_gene_id"], set()).add(row["symbol"])
    if not symbols:
        raise ValueError("The HGNC set names no Ensembl gene.")
    return {gene: next(iter(names)) for gene, names in symbols.items() if len(names) == 1}


def read_gene_names(lines: Iterable[str]) -> dict[str, str | None]:
    """Every gene of an Ensembl GTF, by versioned accession, with its name or None.

    A gene the release gives no ``gene_name`` maps to None. The same accession
    twice with two names is refused: the release would not name it.
    """
    names: dict[str, str | None] = {}
    for line in lines:
        if line.startswith("#"):
            continue
        fields = line.rstrip("\n").split("\t")
        if len(fields) != 9:
            raise ValueError(f"A GTF line holds {len(fields)} fields, not 9: {line[:80]!r}")
        if fields[2] != "gene":
            continue
        attributes = dict(_ATTRIBUTE.findall(fields[8]))
        accession = f"{attributes['gene_id']}.{attributes['gene_version']}"
        name = attributes.get("gene_name") or None
        if accession in names and names[accession] != name:
            raise ValueError(f"The release names {accession} twice: {names[accession]!r} and {name!r}.")
        names[accession] = name
    if not names:
        raise ValueError("The GTF holds no gene.")
    return names


def read_releases(source_dir: Path, record: dict[str, Any]) -> tuple[dict[str, str], dict[str, str | None]]:
    """The recorded releases' names, from their verified files in ``source_dir``."""
    hgnc_path = source_dir / record["hgnc"]["file"]
    ensembl_path = source_dir / record["ensembl"]["file"]
    pb.verify_input_file(hgnc_path, record["hgnc"], label="The HGNC set")
    pb.verify_input_file(ensembl_path, record["ensembl"], label="The Ensembl release's GTF")
    with hgnc_path.open(encoding="utf-8", newline="") as handle:
        approved = read_approved_symbols(handle)
    with gzip.open(ensembl_path, "rt", encoding="utf-8") as handle:
        release = read_gene_names(handle)
    return approved, release


def name_genes(
    upstream: list[str], approved: dict[str, str], release: dict[str, str | None]
) -> tuple[list[str], dict[str, int]]:
    """One unique name for every upstream gene, in order, and how each was named."""
    by_gene: dict[str, list[str]] = {}
    for accession in release:
        by_gene.setdefault(accession.split(".")[0], []).append(accession)

    def resolve(identifier: str) -> tuple[str | None, str]:
        if not ENSEMBL_ACCESSION.match(identifier):
            return identifier, "passed_through"
        if identifier.split(".")[0] in approved:
            return approved[identifier.split(".")[0]], "named_by_hgnc"
        if identifier in release:
            name = release[identifier]
            return name, "named_by_ensembl" if name else "unnamed"
        versions = by_gene.get(identifier.split(".")[0], [])
        if not versions:
            return None, "absent_from_both"
        names = {release[accession] for accession in versions}
        if len(names) != 1 or None in names:
            return None, "unnamed"
        return names.pop(), "named_by_ensembl"

    resolved = [resolve(identifier) for identifier in upstream]
    if len(set(upstream)) != len(upstream):
        raise ValueError("Upstream gene identifiers must be unique.")
    # An Ensembl name can be an accession (a gene named after itself): no symbol.
    candidates = [
        name if name is not None and (kind == "passed_through" or not ENSEMBL_ACCESSION.match(name)) else None
        for name, kind in resolved
    ]
    counts = Counter(name for name in candidates if name is not None)
    names: list[str] = []
    census = Counter({
        "passed_through": 0,
        "named_by_hgnc": 0,
        "named_by_ensembl": 0,
        "unnamed": 0,
        "absent_from_both": 0,
        "shared_symbol": 0,
    })
    for identifier, (_, kind), name in zip(upstream, resolved, candidates, strict=True):
        if kind == "passed_through":
            names.append(identifier)
        elif name is None:
            names.append(identifier)
            kind = kind if kind == "absent_from_both" else "unnamed"
        elif counts[name] > 1:
            # Two genes the releases would give one name: neither takes it.
            names.append(identifier)
            kind = "shared_symbol"
        else:
            names.append(name)
        census[kind] += 1
    if len(set(names)) != len(names):
        raise ValueError("A symbol and an accession collide: the gene names are not unique.")
    return names, {**census, "published": len(names)}


def _command_fetch(options: argparse.Namespace) -> int:
    record = load_record()
    for key in ("hgnc", "ensembl"):
        target = options.source_dir / record[key]["file"]
        outcome = fetch.publish_source_file({"source": record[key]}, target, force=options.force)
        print(f"{target}: {outcome}")
    return 0


def _command_census(options: argparse.Namespace) -> int:
    import pandas as pd

    approved, release = read_releases(options.source_dir, load_record())
    for dataset_id, relative in ATLAS_IDENTIFIER_FILES.items():
        frame = pd.read_pickle(options.source_dir / relative)
        upstream = [str(identifier) for identifier in frame.index]
        names, census = name_genes(upstream, approved, release)
        markers = {marker: marker in names for marker in options.marker}
        print(json.dumps({"dataset": dataset_id, **census, "markers": markers}))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("fetch", "census"):
        command = commands.add_parser(name)
        command.add_argument(
            "--source-dir",
            type=Path,
            default=Path(os.environ.get("CELLUCID_ANNDATA_DIR", pb.REPOSITORY_ROOT.parent / ".anndatas")),
            help=(
                "The directory holding the atlases' sources (default: $CELLUCID_ANNDATA_DIR, "
                "else ../.anndatas beside this repository)."
            ),
        )
    commands.choices["fetch"].add_argument("--force", action="store_true", help="Replace a file whose bytes differ.")
    commands.choices["census"].add_argument("--marker", action="append", default=[], help="A symbol to look for.")
    options = parser.parse_args(argv)
    return {"fetch": _command_fetch, "census": _command_census}[options.command](options)


if __name__ == "__main__":
    sys.exit(main())
