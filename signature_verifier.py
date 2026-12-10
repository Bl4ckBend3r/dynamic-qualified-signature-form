"""Backward-compatible PDF signature interface."""

from services.signatures.detector import (
    detect_pdf_signature,
    resolve_signature_policy,
    signature_verification_result,
    verify_signed_pdf,
    verify_signed_pdf_bytes,
)
from services.signatures.diagnostics import (
    PROJECT_ROOT,
    SignatureTrustConfiguration,
    SignatureTrustConfigurationError,
    PyHankoSignatureBackend,
    build_signature_validation_context,
    check_signature_trust_configuration,
    load_signature_trust_configuration,
    load_x509_certificate,
    _verify_signed_pdf_legacy,
    _legacy_signature_verification_result,
)
