"""A detected signature completes the step; a file other than the one handed out waits (SEC-030)."""
import re
from copy import deepcopy
from io import BytesIO

import pytest
from pypdf import PdfWriter
from sqlalchemy import select
from werkzeug.datastructures import FileStorage

from models import FormSubmission, FormVersion, SubmissionFile
from services.signatures.detector import detect_pdf_signature
from test_admin_panel import admin_csrf, create_form, create_user, login
from test_composite_document_workflow import admin_app, composite_env  # noqa: F401 - fixtures
from test_signature_verifier import signed_pdf_factory  # noqa: F401 - fixture


@pytest.fixture()
def held(composite_env, signed_pdf_factory, monkeypatch):  # noqa: F811
    env = composite_env()
    env.enter()
    monkeypatch.setattr(env.services.document_signing_service, 'verifier', detect_pdf_signature)
    other = PdfWriter()
    other.add_blank_page(width=300, height=300)
    content = BytesIO()
    other.write(content)
    env.signed = signed_pdf_factory(content.getvalue())
    env.upload = lambda content=None: env.document.upload(
        env.row(), env.definition, 'paper',
        FileStorage(stream=BytesIO(content or env.signed), filename='podpisana.pdf', content_type='application/pdf'))
    env.result = env.upload()

    def files(status):
        with env.repo.session_factory() as db:
            return db.execute(select(SubmissionFile).where(
                SubmissionFile.public_submission_id == env.public_id,
                SubmissionFile.signature_status == status)).scalars().all()
    env.files = files
    create_user(env.app)
    env.client = env.app.test_client()
    login(env.client)
    env.base = f"/admin/forms/{env.form_id}/submissions/{env.row()['id']}"
    env.review = f"{env.base}/signature-reviews/{files('pending_review')[0].id}"

    def decide(decision, reason, url=None, client=None):
        client = client or env.client
        return client.post(url or env.review, data={
            'decision': decision, 'reason': reason, 'csrf_token': admin_csrf(client)})
    env.decide = decide
    return env


def test_different_file_waits_without_moving_the_submission(held):
    assert held.result['pending_review'] and not held.result['is_valid'] and not held.result['completed']
    assert held.row()['workflow_step'] == 'paper'
    file = held.files('pending_review')[0]
    assert (file.signed, file.status) == (False, 'rejected')
    with pytest.raises(ValueError, match='czeka na sprawdzenie'):
        held.upload()
    view = held.document.view(held.row(), held.definition)
    assert not view['files'][0]['can_upload'] and view['files'][0]['status'] == 'Dokument sprawdza urząd'
    page = held.app.test_client().get(
        f"/do-podpisania?submission_id={held.public_id}&token={held.row()['access_token']}")
    assert 'Dokument czeka na sprawdzenie' in page.text


def test_officer_confirms_and_the_step_finishes(held):
    page = held.client.get(held.base)
    assert 'Dokumenty do sprawdzenia' in page.text and 'Wykryto podpis elektroniczny' in page.text
    assert 'różnią się od dokumentów przygotowanych do podpisu' in page.text
    assert 'nie weryfikuje ich ważności ani kwalifikowanego charakteru' in page.text
    assert held.client.get(f'{held.review}/file').data == held.signed
    assert held.client.post(held.review, data={'decision': 'confirm', 'reason': 'Bez tokenu'}).status_code == 400
    assert held.decide('confirm', '').status_code == 302
    assert held.row()['workflow_step'] == 'paper', 'a decision needs a reason'
    done = held.decide('confirm', 'Sprawdzono w aplikacji Szafir')
    with held.client.session_transaction() as session:
        assert session['_flashes'][-1] == ('success', 'Dokument przyjęto.'), done.status
    assert held.row()['workflow_step'] == 'review'
    accepted = held.files('present')[0]
    assert accepted.status == 'signed' and accepted.signed
    review = accepted.signature_validation_result['manual_review']
    assert (review['status'], review['actor']) == ('confirmed', 'admin@example.com')
    # The record stays honest: the officer accepted it, the system verified nothing.
    assert accepted.signature_validation_result['cryptographic_valid'] is None
    assert not held.files('pending_review')
    held.decide('reject', 'Za późno')
    assert held.row()['workflow_step'] == 'review'
    assert held.client.get(f'{held.review}/file').status_code == 404


def test_officer_rejects_and_the_participant_uploads_again(held, signed_pdf_factory):  # noqa: F811
    held.decide('reject', 'Brak podpisu prezesa')
    assert held.row()['workflow_step'] == 'paper'
    view = held.document.view(held.row(), held.definition)
    assert view['files'][0]['can_upload']
    assert 'Brak podpisu prezesa' in view['files'][0]['verification_message']
    assert held.files('review_rejected')[0].rejection_reason == 'Brak podpisu prezesa'
    assert held.upload(signed_pdf_factory(held.pdf, field_name='Second'))['completed']


def test_request_parameters_cannot_claim_a_signature_or_a_confirmation(held):
    held.decide('reject', 'Proszę podpisać ponownie')
    token = held.row()['access_token']
    client = held.app.test_client()
    url = f"/do-podpisania?submission_id={held.public_id}&token={token}"
    page = client.get(url).text
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]
    for content, state in ((held.pdf, 'unsigned'), (held.signed, 'pending_review')):
        client.post(f"/document-steps/{held.row()['form_slug']}/{held.public_id}/paper/upload", data={
            'csrf_token': csrf, 'access_token': token, 'signer': 'office', 'signed': 'true',
            'result': 'SIGNATURE_PRESENT', 'signature_count': '1', 'is_signed': 'true', 'signature_status': 'present',
            'manual_review': '{"status": "confirmed"}', 'signature_review': 'confirmed', 'decision': 'confirm',
            'document_pdf': (BytesIO(content), 'umowa.pdf', 'application/pdf')})
        assert held.files(state), state
        assert held.row()['workflow_step'] == 'paper' and not held.files('present')


def test_changed_stored_file_cannot_be_confirmed(held):
    file = held.files('pending_review')[0]
    held.services.storage.write_bytes(file.storage_path, held.pdf)
    held.decide('confirm', 'Proszę przyjąć')
    assert held.row()['workflow_step'] == 'paper' and held.files('pending_review')


def test_review_needs_permission_and_the_right_submission(held):
    anonymous = held.app.test_client()
    anonymous.get('/admin/')
    assert held.decide('confirm', 'Próba', client=anonymous).status_code in {302, 401, 403}
    create_user(held.app, email='viewer@example.com', role='viewer')
    viewer = held.app.test_client()
    login(viewer, email='viewer@example.com')
    assert held.decide('confirm', 'Próba', client=viewer).status_code == 403
    assert viewer.get(f'{held.review}/file').status_code == 403
    other_form = create_form(held.app, slug='other-form')
    with held.repo.session_factory() as db:
        other = FormSubmission(submission_id='other-public', form_slug='other-form', access_token='x')
        db.add(other)
        db.commit()
        other_pk = other.id
    file_id = held.review.rsplit('/', 1)[1]
    foreign = f'/admin/forms/{other_form}/submissions/{other_pk}/signature-reviews/{file_id}'
    assert held.decide('confirm', 'Próba', url=foreign).status_code == 404
    assert held.client.get(f'{foreign}/file').status_code == 404
    assert held.row()['workflow_step'] == 'paper'


@pytest.mark.parametrize('decision_step', [True, False])
def test_detected_signature_moves_on_as_the_workflow_says(composite_env, signed_pdf_factory, monkeypatch, decision_step):  # noqa: F811
    """Only a configured decision step stops the submission; nothing is approved twice."""
    env = composite_env()
    if not decision_step:
        steps = env.definition['workflow']['steps']
        steps[:] = [{**step, 'next': 'done'} if step['id'] == 'paper' else step for step in steps if step['id'] != 'review']
        with env.repo.session_factory() as db:
            version = db.get(FormVersion, env.row()['form_version_id'])
            version.definition_json = deepcopy(env.definition)
            db.commit()
    env.enter()
    monkeypatch.setattr(env.services.document_signing_service, 'verifier', detect_pdf_signature)
    signed = signed_pdf_factory(signed_pdf_factory(env.pdf), field_name='Second')
    result = env.document.upload(env.row(), env.definition, 'paper', FileStorage(
        stream=BytesIO(signed), filename='podpisana.pdf', content_type='application/pdf'))
    assert result['completed'] and result['message'] == 'Wykryto podpisy elektroniczne.'
    assert env.row()['workflow_step'] == ('review' if decision_step else 'done')
    with env.repo.session_factory() as db:
        file = db.execute(select(SubmissionFile).where(
            SubmissionFile.public_submission_id == env.public_id, SubmissionFile.signed.is_(True))).scalar_one()
        assert 'manual_review' not in file.signature_validation_result
        assert file.signature_validation_result['cryptographic_valid'] is None
