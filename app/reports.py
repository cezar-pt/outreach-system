import html
from collections import Counter
from pathlib import Path
from sqlalchemy import select, func, inspect
from app.schema import leads, eligibility, jobs, imports, import_rows, suppressions, outbox, attempts
from app.policy import blocked_reasons, contact_standing
from app.concepts import default_config
from app.campaigns import campaign_policy, effective_geography


def status(engine):
    with engine.connect() as conn:
        result = {name: conn.execute(select(func.count()).select_from(table)).scalar_one() for name, table in
                  [("leads", leads), ("import_batches", imports), ("suppression_rules", suppressions), ("outbox", outbox), ("send_attempts", attempts)]}
        result["jobs"] = dict(conn.execute(select(jobs.c.state, func.count()).group_by(jobs.c.state)).all())
        result["send_mode"] = "dry-run"
        if inspect(conn).has_table("simulation_control"):
            from app.schema import simulation_control
            label = conn.execute(select(simulation_control.c.label).where(simulation_control.c.id == 1)).scalar_one_or_none()
            if label:
                result.update(simulation_only=True, metrics_scope="SIMULATION ONLY — NOT REAL DELIVERY", real_emails_sent=0)
        if inspect(conn).has_table("gmail_control"):
            from app.schema import gmail_control
            kind = conn.execute(select(gmail_control.c.evidence_kind)).scalar_one_or_none()
            if kind:
                result.update(metrics_scope=kind, mocked_api=kind == 'mocked-api', real_emails_sent=0 if kind == 'mocked-api' else None)
        return result


def make_report(engine, destination, active_countries=frozenset({"US"}), *, campaign=None):
    with engine.connect() as conn:
        targeting = campaign_policy(conn,campaign,active_countries)
        simulation_label = None
        if inspect(conn).has_table("simulation_control"):
            from app.schema import simulation_control
            simulation_label = conn.execute(select(simulation_control.c.label).where(simulation_control.c.id == 1)).scalar_one_or_none()
        rows = conn.execute(select(leads).order_by(leads.c.company, leads.c.email)).mappings().all()
        decisions = {r["lead_id"]: r for r in conn.execute(select(eligibility)).mappings()}
        domains = Counter(r["domain"] for r in rows if r["domain"])
        names = Counter(r["company_key"] for r in rows)
        phones = Counter(r["phone_key"] for r in rows if r["phone_key"])
        cards = []
        for row in rows:
            reasons = blocked_reasons(conn, row, active_countries,campaign=campaign)
            country = effective_geography(conn,row)['country']
            duplicates = []
            if row["domain"] and domains[row["domain"]] > 1:
                duplicates.append("shared website domain")
            if names[row["company_key"]] > 1:
                duplicates.append("shared company name")
            if row["phone_key"] and phones[row["phone_key"]] > 1:
                duplicates.append("shared phone")
            if duplicates:
                reasons.append("Organization review: " + ", ".join(duplicates) + ".")
            e = lambda v: html.escape(str(v), quote=True)
            cards.append(f'''<article><div class="eyebrow">{e(country or 'COUNTRY UNKNOWN')} / REVISION {row['revision']}</div>
<h2>{e(row['company'])}</h2><p class="contact">{e(row['contact_name'] or 'Contact name unknown')} · {e(row['email'])}</p>
<dl><dt>Website</dt><dd>{e(row['website'] or 'Not provided')}</dd><dt>Industry</dt><dd>{e(row['industry'] or 'Not provided')}</dd>
<dt>Source</dt><dd>{e(row['source_url'] or 'Not provided')}</dd><dt>Can be contacted</dt><dd>{e(contact_standing(row, decisions.get(row['id']))['label'])}</dd></dl>
<p class="notes">{e(row['notes'])}</p><ul>{''.join('<li>' + e(reason) + '</li>' for reason in reasons)}</ul>
<div class="draft">Subject preview: {e(default_config()['subject']['template'].format(business_name=row['company']))}</div></article>''')
        errors = conn.execute(select(imports.c.filename, import_rows.c.row_number, import_rows.c.error)
                 .join(import_rows, imports.c.id == import_rows.c.batch_id).where(import_rows.c.status == "error")).all()
    error_html = "".join(f"<li>{html.escape(filename)} — record {number}: {html.escape(error)}</li>" for filename, number, error in errors)
    document = '''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Import review</title><style>
*{box-sizing:border-box}body{margin:0;background:#f3f2ee;color:#17241e;font:16px/1.55 system-ui,sans-serif}
main{max-width:1120px;margin:auto;padding:44px 24px}.brand{font-weight:850;letter-spacing:-1px;font-size:25px;color:#17634b}
h1{font-size:clamp(32px,5vw,52px);line-height:1.1;margin:24px 0 16px;letter-spacing:-1.8px}.intro{max-width:780px;color:#536058}
.banner{background:#e4ecdf;border-left:4px solid #48724c;padding:16px 20px;margin:24px 0}.metrics{display:flex;gap:12px;flex-wrap:wrap;margin:28px 0}
.metric{padding:15px 22px;background:white;border:1px solid #dce1d8;min-width:150px;border-radius:10px}.metric b{display:block;font-size:28px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr));gap:20px}article{background:#fff;padding:26px;border:1px solid #dce1d8;border-radius:12px;overflow-wrap:anywhere}
.eyebrow{font-size:11px;letter-spacing:1.4px;font-weight:700;color:#637668}h2{font-size:25px;line-height:1.2;letter-spacing:-.5px;margin:10px 0}
.contact{font-size:14px;color:#607267}dl{display:grid;grid-template-columns:85px 1fr;gap:7px;font-size:14px}dt{color:#6b756d}dd{margin:0}
ul{padding-left:20px;font-size:14px;color:#775c27}.draft{font-size:13px;border-top:1px solid #e4e9e1;padding-top:14px;margin-top:18px}
.notes{font-size:14px;white-space:pre-wrap}.errors{margin-top:32px;background:#fff;padding:24px;border-radius:12px}footer{margin-top:40px;color:#6b756d;font-size:13px}
</style></head><body><main><div class="brand">OUTREACH / IMPORT REVIEW</div><h1>Review the input.<br>Build on reliable data.</h1>
<p class="intro">Milestone A checks the lead list and records the work. This report contains supplied CSV data and subject previews. Website research, mockups and complete emails are later milestones.</p>
<div class="banner"><strong>Dry run — no emails sent.</strong> Country eligibility, provider approval, unsubscribe and delivery checks remain required before live sending.</div>'''
    if simulation_label:
        document += '<div class="banner"><strong>' + html.escape(simulation_label) + '</strong> All records/outcomes in this sandbox are simulated.</div>'
    gmail_scope = status(engine).get('metrics_scope')
    if gmail_scope == 'mocked-api':
        document += '<div class="banner"><strong>MOCKED GMAIL API — NO REAL EMAIL</strong></div>'
    market = (', '.join(targeting['target_countries']) if targeting['purpose'] == 'commercial' else
              'Requested tests' if targeting['purpose'] == 'requested_test' else 'Owner tests')
    document += f'<div class="metrics"><div class="metric"><b>{len(rows)}</b>Unique contacts</div><div class="metric"><b>{len(errors)}</b>Rejected records</div><div class="metric"><b>{html.escape(market)}</b>Campaign targeting</div><div class="metric"><b>0</b>Emails sent</div></div>'
    document += '<div class="grid">' + "".join(cards) + '</div><section class="errors"><h2>Import issues</h2><ul>' + (error_html or '<li>No rejected records.</li>') + '</ul></section>'
    document += '<footer>Private local report. Contains lead contact information; do not publish it. No tracking, scripts or external resources.</footer></main></body></html>'
    if gmail_scope == 'gmail-controlled-test':
        document = document.replace('Dry run — no emails sent.', 'Controlled Gmail test — submission is not verified delivery.')
        document = document.replace('<b>0</b>Emails sent', '<b>Unverified</b>Delivery')
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(document, encoding="utf-8")
    return str(path.resolve())
