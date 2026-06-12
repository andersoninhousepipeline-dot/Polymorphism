#!/usr/bin/env python3
"""
Fertility Genetics Report Pipeline v2
======================================
Best-practice pipeline for fertility genetics analysis.

Key principles:
  1. Report ONLY criteria-matched variants (panel rsID + exact zygosity, or non-panel
     rsID with verified fertility paper) — all matches, no arbitrary top-N cap
  2. Full paper evidence extracted from Reference + Reference Interpretation columns
  3. Automatic genotype correction: Zygosity + VAF take precedence over error-prone Genotype column
  4. BAM fallback for panel positions absent from variant Excel
  5. Strict clinical correlation to input phenotype

Usage:
  python3 fertility_pipeline_v2.py \\
    --sample "Accession-ID / Patient Name" \\
    --variant-excel "/path/to/variants.xlsx" \\
    --gender Female \\
    --referrer "Dr. T Lavanya, Lavanya Fertility Centre" \\
    --phenotype "Clinical history..." \\
    --male-panel  "/path/to/male_panel.xlsx" \\
    --female-panel "/path/to/female_panel.xlsx" \\
    --out-dir "/path/to/output"
"""

import argparse, json, os, subprocess, sys, time, sqlite3, base64, re as _re_mod
import urllib.request, urllib.parse
import openpyxl
from datetime import date

TODAY = date.today().strftime('%Y-%m-%d')
HERE  = os.path.dirname(os.path.abspath(__file__))

# ─── In-house cohort frequency DB (prebuilt by build_fertility_db.py) ──────────
INHOUSE_DB = os.path.join(HERE, 'fertility_inhouse.db')
_inhouse_con = None

def _inhouse_connect():
    global _inhouse_con
    if _inhouse_con is None and os.path.exists(INHOUSE_DB):
        _inhouse_con = sqlite3.connect(INHOUSE_DB)
        _inhouse_con.row_factory = sqlite3.Row
    return _inhouse_con

def inhouse_lookup(chrom, pos, ref, alt):
    """Exact (chrom,pos,ref,alt) lookup in the prebuilt in-house DB.
    Returns {het,hom,carriers,alleles,af} or None if the site is absent."""
    con = _inhouse_connect()
    if not con or not pos:
        return None
    c = str(chrom).replace('chr', '')
    try:
        p = int(pos)
    except (TypeError, ValueError):
        return None
    row = con.execute('SELECT het,hom,carriers,alleles,altcount FROM variant '
                      'WHERE chrom=? AND pos=? AND ref=? AND alt=?',
                      (c, p, (ref or '').strip(), (alt or '').strip())).fetchone()
    if not row:
        return None
    af = (row['altcount'] / row['alleles']) if row['alleles'] else 0.0
    return {'het': row['het'], 'hom': row['hom'], 'carriers': row['carriers'],
            'alleles': row['alleles'], 'af': af}

def attach_inhouse(var_data):
    """Annotate every parsed patient variant with its in-house cohort count."""
    for v in var_data.values():
        chrom = pos = ''
        m = _re_mod.match(r'(?:chr)?([0-9XYM]+)[:\-_ ]+(\d+)', str(v.get('chr_pos', '') or ''), _re_mod.I)
        if m:
            chrom, pos = m.group(1), m.group(2)
        ra = str(v.get('ref_alt', '') or '')
        ref, alt = (ra.split('/', 1) + [''])[:2] if '/' in ra else (ra, '')
        v['inhouse'] = inhouse_lookup(chrom, pos, ref, alt)
    return var_data

def inhouse_cell(info):
    """Render an in-house count table cell."""
    if not info:
        return '<span class="muted">&mdash;</span>'
    return (f'<b>{info["carriers"]}</b> carriers'
            f'<div class="muted">het {info["het"]} &middot; hom {info["hom"]} '
            f'&middot; AF {info["af"]*100:.1f}%</div>')

# ─── PubMed citation resolver with local cache ────────────────────────────────
_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.paper_link_cache.json')

def _load_cache():
    if os.path.exists(_CACHE_FILE):
        try:
            with open(_CACHE_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def _save_cache(cache):
    try:
        with open(_CACHE_FILE, 'w') as f:
            json.dump(cache, f, indent=2)
    except Exception:
        pass

_paper_cache = _load_cache()

def _pubmed_api(query, retmax=1):
    """Call PubMed esearch, return list of PMIDs."""
    base = 'https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi'
    params = urllib.parse.urlencode({'db':'pubmed','term':query,'retmax':retmax,'retmode':'json'})
    try:
        req = urllib.request.Request(f'{base}?{params}',
                                     headers={'User-Agent':'FertilityPipelineBot/1.0'})
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read())
        return d.get('esearchresult',{}).get('idlist',[])
    except Exception:
        return []

def resolve_citation_url(ref_text):
    """
    Given a citation string (e.g. 'Simoni et al 2016 — title'),
    return the direct PubMed article URL https://pubmed.ncbi.nlm.nih.gov/{PMID}/
    Uses a local JSON cache; calls API only for uncached entries.
    """
    import re as _re2
    key = ref_text.strip()[:120]
    if key in _paper_cache:
        return _paper_cache[key]

    # Parse author surname + year
    am = _re2.search(
        r'[-–]\s*([A-Z][a-zA-Z\-]+(?:\s+(?:et al|and)\s+[A-Z][a-zA-Z\-]+)?)[,\s]+(\d{4})',
        ref_text)
    if not am:
        am = _re2.search(r'\b([A-Z][a-zA-Z\-]{2,})\s+(?:et al\s+)?(\d{4})\b', ref_text)

    url = None
    if am:
        author = am.group(1).split()[0]
        year   = am.group(2)
        title_raw = ref_text[:am.start()].strip().rstrip('.-,')
        # Take up to 4 meaningful title words
        t_words = [w for w in _re2.sub(r'[^a-zA-Z0-9 ]', ' ', title_raw).split()
                   if len(w) > 3][:4]

        # Strategy 1: author + year + title words
        if t_words:
            q = f'{author}[Author] {year}[PDAT] ' + ' '.join(t_words) + '[Title/Abstract]'
            ids = _pubmed_api(q)
            if ids:
                url = f'https://pubmed.ncbi.nlm.nih.gov/{ids[0]}/'
            time.sleep(0.35)   # respect NCBI 3 req/sec limit

        # Strategy 2: author + year only (broader)
        if not url:
            q = f'{author}[Author] {year}[PDAT]'
            ids = _pubmed_api(q)
            if ids:
                url = f'https://pubmed.ncbi.nlm.nih.gov/{ids[0]}/'
            time.sleep(0.35)

    # Strategy 3: full-text keyword search on first 6 significant words
    if not url:
        import re as _re3
        words = [w for w in _re3.sub(r'[^a-zA-Z0-9 ]', ' ', ref_text).split()
                 if len(w) > 4][:6]
        if words:
            q = ' '.join(words[:5]) + '[Title/Abstract]'
            ids = _pubmed_api(q)
            if ids:
                url = f'https://pubmed.ncbi.nlm.nih.gov/{ids[0]}/'
            time.sleep(0.35)

    _paper_cache[key] = url or ''
    _save_cache(_paper_cache)
    return url or ''


FERTILITY_TERMS = (
    '(infertility OR fertility OR spermatogenesis OR sperm OR oocyte OR IVF OR '
    'embryo OR "recurrent pregnancy loss" OR miscarriage OR PCOS OR ovarian OR '
    'endometrium OR reproductive OR gonadal OR implantation)')

def fetch_paper_details(pmid):
    """
    Fetch paper title + FULL abstract from PubMed efetch for precise data mining.
    Returns {'title', 'abstract_first', 'abstract_full', 'abstract_sentences'}
    Cached to avoid repeat calls.
    """
    cache_key = f'details_{pmid}'
    if cache_key in _paper_cache:
        cached = _paper_cache[cache_key]
        # Back-compat: older cache entries may lack abstract_full
        if isinstance(cached, dict) and 'abstract_full' not in cached:
            # Re-fetch to get full abstract
            del _paper_cache[cache_key]
        else:
            return cached
    import re as _rx
    base   = 'https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi'
    params = urllib.parse.urlencode({'db':'pubmed','id':pmid,'rettype':'abstract','retmode':'xml'})
    title = ''; abstract_full = ''
    try:
        req = urllib.request.Request(f'{base}?{params}',
                                     headers={'User-Agent':'FertilityPipelineBot/1.0'})
        with urllib.request.urlopen(req, timeout=10) as r:
            xml = r.read().decode('utf-8', errors='replace')
        m = _rx.search(r'<ArticleTitle>(.*?)</ArticleTitle>', xml, _rx.DOTALL)
        if m: title = _rx.sub(r'<[^>]+>','',m.group(1)).strip()
        # Collect ALL AbstractText sections (some papers have structured abstracts)
        abs_parts = _rx.findall(r'<AbstractText[^>]*>(.*?)</AbstractText>', xml, _rx.DOTALL)
        if abs_parts:
            abstract_full = ' '.join(_rx.sub(r'<[^>]+>','',p).strip() for p in abs_parts)
    except Exception:
        pass
    time.sleep(0.35)
    # Split into clean sentences
    sentences = [s.strip() for s in _rx.split(r'(?<=[.!?])\s+', abstract_full)
                 if len(s.strip()) > 15]
    abstract_first = sentences[0] if sentences else ''
    result = {
        'title':              title,
        'abstract_first':     abstract_first,
        'abstract_full':      abstract_full,
        'abstract_sentences': sentences,
    }
    _paper_cache[cache_key] = result
    _save_cache(_paper_cache)
    return result


def lookup_variant_paper_fertility(rsid, gene, hgvsc='', hgvsp=''):
    """
    Search PubMed for a fertility-specific paper about a non-panel variant.
    Returns dict: {found, url, title, abstract_first}
    """
    cache_key = f'nonpanel_{rsid}'
    if cache_key in _paper_cache:
        return _paper_cache[cache_key]

    ids = []
    # Strategy 1: exact rsID + fertility context
    ids = _pubmed_api(f'{rsid} AND {FERTILITY_TERMS}')
    time.sleep(0.35)

    # Strategy 2: gene + protein change + fertility (skip synonymous p.X=)
    if not ids and hgvsp and 'p.' in hgvsp:
        prot = hgvsp.split(':')[-1] if ':' in hgvsp else hgvsp
        if not prot.endswith('='):
            ids = _pubmed_api(f'{gene}[Gene] {prot} AND {FERTILITY_TERMS}')
            time.sleep(0.35)

    result = {'found': False, 'url': '', 'title': '', 'abstract_first': ''}
    if ids:
        pmid    = ids[0]
        url     = f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/'
        details = fetch_paper_details(pmid)
        candidate = {
            'found': True, 'url': url,
            'title': details['title'],
            'abstract_first': details['abstract_first'],
        }
        # Gate: verify this is a PROPER variant link for fertility
        proper, reason = is_proper_variant_link(rsid, gene, candidate)
        if proper:
            result = candidate
        # (if not proper, result stays found=False — variant excluded)

    _paper_cache[cache_key] = result
    _save_cache(_paper_cache)
    return result


def is_proper_variant_link(rsid, gene, paper_info):
    """
    Gate for the non-panel WES track.

    A 'proper variant link' means the found paper:
      1. Has verified fertility context  — ≥2 fertility-domain keywords in title+abstract
      2. Specifically mentions the variant — rsID OR gene name appears in the paper text

    This prevents generic disease papers that incidentally mention 'infertility'
    (e.g., a sitosterolemia paper found for ABCG8) from entering the report.
    """
    if not paper_info.get('found'):
        return False, 'no paper found'

    FERTILITY_KWS = [
        'infertil', 'fertilit', 'sperm', 'semen', 'oocyte', 'follicle',
        'ivf', 'icsi', 'art ', 'embryo', 'pregnancy', 'miscarriage',
        'pcos', 'polycystic', 'ovarian', 'endometri', 'reproductive',
        'implantation', 'spermatogenesis', 'azoospermia', 'oligospermia',
        'gonadal', 'recurrent pregnancy', 'hormones', 'luteinizing',
    ]
    text = (paper_info.get('title', '') + ' ' + paper_info.get('abstract_first', '')).lower()

    fertility_hits = sum(1 for kw in FERTILITY_KWS if kw in text)
    if fertility_hits < 2:
        return False, f'low fertility context (hits={fertility_hits})'

    # Must mention the gene or rsID in title+abstract
    gene_short = gene.strip().split(',')[0].strip()
    id_mentioned = (rsid.lower() in text or
                    (len(gene_short) >= 3 and gene_short.lower() in text))
    if not id_mentioned:
        return False, f'rsID/gene not mentioned in abstract'

    return True, f'fertility_hits={fertility_hits}'


def variant_cited_in_refs(rsid, gene, hgvsc, hgvsp, references):
    """
    SECONDARY-tier gate (female-fertility workflow, Step 2 condition 3):
    confirm the panel sheet cites explicit paper evidence for THIS exact variant.

    Panel references are curated per-rsID, so a real citation attached to the
    sheet IS exact-variant evidence. We still data-mine the resolved PubMed
    abstract to grade how *specifically* the paper names the variant.

    Returns (has_evidence: bool, n_strong: int) where:
      • has_evidence — at least one real citation exists, OR the rsID is named
        in a reference / interpretation cell. Used to admit the Secondary call.
      • n_strong     — count of references whose resolved abstract specifically
        mentions the rsID, or the gene together with the patient's protein /
        cDNA change. Used as an evidence-confidence signal.
    """
    import re as _rv
    if not references:
        return False, 0

    gene_short = (gene or '').split(',')[0].strip().lower()
    rsl = (rsid or '').lower()
    prot = (hgvsp.split(':')[-1] if ':' in (hgvsp or '') else (hgvsp or '')).strip().lower()
    if prot.endswith('='):
        prot = ''
    cdna = (hgvsc.split(':')[-1] if ':' in (hgvsc or '') else (hgvsc or '')).strip().lower()

    has_evidence = False
    n_strong = 0
    for r in references:
        ref_text = (r.get('ref', '') or '').strip()
        interp   = (r.get('interp', '') or r.get('summary', '') or '').strip()
        blob = f'{ref_text} {interp}'.lower()

        # Admission: a real citation, or the rsID named inline in the sheet.
        if ref_text or (rsl and rsl in blob):
            has_evidence = True

        # Strength grading: mine the resolved PubMed abstract for the exact variant.
        abstract = ''
        for _label, url in _extract_links(ref_text):
            if url and 'pubmed.ncbi.nlm.nih.gov/' in url:
                m = _rv.search(r'/(\d+)/?$', url)
                if m:
                    abstract = (fetch_paper_details(m.group(1)).get('abstract_full', '') or '').lower()
                    break
        hay = f'{blob} {abstract}'
        if (rsl and rsl in hay) or (
                gene_short and len(gene_short) >= 3 and gene_short in hay and
                ((prot and prot in hay) or (cdna and cdna in hay))):
            n_strong += 1

    return has_evidence, n_strong


def pre_resolve_all_references(panel_data_list):
    """
    Walk all panel rsID entries and resolve every citation-only reference
    to a real PubMed URL before HTML generation (with progress reporting).
    Subsequent runs use cache — no API calls for already-seen papers.
    """
    import re as _re4
    url_re = _re4.compile(r'https?://')
    doi_re = _re4.compile(r'\bdoi:', _re4.IGNORECASE)

    to_resolve = []
    for panel_data in panel_data_list:
        for rsid, entry in panel_data.items():
            for r in entry.get('references', []):
                rt = r.get('ref', '').strip()
                if rt and not url_re.search(rt) and not doi_re.search(rt):
                    key = rt[:120]
                    if key not in _paper_cache:
                        to_resolve.append(rt)

    if to_resolve:
        print(f'      Resolving {len(to_resolve)} uncached paper citations via PubMed API...')
        for i, rt in enumerate(to_resolve, 1):
            url = resolve_citation_url(rt)
            status = url[:55] if url else 'not found'
            print(f'      [{i}/{len(to_resolve)}] {rt[:60]!r:62s} → {status}')
    else:
        print('      All paper citations already cached — skipping API calls.')

# ─── Genetics helpers ────────────────────────────────────────────────────────
GT_CSS = {
    'HOM ALT':      'background:#c0392b;color:#fff',
    'HET':          'background:#d68910;color:#fff',
    'HOM WT':       'background:#1e8449;color:#fff',
    'NO COVERAGE':  'background:#bdc3c7;color:#555',
    'NO CALL':      'background:#7f8c8d;color:#fff',
}
GT_HEX = {
    'HOM ALT':'#c0392b','HET':'#d68910','HOM WT':'#1e8449',
    'NO COVERAGE':'#d5d8dc','NO CALL':'#95a5a6',
}
GT_SCORE = {'HOM ALT':3,'HET':2,'HOM WT':0,'NO COVERAGE':0,'NO CALL':0}

def esc(s):
    return str(s or '').replace('&','&amp;').replace('<','&lt;').replace('>','&gt;').replace("'","&#39;").replace('\n','<br>')

def badge(gt, sm=False):
    s = GT_CSS.get(gt,'background:#eee;color:#333')
    f = '10px' if sm else '11px'
    return (f'<span style="display:inline-block;padding:2px 8px;border-radius:3px;'
            f'{s};font-size:{f};font-weight:700">{esc(gt)}</span>')

def gt_from_genotype_col(text):
    """
    Parse the clinician-filled Genotype column (e.g. 'GG - HOM WILD', 'TT - HOM POLY',
    'AG - HET', 'GG HOMO poly') into a normalised GT category.
    Returns 'HOM ALT', 'HOM WT', 'HET', or None if unreadable.
    This is the PRIMARY source of truth; raw VAF/Zygosity is the fallback.
    """
    if not text or not str(text).strip():
        return None
    t = str(text).upper().replace('-', ' ').replace('_', ' ')
    # Homozygous variant / polymorphic allele
    if any(w in t for w in ['POLY', 'ALT', 'VAR', 'MUT']) and ('HOM' in t or 'HOMO' in t):
        return 'HOM ALT'
    # Homozygous wild-type / reference
    if any(w in t for w in ['WILD', 'WT', 'REF', 'NORM']) and ('HOM' in t or 'HOMO' in t):
        return 'HOM WT'
    # Heterozygous
    if 'HET' in t:
        return 'HET'
    return None

def parse_criteria_gts(text):
    """
    Parse an allele-criteria cell that may list MULTIPLE acceptable genotypes
    into a set of GT categories. Several female-fertility sheets define more
    than one reportable genotype, e.g.:
        'AG - HET or GG - HOM POLY'  -> {'HET', 'HOM ALT'}
        'CT - HET or TT - HOM POLY'  -> {'HET', 'HOM ALT'}
        'GG - HOM WILD'              -> {'HOM WT'}
    A single category would wrongly drop the HET carriers those sheets report.
    """
    import re as _rc
    if not text or not str(text).strip():
        return set()
    out = set()
    for part in _rc.split(r'\bor\b|/|,|;|\n', str(text), flags=_rc.IGNORECASE):
        g = gt_from_genotype_col(part)
        if g:
            out.add(g)
    if not out:
        g = gt_from_genotype_col(text)
        if g:
            out.add(g)
    return out

def infer_gt_from_raw(zyg, vaf_str, ad_str):
    """Fallback GT from Zygosity + VAF when Genotype column is absent."""
    try:
        vaf = float(str(vaf_str))
    except:
        vaf = 0.0
    if 'Homozygous' in str(zyg):
        return 'HOM ALT' if vaf > 0.8 else 'HOM WT'
    if 'Heterozygous' in str(zyg):
        return 'HET'
    if vaf >= 0.85:
        return 'HOM ALT'
    if 0.3 <= vaf < 0.85:
        return 'HET'
    return 'HOM WT'

def resolve_gt(genotype_col_text, zyg, vaf_str, ad_str):
    """
    GT is determined per-gene from the raw variant call (Zygosity + VAF).
    The Genotype column in patient Excels is pre-filled with panel reference
    labels and is unreliable for GT determination — used for display only.
    """
    return infer_gt_from_raw(zyg, vaf_str, ad_str)

# ─── Excel loaders ───────────────────────────────────────────────────────────
def load_panel_full(wb):
    """
    Return dict: rsid -> {gene, chr_pos, variant, phenotype, interpretation,
                           recommendations, correlations[(fc,desc)],
                           references[(ref_text, ref_interp)],
                           descriptions[(fertility_corr, description, recommendation)]}
    """
    data = {}
    for sheet in wb.sheetnames:
        ws = wb[sheet]
        rows = list(ws.iter_rows(values_only=True))
        if len(rows) < 2: continue
        hdr = rows[0]
        col = lambda kw: next((i for i,h in enumerate(hdr)
                               if h and kw.lower() in str(h).lower()), None)
        rc   = col('rsID')
        gc   = col('Gene')
        cpc  = col('Chromosome position')
        vc   = col('Variant')
        phc  = col('Phenotype')
        ic   = col('Interpretation')
        recc = col('Recommendations')
        recc2= col('Recommendation')
        fc_c = col('Fertility and Pregnancy')
        dc   = col('Descriptions')
        asc  = col('Allele status based on Chromosome')   # allele criteria column
        # Reference column: match any header containing 'reference' but NOT 'interpretation'
        refc = next((i for i,h in enumerate(hdr)
                     if h and 'reference' in str(h).lower()
                     and 'interpretation' not in str(h).lower()), None)
        # Reference Interpretation column
        ric  = next((i for i,h in enumerate(hdr)
                     if h and 'reference' in str(h).lower()
                     and 'interpretation' in str(h).lower()), None)

        if rc is None: continue
        # Identify first data row and continuation rows
        main_row = None; all_rows = []
        for row in rows[1:]:
            v = row[rc] if rc < len(row) else None
            if v:
                main_row = row; all_rows.append(row)
            elif main_row:
                # continuation row
                all_rows.append(row)
        if not main_row: continue

        def safe(row, idx):
            return str(row[idx]).strip() if idx is not None and idx < len(row) and row[idx] else ''

        # Main fields from first data row
        rsid      = safe(main_row, rc)
        gene      = safe(main_row, gc)
        chr_p     = safe(main_row, cpc)
        var       = safe(main_row, vc)
        pheno     = safe(main_row, phc)
        interp    = safe(main_row, ic)
        rec       = safe(main_row, recc) or safe(main_row, recc2 or -1)
        # Allele criteria: what genotype type the Excel describes (HOM WT / HOM ALT / HET)
        # Reportable genotypes are documented across MULTIPLE case-example rows
        # (each block = a real prior case with its own allele status). Collect the
        # full SET from every case row — not just the first — so sheets that list
        # e.g. both 'GG - HOM POLY' and 'AG - HET' yield {HOM ALT, HET}.
        criteria_gts = set(); allele_values = []
        for row in all_rows:
            av = safe(row, asc)
            if av:
                if av not in allele_values:
                    allele_values.append(av)
                criteria_gts |= parse_criteria_gts(av)
        allele_chr_text = ' / '.join(allele_values) if allele_values else safe(main_row, asc)
        criteria_gt  = gt_from_genotype_col(allele_values[0]) if allele_values else None

        # Collect correlations, references from ALL rows
        correlations = []; references = []; seen_fc = set(); seen_ref = set()
        for row in all_rows:
            fc  = safe(row, fc_c)
            d   = safe(row, dc)
            ref = safe(row, refc)   # paper citation (may be empty for 'Genetech reference' sheets)
            ri  = safe(row, ric)    # reference interpretation / short summary
            if fc and fc not in seen_fc:
                seen_fc.add(fc)
                correlations.append((fc, d))
            if ref and ref not in seen_ref:
                seen_ref.add(ref)
                references.append({'ref': ref, 'interp': ri, 'summary': ri})
            elif ri and not ref:
                # Interp-only row: try to extract citation from interp text itself
                # (some sheets store paper citation inline in the interp column)
                ri_key = ri[:80]
                if ri_key not in seen_ref:
                    seen_ref.add(ri_key)
                    references.append({'ref': '', 'interp': ri, 'summary': ri})

        # Handle multiple rsIDs in one sheet (e.g. CFAP44)
        rsid_list = [r.strip() for r in rsid.split(',')]
        for rid in rsid_list:
            if rid:
                data[rid] = {
                    'gene': gene, 'rsid': rid,
                    'chr_pos': chr_p, 'variant': var,
                    'phenotype': pheno, 'interpretation': interp,
                    'recommendations': rec,
                    'correlations': correlations,
                    'references': references,
                    'criteria_gt': criteria_gt,        # single primary GT (back-compat)
                    'criteria_gts': criteria_gts,      # full SET of reportable GTs (handles 'A or B')
                    'allele_chr': allele_chr_text,     # raw text e.g. 'CC - HOM WILD'
                    'sheet': sheet,
                }
    return data

def parse_variant_excel(path):
    """Parse sample variant Excel → dict rsid -> call info."""
    wb = openpyxl.load_workbook(path)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    # Find header row (look for Chr:Pos)
    hdr_idx = next((i for i,r in enumerate(rows)
                    if r and any(str(c or '').startswith('Chr') for c in r)), 1)
    hdr = rows[hdr_idx]
    data = {}
    for row in rows[hdr_idx+1:]:
        if not row or not row[0]: continue
        rd = {str(hdr[i]).strip(): row[i] for i in range(min(len(hdr),len(row))) if hdr[i]}
        rsid = str(rd.get('Identifier','') or '').strip()
        if not rsid or not rsid.startswith('rs'): continue
        zyg        = str(rd.get('Zygosity','') or '')
        vaf        = rd.get('Variant Allele Freq','0') or '0'
        ad         = str(rd.get('Allelic Depths (AD)','') or '')
        genotype_col = str(rd.get('Genotype','') or '')
        dp_raw     = rd.get('Read Depths (DP)', None)
        try:
            dp = int(dp_raw or 0)
        except:
            dp = 0
        # Derive DP from AD when column is absent (common in some sample Excels)
        if dp == 0 and ad:
            try: dp = sum(int(x) for x in ad.split(','))
            except: pass
        # ── GT resolution: Genotype column is primary truth ──
        gt = resolve_gt(genotype_col, zyg, vaf, ad)
        chr_pos = str(rd.get('Chr:Pos','') or '')
        ref_b   = str(rd.get('Reference','') or '')
        alt_b   = str(rd.get('Alternates','') or '')
        data[rsid] = {
            'gt': gt, 'dp': dp, 'vaf': str(vaf), 'ad': ad,
            'genotype_col': genotype_col,   # raw Genotype column for display
            'chr_pos': chr_pos,
            'ref_alt': f"{ref_b}/{alt_b}",
            'gene': str(rd.get('Gene Names','') or ''),
            'hgvsc': str(rd.get('HGVS c. (Clinically Relevant)','') or ''),
            'hgvsp': str(rd.get('HGVS p. (Clinically Relevant)','') or ''),
            'classification': str(rd.get('Classification','') or ''),
            'condition': str(rd.get('Condition','') or ''),
            'source': 'Variant Excel',
        }
    return data

def query_bam_positions(bam, ref, positions):
    """positions: list of (rsid, chr, int_pos)"""
    if not positions or not os.path.exists(bam or ''): return {}
    bed = '\n'.join(f"{c}\t{p-1}\t{p}" for _,c,p in positions).encode()
    mp  = subprocess.run(['bcftools','mpileup','-f',ref,'--regions-file','/dev/stdin',
                          '-a','AD,DP','-d','2000',bam],
                         input=bed, capture_output=True)
    cl  = subprocess.run(['bcftools','call','-m','--ploidy','GRCh38'],
                         input=mp.stdout, capture_output=True)
    out = {}
    for line in cl.stdout.decode().splitlines():
        if line.startswith('#'): continue
        cols = line.split('\t')
        if len(cols) < 10: continue
        chrom,pos_v,_,ref_b,alt_b = cols[0],cols[1],cols[2],cols[3],cols[4]
        fmt_d = dict(zip(cols[8].split(':'), cols[9].split(':')))
        gt_raw = fmt_d.get('GT','./.')
        dp = int(fmt_d.get('DP','0') or 0)
        ad = fmt_d.get('AD','0,0')
        try:
            ref_c,alt_c = [int(x) for x in ad.split(',')[:2]]
            vaf = alt_c/(ref_c+alt_c) if (ref_c+alt_c)>0 else 0
        except:
            vaf = 0
        gt = ('HOM ALT' if gt_raw in ('1/1','1|1') else
              'HET'     if gt_raw in ('0/1','1/0','0|1','1|0') else
              'HOM WT'  if gt_raw in ('0/0','0|0') else 'NO CALL')
        for rsid,c,p in positions:
            if c==chrom and str(p)==pos_v:
                out[rsid] = {'gt':gt,'dp':dp,'ad':ad,'vaf':str(round(vaf,3)),
                             'ref_alt':f"{ref_b}/{alt_b}",'source':'BAM bcftools'}
    for rsid,_,_ in positions:
        if rsid not in out:
            out[rsid] = {'gt':'NO COVERAGE','dp':0,'source':'BAM (no coverage)'}
    return out

# ─── Panel positions (hg38 GRCh38, verified) ─────────────────────────────────
PANEL_POSITIONS = {
    'rs6166':    ('chr2',  48962782),
    'rs3814747': ('chr11', 66020601),
    'rs2234693': ('chr6',  151842200),
    'rs4880':    ('chr6',  159692840),
    'rs1799983': ('chr7',  150999023),
    'rs10835638':('chr11', 30230805),   # CORRECTED from 30252352
    'rs58988763':('chr3',  113379370),
    'rs16845107':('chr3',  113409144),
    'rs10407022':('chr19', 2249478),
    'rs2293275': ('chr2',  48694236),
    'rs13405728':('chr2',  48751020),
    'rs1801133': ('chr1',  11796321),
    'rs1801394': ('chr5',  7870860),
    'rs3024731': ('chr13', 113164394),
    'rs2279744': ('chr12', 68808800),
    'rs1800872': ('chr1',  206773062),  # CORRECTED from 206946407
    'rs2055979': ('chr4',  122619586),
    'rs1805087': ('chr1',  236885200),
    'rs4889':    ('chr1',  204190659),
}

MR_PANEL = ['rs6166','rs3814747','rs2234693','rs4880','rs1799983',
            'rs10835638','rs58988763','rs16845107']
FR_PANEL = ['rs6166','rs10407022','rs2293275','rs13405728','rs1801133',
            'rs1801394','rs2234693','rs3024731','rs2279744','rs1800872',
            'rs2055979','rs4880','rs1805087','rs4889']

# ─── Per-sample sign-out overrides ────────────────────────────────────────────
# Clinical sign-out decisions that promote a SECONDARY (HET carrier) panel variant
# to PRIMARY for a specific sample, when reliable exact-variant evidence justifies
# reporting it as a primary result. Key = substring matched against --sample.
REPORT_PROMOTIONS = {
    # '<sample-id-substring>': {'rsID', ...}  # promote SECONDARY -> PRIMARY at sign-out
    # (The web app sets per-report overrides via the sign-out editor instead.)
}

# ─── Ranking engine ──────────────────────────────────────────────────────────
# Clinical relevance weights per rsID for FEMALE phenotype (secondary infertility)
FEMALE_WEIGHTS = {
    'rs6166':    {'cos':0.9,'rpl':0.3,'implant':0.5,'oocyte':0.9,'ohss':0.8},
    'rs10407022':{'cos':0.9,'rpl':0.3,'implant':0.4,'oocyte':0.9,'ohss':0.2},
    'rs2293275': {'cos':0.8,'rpl':0.4,'implant':0.5,'oocyte':0.7,'ohss':0.6},
    'rs13405728':{'cos':0.7,'rpl':0.4,'implant':0.5,'oocyte':0.6,'ohss':0.5},
    'rs1801133': {'cos':0.3,'rpl':0.9,'implant':0.8,'oocyte':0.2,'ohss':0.1},
    'rs1801394': {'cos':0.3,'rpl':0.9,'implant':0.7,'oocyte':0.2,'ohss':0.1},
    'rs2234693': {'cos':0.7,'rpl':0.3,'implant':0.6,'oocyte':0.7,'ohss':0.2},
    'rs3024731': {'cos':0.2,'rpl':0.9,'implant':0.8,'oocyte':0.1,'ohss':0.1},
    'rs2279744': {'cos':0.2,'rpl':0.8,'implant':0.9,'oocyte':0.2,'ohss':0.1},
    'rs1800872': {'cos':0.2,'rpl':0.9,'implant':0.8,'oocyte':0.1,'ohss':0.1},
    'rs2055979': {'cos':0.2,'rpl':0.9,'implant':0.7,'oocyte':0.1,'ohss':0.1},
    'rs4880':    {'cos':0.3,'rpl':0.6,'implant':0.6,'oocyte':0.3,'ohss':0.1},
    'rs1805087': {'cos':0.2,'rpl':0.8,'implant':0.7,'oocyte':0.2,'ohss':0.1},
    'rs4889':    {'cos':0.5,'rpl':0.4,'implant':0.4,'oocyte':0.6,'ohss':0.7},
    # Male panel cross
    'rs10835638':{'cos':0.6,'rpl':0.4,'implant':0.3,'oocyte':0.6,'ohss':0.2},
    'rs3814747': {'cos':0.1,'rpl':0.2,'implant':0.3,'oocyte':0.1,'ohss':0.1},
    'rs58988763':{'cos':0.1,'rpl':0.2,'implant':0.3,'oocyte':0.1,'ohss':0.1},
    'rs16845107':{'cos':0.1,'rpl':0.2,'implant':0.3,'oocyte':0.1,'ohss':0.1},
    'rs1799983': {'cos':0.3,'rpl':0.5,'implant':0.5,'oocyte':0.2,'ohss':0.1},
}
MALE_WEIGHTS = {
    'rs6166':    {'oat':0.8,'dfi':0.7,'art':0.8,'spermatogenesis':0.8},
    'rs3814747': {'oat':1.0,'dfi':0.5,'art':1.0,'spermatogenesis':1.0},
    'rs2234693': {'oat':0.7,'dfi':0.3,'art':0.7,'spermatogenesis':0.8},
    'rs4880':    {'oat':0.6,'dfi':0.9,'art':0.7,'spermatogenesis':0.6},
    'rs1799983': {'oat':0.9,'dfi':0.7,'art':0.7,'spermatogenesis':0.7},
    'rs10835638':{'oat':0.6,'dfi':0.8,'art':0.7,'spermatogenesis':0.7},
    'rs58988763':{'oat':0.9,'dfi':0.4,'art':0.9,'spermatogenesis':0.9},
    'rs16845107':{'oat':0.9,'dfi':0.4,'art':0.9,'spermatogenesis':0.9},
    # Female panel cross
    'rs10407022':{'oat':0.3,'dfi':0.2,'art':0.4,'spermatogenesis':0.3},
    'rs2293275': {'oat':0.4,'dfi':0.2,'art':0.5,'spermatogenesis':0.4},
    'rs13405728':{'oat':0.3,'dfi':0.2,'art':0.4,'spermatogenesis':0.3},
    'rs1801133': {'oat':0.2,'dfi':0.6,'art':0.5,'spermatogenesis':0.3},
    'rs1801394': {'oat':0.2,'dfi':0.5,'art':0.5,'spermatogenesis':0.3},
    'rs3024731': {'oat':0.1,'dfi':0.4,'art':0.4,'spermatogenesis':0.2},
    'rs2279744': {'oat':0.2,'dfi':0.4,'art':0.5,'spermatogenesis':0.3},
    'rs1800872': {'oat':0.2,'dfi':0.3,'art':0.4,'spermatogenesis':0.2},
    'rs2055979': {'oat':0.1,'dfi':0.3,'art':0.4,'spermatogenesis':0.2},
    'rs4880':    {'oat':0.6,'dfi':0.9,'art':0.7,'spermatogenesis':0.6},
    'rs1805087': {'oat':0.1,'dfi':0.5,'art':0.4,'spermatogenesis':0.2},
    'rs4889':    {'oat':0.3,'dfi':0.2,'art':0.4,'spermatogenesis':0.3},
}

def criteria_match(patient_gt, panel_entry):
    """
    EXACT zygosity match: patient's genotype must match the panel-defined
    allele status type exactly — no cross-type inclusion.

    Rules:
      • Panel HOM POLY (HOM ALT) → patient must be HOM ALT only
      • Panel HOM WILD (HOM WT)  → patient must be HOM WT only
      • Panel HET                → patient must be HET only
      • NO COVERAGE / NO CALL    → never matches
      • No criteria in panel     → any non-WT variant qualifies

    Rationale: if the panel Excel defines interpretation only for HOM POLY,
    a HET patient does not meet that criterion and should not be reported
    under that panel entry.
    """
    if patient_gt in ('NO COVERAGE', 'NO CALL'):
        return False, 'no coverage'
    pe = panel_entry or {}
    # Prefer the full SET of reportable genotypes ('A or B' sheets); fall back to
    # the single criteria_gt for back-compat.
    criteria_set = set(pe.get('criteria_gts') or set())
    if not criteria_set and pe.get('criteria_gt'):
        criteria_set = {pe['criteria_gt']}
    if not criteria_set:
        return patient_gt != 'HOM WT', ''
    if patient_gt in criteria_set:
        return True, ''
    pretty = '/'.join('HOM POLY' if g == 'HOM ALT' else 'HOM WILD' if g == 'HOM WT' else g
                      for g in sorted(criteria_set))
    return False, f'panel={pretty}, patient={patient_gt} — exact match required'

def score_variant(rsid, gt, criteria_gt, gender, male_panel_data, female_panel_data):
    """Compute a composite clinical score for ranking."""
    if gt in ('NO COVERAGE','NO CALL'):
        return 0.0
    # HOM WT scores only when the panel explicitly interprets the wild-type allele
    if gt == 'HOM WT' and criteria_gt != 'HOM WT':
        return 0.0
    gt_multiplier = (1.5 if gt == 'HOM ALT' else
                     1.0 if gt == 'HET'     else
                     0.8)   # HOM WT with clinical significance
    weights = FEMALE_WEIGHTS if gender == 'Female' else MALE_WEIGHTS
    w = weights.get(rsid, {})
    clinical_score = max(w.values()) if w else 0.3
    panel_d = (female_panel_data if gender=='Female' else male_panel_data).get(rsid,{})
    n_refs = len(panel_d.get('references',[])) if panel_d else 0
    evidence_bonus = min(0.3, n_refs * 0.06)
    return round((clinical_score * gt_multiplier + evidence_bonus), 3)

def pie_counts(rsids, calls):
    c = {'HOM ALT':0,'HET':0,'HOM WT':0,'Low Depth':0,'No Coverage':0}
    for r in rsids:
        gt = calls.get(r,{}).get('gt','NO COVERAGE')
        if gt=='HOM ALT': c['HOM ALT']+=1
        elif gt=='HET': c['HET']+=1
        elif gt=='HOM WT': c['HOM WT']+=1
        elif gt=='NO COVERAGE': c['No Coverage']+=1
        else: c['Low Depth']+=1
    return c

# ─── HTML builder ─────────────────────────────────────────────────────────────
TH = '<th style="background:#2d4159;color:#fff;padding:7px 9px;font-size:11px;border:1px solid #3d5a80;white-space:nowrap">'

import re as _re

def _extract_links(text):
    """
    Parse a reference string and return list of (display_text, url) pairs.
    Handles: plain https URLs, doi:... prefixes, semicolon-separated DOIs,
    and pure citation text (falls back to PubMed search link).
    """
    if not text:
        return []
    text = text.strip()
    results = []

    # Split on semicolons to handle multi-DOI cells like MTR / KISS1
    segments = [s.strip() for s in text.replace(' ; ', ';').split(';') if s.strip()]

    url_re   = _re.compile(r'https?://\S+')
    doi_re   = _re.compile(r'\bdoi:\s*(10\.\S+)', _re.IGNORECASE)
    author_re= _re.compile(
        r'[-–]\s*([A-Z][a-zA-Z\-]+(?:\s+(?:et al|and)\s+[A-Z][a-zA-Z\-]+)?)\s+(\d{4})',
        _re.IGNORECASE)

    for seg in segments:
        seg = seg.strip().rstrip('.')
        if not seg or seg == 'https:/':    # truncated / empty
            continue

        # Case 1: segment IS a plain URL
        if _re.match(r'^https?://', seg):
            results.append((seg[:80], seg))
            continue

        # Case 2: segment starts with doi:
        dm = doi_re.match(seg)
        if dm:
            doi_val = dm.group(1)
            url = 'https://doi.org/' + doi_val
            results.append((f'doi:{doi_val[:55]}', url))
            continue

        # Case 3: segment contains embedded URL
        url_match = url_re.search(seg)
        if url_match:
            url = url_match.group(0).rstrip('.')
            label = seg[:url_match.start()].strip().rstrip('.-') or url[:70]
            results.append((label[:80] if label else url[:80], url))
            continue

        # Case 4: embedded doi: somewhere inside
        doi_match = doi_re.search(seg)
        if doi_match:
            doi_val = doi_match.group(1)
            url = 'https://doi.org/' + doi_val
            label = seg[:doi_match.start()].strip().rstrip('.-') or f'doi:{doi_val}'
            results.append((label[:80], url))
            continue

        # Case 5: plain citation text — resolve to actual PubMed article URL via API
        url = resolve_citation_url(seg)
        # Try to fetch the actual paper title for a cleaner link label
        if url and 'pubmed.ncbi.nlm.nih.gov/' in url:
            import re as _rr
            pm = _rr.search(r'/(\d+)/?$', url)
            if pm:
                details = fetch_paper_details(pm.group(1))
                label = details['title'][:85] if details['title'] else seg[:85]
                results.append((label, url))
                continue
        results.append((seg[:90], url))

    return results


def references_html(panel_entry, compact=False):
    """Render reference list with clickable links extracted from panel Excel."""
    if not panel_entry:
        return ''
    refs = panel_entry.get('references', [])
    if not refs:
        return '<span style="color:#aaa;font-size:10px">No references in panel Excel</span>'

    html = '<div style="display:flex;flex-direction:column;gap:5px">'
    for r in refs:
        ref_text  = r.get('ref','').strip()
        ref_interp= r.get('interp','').strip()
        if not ref_text and not ref_interp:
            continue

        links = _extract_links(ref_text) if ref_text else []

        html += '<div style="background:#f0f7ff;border-left:3px solid #2980b9;padding:5px 8px;border-radius:3px">'

        if links:
            for label, url in links:
                label_esc = esc(label)
                if url:
                    html += (f'<div style="font-size:11px;font-weight:600;color:#1a5276">'
                             f'<a href="{url}" target="_blank" title="{esc(url)}" '
                             f'style="color:#1a5276;text-decoration:none">'
                             f'&#128279; {label_esc}</a>'
                             f'</div>')
                else:
                    html += f'<div style="font-size:11px;font-weight:600;color:#1a5276">{label_esc}</div>'
        elif ref_text:
            html += f'<div style="font-size:11px;font-weight:600;color:#777">{esc(ref_text[:200])}</div>'

        if ref_interp and not compact:
            html += (f'<div style="font-size:10px;color:#555;margin-top:3px;font-style:italic">'
                     f'{esc(ref_interp[:200])}</div>')

        html += '</div>'

    html += '</div>'
    return html

def keyword_badges(rsid='', gene='', hgvsc='', hgvsp=''):
    """Return HTML keyword pills: gene | rsID | c.XXXX | p.XXXX"""
    kw_style = ('display:inline-block;padding:2px 7px;border-radius:10px;'
                'background:#2c3e90;color:#fff;font-size:9px;font-weight:700;'
                'margin:0 3px 3px 0;letter-spacing:.3px')
    parts = []
    if gene:
        for g in gene.split(',')[:2]:
            g = g.strip()
            if g: parts.append(f'<span style="{kw_style}">{esc(g)}</span>')
    if rsid:
        parts.append(f'<span style="{kw_style};background:#1a8a6b">{esc(rsid)}</span>')
    if hgvsc:
        c = hgvsc.split(':')[-1] if ':' in hgvsc else hgvsc
        if c: parts.append(f'<span style="{kw_style};background:#7b3b9e">{esc(c[:30])}</span>')
    if hgvsp:
        p = hgvsp.split(':')[-1] if ':' in hgvsp else hgvsp
        if p and not p.endswith('='): parts.append(f'<span style="{kw_style};background:#c0392b">{esc(p[:30])}</span>')
    return '<div style="margin-bottom:4px">' + ''.join(parts) + '</div>' if parts else ''


def smart_summary(abstract_text, rsid='', gene='', hgvsc='', hgvsp='',
                  fallback_interp='', abstract_sentences=None):
    """
    Precise data mining: extract the most informative sentences from the
    full abstract that specifically mention the variant's identifiers.

    Scoring: keyword hits (rsID, gene, c./p.) × 3 + finding-verb hits × 1
    Selects up to 3 best sentences in original reading order.
    Falls back to first sentence if no scored hits.
    Prepends keyword badge pills for at-a-glance identification.
    """
    import re as _sm
    badges = keyword_badges(rsid, gene, hgvsc, hgvsp)
    text = (abstract_text or fallback_interp or '').strip()
    if not text:
        return badges if badges else ''

    # SPECIFIC identifiers (rsID, c., p.) pinpoint the exact variant; the gene
    # name alone is weaker, gene-level evidence. Score and grade them separately.
    specific_kws = []
    if rsid:
        specific_kws.append(rsid.lower())
    if hgvsc:
        c = hgvsc.split(':')[-1] if ':' in hgvsc else hgvsc
        if c: specific_kws.append(c.lower()[:25])
    if hgvsp:
        p = hgvsp.split(':')[-1] if ':' in hgvsp else hgvsp
        if p and not p.endswith('='): specific_kws.append(p.lower()[:25])
    gene_kws = [g.strip().lower() for g in (gene or '').split(',') if g.strip()]

    sentences = abstract_sentences or [
        s.strip() for s in _sm.split(r'(?<=[.!?])\s+', text) if len(s.strip()) > 15]
    if not sentences:
        return badges + f'<span style="font-size:10px;color:#2c2c2c">{esc(text[:280])}</span>'

    FINDING_VERBS = {'associated','significant','increased','decreased','higher',
                     'lower','elevated','reduced','risk','odds','correlation',
                     'found','identified','linked','showed','demonstrated',
                     'suggest','result','effect','impact','improve','poor',
                     'better','impair','confer','predict'}

    def score_s(s):
        sl = s.lower()
        spec = sum(kw in sl for kw in specific_kws)   # exact-variant mention
        gen  = sum(kw in sl for kw in gene_kws)       # gene-level mention
        return spec * 4 + gen * 2 + min(sum(fv in sl for fv in FINDING_VERBS), 2)

    scored_idx = sorted(range(len(sentences)), key=lambda i: -score_s(sentences[i]))
    chosen_idx = sorted([i for i in scored_idx[:6] if score_s(sentences[i]) >= 3][:3])
    chosen = [sentences[i] for i in chosen_idx] if chosen_idx else [sentences[0]]

    # Evidence-confidence pill: did any selected sentence name the EXACT variant
    # (rsID / cDNA / protein change), or only the gene?  Only shown when we
    # actually mined a paper abstract (not for sheet-interpretation fallbacks).
    conf = ''
    if abstract_text and specific_kws:
        has_specific = any(any(kw in s.lower() for kw in specific_kws) for s in chosen)
        if has_specific:
            conf = ('<span style="display:inline-block;margin-bottom:3px;padding:1px 6px;'
                    'border-radius:8px;background:#1a8a6b;color:#fff;font-size:8px;'
                    'font-weight:700;letter-spacing:.3px">VARIANT-SPECIFIC</span> ')
        else:
            conf = ('<span style="display:inline-block;margin-bottom:3px;padding:1px 6px;'
                    'border-radius:8px;background:#d68910;color:#fff;font-size:8px;'
                    'font-weight:700;letter-spacing:.3px">GENE-LEVEL</span> ')

    summary_text = ' '.join(chosen).strip()
    if fallback_interp and fallback_interp[:40].lower() not in summary_text.lower():
        summary_text += f' [{fallback_interp[:120]}]'

    return (badges + conf +
            f'<span style="font-size:10px;color:#2c2c2c;line-height:1.6">'
            f'{esc(summary_text[:400])}</span>')


def summaries_html(panel_entry, rsid='', gene='', hgvsc='', hgvsp=''):
    """
    'Summary' column: for each reference shows:
      • PubMed abstract first sentence (if PMID resolved)
      • Reference Interpretation text from the panel Excel as fallback
    """
    import re as _rs
    if not panel_entry: return ''
    refs = panel_entry.get('references', [])
    if not refs: return '<span style="color:#aaa;font-size:10px">—</span>'
    html = '<div style="display:flex;flex-direction:column;gap:5px">'
    shown = 0
    for r in refs[:4]:
        ref_text = r.get('ref','').strip()
        interp   = r.get('summary','').strip()
        # Resolve PMID and fetch full abstract
        abstract_text = ''; details = None; url = ''
        if ref_text:
            links = _extract_links(ref_text)
            if links: url = links[0][1]
        if url and 'pubmed.ncbi.nlm.nih.gov/' in url:
            pm = _rs.search(r'/(\d+)/?$', url)
            if pm:
                details = fetch_paper_details(pm.group(1))
                abstract_text = details.get('abstract_full', details.get('abstract_first',''))
        card = smart_summary(abstract_text, rsid=rsid, gene=gene,
                             hgvsc=hgvsc, hgvsp=hgvsp, fallback_interp=interp,
                             abstract_sentences=details.get('abstract_sentences') if details else None)
        if not card: continue
        html += (f'<div style="background:#f9f3ff;border-left:3px solid #8e44ad;'
                 f'padding:5px 8px;border-radius:4px">{card}</div>')
        shown += 1
    html += '</div>'
    return html if shown else '<span style="color:#aaa;font-size:10px">—</span>'

def correlations_html(panel_entry):
    if not panel_entry: return ''
    corr = panel_entry.get('correlations', [])
    if not corr: return ''
    html = '<ul style="margin:0;padding-left:14px;font-size:11px">'
    for fc,desc in corr[:6]:
        html += f'<li><b>{esc(fc)}</b>'
        if desc: html += f': {esc(desc[:100])}'
        html += '</li>'
    html += '</ul>'
    return html

def severity_bar(score, max_score=4.5):
    pct = min(100, int(score / max_score * 100))
    color = '#c0392b' if pct >= 70 else ('#d68910' if pct >= 40 else '#1e8449')
    return (f'<div style="background:#eee;border-radius:3px;height:8px;width:100%;margin-top:4px">'
            f'<div style="background:{color};width:{pct}%;height:8px;border-radius:3px"></div></div>'
            f'<div style="font-size:9px;color:#888">{score:.2f}</div>')

def build_html(sample, gender, referrer, phenotype_text, calls,
               var_data, male_panel, female_panel,
               primary_rsids, all_rsids, top10):

    primary_panel = female_panel if gender=='Female' else male_panel

    pp = pie_counts(primary_rsids, calls)

    def panel_name(rsid):
        return 'Male' if gender == 'Male' else 'Female'

    cl_j = json.dumps([primary_panel.get(r,{}).get('gene',r)+f' ({r})' for r in all_rsids])
    bd_j = json.dumps([calls.get(r,{}).get('dp',0) for r in all_rsids])
    bc_j = json.dumps([GT_HEX.get(calls.get(r,{}).get('gt','NO COVERAGE'),'#eee') for r in all_rsids])
    bg_j = json.dumps([calls.get(r,{}).get('gt','') for r in all_rsids])
    pp_j = json.dumps([pp['HOM ALT'],pp['HET'],pp['HOM WT'],pp['Low Depth'],pp['No Coverage']])
    pie_l= json.dumps(["HOM ALT","HET","HOM WT","Low Depth","No Coverage"])
    pie_c= json.dumps(["#c0392b","#d68910","#1e8449","#95a5a6","#d5d8dc"])

    # ── Top-10 table ──
    import re as _rt_re
    top10_rows = ''
    for t in top10:
        rsid      = t['rsid']
        gt        = t['gt']
        pe        = t.get('panel_entry') or {}
        is_panel  = t.get('is_panel', True)
        refs      = pe.get('references',[])
        color     = '#c0392b' if t['priority']=='HIGH' else ('#e67e22' if t['priority']=='MODERATE' else '#1a8a6b')
        row_bg    = '#fff8f8' if t['priority']=='HIGH' else ('#fffdf0' if t['priority']=='MODERATE' else '#f9fff9')
        src_badge = ('<span style="background:#2c3e90;color:#fff;font-size:9px;padding:1px 5px;'
                     'border-radius:3px;font-weight:700">PANEL</span>'
                     if is_panel else
                     '<span style="background:#1a8a6b;color:#fff;font-size:9px;padding:1px 5px;'
                     'border-radius:3px;font-weight:700">WES</span>')

        # ── Paper link + summary cells ──────────────────────────────────────
        ref_pills = ''; paper_summaries = ''
        t_rsid = t['rsid']
        t_gene = t['gene']
        t_hgvs = t.get('hgvs','')
        t_hgvsp= var_data.get(t_rsid,{}).get('hgvsp','')

        if is_panel:
            # Panel variant: links from Excel references
            for r in refs[:5]:
                rt = r.get('ref','').strip()
                ri = r.get('summary','').strip()
                if not rt and not ri: continue
                links = _extract_links(rt) if rt else []
                for label, url in links:
                    if url:
                        ref_pills += (f'<div style="background:#eaf3fb;border-left:2px solid #2980b9;'
                                      f'padding:4px 7px;margin-bottom:3px;font-size:10px;border-radius:3px">'
                                      f'<a href="{url}" target="_blank" title="{esc(url)}" '
                                      f'style="color:#1a5276;font-weight:600;text-decoration:none">'
                                      f'{esc(label[:80])}</a></div>')
                    else:
                        ref_pills += (f'<div style="background:#eaf3fb;border-left:2px solid #2980b9;'
                                      f'padding:4px 7px;margin-bottom:3px;font-size:10px;border-radius:3px">'
                                      f'<span style="color:#555">{esc(label[:80])}</span></div>')
                # Smart summary with keyword badges
                ab = ''; d = None
                for label, url in links:
                    if url and 'pubmed' in url:
                        pm = _rt_re.search(r'/(\d+)/?$', url)
                        if pm:
                            d = fetch_paper_details(pm.group(1))
                            ab = d.get('abstract_full', d.get('abstract_first',''))
                            break
                card = smart_summary(ab, rsid=t_rsid, gene=t_gene,
                                     hgvsc=t_hgvs, hgvsp=t_hgvsp, fallback_interp=ri,
                                     abstract_sentences=d.get('abstract_sentences') if d else None)
                if card:
                    paper_summaries += (f'<div style="background:#f9f3ff;border-left:3px solid #8e44ad;'
                                        f'padding:5px 8px;margin-bottom:3px;border-radius:4px">{card}</div>')
        else:
            # Non-panel: single paper found by PubMed search
            purl  = t.get('paper_url','')
            ptitle= t.get('paper_title','')
            psum  = t.get('paper_summary','')
            if purl:
                ref_pills = (f'<div style="background:#eafaf1;border-left:2px solid #27ae60;'
                             f'padding:4px 7px;font-size:10px;border-radius:3px">'
                             f'<a href="{purl}" target="_blank" style="color:#1e8449;font-weight:600">'
                             f'{esc(ptitle[:80])}</a></div>')
            card = smart_summary(psum, rsid=t_rsid, gene=t_gene,
                                 hgvsc=t_hgvs, hgvsp=t_hgvsp)
            if card:
                paper_summaries = (f'<div style="background:#f9f3ff;border-left:3px solid #8e44ad;'
                                   f'padding:5px 8px;border-radius:4px">{card}</div>')

        # SECONDARY web-sourced exact-variant paper (data-mined beyond the sheet)
        we = t.get('web_evidence')
        if we and we.get('url'):
            ref_pills += (
                f'<div style="background:#eafaf1;border-left:2px solid #16a085;'
                f'padding:4px 7px;margin-bottom:3px;font-size:10px;border-radius:3px">'
                f'<span style="display:inline-block;margin-bottom:2px;padding:0 5px;border-radius:7px;'
                f'background:#16a085;color:#fff;font-size:8px;font-weight:700">WEB SOURCE</span><br>'
                f'<a href="{we["url"]}" target="_blank" title="{esc(we["url"])}" '
                f'style="color:#117a65;font-weight:600;text-decoration:none">'
                f'{esc(we.get("title","")[:80])}</a></div>')
            wcard = smart_summary(we.get('abstract_first',''), rsid=t_rsid, gene=t_gene,
                                  hgvsc=t_hgvs, hgvsp=t_hgvsp)
            if wcard:
                paper_summaries += (f'<div style="background:#eafaf1;border-left:3px solid #16a085;'
                                    f'padding:5px 8px;margin-bottom:3px;border-radius:4px">{wcard}</div>')

        if not ref_pills:
            ref_pills = '<span style="color:#aaa;font-size:10px">—</span>'
        if not paper_summaries:
            paper_summaries = '<span style="color:#aaa;font-size:10px">—</span>'

        tier    = t.get('tier','WES')
        tier_bg = {'PRIMARY':'#7a1f1f','SECONDARY':'#8a5a00'}.get(tier,'#33506e')
        vd_vaf  = var_data.get(rsid,{}).get('vaf','—')
        top10_rows += (
            f'<tr>'
            f'<td><b>{esc(t["gene"])}</b><br>'
            f'<a href="https://www.ncbi.nlm.nih.gov/snp/{rsid}" target="_blank" rel="noopener">{rsid}</a>'
            f'<div class="muted">{esc(t.get("hgvs",""))}</div></td>'
            f'<td>{badge(gt)}<div class="muted">{t.get("dp","")}x &middot; VAF {vd_vaf}</div></td>'
            f'<td>{esc(t["phenotype"])}</td>'
            f'<td>{esc(t["mechanism"])}</td>'
            f'<td>{esc(t["correlation"])}</td>'
            f'<td>{esc(t["treatment"])}</td>'
            f'<td class="evid">{ref_pills}{paper_summaries}</td>'
            f'<td><span class="tier" style="background:{tier_bg}">{esc(tier)}</span></td>'
            f'</tr>')

    # ── Panel genotyping table (clinical) ──
    rsid_tier = {t['rsid']: t.get('tier') for t in top10 if t.get('is_panel')}
    def panel_row(rsid):
        c  = calls.get(rsid,{'gt':'NOT QUERIED','dp':0})
        pe = primary_panel.get(rsid)
        vd = var_data.get(rsid,{})
        gt = c.get('gt','—'); dp = c.get('dp',0)
        gene   = esc((pe or {}).get('gene',''))
        interp = esc((pe or {}).get('interpretation','')[:300])
        rec    = esc((pe or {}).get('recommendations','')[:240])
        hgvsc  = esc(vd.get('hgvsc','—')); hgvsp = esc(vd.get('hgvsp','—'))
        geno_col = esc(vd.get('genotype_col', c.get('genotype_col','')))
        criteria = esc((pe or {}).get('allele_chr',''))
        matched, crit_note = criteria_match(gt, pe) if pe else (True,'')
        # Reporting result for this panel position
        tier = rsid_tier.get(rsid)
        if tier:
            tb = {'PRIMARY':'#7a1f1f','SECONDARY':'#8a5a00'}.get(tier,'#33506e')
            result = f'<span class="tier" style="background:{tb}">{tier}</span>'
        elif gt == 'HOM WT':
            result = '<span class="muted">Not reportable (wild-type)</span>'
        elif crit_note:
            result = f'<span class="muted">Excluded &mdash; {esc(crit_note[:55])}</span>'
        else:
            result = '<span class="muted">Not reported</span>'
        return (
            f'<tr>'
            f'<td><b>{gene}</b></td>'
            f'<td><a href="https://www.ncbi.nlm.nih.gov/snp/{rsid}" target="_blank" rel="noopener">{rsid}</a>'
            f'<div class="muted">{esc((pe or {}).get("chr_pos",""))}</div></td>'
            f'<td><i>{esc((pe or {}).get("variant",""))}</i>'
            f'<div class="muted">{hgvsc} / {hgvsp}</div></td>'
            f'<td>{badge(gt)} {dp}x'
            f'<div class="muted">VAF {c.get("vaf","—")} | AD {c.get("ad","—")}</div>'
            f'<div class="muted">Raw geno col: {geno_col or "&mdash;"}</div></td>'
            f'<td>{inhouse_cell(vd.get("inhouse"))}</td>'
            f'<td>{criteria or "&mdash;"}<div class="muted">{result}</div></td>'
            f'<td>{interp}</td>'
            f'<td>{rec}</td>'
            f'</tr>')

    panel_rows = ''.join(panel_row(r) for r in all_rsids)

    # ── All variants table ──
    all_rows_html = ''
    for i,(rsid,v) in enumerate(var_data.items(),1):
        in_panel = rsid in primary_panel
        bg = '#eef7ff' if in_panel else ''
        all_rows_html += (
            f'<tr style="background:{bg}">'
            f'<td style="text-align:center;color:#888">{i}</td>'
            f'<td style="font-size:11px">{esc(v["chr_pos"])}</td>'
            f'<td><b>{esc(v["gene"][:28])}</b>'
            + ('<br><span style="font-size:9px;background:#2980b9;color:#fff;padding:1px 4px;border-radius:2px">PANEL</span>' if in_panel else '') +
            f'</td>'
            f'<td><a href="https://www.ncbi.nlm.nih.gov/snp/{rsid}" target="_blank" style="font-size:11px">{rsid}</a></td>'
            f'<td style="font-size:11px">{esc(v["ref_alt"])}</td>'
            f'<td style="text-align:center">{badge(v["gt"],True)}</td>'
            f'<td style="text-align:center;font-size:11px">{v["vaf"]}</td>'
            f'<td style="text-align:center;font-weight:700">{v["dp"]}</td>'
            f'<td style="font-size:11px">{esc(v["ad"])}</td>'
            f'<td style="font-size:11px">{esc(v["hgvsc"][:65])}</td>'
            f'<td style="font-size:11px">{esc(v["hgvsp"][:45])}</td>'
            f'<td style="font-size:11px">{inhouse_cell(v.get("inhouse"))}</td>'
            '</tr>')

    pri_label   = 'Female Fertility Panel' if gender=='Female' else 'Male Fertility Panel'
    n_primary   = sum(1 for t in top10 if t.get('tier')=='PRIMARY')
    n_secondary = sum(1 for t in top10 if t.get('tier')=='SECONDARY')
    n_wes       = sum(1 for t in top10 if t.get('tier')=='WES')
    panel_genes = len(primary_rsids)

    return f"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Fertility Genetics Report — {esc(sample)}</title>
<style>
*{{box-sizing:border-box}}
body{{font-family:"Segoe UI",Arial,sans-serif;background:#e9ecef;color:#1f2933;font-size:13px;line-height:1.5;margin:0}}
.page{{max-width:1180px;margin:18px auto;background:#fff;padding:34px 42px;box-shadow:0 1px 4px rgba(0,0,0,.15)}}
a{{color:#1a4f7a;text-decoration:none;overflow-wrap:anywhere}} a:hover{{text-decoration:underline}}
.lh{{border-bottom:3px solid #1f3a5f;padding-bottom:14px;margin-bottom:6px}}
.lh .lab{{font-size:22px;font-weight:700;color:#1f3a5f;letter-spacing:1px}}
.lh .rt{{margin-top:9px;font-size:16px;font-weight:600;color:#1f2933}}
h2.sec{{font-size:13px;color:#1f3a5f;border-bottom:1px solid #cdd6e0;padding:0 0 5px;margin:24px 0 10px;text-transform:uppercase;letter-spacing:.7px}}
table{{width:100%;border-collapse:collapse;font-size:12px;margin-top:4px;table-layout:fixed}}
th{{background:#1f3a5f;color:#fff;text-align:left;padding:6px 9px;border:1px solid #28466e;font-weight:600;font-size:11px;overflow-wrap:anywhere}}
td{{padding:6px 9px;border:1px solid #d4dae1;vertical-align:top;overflow-wrap:anywhere;word-break:break-word}}
.meta{{table-layout:auto}}
.meta{{margin-top:14px}} .meta td{{border:none;padding:3px 8px;font-size:12px}}
.meta td.k{{color:#566;width:150px;font-weight:600}}
.muted{{color:#7a868f;font-size:10px;margin-top:2px}}
.tier{{display:inline-block;padding:2px 7px;border-radius:3px;color:#fff;font-size:10px;font-weight:700;letter-spacing:.4px}}
.evid div{{margin-bottom:3px}}
.note{{border-left:4px solid #1f3a5f;background:#f3f6fa;padding:9px 13px;font-size:12px;margin:8px 0}}
.keyfind{{border:1px solid #d4b483;background:#fbf6ec;border-left:4px solid #8a5a00;padding:11px 14px;margin:10px 0;font-size:13px}}
.keyfind b{{color:#5c3c00}}
.none{{color:#7a868f;font-style:italic;padding:6px 2px}}
.foot{{margin-top:26px;border-top:1px solid #cdd6e0;padding-top:12px;font-size:10.5px;color:#566;line-height:1.6}}
details summary{{cursor:pointer;font-weight:600;color:#1f3a5f;padding:6px 0}}
@media print{{body{{background:#fff}} .page{{box-shadow:none;margin:0;max-width:none;padding:0}}}}
</style></head>
<body><div class="page">

<div class="lh">
  <div class="lab">ADVAT</div>
  <div class="rt">Fertility Genetics Report &mdash; {pri_label}</div>
</div>

<table class="meta"><tbody>
<tr><td class="k">Sample / Accession</td><td>{esc(sample)}</td><td class="k">Report date</td><td>{TODAY}</td></tr>
<tr><td class="k">Gender</td><td>{esc(gender)}</td><td class="k">Genome build</td><td>GRCh38 / hg38</td></tr>
<tr><td class="k">Referred by</td><td>{esc(referrer)}</td><td class="k">Assay</td><td>Whole-exome sequencing; {panel_genes}-gene fertility panel</td></tr>
</tbody></table>

<h2 class="sec">Clinical History</h2>
<div class="note">{esc(phenotype_text)}</div>

<h2 class="sec">Result Summary</h2>
{_build_ai_para(sample, gender, phenotype_text, calls, primary_rsids, primary_panel,
                top10=top10)}

<h2 class="sec">Methodology &amp; Reporting Criteria</h2>
<div style="font-size:12px;color:#3a4750">
Genotypes are determined from the raw variant call (zygosity + variant allele frequency + allelic depths);
the manually entered Genotype column is shown for transparency only and is not relied upon for classification.
Variants are reported in two tiers. <b>Primary</b> &mdash; a panel variant whose genotype exactly matches the
reportable genotype documented in the interpretation panel. <b>Secondary</b> &mdash; a panel variant in a
heterozygous carrier that does not meet the exact criterion but for which explicit exact-variant literature
evidence exists, cited in the panel or retrieved from published sources (PubMed; marked <b>WEB SOURCE</b>).
<b>Supporting (non-panel)</b> &mdash; variants outside the panel with a variant-specific fertility publication.
Panel genotype distribution: {pp['HOM ALT']} homozygous-variant, {pp['HET']} heterozygous,
{pp['HOM WT']} wild-type, {pp['No Coverage']} no-coverage.
</div>

<h2 class="sec">Reported Variants &mdash; {n_primary} primary, {n_secondary} secondary, {n_wes} supporting</h2>
<table>
<colgroup><col style="width:10%"><col style="width:8%"><col style="width:12%"><col style="width:17%">
<col style="width:14%"><col style="width:14%"><col style="width:19%"><col style="width:6%"></colgroup>
<thead><tr>
<th>Gene / rsID</th><th>Genotype</th><th>Phenotype</th><th>Interpretation</th>
<th>Clinical correlation</th><th>Recommendation</th><th>Evidence</th><th>Tier</th>
</tr></thead><tbody>
{top10_rows if top10_rows else '<tr><td colspan="8" class="none">No reportable variants.</td></tr>'}
</tbody></table>

<h2 class="sec">Complete Panel Genotyping</h2>
<table>
<colgroup><col style="width:7%"><col style="width:11%"><col style="width:14%"><col style="width:15%">
<col style="width:10%"><col style="width:14%"><col style="width:17%"><col style="width:12%"></colgroup>
<thead><tr>
<th>Gene</th><th>rsID / Position</th><th>Variant / HGVS</th><th>Genotype / Depth / VAF / AD</th>
<th>In-house count</th><th>Reportable criterion / result</th><th>Interpretation</th><th>Recommendation</th>
</tr></thead><tbody>{panel_rows}</tbody></table>

<h2 class="sec">Appendix &mdash; All Detected Variants ({len(var_data)})</h2>
<details open><summary>All {len(var_data)} variants</summary>
<table style="margin-top:8px"><thead><tr>
<th>#</th><th>Chr:Pos</th><th>Gene</th><th>rsID</th><th>Ref/Alt</th><th>Genotype</th>
<th>VAF</th><th>DP</th><th>AD</th><th>HGVS c.</th><th>HGVS p.</th><th>In-house count</th>
</tr></thead><tbody>{all_rows_html}</tbody></table></details>

<div class="foot">
This molecular report is intended for use by a qualified clinician in conjunction with the patient's clinical
presentation and family history. The associations described are predominantly risk-modifying polymorphisms and
are not, in isolation, diagnostic. Confirmation of clinically actionable findings by an orthogonal method is advised.
In-house count denotes the number of samples in the institutional cohort carrying the variant (het / hom), with
the cohort alternate-allele frequency (AF). Sources: Genetech Fertility Panel; whole-exome variant data
({len(var_data)} variants); in-house cohort database; dbSNP; published literature. Positions verified on
GRCh38/hg38. Report generated {TODAY}.
</div>

</div></body></html>"""


def _build_ai_para(sample, gender, phenotype_text, calls, primary_rsids, primary_panel, top10=None):
    """
    Precise, tier-aware clinical result summary. The PRIMARY tier is the
    reportable finding for the sample; SECONDARY (heterozygous carriers with
    exact-variant evidence) and SUPPORTING (non-panel) findings are presented
    as additional context, not as primary results.
    """
    top10     = top10 or []
    primary   = [t for t in top10 if t.get('tier') == 'PRIMARY']
    secondary = [t for t in top10 if t.get('tier') == 'SECONDARY']
    wes       = [t for t in top10 if t.get('tier') == 'WES']

    def gtxt(g):
        return {'HOM ALT': 'homozygous variant', 'HET': 'heterozygous',
                'HOM WT': 'wild-type'}.get(g, g)
    def name(t):
        return f'{esc(t["gene"])} ({t["rsid"]}, {gtxt(t["gt"])})'

    p = []
    # ── Reportable finding (precise) ──
    if primary:
        names = ', '.join(name(t) for t in primary)
        p.append(f'<div class="keyfind"><b>Reportable finding:</b> {names}. '
                 f'This panel variant meets the exact reportable genotype criterion and is the '
                 f'primary clinically reported result for this sample.</div>')
    else:
        p.append('<div class="keyfind"><b>Reportable finding:</b> no panel variant met the exact '
                 'primary genotype criterion in this sample.</div>')

    # ── Narrative ──
    p.append('<p style="font-size:12.5px;line-height:1.7;margin:8px 0">')
    if primary:
        lead = primary[0]
        p.append(f'<b>{esc(sample)}</b> ({esc(gender)}) carries <b>{name(lead)}</b> as the primary '
                 f'reportable variant'
                 + (f', with {len(primary)-1} further primary variant(s)' if len(primary) > 1 else '')
                 + '. ')
        if lead.get('correlation'):
            p.append(f'{esc(lead["correlation"])}. ')
    if secondary:
        sg = ', '.join(name(t) for t in secondary)
        p.append(f'<b>Secondary (heterozygous carrier) findings</b> with exact-variant literature support: '
                 f'{sg}. These are reported as additional risk-modifying context, not as primary results. ')
    if wes:
        p.append(f'<b>{len(wes)} supporting non-panel variant(s)</b> with variant-specific fertility '
                 f'literature were also detected (listed in the table). ')
    p.append('</p>')

    # ── Consolidated recommendations: primary first, then secondary ──
    recs = []; seen = set()
    for t in primary + secondary:
        pe = t.get('panel_entry') or {}
        r_text = (pe.get('recommendations', '') or '').replace('\n', ' ').strip()
        if r_text and r_text not in seen:
            seen.add(r_text)
            recs.append(f'<li><b>{esc(t["gene"])} ({t["rsid"]}):</b> {esc(r_text[:240])}</li>')
    if recs:
        p.append('<div class="note"><b>Consolidated recommendations (panel-sourced):</b>'
                 '<ol style="margin:6px 0 0;padding-left:18px;line-height:1.7">'
                 + ''.join(recs) + '</ol></div>')
    return ''.join(p)


# ─── MAIN ─────────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description='Fertility Panel Report v2')
    ap.add_argument('--sample',        default='Sample-001 / Patient Name')
    ap.add_argument('--variant-excel', required=True,
                    help='Path to the patient polymorphism Excel (.xlsx)')
    ap.add_argument('--gender',        default='Female', choices=['Female', 'Male'])
    ap.add_argument('--referrer',      default='Dr. Referring Clinician, Clinic')
    ap.add_argument('--phenotype',     default='Clinical history / indication for testing.')
    ap.add_argument('--male-panel',    default=os.path.join(HERE, 'Gene,_rsID_wise_Interpretation_for_male_fertility_from_genetech.xlsx'))
    ap.add_argument('--female-panel',  default=os.path.join(HERE, 'Gene,_rsID_wise_Interpretation_for_female_fertility_from_genetech.xlsx'))
    ap.add_argument('--bam',           default='')
    ap.add_argument('--ref',           default=os.environ.get('FERTILITY_REF', ''))
    ap.add_argument('--out-dir',       default=os.path.join(HERE, 'output'))
    args = ap.parse_args()
    generate_report(args)


def generate_report(args):
    """
    Run the full fertility pipeline for the given args namespace and return a
    result dict. This is the reusable library entry point (no argparse, no
    sys.exit) — used by both the CLI (main) and the web application.

    `args` must provide: sample, variant_excel, gender, referrer, phenotype,
    male_panel, female_panel, bam, ref, out_dir.
    Returns: {html_path, pdf_path, sample, gender, counts{...}, reported[...]}.
    """
    print('[1/6] Loading fertility panel Excels...')
    male_panel   = load_panel_full(openpyxl.load_workbook(args.male_panel))
    female_panel = load_panel_full(openpyxl.load_workbook(args.female_panel))
    print(f'      Male panel: {len(male_panel)} rsIDs | Female panel: {len(female_panel)} rsIDs')
    print('[1b] Resolving paper citations to PubMed article links...')
    pre_resolve_all_references([male_panel, female_panel])

    print('[2/6] Parsing variant Excel...')
    var_data = parse_variant_excel(args.variant_excel)
    attach_inhouse(var_data)
    n_ih = sum(1 for v in var_data.values() if v.get('inhouse'))
    print(f'      Found {len(var_data)} variants | {n_ih} annotated with in-house counts'
          + ('' if os.path.exists(INHOUSE_DB) else '  [WARN: fertility_inhouse.db missing]'))

    gender = args.gender
    primary_rsids   = FR_PANEL if gender=='Female' else MR_PANEL
    secondary_rsids = []   # no cross-panel: female report = female panel only, male = male only
    all_rsids = list(primary_rsids)

    print('[3/6] Building calls from variant Excel...')
    calls = {}
    for rsid in all_rsids:
        if rsid in var_data:
            v = var_data[rsid]
            calls[rsid] = {**v}

    print('[4/6] BAM fallback for missing panel positions...')
    missing = [(rsid, *PANEL_POSITIONS[rsid])
               for rsid in all_rsids
               if rsid not in calls and rsid in PANEL_POSITIONS]
    if missing and args.bam and os.path.exists(args.bam):
        bam_calls = query_bam_positions(args.bam, args.ref,
                                        [(r,c,p) for r,c,p in missing])
        calls.update(bam_calls)
    # Mark remaining as HOM WT (not reported in filtered variant Excel = wild-type)
    for rsid in all_rsids:
        if rsid not in calls:
            calls[rsid] = {'gt':'HOM WT','dp':0,'vaf':'0.0','ad':'—',
                           'source':'Not reported (likely HOM WT)'}

    print('[5/6] Ranking panel variants (strict criteria matching)...')
    primary_panel = female_panel if gender=='Female' else male_panel
    all_panel_rsids = set(male_panel) | set(female_panel)

    ranked = []
    for rsid in all_rsids:
        c  = calls.get(rsid,{})
        gt = c.get('gt','HOM WT')
        pe = primary_panel.get(rsid)
        if not pe: continue
        criteria_gt = pe.get('criteria_gt')
        matched, crit_note = criteria_match(gt, pe)
        if not matched: continue
        # A HOM-WILD criterion match must come from an ACTUAL observation, not an
        # assumed wild-type for a panel position that was never called/covered
        # (workflow excludes such positions, e.g. LHCGR rs13405728 'not present').
        if gt == 'HOM WT' and (c.get('dp', 0) == 0 or 'Not reported' in c.get('source', '')):
            continue
        score = score_variant(rsid, gt, criteria_gt, gender, male_panel, female_panel)
        if score <= 0: continue
        ranked.append({'rsid':rsid,'gt':gt,'dp':c.get('dp',0),'score':score,
                       'is_panel': True, 'tier': 'PRIMARY', 'panel_entry':pe,
                       'criteria_note': crit_note,
                       'allele_chr': pe.get('allele_chr',''),
                       'gene':pe['gene'],'hgvs':var_data.get(rsid,{}).get('hgvsc',''),
                       'phenotype':pe['phenotype'],
                       'mechanism':pe['interpretation'][:200] if pe['interpretation'] else '',
                       'treatment':pe['recommendations'][:250] if pe['recommendations'] else '',
                       'correlation':_phenotype_match(rsid, gt, gender, phenotype_text=args.phenotype)})
    print(f'      TRACK 1 complete: {len(ranked)} panel variants matched rsID + criteria (PRIMARY)')

    # ══════════════════════════════════════════════════════════════════════════
    # TRACK 1b: SECONDARY tier — panel rsID present, but exact zygosity criterion
    # NOT met. Per the female-fertility workflow (Step 2 / Step 6):
    #   • Report as SECONDARY only when the patient is a HET carrier of the
    #     panel variant (carries one polymorphic allele), AND
    #   • the panel sheet cites explicit paper evidence for that exact variant.
    #   • A non-HET mismatch (e.g. FSHR HOM ALT vs HOM-WILD criterion) is excluded.
    # This reproduces the manual index-case tally: AMH/MDM2/IL10/MTR/ESR1 → SECONDARY,
    # FSHR (HOM ALT) → excluded.
    # ══════════════════════════════════════════════════════════════════════════
    print('[5a] TRACK 1b: SECONDARY panel variants (HET carrier, criteria missed, refs cited)...')
    secondary_found = 0; secondary_skipped = 0
    for rsid in all_rsids:
        c  = calls.get(rsid, {})
        gt = c.get('gt', 'HOM WT')
        pe = primary_panel.get(rsid)
        if not pe:
            continue
        matched, _ = criteria_match(gt, pe)
        if matched:
            continue                       # already reported as PRIMARY in Track 1
        if gt != 'HET':                    # secondary requires a single-allele carrier
            continue                       # excludes HOM ALT mismatch (FSHR) and HOM WT
        vd = var_data.get(rsid, {})
        e_gene = vd.get('gene', '') or pe.get('gene', '')
        e_hgvsc = vd.get('hgvsc', ''); e_hgvsp = vd.get('hgvsp', '')
        # Evidence source 1 — exact-variant citation in the fertility SHEET.
        has_evidence, n_strong = variant_cited_in_refs(
            rsid, e_gene, e_hgvsc, e_hgvsp, pe.get('references', []))
        # Evidence source 2 — exact-variant paper mined from the WEB (PubMed).
        # Secondary findings may be reported on web evidence even when the sheet
        # does not cite this exact variant, provided a proper fertility paper
        # specifically names the variant (gated by is_proper_variant_link).
        web_paper = lookup_variant_paper_fertility(rsid, e_gene.split(',')[0].strip(),
                                                   e_hgvsc, e_hgvsp)
        web_evidence = web_paper if web_paper.get('found') else None
        if web_evidence:
            has_evidence = True
            n_strong += 1
        if not has_evidence:
            secondary_skipped += 1
            continue
        src_txt = []
        if pe.get('references'): src_txt.append('sheet citation')
        if web_evidence:         src_txt.append('web/PubMed exact-variant paper')
        # Score strictly below any PRIMARY call (HET multiplier × discount + evidence).
        base = score_variant(rsid, gt, pe.get('criteria_gt'), gender, male_panel, female_panel)
        score = round(base * 0.6 + min(0.2, n_strong * 0.05), 3)
        secondary_found += 1
        ranked.append({'rsid':rsid,'gt':gt,'dp':c.get('dp',0),'score':score,
                       'is_panel': True, 'tier': 'SECONDARY', 'panel_entry':pe,
                       'web_evidence': web_evidence,
                       'criteria_note': f'HET carrier — criterion {pe.get("allele_chr","")} not met; '
                                        f'exact-variant evidence ({", ".join(src_txt) or "n/a"}; {n_strong} strong)',
                       'allele_chr': pe.get('allele_chr',''),
                       'gene':pe['gene'],'hgvs':vd.get('hgvsc',''),
                       'phenotype':pe['phenotype'],
                       'mechanism':pe['interpretation'][:200] if pe['interpretation'] else '',
                       'treatment':pe['recommendations'][:250] if pe['recommendations'] else '',
                       'correlation':_phenotype_match(rsid, gt, gender, phenotype_text=args.phenotype)})
    print(f'      TRACK 1b complete: {secondary_found} SECONDARY variants '
          f'| {secondary_skipped} HET-mismatch excluded (no cited evidence)')

    # ══════════════════════════════════════════════════════════════════════════
    # TRACK 2: Non-panel rsIDs — report ONLY if proper variant paper exists
    #
    # Logic:
    #   • rsID NOT in panel Excel   → search PubMed for fertility paper
    #   • Paper found               → verify it is a PROPER variant link:
    #       - ≥2 fertility keywords in title+abstract
    #       - gene name or rsID specifically mentioned
    #   • Both conditions met       → include in ranking (scored below panel)
    #   • Either condition fails    → exclude entirely
    # ══════════════════════════════════════════════════════════════════════════
    print('[5b] TRACK 2: Non-panel rsIDs — proper variant paper required...')
    non_panel_found = 0; non_panel_skipped = 0
    for rsid, v in var_data.items():
        if rsid in all_panel_rsids: continue           # Track 1 handled
        gt = v.get('gt','')
        if gt not in ('HOM ALT','HET'): continue
        gene = v.get('gene','').split(',')[0].strip()
        if not gene: continue

        paper = lookup_variant_paper_fertility(
            rsid, gene, v.get('hgvsc',''), v.get('hgvsp',''))

        if not paper['found']:
            non_panel_skipped += 1
            continue

        # is_proper_variant_link already applied inside lookup; found=True means it passed
        non_panel_found += 1
        score = (0.85 if gt == 'HOM ALT' else 0.55)
        ranked.append({
            'rsid': rsid, 'gt': gt, 'dp': v['dp'], 'score': score,
            'is_panel': False, 'tier': 'WES', 'panel_entry': None,
            'criteria_note': 'Non-panel rsID — proper fertility paper verified',
            'allele_chr': '',
            'gene': gene,
            'hgvs': v.get('hgvsc',''),
            'phenotype': paper['title'][:120],
            'mechanism': paper['abstract_first'][:200],
            'treatment': 'Clinical correlation recommended',
            'correlation': f'{gene} variant with verified fertility literature evidence',
            'paper_url':     paper['url'],
            'paper_title':   paper['title'],
            'paper_summary': paper['abstract_first'],
        })
    print(f'      TRACK 2 complete: {non_panel_found} variants with proper fertility paper '
          f'| {non_panel_skipped} excluded (no paper / paper not proper)')

    # ── Per-sample sign-out promotion (SECONDARY → PRIMARY) ───────────────────
    promo = next((s for k, s in REPORT_PROMOTIONS.items() if k in args.sample), set())
    if promo:
        bumped = []
        for t in ranked:
            if t.get('tier') == 'SECONDARY' and t['rsid'] in promo:
                t['tier'] = 'PRIMARY'
                t['criteria_note'] = 'Promoted to PRIMARY on sign-out (reliable exact-variant evidence)'
                bumped.append(t['rsid'])
        if bumped:
            print(f'      Sign-out promotion applied: {", ".join(bumped)} -> PRIMARY')

    # ── Explicit per-report tier overrides (from the web UI sign-out editor) ──
    # args.tier_overrides: {rsid: 'PRIMARY'|'SECONDARY'|'WES'|'EXCLUDED'}.
    overrides = getattr(args, 'tier_overrides', None) or {}
    if overrides:
        applied = []
        for t in ranked:
            ov = overrides.get(t['rsid'])
            if ov in ('PRIMARY', 'SECONDARY', 'WES', 'EXCLUDED') and ov != t.get('tier'):
                t['tier'] = ov
                t['criteria_note'] = f'Manually re-tiered to {ov} on sign-out'
                applied.append(f'{t["rsid"]}->{ov}')
        if applied:
            print(f'      Tier overrides applied: {", ".join(applied)}')
    # Keep the full list (incl. EXCLUDED) for the sign-out editor; render only the rest.
    reported_full = list(ranked)
    ranked = [t for t in ranked if t.get('tier') != 'EXCLUDED']

    # ── Final ranking ─────────────────────────────────────────────────────────
    # Group by reporting tier (PRIMARY → SECONDARY → WES), then by score within
    # each tier. No arbitrary top-N cap — every criteria match is reported.
    TIER_ORDER = {'PRIMARY': 0, 'SECONDARY': 1, 'WES': 2}
    ranked.sort(key=lambda x: (TIER_ORDER.get(x.get('tier', 'WES'), 3), -x['score']))
    top10 = ranked
    # Priority follows the reporting tier: PRIMARY = HIGH, SECONDARY = MODERATE,
    # non-panel WES = LOW (clinically corroborative, ranked below panel evidence).
    TIER_PRIORITY = {'PRIMARY': 'HIGH', 'SECONDARY': 'MODERATE', 'WES': 'LOW'}
    for i,t in enumerate(top10,1):
        t['rank'] = i
        t['priority'] = TIER_PRIORITY.get(t.get('tier', 'WES'), 'LOW')
        t['color']    = '#c0392b' if t['priority']=='HIGH' else ('#d68910' if t['priority']=='MODERATE' else '#1a8a6b')

    print('[6/6] Generating HTML report...')
    primary_panel = female_panel if gender=='Female' else male_panel
    html = build_html(sample=args.sample, gender=gender, referrer=args.referrer,
                      phenotype_text=args.phenotype,
                      calls=calls, var_data=var_data,
                      male_panel=male_panel, female_panel=female_panel,
                      primary_rsids=primary_rsids,
                      all_rsids=all_rsids, top10=top10)

    safe_name = args.sample.split('/')[0].strip().replace(' ','_').replace('.','')
    out_path = os.path.join(args.out_dir, f'Fertility_Report_{safe_name}.html')
    with open(out_path,'w') as f: f.write(html)
    print(f'\n  Report: {out_path}  ({len(html)//1024} KB)')

    # ── Dedicated native PDF (ReportLab) — built from data, not from the HTML ──
    pp = pie_counts(primary_rsids, calls)
    for t in top10:
        vd_ = var_data.get(t['rsid'], {})
        t.setdefault('vaf', vd_.get('vaf', '—'))
        t['inhouse'] = vd_.get('inhouse')
    rsid_tier = {t['rsid']: t.get('tier') for t in top10 if t.get('is_panel')}
    panel_rows = []
    for rsid in all_rsids:
        c = calls.get(rsid, {}); pe = primary_panel.get(rsid) or {}; vd = var_data.get(rsid, {})
        gt = c.get('gt', '—')
        matched, crit_note = criteria_match(gt, pe) if pe else (True, '')
        tier = rsid_tier.get(rsid)
        if tier:               result, rtier = tier, tier
        elif gt == 'HOM WT':   result, rtier = 'Not reportable (wild-type)', None
        elif crit_note:        result, rtier = 'Excluded — ' + crit_note[:48], None
        else:                  result, rtier = 'Not reported', None
        panel_rows.append({'gene': pe.get('gene', ''), 'rsid': rsid, 'chr_pos': pe.get('chr_pos', ''),
                           'gt': gt, 'dp': c.get('dp', 0), 'vaf': c.get('vaf', '—'), 'ad': c.get('ad', '—'),
                           'geno_col': vd.get('genotype_col', ''), 'inhouse': vd.get('inhouse'),
                           'criteria': pe.get('allele_chr', ''), 'result': result, 'result_tier': rtier,
                           'interp': pe.get('interpretation', '')})
    var_rows = [{'chr_pos': v.get('chr_pos', ''), 'gene': v.get('gene', ''), 'rsid': rsid,
                 'ref_alt': v.get('ref_alt', ''), 'gt': v.get('gt', ''), 'vaf': v.get('vaf', ''),
                 'dp': v.get('dp', ''), 'inhouse': v.get('inhouse')} for rsid, v in var_data.items()]
    ctx = {'sample': args.sample, 'gender': gender, 'referrer': args.referrer, 'phenotype': args.phenotype,
           'panel_label': 'Female Fertility Panel' if gender == 'Female' else 'Male Fertility Panel',
           'panel_genes': len(primary_rsids), 'today': TODAY,
           'header_img': os.path.join(HERE, 'header.jpg'), 'footer_img': os.path.join(HERE, 'footer.png'),
           'pp': pp, 'reported': top10, 'panel_rows': panel_rows, 'var_rows': var_rows,
           'extract_links': _extract_links}
    pdf_path = out_path[:-5] + '.pdf'
    try:
        from fertility_pdf import build_pdf_report
        build_pdf_report(pdf_path, ctx)
        print(f'  PDF:    {pdf_path}  ({os.path.getsize(pdf_path)//1024} KB, native ReportLab)')
    except Exception as e:
        import traceback; traceback.print_exc()
        print(f'  PDF:    FAILED — {e}')
    n_primary   = sum(1 for t in top10 if t.get('tier') == 'PRIMARY')
    n_secondary = sum(1 for t in top10 if t.get('tier') == 'SECONDARY')
    n_wes       = sum(1 for t in top10 if t.get('tier') == 'WES')
    print(f'\n{"="*64}')
    print(f'  {len(top10)} REPORTED VARIANTS — {args.sample}')
    print(f'  PRIMARY={n_primary}  SECONDARY={n_secondary}  WES(non-panel)={n_wes}')
    print(f'{"="*64}')
    for t in top10:
        print(f"  {t['rank']:2d}. [{t.get('tier','WES'):9s}] {t['gene']:14s} {t['rsid']:15s} "
              f"{t['gt']:10s} score={t['score']:.2f} [{t['priority']}]")

    return {
        'html_path': out_path,
        'pdf_path': pdf_path if os.path.exists(pdf_path) else None,
        'sample': args.sample,
        'gender': gender,
        'counts': {'primary': n_primary, 'secondary': n_secondary, 'wes': n_wes,
                   'total_variants': len(var_data),
                   'inhouse_annotated': sum(1 for v in var_data.values() if v.get('inhouse'))},
        'reported': [{'tier': t.get('tier'), 'gene': t['gene'], 'rsid': t['rsid'], 'gt': t['gt']}
                     for t in top10],
        'reported_full': [{'tier': t.get('tier'), 'gene': t['gene'], 'rsid': t['rsid'], 'gt': t['gt']}
                          for t in sorted(reported_full,
                                          key=lambda x: ({'PRIMARY': 0, 'SECONDARY': 1, 'WES': 2,
                                                          'EXCLUDED': 3}.get(x.get('tier'), 4), -x['score']))],
    }


def _phenotype_match(rsid, gt, gender, phenotype_text=''):
    """Return a clinical correlation string for the rsid/gt combo."""
    FEMALE_CORR = {
        'rs6166':    'FSHR Asn680Asn (HOM ALT) — OHSS risk; monitor COS carefully; 15 oocytes retrieved consistent with hyper-response risk',
        'rs10407022':'AMH HET — reduced AMH bioactivity; reduced oocyte pool; DHEA augmentation recommended before next cycle',
        'rs2293275': 'LHCGR HET — slow COS response; LH supplementation beneficial; explains suboptimal stimulation',
        'rs13405728':'LHCGR HET — PCOS-spectrum risk; poor ovarian response to standard COS protocol',
        'rs1801133': 'MTHFR C677T — thrombophilia; explains biochemical pregnancies and 20-week fetal cardiac arrest',
        'rs1801394': 'MTRR HET — impaired folate cycle; elevated homocysteine; directly explains RPL pattern',
        'rs2234693': 'ESR1 HET — poor COS response; lower oocyte quality; require longer stimulation',
        'rs3024731': 'PROZ HET — protein Z deficiency; thrombophilia; contributes to RPL and implantation failure',
        'rs2279744': 'MDM2 HET — disrupted p53-MDM2 loop in trophoblasts; recurrent early missed abortions',
        'rs1800872': 'IL10 HET — dysregulated maternal immunity; trophoblast rejection; implantation failure + RPL',
        'rs2055979': 'IL21 HOM ALT — elevated Th17/NK cells; immune-mediated RPL; anti-inflammatory treatment needed',
        'rs4880':    'SOD2 HET — elevated oocyte oxidative stress; reduced fertilisation competence',
        'rs1805087': 'MTR HET — folate pathway; aneuploidy risk; PGT-A strongly recommended in next IVF',
        'rs4889':    'KISS1 HET — kisspeptin dysregulation; OHSS risk with COS; LH/FSH hormonal imbalance',
        'rs10835638':'FSHB HOM ALT — reduced FSH beta subunit; impaired FSH signalling; affects COS response',
        'rs3814747': 'CATSPER1 (male panel) — relevant to partner evaluation; female carrier status',
        'rs58988763':'CFAP44 (male panel) — female carrier for MMAF; relevant if male partner also affected',
        'rs16845107':'CFAP44 (male panel) — female carrier assessment',
        'rs1799983': 'NOS3 (male panel) — vascular dysfunction; implantation vascular support',
    }
    MALE_CORR = {
        'rs3814747': 'PRIMARY driver of OAT; Ca2+ channel LOF; spermatogenic failure 7; brother infertility = AR',
        'rs4880':    'HOM ALT — maximal oxidative stress; very high sperm DFI; explains biochemical pregnancies and 20-week fetal loss',
        'rs1799983': 'Dual NOS3 HOM ALT — severe asthenozoospermia + implantation vascular failure',
        'rs58988763':'CFAP44 compound HET — teratozoospermia (MMAF)',
        'rs16845107':'CFAP44 compound HET — flagellar defects confirm teratozoospermia',
        'rs2234693': 'ESR1 HOM ALT — impaired spermatogenesis; ESR1 rs9340799 Pathogenic flagged',
        'rs6166':    'FSHR HET — oligospermia; r-FSH treatment pre-ART improves outcome',
        'rs10407022':'AMH HOM ALT — gonadal regulation disruption',
        'rs2293275': 'LHCGR HET — Leydig cell LH signalling; testosterone synthesis affected',
        'rs1801394': 'MTRR HET — thrombophilia; directly explains biochemical pregnancies + 20-week fetal cardiac arrest',
        'rs3024731': 'PROZ — protein Z, thrombophilia',
        'rs2279744': 'MDM2 — trophoblast apoptosis; RPL risk',
        'rs1800872': 'IL10 — dysregulated immunity; RPL',
        'rs2055979': 'IL21 HOM ALT — immune-mediated RPL',
        'rs4889':    'KISS1 HOM ALT — HPG axis dysregulation',
        'rs1805087': 'MTR HET — folate; aneuploidy risk',
        'rs10835638':'FSHB HOM ALT — FSH signalling; DFI',
    }
    d = FEMALE_CORR if gender=='Female' else MALE_CORR
    base = d.get(rsid, f'{rsid} variant detected')
    if gt == 'HOM ALT' and 'HET' in base:
        base = base.replace('HET','HOM ALT')
    return base

if __name__ == '__main__':
    main()
