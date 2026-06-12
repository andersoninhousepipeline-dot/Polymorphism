# Fertility Genetics Report — Web Service

A small FastAPI app that wraps the fertility reporting pipeline: upload a
patient polymorphism Excel, the server runs `fertility_pipeline_v2.generate_report()`
in the background, and returns a clinical **HTML report** and a print-ready
**native PDF** with in-house cohort counts.

## Architecture

```
webapp/
  config.py     settings & paths (env-overridable)
  jobs.py       background ThreadPool runner + disk-persisted job store
  main.py       FastAPI routes (upload, status API, view, download)
  templates/    Jinja2 (index = upload form, report = status/results)
  static/       stylesheet
  data/jobs/    one folder per report: input.xlsx, *.html, *.pdf, job.json
```

The pipeline is imported as a library (not shelled out). Each upload becomes a
job that runs off the request thread, so the browser gets an immediate response
and polls `/api/reports/{id}` until the report is ready.

## Prerequisites

```bash
# one-time: build the in-house frequency DB (used for variant counts)
cd /data/Sethu/Fertility && python3 build_fertility_db.py
```
Dependencies (already present): fastapi, uvicorn, jinja2, python-multipart,
openpyxl, reportlab.

## Run

```bash
./webapp/run.sh                 # http://<host>:8080
PORT=9000 ./webapp/run.sh       # custom port
./webapp/run.sh --reload        # dev
```

## Configuration (env vars)

| Variable | Default |
|----------|---------|
| `FERTILITY_DATA_DIR` | `webapp/data` (job storage) |
| `FERTILITY_FEMALE_PANEL` / `FERTILITY_MALE_PANEL` | project panel Excels |
| `FERTILITY_REF` | hg38 FASTA (BAM fallback only) |
| `FERTILITY_MAX_UPLOAD_MB` | `30` |
| `FERTILITY_MAX_WORKERS` | `2` |
| `PORT` / `HOST` | `8080` / `0.0.0.0` |

## Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/` | upload form + recent reports |
| POST | `/reports` | start a report job (multipart) |
| GET | `/reports/{id}` | status / results page |
| GET | `/api/reports/{id}` | JSON status (polling) |
| GET | `/reports/{id}/view` | HTML report inline |
| GET | `/reports/{id}/download/{html,pdf}` | download |
| GET | `/healthz` | liveness probe |

## Notes / hardening for production

- Front with a reverse proxy (nginx) for TLS, auth, and request-size limits.
- The service is **unauthenticated** by design for an internal LAN tool — add
  SSO / basic-auth at the proxy before exposing it.
- For higher throughput or multi-process deployment, move the job store to Redis
  and the runner to a real queue (RQ/Celery); the current ThreadPool + JSON store
  is intentionally simple for single-host clinical use.
