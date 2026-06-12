"""
FastAPI application for the Fertility Genetics Report service.

Routes
------
GET  /                          upload form + recent reports
POST /reports                   accept upload, start a background job, redirect
GET  /reports/{id}              status / results page (polls the API until done)
GET  /api/reports/{id}          JSON status (for polling)
GET  /reports/{id}/view         the generated HTML report inline
GET  /reports/{id}/download/{kind}   download html | pdf
GET  /healthz                   liveness probe
"""
import os
import secrets

from fastapi import FastAPI, Request, UploadFile, File, Form, HTTPException, Depends
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles

from . import config, jobs

HERE = os.path.dirname(os.path.abspath(__file__))

# ── optional HTTP Basic auth (active only when FERTILITY_AUTH_USER/PASS set) ──
_basic = HTTPBasic(auto_error=True)


def require_auth(credentials: HTTPBasicCredentials = Depends(_basic)):
    if not (config.AUTH_USER and config.AUTH_PASS):
        return None
    ok = (secrets.compare_digest(credentials.username, config.AUTH_USER)
          and secrets.compare_digest(credentials.password, config.AUTH_PASS))
    if not ok:
        raise HTTPException(401, 'Unauthorized', headers={'WWW-Authenticate': 'Basic'})
    return credentials.username


_deps = [Depends(require_auth)] if (config.AUTH_USER and config.AUTH_PASS) else []
app = FastAPI(title=config.APP_TITLE, dependencies=_deps)
templates = Jinja2Templates(directory=os.path.join(HERE, 'templates'))
app.mount('/static', StaticFiles(directory=os.path.join(HERE, 'static')), name='static')


@app.get('/healthz')
def healthz():
    return {'status': 'ok', 'inhouse_db': os.path.exists(config.INHOUSE_DB)}


@app.get('/', response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse('index.html', {
        'request': request, 'title': config.APP_TITLE,
        'jobs': jobs.load_all()[:25],
        'inhouse_ok': os.path.exists(config.INHOUSE_DB)})


@app.post('/reports')
async def create_report(
        sample: str = Form(...),
        gender: str = Form(...),
        referrer: str = Form(''),
        phenotype: str = Form(''),
        file: UploadFile = File(...)):
    ext = os.path.splitext(file.filename or '')[1].lower()
    if ext not in config.ALLOWED_EXT:
        raise HTTPException(400, 'Please upload a polymorphism Excel file (.xlsx or .xls).')
    if gender not in ('Female', 'Male'):
        raise HTTPException(400, 'Gender must be Female or Male.')
    data = await file.read()
    if not data:
        raise HTTPException(400, 'Uploaded file is empty.')
    if len(data) > config.MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f'File exceeds {config.MAX_UPLOAD_MB} MB limit.')
    meta = {
        'sample': (sample or '').strip()[:200] or 'Sample',
        'gender': gender,
        'referrer': (referrer or '').strip()[:200],
        'phenotype': (phenotype or '').strip()[:4000],
    }
    job = jobs.create_job(meta, data, file.filename)
    return RedirectResponse(f'/reports/{job["id"]}', status_code=303)


@app.get('/reports/{jid}', response_class=HTMLResponse)
def report_page(request: Request, jid: str):
    job = jobs.get(jid)
    if not job:
        raise HTTPException(404, 'Report not found.')
    return templates.TemplateResponse('report.html', {
        'request': request, 'title': config.APP_TITLE, 'job': job})


@app.get('/api/reports/{jid}')
def api_status(jid: str):
    job = jobs.get(jid)
    if not job:
        raise HTTPException(404, 'Report not found.')
    job.pop('trace', None)   # don't leak stack traces to the API
    return JSONResponse(job)


@app.get('/reports/{jid}/view', response_class=HTMLResponse)
def view_html(jid: str):
    job = jobs.get(jid)
    if not job or not job.get('html'):
        raise HTTPException(404, 'Report not ready.')
    path = os.path.join(config.JOBS_DIR, jid, job['html'])
    if not os.path.exists(path):
        raise HTTPException(404, 'Report file missing.')
    with open(path, encoding='utf-8') as f:
        return HTMLResponse(f.read())


@app.post('/reports/{jid}/retier')
async def retier(jid: str, request: Request):
    job = jobs.get(jid)
    if not job:
        raise HTTPException(404, 'Report not found.')
    form = await request.form()
    overrides = {}
    for key, val in form.items():
        if key.startswith('tier_') and val in ('PRIMARY', 'SECONDARY', 'WES', 'EXCLUDED'):
            overrides[key[len('tier_'):]] = val
    jobs.rerun(jid, overrides)
    return RedirectResponse(f'/reports/{jid}', status_code=303)


@app.post('/reports/{jid}/delete')
def delete_report(jid: str):
    jobs.delete_job(jid)
    return RedirectResponse('/', status_code=303)


@app.get('/reports/{jid}/download/{kind}')
def download(jid: str, kind: str):
    if kind not in ('html', 'pdf'):
        raise HTTPException(404)
    job = jobs.get(jid)
    if not job or not job.get(kind):
        raise HTTPException(404, 'File not ready.')
    path = os.path.join(config.JOBS_DIR, jid, job[kind])
    if not os.path.exists(path):
        raise HTTPException(404, 'File missing.')
    safe = ''.join(c if c.isalnum() or c in '._-' else '_' for c in (job['sample'].split('/')[0].strip() or 'report'))
    media = 'application/pdf' if kind == 'pdf' else 'text/html'
    return FileResponse(path, media_type=media, filename=f'Fertility_Report_{safe}.{kind}')
