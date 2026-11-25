import functools
import json
import re
from pathlib import Path
import typer
from sqlalchemy.exc import SQLAlchemyError
from app.config import Settings
from app.paths import ROOT
from app.db import make_engine, migrate
from app.importer import import_csv
from app.jobs import run_previews
from app.policy import suppress as add_suppression, record_eligibility
from app.reports import status as get_status, make_report

app = typer.Typer(no_args_is_help=True, help="Outreach system: contacts, website evidence, reviewed emails and paced Gmail sending.")


def _pilot_result(function, *args, **kwargs):
    """No .env loading, implicit DB, credential inspection or exception payloads."""
    try:
        typer.echo(json.dumps(function(*args, **kwargs),indent=2))
    except (ValueError,KeyError,TypeError,OSError,SQLAlchemyError,RuntimeError,StopIteration) as exc:
        # Only fixed pilot reason codes are shown; they never carry tokens, paths or provider text.
        code = str(exc) if type(exc) is ValueError and re.fullmatch('pilot_[a-z0-9_]+', str(exc)) else None
        typer.echo('Pilot operation stopped' + (' (' + code + ')' if code else '') +
                   '. Inspect local status and private decision inputs; do not retry automatically.',err=True)
        raise typer.Exit(1) from None


@app.command('pilot-approve-messages')
def pilot_approve_messages(inputs: Path = typer.Option(...)):
    """Record an explicit bounded set of exact messages approved in advance (content only)."""
    from app.pilot_activation import approve_messages
    from app.concepts import read_json
    _pilot_result(lambda: approve_messages(read_json(inputs)))


@app.command('pilot-approve-rules')
def pilot_approve_rules(inputs: Path = typer.Option(...)):
    """Approve recipient-scoped rules for authenticated routine notifications (never security alerts)."""
    from app.pilot_activation import approve_rules
    from app.concepts import read_json
    _pilot_result(lambda: approve_rules(read_json(inputs)))


@app.command('pilot-decide')
def pilot_decide(database: Path = typer.Option(...), inputs: Path = typer.Option(...), reviewer: str = typer.Option(...)):
    """Record explicitly accepted per-event decisions in this context; others are ignored."""
    from app.pilot_activation import record_residual
    from app.concepts import read_json
    _pilot_result(lambda: record_residual(database,read_json(inputs),reviewer))


@app.command('pilot-start')
def pilot_start(inputs: Path = typer.Option(...), run_id: str = typer.Option(...)):
    """Create the next context and prepare its exact message offline; no mailbox access."""
    from app.pilot_activation import start
    from app.concepts import read_json
    _pilot_result(lambda: start(read_json(inputs),run_id))


@app.command('pilot-run')
def pilot_run(database: Path = typer.Option(...), token_file: Path = typer.Option(...), reviewer: str = typer.Option(...),
              notes: str = typer.Option(...), residual: Path = typer.Option(None),
              execute_once: bool = typer.Option(False, '--execute-once')):
    """One bounded fresh read, exact gates and at most one submission, then close."""
    from app.pilot_activation import run
    from app.concepts import read_json
    _pilot_result(lambda: run(database,token_file,reviewer,notes,read_json(residual) if residual else None,
                              execute_once=execute_once))


@app.command('pilot-close')
def pilot_close(database: Path = typer.Option(...), reviewer: str = typer.Option(...), notes: str = typer.Option(...)):
    """Close by recorded outcome; an unresolved attempt keeps the context open."""
    from app.pilot_activation import close
    _pilot_result(close,database,reviewer,notes)


@app.command('pilot-resolve')
def pilot_resolve(database: Path = typer.Option(...), reviewer: str = typer.Option(...), notes: str = typer.Option(...),
                  runtime: Path = typer.Option(None)):
    """Resolve an unknown attempt from evidence: no submission claim, or a unique exact Sent match."""
    from app.pilot_activation import resolve
    _pilot_result(lambda: resolve(database,reviewer,notes,runtime=str(runtime.resolve()) if runtime else None))


@app.command('pilot-create')
def pilot_create(config: Path = typer.Option(...), run_id: str = typer.Option(...)):
    """Offline handoff to one disabled operational context."""
    from app.pilot_activation import create
    from app.concepts import read_json
    _pilot_result(lambda: create(read_json(config),run_id))


@app.command('pilot-status')
def pilot_status(database: Path = typer.Option(...)):
    from app.pilot_activation import status
    _pilot_result(status,database)


@app.command('pilot-stop')
def pilot_stop(database: Path = typer.Option(...), reviewer: str = typer.Option(...), notes: str = typer.Option(...)):
    """Disable/pause and revoke pilot authority; never release any stop."""
    from app.pilot_activation import stop
    _pilot_result(stop,database,reviewer,notes)


@app.command('pilot-prepare')
def pilot_prepare(database: Path = typer.Option(...), action: str = typer.Option(...), inputs: Path = typer.Option(...)):
    """Existing eligibility/draft-import/package/materialization/final-review/stop workflow on the pilot copy."""
    from app.pilot_activation import prepare
    from app.concepts import read_json
    _pilot_result(lambda: prepare(database,action,read_json(inputs)))


@app.command('pilot-read-prepare')
def pilot_read_prepare(database: Path = typer.Option(...), token_file: Path = typer.Option(...), run_id: str = typer.Option(...),
                       checkpoint_from: Path | None = typer.Option(None)):
    """Create a new checkpoint-bound read runtime. No token is opened."""
    from app.pilot_activation import prepare_read
    _pilot_result(prepare_read,database,token_file,run_id,checkpoint_from=str(checkpoint_from.resolve()) if checkpoint_from else None)


@app.command('pilot-read-run')
def pilot_read_run(database: Path = typer.Option(...), runtime: Path = typer.Option(...),
                   authorization_id: str = typer.Option(...), execute_read_only: bool = typer.Option(False)):
    """One max-steps=20 invocation, <=20 GETs; revoke remaining read authority."""
    from app.pilot_activation import read_once
    _pilot_result(read_once,database,str(runtime.resolve()),authorization_id,execute_read_only=execute_read_only)


@app.command('pilot-clearance-scope')
def pilot_clearance_scope(database: Path = typer.Option(...), runtime: Path = typer.Option(...), output: Path = typer.Option(...)):
    """Write exact evidence bindings privately for an explicit operator decision."""
    from app.pilot_activation import clearance_scope
    from app.enrollment import _destination
    def save():
        path=_destination(output,ROOT)
        if not path.is_relative_to(ROOT/'output'): raise ValueError('Private output required.')
        result=clearance_scope(database,str(runtime.resolve()))
        path.parent.mkdir(parents=True,exist_ok=True)
        with path.open('x',encoding='utf-8') as handle: json.dump(result,handle,indent=2)
        return {'scope_file':str(path),'applied':False}
    _pilot_result(save)


@app.command('pilot-clearance-review')
def pilot_clearance_review(database: Path = typer.Option(...), review: Path = typer.Option(...)):
    from app.pilot_activation import record_clearance
    from app.concepts import read_json
    _pilot_result(lambda:record_clearance(database,read_json(review)))


@app.command('pilot-send-authorize')
def pilot_send_authorize(database: Path = typer.Option(...), review: Path = typer.Option(...)):
    from app.pilot_activation import authorize_send
    from app.concepts import read_json
    _pilot_result(lambda:authorize_send(database,read_json(review)))


@app.command('pilot-send-revoke')
def pilot_send_revoke(database: Path = typer.Option(...), authorization_id: str = typer.Option(...),
                       reviewer: str = typer.Option(...), notes: str = typer.Option(...)):
    from app.pilot_activation import revoke_send
    _pilot_result(revoke_send,database,authorization_id,reviewer,notes)


@app.command('pilot-plan')
def pilot_plan(database: Path = typer.Option(...), inputs: Path = typer.Option(...), output: Path = typer.Option(...)):
    """Prepare an unapproved finalization plan before the freshness window."""
    from app.pilot_activation import final_plan
    from app.concepts import read_json
    from app.enrollment import _destination
    def save():
        path=_destination(output,ROOT)
        if not path.is_relative_to(ROOT/'output'): raise ValueError('Private output required.')
        result=final_plan(database,**read_json(inputs))
        path.parent.mkdir(parents=True,exist_ok=True)
        with path.open('x',encoding='utf-8') as handle: json.dump(result,handle,indent=2)
        return {'plan_file':str(path),'approved':False}
    _pilot_result(save)


@app.command('pilot-review-inputs')
def pilot_review_inputs(database: Path = typer.Option(...), output: Path = typer.Option(...)):
    """Private structural residual-review inputs; no dispositions or message bodies."""
    from app.pilot_activation import review_inputs
    from app.enrollment import _destination
    def save():
        path=_destination(output,ROOT)
        if not path.is_relative_to(ROOT/'output'): raise ValueError('Private output required.')
        result=review_inputs(database)
        path.parent.mkdir(parents=True,exist_ok=True)
        with path.open('x',encoding='utf-8') as handle: json.dump(result,handle,indent=2)
        return {'review_inputs':str(path),'applied':False}
    _pilot_result(save)


@app.command('pilot-finalize')
def pilot_finalize(database: Path = typer.Option(...), runtime: Path = typer.Option(...),
                   plan: Path = typer.Option(...), execute_once: bool = typer.Option(False)):
    """Bind a pre-approved plan, record separate clearance/send authority, invoke once, pause."""
    from app.pilot_activation import finalize
    from app.concepts import read_json
    _pilot_result(lambda:finalize(database,str(runtime.resolve()),read_json(plan),execute_once=execute_once))


@app.command('pilot-send-once')
def pilot_send_once(database: Path = typer.Option(...), authorization_id: str = typer.Option(...),
                    request_id: str = typer.Option(...), execute_once: bool = typer.Option(False)):
    """Invoke an existing exact send grant once; no new authority or retry."""
    from app.pilot_activation import execute
    _pilot_result(execute,database,authorization_id,request_id,execute_once=execute_once)


@app.command('mailbox-feedback-status')
def mailbox_feedback_status(runtime: Path = typer.Option(...)):
    """Inspect structural evidence and append-only reviews; no mailbox connection."""
    from app.feedback_review import inspect_feedback
    _recovery_result(inspect_feedback, runtime)


@app.command('mailbox-feedback-review')
def mailbox_feedback_review(runtime: Path = typer.Option(...), review: Path = typer.Option(...)):
    """Record an explicitly supplied local disposition; never changes runtime or stops."""
    from app.feedback_review import record
    def apply(root=ROOT):
        if review.stat().st_size > 65536: raise ValueError('Bound review input.')
        return record(runtime, json.loads(review.read_bytes()), root)
    _recovery_result(apply)


@app.command('mailbox-read-start')
def mailbox_read_start(workspace: Path = typer.Option(...), source: str = typer.Option(...),
                       expected_mailbox: str = typer.Option(...), token_file: Path = typer.Option(...),
                       run_id: str = typer.Option(...)):
    """Create a new read runtime without credentials or provider access."""
    from app.mailbox_access import create
    _recovery_result(create, workspace, source, expected_mailbox, token_file, run_id)


@app.command('mailbox-read-status')
def mailbox_read_status(runtime: Path = typer.Option(...)):
    from app.mailbox_access import status
    _recovery_result(status, runtime)


@app.command('mailbox-read-authorize')
def mailbox_read_authorize(runtime: Path = typer.Option(...), review: Path = typer.Option(...)):
    """Record exact local read authorization or revocation; never execute it."""
    from app.mailbox_access import authorize
    def record(root=ROOT):
        if review.stat().st_size > 32768: raise ValueError('Bound review input.')
        return authorize(runtime, json.loads(review.read_bytes()), root)
    _recovery_result(record)


@app.command('mailbox-read-run')
def mailbox_read_run(runtime: Path = typer.Option(...), authorization_id: str = typer.Option(...),
                     max_steps: int = typer.Option(20), execute_read_only: bool = typer.Option(False)):
    """Explicit separately authorized read execution; never OAuth or sending."""
    from app.mailbox_access import resume
    _recovery_result(resume, runtime, authorization_id, execute_read_only=execute_read_only, max_steps=max_steps)


def _recovery_result(function, *args, **kwargs):
    try:
        typer.echo(json.dumps(function(*args, **kwargs), indent=2))
    except (ValueError, KeyError, TypeError, OSError, SQLAlchemyError):
        typer.echo('Offline mailbox recovery blocked; inspect private input integrity. Sending remains prohibited.', err=True)
        raise typer.Exit(1) from None


@app.command('mailbox-coverage-assess')
def mailbox_coverage_assess(runtime: Path = typer.Option(...)):
    """Persist an offline evidence assessment; never clears mailbox coverage."""
    from app.coverage import assess
    _recovery_result(assess, runtime)


@app.command('mailbox-coverage-status')
def mailbox_coverage_status(runtime: Path = typer.Option(...)):
    """Inspect current assessment applicability, findings and retained history."""
    from app.coverage import status
    _recovery_result(status, runtime)


@app.command('mailbox-provider-start')
def mailbox_provider_start(workspace: Path = typer.Option(...), source: str = typer.Option(...),
                           expected_mailbox: str = typer.Option(...), run_id: str = typer.Option(...)):
    """Create a disabled mocked-client runtime. No credentials or provider access."""
    from app.mailbox_recovery import create_provider
    _recovery_result(create_provider, workspace, source, expected_mailbox, run_id)


@app.command('mailbox-recovery-inventory')
def mailbox_recovery_inventory(workspace: Path = typer.Option(...)):
    """Read identities, retained anchors and gaps without private message content."""
    from app.mailbox_recovery import inventory
    _recovery_result(inventory, workspace)


@app.command('mailbox-recovery-start')
def mailbox_recovery_start(workspace: Path = typer.Option(...), source: str = typer.Option(...),
                           fixture: Path = typer.Option(...), sha256: str = typer.Option(...),
                           run_id: str = typer.Option(...)):
    """Create a disabled disposable runtime from a mocked enrollment partition."""
    from app.mailbox_recovery import create
    _recovery_result(create, workspace, source, fixture, sha256, run_id)


@app.command('mailbox-recovery-resume')
def mailbox_recovery_resume(runtime: Path = typer.Option(...), max_steps: int = typer.Option(20)):
    """Replay bounded local JSON responses; never connects Gmail or loads tokens."""
    from app.mailbox_recovery import resume
    _recovery_result(resume, runtime, max_steps)


@app.command('mailbox-recovery-status')
def mailbox_recovery_status(runtime: Path = typer.Option(...)):
    """Report progress and residual coverage gaps without raw message content."""
    from app.mailbox_recovery import status
    _recovery_result(status, runtime)


@app.command('enrollment-create')
def enrollment_create(bundle: Path = typer.Option(...), sha256: str = typer.Option(...), run_id: str = typer.Option(...)):
    """Create actual disposable enrolled partitions; coverage keeps sending blocked."""
    from app.enrollment import enroll
    try:
        Settings.load()
        result = enroll(bundle, sha256, run_id)
        typer.echo(json.dumps({k: result[k] for k in ('state', 'workspace', 'sendable', 'reused')}, indent=2))
    except (ValueError, KeyError, TypeError, OSError, SQLAlchemyError):
        typer.echo('Disposable enrollment blocked; verify private inputs and destination ownership.', err=True)
        raise typer.Exit(1) from None


@app.command('enrollment-status')
def enrollment_status(workspace: Path = typer.Option(...)):
    """Read enrolled history, effective stops and mandatory sending blockers."""
    from app.enrollment import status
    try:
        Settings.load()
        typer.echo(json.dumps(status(workspace), indent=2))
    except (ValueError, KeyError, TypeError, OSError, SQLAlchemyError):
        typer.echo('Enrollment incomplete or invalid; sending remains blocked.', err=True)
        raise typer.Exit(1) from None


@app.command('adoption-rehearse')
def adoption_rehearse(manifest: Path = typer.Option(...), run_id: str = typer.Option(...),
                     lineage: Path | None = typer.Option(None, help='Private, exact-source-bound lineage decisions; strict by default.'),
                     recovery_decision: Path | None = typer.Option(None), recovery_sha256: str | None = typer.Option(None)):
    """Inventory and rehearse migration/adoption privately; original sources stay read-only."""
    from app.adoption import rehearse
    from app.concepts import read_json
    try:
        Settings.load()
        report = rehearse(read_json(manifest), run_id, lineage_path=lineage,
                          recovery_path=recovery_decision, recovery_sha256=recovery_sha256)
        typer.echo(json.dumps({k: report[k] for k in ('state', 'sendable', 'report_path')}, indent=2))
        if report['state'] != 'complete':
            raise typer.Exit(1)
    except (ValueError, KeyError, TypeError, OSError, SQLAlchemyError):
        typer.echo('Offline rehearsal blocked; inspect the private report or explicit inventory paths.', err=True)
        raise typer.Exit(1) from None


@app.command('adoption-record-recovery')
def adoption_record_recovery(proposal: Path = typer.Option(...), proposal_sha256: str = typer.Option(...),
                             authorization: Path = typer.Option(...)):
    """Record explicit relayed approval for disposable offline recovery only."""
    from app.adoption_recovery import record_decision
    try:
        Settings.load()
        typer.echo(json.dumps(record_decision(proposal, proposal_sha256, authorization), indent=2))
    except (ValueError, KeyError, TypeError, OSError, SQLAlchemyError):
        typer.echo('Recovery decision blocked; verify the exact proposal, authorization and preserved inputs.', err=True)
        raise typer.Exit(1) from None


@app.command('adoption-validate-recovery-bundle')
def adoption_validate_recovery_bundle(bundle: Path = typer.Option(...), sha256: str = typer.Option(...)):
    """Check a pinned offline recovery bundle, including its mandatory coverage block."""
    from app.adoption_recovery import validate_bundle
    try:
        Settings.load()
        typer.echo(json.dumps(validate_bundle(bundle, sha256), indent=2))
    except (ValueError, KeyError, TypeError, OSError, SQLAlchemyError):
        typer.echo('Recovery bundle validation failed; sending remains blocked.', err=True)
        raise typer.Exit(1) from None


def execute(action):
    engine = None
    try:
        settings = Settings.load()
        engine = make_engine(settings.database_url)
        result = action(engine, settings)
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))
    except (ValueError, OSError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from None
    except SQLAlchemyError:
        typer.echo("Database operation failed. Check the connection and run `python -m app init-db`. Database credentials are not printed.", err=True)
        raise typer.Exit(1) from None
    finally:
        if engine is not None:
            engine.dispose()


@app.command("init-db")
def init_db():
    """Apply versioned migrations to the configured database."""
    def action(engine, _):
        backup = migrate(engine, backup=True)
        return {"database": "initialized", "sqlite_backup": backup, "send_mode": "dry-run"}
    execute(action)


@app.command("import-csv")
def import_leads(path: Path, mapping: Path | None = None, delimiter: str = ","):
    """Import UTF-8 CSV; one malformed record does not discard other records."""
    def action(engine, _):
        if len(delimiter) != 1:
            raise ValueError("Delimiter must be one character.")
        columns = json.loads(mapping.read_text(encoding="utf-8")) if mapping else None
        if columns is not None and not isinstance(columns, dict):
            raise ValueError("Mapping must be a JSON object from source headers to field names.")
        return import_csv(engine, path, columns, delimiter)
    execute(action)


@app.command()
def status():
    execute(lambda engine, _: get_status(engine))


@app.command("config-show")
def config_show(sender: Path | None = typer.Option(None, help="Sender configuration JSON to validate as well")):
    """Validate and show the configured business identity, derived text and (optionally) a sender file."""
    from app import identity
    try:
        Settings.load()
        shown = identity.describe(sender)
    except (ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    settings = Settings.load()
    shown["runtime"] = {"active_countries": sorted(settings.active_countries),
                        "database": settings.database_url.split(":", 1)[0]}
    typer.echo(json.dumps(shown, indent=2))


@app.command("run-dry")
def run_dry(limit: int = typer.Option(20, min=1, max=10000), campaign: str | None = None):
    """Process offline profile-preview jobs. No website access, AI calls or email."""
    from app import identity
    execute(lambda engine, settings: {"processed": run_previews(engine, limit, settings.active_countries,
                                                                identity.load().sender_email, campaign=campaign), "emails_sent": 0})


@app.command()
def report(output: Path = ROOT / "output" / "import-review.html", campaign: str | None = None):
    execute(lambda engine, settings: {"report": make_report(engine, output, settings.active_countries,campaign=campaign)})


@app.command("capture-doctor")
def capture_doctor(verify: bool = False):
    """Verify network-none Chromium against controlled fixtures, without external sites."""
    from app.capture_runtime import image_identity, verify_runtime
    execute(lambda engine, settings: verify_runtime() if verify else {"image": image_identity(), "verified": False})


PAGE_HELP = "Explicit same-site page to capture after the homepage instead of link discovery (repeatable, at most 3; needs --company)."


@app.command("queue-captures")
def queue_captures(pilot_csv: Path = typer.Option(..., help="CSV of 1-3 imported contacts to capture"),
                   limit: int = typer.Option(3, min=1, max=3), refresh: bool = False, company: str | None = None,
                   campaign: str | None = None, page: list[str] | None = typer.Option(None, help=PAGE_HELP)):
    """Queue at most three campaign-targeted pilot websites, or one named business's explicit pages; never follow source lists."""
    from app.capture import enqueue_captures
    execute(lambda engine, settings: {"selected": enqueue_captures(engine, pilot_csv, limit, refresh, company=company,
        campaign=campaign,active_countries=settings.active_countries, pages=page or None), "send_mode": "dry-run"})


@app.command("run-captures")
def capture_worker(pilot_csv: Path = typer.Option(..., help="The same CSV given to queue-captures"),
                   limit: int = typer.Option(3, min=1, max=3), company: str | None = None, campaign: str | None = None,
                   page: list[str] | None = typer.Option(None, help=PAGE_HELP)):
    """Run verified isolated capture for the first selected pilot businesses, or one business's explicit pages."""
    from app.capture import run_captures
    execute(lambda engine, settings: run_captures(engine, pilot_csv, limit, company=company,
        campaign=campaign,active_countries=settings.active_countries, pages=page or None))


@app.command("capture-report")
def evidence_report(output: Path = ROOT / "output" / "capture-review.html"):
    """Generate a private report of observed evidence and explicit capture failures."""
    from app.capture import capture_report
    execute(lambda engine, settings: {"report": capture_report(engine, output), "send_mode": "dry-run"})


@app.command()
def suppress(target: str, reason: str = typer.Option(...), scope: str = "email"):
    """Persist a global email or organization-domain suppression."""
    execute(lambda engine, _: (add_suppression(engine, target, reason, scope), {"suppressed": True})[1])


@app.command("concept-preview")
def concept_preview(spec: Path, config: Path | None = None, previous: str | None = None):
    """Render a reviewed JSON specification offline; read-only SQLite, no addressed email or outbox writes."""
    from app.concepts import generate_preview, local_readonly_engine, read_spec, read_json, validate_config
    engine = None
    try:
        specification = read_spec(spec)
        configuration = read_json(config) if config else None
        if configuration is not None:
            validate_config(configuration)
        settings = Settings.load()
        engine = local_readonly_engine(settings.database_url)
        result = generate_preview(engine, specification, config=configuration, previous=previous)
        typer.echo(json.dumps(result, indent=2))
        if result["state"] in {"failed", "incomplete"}:
            raise typer.Exit(1)
    except (ValueError, OSError, SQLAlchemyError) as exc:
        # SQL errors can contain data/connection details; never print them.
        detail = "Read-only concept database operation failed." if isinstance(exc, SQLAlchemyError) else str(exc)
        typer.echo(f"Error: {detail}", err=True)
        raise typer.Exit(1) from None
    finally:
        if engine is not None:
            engine.dispose()


@app.command("email-import-draft")
def email_import_draft(draft: Path, previous: str | None = None):
    """Import exact editorial copy for content review; no approval or database writes."""
    from app.concepts import local_readonly_engine, read_json
    from app.draft_import import import_draft
    engine = None
    try:
        document = read_json(draft)
        engine = local_readonly_engine(Settings.load().database_url)
        typer.echo(json.dumps(import_draft(engine, document, previous=previous), indent=2))
    except (ValueError, OSError, KeyError, TypeError, SQLAlchemyError):
        typer.echo("Editorial import failed validation or source/signature verification; no approval granted.", err=True)
        raise typer.Exit(1) from None
    finally:
        if engine is not None:
            engine.dispose()


@app.command("concept-status")
def concept_status(package_id: str):
    """Verify artifacts and read their effective review history. Does not authorize sending."""
    from app.concepts import package_status
    try:
        typer.echo(json.dumps(package_status(package_id), indent=2))
    except (ValueError, OSError, KeyError, TypeError):
        typer.echo("Package or review history could not be verified.", err=True)
        raise typer.Exit(1) from None


@app.command("concept-review")
def concept_review(package_id: str, decision: str = typer.Option(...), reviewer: str = typer.Option(...),
                   notes: str = typer.Option(...), manifest_sha256: str = typer.Option(...)):
    """Record an explicit human content decision for the exact package; keep sending disabled."""
    from app.concepts import record_review
    try:
        typer.echo(json.dumps(record_review(package_id, decision, reviewer, notes, manifest_sha256), indent=2))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "Review record could not be written or verified."
        typer.echo(detail, err=True)
        raise typer.Exit(1) from None


@app.command("record-eligibility")
def eligibility(email: str, decision: str = typer.Option(...), reason: str = typer.Option(...),
                evidence: str = typer.Option(...), reviewer: str = typer.Option(...)):
    """Record a human assessment; this never enables live sending."""
    execute(lambda engine, _: (record_eligibility(engine, email, decision, reason, evidence, reviewer), {"recorded": True, "emails_sent": 0})[1])


def _email_execute(action, write=False):
    """Offline local SQLite only; never initialize/migrate implicitly."""
    from sqlalchemy.engine import make_url
    from app.concepts import local_readonly_engine
    engine = None
    try:
        settings = Settings.load()
        url = make_url(settings.database_url)
        if url.get_backend_name() != "sqlite" or not url.database or not Path(url.database).is_file():
            raise ValueError("Offline email commands require an existing local SQLite database.")
        from app import identity
        identity.load()  # Offline email commands need the configured business identity.
        engine = make_engine(settings.database_url) if write else local_readonly_engine(settings.database_url)
        result = action(engine)
        typer.echo(json.dumps(result, indent=2))
        if ((result.get("readiness", result).get("materialization_ready") is False and "review_record" not in result)
                or result.get("export_status") == "failed"
                or result.get("requested_final_approval_id") is not None and not result.get("final_approval_usable")):
            raise typer.Exit(1)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "Email draft inputs/artifacts could not be read or verified."
        typer.echo(f"Error: {detail}", err=True)
        raise typer.Exit(1) from None
    except SQLAlchemyError:
        typer.echo("Offline email database operation failed. Check the migration on a disposable database first; no credentials are printed.", err=True)
        raise typer.Exit(1) from None
    finally:
        if engine is not None:
            engine.dispose()


@app.command("email-readiness")
def email_readiness_command(package_id: str, approval_id: str | None = None, config: Path | None = None,
                            campaign: str = "offline-preview", step: int = typer.Option(0, min=0)):
    """Read-only materialization prerequisites; delivery always remains blocked."""
    from app.concepts import read_json
    from app.materialization import email_readiness
    _email_execute(lambda engine: email_readiness(engine, package_id, approval_id, read_json(config) if config else None, campaign, step))


@app.command("email-materialize")
def email_materialize_command(package_id: str, approval_id: str = typer.Option(...), config: Path = typer.Option(...),
                              campaign: str = "offline-preview", step: int = typer.Option(0, min=0)):
    """Create/reuse a held outbox draft and private text/HTML/MIME export. No sending."""
    from app.concepts import read_json
    from app.materialization import materialize_email, export_draft
    def action(engine):
        result = materialize_email(engine, package_id, approval_id, read_json(config), campaign, step)
        if result.get("outbox_id"):
            try:
                result["export"] = export_draft(engine, result["outbox_id"])
                result["export_status"] = "complete"
            except (ValueError, OSError):
                result["export_status"] = "failed"
                result["export_error"] = "Held draft is stored; inspect the private export location before retrying. Existing files were not overwritten."
        return result
    _email_execute(action, write=True)


@app.command("email-draft-status")
def email_draft_status(message_id: str):
    """Recheck current approval, lead, suppression, configuration and draft integrity."""
    from app.materialization import draft_readiness
    _email_execute(lambda engine: draft_readiness(engine, message_id))


@app.command("email-final-view")
def email_final_view(message_id: str, revision_id: str | None = None, approval_id: str | None = None):
    """Private exact recipient/headers/text/HTML/footer/assets and final review history."""
    from app.message_review import revision_view
    _email_execute(lambda engine: revision_view(engine, message_id, revision_id, approval_id))


@app.command("email-final-review")
def email_final_review(message_id: str, revision_id: str = typer.Option(...),
                       message_sha256: str = typer.Option(...), revision_sha256: str = typer.Option(...),
                       decision: str = typer.Option(...), reviewer: str = typer.Option(...), notes: str = typer.Option(...),
                       previous_review_id: str | None = None):
    """Append an exact-revision content decision: approved, rejected or revoked. No delivery."""
    from app.message_review import record_final_review
    _email_execute(lambda engine: record_final_review(engine, message_id, revision_id, message_sha256,
        revision_sha256, decision, reviewer, notes, previous_review_id), write=True)


@app.command("email-revise")
def email_revise(message_id: str, expected_revision_id: str = typer.Option(...),
                 expected_revision_sha256: str = typer.Option(...), package_id: str = typer.Option(...),
                 approval_id: str = typer.Option(...), config: Path = typer.Option(...),
                 reviewer: str = typer.Option(...), reason: str = typer.Option(...)):
    """Atomically replace a never-attempted draft in its existing campaign/lead/step slot."""
    from app.concepts import read_json
    from app.message_review import revise_draft
    _email_execute(lambda engine: revise_draft(engine, message_id, expected_revision_id,
        expected_revision_sha256, package_id, approval_id, read_json(config), reviewer, reason), write=True)


@app.command("email-draft-export")
def email_draft_export(message_id: str):
    """Export the current verified held revision privately; preserve previous exports."""
    from app.materialization import export_draft
    _email_execute(lambda engine: {"export": export_draft(engine, message_id), "sendable": False, "delivery_ready": False})


@app.command("concept-raster")
def concept_raster(package_id: str, font_file: Path = typer.Option(...), bold_font_file: Path | None = None,
                   scale: int = typer.Option(1, min=1, max=2)):
    """Offline SVG-to-PNG bundle; preserve packages and require explicit local fonts."""
    from app.raster import export_rasters
    try:
        fonts = [font_file] + ([bold_font_file] if bold_font_file else [])
        typer.echo(json.dumps(export_rasters(package_id, fonts, scale), indent=2))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "Check explicit fonts, artifact access and source integrity."
        typer.echo("Offline raster export failed: " + detail + " No placeholder was published.", err=True)
        raise typer.Exit(1) from None


def _simulation_execute(action, database=None):
    from app.simulation import open_sandbox, SimulatedCrash, labelled
    engine = None
    try:
        settings = Settings.load()  # Validate dry-run/default targets; never open its DATABASE_URL here.
        from app import identity
        identity.load()  # The simulation renders the configured sender identity.
        if database is not None:
            engine = open_sandbox(database)
        result = action(engine)
        typer.echo(json.dumps(result, indent=2))
        if result.get("state") == "blocked":
            raise typer.Exit(1)
    except SimulatedCrash as exc:
        typer.echo(json.dumps(labelled(state="simulated_crash", detail=str(exc)), indent=2))
        raise typer.Exit(1) from None
    except typer.Exit:
        raise
    except RuntimeError:
        typer.echo(json.dumps(labelled(state="error", detail="Simulation interrupted; inspect pending/unknown attempts and reconcile explicitly.")))
        raise typer.Exit(1) from None
    except (ValueError, OSError, KeyError, TypeError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "Simulation inputs/artifacts could not be verified."
        typer.echo(json.dumps(labelled(state="error", detail=detail), indent=2))
        raise typer.Exit(1) from None
    except SQLAlchemyError:
        typer.echo(json.dumps(labelled(state="error", detail="Simulation database operation failed; inspect only the disposable sandbox.")))
        raise typer.Exit(1) from None
    finally:
        if engine is not None:
            engine.dispose()


@app.command("sim-init")
def simulation_init(global_limit: int = typer.Option(10, min=1, max=1000),
                    window_seconds: int = typer.Option(3600, min=1, max=86400),
                    message_attempt_limit: int = typer.Option(2, min=1, max=5)):
    """Create a NEW disposable output/simulations sandbox. Never migrate the working DB."""
    from app.simulation import create_sandbox
    _simulation_execute(lambda _: create_sandbox(global_limit, window_seconds, message_attempt_limit))


@app.command("sim-campaign")
def simulation_campaign(database: Path = typer.Option(...), campaign: str = typer.Option(...),
                        attempt_limit: int = typer.Option(10, min=1, max=1000), status: str = "active"):
    """Configure a simulation-only campaign; limits cannot be reset."""
    from app.simulation import configure_campaign
    _simulation_execute(lambda engine: configure_campaign(engine, campaign, attempt_limit, status), database)


@app.command("sim-pause")
def simulation_pause(database: Path = typer.Option(...), paused: bool = True):
    from app.simulation import pause_simulation
    _simulation_execute(lambda engine: pause_simulation(engine, paused), database)


@app.command("sim-dispatch")
def simulation_dispatch(database: Path = typer.Option(...), outbox_id: str = typer.Option(...),
                        revision_id: str = typer.Option(...), revision_sha256: str = typer.Option(...),
                        message_sha256: str = typer.Option(...), approval_id: str = typer.Option(...),
                        request_id: str = typer.Option(...), scenario: str = "accept", retry_of: str | None = None):
    """Dispatch exact reviewed bytes to the local simulator only. No network adapter."""
    from app.simulation import simulate_dispatch
    _simulation_execute(lambda engine: simulate_dispatch(engine, outbox_id, revision_id, revision_sha256,
        message_sha256, approval_id, request_id, scenario, retry_of), database)


@app.command("sim-event")
def simulation_event(database: Path = typer.Option(...), event: Path = typer.Option(...)):
    from app.concepts import read_json
    from app.simulation_events import ingest_event
    _simulation_execute(lambda engine: ingest_event(engine, read_json(event)), database)


@app.command("sim-rematch")
def simulation_rematch(database: Path = typer.Option(...), event_record_id: str = typer.Option(...)):
    from app.simulation_events import rematch_event
    _simulation_execute(lambda engine: rematch_event(engine, event_record_id), database)


@app.command("sim-reconcile")
def simulation_reconcile(database: Path = typer.Option(...), attempt_id: str = typer.Option(...),
                         reviewer: str = typer.Option(...), notes: str = typer.Option(...)):
    from app.simulation_events import reconcile_attempt
    _simulation_execute(lambda engine: reconcile_attempt(engine, attempt_id, reviewer, notes), database)


@app.command("sim-status")
def simulation_status_command(database: Path = typer.Option(...)):
    from app.simulation_events import simulation_status
    _simulation_execute(simulation_status, database)


def _gmail_local_execute(action,database=None):
    """Local configuration/review only. Never constructs or authenticates a Gmail client."""
    from app.gmail_delivery import open_integration
    engine=None
    try:
        Settings.load()
        if database is not None: engine=open_integration(database)
        typer.echo(json.dumps(action(engine),indent=2))
    except (ValueError,OSError,SQLAlchemyError,KeyError,TypeError):
        typer.echo('Gmail local operation blocked: check explicit config, dedicated DB and exact review. No account was connected.',err=True)
        raise typer.Exit(1) from None
    finally:
        if engine is not None: engine.dispose()


@app.command('gmail-init')
def gmail_init(config: Path = typer.Option(...)):
    """Create a NEW disabled dedicated integration DB. No account connection."""
    from app.concepts import read_json
    from app.gmail_delivery import create_integration
    _gmail_local_execute(lambda _: create_integration(read_json(config)))


@app.command('gmail-status')
def gmail_status(database: Path = typer.Option(...)):
    from app.gmail_delivery import status
    _gmail_local_execute(lambda engine: status(engine),database)


@app.command('gmail-reprocess')
def gmail_reprocess(database: Path = typer.Option(...), event_id: str = typer.Option(...),
                    reviewer: str = typer.Option(...), notes: str = typer.Option(...)):
    """Reclassify saved evidence with verified associations; no account connection."""
    from app.gmail_correlation import reprocess_event
    _gmail_local_execute(lambda engine: reprocess_event(engine,event_id,reviewer,notes),database)


@app.command('gmail-record-stop')
def gmail_record_stop(database: Path = typer.Option(...), review: Path = typer.Option(...)):
    """Record an evidence-linked operator hold/suppression; never clear holds or send."""
    from app.concepts import read_json
    from app.gmail_stops import record_stop
    _gmail_local_execute(lambda engine: record_stop(engine, read_json(review)), database)


@app.command('gmail-stop-history')
def gmail_stop_history(database: Path = typer.Option(...), lead_id: str = typer.Option(...)):
    """Inspect the operator contact-stop audit, separate from mail classifications."""
    from app.gmail_stops import stop_history
    _gmail_local_execute(lambda engine: stop_history(engine, lead_id), database)


@app.command('gmail-controls')
def gmail_controls(database: Path = typer.Option(...),enabled: bool=False,paused: bool=True):
    """Set local controls; real integration cannot be enabled in dry-run."""
    from app.gmail_delivery import set_controls
    _gmail_local_execute(lambda engine: set_controls(engine,enabled=enabled,paused=paused),database)


@app.command('gmail-test-review')
def gmail_test_review(database: Path = typer.Option(...),outbox_id: str = typer.Option(...),
                      revision_id: str = typer.Option(...),revision_sha256: str = typer.Option(...),
                      message_sha256: str = typer.Option(...),final_approval_id: str = typer.Option(...),
                      reviewer: str = typer.Option(...),notes: str = typer.Option(...),
                      decision: str='authorized',previous_id: str | None=None):
    """Separate exact-revision test-send decision. Does not connect/send."""
    from app.gmail_delivery import authorize_test
    _gmail_local_execute(lambda engine: authorize_test(engine,outbox_id,revision_id,revision_sha256,message_sha256,
        final_approval_id,reviewer,notes,decision=decision,previous_id=previous_id),database)


def _campaign_execute(action, database):
    """Explicit existing SQLite path; never initializes or selects the operational DB implicitly."""
    engine = None
    try:
        Settings.load()
        if not database.is_file():
            raise ValueError('Choose an existing explicitly migrated database.')
        engine = make_engine('sqlite:///' + str(database.resolve()))
        typer.echo(json.dumps(action(engine),indent=2))
    except (ValueError,OSError,SQLAlchemyError,KeyError,TypeError):
        typer.echo('Local campaign operation blocked: inspect selected DB, scope and review inputs.',err=True)
        raise typer.Exit(1) from None
    finally:
        if engine is not None:
            engine.dispose()


@app.command('campaign-create')
def campaign_create(config: Path = typer.Option(...), database: Path = typer.Option(...)):
    """Register immutable campaign purpose/countries. No migration, eligibility or send approval."""
    from app.campaigns import create_campaign
    from app.concepts import read_json
    _campaign_execute(lambda engine: create_campaign(engine,**read_json(config),root=ROOT),database)


@app.command('recipient-geography')
def recipient_geography(review: Path = typer.Option(...), database: Path = typer.Option(...)):
    """Append a country assessment; empty country explicitly records unknown. Never changes source evidence."""
    from app.campaigns import record_geography
    from app.concepts import read_json
    _campaign_execute(lambda engine: record_geography(engine,**read_json(review),root=ROOT),database)


@app.command('owner-test-review')
def owner_test_review(review: Path = typer.Option(...), database: Path = typer.Option(...)):
    """Record/revoke scoped owner consent for reviewed noncommercial content; no sending authorization."""
    from app.campaigns import record_owner_test_review
    from app.concepts import read_json
    _gmail_local_execute(lambda engine: record_owner_test_review(engine,**read_json(review),root=ROOT),database)


# ---- Campaign mailer: import -> render -> approve -> dry-run/send -> poll/status.
# Inspect-only: mail-status, mail-send without --execute. Local writes: mail-init,
# mail-import, mail-import-draft, mail-render (files), mail-approve, mail-review-event,
# mail-pause, mail-resume. Gmail read: mail-poll, mail-reconcile. Gmail send: mail-send --execute.

def _mail_execute(action, failed=lambda result: False):
    """Never prints tokens, provider responses or exception payloads beyond fixed mailer codes."""
    try:
        Settings.load()
        result = action()
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))
        if failed(result):
            raise typer.Exit(1)
    except typer.Exit:
        raise
    except ValueError as exc:
        typer.echo(f"Mailer stopped: {exc}", err=True)
        raise typer.Exit(1) from None
    except (OSError, KeyError, TypeError, RuntimeError, SQLAlchemyError):
        typer.echo("Mailer stopped: inspect mail-status; no automatic retry was made.", err=True)
        raise typer.Exit(1) from None


def _ledger(database):
    from app.mailer import default_database
    return Path(database).resolve() if database else default_database(ROOT)


@app.command('mail-init')
def mail_init(config: Path = typer.Option(...)):
    """Create the mailer ledger from the latest closed pilot context. Paused; no Gmail access."""
    from app.concepts import read_json
    from app.mailer import create
    _mail_execute(lambda: create(read_json(config), ROOT))


@app.command('mail-import')
def mail_import(path: Path, mapping: Path | None = None, delimiter: str = ",",
                consent_attestation: str | None = None, attested_by: str | None = None, database: Path | None = None):
    """Import CSV rows into the ledger; optionally record the operator's consent attestation as eligibility."""
    from app.mailer import import_leads
    columns = json.loads(mapping.read_text(encoding="utf-8")) if mapping else None
    _mail_execute(lambda: import_leads(_ledger(database), path, mapping=columns, delimiter=delimiter,
                                       attestation=consent_attestation, attested_by=attested_by),
                  lambda result: bool(result.get('errors')))


@app.command('mail-import-draft')
def mail_import_draft(draft: Path, previous: str | None = None, database: Path | None = None):
    """Existing editorial import against the ledger's leads/evidence; creates a pending package only."""
    from app.concepts import read_json
    from app.mailer import import_draft
    _mail_execute(lambda: import_draft(_ledger(database), read_json(draft), previous))


@app.command('mail-render')
def mail_render(campaign: str = typer.Option(...), sender_config: Path = typer.Option(...),
                package: list[str] = typer.Option(...), output: Path | None = None, database: Path | None = None,
                raster: list[str] | None = typer.Option(None, help="PACKAGE_ID=BUNDLE_ID:MANIFEST_SHA256; that package's mockups go inline")):
    """Write one private review page and the exact batch file for the listed packages. No approval."""
    from app.concepts import read_json
    from app.mailer import render
    def rasters():
        found = {}
        for value in raster or []:
            package_id, _, bundle = value.partition('=')
            bundle_id, _, manifest_sha = bundle.partition(':')
            if not package_id or not bundle_id or not manifest_sha or package_id in found:
                raise ValueError('mailer_raster_invalid: use --raster PACKAGE_ID=BUNDLE_ID:MANIFEST_SHA256 once per package')
            found[package_id] = {'raster_bundle_id': bundle_id, 'raster_manifest_sha256': manifest_sha}
        return found
    _mail_execute(lambda: render(_ledger(database), campaign, read_json(sender_config), package, output, rasters()))


@app.command('mail-approve')
def mail_approve(batch: Path = typer.Option(...), reviewer: str = typer.Option(...), statement: str = typer.Option(...),
                 recipient: list[str] | None = typer.Option(None), all_messages: bool = typer.Option(False, "--all"),
                 expires_days: int = typer.Option(30, min=1, max=90), database: Path | None = None):
    """Record an explicitly given approval for selected exact messages (--recipient ...) or --all."""
    from app.concepts import read_json
    from app.mailer import approve
    if all_messages == bool(recipient):
        typer.echo("Mailer stopped: choose --all or one or more --recipient values.", err=True)
        raise typer.Exit(1)
    _mail_execute(lambda: approve(_ledger(database), read_json(batch), reviewer, statement,
                                  None if all_messages else recipient, expires_days),
                  lambda result: any(x['result'] not in {'approved', 'already_approved'} for x in result['results']))


@app.command('mail-review-event')
def mail_review_event(event_id: str = typer.Option(...), recipient: str = typer.Option(...),
                      reviewer: str = typer.Option(...), notes: str = typer.Option(...), database: Path | None = None):
    """Record that one related mailbox event does not stop one recipient. Never releases holds or opt-outs."""
    from app.mailer import review_event
    _mail_execute(lambda: review_event(_ledger(database), event_id, recipient, reviewer, notes))


@app.command('mail-status')
def mail_status(campaign: str | None = None, database: Path | None = None):
    """Inspect only: approvals, outcomes, stops, limits and mailbox coverage."""
    from app.mailer import status
    _mail_execute(lambda: status(_ledger(database), campaign))


@app.command('mail-pacing')
def mail_pacing(daily_limit: int | None = typer.Option(None, '--daily-limit', help='Sends per 24 hours (all campaigns); '
                                                       '0 = no local daily count cap.'),
                window_limit: int | None = typer.Option(None, '--window-limit', help='Sends per pacing window.'),
                window_seconds: int | None = typer.Option(None, '--window-seconds', help='Length of the pacing window.'),
                poll_max_age: int | None = typer.Option(None, '--poll-max-age',
                                                        help='Seconds a mailbox read stays fresh enough to send.'),
                operator: str | None = typer.Option(None, help='Your name (required to change).'),
                reason: str | None = typer.Option(None, help='Why (required to change).'),
                database: Path | None = None):
    """Show the mailbox-wide pacing, or change it (all four values are bounded). A change renews send approvals of
    unsent messages; it never sends and never overrides Gmail's own limits."""
    from app import mailer
    values = {k: v for k, v in {'daily_limit': daily_limit, 'window_limit': window_limit,
                                'window_seconds': window_seconds, 'poll_max_age_seconds': poll_max_age}.items()
              if v is not None}
    if not values:
        _mail_execute(lambda: mailer.pacing(_ledger(database)))
        return
    if not operator or not reason:
        typer.echo('Mailer stopped: --operator and --reason are required to change the pacing.', err=True)
        raise typer.Exit(1)
    _mail_execute(lambda: mailer.set_limits(_ledger(database), values, operator, reason))


@app.command('mail-send')
def mail_send(campaign: str = typer.Option(...), limit: int = typer.Option(1, min=1, max=500),
              execute: bool = typer.Option(False, "--execute"), token_file: Path | None = None,
              operator: str | None = None, database: Path | None = None):
    """Dry-run plan by default (no Gmail, no writes). --execute polls Gmail and SENDS up to --limit approved messages."""
    from app.mailer import gmail_api, send
    if execute and (token_file is None or not operator):
        typer.echo("Mailer stopped: --execute requires --token-file and --operator.", err=True)
        raise typer.Exit(1)
    _mail_execute(lambda: send(_ledger(database), campaign, limit=limit, execute=execute, operator=operator,
                               api=gmail_api(token_file, allow_send=True) if execute else None),
                  lambda result: result['mode'] == 'execute' and any(
                      x not in {'nothing_ready', 'daily_limit_reached'} for x in (result['stopped'] or [])))


@app.command('mail-poll')
def mail_poll(token_file: Path = typer.Option(...), execute: bool = typer.Option(False, "--execute"),
              database: Path | None = None):
    """Gmail READ only: reconcile new mail (replies, opt-outs, bounces) and refresh coverage. Requires --execute."""
    from app.mailer import gmail_api, poll
    if not execute:
        typer.echo("Mailer stopped: mail-poll reads Gmail; pass --execute to confirm.", err=True)
        raise typer.Exit(1)
    _mail_execute(lambda: poll(_ledger(database), gmail_api(token_file, allow_send=False)),
                  lambda result: result['coverage'] != 'fresh')


@app.command('mail-reconcile')
def mail_reconcile(attempt_id: str = typer.Option(...), token_file: Path = typer.Option(...), operator: str = typer.Option(...),
                   notes: str = typer.Option(...), execute: bool = typer.Option(False, "--execute"), database: Path | None = None):
    """Gmail READ only: settle one pending/unknown attempt from Sent evidence. Never resends."""
    from app.mailer import gmail_api, reconcile
    if not execute:
        typer.echo("Mailer stopped: mail-reconcile reads Gmail; pass --execute to confirm.", err=True)
        raise typer.Exit(1)
    _mail_execute(lambda: reconcile(_ledger(database), attempt_id, gmail_api(token_file, allow_send=False), operator, notes))


@app.command('mail-pause')
def mail_pause(reason: str = typer.Option(...), operator: str = typer.Option(...), database: Path | None = None):
    """Stop further sending at mailbox scope until mail-resume. Never alters stops or attempts."""
    from app.mailer import pause
    _mail_execute(lambda: pause(_ledger(database), reason, operator))


@app.command('mail-resume')
def mail_resume(operator: str = typer.Option(...), notes: str = typer.Option(...), database: Path | None = None):
    """Allow later explicit mail-send --execute runs. Every send gate still applies."""
    from app.mailer import resume
    _mail_execute(lambda: resume(_ledger(database), operator, notes))


@app.command('mail-suppress')
def mail_suppress(target: str, reason: str = typer.Option(...), operator: str = typer.Option(...),
                  scope: str = typer.Option('email', help='email or domain'), database: Path | None = None):
    """Add a persistent ledger suppression for an address or organization domain. Never removes one."""
    from app.mailer import suppress
    _mail_execute(lambda: suppress(_ledger(database), target, reason, operator, scope))


@app.command('dashboard')
def dashboard(port: int = typer.Option(8765, min=1024, max=65535), database: Path | None = None,
              enable_sending: bool = typer.Option(False, '--enable-sending',
                                                  help='Allow send runs from the browser in this session. Pause and '
                                                       'every send gate still apply; the mailer is never resumed '
                                                       'automatically.'),
              open_browser: bool = typer.Option(False, '--open'),
              background: bool = typer.Option(False, '--background',
                                              help='Run without a console (the launcher, scripts/outreach-control.ps1):'
                                                   ' the sign-in link goes to a private instance record outside the '
                                                   'project folder, and the launcher stops it gracefully.')):
    """Local web dashboard on 127.0.0.1 for the mailer ledger. Prints a private sign-in link. One per workspace."""
    from app.dashboard import Dashboard
    if background:   # detached from the launcher: log to the instance folder from the very start
        from app import instance, mailer
        instance.redirect_output(mailer._root_of(_ledger(database)))
    try:
        Settings.load()
        server = Dashboard(_ledger(database), port=port, enable_sending=enable_sending)
        server.serve(open_browser=open_browser, background=background)
    except (ValueError, OSError) as exc:
        typer.echo(f'Dashboard not started: {exc}', err=True)
        raise typer.Exit(1) from None


@app.command('automation-requeue')
def automation_requeue(campaign: str = typer.Argument(..., help='Automatic campaign name.'),
                       operator: str = typer.Option(..., help='Your name (recorded with each requeue).'),
                       kind: list[str] = typer.Option(None, '--kind', help='Recoverable skip kind to requeue (repeat); '
                                                      'default: every recoverable kind.'),
                       execute: bool = typer.Option(False, '--execute', help='Apply; without it only reports.'),
                       database: Path | None = None):
    """Report every skipped contact with its classified reason, and requeue the recoverable ones (an earlier
    eligibility rule, a temporarily unavailable capture browser, a page larger than an earlier limit, a temporary
    provider problem, a website that gave no usable page when the imported record says enough, or a contact that
    needed evidence and whose CSV was imported again with it). Every check runs again from the start and finished
    briefs and designs are reused; sent or uncertain contacts are never requeued. The campaign is left stopped (or
    paused) until you press Start. Never sends."""
    from app import automation, mailer
    ledger = _ledger(database)

    def action():
        store = automation.Store(mailer._root_of(ledger))
        result = automation.requeue_skipped(store, ledger, campaign, operator, Settings.load().active_countries,
                                            kinds=kind or None, execute=execute)
        return {**result, 'skips': automation.skip_report(store, ledger, campaign)}
    _mail_execute(action)


@app.command('automation-attempts')
def automation_attempts(campaign: str = typer.Argument(..., help='Automatic campaign name.'),
                        operator: str = typer.Option(..., help='Your name (recorded with each restoration).'),
                        execute: bool = typer.Option(False, '--execute', help='Apply; without it only reports.'),
                        database: Path | None = None):
    """Report (and with --execute give back) attempts of unfinished contacts that were spent by failures that were
    not the contact's own: AI configuration or credentials, a local AI limit or lock, temporary provider availability,
    or unavailable renderer/capture infrastructure. Genuine content or evidence failures keep their attempts; sent,
    uncertain, ready, skipped and finished contacts are never touched (skipped ones: automation-requeue). The campaign
    must not be running and stays paused or stopped; the automation database is backed up first. Never sends."""
    from app import automation, mailer
    ledger = _ledger(database)

    def action():
        store = automation.Store(mailer._root_of(ledger))
        return automation.restore_attempts(store, campaign, operator, execute=execute)
    _mail_execute(action)


@app.command('automation-template')
def automation_template(campaign: str = typer.Argument(..., help='Automatic campaign name.'),
                        save: Path | None = typer.Option(None, '--save', help='JSON file with subject, body and '
                                                         'optional variants: saved as a new template version.'),
                        preview: bool = typer.Option(False, '--preview', help='Show personalized previews for actual '
                                                     'campaign contacts.'),
                        version: int | None = typer.Option(None, '--version', help='Template version to preview '
                                                           '(default: the activated one).'),
                        limit: int = typer.Option(8, '--limit', min=1, max=20, help='Previews to show.'),
                        operator: str | None = typer.Option(None, help='Your name (required to save).'),
                        note: str | None = typer.Option(None, help='Optional note saved with the version.'),
                        database: Path | None = None):
    """Campaign email templates for the template email-only mode. Without options: list the saved versions and the
    activated one. --save FILE: validate and save a new immutable version (not active until automation-mode
    activates it). --preview [--version N | --save FILE]: personalized previews for actual campaign contacts and the
    contacts the template cannot prepare. Never sends, prepares or approves anything."""
    from app import automation, email_templates, mailer
    ledger = _ledger(database)

    def action():
        store = automation.Store(mailer._root_of(ledger))
        draft = None
        if save is not None:
            draft = json.loads(save.read_text(encoding='utf-8'))
            if not isinstance(draft, dict):
                raise ValueError('automation_template_invalid: the file holds a JSON object with subject and body.')
        try:
            if preview:
                return automation.preview_template(store, ledger, campaign, version=version, body=draft, limit=limit)
            if draft is not None:
                if not operator:
                    raise ValueError('automation_template_operator: --operator is required to save a template.')
                return automation.save_template(store, campaign, draft, operator, note)
        except email_templates.TemplateInvalid as exc:
            raise ValueError(f'automation_template_invalid: {exc}') from None
        policy = store.policy(campaign)
        return {'campaign': campaign, 'mode': automation.mode(policy) if policy else None,
                'active': ((policy or {}).get('template') or {}).get('version'),
                'versions': store.templates(campaign), 'syntax': email_templates.describe(), 'emails_sent': 0}
    _mail_execute(action)


@app.command('automation-mode')
def automation_mode(campaign: str = typer.Argument(..., help='Automatic campaign name.'),
                    mode: str = typer.Option(..., '--mode', help='template_email (template email only) or '
                                             'ai_mockups (AI-assisted email and mockups).'),
                    operator: str = typer.Option(..., help='Your name (recorded as enabling the new policy version).'),
                    template_version: int | None = typer.Option(None, '--template-version',
                                                                help='Template version to activate (template_email).'),
                    sender: str | None = typer.Option(None, '--sender', help='Sender file name in '
                                                      'output/mailer-inputs (default: unchanged).'),
                    daily_sends: int | None = typer.Option(None, '--daily-sends', min=0, max=500,
                                                           help='Campaign sends per 24 hours; 0 = no additional '
                                                                'campaign daily cap.'),
                    send_interval: int | None = typer.Option(None, '--send-interval', min=10, max=86400,
                                                             help="Seconds between this campaign's sends (at least "
                                                                  '10; the mailbox pacing and Gmail limits still '
                                                                  'apply).'),
                    execute: bool = typer.Option(False, '--execute', help='Save the new policy version; without it '
                                                 'only checks.'),
                    database: Path | None = None):
    """Change the preparation mode, activated template, sender, campaign daily cap or send interval of an automatic
    campaign as a new policy version (the campaign-level authorization; nothing else changes). The campaign must not
    be running and nothing starts. Template email-only mode checks that the template prepares every unfinished contact first.
    Without --execute only the check runs. Contacts prepared under the other mode wait for automation-convert."""
    from app import automation, mailer
    ledger = _ledger(database)

    def action():
        store = automation.Store(mailer._root_of(ledger))
        policy = store.policy(campaign)
        if policy is None:
            raise ValueError('automation_policy_missing: no automatic campaign with that name.')
        limits = {k: v for k, v in (('daily_sends', daily_sends), ('min_interval_seconds', send_interval))
                  if v is not None} or None
        if not execute:
            check = {'campaign': campaign, 'execute': False, 'current_mode': automation.mode(policy),
                     'current_policy_version': policy['version'], 'requested_mode': mode, 'emails_sent': 0}
            if mode == 'template_email':
                number = template_version or (policy.get('template') or {}).get('version')
                record = store.template(campaign, number) if number else None
                if record is None:
                    raise ValueError('automation_template_missing: save a template (automation-template --save) and '
                                     'name it with --template-version.')
                failing, variants = automation.template_check(store, ledger, campaign, record, policy['lead_ids'],
                                                              automation._finished_ids(store, campaign))
                check.update(template_version=number, variants=variants, failing=failing,
                             ready_to_activate=not failing)
            return check
        return automation.activate(store, ledger, mailer._root_of(ledger), campaign, operator, mode_name=mode,
                                   active_countries=Settings.load().active_countries, template_version=template_version,
                                   sender=sender, limits=limits, confirm=campaign)
    _mail_execute(action)


@app.command('automation-convert')
def automation_convert(campaign: str = typer.Argument(..., help='Automatic campaign name.'),
                       operator: str = typer.Option(..., help='Your name (recorded with each conversion).'),
                       execute: bool = typer.Option(False, '--execute', help='Apply; without it only previews.'),
                       database: Path | None = None):
    """Preview (default) or apply the move of a campaign's contacts to its policy's preparation mode: contacts waiting
    at a step of the other mode, and contacts skipped or failed only because of a step that mode does not have.
    Sent, uncertain, replied, opted-out, suppressed and otherwise blocked contacts are never changed; unsent
    authorizations of converted contacts are revoked; both databases are backed up first. The campaign must not be
    running and stays paused or stopped. Never sends and never changes campaign membership."""
    from app import automation, mailer
    ledger = _ledger(database)

    def action():
        store = automation.Store(mailer._root_of(ledger))
        result = automation.convert(store, ledger, campaign, operator, Settings.load().active_countries,
                                    execute=execute)
        # Long lists stay readable: every group with each contact's reason.
        return result
    _mail_execute(action)


def _ai_root(database):
    from app import mailer
    ledger = _ledger(database)
    return ledger, mailer._root_of(ledger)


@app.command('ai-concept')
def ai_concept(lead: str = typer.Option(..., help='Contact (lead) ID.'),
               stage: str = typer.Option(..., help='brief, mockups, email or render (render again, no model request).'),
               evidence: list[str] = typer.Option(None, help='Captured evidence ID (repeat; for a new concept).'),
               solution: str | None = typer.Option(None, help='The proposed solution in your words (new concept).'),
               generation: str | None = typer.Option(None, help='Existing concept ID.'),
               parent: int | None = typer.Option(None, help='Revision to start from.'),
               change: str | None = typer.Option(None, help='Plain-language change request.'),
               asset: list[str] = typer.Option(None, help='Supplied picture ID embedded in the screens (repeat, at '
                                                          'most 3).'),
               reference_asset: list[str] = typer.Option(None, help='Supplied picture ID shown to the designer as a '
                                                                    'reference only, never embedded (repeat, at most 2).'),
               replay: str | None = typer.Option(None, help='CONCEPT:REVISION whose recorded answers are replayed '
                                                            'instead of live requests (no network, no cost).'),
               operator: str = typer.Option('CLI operator'), database: Path | None = None):
    """Run one AI concept stage: the same implementation the dashboard uses (records a new revision; never sends).

    Exit status: 0 the revision is complete; 2 a revision was recorded but needs attention (checks still fail, or the
    design could not be rendered yet); 1 nothing usable was produced (failed, cancelled or refused before starting)."""
    from app import ai_mockups, ai_provider
    ledger, root = _ai_root(database)
    try:
        config = ai_provider.load_config(root)
        if config is None:
            raise ValueError('ai_not_configured: copy config/ai.example.json to config/ai.json.')
        if replay:
            source_generation, source_revision = replay.split(':')
            calls = ai_mockups.load_revision(root, source_generation, int(source_revision))['provenance']['calls']
            provider = ai_provider.RecordedProvider(config, ai_provider.recorded_responses(calls), replay)
        else:
            state = ai_provider.status(root)
            if not state['ready'] and stage != 'render':
                raise ValueError('ai_not_ready: ' + ' '.join(state['problems']))
            provider = ai_provider.provider_for(config)
        params = {'stage': stage, 'lead_id': lead, 'generation_id': generation, 'parent_revision': parent,
                  'evidence_ids': list(evidence) if evidence else None, 'solution': solution, 'change_request': change,
                  'asset_ids': list(asset) if asset else None,
                  'reference_asset_ids': list(reference_asset) if reference_asset else None, 'operator': operator}
        record = ai_mockups.run_generation(ledger, root, params, provider, config,
                                           lambda message, level='info': typer.echo(f'[{level}] {message}'),
                                           lambda: False, operator=operator)
    except ai_mockups.RunCancelled:
        typer.echo('AI concept cancelled; the cancelled revision is recorded.', err=True)
        raise typer.Exit(1) from None
    except (ValueError, KeyError, OSError) as exc:
        typer.echo(f'AI concept stopped: {exc}', err=True)
        raise typer.Exit(1) from None
    record.pop('__failure__', None)
    typer.echo(json.dumps(record, indent=2))
    typer.echo(f"Revision folder: output/ai-concepts/{record['generation_id']}/revisions/{record['revision']:03d}")
    code = AI_EXIT.get(record['status'], 1)
    if code:
        typer.echo(f"Revision {record['revision']} is {record['status'].replace('_', ' ')}: {record.get('error')}",
                   err=True)
        raise typer.Exit(code)


AI_EXIT = {'complete': 0, 'needs_attention': 2, 'failed': 1, 'cancelled': 1}


@app.command('ai-repair')
def ai_repair(lead: str = typer.Option(...), generation: str = typer.Option(...), parent: int = typer.Option(...),
              desktop_html: Path = typer.Option(..., help='The corrected desktop HTML document.'),
              mobile_html: Path = typer.Option(..., help='The corrected mobile HTML document.'),
              note: str = typer.Option(..., help='What was changed by hand and why.'),
              operator: str = typer.Option(...), database: Path | None = None):
    """Record a manual repair of a design: your corrected HTML is sanitised, rendered and checked like any design (no
    model request) and kept as a new revision marked as a manual repair, with diffs against the received markup.
    Exit status as ai-concept."""
    from app import ai_mockups, ai_provider
    ledger, root = _ai_root(database)
    try:
        config = ai_provider.load_config(root)
        if config is None:
            raise ValueError('ai_not_configured: copy config/ai.example.json to config/ai.json.')
        params = {'stage': 'render', 'lead_id': lead, 'generation_id': generation, 'parent_revision': parent,
                  'operator': operator, 'manual_repair': {'desktop_html': desktop_html.read_text(encoding='utf-8'),
                                                          'mobile_html': mobile_html.read_text(encoding='utf-8'),
                                                          'note': note}}
        record = ai_mockups.run_generation(ledger, root, params, ai_mockups._OperatorProvider(), config,
                                           lambda message, level='info': typer.echo(f'[{level}] {message}'),
                                           lambda: False, operator=operator)
    except (ValueError, KeyError, OSError) as exc:
        typer.echo(f'Manual repair stopped: {exc}', err=True)
        raise typer.Exit(1) from None
    record.pop('__failure__', None)
    typer.echo(json.dumps(record, indent=2))
    if code := AI_EXIT.get(record['status'], 1):
        typer.echo(f"Revision {record['revision']} is {record['status'].replace('_', ' ')}: {record.get('error')}", err=True)
        raise typer.Exit(code)


@app.command('ai-brief')
def ai_brief(lead: str = typer.Option(...), brief: Path = typer.Option(..., help='Brief JSON file.'),
             evidence: list[str] = typer.Option(None), solution: str | None = None, generation: str | None = None,
             parent: int | None = None, operator: str = typer.Option(...), database: Path | None = None):
    """Record an operator-written or edited brief as a new revision (validated; no model request)."""
    from app import ai_mockups, ai_provider
    ledger, root = _ai_root(database)
    try:
        record = ai_mockups.save_brief(ledger, root, {
            'lead_id': lead, 'generation_id': generation, 'parent_revision': parent,
            'evidence_ids': list(evidence) if evidence else None, 'solution': solution,
            'brief': json.loads(brief.read_text(encoding='utf-8'))}, operator, ai_provider.load_config(root))
    except (ValueError, KeyError, OSError) as exc:
        typer.echo(f'Brief not saved: {exc}', err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(record, indent=2))


@app.command('ai-asset-add')
def ai_asset_add(file: Path = typer.Option(...), label: str = typer.Option(...), source: str = typer.Option(...),
                 public: bool = typer.Option(False, '--public', help='Reuse is permitted (default: private review only).'),
                 database: Path | None = None):
    """Add a picture the mockups may use (re-encoded in isolation; source and terms recorded)."""
    from app import ai_html
    _, root = _ai_root(database)
    try:
        typer.echo(json.dumps(ai_html.add_asset(root, file.read_bytes(), label, source, not public), indent=2))
    except (ValueError, OSError) as exc:
        typer.echo(f'Picture not added: {exc}', err=True)
        raise typer.Exit(1) from None


@app.command('ai-renderer-status')
def ai_renderer_status(smoke: bool = typer.Option(False, '--smoke', help='Also render one synthetic page (no business '
                                                                        'data) through the isolated renderer.')):
    """Whether the isolated HTML mockup renderer (Docker image outreach-render:1) is ready: Docker running, image
    present and built from the current worker (a no-render identity probe). --smoke also renders a synthetic page
    through the same path the dashboard uses and tells an unreachable engine (with the Docker context and endpoint
    diagnostics), a missing or outdated image and a failing render apart. Exit status 0 ready, 1 not ready."""
    from app import mockup_render
    renderer = mockup_render.DockerRenderer()
    state = mockup_render.smoke_check(renderer) if smoke else renderer.status(probe=True)
    typer.echo(json.dumps(state, indent=2))
    if not state['available']:
        raise typer.Exit(1)


@app.command('ai-request-cap')
def ai_request_cap(set_limit: int | None = typer.Option(None, '--set', help='New total cap of live provider requests '
                                                                          'for this workspace (explicit, recorded).'),
                   operator: str | None = None, note: str | None = None, database: Path | None = None):
    """Show (or explicitly set) the workspace's live provider request cap. Every attempt is counted before it is sent;
    the count is never reset. Replays of saved answers, operator edits and "render again" need no request."""
    from app import ai_mockups
    _, root = _ai_root(database)
    try:
        state = ai_mockups.set_request_cap(root, set_limit, operator, note) if set_limit is not None \
            else ai_mockups.request_cap(root)
    except ValueError as exc:
        typer.echo(f'Request cap not changed: {exc}', err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(state, indent=2))


def _from_working_folder(callback):
    """Paths typed on the command line are relative to the folder the command runs in, like any shell
    command. Paths stored in state and in JSON input files stay project-relative (app/paths.py)."""
    def absolute(value):
        return value.absolute() if isinstance(value, Path) else value
    @functools.wraps(callback)
    def run(**options):
        return callback(**{name: [absolute(x) for x in value] if isinstance(value, list) else absolute(value)
                           for name, value in options.items()})
    return run


for _command in app.registered_commands:
    _command.callback = _from_working_folder(_command.callback)
