"""
Background job runner + disk-persisted job store.

Each report is a job with its own directory under JOBS_DIR/<id>/ holding the
uploaded Excel, the generated HTML/PDF, and a job.json manifest. Jobs run on a
small thread pool so uploads return immediately and the browser polls for status.
Job metadata is persisted to disk, so it survives restarts and powers the
"recent reports" list.
"""
import os
import sys
import json
import uuid
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from datetime import datetime, timezone

from . import config

# Make the pipeline importable as a library.
if config.PROJECT_ROOT not in sys.path:
    sys.path.insert(0, config.PROJECT_ROOT)
import fertility_pipeline_v2 as pipeline   # noqa: E402

_executor = ThreadPoolExecutor(max_workers=config.MAX_WORKERS)
_lock = threading.Lock()
_JOBS = {}   # id -> job dict (in-memory cache)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _job_dir(jid):
    return os.path.join(config.JOBS_DIR, jid)


def _manifest(jid):
    return os.path.join(_job_dir(jid), 'job.json')


def _save(job):
    os.makedirs(_job_dir(job['id']), exist_ok=True)
    tmp = _manifest(job['id']) + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(job, f, indent=2, default=str)
    os.replace(tmp, _manifest(job['id']))


def get(jid):
    with _lock:
        if jid in _JOBS:
            return dict(_JOBS[jid])
    p = _manifest(jid)
    if os.path.exists(p):
        try:
            with open(p) as f:
                return json.load(f)
        except Exception:
            return None
    return None


def load_all():
    jobs = []
    if os.path.isdir(config.JOBS_DIR):
        for jid in os.listdir(config.JOBS_DIR):
            p = _manifest(jid)
            if os.path.exists(p):
                try:
                    with open(p) as f:
                        jobs.append(json.load(f))
                except Exception:
                    pass
    return sorted(jobs, key=lambda j: j.get('created', ''), reverse=True)


def create_job(meta, excel_bytes, filename):
    jid = uuid.uuid4().hex[:12]
    os.makedirs(_job_dir(jid), exist_ok=True)
    ext = os.path.splitext(filename)[1].lower() or '.xlsx'
    in_path = os.path.join(_job_dir(jid), 'input' + ext)
    with open(in_path, 'wb') as f:
        f.write(excel_bytes)
    job = {
        'id': jid, 'status': 'queued', 'created': _now(),
        'sample': meta['sample'], 'gender': meta['gender'],
        'referrer': meta['referrer'], 'phenotype': meta['phenotype'],
        'input_filename': filename, 'input_basename': os.path.basename(in_path),
        'tier_overrides': {},
        'html': None, 'pdf': None, 'summary': None, 'reported': None,
        'error': None, 'started': None, 'finished': None,
    }
    with _lock:
        _JOBS[jid] = job
    _save(job)
    _executor.submit(_run, jid)
    return job


def rerun(jid, tier_overrides):
    """Re-generate an existing job's report with new per-variant tier overrides."""
    job = get(jid)
    if not job:
        return None
    job['tier_overrides'] = {k: v for k, v in (tier_overrides or {}).items()
                             if v in ('PRIMARY', 'SECONDARY', 'WES', 'EXCLUDED')}
    job['status'] = 'queued'
    job['error'] = None
    with _lock:
        _JOBS[jid] = job
    _save(job)
    _executor.submit(_run, jid)
    return job


def delete_job(jid):
    import shutil
    with _lock:
        _JOBS.pop(jid, None)
    d = _job_dir(jid)
    if os.path.isdir(d) and os.path.abspath(d).startswith(os.path.abspath(config.JOBS_DIR) + os.sep):
        shutil.rmtree(d, ignore_errors=True)
        return True
    return False


def _run(jid):
    job = get(jid)
    if not job:
        return
    job['status'] = 'running'
    job['started'] = _now()
    job['finished'] = None
    with _lock:
        _JOBS[jid] = job
    _save(job)
    try:
        in_path = os.path.join(_job_dir(jid), job.get('input_basename', 'input.xlsx'))
        args = SimpleNamespace(
            sample=job['sample'], variant_excel=in_path, gender=job['gender'],
            referrer=job['referrer'], phenotype=job['phenotype'],
            male_panel=config.MALE_PANEL, female_panel=config.FEMALE_PANEL,
            bam='', ref=config.REF_FASTA, out_dir=_job_dir(jid),
            tier_overrides=job.get('tier_overrides') or {})
        result = pipeline.generate_report(args)
        job['status'] = 'done'
        job['html'] = os.path.basename(result['html_path']) if result.get('html_path') else None
        job['pdf'] = os.path.basename(result['pdf_path']) if result.get('pdf_path') else None
        job['summary'] = result.get('counts')
        job['reported'] = result.get('reported')
        job['reported_full'] = result.get('reported_full') or result.get('reported')
        job['error'] = None
    except Exception as e:
        job['status'] = 'error'
        job['error'] = str(e)
        job['trace'] = traceback.format_exc()
        print('[job %s] FAILED: %s' % (jid, e))
        print(job['trace'])
    job['finished'] = _now()
    with _lock:
        _JOBS[jid] = job
    _save(job)
