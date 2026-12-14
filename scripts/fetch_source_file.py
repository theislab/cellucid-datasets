"""Publish a sample that is its source file, unchanged.

Most samples are built: a pinned build turns a source file into a
Cellucid-ready AnnData store (``pinned_build.py``). A sample whose point is to
be the file a person gets from its publisher (a Cell Ranger ``.h5`` straight
from 10x Genomics, which Cellucid opens to an empty view and computes from) is
not built at all. Its ``sources/<id>.json`` names this script as its builder,
the source's URL with its byte count and SHA-256, and ``published_file.path``,
where the file is published below the repository.

This script downloads the source (or copies a local copy given with
``--from``) into a hidden sibling of the published path, measuring its bytes
as it writes them, and moves it into place only when its byte count and
SHA-256 are the recorded ones. Nothing about the file is changed: the
published bytes are the publisher's. ``--check`` verifies the published file
against the record without the network.

    python scripts/fetch_source_file.py --dataset pbmc10k
    python scripts/fetch_source_file.py --dataset pbmc10k --from ~/Downloads/<file>.h5
    python scripts/fetch_source_file.py --dataset pbmc10k --check

Like ``pinned_build.py``, it imports nothing outside the standard library.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pinned_build as pb  # noqa: E402

BUILDER = "scripts/fetch_source_file.py"
# What the request says it is: a plain client, named by the repository it
# fetches for, never by a person.
USER_AGENT = "cellucid-datasets/fetch_source_file"


def published_path(record: dict[str, Any], *, root: Path = pb.REPOSITORY_ROOT) -> Path:
    """Where ``record`` publishes its file: a plain file directly in ``anndata/``."""
    relative = PurePosixPath(record["published_file"]["path"])
    if (
        relative.is_absolute()
        or len(relative.parts) != 2
        or relative.parts[0] != "anndata"
        or relative.name.startswith(".")
    ):
        raise ValueError(
            f"published_file.path must name a file directly in anndata/, "
            f"not hidden; got {str(relative)!r}."
        )
    return root / relative


def load_record(dataset_id: str) -> dict[str, Any]:
    """``sources/<dataset_id>.json``, which must name this script as its builder."""
    record = pb.load_provenance(dataset_id)
    pb.require_equal(f"sources/{dataset_id}.json builder", record.get("builder"), BUILDER)
    return record


def partial_path(target: Path) -> Path:
    """The hidden sibling a download is written to (``.gitignore`` keeps it out)."""
    return target.parent / f".{target.name}.partial"


def copy_measured(source: BinaryIO, destination: Path) -> tuple[str, int]:
    """Write ``source`` to ``destination``, returning the SHA-256 and byte count written."""
    digest = hashlib.sha256()
    size = 0
    with destination.open("xb") as written:
        while chunk := source.read(pb.READ_CHUNK_BYTES):
            digest.update(chunk)
            size += len(chunk)
            written.write(chunk)
        written.flush()
        os.fsync(written.fileno())
    return digest.hexdigest(), size


def open_source(source: dict[str, Any], local: Path | None) -> BinaryIO:
    """The source's bytes: a local copy when one is given, else its URL."""
    if local is not None:
        return local.open("rb")
    request = urllib.request.Request(source["url"], headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(request, timeout=60)  # noqa: S310 - the recorded https URL


def publish_source_file(
    record: dict[str, Any],
    target: Path,
    *,
    local: Path | None = None,
    force: bool = False,
) -> str:
    """Place the recorded source at ``target``, unchanged, or refuse.

    Returns what was done: ``"placed"``, or ``"in place"`` when ``target``
    already holds the recorded bytes. A file at ``target`` with other bytes is
    replaced only with ``force``; a download whose bytes are not the recorded
    ones never replaces anything.
    """
    source = record["source"]
    if source["size_bytes"] > pb.GITHUB_MAX_FILE_BYTES:
        raise ValueError(
            f"The source is {source['size_bytes']} bytes, more than GitHub accepts in one file."
        )
    with pb.exclusive_publish_lock(target):
        if os.path.lexists(target):
            if target.is_symlink() or not target.is_file():
                raise ValueError(f"{target} exists and is not a regular file.")
            if pb.hash_and_size(target) == (source["sha256"], source["size_bytes"]):
                return "in place"
            if not force:
                raise FileExistsError(
                    f"{target} holds other bytes than the recorded source. "
                    "Pass --force to replace it with the recorded source."
                )
        partial = partial_path(target)
        if os.path.lexists(partial):
            raise RuntimeError(
                f"A download from an interrupted run is still in place: {partial}. "
                "Remove it once no fetch is running, then rerun."
            )
        try:
            with open_source(source, local) as stream:
                sha256, size = copy_measured(stream, partial)
            pb.require_equal("The downloaded byte count", size, source["size_bytes"])
            pb.require_equal("The downloaded SHA-256", sha256, source["sha256"])
            os.replace(partial, target)
            pb.fsync_directory(target.parent)
        finally:
            if os.path.lexists(partial):
                partial.unlink()
                pb.fsync_directory(target.parent)
    return "placed"


def check_published_file(record: dict[str, Any], target: Path) -> None:
    """Refuse a published file whose bytes are not the recorded source's."""
    pb.verify_input_file(target, record["source"], label=f"The published {target.name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dataset", required=True, help="The dataset id, as in sources/<id>.json.")
    parser.add_argument("--from", dest="local", type=Path, help="A local copy of the source to place instead of downloading it.")
    parser.add_argument("--force", action="store_true", help="Replace a published file whose bytes differ.")
    parser.add_argument("--check", action="store_true", help="Only verify the published file against the record.")
    options = parser.parse_args(argv)
    record = load_record(options.dataset)
    target = published_path(record)
    if options.check:
        check_published_file(record, target)
        print(f"{target.relative_to(pb.REPOSITORY_ROOT)}: the recorded source, {record['source']['size_bytes']} bytes")
        return 0
    if options.local is not None and not options.local.is_file():
        parser.error(f"--from names no file: {options.local}")
    outcome = publish_source_file(record, target, local=options.local, force=options.force)
    print(f"{target.relative_to(pb.REPOSITORY_ROOT)}: {outcome}, sha256 {record['source']['sha256']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
