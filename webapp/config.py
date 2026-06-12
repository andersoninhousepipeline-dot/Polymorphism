"""
Application configuration. All paths are overridable via environment variables
so the service can be deployed without code changes.
"""
import os

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _env(key, default):
    return os.environ.get(key, default)


# ── storage ───────────────────────────────────────────────────────────────────
DATA_DIR    = _env('FERTILITY_DATA_DIR', os.path.join(PROJECT_ROOT, 'webapp', 'data'))
JOBS_DIR    = os.path.join(DATA_DIR, 'jobs')

# ── pipeline resources ─────────────────────────────────────────────────────────
FEMALE_PANEL = _env('FERTILITY_FEMALE_PANEL',
                    os.path.join(PROJECT_ROOT, 'Gene,_rsID_wise_Interpretation_for_female_fertility_from_genetech.xlsx'))
MALE_PANEL   = _env('FERTILITY_MALE_PANEL',
                    os.path.join(PROJECT_ROOT, 'Gene,_rsID_wise_Interpretation_for_male_fertility_from_genetech.xlsx'))
REF_FASTA    = _env('FERTILITY_REF',
                    '/data/Secondary_Analysis-master/Secondary_Analysis/resources/hg38/modified/Homo_sapiens_assembly38.fasta')
INHOUSE_DB   = os.path.join(PROJECT_ROOT, 'fertility_inhouse.db')

# ── limits / validation ────────────────────────────────────────────────────────
MAX_UPLOAD_MB = int(_env('FERTILITY_MAX_UPLOAD_MB', '30'))
ALLOWED_EXT   = {'.xlsx', '.xls'}
MAX_WORKERS   = int(_env('FERTILITY_MAX_WORKERS', '2'))

# ── optional HTTP Basic auth (enabled only when both are set) ──────────────────
AUTH_USER = _env('FERTILITY_AUTH_USER', '')
AUTH_PASS = _env('FERTILITY_AUTH_PASS', '')

# ── service metadata ───────────────────────────────────────────────────────────
APP_TITLE = 'Anderson — Fertility Genetics Report Service'

os.makedirs(JOBS_DIR, exist_ok=True)
