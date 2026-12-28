from __future__ import annotations

import logging
from io import BytesIO
from pathlib import Path
from typing import Any

from pypdf import PdfReader
from pypdf.generic import DictionaryObject

logger = logging.getLogger(__name__)

MAX_TEXT = 200
MAX_LISTED_SIGNATURES = 20
DETECTION_NOTICE = (
    "System wykrywa obecność podpisów elektronicznych, ale nie weryfikuje ich ważności "
    "ani kwalifikowanego charakteru."
)


def _normalize_pdf_value(value: Any) -> str:
    if value is None:
        return ""

    try:
        return str(value)
    except Exception:
        return ""


def _extract_pdf_signatures(pdf_path: Path | bytes) -> list[dict[str, Any]]:
    """Every filled signature field; contents are read, never validated."""
    if isinstance(pdf_path, bytes):
        reader = PdfReader(BytesIO(pdf_path))
        pdf_size = len(pdf_path)
    else:
        reader = PdfReader(str(pdf_path))
        pdf_size = Path(pdf_path).stat().st_size

    root = reader.trailer["/Root"]

    if "/AcroForm" not in root:
        return []

    acro_form = root["/AcroForm"]
    fields = acro_form.get("/Fields", [])

    found = []
    seen_ranges = set()
    pending = [(field_ref, None) for field_ref in fields]
    visited = set()
    while pending:
        field_ref, inherited_type = pending.pop(0)
        field = field_ref.get_object()
        if id(field) in visited:
            continue
        visited.add(id(field))
        field_type = field.get("/FT", inherited_type)
        pending.extend((child, field_type) for child in field.get("/Kids", []))
        if field_type != "/Sig":
            continue

        signature_dict = field.get("/V")
        if not signature_dict:
            continue
        signature_dict = signature_dict.get_object()
        if not isinstance(signature_dict, DictionaryObject):
            continue
        # A document timestamp uses the same kind of field but nobody signed it.
        if signature_dict.get("/Type") == "/DocTimeStamp" or signature_dict.get("/SubFilter") == "/ETSI.RFC3161":
            continue

        contents = signature_dict.get("/Contents")
        if not contents:
            continue
        try:
            contents_bytes = bytes(contents)
            byte_range = [int(value) for value in signature_dict.get("/ByteRange", [])]
        except (TypeError, ValueError):
            continue
        if not contents_bytes.strip(b"\x00") or len(byte_range) != 4:
            continue
        start, first_length, second_start, second_length = byte_range
        if not (start == 0 and 0 < first_length < second_start
                and second_length > 0 and second_start + second_length <= pdf_size):
            continue
        if tuple(byte_range) in seen_ranges:  # Two fields pointing at one signature.
            continue
        seen_ranges.add(tuple(byte_range))

        found.append({
            "contents": contents_bytes,
            "name": _normalize_pdf_value(signature_dict.get("/Name")),
            "reason": _normalize_pdf_value(signature_dict.get("/Reason")),
            "date": _normalize_pdf_value(signature_dict.get("/M")),
            "filter": _normalize_pdf_value(signature_dict.get("/Filter")),
            "subfilter": _normalize_pdf_value(signature_dict.get("/SubFilter")),
            "byte_range": byte_range,
        })

    return found


def _extract_pdf_signature(pdf_path: Path | bytes) -> dict[str, Any] | None:
    return next(iter(_extract_pdf_signatures(pdf_path)), None)


def detection_message(result: str, signature_count: int = 1) -> str:
    """The only wording shown to users about signatures: presence, never validity."""
    if result == "SIGNATURE_PRESENT":
        return "Wykryto podpisy elektroniczne." if signature_count > 1 else "Wykryto podpis elektroniczny."
    if result == "NO_SIGNATURE":
        return "Nie wykryto podpisu elektronicznego."
    return "Nie udało się ustalić obecności podpisu."


def detect_pdf_signature(pdf_path: Path | bytes) -> dict[str, Any]:
    """Detect filled PDF signature fields; do not validate their authenticity."""
    result = {
        "result": "NO_SIGNATURE", "validation_status": "UNSIGNED",
        "reason_code": "NO_SIGNATURE", "is_signed": False,
        "signature_count": 0, "signatures": [], "verifier_backend": "pypdf_structure",
        "cryptographic_valid": None, "document_integrity_valid": None,
        "certificate_chain_valid": None, "provider_allowed": None,
    }
    try:
        signatures = _extract_pdf_signatures(pdf_path)
    except Exception as exc:
        logger.info("signature_detection_unreadable error_type=%s", type(exc).__name__)
        result.update(result="VERIFICATION_ERROR", validation_status="ERROR",
                      reason_code="PDF_READ_ERROR", reason=detection_message("VERIFICATION_ERROR"))
        return result
    if not signatures:
        result["reason"] = detection_message("NO_SIGNATURE")
        return result
    first = signatures[0]
    result.update(result="SIGNATURE_PRESENT", validation_status="PRESENT",
                  reason_code="SIGNATURE_PRESENT",
                  reason=detection_message("SIGNATURE_PRESENT", len(signatures)),
                  is_signed=True, signature_count=len(signatures), is_valid_structure=True,
                  byte_range_valid=True, pdf_signature_name=first["name"][:MAX_TEXT],
                  pdf_signature_subfilter=first["subfilter"][:MAX_TEXT],
                  # Texts written in the file by its author, so nothing here is confirmed.
                  signatures=[{"declared_name": item["name"][:MAX_TEXT], "subfilter": item["subfilter"][:MAX_TEXT]}
                              for item in signatures[:MAX_LISTED_SIGNATURES]])
    return result


def resolve_signature_policy(verification, allowed_signatures=None):
    """Keep legacy diagnostic keys without evaluating form type lists."""
    kind = verification.get("signature_type")
    if not kind:
        kind = "mszafir" if verification.get("is_szafir_signature") else "profil_zaufany" if verification.get("is_trusted_profile_signature") else "unknown"
    detected = kind
    signatures = verification.get("signatures") or []
    for item in signatures:
        item["policy_allowed"] = None
    return {
        "detected_signature_type": detected,
        "verifier_backend": verification.get("verifier_backend") or "pyhanko_pdf_cms",
        "signature_type_allowed": None,
        "provider_allowed": None,
    }


def signature_verification_result(verification, allowed_signatures=None):
    """Classify structural presence separately from read errors."""
    if verification.get("result") == "SIGNATURE_PRESENT" or verification.get("validation_status") == "PRESENT":
        return "SIGNATURE_PRESENT"
    if verification.get("result") == "NO_SIGNATURE" or verification.get("validation_status") == "UNSIGNED":
        return "NO_SIGNATURE"
    return "VERIFICATION_ERROR"


def detection_status_message(verification) -> str:
    """Wording for a stored or fresh result, taken from its code and never from its saved text."""
    verification = verification or {}
    return detection_message(
        signature_verification_result(verification), int(verification.get("signature_count") or 1))


def verify_signed_pdf(pdf_path: Path | bytes) -> dict:
    return detect_pdf_signature(pdf_path)


def verify_signed_pdf_bytes(pdf_bytes: bytes) -> dict:
    return verify_signed_pdf(pdf_bytes)
