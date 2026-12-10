from io import BytesIO

from pypdf import PdfWriter

from services.signatures.detector import detect_pdf_signature


def unsigned_pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_unsigned_pdf_is_not_signed():
    result = detect_pdf_signature(unsigned_pdf())
    assert result["result"] == "NO_SIGNATURE"
    assert result["is_signed"] is False


def test_signature_text_markers_are_not_a_signature():
    content = unsigned_pdf() + (
        b"\n% mObywatel /Type /Sig "
        b"/SubFilter /adbe.pkcs7.detached\n"
    )
    result = detect_pdf_signature(content)
    assert result["result"] == "NO_SIGNATURE"
    assert result["is_signed"] is False
