# Cellucid demo datasets

This repository is the public demo-dataset extension of
[Cellucid](https://github.com/theislab/cellucid). It supplies the sample
datasets shown in Cellucid’s built-in sample picker; the viewer, the data
preparation packages and the user documentation live in the ecosystem
repositories below.

## Explore the examples

Open [cellucid.com](https://www.cellucid.com) and choose a sample:

- **Suo** — the default tour of the developing human immune system
- **Pancreas** — pancreatic endocrinogenesis with 1D, 2D, and 3D UMAPs, a PCA
  latent space, gene expression, connectivities, and RNA velocity on every UMAP
- **Garcia, He, and Kanemaru** — developmental atlases of the gonad, the fetal
  lung, and the fetal heart
- **PBMC10k** — 10x Genomics’ 10k PBMCs from a healthy donor, the raw Cell
  Ranger counts with no embedding: it opens to an empty view to compute from

The four human atlases each offer a 1D, 2D, and 3D UMAP of one shared
neighbor graph and the first two components of the unintegrated PCA; Garcia,
He, and Kanemaru also carry the 2D UMAP of their source files.

These are demonstrations, not templates for your data.

## What is published

- `anndata/<id>.zarr/` — five Cellucid-ready AnnData Zarr stores (anndata
  and scanpy read them): counts, cell metadata, embeddings, the neighbor graph
  with its scanpy record, and in `uns['cellucid']` the name, source, citation,
  launch defaults and the outlier filter’s quantiles; cells in priority order
  (`cellucid.restore_original_order()` restores the source’s);
- `anndata/pbmc10k_v3_filtered_feature_bc_matrix.h5` — the Cell Ranger file,
  byte for byte as 10x Genomics serves it;
- `anndata/<id>.cellucid-session` — the view each sample opens with;
- `anndata/datasets.json` — the catalog the app reads from
  `https://theislab.github.io/cellucid-datasets/anndata/`, with each store’s
  digest as its `version`.

Every file stays below GitHub’s 100 MB limit, without Git LFS; `.nojekyll`
keeps GitHub Pages from hiding the stores’ `.zarray` and `.zattrs` files.

## Gene names, and the genes the stores leave out

Every store publishes fewer genes than its source file holds:

| sample | genes in the source | published | left out |
| --- | --- | --- | --- |
| Suo | 8,192 | 5,103 | 3,089 |
| Garcia | 8,192 | 5,754 | 2,438 |
| He | 8,192 | 5,152 | 3,040 |
| Kanemaru | 8,192 | 3,691 | 4,501 |
| Pancreas | 27,998 | 3,753 | 24,245 |

The four human sources are integrated files cut to 8,192 features upstream,
naming genes by Ensembl accession. Their builds translate the accessions
against a fixed symbol table, with no network lookup: the symbol names the
gene (the `var` index), the accession is kept in `var['ensembl_gene_id']`,
and **a gene whose accession has no symbol is not published**. Pancreas, mouse
with MGI symbols, publishes the genes its source marks
`highly_variable_genes == "True"` that are nonconstant. PBMC10k keeps all
33,538 genes.

## How reproducible each sample is

The stores are rebuilt by pinned scripts that verify their source file by
size and SHA-256, their environment, the writer’s own code, and a digest of
every file they write, so a rebuild that differed would stop rather than
publish. Pancreas downloads its commit-pinned public source. The four human
atlases are built from integrated files this repository may not
redistribute; `sources/<id>.json` records exactly which bytes rebuild them.
PBMC10k is not built: `sources/pbmc10k.json` pins its download by size and
SHA-256.

## Publish your own datasets

Start with
[cellucid-demo-custom-datasets](https://github.com/theislab/cellucid-demo-custom-datasets)
for small, complete examples and a guide to hosting your own. For private
data, large atlases or a server, use the
[data-loading guide](https://docs.cellucid.com/en/latest/user_guide/web_app/b_data_loading/index.html).

## Licensing and data terms

`LICENSE` covers this repository’s own material — the build scripts, the
tests, the catalog, and the starting views — under BSD 3-Clause.

The datasets under `anndata/` are not covered by it. The stores are
redistributed from published studies and stay under those studies’ terms;
each names its upstream in `uns['cellucid']` (`source`, `citation`). Read
those terms before reusing one, and cite the study, not this repository.
The PBMC10k file is © 10x Genomics, licensed under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) and published
unmodified; cite it as its catalog entry says.

## Cellucid ecosystem

- [Web application](https://github.com/theislab/cellucid)
- [Documentation](https://docs.cellucid.com/en/latest/)
- [Python package](https://github.com/theislab/cellucid-python)
- [R package](https://github.com/theislab/cellucid-r)
- [Community annotation repository](https://github.com/theislab/cellucid-annotation)
- [Custom dataset repository examples](https://github.com/theislab/cellucid-demo-custom-datasets)

## Citation

<!-- BEGIN cellucid-citation (generated from CITATION.cff in theislab/cellucid; do not edit) source-sha256=763df407bd03460165ac0110d8abcf61a45268dd79420297ae5ad9263dc0ab13 body-sha256=5186fc40b9eddfb904fab52bee5362bf27a8d6c3713f9b67b1defa1c68c54d3f -->
> **Placeholder citation.** The Cellucid preprint is in preparation for bioRxiv and has no DOI yet; the reference below is a placeholder and will be replaced when the preprint is published.

If you use Cellucid, please cite:

Inecik, K. PLACEHOLDER: Cellucid preprint, title to be announced (forthcoming on bioRxiv). *bioRxiv* (in preparation).

BibTeX and other formats: [Citing Cellucid](https://docs.cellucid.com/en/latest/citing.html).
<!-- END cellucid-citation -->
