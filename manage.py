from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from database import get_database_url
from services.form_config_service import FormConfigService
from services.form_draft_service import FormDraftService
from services.database_schema_service import (
    MIGRATION_HINT,
    check_database_schema,
    database_migration_status,
    redact_database_url,
    run_database_upgrade,
)
from validators.form_config_validator import FormConfigValidator


def validate_form(filename: str, skip_template_check: bool = False, template_root: str | Path | None = None) -> int:
    path = Path(filename)
    with path.open("r", encoding="utf-8") as handle:
        raw_config = json.load(handle)
    form_config = FormConfigService().normalize_form_config(raw_config)
    errors = FormConfigValidator(
        template_root=template_root or Path.cwd() / "templates",
        skip_template_check=skip_template_check,
    ).validate(form_config)
    if errors:
        print("Form config validation failed:")
        for error in errors:
            print(f"- {error}")
        return 1
    print("Form config validation passed.")
    return 0


def db_check(database_url: str | None = None) -> int:
    selected_url = str(database_url or get_database_url() or "").strip()
    if not selected_url:
        print("DATABASE_URL jest wymagany.")
        return 2
    try:
        migration_status = database_migration_status(selected_url)
        missing = check_database_schema(selected_url)
    except Exception as exc:
        print(
            f"Nie udało się sprawdzić schematu: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 2
    print(f"Database: {redact_database_url(selected_url)}")
    print(f"Alembic current: {', '.join(migration_status['current']) or '(brak)'}")
    print(f"Alembic head: {', '.join(migration_status['heads']) or '(brak)'}")
    print(f"Alembic state: {migration_status['state']}")
    if migration_status["state"] != "head":
        print(MIGRATION_HINT)
    if not missing:
        if migration_status["state"] == "head":
            print("Schemat rozszerzony jest aktualny.")
            return 0
        return 1
    print(MIGRATION_HINT)
    print("Tabela | Brakujące kolumny")
    print("--- | ---")
    for table_name, columns in missing.items():
        print(f"{table_name} | {', '.join(columns)}")
    return 1


def db_upgrade(database_url: str | None = None) -> int:
    selected_url = str(database_url or get_database_url() or "").strip()
    if not selected_url:
        print("DATABASE_URL jest wymagany.", file=sys.stderr)
        return 2
    try:
        run_database_upgrade(selected_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("Migracja zakończona: alembic upgrade head")
    return 0


def expire_form_drafts(database_url: str | None = None) -> int:
    selected_url = str(database_url or get_database_url() or "").strip()
    if not selected_url:
        print("DATABASE_URL jest wymagany.", file=sys.stderr)
        return 2
    from database import create_session_factory

    with create_session_factory(selected_url)() as db:
        count = FormDraftService.mark_expired(db)
    print(f"Oznaczono wygasłe wersje robocze: {count}")
    return 0


def purge_participant_tokens(database_url: str | None = None, *, retention_days: int = 30, dry_run: bool = False) -> int:
    selected_url = str(database_url or get_database_url() or "").strip()
    if not selected_url:
        print("DATABASE_URL jest wymagany.", file=sys.stderr)
        return 2
    from database import create_session_factory
    from services.access_token_service import AccessTokenService

    count = AccessTokenService(session_factory=create_session_factory(selected_url)).purge(
        retention_days=retention_days, dry_run=dry_run)
    print(f"{'Do usunięcia' if dry_run else 'Usunięto'} nieważne tokeny uczestników: {count}")
    return 0


PLAINTEXT_TOKENS_BASE = "20261224_0059"
PLAINTEXT_TOKENS_CLEARED = "20261224_0058"


def check_participant_tokens(database_url: str | None = None, *, after: bool = False) -> int:
    """Read-only checks before and after revision 20261224_0058 (SEC-021); prints counts only."""
    selected_url = str(database_url or get_database_url() or "").strip()
    if not selected_url:
        print("DATABASE_URL jest wymagany.", file=sys.stderr)
        return 2
    from sqlalchemy import func, select, text

    from database import create_session_factory
    from models import FormSubmission, ParticipantAccessToken
    from services.access_token_service import AccessTokenService

    counts = {"plaintext": 0, "missing": 0, "shared": 0}
    seen: set[str] = set()
    with create_session_factory(selected_url)() as db:
        revision = db.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
        digests = db.scalar(select(func.count()).select_from(ParticipantAccessToken))
        orphans = db.scalar(select(func.count()).select_from(ParticipantAccessToken).where(
            ParticipantAccessToken.submission_id.not_in(select(FormSubmission.id))))
        last_id = 0
        while True:
            rows = db.execute(select(FormSubmission.id, FormSubmission.access_token).where(
                FormSubmission.id > last_id, FormSubmission.access_token != "").order_by(FormSubmission.id).limit(500)).all()
            if not rows:
                break
            last_id = rows[-1].id
            hashes = {row.id: AccessTokenService.hash_token(row.access_token) for row in rows}
            owners = dict(db.execute(select(ParticipantAccessToken.token_hash, ParticipantAccessToken.submission_id).where(
                ParticipantAccessToken.token_hash.in_(set(hashes.values())))).all())
            for row_id, digest in hashes.items():
                counts["plaintext"] += 1
                if digest in seen or owners.get(digest, row_id) != row_id:
                    counts["shared"] += 1
                elif digest not in owners:
                    counts["missing"] += 1
                seen.add(digest)
    print(f"Rewizja bazy: {', '.join(revision) or 'brak'}")
    print(f"Skróty tokenów: {digests}, bez zgłoszenia: {orphans}")
    print(f"Jawne tokeny: {counts['plaintext']}, bez skrótu (uzupełni je migracja): {counts['missing']}, "
          f"wspólne dla kilku zgłoszeń (drugi link przestanie działać): {counts['shared']}")
    expected = PLAINTEXT_TOKENS_CLEARED if after else PLAINTEXT_TOKENS_BASE
    problems = []
    if revision != [expected]:
        problems.append(f"oczekiwana rewizja to {expected}")
    if orphans:
        problems.append("są skróty bez zgłoszenia")
    if after and counts["plaintext"]:
        problems.append("w bazie zostały jawne tokeny")
    if not after and counts["shared"]:
        problems.append("są tokeny wspólne dla kilku zgłoszeń")
    print("WYNIK: " + ("OK" if not problems else "; ".join(problems)))
    return 1 if problems else 0


def revoke_participant_links(submission_id: str, storage=None) -> int:
    """Revoke every link of one submission; the only way in the mode without a database (SEC-021)."""
    from services.access_token_service import AccessTokenService

    database_url = str(get_database_url() or "").strip() if storage is None else ""
    if database_url:
        from database import create_session_factory

        service = AccessTokenService(session_factory=create_session_factory(database_url))
        with service.session_factory() as db:
            from models import FormSubmission
            from sqlalchemy import select

            found = db.scalar(select(FormSubmission.id).where(FormSubmission.submission_id == submission_id))
    else:
        from repositories.submission_repository import CsvSubmissionRepository

        if storage is None:
            from services.nextcloud_storage import create_nextcloud_storage_from_env

            storage = create_nextcloud_storage_from_env()
        repository = CsvSubmissionRepository(storage, [Path(name).stem for name in storage.list_form_files()])
        service = AccessTokenService(row_store=repository)
        found = repository.get_by_id(submission_id)
    if not found:
        print("Nie znaleziono zgłoszenia.", file=sys.stderr)
        return 1
    print(f"Unieważnione linki: {service.revoke({'submission_id': submission_id})}")
    return 0


def reencrypt_mail_passwords(database_url: str | None = None, *, dry_run: bool = False) -> int:
    """Move stored SMTP passwords to the first key of MAIL_ENCRYPTION_KEYS (SEC-023)."""
    selected_url = str(database_url or get_database_url() or "").strip()
    if not selected_url:
        print("DATABASE_URL jest wymagany.", file=sys.stderr)
        return 2
    from config import Config
    from database import create_session_factory
    from services.mail_settings_service import MailSettingsService

    try:
        service = MailSettingsService(Config.SECRET_KEY, Config.MAIL_ENCRYPTION_KEYS, require_dedicated_key=True)
        with create_session_factory(selected_url).begin() as db:
            counts = service.reencrypt_passwords(db, dry_run=dry_run)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"{'Do zaszyfrowania' if dry_run else 'Zaszyfrowano'} nowym kluczem: {counts['reencrypted']}, "
          f"już aktualne: {counts['current']}, nieczytelne: {counts['unreadable']}")
    return 1 if counts["unreadable"] else 0


def split_csv_stores(storage=None, *, slug: str | None = None, confirm: bool = False) -> int:
    """Separate the data from the spreadsheet export in the mode without a database (SEC-022)."""
    if storage is None:
        from services.nextcloud_storage import create_nextcloud_storage_from_env

        storage = create_nextcloud_storage_from_env()
    slugs = [slug] if slug else sorted(Path(name).stem for name in storage.list_form_files())
    labels = {"empty": "brak danych", "already": "już rozdzielone", "ready": "do rozdzielenia",
              "converted": "rozdzielono (kopia oryginału w katalogu formularze-kopie-csv)", "export_stale": "do odświeżenia eksportu",
              "repaired": "odświeżono eksport"}
    failed = 0
    for name in slugs:
        try:
            print(f"{name}: {labels[storage.split_csv_store(name, dry_run=not confirm)]}")
        except Exception as exc:
            failed += 1
            print(f"{name}: błąd ({type(exc).__name__}), dane bez zmian: {exc}", file=sys.stderr)
    if not confirm:
        print("Tryb próbny. Zatrzymaj aplikację i dodaj --confirm, aby rozdzielić pliki.")
    return 1 if failed else 0


def process_workflow_deadlines() -> int:
    from scripts.process_deadlines import process_deadlines

    try:
        result = process_deadlines()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print("SLA deadlines: " + ", ".join(f"{key}={value}" for key, value in result.items()))
    return 0


def check_office_agreements() -> int:
    """Poll Nextcloud for pending per-training office agreements."""
    from types import SimpleNamespace
    from sqlalchemy import String, cast, or_, select
    from app import create_app
    from database import create_session_factory
    from models import Form, FormSubmission, SubmissionFile, SubmissionTraining
    from services.audit_log_service import pending_audit_state
    from services.office_signed_agreement_service import (
        INACTIVE_TRAINING_STATUSES, OFFICE_FINAL_TYPE, OfficeSignedAgreementError)

    app = create_app()
    database_url = str(app.config.get("DATABASE_URL") or "").strip()
    if not database_url:
        print("DATABASE_URL jest wymagany.", file=sys.stderr)
        return 2
    session_factory = create_session_factory(database_url)
    checked = accepted = errors = 0
    with app.app_context(), session_factory() as db:
        ids = db.execute(select(FormSubmission.id).join(
            SubmissionTraining, SubmissionTraining.submission_id == FormSubmission.id
        ).where(
            FormSubmission.deleted_at.is_(None),
            SubmissionTraining.status.not_in(INACTIVE_TRAINING_STATUSES | {"agreement_signed_by_office"}),
            or_(SubmissionTraining.is_locked.is_(True),
                SubmissionTraining.agreement_file_id.is_not(None),
                SubmissionTraining.status.in_({"agreement_uploaded_by_beneficiary",
                                               "agreement_waiting_for_office_signature", "locked"})),
        ).distinct()).scalars().all()
        audit_pending_ids = db.execute(select(FormSubmission.id).where(
            cast(FormSubmission.data_json, String).like('%"_audit_pending"%')
        )).scalars().all()
        final_ids = db.execute(select(SubmissionFile.submission_id).where(
            SubmissionFile.document_type == OFFICE_FINAL_TYPE,
            SubmissionFile.status == "signed",
        ).distinct()).scalars().all()
        pending_check_ids = set(ids)
        ids = list(dict.fromkeys([*ids, *audit_pending_ids, *final_ids]))
    for submission_pk in ids:
        with app.app_context(), session_factory() as db:
            try:
                submission = db.execute(select(FormSubmission).where(
                    FormSubmission.id == submission_pk).with_for_update(skip_locked=True)
                ).scalar_one_or_none()
                if submission is None:
                    continue
                audit = app.extensions["services"].audit_log_service
                pending = pending_audit_state(submission)
                if pending and pending.get("required_permission") == "system:office_agreement_check":
                    audit.write_pending(pending)
                    audit.clear_pending(submission, pending["operation_id"])
                    db.commit()
                audit.require_no_pending(submission)
                form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
                if form is None:
                    continue
                if submission_pk in pending_check_ids:
                    checked += 1
                    result = app.extensions["services"].office_signed_agreement_service.check(
                        db, form, submission,
                        actor=SimpleNamespace(id=None, email="system", role="system"),
                        email_requested=True)
                    if result.held_filenames and not result.found:
                        db.commit()
                    if result.found:
                        decision = result.decision_record
                        marker = audit.stage_pending(
                            submission, event_type="OFFICE_SIGNED_AGREEMENT_REGISTERED",
                            submission_id=submission.submission_id, form_slug=submission.form_slug,
                            old_value=decision.previous_status, new_value=result.final_status,
                            actor="system", metadata={"decision_id": decision.id,
                                                      "training_ids": list(result.training_ids),
                                                      "found_count": result.found_count},
                            required_permission="system:office_agreement_check",
                            operation_key=f"office-signed-agreement:{decision.id}")
                        db.commit()
                        audit.write_pending(marker)
                        audit.clear_pending(submission, marker["operation_id"])
                        db.commit()
                        accepted += result.found_count
                finals = db.execute(select(SubmissionFile).where(
                    SubmissionFile.submission_id == submission.id,
                    SubmissionFile.document_type == OFFICE_FINAL_TYPE,
                    SubmissionFile.status == "signed",
                )).scalars().all()
                for final in finals:
                    metadata = dict(final.signature_validation_result or {})
                    if metadata.get("assignment_status") != "EXACT_FILENAME_MATCH":
                        continue
                    if not metadata.get("office_signed_email_sent"):
                        if not str(submission.email or "").strip():
                            continue
                        mail = app.extensions["services"].mail_dispatch_service.dispatch_office_signed_agreement(
                            db=db, form=form, submission=submission, final_file=final,
                            storage=app.extensions["services"].document_service.storage)
                        # A prior SMTP success may have been committed before the metadata update.
                        if not mail.sent and mail.status == "skipped":
                            from models import EmailLog
                            import json
                            marker = json.dumps({"at_most_once_key": f"office-agreement-file:{final.id}",
                                                 "event_type": "agreement_signed_by_office",
                                                 "recipient": str(submission.email or "").strip()}, sort_keys=True)
                            sent_log = db.execute(select(EmailLog).where(
                                EmailLog.submission_id == submission.id,
                                EmailLog.administrator_message == marker,
                                EmailLog.status == "sent",
                            )).scalars().first()
                            if sent_log is not None:
                                mail = type(mail)("sent", mail.recipient, mail.subject, log=sent_log)
                            elif mail.log is None:
                                # Another worker holds the durable pending mail claim.
                                continue
                        if mail.log is not None and getattr(mail.log, "id", None) is None:
                            db.flush()
                        metadata.update(office_signed_email_sent=mail.sent,
                                        office_signed_email_log_id=getattr(mail.log, "id", None),
                                        office_signed_email_audit_pending=True,
                                        office_signed_email_status=mail.status)
                        final.signature_validation_result = metadata
                        db.commit()
                    if metadata.get("office_signed_email_audit_pending"):
                        from uuid import NAMESPACE_URL, uuid5
                        audit.log_event(
                            "OFFICE_SIGNED_AGREEMENT_EMAIL_SENT" if metadata.get("office_signed_email_sent")
                            else "OFFICE_SIGNED_AGREEMENT_EMAIL_FAILED",
                            submission.submission_id, submission.form_slug, actor="system",
                            metadata={"file_id": final.id,
                                      "email_log_id": metadata.get("office_signed_email_log_id"),
                                      "status": metadata.get("office_signed_email_status")},
                            event_id=str(uuid5(NAMESPACE_URL,
                                f"office-agreement-email:{final.id}:{metadata.get('office_signed_email_log_id')}")))
                        metadata["office_signed_email_audit_pending"] = False
                        final.signature_validation_result = metadata
                        db.commit()
            except OfficeSignedAgreementError:
                db.rollback()  # Explicit document stages have their own upload flow.
            except Exception:
                db.rollback()
                app.logger.exception("automatic_office_agreement_check_failed submission_pk=%s", submission_pk)
                errors += 1
    print(f"Office agreements: checked={checked}, accepted={accepted}, errors={errors}")
    return 1 if errors else 0


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    validate_parser = subparsers.add_parser("validate-form")
    validate_parser.add_argument("filename")
    validate_parser.add_argument("--skip-template-check", action="store_true")
    validate_parser.add_argument("--template-root")
    check_parser = subparsers.add_parser("db-check")
    check_parser.add_argument("--database-url")
    upgrade_parser = subparsers.add_parser("db-upgrade")
    upgrade_parser.add_argument("--database-url")
    expire_parser = subparsers.add_parser("drafts-expire")
    expire_parser.add_argument("--database-url")
    tokens_parser = subparsers.add_parser("participant-tokens-purge")
    tokens_parser.add_argument("--database-url")
    tokens_parser.add_argument("--retention-days", type=int, default=30)
    tokens_parser.add_argument("--dry-run", action="store_true")
    check_tokens = subparsers.add_parser("participant-tokens-check")
    check_tokens.add_argument("--database-url")
    check_tokens.add_argument("--after", action="store_true")
    revoke_parser = subparsers.add_parser("participant-links-revoke")
    revoke_parser.add_argument("submission_id")
    mail_parser = subparsers.add_parser("mail-passwords-reencrypt")
    mail_parser.add_argument("--database-url")
    mail_parser.add_argument("--dry-run", action="store_true")
    csv_parser = subparsers.add_parser("csv-store-split")
    csv_parser.add_argument("--slug")
    csv_parser.add_argument("--confirm", action="store_true")
    subparsers.add_parser("process-deadlines")
    subparsers.add_parser("check-office-agreements")
    args = parser.parse_args()
    if args.command == "validate-form":
        return validate_form(
            args.filename,
            skip_template_check=args.skip_template_check,
            template_root=args.template_root,
        )
    if args.command == "db-check":
        return db_check(args.database_url)
    if args.command == "db-upgrade":
        return db_upgrade(args.database_url)
    if args.command == "drafts-expire":
        return expire_form_drafts(args.database_url)
    if args.command == "participant-tokens-purge":
        return purge_participant_tokens(
            args.database_url, retention_days=args.retention_days, dry_run=args.dry_run)
    if args.command == "participant-tokens-check":
        return check_participant_tokens(args.database_url, after=args.after)
    if args.command == "participant-links-revoke":
        return revoke_participant_links(args.submission_id)
    if args.command == "mail-passwords-reencrypt":
        return reencrypt_mail_passwords(args.database_url, dry_run=args.dry_run)
    if args.command == "csv-store-split":
        return split_csv_stores(slug=args.slug, confirm=args.confirm)
    if args.command == "process-deadlines":
        return process_workflow_deadlines()
    if args.command == "check-office-agreements":
        return check_office_agreements()
    return 1


if __name__ == "__main__":
    sys.exit(main())
