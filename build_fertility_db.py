#!/usr/bin/env python3
"""
build_fertility_db.py — one-time builder for the pipeline's in-house frequency DB.

Rationale
---------
The institutional in-house cohort (/data/Sethu/Inhouse-Web/data/inhouse.parquet,
~5 GB, 188 M rows) is far too large to scan on every report run. Each genomic
site is also stored as MULTIPLE batch rows that must be summed to get a true
cohort count. This script extracts ONLY the fertility-assay gene regions, sums
the per-site batch rows, and writes a small SQLite database that the pipeline
loads instantly.

Output: fertility_inhouse.db  (table `variant` keyed by chrom,pos,ref,alt)

Re-run whenever the gene panel or the in-house cohort changes.
"""
import os, re, glob, sqlite3, time, sys
import openpyxl
import pyarrow.dataset as ds
import pyarrow.compute as pc

HERE       = os.path.dirname(os.path.abspath(__file__))
PARQUET    = '/data/Sethu/Inhouse-Web/data/inhouse.parquet'
BED        = os.path.join(HERE, 'hg38_exome_comp_spikein_v2.0.2_targets_sorted.re_annotated.bed')
PANEL_XLSX = [os.path.join(HERE, f) for f in (
    'Gene,_rsID_wise_Interpretation_for_female_fertility_from_genetech.xlsx',
    'Gene,_rsID_wise_Interpretation_for_male_fertility_from_genetech.xlsx')]
OUT_DB     = os.path.join(HERE, 'fertility_inhouse.db')
PAD        = 1000   # bp padding around each gene span (captures UTR/promoter/flank SNPs)

GENE_RE = re.compile(r'^[A-Z][A-Z0-9orf\-]{1,11}$')


def collect_genes():
    """Union of gene symbols from the panel Excels + every patient polymorphism Excel."""
    from fertility_pipeline_v2 import load_panel_full
    genes = set()
    for pf in PANEL_XLSX:
        if not os.path.exists(pf):
            continue
        for e in load_panel_full(openpyxl.load_workbook(pf)).values():
            for g in re.split(r'[\/;,\s]+', e.get('gene', '')):
                if GENE_RE.match(g.strip()):
                    genes.add(g.strip())
    for px in glob.glob(os.path.join(HERE, '**', 'Polymor*.xlsx'), recursive=True):
        try:
            ws = openpyxl.load_workbook(px).active
            rows = list(ws.iter_rows(values_only=True))
            hdr = next((r for r in rows if r and any(str(c or '').startswith('Chr') for c in r)), rows[0])
            gi = next((i for i, h in enumerate(hdr) if h and 'gene' in str(h).lower()), None)
            if gi is None:
                continue
            for r in rows:
                if r and gi < len(r) and r[gi]:
                    for g in re.split(r'[\/;,\s]+', str(r[gi])):
                        if GENE_RE.match(g.strip()):
                            genes.add(g.strip())
        except Exception as ex:
            print('  skip', px, ex)
    return genes


def gene_regions(genes):
    """From the annotated BED, derive one [chrom,start,stop] span per gene
    (dominant chromosome, min/max of its own first-token exons)."""
    spans = {}   # gene -> {chrom: [min,max]}
    with open(BED) as fh:
        for line in fh:
            parts = line.rstrip('\n').split('\t')
            if len(parts) < 4:
                continue
            chrom, start, stop, ann = parts[0], parts[1], parts[2], parts[3]
            g = ann.split(';', 1)[0].strip()
            if g not in genes:
                continue
            try:
                s, e = int(start), int(stop)
            except ValueError:
                continue
            d = spans.setdefault(g, {})
            if chrom not in d:
                d[chrom] = [s, e, 0]
            d[chrom][0] = min(d[chrom][0], s)
            d[chrom][1] = max(d[chrom][1], e)
            d[chrom][2] += 1
    regions = []
    for g, chroms in spans.items():
        chrom = max(chroms, key=lambda c: chroms[c][2])          # dominant chrom
        s, e, _ = chroms[chrom]
        regions.append((chrom.replace('chr', ''), max(1, s - PAD), e + PAD, g))
    return sorted(regions, key=lambda r: (r[0], r[1]))


def extract(regions):
    """Query the parquet per region, sum the per-site batch rows, return aggregated dict."""
    d = ds.dataset(PARQUET, format='parquet')
    cols = ['Chromosome', 'Stop', 'Reference', 'Alternates', 'Het', 'HomoVar', 'Samples2', 'Alleles']
    agg = {}   # (chrom,pos,ref,alt) -> [het,hom,carriers,alleles,altcount]
    n = len(regions)
    for i, (chrom, s, e, g) in enumerate(regions, 1):
        flt = (pc.field('Chromosome') == chrom) & (pc.field('Stop') >= s) & (pc.field('Stop') <= e)
        tab = d.to_table(columns=cols, filter=flt)
        if tab.num_rows:
            ch = tab.column('Chromosome').to_pylist(); po = tab.column('Stop').to_pylist()
            rf = tab.column('Reference').to_pylist();  al = tab.column('Alternates').to_pylist()
            het = tab.column('Het').to_pylist();       hom = tab.column('HomoVar').to_pylist()
            car = tab.column('Samples2').to_pylist();  alle = tab.column('Alleles').to_pylist()
            for j in range(tab.num_rows):
                ref = (rf[j] or '').strip(); alt = (al[j] or '').strip()
                if not alt:
                    continue   # monomorphic reference row
                key = (ch[j], int(po[j]), ref, alt)
                h = int(het[j] or 0); m = int(hom[j] or 0); c = int(car[j] or 0)
                try: a = int(alle[j] or 0)
                except (TypeError, ValueError): a = 0
                rec = agg.setdefault(key, [0, 0, 0, 0, 0])
                rec[0] += h; rec[1] += m; rec[2] += c; rec[3] += a; rec[4] += (2 * m + h)
        if i % 20 == 0 or i == n:
            print(f'  [{i}/{n}] regions scanned, {len(agg)} sites aggregated', flush=True)
    return agg


def write_db(agg):
    if os.path.exists(OUT_DB):
        os.remove(OUT_DB)
    con = sqlite3.connect(OUT_DB)
    con.execute('CREATE TABLE variant(chrom TEXT, pos INTEGER, ref TEXT, alt TEXT, '
                'het INTEGER, hom INTEGER, carriers INTEGER, alleles INTEGER, altcount INTEGER)')
    con.executemany('INSERT INTO variant VALUES (?,?,?,?,?,?,?,?,?)',
                    [(k[0], k[1], k[2], k[3], v[0], v[1], v[2], v[3], v[4]) for k, v in agg.items()])
    con.execute('CREATE INDEX idx_cpra ON variant(chrom,pos,ref,alt)')
    con.execute('CREATE INDEX idx_cp ON variant(chrom,pos)')
    con.execute('CREATE TABLE meta(key TEXT, value TEXT)')
    con.executemany('INSERT INTO meta VALUES (?,?)',
                    [('built_on', time.strftime('%Y-%m-%d %H:%M:%S')),
                     ('source', PARQUET), ('n_sites', str(len(agg)))])
    con.commit(); con.close()


def main():
    t0 = time.time()
    print('[1/4] Collecting fertility gene universe...')
    genes = collect_genes()
    print(f'      {len(genes)} genes')
    print('[2/4] Deriving gene regions from BED...')
    regions = gene_regions(genes)
    # Guarantee every fixed panel rsID position is covered, even promoter/upstream
    # SNPs that fall outside the gene's exon span (e.g. FSHB rs10835638).
    try:
        from fertility_pipeline_v2 import PANEL_POSITIONS
        for rsid, (chrom, pos) in PANEL_POSITIONS.items():
            regions.append((chrom.replace('chr', ''), pos - 60, pos + 60, rsid))
    except Exception as ex:
        print('  (could not add panel positions:', ex, ')')
    regions = sorted(set(regions), key=lambda r: (r[0], r[1]))
    print(f'      {len(regions)} regions (genes + panel positions)')
    print('[3/4] Extracting + aggregating in-house counts from parquet...')
    agg = extract(regions)
    print('[4/4] Writing SQLite DB...')
    write_db(agg)
    print(f'\n  Done: {OUT_DB}  ({len(agg)} sites, {os.path.getsize(OUT_DB)//1024} KB)  '
          f'in {time.time()-t0:.1f}s')


if __name__ == '__main__':
    main()
