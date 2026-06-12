# Fertility Variant Reporting — Workflow Rules

These are the reporting rules encoded in [`fertility_pipeline_v2.py`](fertility_pipeline_v2.py).
The pipeline reproduces the manual female-fertility filtering workflow and extends the
paper data-mining to web sources. Rules apply symmetrically to the male panel when
`--gender Male`.

---

## 1. Inputs

| File | Role |
|------|------|
| **Polymorphism Excel** (`--variant-excel`) | Patient WES variant calls (Chr:Pos, Ref/Alt, VAF, AD, Zygosity, Gene, HGVS c./p., rsID, lab-filled Genotype column). |
| **Female panel** (`--female-panel`) | 14 gene-specific interpretation sheets. Each sheet documents reportable genotype(s) via one or more **case-example rows**, plus interpretation, correlations, recommendations, and references. |
| **Male panel** (`--male-panel`) | Used only when `--gender Male`. |

---

## 2. Genotype determination (never trust the Genotype column)

The patient's true genotype (GT) is derived from the **raw call**, not the lab-filled
Genotype column (which is error-prone — known false homozygous calls and one fully
reversed call in the reference data):

- `VAF ≈ 0` and/or `AD = ref,0` → **HOM WT**
- `VAF ≈ 0.3–0.85` → **HET**
- `VAF ≥ 0.85` / `AD = 0,alt` → **HOM ALT**
- Zygosity field used as cross-check; AD confirms which alleles are present.

> Worked example — FSHR rs6166: Genotype column says `GG – HOM WILD`, but VAF=1.0,
> AD=0,108 → true GT is **HOM ALT**. The label is overridden. (`resolve_gt` / `infer_gt_from_raw`)

A panel position **absent** from the variant Excel is treated as assumed HOM WT
(`dp=0`) and is **not eligible** for a HOM-WILD criterion match — an unobserved
position is not a confirmed wild-type call (excludes e.g. LHCGR rs13405728 "not present").

---

## 3. Criteria genotypes per sheet (multi-case aware)

The reportable genotype is **not** a single value — each sheet's "Allele status"
column is filled **per documented case**, so a sheet may list several reportable
genotypes across its rows. The pipeline collects the **full set** from all case rows.

Examples (`load_panel_full` → `criteria_gts`):

| Gene | rsID | Reportable set | Source |
|------|------|----------------|--------|
| MTRR | rs1801394 | `{HET, HOM ALT}` | rows `GG – HOM POLY` **and** `AG – HET` |
| MTHFR | rs1801133 | `{HET, HOM ALT}` | rows `GA – HET` **and** `AA – HOM POLY` |
| FSHR | rs6166 | `{HOM WT}` | `CC – HOM WILD` |
| AMH/MDM2/IL10/MTR/PROZ/IL21/LHCGR(rs2293275)/KISS1 | — | `{HOM ALT}` | `HOM POLY` |
| ESR1 / LHCGR(rs13405728) | — | `{HOM WT}` | `HOM WILD` |
| SOD2 | rs4880 | `{HET}` | `AG – HET` |

---

## 4. Reporting tiers

A variant is filtered in two passes (panel rsID must exist in the sheet first):

### PRIMARY
Both true:
1. Patient rsID is in the panel sheet.
2. Patient true GT **∈** the sheet's reportable genotype set (exact match).

→ `criteria_match` returns True. Priority = **HIGH**.

### SECONDARY
All true:
1. Patient rsID is in the panel sheet.
2. Patient true GT does **not** match the criterion, **and patient is HET**
   (a single-allele carrier). Non-HET mismatches are excluded.
3. Explicit **exact-variant** paper evidence exists, from **either**:
   - a citation in the sheet for that variant (`variant_cited_in_refs`), **or**
   - a web/PubMed paper that specifically names the variant and passes the
     fertility gate (`lookup_variant_paper_fertility` → `is_proper_variant_link`),
     shown with a 🌐 **WEB SOURCE** badge.

→ Priority = **MODERATE**. Scored strictly below any PRIMARY call.

### WES (non-panel, supporting)
rsID **not** in any panel sheet, but a proper fertility paper specifically names the
variant (≥2 fertility keywords + gene/rsID mentioned). Priority = **LOW**, grouped
below the panel tiers.

### EXCLUDED
- rsID not in the sheet and no proper paper.
- Panel rsID, criterion missed, and **not** a HET carrier (e.g. FSHR HOM ALT vs HOM-WILD).
- Panel rsID, HET, but no exact-variant evidence anywhere.

---

## 5. Paper data-mining (sheet + web)

Evidence is mined from the sheet's reference columns **and** from web sources (PubMed):

- Citations are resolved to direct PubMed article URLs (cached in `.paper_link_cache.json`).
- Abstracts are fetched and summarised by `smart_summary`, which scores sentences:
  **exact-variant mention (rsID / c. / p.) ×4 > gene-level mention ×2 > finding-verb ×1**.
- Each summary is tagged **✓ VARIANT-SPECIFIC** (the exact variant is named in the
  selected sentences) or **GENE-LEVEL** (only the gene is named).
- A non-panel/secondary web paper must pass `is_proper_variant_link`: ≥2 fertility
  keywords in title+abstract **and** the gene/rsID is mentioned — this rejects generic
  disease papers that only incidentally say "infertility".

---

## 6. Output — clinical report (HTML + native PDF, no emojis)

The pipeline writes **both** `Fertility_Report_<sample>.html` and
`Fertility_Report_<sample>.pdf` to `--out-dir`.

- **HTML** — clean on-screen clinical document, **no header/footer** (those belong to the PDF).
- **PDF** — a **dedicated native PDF** built directly with ReportLab in
  [`fertility_pdf.py`](fertility_pdf.py) (`build_pdf_report`), **not** converted from the
  HTML (conversion lost layout fidelity). A4, with the `header.jpg` / `footer.png` images
  drawn on **every page** via an onPage callback and page numbers. Reported variants are
  rendered as tier-coloured **cards**; panel genotyping and the all-variants appendix are
  compact tables — all with in-house counts. ~9 pages vs ~35 for the old HTML→PDF route.

The HTML report is a print-friendly **clinical document**
(letterhead, specimen table, numbered sections, signature block — no dashboard, charts,
sidebar, or emojis):

- **Result Summary** — a precise, tier-aware summary that leads with the **primary
  reportable finding** ("Reportable finding: …"). Secondary (HET carrier) and supporting
  (non-panel) variants are stated as additional context, **not** as the reported result.
  Consolidated, panel-sourced recommendations follow.
- **Reported Variants** — one table grouped PRIMARY → SECONDARY → WES, with Tier badge,
  genotype, phenotype, interpretation, clinical correlation, recommendation, and an
  Evidence column (paper links + variant-specific summaries; web-mined papers marked
  **WEB SOURCE**).
- **Complete Panel Genotyping** — every panel rsID: call (GT/DP/VAF/AD), the raw
  (untrusted) Genotype column for transparency, **in-house cohort count**, the reportable
  criterion, and the per-variant **result** (PRIMARY / SECONDARY / Not reportable /
  Excluded — with reason).
- **Appendix** — all detected variants, each with its in-house cohort count.
- Page **header/footer** images (`header.jpg`, `footer.png`) are embedded (base64) and
  repeat on every printed page via a wrapper-table **thead/tfoot** (`table-header-group` /
  `table-footer-group`). Content flows in the tbody between them, so nothing is clipped or
  hidden at page breaks (the earlier fixed-overlay approach hid rows — this replaces it).
- The legacy **ClinVar classification column has been removed**, replaced by the in-house count.
- Console prints the tier tally: `PRIMARY=… SECONDARY=… WES=…`.

### In-house cohort count
Each variant shows how many samples in the institutional cohort carry it:
`<carriers> carriers · het <n> · hom <n> · AF <x.x%>`. A site absent from the in-house
DB shows `—`. Counts are read from a **prebuilt SQLite DB** (`fertility_inhouse.db`),
*not* by scanning the 5 GB / 188 M-row source on every run.

---

## 7. Reference result — index case (35F)

| Tier | Genes |
|------|-------|
| PRIMARY (1) | MTRR rs1801394 (HET) |
| SECONDARY (5) | AMH rs10407022, MDM2 rs2279744, IL10 rs1800872, ESR1 rs2234693, MTR rs1805087 (all HET) |
| Excluded | FSHR rs6166 (HOM ALT via VAF=1.0/AD=0,108 — lab label "GG-HOM WILD" overridden); LHCGR rs13405728 (not observed) |

> Sign-out decision for this case: MDM2 (rs2279744) and MTR (rs1805087) were **promoted
> from Secondary to Primary** given reliable exact-variant evidence — so the reported
> result is **MTRR + MDM2 + MTR** (3 primary, 3 secondary). This promotion is encoded
> persistently via `REPORT_PROMOTIONS` in the pipeline (keyed by sample), so it survives
> re-runs and PDF regeneration — no manual report editing.

### Per-report sign-out overrides
Tier assignments can be changed at sign-out. In the **web app**, the report page has a
sign-out editor to re-tier each variant (Primary / Secondary / Supporting / Exclude) and
regenerate the HTML + PDF. For the CLI, `REPORT_PROMOTIONS` (top of
`fertility_pipeline_v2.py`) maps a sample-id substring to a set of rsIDs to force from
SECONDARY to PRIMARY. Example:
```python
REPORT_PROMOTIONS = { 'SAMPLEID': {'rs2279744', 'rs1805087'} }
```

---

## 7b. Web service

A FastAPI web app wraps the pipeline ([`webapp/`](webapp/), see
[`webapp/README.md`](webapp/README.md)): upload a polymorphism Excel + patient
details, a background worker runs `generate_report()`, and the browser polls
until the **HTML + PDF** are ready to view/download. The pipeline is imported as
a library — `main()` (CLI) and the web app both call `generate_report(args)`.

```bash
cd /data/Sethu/Fertility && ./webapp/run.sh      # http://<host>:8080
```

---

## 8. Running the pipeline (CLI)

```bash
cd /data/Sethu/Fertility

python3 fertility_pipeline_v2.py \
  --sample        "<ACCESSION> / <Patient Name>" \
  --variant-excel "/path/to/Polymorphism_<sample>.xlsx" \
  --gender        Female \
  --referrer      "Dr. <Name>, <Clinic>" \
  --phenotype     "<clinical history / indication>" \
  --female-panel  "/data/Sethu/Fertility/Gene,_rsID_wise_Interpretation_for_female_fertility_from_genetech.xlsx" \
  --male-panel    "/data/Sethu/Fertility/Gene,_rsID_wise_Interpretation_for_male_fertility_from_genetech.xlsx" \
  --out-dir       "/path/to/output"
```

Notes:
- For a male patient use `--gender Male` (reporting then runs against the male panel).
- Optional BAM fallback for panel positions absent from the variant Excel:
  add `--bam /path/to/sample.bam --ref /path/to/Homo_sapiens_assembly38.fasta`.
- Paper lookups are cached in `.paper_link_cache.json`; first run for a new variant
  calls PubMed, later runs are offline-fast.
- Output: `<out-dir>/Fertility_Report_<sample>.html`.

**Generate a report** (provide your own input Excel):

```bash
cd /data/Sethu/Fertility && python3 fertility_pipeline_v2.py
```

---

## 9. In-house frequency database

Source cohort: `/data/Sethu/Inhouse-Web/data/inhouse.parquet` (~5 GB, 188 M rows;
each genomic site stored as **multiple batch rows that must be summed**).

`build_fertility_db.py` extracts only the fertility-assay gene regions (gene spans from
the annotated target BED + every fixed panel position), **sums the per-site batch rows**
(het, hom, carriers, alleles, alt-allele count), and writes a compact, indexed SQLite DB:

```bash
cd /data/Sethu/Fertility && python3 build_fertility_db.py
# -> fertility_inhouse.db  (~21 MB, ~344k sites, builds in ~15 s)
```

The pipeline loads this DB and annotates each variant by exact `(chrom, pos, ref, alt)`.
Cohort allele frequency is `sum(2*hom + het) / sum(alleles)`.

**Rebuild when:** the in-house cohort is updated, or the gene panel changes.
The gene universe is auto-collected from the panel Excels + all `Polymor*.xlsx`
patient files, so new fertility genes are picked up automatically on rebuild.
</content>
</invoke>
