#!/usr/bin/env python3
"""
fertility_pdf.py — dedicated NATIVE PDF builder for the fertility report.

Built directly with ReportLab (not by converting the HTML), so layout, page
breaks, and the per-page header/footer are deterministic and lossless. The
header (header.jpg) and footer (footer.png) are drawn on every page via an
onPage callback; content flows in the frame between them.

Public API:
    build_pdf_report(out_pdf, ctx)
where ctx is assembled by fertility_pipeline_v2.main().
"""
import os
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.enums import TA_LEFT, TA_CENTER
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (BaseDocTemplate, PageTemplate, Frame, Paragraph,
    Spacer, Table, TableStyle, KeepTogether, HRFlowable)

HERE = os.path.dirname(os.path.abspath(__file__))

NAVY   = colors.HexColor('#1f3a5f')
ABLUE  = colors.HexColor('#1565a8')   # Anderson brand blue (report title)
GREY   = colors.HexColor('#566573')
LGREY  = colors.HexColor('#7a868f')
LINE   = colors.HexColor('#cdd6e0')
CELLBD = colors.HexColor('#d4dae1')
TIER_C = {'PRIMARY': colors.HexColor('#7a1f1f'),
          'SECONDARY': colors.HexColor('#8a5a00'),
          'WES': colors.HexColor('#33506e')}
GT_C   = {'HOM ALT': colors.HexColor('#c0392b'), 'HET': colors.HexColor('#b9770e'),
          'HOM WT': colors.HexColor('#1e8449'), 'NO COVERAGE': colors.HexColor('#7f8c8d')}
GT_FULL = {'HOM ALT': 'Homozygous variant', 'HET': 'Heterozygous',
           'HOM WT': 'Homozygous wild-type', 'NO COVERAGE': 'No coverage', 'NO CALL': 'No call'}

# ── paragraph styles ──────────────────────────────────────────────────────────
def _styles():
    base = dict(fontName='Helvetica', fontSize=8.2, leading=10.5, textColor=colors.HexColor('#1f2933'))
    S = {}
    S['title'] = ParagraphStyle('title', **{**base, 'fontName': 'Helvetica-Bold', 'fontSize': 15,
                                            'leading': 19, 'textColor': ABLUE, 'alignment': TA_CENTER})
    S['h2']    = ParagraphStyle('h2', **{**base, 'fontName': 'Helvetica-Bold', 'fontSize': 10.5,
                                         'leading': 13, 'textColor': NAVY, 'spaceBefore': 12, 'spaceAfter': 3})
    S['body']  = ParagraphStyle('body', **base)
    S['small'] = ParagraphStyle('small', **{**base, 'fontSize': 7, 'leading': 9, 'textColor': GREY})
    S['k']     = ParagraphStyle('k', **{**base, 'fontName': 'Helvetica-Bold', 'fontSize': 8.2, 'textColor': GREY})
    S['cell']  = ParagraphStyle('cell', **{**base, 'fontSize': 7.3, 'leading': 9})
    S['cellb'] = ParagraphStyle('cellb', **{**base, 'fontName': 'Helvetica-Bold', 'fontSize': 7.3, 'leading': 9})
    S['cellsm']= ParagraphStyle('cellsm', **{**base, 'fontSize': 6.6, 'leading': 8})
    S['keyfind']=ParagraphStyle('keyfind', **{**base, 'fontSize': 9, 'leading': 12})
    S['link']  = ParagraphStyle('link', **{**base, 'fontSize': 7, 'leading': 9, 'textColor': colors.HexColor('#1a4f7a')})
    return S


def _esc(s):
    return (str(s or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'))


def _section(title, S):
    return [Paragraph(title.upper(), S['h2']),
            HRFlowable(width='100%', thickness=0.6, color=LINE, spaceBefore=1, spaceAfter=5)]


def _gt_label(gt, S):
    c = GT_C.get(gt, GREY)
    return Paragraph(f'<font color="{c.hexval()}"><b>{_esc(gt)}</b></font>', S['cell'])


def _inhouse_text(info):
    if not info:
        return '&mdash;'
    return (f'<b>{info["carriers"]}</b> carriers<br/>'
            f'<font size="6" color="#7a868f">het {info["het"]} &middot; hom {info["hom"]} '
            f'&middot; AF {info["af"]*100:.1f}%</font>')


# ── evidence extraction (no network; uses stored sheet text + web evidence) ────
def _evidence_items(t, extract_links):
    items = []
    pe = t.get('panel_entry') or {}
    for r in pe.get('references', [])[:4]:
        rt = (r.get('ref', '') or '').strip()
        summ = (r.get('summary', '') or r.get('interp', '') or '').strip()
        links = extract_links(rt) if rt else []
        if links:
            for label, url in links[:1]:
                items.append((label, url, summ))
        elif summ:
            items.append((summ[:90], '', summ))
    web = t.get('web_evidence')
    if web and web.get('url'):
        items.append((web.get('title', ''), web['url'], web.get('abstract_first', ''), 'WEB SOURCE'))
    if not t.get('is_panel'):
        if t.get('paper_url'):
            items.append((t.get('paper_title', ''), t['paper_url'], t.get('paper_summary', '')))
    return items[:4]


def _evidence_flow(t, S, extract_links):
    out = []
    for it in _evidence_items(t, extract_links):
        label, url, summ = it[0], it[1], it[2]
        tag = (f'<font size="6" color="#16a085"><b>[{it[3]}]</b></font> ' if len(it) > 3 else '')
        if url:
            out.append(Paragraph(f'{tag}<a href="{_esc(url)}" color="#1a4f7a">{_esc(label[:110])}</a>', S['link']))
        elif label:
            out.append(Paragraph(f'{tag}{_esc(label[:110])}', S['small']))
        if summ:
            out.append(Paragraph(_esc(summ[:220]), S['small']))
    if not out:
        out = [Paragraph('&mdash;', S['small'])]
    return out


# ── result summary (tier-aware) ───────────────────────────────────────────────
def _summary_flowables(ctx, S, W):
    rep = ctx['reported']
    primary   = [t for t in rep if t.get('tier') == 'PRIMARY']
    secondary = [t for t in rep if t.get('tier') == 'SECONDARY']
    wes       = [t for t in rep if t.get('tier') == 'WES']

    def nm(t):
        return f'{_esc(t["gene"])} ({t["rsid"]}, {GT_FULL.get(t["gt"], t["gt"]).lower()})'

    flows = []
    if primary:
        names = ', '.join(nm(t) for t in primary)
        kf = Paragraph(f'<b>Reportable finding:</b> {names}. These panel variants meet/were '
                       f'signed-out to the primary reporting tier and are the primary clinically '
                       f'reported results for this sample.', S['keyfind'])
    else:
        kf = Paragraph('<b>Reportable finding:</b> no panel variant met the primary reporting '
                       'criterion in this sample.', S['keyfind'])
    flows.append(Table([[kf]], colWidths=[W], style=TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#fbf6ec')),
        ('BOX', (0, 0), (-1, -1), 0.6, colors.HexColor('#d4b483')),
        ('LINEBEFORE', (0, 0), (0, -1), 3, colors.HexColor('#8a5a00')),
        ('LEFTPADDING', (0, 0), (-1, -1), 9), ('RIGHTPADDING', (0, 0), (-1, -1), 9),
        ('TOPPADDING', (0, 0), (-1, -1), 7), ('BOTTOMPADDING', (0, 0), (-1, -1), 7)])))
    flows.append(Spacer(1, 6))

    parts = []
    if primary:
        lead = primary[0]
        parts.append(f'<b>{_esc(ctx["sample"])}</b> ({_esc(ctx["gender"])}) carries '
                     + ('; '.join(f'<b>{nm(t)}</b>' for t in primary))
                     + ' as the primary reportable variant(s). ')
        if lead.get('correlation'):
            parts.append(_esc(lead['correlation']) + '. ')
    if secondary:
        parts.append('<b>Secondary (heterozygous carrier) findings</b> with exact-variant literature '
                     'support: ' + ', '.join(nm(t) for t in secondary)
                     + '. These are additional risk-modifying context, not primary results. ')
    if wes:
        parts.append(f'<b>{len(wes)} supporting non-panel variant(s)</b> with variant-specific '
                     f'fertility literature were also detected (appendix). ')
    if parts:
        flows.append(Paragraph(''.join(parts), S['body']))

    recs, seen = [], set()
    for t in primary + secondary:
        pe = t.get('panel_entry') or {}
        rt = (pe.get('recommendations', '') or '').replace('\n', ' ').strip()
        if rt and rt not in seen:
            seen.add(rt)
            recs.append(f'<b>{_esc(t["gene"])} ({t["rsid"]}):</b> {_esc(rt[:230])}')
    if recs:
        flows.append(Spacer(1, 5))
        body = '<br/>'.join(f'{i}. {r}' for i, r in enumerate(recs, 1))
        flows.append(Table([[Paragraph('<b>Consolidated recommendations (panel-sourced)</b><br/>' + body, S['body'])]],
                     colWidths=[W], style=TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f3f6fa')),
            ('LINEBEFORE', (0, 0), (0, -1), 3, NAVY),
            ('LEFTPADDING', (0, 0), (-1, -1), 9), ('RIGHTPADDING', (0, 0), (-1, -1), 9),
            ('TOPPADDING', (0, 0), (-1, -1), 6), ('BOTTOMPADDING', (0, 0), (-1, -1), 6)])))
    return flows


# ── reported variant card ─────────────────────────────────────────────────────
def _variant_card(t, S, W, extract_links):
    tier = t.get('tier', 'WES')
    tc = TIER_C.get(tier, GREY)
    head = Table([[
        Paragraph(f'<font color="{tc.hexval()}"><b>{tier}</b></font>', S['cellb']),
        Paragraph(f'<b><font size="9">{_esc(t["gene"])}</font></b> &nbsp; '
                  f'<a href="https://www.ncbi.nlm.nih.gov/snp/{t["rsid"]}" color="#1a4f7a">{t["rsid"]}</a>'
                  f'<br/><font size="6.5" color="#7a868f">{_esc(t.get("hgvs",""))}</font>', S['cell']),
        Paragraph(f'<font color="{GT_C.get(t["gt"],GREY).hexval()}"><b>{_esc(t["gt"])}</b></font> '
                  f'<font size="6.5" color="#7a868f">{t.get("dp","")}x &middot; VAF {t.get("vaf","—")}</font>', S['cell']),
        Paragraph(_inhouse_text(t.get('inhouse')), S['cell']),
    ]], colWidths=[W*0.12, W*0.40, W*0.27, W*0.21])
    head.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'),
                              ('LEFTPADDING', (0, 0), (-1, -1), 0), ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                              ('TOPPADDING', (0, 0), (-1, -1), 0), ('BOTTOMPADDING', (0, 0), (-1, -1), 3)]))

    def kv(label, val):
        if not val:
            return None
        return Table([[Paragraph(f'<b>{label}</b>', S['k']), Paragraph(_esc(val), S['cell'])]],
                     colWidths=[W*0.16, W*0.84],
                     style=TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'),
                                       ('LEFTPADDING', (0, 0), (-1, -1), 0), ('RIGHTPADDING', (0, 0), (-1, -1), 2),
                                       ('TOPPADDING', (0, 0), (-1, -1), 1), ('BOTTOMPADDING', (0, 0), (-1, -1), 1)]))

    inner = [head]
    for lab, val in (('Phenotype', t.get('phenotype')), ('Interpretation', t.get('mechanism')),
                     ('Correlation', t.get('correlation')), ('Recommendation', t.get('treatment'))):
        row = kv(lab, val)
        if row:
            inner.append(row)
    inner.append(Table([[Paragraph('<b>Evidence</b>', S['k']), _evidence_flow(t, S, extract_links)]],
                 colWidths=[W*0.16, W*0.84],
                 style=TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'),
                                   ('LEFTPADDING', (0, 0), (-1, -1), 0), ('TOPPADDING', (0, 0), (-1, -1), 1),
                                   ('BOTTOMPADDING', (0, 0), (-1, -1), 1)])))

    card = Table([[inner]], colWidths=[W], style=TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#fcfcfd')),
        ('BOX', (0, 0), (-1, -1), 0.5, CELLBD),
        ('LINEBEFORE', (0, 0), (0, -1), 2.5, tc),
        ('LEFTPADDING', (0, 0), (-1, -1), 7), ('RIGHTPADDING', (0, 0), (-1, -1), 7),
        ('TOPPADDING', (0, 0), (-1, -1), 5), ('BOTTOMPADDING', (0, 0), (-1, -1), 5)]))
    return KeepTogether([card, Spacer(1, 5)])


# ── tables ────────────────────────────────────────────────────────────────────
def _header_row(cells, S):
    return [Paragraph(f'<font color="white"><b>{c}</b></font>', S['cell']) for c in cells]


def _panel_table(ctx, S, W):
    rows = [_header_row(['Gene', 'rsID / Position', 'Genotype / Depth / VAF / AD',
                         'In-house count', 'Criterion / result', 'Interpretation'], S)]
    for r in ctx['panel_rows']:
        gt = r['gt']
        rows.append([
            Paragraph(f'<b>{_esc(r["gene"])}</b>', S['cell']),
            Paragraph(f'<a href="https://www.ncbi.nlm.nih.gov/snp/{r["rsid"]}" color="#1a4f7a">{r["rsid"]}</a>'
                      f'<br/><font size="6" color="#7a868f">{_esc(r.get("chr_pos",""))}</font>', S['cellsm']),
            Paragraph(f'<font color="{GT_C.get(gt,GREY).hexval()}"><b>{_esc(gt)}</b></font> {r.get("dp","")}x'
                      f'<br/><font size="6" color="#7a868f">VAF {r.get("vaf","—")} | AD {r.get("ad","—")}'
                      f'<br/>raw: {_esc(r.get("geno_col","") or "—")}</font>', S['cellsm']),
            Paragraph(_inhouse_text(r.get('inhouse')), S['cellsm']),
            Paragraph(f'{_esc(r.get("criteria","") or "—")}<br/>'
                      f'<font color="{TIER_C.get(r.get("result_tier"),GREY).hexval()}"><b>{_esc(r.get("result",""))}</b></font>',
                      S['cellsm']),
            Paragraph(_esc((r.get('interp', '') or '')[:240]), S['cellsm']),
        ])
    t = Table(rows, colWidths=[W*0.08, W*0.14, W*0.22, W*0.16, W*0.18, W*0.22], repeatRows=1)
    t.setStyle(_grid_style())
    return t


def _appendix_table(ctx, S, W):
    rows = [_header_row(['#', 'Chr:Pos', 'Gene', 'rsID', 'Ref/Alt', 'GT', 'VAF', 'DP', 'In-house count'], S)]
    for i, v in enumerate(ctx['var_rows'], 1):
        gt = v.get('gt', '')
        rows.append([
            Paragraph(str(i), S['cellsm']),
            Paragraph(_esc(v.get('chr_pos', '')), S['cellsm']),
            Paragraph(_esc((v.get('gene', '') or '')[:18]), S['cellsm']),
            Paragraph(_esc(v.get('rsid', '')), S['cellsm']),
            Paragraph(_esc(v.get('ref_alt', '')), S['cellsm']),
            Paragraph(f'<font color="{GT_C.get(gt,GREY).hexval()}"><b>{_esc(gt)}</b></font>', S['cellsm']),
            Paragraph(str(v.get('vaf', '')), S['cellsm']),
            Paragraph(str(v.get('dp', '')), S['cellsm']),
            Paragraph(_inhouse_text(v.get('inhouse')), S['cellsm']),
        ])
    t = Table(rows, colWidths=[W*0.05, W*0.13, W*0.15, W*0.12, W*0.09, W*0.10, W*0.07, W*0.06, W*0.23], repeatRows=1)
    t.setStyle(_grid_style())
    return t


def _grid_style():
    return TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), NAVY),
        ('GRID', (0, 0), (-1, -1), 0.4, CELLBD),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 3), ('RIGHTPADDING', (0, 0), (-1, -1), 3),
        ('TOPPADDING', (0, 0), (-1, -1), 2.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f7f9fb')])])


# ── document assembly + per-page header/footer ────────────────────────────────
def build_pdf_report(out_pdf, ctx):
    S = _styles()
    PW, PH = A4
    LM = RM = 34
    W = PW - LM - RM

    hdr = ctx.get('header_img'); ftr = ctx.get('footer_img')
    hdr_h = (W * ImageReader(hdr).getSize()[1] / ImageReader(hdr).getSize()[0]) if hdr and os.path.exists(hdr) else 0
    ftr_h = (W * ImageReader(ftr).getSize()[1] / ImageReader(ftr).getSize()[0]) if ftr and os.path.exists(ftr) else 0
    top_m = hdr_h + 30
    bot_m = ftr_h + 26

    def decorate(canvas, doc):
        if hdr_h:
            canvas.drawImage(ImageReader(hdr), LM, PH - 18 - hdr_h, width=W, height=hdr_h, mask='auto')
        if ftr_h:
            canvas.drawImage(ImageReader(ftr), LM, 16, width=W, height=ftr_h, mask='auto')
        canvas.setFont('Helvetica', 6.5)
        canvas.setFillColor(LGREY)
        canvas.drawRightString(PW - RM, bot_m - 10, f'Page {doc.page}')

    doc = BaseDocTemplate(out_pdf, pagesize=A4, leftMargin=LM, rightMargin=RM,
                          topMargin=top_m, bottomMargin=bot_m, title=f'Fertility Report — {ctx["sample"]}')
    frame = Frame(LM, bot_m, W, PH - top_m - bot_m, leftPadding=0, rightPadding=0,
                  topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate(id='main', frames=[frame], onPage=decorate)])

    extract_links = ctx['extract_links']
    rep = ctx['reported']
    n_pri = sum(1 for t in rep if t.get('tier') == 'PRIMARY')
    n_sec = sum(1 for t in rep if t.get('tier') == 'SECONDARY')
    n_wes = sum(1 for t in rep if t.get('tier') == 'WES')
    pp = ctx['pp']

    story = []
    story.append(Paragraph(f'Fertility Genetics Report &mdash; {_esc(ctx["panel_label"])}', S['title']))
    story.append(Spacer(1, 6))

    # patient meta (4-col key/value)
    meta = [
        [Paragraph('Sample / Accession', S['k']), Paragraph(_esc(ctx['sample']), S['body']),
         '', Paragraph('Report date', S['k']), Paragraph(ctx['today'], S['body'])],
        [Paragraph('Gender', S['k']), Paragraph(_esc(ctx['gender']), S['body']),
         '', Paragraph('Genome build', S['k']), Paragraph('GRCh38 / hg38', S['body'])],
        [Paragraph('Referred by', S['k']), Paragraph(_esc(ctx['referrer']), S['body']),
         '', Paragraph('Assay', S['k']), Paragraph(f'WES; {ctx["panel_genes"]}-gene fertility panel', S['body'])],
    ]
    mt = Table(meta, colWidths=[W*0.15, W*0.35, W*0.06, W*0.17, W*0.27])
    mt.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'),
                            ('LEFTPADDING', (0, 0), (-1, -1), 0), ('TOPPADDING', (0, 0), (-1, -1), 1.5),
                            ('BOTTOMPADDING', (0, 0), (-1, -1), 1.5)]))
    story.append(mt)

    story += _section('Clinical History', S)
    story.append(Table([[Paragraph(_esc(ctx['phenotype']), S['body'])]], colWidths=[W],
                 style=TableStyle([('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f3f6fa')),
                                   ('LINEBEFORE', (0, 0), (0, -1), 3, NAVY),
                                   ('LEFTPADDING', (0, 0), (-1, -1), 9), ('RIGHTPADDING', (0, 0), (-1, -1), 9),
                                   ('TOPPADDING', (0, 0), (-1, -1), 6), ('BOTTOMPADDING', (0, 0), (-1, -1), 6)])))

    story += _section('Result Summary', S)
    story += _summary_flowables(ctx, S, W)

    story += _section('Methodology & Reporting Criteria', S)
    story.append(Paragraph(
        'Genotypes are determined from the raw variant call (zygosity + variant allele frequency + allelic '
        'depths); the manually entered Genotype column is shown for transparency only and is not relied upon '
        'for classification. <b>Primary</b> &mdash; a panel variant whose genotype matches the reportable '
        'genotype documented in the interpretation panel (or signed-out to primary). <b>Secondary</b> &mdash; '
        'a heterozygous carrier with explicit exact-variant literature evidence (panel-cited or web/PubMed, '
        'marked WEB SOURCE). <b>Supporting</b> &mdash; non-panel variants with a variant-specific fertility '
        f'publication. In-house count is the number of cohort samples carrying the variant. Panel genotype '
        f'distribution: {pp["HOM ALT"]} homozygous-variant, {pp["HET"]} heterozygous, {pp["HOM WT"]} '
        f'wild-type, {pp["No Coverage"]} no-coverage.', S['small']))

    story += _section(f'Reported Variants — {n_pri} primary, {n_sec} secondary, {n_wes} supporting', S)
    if rep:
        for t in rep:
            story.append(_variant_card(t, S, W, extract_links))
    else:
        story.append(Paragraph('No reportable variants.', S['small']))

    story += _section('Complete Panel Genotyping', S)
    story.append(_panel_table(ctx, S, W))

    story += _section(f'Appendix — All Detected Variants ({len(ctx["var_rows"])})', S)
    story.append(_appendix_table(ctx, S, W))

    story.append(Spacer(1, 8))
    story.append(HRFlowable(width='100%', thickness=0.6, color=LINE, spaceAfter=4))
    story.append(Paragraph(
        'This molecular report is intended for use by a qualified clinician in conjunction with the patient\'s '
        'clinical presentation and family history. The associations described are predominantly risk-modifying '
        'polymorphisms and are not, in isolation, diagnostic. In-house count denotes the number of samples in '
        'the institutional cohort carrying the variant (het / hom) with cohort alternate-allele frequency (AF). '
        f'Sources: Genetech Fertility Panel; WES variant data ({len(ctx["var_rows"])} variants); in-house cohort '
        f'database; dbSNP; published literature. Positions verified on GRCh38/hg38. Report generated {ctx["today"]}.',
        S['small']))

    doc.build(story)
    return out_pdf
