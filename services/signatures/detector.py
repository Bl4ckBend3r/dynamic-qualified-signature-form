from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any

from pypdf import PdfReader
from pypdf.generic import DictionaryObject

def _normalize_pdf_value(value: Any) -> str:
    if value is None:
        return ""

    try:
        return str(value)
    except Exception:
        return ""


def _extract_pdf_signature(pdf_path: Path | bytes) -> dict[str, Any] | None:
    if isinstance(pdf_path, bytes):
        reader = PdfReader(BytesIO(pdf_path))
        pdf_size = len(pdf_path)
    else:
        reader = PdfReader(str(pdf_path))
        pdf_size = Path(pdf_path).stat().st_size

    root = reader.trailer["/Root"]

    if "/AcroForm" not in root:
        return None

    acro_form = root["/AcroForm"]
    fields = acro_form.get("/Fields", [])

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

        return {
            "contents": contents_bytes,
            "name": _normalize_pdf_value(signature_dict.get("/Name")),
            "reason": _normalize_pdf_value(signature_dict.get("/Reason")),
            "date": _normalize_pdf_value(signature_dict.get("/M")),
            "filter": _normalize_pdf_value(signature_dict.get("/Filter")),
            "subfilter": _normalize_pdf_value(signature_dict.get("/SubFilter")),
            "byte_range": byte_range,
        }

    return None


def detect_pdf_signature(pdf_path: Path | bytes) -> dict[str, Any]:
    """Detect a filled PDF signature field; do not validate its authenticity."""
    result = {
        "result": "NO_SIGNATURE", "validation_status": "UNSIGNED",
        "reason_code": "NO_SIGNATURE", "is_signed": False,
        "signature_count": 0, "signatures": [], "verifier_backend": "pypdf_structure",
        "cryptographic_valid": None, "document_integrity_valid": None,
        "certificate_chain_valid": None, "provider_allowed": None,
    }
    try:
        signature = _extract_pdf_signature(pdf_path)
    except Exception as exc:
        result.update(result="VERIFICATION_ERROR", validation_status="ERROR",
                      reason_code="PDF_READ_ERROR", reason=f"Nie udało się odczytać PDF: {exc.__class__.__name__}.")
        return result
    if signature is None:
        result["reason"] = "PDF nie zawiera wypełnionego pola podpisu."
        return result
    result.update(result="SIGNATURE_PRESENT", validation_status="PRESENT",
                  reason_code="SIGNATURE_PRESENT", reason="Wykryto podpis elektroniczny.",
                  is_signed=True, signature_count=1, is_valid_structure=True,
                  byte_range_valid=True, pdf_signature_name=signature["name"],
                  pdf_signature_subfilter=signature["subfilter"])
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
    """Classify structural presence separately from storage errors."""
    if verification.get("result") == "SIGNATURE_PRESENT" or verification.get("validation_status") == "PRESENT":
        return "SIGNATURE_PRESENT"
    if verification.get("result") == "NO_SIGNATURE" or verification.get("validation_status") == "UNSIGNED":
        return "NO_SIGNATURE"
    return "VERIFICATION_ERROR"


def verify_signed_pdf(pdf_path: Path | bytes) -> dict:
    return detect_pdf_signature(pdf_path)


def verify_signed_pdf_bytes(pdf_bytes: bytes) -> dict:
    return verify_signed_pdf(pdf_bytes)
