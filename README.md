# Polymorphism — Fertility Genetics Reporting

Pipeline + web application that turns a patient **polymorphism Excel** into a clinical
**HTML report** and a print-ready **native PDF**, applying a two-tier (Primary / Secondary)
reporting model with in-house cohort variant counts.

> ⚠️ **No patient data in this repository.** Patient Excels, sequencing data, the panel
> interpretation spreadsheets (which contain prior-case identifiers), the in-house
> frequency database, and generated reports are all excluded via `.gitignore`. Provide
> them at deploy time. Never commit PHI.

## Components

| Path | Purpose |
|------|---------|
| `fertility_pipeline_v2.py` | Core pipeline. `generate_report(args)` is the library entry point; `main()` is the CLI. |
| `fertility_pdf.py` | Native ReportLab PDF builder (per-page header/footer, variant cards, tables). |
| `build_fertility_db.py` | One-time builder for the in-house frequency SQLite DB from the cohort parquet. |
| `webapp/` | FastAPI web app (upload → background job → HTML+PDF, with a sign-out tier editor). |
| `FERTILITY_WORKFLOW_RULES.md` | The reporting rules and methodology. |

## Quick start

```bash
pip install -r requirements.txt

# 1) (once) build the in-house frequency DB from the cohort parquet
python3 build_fertility_db.py

# 2a) CLI
python3 fertility_pipeline_v2.py --variant-excel /path/to/patient.xlsx \
    --sample "Accession / Name" --gender Female --out-dir output

# 2b) web app  ->  http://<host>:8080
./webapp/run.sh
```

Required data files (not in repo): the two panel interpretation Excels, `header.jpg`,
`footer.png`, and `fertility_inhouse.db` (built in step 1). See `webapp/README.md` for
configuration and deployment (systemd / nginx / Docker under `webapp/deploy/` + `Dockerfile`).

## Deployment

- **systemd + nginx**: `webapp/deploy/fertility-report.service` + `webapp/deploy/nginx.conf`.
- **Docker**: `Dockerfile` (code-only image; mount data + panels at runtime).
- Optional HTTP Basic auth via `FERTILITY_AUTH_USER` / `FERTILITY_AUTH_PASS`, or gate at the proxy.
