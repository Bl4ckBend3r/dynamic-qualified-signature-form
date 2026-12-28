"""SEC-001: signature detection, and the inactive cryptographic validator kept for later."""
import re
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfWriter

from services.signatures import diagnostics
from services.signatures.detector import detect_pdf_signature, signature_verification_result
from services.signatures.validation import validate_signed_pdf
from test_signature_verifier import (  # noqa: F401 - fixtures
    _append_pdf_revision,
    _replace_pdf_cms,
    certificate_chain_signed_pdf_factory,
    signed_pdf_factory,
)


def blank_pdf():
    output = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize('provider', ['mszafir', 'qualified_other', 'profil_zaufany'])
def test_trusted_signature_is_valid_but_never_called_qualified(signed_pdf_factory, provider):
    result = validate_signed_pdf(signed_pdf_factory(blank_pdf(), provider))
    assert (result['signature_verdict'], result['reason_code']) == ('VALID', 'OK')
    assert result['qualified_status'] == 'NOT_CONFIRMED'


@pytest.mark.parametrize('roots', ['', 'missing-file.pem'])
def test_unknown_trust_goes_to_review(signed_pdf_factory, monkeypatch, roots):
    signed = signed_pdf_factory(blank_pdf())
    monkeypatch.setenv('SIGNATURE_TRUST_ROOTS', roots)
    result = validate_signed_pdf(signed)
    assert result['signature_verdict'] == 'REVIEW'


def test_tampering_is_rejected_even_without_trust_configuration(signed_pdf_factory, monkeypatch):
    signed = signed_pdf_factory(blank_pdf())
    monkeypatch.setenv('SIGNATURE_TRUST_ROOTS', '')
    tampered = signed.replace(b'200', b'300', 1)
    assert tampered != signed
    result = validate_signed_pdf(tampered)
    assert (result['signature_verdict'], result['reason_code']) == ('INVALID', 'DOCUMENT_INTEGRITY_FAILURE')


def test_forged_cms_signature_value_is_rejected(signed_pdf_factory):
    def flip(signer):
        value = bytearray(signer['signature'].native)
        value[-1] ^= 1
        signer['signature'] = bytes(value)
    result = validate_signed_pdf(_replace_pdf_cms(signed_pdf_factory(blank_pdf()), flip))
    assert (result['signature_verdict'], result['reason_code']) == ('INVALID', 'SIGNATURE_CRYPTOGRAPHIC_FAILURE')


def test_filler_bytes_in_signature_field_are_rejected(signed_pdf_factory):
    signed = signed_pdf_factory(blank_pdf())
    start = signed.index(b'/Contents <') + len(b'/Contents <')
    end = signed.index(b'>', start)
    forged = signed[:start] + b'9f' * ((end - start) // 2) + signed[end:]
    assert len(forged) == len(signed)
    result = validate_signed_pdf(forged)
    assert (result['signature_verdict'], result['reason_code']) == ('INVALID', 'SIGNATURE_MALFORMED')


def test_page_changed_after_signing_is_rejected(signed_pdf_factory):
    changed = _append_pdf_revision(signed_pdf_factory(blank_pdf()), change_page=True)
    result = validate_signed_pdf(changed)
    assert (result['signature_verdict'], result['reason_code']) == ('INVALID', 'DOCUMENT_MODIFICATION_NOT_ALLOWED')


def test_every_signature_counts(signed_pdf_factory, monkeypatch):
    first = signed_pdf_factory(blank_pdf(), field_name='First')
    both = signed_pdf_factory(first, field_name='Second')
    result = validate_signed_pdf(both)
    assert (result['signature_verdict'], result['signature_count']) == ('VALID', 2)
    # Only the second signer is trusted: a good last signature does not vouch for the first.
    import os
    monkeypatch.setenv('SIGNATURE_TRUST_ROOTS', os.environ['SIGNATURE_TRUST_ROOTS'].split(';')[-1])
    assert validate_signed_pdf(both)['signature_verdict'] == 'REVIEW'
    broken_first = signed_pdf_factory(first.replace(b'200', b'300', 1), field_name='Second')
    assert validate_signed_pdf(broken_first)['signature_verdict'] == 'INVALID'


def test_downloads_are_off_for_certificates_of_unknown_issuers(signed_pdf_factory, monkeypatch):
    """The OCSP/CRL addresses in a self-made certificate must not steer the server (SSRF)."""
    seen = []
    original = diagnostics.build_signature_validation_context

    def capture(configuration=None):
        configuration = configuration or diagnostics.load_signature_trust_configuration()
        seen.append(configuration.allow_fetching)
        return original(diagnostics.SignatureTrustConfiguration(
            configuration.trust_roots, configuration.intermediate_certs, configuration.crls, False))

    monkeypatch.setattr(diagnostics, 'build_signature_validation_context', capture)
    monkeypatch.setenv('SIGNATURE_ALLOW_FETCHING', 'true')
    stranger = signed_pdf_factory(blank_pdf(), field_name='Stranger')
    import os
    stranger_root = os.environ['SIGNATURE_TRUST_ROOTS']
    trusted = signed_pdf_factory(blank_pdf(), field_name='Known')
    monkeypatch.setenv('SIGNATURE_TRUST_ROOTS', os.environ['SIGNATURE_TRUST_ROOTS'].replace(stranger_root + ';', ''))
    validate_signed_pdf(stranger)
    assert seen and not any(seen)
    seen.clear()
    validate_signed_pdf(trusted)
    assert seen and all(seen)
    assert diagnostics.FETCHING_PERMITTED.get() is True


def test_unsigned_pdf_and_old_records_keep_their_meaning():
    assert signature_verification_result(validate_signed_pdf(blank_pdf())) == 'NO_SIGNATURE'
    assert signature_verification_result({'validation_status': 'PRESENT'}) == 'SIGNATURE_PRESENT'


def test_validator_is_not_used_by_the_application():
    root = Path(__file__).resolve().parents[1]
    # manage.py and the diagnostic script are run by hand; the validator may use its own backend.
    files = [root / 'app.py', *(root / 'routes').rglob('*.py'), *(root / 'services').rglob('*.py')]
    users = [path.name for path in files if path.name != 'validation.py'
             and re.search(r'signatures\.validation|validate_signed_pdf|_verify_signed_pdf_legacy\(pdf',
                           path.read_text(encoding='utf-8'))]
    assert users == ['diagnostics.py']


def test_detection_reports_presence_only(signed_pdf_factory, monkeypatch):
    signed = signed_pdf_factory(blank_pdf())
    both = signed_pdf_factory(signed, field_name='Second')
    monkeypatch.setattr('socket.socket.connect', lambda *_args: pytest.fail('detection must not use the network'))
    one = detect_pdf_signature(signed)
    assert (one['result'], one['signature_count'], one['reason']) == (
        'SIGNATURE_PRESENT', 1, 'Wykryto podpis elektroniczny.')
    assert one['cryptographic_valid'] is one['document_integrity_valid'] is one['certificate_chain_valid'] is None
    # A changed document still contains a signature: that is all the system claims.
    assert detect_pdf_signature(signed.replace(b'200', b'300', 1))['result'] == 'SIGNATURE_PRESENT'
    two = detect_pdf_signature(both)
    assert (two['signature_count'], len(two['signatures']), two['reason']) == (2, 2, 'Wykryto podpisy elektroniczne.')


@pytest.mark.parametrize('content', [b'', b'%PDF-1.7\n', b'%PDF-1.7\n' + b'\x00\xff' * 500, b'not a pdf'])
def test_damaged_file_is_not_called_signed_or_unsigned(content):
    result = detect_pdf_signature(content)
    assert (result['result'], result['is_signed'], result['reason']) == (
        'VERIFICATION_ERROR', False, 'Nie udało się ustalić obecności podpisu.')


def test_truncated_signed_file_never_raises(signed_pdf_factory):
    signed = signed_pdf_factory(blank_pdf())
    for size in range(0, len(signed), max(1, len(signed) // 25)):
        assert detect_pdf_signature(signed[:size])['result'] in {'VERIFICATION_ERROR', 'NO_SIGNATURE'}


def test_document_timestamp_is_not_a_signature(signed_pdf_factory):
    signed = signed_pdf_factory(blank_pdf())
    subfilter = detect_pdf_signature(signed)['pdf_signature_subfilter'].encode()
    stamp = signed.replace(subfilter, b'/ETSI.RFC3161'.ljust(len(subfilter)), 1)
    assert stamp != signed
    assert detect_pdf_signature(stamp)['reason'] == 'Nie wykryto podpisu elektronicznego.'
