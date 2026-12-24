"""The pinned build every published sample dataset is produced by.

The builders (``build_pancreas.py``, ``build_atlas.py``, ``build_pbmc10k.py``,
``build_study.py``) differ only in how a source turns into the arrays
``cellucid.prepare()`` receives. Everything a rebuild has to
prove regardless of the dataset lives here, once:

- the environment: the host (its operating system, machine, C library, CPU
  model, container image and the conda packages the interpreter comes from),
  the interpreter, the exact installed distribution set
  (``requirements-build.lock``), the zlib runtime, the BLAS libraries and the
  CPU kernels they chose, the thread count, the hash seed, and the SHA-256 of
  every Cellucid producer module ``prepare()`` executes, all read from
  ``sources/build-environment.json``. ``repin-host`` and ``repin-producer``
  write it from the host they run on; nothing in it is typed in;
- the input: the source file's size and SHA-256 from ``sources/<id>.json``;
- the derivation: every value the build derives from the source (the neighbor
  graph, the embeddings, the velocity) against what ``sources/<id>.json``
  records of it (:class:`Derivation`);
- the output: a Cellucid-ready AnnData Zarr store (a MuData for a sample of
  several modalities) written to a staged sibling, read back with anndata
  (mudata) and checked element by element against what was written and against the pins in ``sources/<id>.json``, measured byte for byte
  against the recorded store digest, and only then swapped atomically into
  ``anndata/<id>.zarr``. A store written elsewhere (``--output`` on a node's own
  disk) is copied in by ``place``, which publishes only the recorded store;
- the catalog: the store digest is the store's ``version`` in
  ``anndata/datasets.json``, the name of its content the web app keeps what
  it reads and computes of the store under across visits. Beside it stand the
  sample's cells and the dimensions of its maps (:func:`catalog_facts`), which
  the app shows before it reads a store. A recording (``--record``) writes the
  three there, and what the build derived and measured into
  ``sources/<id>.json``; a rebuild requires all of them.

This module imports nothing outside the standard library at import time. The
publisher suite, ``tests/test_pinned_build_publish.py``, runs in CI with no
dependencies installed, and every numerical import below is function-local.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import inspect
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
import warnings
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCES_ROOT = REPOSITORY_ROOT / "sources"
ENVIRONMENT_PATH = SOURCES_ROOT / "build-environment.json"
ANNDATA_ROOT = REPOSITORY_ROOT / "anndata"
CATALOG_PATH = ANNDATA_ROOT / "datasets.json"
READ_CHUNK_BYTES = 1024 * 1024
EXACT_REQUIREMENT_RE = re.compile(r"^([A-Za-z0-9_.-]+)==([^;\s]+)$")
LOWER_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ENVIRONMENT_SCHEMA_VERSION = 3
PROVENANCE_SCHEMA_VERSION = 4
#: Where an Apptainer image keeps its labels, inside the container.
IMAGE_LABELS_PATH = Path("/.singularity.d/labels.json")
#: The labels that say what the build image holds: its name, the base image it
#: is built on (by digest) and the day of Ubuntu's archive its packages are
#: from. An image built again from the same definition carries the same three.
IMAGE_LABELS = {
    "name": "org.cellucid.image",
    "base_digest": "org.cellucid.base.digest",
    "ubuntu_snapshot": "org.cellucid.ubuntu-snapshot",
}
#: What the host is recorded and checked by, each with the name a refusal
#: gives it. The derived values of a store (its neighbor graph, embeddings and
#: velocity) change with the CPU, whose model decides the kernels the BLAS
#: libraries and numpy run, with the C library's mathematics, and with the
#: numerical libraries' own builds.
HOST_FIELDS = {
    "platform_system": "operating system",
    "platform_machine": "machine",
    "libc": "C library",
    "cpu_model": "CPU",
    "image": "container image",
    "conda_packages": "conda packages the interpreter comes from",
}
#: What each BLAS library loaded is recorded by. Its architecture is the CPU
#: kernel set it chose when it loaded.
BLAS_KEYS = ("prefix", "internal_api", "version", "architecture", "threading_layer")
STORE_SUFFIX = ".zarr"
# GitHub blocks a pushed file larger than 100 MiB (its hard per-file limit),
# so a store this repository could not publish is refused here, before it
# replaces anything.
GITHUB_MAX_FILE_BYTES = 100 * 1024 * 1024
# The keyword arguments the builders pass to cellucid.prepare(); a producer
# without one of them is not the producer these pins describe.
PREPARE_KEYWORDS = (
    "format",
    "embeddings",
    "dataset_id",
    "dataset_name",
    "obs",
    "var",
    "gene_expression",
    "layers",
    "connectivities",
    "neighbors",
    "spatial",
    "data",
    "total_counts",
    "total_counts_over",
    "vector_fields",
    "gene_identifiers",
    "dataset_description",
    "citation_text",
    "citation_url",
    "source_name",
    "source_url",
    "embedding_defaults",
    "latent_key",
    "obs_keys",
    "vector_field_default",
    "centroid_min_points",
    "zarr_format",
    "force",
)


# --------------------------------------------------------------------------
# Provenance records
# --------------------------------------------------------------------------


def _validate_record_values(value: Any, *, label: str, path: str = "$") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            if key.endswith("sha256"):
                if (
                    not isinstance(child, str)
                    or LOWER_HEX_SHA256_RE.fullmatch(child) is None
                ):
                    raise ValueError(
                        f"{label} {child_path} must be exactly 64 lowercase "
                        f"hexadecimal characters."
                    )
            _validate_record_values(child, label=label, path=child_path)
        return
    if isinstance(value, list):
        for index, child in enumerate(value):
            _validate_record_values(child, label=label, path=f"{path}[{index}]")
        return
    if isinstance(value, str) and "PENDING" in value:
        raise ValueError(f"{label} {path} contains a forbidden pending placeholder.")


def load_environment() -> dict[str, Any]:
    """Read the one build environment every sample generation is pinned to."""
    environment = json.loads(ENVIRONMENT_PATH.read_text(encoding="utf-8"))
    if environment.get("schema_version") != ENVIRONMENT_SCHEMA_VERSION:
        raise ValueError(
            f"sources/build-environment.json must use schema_version "
            f"{ENVIRONMENT_SCHEMA_VERSION}."
        )
    _validate_record_values(environment, label="sources/build-environment.json")
    return environment


def load_provenance(dataset_id: str) -> dict[str, Any]:
    """Read and shape-check ``sources/<dataset_id>.json``."""
    path = SOURCES_ROOT / f"{dataset_id}.json"
    label = f"sources/{dataset_id}.json"
    provenance = json.loads(path.read_text(encoding="utf-8"))
    if provenance.get("schema_version") != PROVENANCE_SCHEMA_VERSION:
        raise ValueError(
            f"{label} must use schema_version {PROVENANCE_SCHEMA_VERSION}."
        )
    if provenance.get("dataset_id") != dataset_id:
        raise ValueError(f"{label} must describe dataset_id {dataset_id!r}.")
    _validate_record_values(provenance, label=label)
    return provenance


# --------------------------------------------------------------------------
# Small exact helpers
# --------------------------------------------------------------------------


def hash_and_size(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        while chunk := source.read(READ_CHUNK_BYTES):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def require_equal(label: str, actual: Any, expected: Any) -> None:
    if actual != expected:
        raise ValueError(f"{label} is {actual!r}; expected exactly {expected!r}.")


def hash_array(values: Any, dtype: str) -> str:
    import numpy as np

    array = np.ascontiguousarray(np.asarray(values, dtype=np.dtype(dtype)))
    return hashlib.sha256(array.tobytes(order="C")).hexdigest()


def hash_strings(values: Any) -> str:
    import numpy as np

    normalized: list[str | None] = []
    for value in values:
        is_missing_float = isinstance(value, (float, np.floating)) and bool(
            np.isnan(value)
        )
        normalized.append(None if value is None or is_missing_float else str(value))
    payload = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(f"{payload}\n".encode("utf-8")).hexdigest()


def canonical_sparse(values: Any) -> Any:
    import numpy as np
    from scipy import sparse

    matrix = sparse.csr_matrix(values, dtype=np.float32).copy()
    matrix.sum_duplicates()
    matrix.eliminate_zeros()
    matrix.sort_indices()
    return matrix


def hash_sparse(values: Any) -> tuple[str, int]:
    import numpy as np

    matrix = canonical_sparse(values)
    digest = hashlib.sha256()
    digest.update(np.asarray(matrix.shape, dtype="<u8").tobytes())
    digest.update(np.asarray(matrix.indptr, dtype="<u8").tobytes())
    digest.update(np.asarray(matrix.indices, dtype="<u8").tobytes())
    digest.update(np.asarray(matrix.data, dtype="<f4").tobytes())
    return digest.hexdigest(), int(matrix.nnz)


#: The obs field each published store's cells' total counts are in, named to
#: ``cellucid.prepare(total_counts=..., total_counts_over=...)`` and recorded
#: in ``uns['cellucid']['totalCounts']`` with the ``over`` its source records:
#: ``"source panel"`` for Garcia, He and Kanemaru (their sources hold
#: 8,192-gene integration panels, no whole-transcriptome totals), ``"all
#: genes"`` for every other store (every gene of the counts' source, before a
#: gene is selected).
TOTAL_COUNTS_FIELD = "total_counts"


def cell_totals(matrix: Any) -> Any:
    """Each cell's total count over every gene of ``matrix`` (cells x genes), as
    float64: computed from the full source before any gene is selected, so a
    store of a gene panel still records the cell's library size. Refused
    unless the matrix holds counts (whole numbers of at least 0)."""
    import numpy as np
    from scipy import sparse

    values = matrix.data if sparse.issparse(matrix) else np.asarray(matrix)
    if values.size and (float(values.min()) < 0 or not bool(np.all(np.floor(values) == values))):
        raise ValueError("A cell's total count is summed from counts; the source matrix holds other values.")
    return np.asarray(matrix.sum(axis=1, dtype=np.float64)).ravel()


def require_finite(name: str, values: Any) -> None:
    import numpy as np

    array = values.data if hasattr(values, "data") else np.asarray(values)
    if not np.isfinite(array).all():
        raise ValueError(f"{name} must contain only finite values.")


def float_array_summary(values: Any) -> dict[str, Any]:
    """The exact statistics a pinned float32 array is recorded and checked by."""
    import numpy as np

    array = np.ascontiguousarray(np.asarray(values, dtype=np.float32))
    return {
        "shape": list(array.shape),
        "minimum": float(array.min()),
        "maximum": float(array.max()),
        "mean": float(array.mean()),
        "standard_deviation": float(array.std()),
        "f32_sha256": hash_array(array, "<f4"),
    }


def validate_float_array_contract(
    label: str,
    values: Any,
    contract: dict[str, Any],
) -> Any:
    import numpy as np

    array = np.ascontiguousarray(np.asarray(values, dtype=np.float32))
    require_equal(f"{label} shape", list(array.shape), contract["shape"])
    require_finite(label, array)
    require_equal(f"{label} minimum", float(array.min()), contract["minimum"])
    require_equal(f"{label} maximum", float(array.max()), contract["maximum"])
    require_equal(f"{label} mean", float(array.mean()), contract["mean"])
    require_equal(
        f"{label} standard deviation",
        float(array.std()),
        contract["standard_deviation"],
    )
    require_equal(
        f"{label} float32 digest", hash_array(array, "<f4"), contract["f32_sha256"]
    )
    if "nonzero_rows" in contract:
        require_equal(f"{label} nonzero rows", nonzero_row_count(array), contract["nonzero_rows"])
    return array


def nonzero_row_count(array: Any) -> int:
    import numpy as np

    return int(np.count_nonzero(np.linalg.norm(array, axis=1) > 0))


class Derivation:
    """What a build derives from its source, against what ``sources/<id>.json`` records of it.

    The neighbor graph, the embeddings and the velocity a build computes depend
    on the host's numerics (its CPU, C library and BLAS), which the environment
    record pins. A rebuild requires every derived value exactly as recorded. A
    recording build (``--record``) writes each value it measures into the record
    in place instead, and :func:`record_measurement` saves it with the store's
    measurement, so a derived value in the record is always the one the build
    last made. The parameters beside them (seeds, neighbor counts, shapes) are
    read, never written.
    """

    def __init__(self, *, record: bool) -> None:
        self.record = record

    def value(self, label: str, actual: Any, contract: dict[str, Any], key: str) -> None:
        if self.record:
            contract[key] = actual
        else:
            require_equal(label, actual, contract[key])

    def float_array(self, label: str, values: Any, contract: dict[str, Any]) -> Any:
        """A derived float32 array, checked or recorded by its exact statistics."""
        import numpy as np

        if not self.record:
            return validate_float_array_contract(label, values, contract)
        array = np.ascontiguousarray(np.asarray(values, dtype=np.float32))
        require_equal(f"{label} shape", list(array.shape), contract["shape"])
        require_finite(label, array)
        contract.update(float_array_summary(array))
        if "nonzero_rows" in contract:
            contract["nonzero_rows"] = nonzero_row_count(array)
        return array


def verify_input_file(path: Path, contract: dict[str, Any], *, label: str) -> None:
    """Refuse a source file whose byte count or SHA-256 is not the pinned one."""
    if not path.is_file():
        raise FileNotFoundError(f"{label} is not a file: {path}")
    actual_hash, actual_size = hash_and_size(path)
    require_equal(f"{label} byte count", actual_size, contract["size_bytes"])
    require_equal(f"{label} SHA-256", actual_hash, contract["sha256"])


# --------------------------------------------------------------------------
# Environment and producer preflight
# --------------------------------------------------------------------------


def cpu_model() -> str:
    """The CPU's model name as the kernel states it (``/proc/cpuinfo``), else the platform's processor string."""
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "model name":
                return value.strip()
    except OSError:
        pass
    return platform.processor()


def image_identity(labels_path: Path = IMAGE_LABELS_PATH) -> dict[str, Any] | None:
    """The container image this process runs in, by its labels (:data:`IMAGE_LABELS`); None outside one."""
    try:
        labels = json.loads(labels_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return {key: labels.get(label) for key, label in IMAGE_LABELS.items()}


def conda_packages(prefix: Path | None = None) -> list[str]:
    """The conda packages of the environment the interpreter is from, as ``name version build``, sorted.

    Read from the environment's ``conda-meta`` records; none outside a conda
    environment. The build string names the one binary of a version.
    """
    meta = Path(sys.prefix if prefix is None else prefix) / "conda-meta"
    packages = []
    for path in meta.glob("*.json"):
        package = json.loads(path.read_text(encoding="utf-8"))
        packages.append(f"{package['name']} {package['version']} {package['build']}")
    return sorted(packages)


def measure_host() -> dict[str, Any]:
    """The host as ``sources/build-environment.json`` records it (:data:`HOST_FIELDS`)."""
    return {
        "platform_system": platform.system(),
        "platform_machine": platform.machine(),
        "libc": " ".join(part for part in platform.libc_ver() if part),
        "cpu_model": cpu_model(),
        "image": image_identity(),
        "conda_packages": conda_packages(),
    }


def require_host(measured: dict[str, Any], environment: dict[str, Any]) -> None:
    """Refuse a host that is not the recorded one, naming every way it differs."""
    differences = []
    for key, name in HOST_FIELDS.items():
        here, recorded = measured.get(key), environment.get(key)
        if here == recorded:
            continue
        if key == "conda_packages" and isinstance(here, list) and isinstance(recorded, list):
            missing = sorted(set(recorded) - set(here))
            extra = sorted(set(here) - set(recorded))
            differences.append(f"{name}: recorded but not here {missing}; here but not recorded {extra}")
        else:
            differences.append(f"{name}: this host has {here!r}; the record has {recorded!r}")
    if differences:
        raise RuntimeError(
            "This is not the host every published store is built on (sources/build-environment.json):\n  - "
            + "\n  - ".join(differences)
            + "\nWhat a build derives (the neighbor graph, the embeddings, the velocity) depends on the CPU, the C "
            "library and the numerical libraries' builds, so a store built here would differ from the published "
            "one. Build on the recorded host. Moving the build to another host is a decision: run "
            "`python scripts/pinned_build.py repin-host` there, then rebuild every store with --record."
        )


def measure_blas() -> list[dict[str, Any]]:
    """Every BLAS library numpy and scipy load, with the CPU kernels it chose (:data:`BLAS_KEYS`).

    scipy's linear algebra is imported first: it carries its own BLAS, which
    the builds use, and which is loaded only with it.
    """
    import numpy  # noqa: F401
    import scipy.linalg  # noqa: F401
    from threadpoolctl import threadpool_info

    pools = [{key: pool.get(key) for key in BLAS_KEYS} for pool in threadpool_info() if pool.get("user_api") == "blas"]
    return sorted(pools, key=lambda pool: (str(pool["prefix"]), str(pool["version"])))


def blas_thread_counts() -> list[int]:
    from threadpoolctl import threadpool_info

    return [pool.get("num_threads") for pool in threadpool_info() if pool.get("user_api") == "blas"]


def configure_process(environment: dict[str, Any]) -> None:
    """Re-exec under the pinned hash seed, then pin every thread pool to one."""
    expected_hash_seed = environment["python_hash_seed"]
    if os.environ.get("PYTHONHASHSEED") != expected_hash_seed:
        child = os.environ.copy()
        child["PYTHONHASHSEED"] = expected_hash_seed
        os.execve(sys.executable, [sys.executable, *sys.argv], child)
    for key, value in environment["thread_environment"].items():
        os.environ[key] = value
    # scanpy and scvelo draw tqdm bars; they carry no build information.
    os.environ["TQDM_DISABLE"] = "1"


def parse_requirements_lock(lock_path: Path) -> dict[str, str]:
    requirements: dict[str, str] = {}
    for line_number, raw_line in enumerate(
        lock_path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = EXACT_REQUIREMENT_RE.fullmatch(line)
        if match is None:
            raise ValueError(
                f"{lock_path.name}:{line_number} must be one exact name==version pin."
            )
        name, version = match.groups()
        normalized = re.sub(r"[-_.]+", "-", name).lower()
        if normalized in requirements:
            raise ValueError(f"{lock_path.name} repeats package {name!r}.")
        requirements[normalized] = version
    if not requirements:
        raise ValueError(f"{lock_path.name} must contain exact package pins.")
    return requirements


def producer_manifest_sha256(
    repository: Path, source_files: list[dict[str, str]]
) -> str:
    """Verify every pinned producer file and return the manifest digest.

    The pinned set is one explicit path list rather than a directory pattern,
    so a producer file that is renamed or removed fails by name here instead of
    vanishing into an aggregate digest that reports only "something differs".
    """
    if not source_files:
        raise ValueError("Cellucid producer source_files must name the pinned modules.")
    relative_paths = [entry["path"] for entry in source_files]
    if relative_paths != sorted(relative_paths):
        raise ValueError(
            "Cellucid producer source_files must be sorted by repository-relative path."
        )
    if len(set(relative_paths)) != len(relative_paths):
        raise ValueError("Cellucid producer source_files names one path twice.")

    manifest = bytearray()
    for entry in source_files:
        relative = entry["path"]
        parts = PurePosixPath(relative).parts
        if relative != PurePosixPath(relative).as_posix() or parts[:2] != (
            "src",
            "cellucid",
        ):
            raise ValueError(
                f"Cellucid producer source_files entry must be one repository-relative "
                f"POSIX path below src/cellucid: {relative}"
            )
        path = repository / relative
        if not os.path.lexists(path):
            raise FileNotFoundError(
                f"Pinned Cellucid producer file no longer exists: {relative}. "
                f"sources/build-environment.json pins a producer tree {repository} "
                f"no longer has, so a generation cannot be attributed to the code "
                f"that produced it."
            )
        if path.is_symlink() or not path.is_file():
            raise ValueError(
                f"Pinned Cellucid producer file must be one regular file: {relative}"
            )
        file_hash, _ = hash_and_size(path)
        require_equal(f"Cellucid producer {relative} SHA-256", file_hash, entry["sha256"])
        manifest.extend(f"{file_hash}  {relative}\n".encode("utf-8"))
    return hashlib.sha256(manifest).hexdigest()


def executed_producer_modules(repository: Path) -> list[str]:
    """Every producer module the import of ``prepare`` left in ``sys.modules``."""
    repository_root = repository.resolve()
    executed: list[str] = []
    for name, module in sys.modules.items():
        if name != "cellucid" and not name.startswith("cellucid."):
            continue
        origin = getattr(module, "__file__", None)
        if origin is None:
            continue
        resolved = Path(origin).resolve()
        if not resolved.is_relative_to(repository_root):
            continue
        executed.append(resolved.relative_to(repository_root).as_posix())
    return sorted(executed)


def require_writer_within_manifest(
    repository: Path, source_files: list[dict[str, str]]
) -> None:
    """Refuse to build when ``prepare()`` runs producer code nothing pins.

    The pinned set is narrowed to the modules ``prepare()`` actually executes,
    which is only a stronger provenance claim while that set is measured rather
    than asserted. It is measured here, on every run.
    """
    pinned = {entry["path"] for entry in source_files}
    uncovered = [
        relative
        for relative in executed_producer_modules(repository)
        if relative not in pinned
    ]
    if uncovered:
        raise RuntimeError(
            "cellucid.prepare() executes producer modules that "
            "sources/build-environment.json does not pin: "
            + ", ".join(uncovered)
            + ". Add them to cellucid_producer.source_files so the recorded "
            "provenance covers the code that writes the store."
        )


def producer_repository() -> Path:
    """The source tree the imported Cellucid producer is installed from.

    The producer is pinned by the SHA-256 of every module ``prepare()``
    executes, so what matters is that the imported package *is* a source tree
    and that its files hash to the pins, not where that tree is checked out. The
    package must be an editable install of a ``src/cellucid`` layout: an
    installed wheel has no repository to hash.
    """
    import cellucid

    package = Path(inspect.getfile(cellucid)).resolve().parent
    repository = package.parents[1]
    if package != (repository / "src" / "cellucid").resolve():
        raise RuntimeError(
            f"The imported Cellucid producer is {package}, which is not the "
            f"src/cellucid package of a cellucid-python source tree. Install the "
            f"producer editable (pip install --no-deps -e <cellucid-python>) so "
            f"its modules can be hashed against the pins."
        )
    if not (repository / "pyproject.toml").is_file():
        raise RuntimeError(
            f"The imported Cellucid producer {package} has no pyproject.toml two "
            f"levels up, so {repository} is not a cellucid-python source tree."
        )
    return repository


def require_installed_lock(lock_path: Path) -> None:
    """The installed distributions are exactly the lock's, at its versions, plus ``cellucid``, and consistent."""
    requirements = parse_requirements_lock(lock_path)
    for normalized_name, expected_version in requirements.items():
        try:
            actual_version = importlib.metadata.version(normalized_name)
        except importlib.metadata.PackageNotFoundError as error:
            raise RuntimeError(
                f"Canonical build package {normalized_name!r} is not installed."
            ) from error
        require_equal(
            f"installed {normalized_name} version", actual_version, expected_version
        )
    installed: set[str] = set()
    for distribution in importlib.metadata.distributions():
        distribution_name = distribution.metadata["Name"]
        if not isinstance(distribution_name, str) or not distribution_name:
            raise RuntimeError(
                "Canonical build environment contains an unnamed distribution."
            )
        installed.add(re.sub(r"[-_.]+", "-", distribution_name).lower())
    require_equal(
        "installed distribution inventory",
        sorted(installed),
        sorted([*requirements, "cellucid"]),
    )
    pip_check = subprocess.run(
        [sys.executable, "-m", "pip", "check"],
        check=False,
        capture_output=True,
        text=True,
    )
    if pip_check.returncode != 0:
        detail = (pip_check.stdout + pip_check.stderr).strip()
        raise RuntimeError(f"Canonical build environment is inconsistent: {detail}")


def preflight_runtime(environment: dict[str, Any]) -> Any:
    """Fail before any source is read if the canonical runtime differs.

    Returns the ``cellucid`` module, whose ``prepare`` is the producer the pins
    describe.
    """
    producer = environment["cellucid_producer"]
    require_host(measure_host(), environment)
    require_equal(
        "Python implementation",
        platform.python_implementation(),
        environment["implementation"],
    )
    require_equal("Python version", platform.python_version(), environment["python_version"])
    require_equal(
        "zlib runtime version",
        zlib.ZLIB_RUNTIME_VERSION,
        environment["zlib_runtime_version"],
    )

    lock_path = REPOSITORY_ROOT / environment["requirements_lock"]
    lock_hash, _ = hash_and_size(lock_path)
    require_equal(
        "requirements lock SHA-256", lock_hash, environment["requirements_lock_sha256"]
    )
    require_installed_lock(lock_path)

    import numpy as np

    # Importing Cellucid is intentionally part of the producer preflight.
    import cellucid
    from cellucid import prepare

    repository = producer_repository()
    source_files = producer["source_files"]
    require_equal(
        "Cellucid producer source-tree manifest SHA-256",
        producer_manifest_sha256(repository, source_files),
        producer["source_tree_manifest_sha256"],
    )
    require_writer_within_manifest(repository, source_files)

    require_equal(
        "NumPy byte order",
        np.dtype("<f4").byteorder,
        "=" if sys.byteorder == "little" else "<",
    )
    require_equal("BLAS libraries and the CPU kernels they chose", measure_blas(), environment["blas"])
    threads = int(environment["thread_environment"]["OPENBLAS_NUM_THREADS"])
    require_equal("BLAS thread counts", blas_thread_counts(), [threads] * len(environment["blas"]))

    signature = inspect.signature(inspect.unwrap(prepare))
    for keyword in PREPARE_KEYWORDS:
        parameter = signature.parameters.get(keyword)
        if parameter is None or parameter.kind is not inspect.Parameter.KEYWORD_ONLY:
            raise RuntimeError(
                f"cellucid.prepare() must take the keyword-only {keyword}= argument "
                f"the pinned build passes."
            )
    require_equal(
        "Cellucid producer version",
        importlib.metadata.version("cellucid"),
        producer["version"],
    )
    return cellucid


# --------------------------------------------------------------------------
# Staged publication
# --------------------------------------------------------------------------


def store_path(dataset_id: str) -> Path:
    """Where the published store of one dataset lives: ``anndata/<id>.zarr``."""
    return ANNDATA_ROOT / f"{dataset_id}{STORE_SUFFIX}"


def preflight_output(output_path: Path, *, force: bool) -> None:
    if not output_path.is_absolute():
        raise ValueError(f"Output must be an absolute lexical path: {output_path}")
    if not output_path.name.endswith(STORE_SUFFIX) or output_path.name == STORE_SUFFIX:
        raise ValueError(f"Output must be a Zarr store folder named <id>{STORE_SUFFIX}: {output_path}")
    parent = output_path.parent
    if not parent.exists() or parent.is_symlink() or not parent.is_dir():
        raise ValueError(
            f"Output parent must be an existing non-symlink directory: {parent}"
        )
    if hasattr(os, "getuid") and parent.stat(follow_symlinks=False).st_uid != os.getuid():
        raise PermissionError(f"Output parent is not owned by the current user: {parent}")

    current = Path(parent.anchor)
    for component in parent.parts[1:]:
        current /= component
        if current.is_symlink():
            raise ValueError(f"Output parent chain must not contain symlinks: {current}")

    if os.path.lexists(output_path) and output_path.is_symlink():
        raise ValueError(f"Output must not be a symlink: {output_path}")
    if not output_path.exists():
        return
    if not output_path.is_dir():
        raise ValueError(f"Output exists but is not a directory: {output_path}")
    if any(output_path.iterdir()) and not force:
        raise FileExistsError(
            f"Output is non-empty: {output_path}. Pass --force to replace it atomically."
        )


def stage_path(target: Path) -> Path:
    """Return the one fixed sibling a publication stages into.

    ``prepare()`` writes a Zarr store only to a path ending in ``.zarr``, so
    the stage keeps the target's name behind a fixed hidden prefix. The name
    carries no random suffix: a stage an interrupted run left behind is found
    by the next run, which refuses to publish into it, instead of accumulating
    beside the store under names nothing looks for.

    The set-aside backup keeps its random suffix by contrast, because it is
    created with ``os.replace(target, backup)`` -- a fixed name that an
    interrupted run left behind would make that rename fail against a non-empty
    directory -- and because nothing reuses it, so it cannot accumulate.
    """
    return target.parent / f".stage.{target.name}"


def safe_remove_sibling_tree(path: Path, *, target: Path, role: str) -> None:
    if role == "stage":
        recognized = path == stage_path(target)
    else:
        recognized = path.parent == target.parent and path.name.startswith(
            f".{target.name}.{role}-"
        )
    if not recognized:
        raise RuntimeError(f"Refusing to remove non-{role} path: {path}")
    if os.path.lexists(path):
        if path.is_symlink() or not path.is_dir():
            raise RuntimeError(f"Refusing to remove invalid {role} path: {path}")
        shutil.rmtree(path)


def fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def exclusive_publish_lock(target: Path) -> Iterator[None]:
    lock_path = target.parent / f".{target.name}.publish.lock"
    try:
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as error:
        raise FileExistsError(
            f"Another publication owns the non-waiting lock: {lock_path}"
        ) from error
    try:
        try:
            os.write(descriptor, f"{os.getpid()}\n".encode("ascii"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        yield
    finally:
        if os.path.lexists(lock_path):
            metadata = lock_path.lstat()
            if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
                raise RuntimeError(f"Publish lock changed ownership/type: {lock_path}")
            if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
                raise RuntimeError(f"Publish lock changed filesystem owner: {lock_path}")
            lock_path.unlink()
            fsync_directory(target.parent)


def publish_validated_stage(
    stage: Path,
    target: Path,
    *,
    replace: Callable[[Path, Path], None] = os.replace,
) -> None:
    """Atomically swap one validated sibling stage with rollback on failure."""
    if stage != stage_path(target):
        raise ValueError(f"Stage is not an exact target sibling: {stage}")
    if stage.is_symlink() or not stage.is_dir():
        raise ValueError(f"Stage must be one real directory: {stage}")

    backup = target.parent / f".{target.name}.backup-{secrets.token_hex(12)}"
    had_target = target.exists()
    moved_stage = False
    moved_target = False
    published = False
    try:
        if had_target:
            replace(target, backup)
            moved_target = True
        replace(stage, target)
        moved_stage = True
        fsync_directory(target.parent)
        published = True
        if moved_target:
            safe_remove_sibling_tree(backup, target=target, role="backup")
            moved_target = False
        fsync_directory(target.parent)
    except BaseException:
        if not published:
            if moved_stage and target.exists():
                replace(target, stage)
                moved_stage = False
            if moved_target and backup.exists():
                replace(backup, target)
                moved_target = False
            fsync_directory(target.parent)
        raise
    finally:
        if os.path.lexists(stage):
            safe_remove_sibling_tree(stage, target=target, role="stage")
        if os.path.lexists(backup):
            safe_remove_sibling_tree(backup, target=target, role="backup")


def stage_validate_publish(
    target: Path,
    *,
    force: bool,
    writer: Callable[[Path], None],
    validator: Callable[[Path], Any],
    replace: Callable[[Path, Path], None] = os.replace,
) -> Any:
    """Write and validate a sibling stage before changing the final target.

    ``writer`` creates the stage itself (``prepare()`` refuses a path that
    exists); whatever ``validator`` returns is returned once the stage is
    published.
    """
    with exclusive_publish_lock(target):
        preflight_output(target, force=force)
        stage = stage_path(target)
        if os.path.lexists(stage):
            raise RuntimeError(
                f"A stage from an interrupted publication is still in place: "
                f"{stage}. Publishing into it would mix two stores. Remove it "
                f"once no build is running, then rerun."
            )
        try:
            writer(stage)
            if stage.is_symlink() or not stage.is_dir():
                raise RuntimeError(f"The writer did not create the stage store {stage}.")
            measured = validator(stage)
            publish_validated_stage(stage, target, replace=replace)
        finally:
            if os.path.lexists(stage):
                safe_remove_sibling_tree(stage, target=target, role="stage")
    return measured


# --------------------------------------------------------------------------
# Store measurement and validation
# --------------------------------------------------------------------------


def store_files(directory: Path) -> list[Path]:
    """Every file of a store, in repository-relative POSIX order; no symlinks."""
    files: list[Path] = []
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"A published store holds no symbolic link: {path}")
        if path.is_file():
            files.append(path)
    return sorted(files, key=lambda path: path.relative_to(directory).as_posix())


def store_digest(directory: Path) -> dict[str, Any]:
    """SHA-256 over every file of a store, its relative path and its size.

    A file larger than GitHub accepts is refused here, before a store this
    repository could not publish replaces anything.
    """
    digest = hashlib.sha256()
    file_count = 0
    total_bytes = 0
    for path in store_files(directory):
        relative = path.relative_to(directory).as_posix()
        size = path.stat().st_size
        if size > GITHUB_MAX_FILE_BYTES:
            raise ValueError(
                f"{relative} is {size:,} bytes; GitHub refuses a file larger than "
                f"{GITHUB_MAX_FILE_BYTES:,} bytes (100 MiB), so this store cannot be "
                "published from this repository."
            )
        encoded = relative.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "little"))
        digest.update(encoded)
        digest.update(size.to_bytes(8, "little"))
        with path.open("rb") as source:
            while chunk := source.read(READ_CHUNK_BYTES):
                digest.update(chunk)
        file_count += 1
        total_bytes += size
    return {"file_count": file_count, "total_bytes": total_bytes, "sha256": digest.hexdigest()}


ZARR_METADATA_NAMES = (".zgroup", ".zarray", ".zattrs")


def require_consolidated_metadata(directory: Path) -> None:
    """``.zmetadata`` must describe every metadata document of the store, exactly.

    A browser cannot list a folder: the web app learns every group and array
    of a store from ``.zmetadata`` alone, so a document it omits, or states
    differently from the file beside it, is data the viewer never sees.
    """
    consolidated = json.loads((directory / ".zmetadata").read_text(encoding="utf-8"))
    require_equal("consolidated metadata format", consolidated.get("zarr_consolidated_format"), 1)
    on_disk: dict[str, Any] = {}
    for path in store_files(directory):
        if path.name in ZARR_METADATA_NAMES:
            on_disk[path.relative_to(directory).as_posix()] = json.loads(
                path.read_text(encoding="utf-8")
            )
    if ".zgroup" not in on_disk:
        raise ValueError(f"{directory} is not a Zarr v2 store: it has no root .zgroup.")
    require_equal(
        "consolidated metadata documents",
        sorted(consolidated["metadata"]),
        sorted(on_disk),
    )
    for key, document in on_disk.items():
        stated = dict(consolidated["metadata"][key])
        if key.endswith(".zgroup"):
            # zarr-python 3 states each group's own (empty) nested consolidation
            # in the copy it consolidates; readers ignore it.
            stated.pop("consolidated_metadata", None)
        require_equal(f"consolidated {key}", stated, document)


def require_published_file_modes(directory: Path) -> None:
    for path in store_files(directory):
        require_equal(
            f"published file mode for {path.relative_to(directory).as_posix()}",
            stat.S_IMODE(path.stat(follow_symlinks=False).st_mode),
            0o644,
        )


def plain(value: Any) -> Any:
    """A value read back from ``uns`` as the JSON it was written from."""
    import numpy as np

    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, np.ndarray):
        return [plain(item) for item in value.tolist()]
    if isinstance(value, list):
        return [plain(item) for item in value]
    if isinstance(value, np.generic):
        return value.item()
    return value


def obs_frame_digests(frame: Any) -> dict[str, dict[str, str]]:
    """Category and code digests of categorical columns, value digests of the rest."""
    import pandas as pd

    digests: dict[str, dict[str, str]] = {}
    for column in frame.columns:
        values = frame[column]
        if isinstance(values.dtype, pd.CategoricalDtype):
            digests[column] = {
                "categories_json_sha256": hash_strings(values.cat.categories.tolist()),
                "codes_i32_sha256": hash_array(values.cat.codes, "<i4"),
            }
        else:
            digests[column] = {"f64_sha256": hash_array(values.to_numpy(), "<f8")}
    return digests


def validate_outlier_quantiles(
    stored: Any,
    *,
    obs: Any,
    defaults: dict[str, Any],
) -> dict[str, dict[str, str]]:
    """Check ``uns['cellucid']['outlierQuantiles']`` and return its field digests.

    ``prepare()`` stores it whenever it is given a latent space, measured with
    the ``latentKey`` and ``centroidMinPoints`` the store's defaults name: one
    float32 quantile per cell for every categorical obs field with at least
    one category of ``minPoints`` cells. A quantile is the share of the cell's
    category at its distance from the center or closer, so it is NaN exactly
    where a cell has no category or one under ``minPoints``, lies in (0, 1]
    everywhere else, and is 1 for the farthest cell of every scored category.
    The quantities themselves are pinned by their float32 digests, which the
    build records with the store.
    """
    import numpy as np
    import pandas as pd

    if "latentKey" not in defaults:
        require_equal("uns['cellucid']['outlierQuantiles']", stored, None)
        return {}
    if not isinstance(stored, dict):
        raise ValueError("uns['cellucid']['outlierQuantiles'] must be stored with the latent space.")
    require_equal("outlierQuantiles keys", sorted(stored), ["fields", "latentKey", "minPoints"])
    require_equal("outlierQuantiles latentKey", plain(stored["latentKey"]), defaults["latentKey"])
    min_points = defaults["centroidMinPoints"]
    require_equal("outlierQuantiles minPoints", plain(stored["minPoints"]), min_points)

    expected_fields: dict[str, Any] = {}
    for column in obs.columns:
        if not isinstance(obs[column].dtype, pd.CategoricalDtype):
            continue
        codes = obs[column].cat.codes.to_numpy().astype(np.int64)
        counts = np.bincount(codes[codes >= 0], minlength=len(obs[column].cat.categories))
        if (counts >= min_points).any():
            expected_fields[column] = (codes, counts)
    fields = stored["fields"]
    require_equal("outlierQuantiles fields", sorted(fields), sorted(expected_fields))

    digests: dict[str, dict[str, str]] = {}
    for column, (codes, counts) in expected_fields.items():
        values = fields[column]
        label = f"outlierQuantiles[{column!r}]"
        if not isinstance(values, np.ndarray):
            raise TypeError(f"{label} must be an array.")
        require_equal(f"{label} dtype", str(values.dtype), "float32")
        require_equal(f"{label} shape", list(values.shape), [len(codes)])
        scored = (codes >= 0) & (counts[np.maximum(codes, 0)] >= min_points)
        if not np.array_equal(np.isnan(values), ~scored):
            raise ValueError(f"{label} must be NaN exactly where a cell has no scored category.")
        kept = values[scored]
        if not ((kept > 0) & (kept <= 1)).all():
            raise ValueError(f"{label} must lie in (0, 1] for every scored cell.")
        farthest = np.full(len(counts), -np.inf, dtype=np.float32)
        np.maximum.at(farthest, codes[scored], kept)
        if not (farthest[counts >= min_points] == 1).all():
            raise ValueError(f"{label} must be 1 for the farthest cell of every scored category.")
        digests[column] = {"f32_sha256": hash_array(values, "<f4")}
    return digests


def modalities_of(data: Any) -> dict[str, Any]:
    """A MuData's modalities by name; an AnnData is its own one, unnamed."""
    return dict(data.mod) if hasattr(data, "mod") else {"": data}


def validate_priority_order(data: Any) -> None:
    """The cells as ``prepare()`` stores them: by ascending priority under seed 0.

    The Cellucid-ready AnnData specification's priority order: every row's
    original position a permutation whose first ``k`` rows are the cells a
    ``uniform`` subsample of ``k`` under the file's seed keeps; the record's
    ``nObs`` the cell count (what a reader verifies the record by); the prefix
    levels each ``floor(previous * 3 / 4)`` from the cell count; each gene's
    prefix counts its stored values below each level. The modalities of a
    MuData hold the cells in the one order.
    """
    import numpy as np
    from cellucid import subsample_cells

    n_obs = int(data.n_obs)
    priority = dict(data.uns["cellucid"].get("priority", {}))
    require_equal("uns['cellucid']['priority'] seed", int(priority.get("seed", -1)), 0)
    require_equal("uns['cellucid']['priority'] specVersion", int(priority.get("specVersion", -1)), 1)
    require_equal("uns['cellucid']['priority'] nObs", int(priority.get("nObs", -1)), n_obs)
    original = data.obs["cellucid_original_position"].to_numpy()
    require_equal("obs['cellucid_original_position'] dtype", str(original.dtype), "uint32")
    if not np.array_equal(np.sort(original), np.arange(n_obs)):
        raise ValueError("obs['cellucid_original_position'] must hold every position once.")
    for k in sorted({1, max(1, n_obs // 100), max(1, n_obs // 10), max(1, n_obs // 2)}):
        if k < n_obs and not np.array_equal(np.sort(original[:k]), subsample_cells(n_obs, n_cells=k, seed=0)):
            raise ValueError(f"The first {k} rows are not the cells a uniform subsample of {k} keeps.")
    levels: list[int] = []
    level = n_obs
    while (level := level * 3 // 4) >= 1:
        if not levels or levels[-1] != level:
            levels.append(level)
    require_equal("uns['cellucid']['priority'] levels", np.asarray(priority["levels"]).tolist(), levels[::-1])
    for name, adata in modalities_of(data).items():
        where = f"mod[{name!r}]." if name else ""
        if not np.array_equal(adata.obs["cellucid_original_position"].to_numpy(), original):
            raise ValueError(f"{where}obs['cellucid_original_position'] must name the cells in the store's one order.")
        counts = adata.varm["cellucid_prefix_counts"]
        matrix = adata.X
        for gene in range(matrix.shape[1]):
            rows = matrix.indices[matrix.indptr[gene] : matrix.indptr[gene + 1]]
            if not np.array_equal(counts[gene], np.searchsorted(rows, levels[::-1])):
                raise ValueError(
                    f"{where}varm['cellucid_prefix_counts'] of gene {gene} does not count its stored values."
                )


def read_store(directory: Path) -> tuple[Any, list[str]]:
    """A store as anndata (a MuData as mudata) reads it, and the warnings reading it gave."""
    encoding = json.loads((directory / ".zattrs").read_text(encoding="utf-8")).get("encoding-type")
    if encoding == "MuData":
        import mudata as reader

        # mudata 0.3 copies the modalities' columns to the root whenever it touches a MuData; later releases do not.
        if hasattr(reader, "set_options"):
            reader.set_options(pull_on_update=False)
    else:
        import anndata as reader
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        # A protein may bear its gene's name (CD86). Within a modality every name is one feature's.
        warnings.filterwarnings("ignore", message="var_names are not unique", category=UserWarning)
        data = reader.read_zarr(directory)
    return data, [f"{item.category.__name__}: {item.message}" for item in captured]


def stored_obs(directory: Path) -> Any:
    """A store's cell fields in the cells' original order, as they are stored.

    mudata narrows a MuData's fields as it reads them (whole numbers stored as
    float64 come back as int64), so the fields are read by themselves.
    """
    import numpy as np
    import zarr
    from anndata.io import read_elem

    obs = read_elem(zarr.open_group(directory, mode="r")["obs"])
    original = obs.pop("cellucid_original_position").to_numpy()
    return obs.iloc[np.argsort(original)]


def _require_obs(read: Any, written: Any) -> None:
    import numpy as np
    import pandas as pd

    require_equal("obs columns", list(read.columns), list(written.columns))
    for column in read.columns:
        require_equal(f"obs[{column!r}] dtype", str(read[column].dtype), str(written[column].dtype))
        if isinstance(read[column].dtype, pd.CategoricalDtype):
            stored, given = read[column].cat, written[column].cat
            require_equal(f"obs[{column!r}] categories", stored.categories.tolist(), given.categories.tolist())
            require_equal(f"obs[{column!r}] ordered", stored.ordered, given.ordered)
            if not np.array_equal(stored.codes.to_numpy(), given.codes.to_numpy()):
                raise ValueError(f"obs[{column!r}] codes differ from the ones written.")
        elif not np.array_equal(read[column].to_numpy(), written[column].to_numpy(), equal_nan=True):
            raise ValueError(f"obs[{column!r}] values differ from the ones written.")


def _validate_genes(adata: Any, expected: dict[str, Any], *, where: str = "") -> dict[str, Any]:
    """A modality's genes, ``X`` and layers against what was written, and their measurement."""
    from scipy import sparse

    require_equal(f"{where}var names", adata.var_names.tolist(), list(expected["var_names"]))
    require_equal(f"{where}var columns", list(adata.var.columns), list(expected["var_columns"]))
    for column, values in expected["var_columns"].items():
        require_equal(f"{where}var[{column!r}]", adata.var[column].tolist(), list(values))
    if not isinstance(adata.X, sparse.csc_matrix | sparse.csc_array):
        raise TypeError(f"{where}X must be stored gene-major (csc_matrix).")
    require_equal(f"{where}X dtype", str(adata.X.dtype), "float32")
    digest, nnz = hash_sparse(adata.X)
    require_equal(f"{where}X canonical digest", digest, hash_sparse(expected["X"])[0])
    layers = expected.get("layers", {})
    require_equal(f"{where}layers", sorted(adata.layers.keys()), sorted(layers))
    for name, values in layers.items():
        read = adata.layers[name]
        if not isinstance(read, sparse.csc_matrix | sparse.csc_array):
            raise TypeError(f"{where}layers[{name!r}] must be stored gene-major (csc_matrix).")
        require_equal(f"{where}layers[{name!r}] dtype", str(read.dtype), "float32")
        require_equal(f"{where}layers[{name!r}] canonical digest", hash_sparse(read)[0], hash_sparse(values)[0])
    for element in ("varm", "varp"):
        require_equal(f"{where}{element} keys", list(getattr(adata, element).keys()), [])
    return {
        "expression": {"shape": [int(adata.n_obs), int(adata.n_vars)], "nnz": nnz, "canonical_csr_sha256": digest},
        **({"layers": measured_layers(adata)} if layers else {}),
    }


def _require_graph(data: Any, connectivities: Any | None) -> None:
    from scipy import sparse

    require_equal("obsp keys", sorted(data.obsp.keys()), [] if connectivities is None else ["connectivities"])
    if connectivities is None:
        return
    graph = data.obsp["connectivities"]
    if not isinstance(graph, sparse.csr_matrix | sparse.csr_array):
        raise TypeError("obsp['connectivities'] must be stored as csr_matrix.")
    require_equal("connectivities canonical digest", hash_sparse(graph)[0], hash_sparse(connectivities)[0])


def _require_tissue(read: Any, written: dict[str, Any]) -> None:
    """``uns['spatial']``: every section's pictures, pixel for pixel, and their scale factors."""
    import numpy as np

    require_equal("uns['spatial'] sections", sorted(read), sorted(written))
    for section, tissue in written.items():
        require_equal(f"uns['spatial'][{section!r}] pictures", sorted(read[section]["images"]), sorted(tissue["images"]))
        for name, pixels in tissue["images"].items():
            stored = np.asarray(read[section]["images"][name])
            require_equal(f"picture {name!r} of {section!r} dtype", str(stored.dtype), "uint8")
            if not np.array_equal(stored, pixels):
                raise ValueError(f"The picture {name!r} of {section!r} differs from the one written.")
        require_equal(
            f"uns['spatial'][{section!r}] scale factors", plain(dict(read[section]["scalefactors"])), tissue["scalefactors"]
        )


def require_maps(defaults: dict[str, Any], widths: dict[str, int]) -> None:
    """Each launch default names an ``obsm`` array as wide as its dimension: the maps the catalog says a store has."""
    for dimension in map_dimensions(defaults):
        key = defaults[f"embedding{dimension}d"]
        if widths.get(key, 0) < dimension:
            raise ValueError(f"defaults.embedding{dimension}d names obsm[{key!r}], which is not {dimension} columns wide.")


def validate_store(
    stage: Path,
    *,
    contract: dict[str, Any],
    expected: dict[str, Any],
) -> dict[str, Any]:
    """Read one staged store back off disk and check it against what was written.

    ``expected`` holds what the builder handed ``prepare()``: the cell names,
    the obs frame, every obsm array, the neighbor graph and the tissue's
    pictures where there are any, and the genes (their names, the var columns
    and the expression matrix), a MuData's under ``modalities`` by name. Each
    is compared with the element anndata reads back, exactly;
    ``uns['cellucid']`` and ``uns['neighbors']`` (Scanpy's record of the
    graph) are compared with the contract they were written from, and its
    ``outlierQuantiles`` with the rule ``validate_outlier_quantiles`` checks.
    Returns the measurement the contract records: the published expression
    (each modality's), the outlier-quantile digests and the store's byte
    summary.
    """
    import numpy as np

    require_consolidated_metadata(stage)
    require_published_file_modes(stage)
    data, captured = read_store(stage)
    require_equal("warnings reading the store", captured, [])
    # The cells are stored in priority order: checked as stored, then
    # compared with what was written in the order it was written.
    validate_priority_order(data)
    from cellucid import restore_original_order

    data = restore_original_order(data)

    require_equal("obs names", data.obs_names.tolist(), list(expected["obs_names"]))
    _require_obs(stored_obs(stage), expected["obs"])
    written = expected.get("modalities")
    if written is None:
        genes = _validate_genes(data, expected)
        obsm = sorted(data.obsm.keys())
    else:
        require_equal("modalities", list(data.mod), list(written))
        genes = {"modalities": {}}
        for name, modality in data.mod.items():
            require_equal(f"mod[{name!r}] obs names", modality.obs_names.tolist(), list(expected["obs_names"]))
            genes["modalities"][name] = _validate_genes(modality, written[name], where=f"mod[{name!r}].")
        # mudata keeps, beside the shared arrays, which cells each modality measured.
        obsm = sorted(set(data.obsm.keys()) - set(written))

    require_equal("obsm keys", obsm, sorted(expected["obsm"]))
    for key, values in expected["obsm"].items():
        read = data.obsm[key]
        require_equal(f"obsm[{key!r}] dtype", str(read.dtype), "float32")
        if not np.array_equal(read, np.asarray(values, dtype=np.float32)):
            raise ValueError(f"obsm[{key!r}] differs from the array written.")
    _require_graph(data, expected.get("connectivities"))

    tissue = expected.get("spatial")
    records = {"neighbors": "uns_neighbors" in contract, "spatial": tissue is not None}
    require_equal(
        "uns keys", sorted(data.uns.keys()), sorted(["cellucid", "title", *(key for key, held in records.items() if held)])
    )
    if records["neighbors"]:
        require_equal("uns['neighbors']", plain(dict(data.uns["neighbors"])), contract["uns_neighbors"])
    if tissue is not None:
        _require_tissue(data.uns["spatial"], tissue)
    require_equal("uns['title']", plain(data.uns["title"]), contract["uns_cellucid"]["name"])
    cellucid = dict(data.uns["cellucid"])
    outlier_quantiles = cellucid.pop("outlierQuantiles", None)
    require_equal("uns['cellucid']", plain(cellucid), contract["uns_cellucid"])
    defaults = contract["uns_cellucid"]["defaults"]
    require_maps(defaults, {key: int(np.shape(values)[1]) for key, values in expected["obsm"].items()})
    outlier_digests = validate_outlier_quantiles(outlier_quantiles, obs=expected["obs"], defaults=defaults)

    measured = {**genes, "outlier_quantiles": outlier_digests, "store": store_digest(stage)}
    print(
        f"Verified {measured['store']['file_count']:,} store files "
        f"({measured['store']['total_bytes']:,} bytes; "
        f"SHA-256 {measured['store']['sha256']})."
    )
    return measured


def measured_layers(adata: Any) -> dict[str, dict[str, Any]]:
    """Each layer's stored values, counted and digested as the expression's are."""
    measured = {}
    for name in sorted(adata.layers.keys()):
        digest, nnz = hash_sparse(adata.layers[name])
        measured[name] = {"nnz": nnz, "canonical_csr_sha256": digest}
    return measured


def map_dimensions(defaults: dict[str, Any]) -> list[int]:
    """The dimensions a store has a map of: those its launch defaults name one for."""
    return [dimension for dimension in (1, 2, 3) if f"embedding{dimension}d" in defaults]


def embedding_defaults(defaults: dict[str, Any]) -> dict[str, str]:
    """A record's launch maps as ``prepare(embedding_defaults=...)`` takes them, ``{"2d": key}``."""
    return {f"{dimension}d": defaults[f"embedding{dimension}d"] for dimension in map_dimensions(defaults)}


def catalog_facts(record: dict[str, Any]) -> dict[str, Any]:
    """What the catalog says of a sample before it is read: its ``cells``, and the ``dimensions`` of its maps.

    Of a store, the cells its build measured and the launch defaults it
    checked against the store's arrays. A sample published as its source file
    is a count matrix: its record counts the cells, and it holds no map.
    """
    contract = record.get("anndata_contract")
    if contract is None:
        return {"cells": record["input_contract"]["n_cells"], "dimensions": []}
    recorded = contract["recorded"]
    genes = next(iter(recorded["modalities"].values())) if "modalities" in recorded else recorded
    return {
        "cells": genes["expression"]["shape"][0],
        "dimensions": map_dimensions(contract["uns_cellucid"]["defaults"]),
    }


def require_recorded(
    dataset_id: str,
    contract: dict[str, Any],
    measured: dict[str, Any],
    *,
    catalog_path: Path = CATALOG_PATH,
) -> None:
    """A rebuild must reproduce the recorded store byte for byte, under the version its catalog names."""
    recorded = contract.get("recorded")
    if recorded is None:
        raise ValueError(
            f"sources/{dataset_id}.json records no store yet; build it once with "
            "--record, review the result, and rebuild without it to prove it reproduces."
        )
    require_equal(f"{dataset_id} store measurement", measured, recorded)
    entry = _catalog_entry(_read_catalog(catalog_path), dataset_id, catalog_path)
    stated = {"version": measured["store"]["sha256"], **catalog_facts({"anndata_contract": contract})}
    for key, value in stated.items():
        require_equal(f"{dataset_id} {key} in {catalog_path.name}", entry.get(key), value)


def _read_catalog(catalog_path: Path) -> dict[str, Any]:
    return json.loads(catalog_path.read_text(encoding="utf-8"))


def _catalog_entry(catalog: dict[str, Any], dataset_id: str, catalog_path: Path) -> dict[str, Any]:
    for entry in catalog["datasets"]:
        if entry["id"] == dataset_id:
            return entry
    raise ValueError(f"{catalog_path.name} lists no dataset {dataset_id!r}.")


#: How long a writer of the catalog waits for another to finish; each holds it
#: for one read and one write of a few kilobytes.
CATALOG_LOCK_WAIT_SECONDS = 60


@contextmanager
def catalog_lock(catalog_path: Path) -> Iterator[None]:
    """Hold the catalog for one read and one write.

    Builds of several stores run at once, and each writes its store's version
    into the one catalog: a write between another's read and its write would
    drop that one's version. The lock is a file created exclusively beside the
    catalog (``.datasets.json.lock``), which holds on network file systems too.
    """
    lock_path = catalog_path.parent / f".{catalog_path.name}.lock"
    deadline = time.monotonic() + CATALOG_LOCK_WAIT_SECONDS
    while True:
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"{lock_path} has been held for {CATALOG_LOCK_WAIT_SECONDS} s. A writer that died left it: "
                    "remove it once no build or preset publication is running."
                ) from None
            time.sleep(0.2)
    os.close(descriptor)
    try:
        yield
    finally:
        lock_path.unlink()


def write_catalog_facts(dataset_id: str, record: dict[str, Any], *, catalog_path: Path = CATALOG_PATH) -> None:
    """State in the catalog what ``record`` measured of a sample, after its ``path``.

    A store's ``version``, which names its content, and every sample's
    ``cells`` and ``dimensions`` (:func:`catalog_facts`). Written as the
    catalog's other writer (``publish_session_preset.mjs``) writes it,
    two-space JSON and one trailing newline, so either may write after the
    other.
    """
    stated = catalog_facts(record)
    if "anndata_contract" in record:
        version = record["anndata_contract"]["recorded"]["store"]["sha256"]
        if LOWER_HEX_SHA256_RE.fullmatch(version) is None:
            raise ValueError(f"A store's version is its digest, 64 lowercase hexadecimal characters, not {version!r}.")
        stated = {"version": version, **stated}
    with catalog_lock(catalog_path):
        catalog = _read_catalog(catalog_path)
        entry = _catalog_entry(catalog, dataset_id, catalog_path)
        if ("version" in stated) != entry["path"].endswith("/"):
            raise ValueError(
                f"{catalog_path.name} lists {dataset_id!r} at {entry['path']!r}: a store is a folder and names its "
                "version, and a file's version is its host's."
            )
        ordered: dict[str, Any] = {}
        for key, value in entry.items():
            if key in ("version", *stated):
                continue
            ordered[key] = value
            if key == "path":
                ordered.update(stated)
        entry.clear()
        entry.update(ordered)
        catalog_path.write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


#: The sections of ``sources/<id>.json`` a recording writes besides the store's
#: measurement (``anndata_contract.recorded``): what the build derives, and the
#: warnings its derivation emits once per value it derives (one for each
#: velocity gene). Every other section describes the source and the store's
#: contract, which a build reads and never changes.
RECORDED_SECTIONS = ("analysis_contract", "warning_contract")


def _fixed_sections(record: dict[str, Any]) -> dict[str, Any]:
    fixed = {key: value for key, value in record.items() if key not in RECORDED_SECTIONS}
    fixed["anndata_contract"] = {
        key: value for key, value in record["anndata_contract"].items() if key != "recorded"
    }
    return fixed


def record_measurement(
    dataset_id: str,
    provenance: dict[str, Any],
    measured: dict[str, Any],
    *,
    catalog_path: Path = CATALOG_PATH,
    sources_root: Path = SOURCES_ROOT,
) -> None:
    """Write what a published store's build derived and measured into ``sources/<id>.json``, and its facts into the catalog.

    ``provenance`` is the record the build read, holding the values
    :class:`Derivation` recorded in place; the store's measurement goes to
    ``anndata_contract.recorded``. A record whose other sections differ from
    the file is refused before anything is written: a build reads them and
    never changes them.
    """
    path = sources_root / f"{dataset_id}.json"
    label = f"sources/{dataset_id}.json"
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    written = json.loads(json.dumps(provenance))
    written["anndata_contract"]["recorded"] = measured
    before, after = _fixed_sections(on_disk), _fixed_sections(written)
    changed = sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))
    if changed:
        raise ValueError(f"A recording writes only what the build derives and measures; it changed {label} {changed}.")
    _validate_record_values(written, label=label)
    path.write_text(json.dumps(written, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    write_catalog_facts(dataset_id, written, catalog_path=catalog_path)
    print(
        f"Recorded what the build derived and the store measurement in {label}, and its version, "
        f"cells and maps in anndata/{catalog_path.name}."
    )


def place_store(
    source: Path,
    target: Path,
    *,
    recorded: dict[str, Any],
    version: str | None,
) -> dict[str, Any]:
    """Publish a store built elsewhere as ``target``, when it is the store its record names.

    A build may write its store anywhere (``--output``). On a shared file
    system, which is slow for many small files, it writes and reads the store
    faster on a node's own disk. The finished store is copied into the stage
    beside ``target`` and published by :func:`stage_validate_publish` only
    when the copy's digest is the recorded store's (``recorded``, from
    ``anndata_contract.recorded.store``) and the catalog names the store by it
    (``version``): no other store is ever placed.
    """
    if source.is_symlink() or not source.is_dir():
        raise ValueError(f"The store to place must be one real directory: {source}")
    require_equal("the catalog's version of the store", version, recorded["sha256"])

    def copy(stage: Path) -> None:
        shutil.copytree(source, stage, symlinks=True)

    def validate(stage: Path) -> dict[str, Any]:
        measured = store_digest(stage)
        require_equal("the store to place", measured, recorded)
        require_published_file_modes(stage)
        return measured

    return stage_validate_publish(target, force=True, writer=copy, validator=validate)


def place_recorded_store(dataset_id: str, source: Path) -> dict[str, Any]:
    """``place_store`` for one dataset of this repository, from its record and its catalog entry."""
    recorded = load_provenance(dataset_id)["anndata_contract"].get("recorded")
    if recorded is None:
        raise ValueError(f"sources/{dataset_id}.json records no store yet, so there is none to place.")
    version = _catalog_entry(_read_catalog(CATALOG_PATH), dataset_id, CATALOG_PATH).get("version")
    return place_store(source, store_path(dataset_id), recorded=recorded["store"], version=version)


# --------------------------------------------------------------------------
# Repinning the host and the producer
# --------------------------------------------------------------------------


def repin_host() -> dict[str, Any]:
    """Pin the host this runs on as the one every store is built on.

    Writes what :func:`preflight_runtime` checks of the host and its runtime:
    the interpreter, :func:`measure_host`, the zlib runtime, :func:`measure_blas`
    and the lock's digest, after checking that the installed distributions are
    exactly the lock's. Moving the build to another host is a decision: every
    store is then rebuilt there with ``--record``, and the records show what
    the move changed.
    """
    environment = json.loads(ENVIRONMENT_PATH.read_text(encoding="utf-8"))
    lock_path = REPOSITORY_ROOT / environment["requirements_lock"]
    require_installed_lock(lock_path)
    environment["requirements_lock_sha256"] = hash_and_size(lock_path)[0]
    environment["implementation"] = platform.python_implementation()
    environment["python_version"] = platform.python_version()
    environment.update(measure_host())
    environment["zlib_runtime_version"] = zlib.ZLIB_RUNTIME_VERSION
    environment["blas"] = measure_blas()
    _validate_record_values(environment, label="sources/build-environment.json")
    ENVIRONMENT_PATH.write_text(
        json.dumps(environment, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return environment


def repin_producer() -> dict[str, Any]:
    """Pin the producer modules ``prepare()`` executes, as they are now.

    Run after a deliberate change to the cellucid-python producer, then
    rebuild every store without ``--record``: a store that comes out byte for
    byte the same proves the change did not reach the bytes; one that does not
    must be rebuilt with ``--record`` and reviewed. The executed set is the one
    ``require_writer_within_manifest`` measures on every build.
    """
    from cellucid import prepare  # noqa: F401

    repository = producer_repository()
    paths = executed_producer_modules(repository)
    source_files = [
        {"path": relative, "sha256": hash_and_size(repository / relative)[0]}
        for relative in paths
    ]
    environment = json.loads(ENVIRONMENT_PATH.read_text(encoding="utf-8"))
    producer = environment["cellucid_producer"]
    producer["version"] = importlib.metadata.version("cellucid")
    producer["source_files"] = source_files
    producer["source_tree_manifest_sha256"] = producer_manifest_sha256(repository, source_files)
    ENVIRONMENT_PATH.write_text(
        json.dumps(environment, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return producer


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Maintain the pinned build environment, and place a store built elsewhere."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("repin-producer", help="pin the Cellucid modules prepare() executes, as they are now")
    commands.add_parser("repin-host", help="pin this host as the one every store is built on")
    facts = commands.add_parser(
        "catalog", help="state in anndata/datasets.json what a sample's record measured: its version, cells and maps"
    )
    facts.add_argument("--dataset", required=True, action="append")
    place = commands.add_parser(
        "place",
        help="publish a store a build wrote elsewhere (--output) as anndata/<id>.zarr, if it is the recorded one",
    )
    place.add_argument("--dataset", required=True)
    place.add_argument("--from", dest="source", type=Path, required=True)
    args = parser.parse_args()

    if args.command == "repin-producer":
        pinned = repin_producer()
        print(
            f"Pinned Cellucid {pinned['version']}: {len(pinned['source_files'])} modules, "
            f"manifest {pinned['source_tree_manifest_sha256']}."
        )
    elif args.command == "repin-host":
        configure_process(load_environment())
        environment = repin_host()
        print(
            f"Pinned the host: {environment['platform_system']} {environment['platform_machine']}, "
            f"{environment['libc']}, {environment['cpu_model']}, image {environment['image']}, "
            f"{len(environment['conda_packages'])} conda packages, zlib {environment['zlib_runtime_version']}, "
            + ", ".join(f"{pool['prefix']} {pool['version']} {pool['architecture']}" for pool in environment["blas"])
            + "."
        )
    elif args.command == "catalog":
        for dataset_id in args.dataset:
            write_catalog_facts(dataset_id, load_provenance(dataset_id))
            print(f"Stated {dataset_id} in anndata/{CATALOG_PATH.name}.")
    else:
        measured = place_recorded_store(args.dataset, Path(os.path.abspath(args.source)))
        print(
            f"Placed anndata/{args.dataset}{STORE_SUFFIX}: {measured['file_count']:,} files, "
            f"{measured['total_bytes']:,} bytes, SHA-256 {measured['sha256']}."
        )


if __name__ == "__main__":
    main()
