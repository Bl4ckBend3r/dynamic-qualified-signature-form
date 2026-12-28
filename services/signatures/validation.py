"""Cryptographic validation of signed PDF files. INACTIVE: no upload path uses this module.

The application only detects signatures (``detector.detect_pdf_signature``). Kept for a later stage by the user's decision of 2026-12-24 (SEC-001);
``tests/test_signature_admission.py`` guards that nothing in the application imports it.

Three outcomes are kept apart, because the presence of a signature is not proof of
its validity:

* ``INVALID`` - conclusively broken (content, CMS signature, timestamp, revoked),
* ``REVIEW``  - intact, but trust could not be established; an officer has to decide,
* ``VALID``   - every signature is intact, trusted and has a conclusive revocation status.

``VALID`` never means "qualified": that needs a trusted-list lookup, which is not done here.
"""
from __future__ import annotations

import logging
from io import BytesIO
from pathlib import Path
from typing import Any

from asn1crypto import cms
from cryptography import x509
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.sign.diff_analysis import ModificationLevel
from pyhanko.sign.validation import validate_pdf_signature, validate_pdf_timestamp
from pyhanko.sign.validation.status import SignatureCoverageLevel
from pyhanko_certvalidator import ValidationContext

from services.documents.pdf_revision_service import allowed_profile_post_signature_update, compare_pdf_revision
from services.signatures import diagnostics
from services.signatures.detector import detect_pdf_signature
from services.signatures.trusted_profile import (
    TrustedProfileVerificationError,
    _certificate_signature_valid,
    _extract_pdf_signatures,
    _find_signer_certificate,
    _load_certificates,
    _load_signed_data,
    _signed_attributes_der,
    _signed_pdf_data,
    _verify_rsa_signature,
)

VERDICT_VALID = "VALID"
VERDICT_REVIEW = "REVIEW"
VERDICT_INVALID = "INVALID"

logger = logging.getLogger(__name__)

MAX_SIGNATURES = 20

REASONS = {
    "OK": "Podpis, integralność dokumentu i certyfikat zostały zweryfikowane.",
    "SIGNATURE_MALFORMED": "Pole podpisu nie zawiera poprawnego podpisu elektronicznego.",
    "SIGNATURE_BYTE_RANGE_INVALID": "Podpis nie obejmuje prawidłowo treści dokumentu.",
    "DOCUMENT_INTEGRITY_FAILURE": "Dokument został zmieniony po podpisaniu.",
    "DOCUMENT_MODIFICATION_NOT_ALLOWED": "Po podpisaniu zmieniono treść dokumentu.",
    "SIGNATURE_CRYPTOGRAPHIC_FAILURE": "Podpis elektroniczny jest nieprawidłowy.",
    "TIMESTAMP_CRYPTOGRAPHIC_FAILURE": "Znacznik czasu podpisu jest nieprawidłowy.",
    "CERTIFICATE_REVOKED": "Certyfikat użyty do podpisu został unieważniony.",
    "TOO_MANY_SIGNATURES": "Dokument zawiera zbyt wiele podpisów.",
    "CERTIFICATE_EXPIRED": "Certyfikat podpisu wygasł; nie potwierdzono ważności w chwili podpisania.",
    "REVOCATION_STATUS_UNKNOWN": "Nie udało się ustalić, czy certyfikat nie został unieważniony.",
    "CERTIFICATE_TRUST_FAILURE": "Wystawca certyfikatu nie jest na liście zaufanych.",
    "CERTIFICATE_TRUST_CONFIGURATION_MISSING": "Lista zaufanych wystawców nie jest skonfigurowana.",
}
DEFAULT_REVIEW_REASON = "Nie udało się jednoznacznie potwierdzić zaufania do podpisu."


def _timestamp_broken(status: Any) -> bool:
    return status is not None and (not status.intact or not status.valid)


def _profile_rsa_valid(pdf_bytes: bytes, signature: Any) -> bool:
    """Accept the DigestInfo encoding without NULL that Profil Zaufany uses and OpenSSL refuses."""
    try:
        signed_data = _load_signed_data(bytes(signature.pkcs7_content))
        signer_info = signed_data["signer_infos"][0]
        attributes, digest = _signed_attributes_der(signer_info)
        from hashlib import sha256
        if sha256(_signed_pdf_data(pdf_bytes, tuple(signature.byte_range))).digest() != digest:
            return False
        certificate = x509.load_der_x509_certificate(_find_signer_certificate(signed_data, signer_info).dump())
        return _verify_rsa_signature(certificate, signer_info["signature"].native, attributes)
    except (TrustedProfileVerificationError, ValueError, TypeError, KeyError):
        return False


def _modification_verdict(pdf_bytes: bytes, signature: Any) -> tuple[str, str]:
    """Changes made after signing: harmless viewer/archival updates or changed content."""
    end = int(signature.byte_range[2]) + int(signature.byte_range[3])
    revision = pdf_bytes[:end]
    if allowed_profile_post_signature_update(revision, pdf_bytes):
        return VERDICT_VALID, "OK"
    matches, reason, _ = compare_pdf_revision(revision, pdf_bytes)
    if matches or reason == "DOCUMENT_IDENTITY_UNCONFIRMED":
        return VERDICT_REVIEW, "DOCUMENT_MODIFICATION_UNCERTAIN"
    return VERDICT_INVALID, "DOCUMENT_MODIFICATION_NOT_ALLOWED"


def _contains_malformed_cms(pdf_bytes: bytes) -> bool:
    """Whether a signature declared as CMS holds anything else, e.g. filler bytes."""
    for signature in _extract_pdf_signatures(pdf_bytes):
        if signature.subfilter not in diagnostics.SUPPORTED_SUBFILTERS:
            continue
        try:
            info = cms.ContentInfo.load(signature.contents)
            if info["content_type"].native != "signed_data" or not len(info["content"]["signer_infos"]):
                return True
        except (ValueError, TypeError, KeyError):
            return True
    return False


def _integrity_verdict(pdf_bytes: bytes, signature: Any) -> tuple[str, str]:
    """Cryptographic state of one signature, independent of who issued the certificate."""
    context = ValidationContext(trust_roots=[], allow_fetching=False)
    if signature.sig_object_type == "/DocTimeStamp":
        try:
            status = validate_pdf_timestamp(signature, validation_context=context)
        except Exception as exc:
            logger.info("signature_timestamp_unverifiable error_type=%s", type(exc).__name__)
            return VERDICT_REVIEW, "TRUST_STATUS_INDETERMINATE"
        if _timestamp_broken(status):
            return VERDICT_INVALID, "TIMESTAMP_CRYPTOGRAPHIC_FAILURE"
        return VERDICT_VALID, "OK"
    try:
        status = validate_pdf_signature(signature, signer_validation_context=context)
    except Exception as exc:
        logger.info("signature_integrity_unverifiable error_type=%s", type(exc).__name__)
        return VERDICT_REVIEW, "VERIFIER_EXCEPTION"
    if not status.intact:
        return VERDICT_INVALID, "DOCUMENT_INTEGRITY_FAILURE"
    if not status.valid and not _profile_rsa_valid(pdf_bytes, signature):
        return VERDICT_INVALID, "SIGNATURE_CRYPTOGRAPHIC_FAILURE"
    if status.coverage == SignatureCoverageLevel.UNCLEAR:
        return VERDICT_INVALID, "SIGNATURE_BYTE_RANGE_INVALID"
    if _timestamp_broken(status.timestamp_validity) or _timestamp_broken(status.content_timestamp_validity):
        return VERDICT_INVALID, "TIMESTAMP_CRYPTOGRAPHIC_FAILURE"
    if status.coverage == SignatureCoverageLevel.ENTIRE_FILE and status.docmdp_ok is not False:
        return VERDICT_VALID, "OK"
    if status.docmdp_ok and status.modification_level != ModificationLevel.OTHER:
        return VERDICT_VALID, "OK"
    return _modification_verdict(pdf_bytes, signature)


def _embedded_certificates(signatures: list[Any]) -> list[x509.Certificate]:
    """Every certificate the uploader could have put in the signatures and their timestamps."""
    found: list[x509.Certificate] = []

    def collect(signed_data: Any) -> None:
        for choice in signed_data["certificates"]:
            if choice.name == "certificate":
                found.append(x509.load_der_x509_certificate(choice.chosen.dump()))
        for signer in signed_data["signer_infos"]:
            for group in ("signed_attrs", "unsigned_attrs"):
                attributes = signer[group]
                for attribute in attributes if attributes.native is not None else ():
                    if attribute["type"].native in {"signature_time_stamp_token", "content_time_stamp"}:
                        for token in attribute["values"]:
                            collect(token["content"])

    for signature in signatures:
        collect(cms.ContentInfo.load(bytes(signature.pkcs7_content))["content"])
    return found


def _fetching_is_safe(signatures: list[Any]) -> bool:
    """Allow OCSP/CRL downloads only for certificates issued by a configured authority.

    The addresses come from the certificates in the uploaded file. Without this check a
    self-made certificate would let the uploader choose where the server connects (SSRF).
    """
    try:
        authorities = _load_certificates([
            *diagnostics._configured_paths("SIGNATURE_TRUST_ROOTS"),
            *diagnostics._configured_paths("SIGNATURE_INTERMEDIATE_CERTS"),
        ])
        certificates = _embedded_certificates(signatures)
        return bool(authorities and certificates) and all(
            certificate in authorities
            or any(
                certificate.issuer == authority.subject and _certificate_signature_valid(certificate, authority)
                for authority in authorities
            )
            for certificate in certificates
        )
    except Exception as exc:
        logger.info("signature_fetching_disabled error_type=%s", type(exc).__name__)
        return False


def _trust_verdict(pdf_path: Path, signatures: list[Any]) -> tuple[str, str, dict[str, Any]]:
    """Chain, revocation and timestamp trust from the existing cryptographic verifier."""
    gate = diagnostics.FETCHING_PERMITTED.set(_fetching_is_safe(signatures))
    try:
        details = diagnostics._verify_signed_pdf_legacy(pdf_path)
    finally:
        diagnostics.FETCHING_PERMITTED.reset(gate)
    entries = details.get("signatures") or []
    secondary = (details.get("secondary_backend") or {}).get("signatures") or []
    if any(item.get("revoked") is True for item in [*entries, *secondary]):
        return VERDICT_INVALID, "CERTIFICATE_REVOKED", details
    reason = str(details.get("reason_code") or "TRUST_STATUS_INDETERMINATE")
    if (
        diagnostics._legacy_signature_verification_result(details) != "VALID_SIGNATURE"
        or not all(diagnostics._signature_technical_passed(item) for item in entries)
    ):
        return VERDICT_REVIEW, "TRUST_STATUS_INDETERMINATE" if reason in {"OK", "VALID_SIGNATURE"} else reason, details
    backend = details.get("verifier_backend")
    # The Profil Zaufany verifier checks no revocation data: pyHanko has to confirm it.
    if (
        backend == "trusted_profile_minimal_cms"
        and (details.get("secondary_backend") or {}).get("result") != "VALID_SIGNATURE"
    ) or (
        backend == "mixed_profile_pyhanko" and any(item.get("revocation_status") != "VALID" for item in entries)
    ):
        return VERDICT_REVIEW, "REVOCATION_STATUS_UNKNOWN", details
    return VERDICT_VALID, "OK", details


def _assess(pdf_path: Path, pdf_bytes: bytes) -> tuple[str, str, dict[str, Any], int]:
    try:
        if _contains_malformed_cms(pdf_bytes):
            return VERDICT_INVALID, "SIGNATURE_MALFORMED", {}, 0
        with BytesIO(pdf_bytes) as stream:
            signatures = list(PdfFileReader(stream).embedded_signatures)
            if not signatures:
                return VERDICT_INVALID, "SIGNATURE_MALFORMED", {}, 0
            if len(signatures) > MAX_SIGNATURES:
                return VERDICT_INVALID, "TOO_MANY_SIGNATURES", {}, len(signatures)
            verdicts = [_integrity_verdict(pdf_bytes, signature) for signature in signatures]
            # One broken signature is enough: a later valid one does not repair it.
            for wanted in (VERDICT_INVALID, VERDICT_REVIEW):
                reason = next((reason for verdict, reason in verdicts if verdict == wanted), None)
                if reason:
                    return wanted, reason, {}, len(signatures)
            verdict, reason, details = _trust_verdict(pdf_path, signatures)
            return verdict, reason, details, len(signatures)
    except Exception as exc:
        logger.warning("signature_validation_unavailable error_type=%s", type(exc).__name__)
        return VERDICT_REVIEW, "SIGNATURE_PROCESSING_ERROR", {}, 0


_DETAIL_KEYS = (
    "signature_type", "detected_signature_type", "certificate_chain_valid", "revocation_status",
    "timestamp_valid", "timestamp_status", "validated_at", "signatures",
)


def validate_signed_pdf(pdf_path: Path | bytes) -> dict[str, Any]:
    """Structural detection plus the admission verdict described in the module docstring."""
    result = detect_pdf_signature(pdf_path)
    if result.get("result") != "SIGNATURE_PRESENT":
        return result
    if isinstance(pdf_path, bytes):
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as handle:
            path = Path(handle.name)
            handle.write(pdf_path)
        try:
            verdict, reason, details, count = _assess(path, pdf_path)
        finally:
            path.unlink(missing_ok=True)
    else:
        verdict, reason, details, count = _assess(Path(pdf_path), Path(pdf_path).read_bytes())
    result.update({key: details[key] for key in _DETAIL_KEYS if key in details})
    result.update(
        verifier_backend=details.get("verifier_backend") or "pyhanko_integrity",
        signature_count=count or result.get("signature_count"),
        signature_verdict=verdict,
        reason_code=reason,
        reason=REASONS.get(reason, DEFAULT_REVIEW_REASON),
        qualified_status="NOT_CONFIRMED",
        validation_status={VERDICT_VALID: "VALID", VERDICT_REVIEW: "INDETERMINATE", VERDICT_INVALID: "INVALID"}[verdict],
        cryptographic_valid=None if verdict == VERDICT_REVIEW and not details else verdict != VERDICT_INVALID,
        document_integrity_valid=None if verdict == VERDICT_REVIEW and not details else verdict != VERDICT_INVALID,
    )
    if verdict == VERDICT_INVALID:
        # Revocation says nothing about the content; every other reason is about it.
        result["cryptographic_valid"] = result["document_integrity_valid"] = reason == "CERTIFICATE_REVOKED"
    return result
