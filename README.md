# Cellucid demo datasets

The samples of [Cellucid](https://github.com/theislab/cellucid), which explores
and analyzes single-cell data in the browser. Open
[app.cellucid.com](https://app.cellucid.com), choose one and work with it: no
file, no installation, no account.

## What you can do with each

- **Kang** — compare conditions: blood of eight lupus patients with and without
  interferon, patient by patient
- **Suo** — explore half a million cells of the developing human immune system
- **Pancreas** — follow RNA velocity through pancreatic endocrinogenesis
- **Maynard** — read genes on tissue: a section of human prefrontal cortex, its
  picture and its layers
- **Papalexi** — read a CRISPR screen: which knocked-out genes change PD-L1, in
  RNA and protein
- **Wu** — follow T cell clones between tumor, normal tissue and blood
- **PBMC10k** — start from raw counts: filter, embed, cluster and name cells
- **PBMC10k-UMAP** — the same cells with a map and clusters: find marker genes
- **PBMC5k-protein** — raw counts with 32 surface proteins (CITE-seq)
- **Garcia, He, and Kanemaru** — developmental atlases of the gonad, the lung
  and the heart

Every sample but the two raw files opens on a flat map; Suo, Pancreas and Garcia
have a 3D map too.

## What is published

- `anndata/<id>.zarr/` — ten Cellucid-ready stores, which anndata, mudata and
  scanpy read: counts, cell metadata, maps, and in `uns['cellucid']` the name,
  source and citation; cells in priority order
  (`cellucid.restore_original_order()` restores the source’s);
- `anndata/*.h5` — two files as 10x Genomics serves them;
- `anndata/<id>.cellucid-session` — the view each sample opens with;
- `anndata/datasets.json` — the catalog the app reads.

| sample | genes in the source | published |
| --- | --- | --- |
| Suo | 31,867 | the 1,800 most variable |
| Pancreas | 27,998 | the 3,753 its source marks highly variable |
| Papalexi | 18,649 | the 4,000 most variable, and the screen’s |
| Kang, Maynard, Wu | 30,727 to 35,635 | those with a count |
| Garcia, He, Kanemaru | 8,192 | all |
| the PBMC samples | 33,538 | all |

The files of Garcia, He and Kanemaru were cut to 8,192 genes before they reached
us, so well-known ones are missing: SFTPC in He, TTN in Kanemaru.

`sources/<id>.json` records where each sample comes from, what was taken and
changed, and the digest of every file; a pinned script rebuilds each store byte
for byte or stops. The files behind Suo, Garcia, He and Kanemaru may not be
redistributed; every other source is downloaded.

## Publish your own datasets

Start with
[`cellucid-demo-custom-datasets`](https://github.com/theislab/cellucid-demo-custom-datasets)
for small, complete examples. For private data, large atlases or a server, use
the [data-loading guide](https://docs.cellucid.com/en/latest/user_guide/web_app/b_data_loading/index.html).

## Licensing and data terms

`LICENSE` covers this repository’s own material — the build scripts, the
tests, the catalog, and the starting views — under BSD 3-Clause.

The datasets under `anndata/` are not covered by it. They are redistributed from
published studies and stay under those studies’ terms; each names its source and
citation. Read those terms before reusing one, and cite the study, not this
repository. The PBMC counts (© 10x Genomics) and Papalexi (from scPerturb) are
licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), and
Maynard’s repository under the Artistic License 2.0.

## Cellucid ecosystem

- [Web application](https://github.com/theislab/cellucid)
- [Documentation](https://docs.cellucid.com/en/latest/)
- [Python package](https://github.com/theislab/cellucid-python)
- [R package](https://github.com/theislab/cellucid-r)
- [Gene sets, networks, cell type models and gene names](https://github.com/theislab/cellucid-library)
- [Community annotation repository](https://github.com/theislab/cellucid-annotation)

## Citation

<!-- BEGIN cellucid-citation (generated from CITATION.cff in theislab/cellucid; do not edit) source-sha256=4b12f9517a20c0e915bcfc2de6ea086f219d50316be1689c96bc0b8fffecf3ca body-sha256=e721926c2b021b04737611b6e36022204b765785262b709625d933ffaeb8d42c -->
If you use Cellucid, please cite it with the version you used:

Inecik, K. *Cellucid*, version x.y.z. https://www.cellucid.com

**Cite** at the foot of the web app and `citation("cellucid")` in R give it with your version. BibTeX and other formats: [Citing Cellucid](https://docs.cellucid.com/en/latest/citing.html).
<!-- END cellucid-citation -->
