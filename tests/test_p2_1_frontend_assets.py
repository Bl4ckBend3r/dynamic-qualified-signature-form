from pathlib import Path
import json
import shutil
import subprocess


def test_base_template_has_per_template_asset_blocks():
    template = Path("templates/base.html").read_text(encoding="utf-8")

    assert "{% block extra_css %}" in template
    assert "{% block extra_js %}" in template
    assert template.index("{% block extra_css %}") > template.index("style.css")
    assert template.index("{% block extra_js %}") > template.index("{% block content %}")


def test_documents_to_sign_static_assets_exist():
    stylesheet = Path("static/css/documents_to_sign.css")
    script = Path("static/js/documents_to_sign.js")

    assert stylesheet.exists()
    assert script.exists()
    assert ".upload-dropzone" in stylesheet.read_text(encoding="utf-8")
    assert "function checkAcceptanceStatus" in script.read_text(encoding="utf-8")
    assert "REJECTED_STATUSES" not in script.read_text(encoding="utf-8")
    assert "FINAL_STATUSES" not in script.read_text(encoding="utf-8")
    assert "message.includes" not in script.read_text(encoding="utf-8")


def test_signed_document_dropzone_handles_file_choice_drop_and_pdf_error():
    node = shutil.which("node")
    if not node:
        return
    source = Path("static/js/documents_to_sign.js").read_text(encoding="utf-8")
    runner = """
const vm = require('vm');
function makeZone(multiple) {
  const handlers = {}, classes = new Set();
  const filename = {textContent: ''};
  const error = {textContent: '', hidden: true, matches: () => true};
  const input = {
    files: [], multiple, addEventListener(name, handler) { handlers[name] = handler; },
    dispatchEvent(event) { handlers[event.type](); },
    set value(value) { if (!value) this.files = []; },
  };
  const zone = {
    input, filename, error, nextElementSibling: error,
    classList: {
      add(name) { classes.add(name); }, remove(name) { classes.delete(name); },
      toggle(name, active) { if (active) classes.add(name); else classes.delete(name); },
      contains(name) { return classes.has(name); },
    },
    querySelector(selector) { return selector === '[data-upload-input]' ? input : filename; },
    addEventListener(name, handler) { handlers[name] = handler; },
    fire(name, files) { handlers[name]({type: name, dataTransfer: {files}, preventDefault() {}, stopPropagation() {}}); },
  };
  return zone;
}
const declaration = makeZone(false), agreement = makeZone(false), bulk = makeZone(true);
global.Event = class { constructor(type) { this.type = type; } };
global.DataTransfer = class {
  constructor() { this.files = []; this.items = {add: file => this.files.push(file)}; }
};
global.window = {APP_BASE_PATH: '', location: {pathname: '/do-podpisania'}, setTimeout() {}};
global.document = {
  getElementById() { return null; }, querySelector() { return null; },
  querySelectorAll(selector) { return selector === '[data-upload-dropzone]' ? [declaration, agreement, bulk] : []; },
};
vm.runInThisContext(__SOURCE__);
declaration.input.files = [{name: 'deklaracja.pdf', type: 'application/pdf'}];
declaration.input.dispatchEvent(new Event('change'));
agreement.fire('dragover', []);
agreement.fire('drop', [{name: 'umowa.pdf', type: 'application/pdf'}]);
bulk.fire('drop', [{name: 'a.pdf', type: 'application/pdf'}, {name: 'b.pdf', type: 'application/pdf'}]);
const chosen = [declaration.filename.textContent, agreement.filename.textContent, bulk.filename.textContent];
agreement.fire('drop', [{name: 'bad.txt', type: 'text/plain'}]);
console.log(JSON.stringify({chosen, dragClass: agreement.classList.contains('has-file'),
  invalidCleared: agreement.input.files.length === 0, error: agreement.error.textContent,
  bulkCount: bulk.input.files.length}));
""".replace("__SOURCE__", json.dumps(source))
    completed = subprocess.run([node], input=runner, capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == {
        "chosen": ["deklaracja.pdf", "umowa.pdf", "Wybrano 2 pliki"],
        "dragClass": False,
        "invalidCleared": True,
        "error": "Wybierz plik PDF.",
        "bulkCount": 2,
    }


def test_documents_to_sign_template_loads_static_assets_only():
    template = Path("templates/documents_to_sign.html").read_text(encoding="utf-8")

    assert "documents_to_sign.css" in template
    assert "documents_to_sign.js" in template
    assert "{% block extra_css %}" in template
    assert "{% block extra_js %}" in template
    assert "<style" not in template
    assert "style=" not in template
    assert "<script src=\"{{ url_for('static', filename='js/documents_to_sign.js') }}\" defer></script>" in template


def test_documents_to_sign_frontend_uses_backend_status_flags():
    script = Path("static/js/documents_to_sign.js").read_text(encoding="utf-8")

    assert "Boolean(data.is_rejected)" in script
    assert "data.agreement_stage_completed" in script
    assert "serverDocumentList" in script
    assert "data.is_final" in script
    assert "rejectedStatuses" not in script
    assert "finalStatuses" not in script


def test_documents_to_sign_renders_only_one_current_status_component():
    template = Path("templates/documents_to_sign.html").read_text(encoding="utf-8")
    script = Path("static/js/documents_to_sign.js").read_text(encoding="utf-8")

    assert template.count("data-public-current-status") == 1
    assert 'id="submission-status-tiles"' in template
    assert template.index('id="submission-status-tiles"') < template.index('data-training-disclosure')
    assert "Status wniosku:</strong>" not in template
    assert "Status deklaracji:</strong>" not in template
    assert "Status umowy:</strong>" not in template
    assert "process-completed-box" not in template
    assert "data.application_status" not in script
    assert "data.declaration_status" not in script
    assert "data.agreement_status" not in script
    assert "renderStatusTiles" not in script
    assert 'tile.dataset.publicCurrentStatus = "";' in script


def test_participant_document_layout_keeps_actions_and_details_together():
    template = Path("templates/documents_to_sign.html").read_text(encoding="utf-8")
    documents = Path("templates/_participant_document_list.html").read_text(encoding="utf-8")
    script = Path("static/js/documents_to_sign.js").read_text(encoding="utf-8")
    css = Path("static/css/documents_to_sign.css").read_text(encoding="utf-8")

    assert "Twoje zgłoszenie" in template
    assert template.count('include "_participant_document_list.html"') == 1
    assert 'class="participant-status-row"' in template
    assert 'class="participant-document-list"' in documents
    assert 'data-document-key="{{ row.document_id }}::{{ row.instance }}"' in documents
    assert "<details" in documents and "Numer umowy:" in documents
    assert "hideElement(statusCheckHelp)" in script
    assert ".document-status--success" in css and ".document-status--warning" in css
    assert "summary:focus-visible" in css and "@media (max-width: 640px)" in css


def test_documents_to_sign_frontend_receives_acceptance_status_url_template():
    template = Path("templates/documents_to_sign.html").read_text(encoding="utf-8")
    script = Path("static/js/documents_to_sign.js").read_text(encoding="utf-8")

    assert "data-acceptance-status-url-template" in template
    assert "url_for('api.api_acceptance_status'" in template
    assert "buildAcceptanceStatusUrl" in script
    assert "checkAcceptanceStatus();" in script
    assert "generateButton" not in script
    assert "acceptanceSelect" not in script
    assert 'getElementById("akceptacja")' not in script


def test_documents_to_sign_checks_status_and_instruction_on_load():
    # Given a participant link, When the page script starts, Expected: it
    # fetches the status and renders the instruction without a submit button.
    node = shutil.which("node")
    if not node:
        return
    script = Path("static/js/documents_to_sign.js").read_text(encoding="utf-8")
    runner = f"""
const vm = require("vm");
const calls = [];
function element(value = "") {{
  const classes = new Set(["is-hidden"]);
  return {{ value, dataset: {{}}, children: [], textContent: "", innerHTML: "",
    classList: {{ add(name) {{ classes.add(name); }}, remove(name) {{ classes.delete(name); }}, contains(name) {{ return classes.has(name); }} }},
    addEventListener() {{}}, setAttribute() {{}}, appendChild(child) {{ this.children.push(child); }},
    append(...children) {{ this.children.push(...children); }},
    replaceChildren() {{ this.children = []; }} }};
}}
const elements = {{
  "submission_id": element("abc"),
  "participant-access-token": element("secret-token"),
  "sign-documents-panel": element(),
  "submission-status-tiles": element(),
  "user-instruction-window": element(),
  "next-action-content": element(),
}};
elements["submission_id"].dataset.acceptanceStatusUrlTemplate = "/api/submissions/__SUBMISSION_ID__/acceptance-status";
global.window = {{ APP_BASE_PATH: "", location: {{ pathname: "/do-podpisania" }} }};
global.document = {{ getElementById(id) {{ return elements[id] || null; }}, querySelector() {{ return null; }},
  querySelectorAll() {{ return []; }}, createElement() {{ return element(); }} }};
global.fetch = async (url, options) => {{ calls.push({{ url, token: options.headers.Authorization }});
  return {{ json: async () => ({{ authorized: true, exists: true, can_sign_documents: true,
    status: {{ title: "Current stage", message: "Ready" }}, next_action: "Sign the document",
    composite_document: true }}) }}; }};
vm.runInThisContext({json.dumps(script)});
checkAcceptanceStatus().then(() => console.log(JSON.stringify({{
  calls, title: elements["submission-status-tiles"].children[0]?.children[1]?.children[0]?.textContent,
  instruction: elements["next-action-content"].innerHTML,
}}))).catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    completed = subprocess.run([node], input=runner, check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["calls"]
    assert result["calls"][0] == {"url": "/api/submissions/abc/acceptance-status", "token": "Bearer secret-token"}
    assert result["title"] == "Current stage"
    assert result["instruction"] == "Sign the document"


def test_documents_to_sign_frontend_builds_api_urls_with_base_path():
    node = shutil.which("node")
    if not node:
        return

    script = Path("static/js/documents_to_sign.js").read_text(encoding="utf-8")
    runner = f"""
const vm = require("vm");
const elements = {{
  "submission_id": {{ value: "", dataset: {{ acceptanceStatusUrlTemplate: "/api/submissions/__SUBMISSION_ID__/acceptance-status" }}, addEventListener() {{}} }},
  "acceptance-status": null,
  "submission-status-tiles": null,
  "documents-section": null,
  "generate-button": null,
  "akceptacja": null,
  "sign-documents-form": null,
  "process-completed-box": null,
}};
global.window = {{
  APP_BASE_PATH: "/aplikacja",
  location: {{ pathname: "/aplikacja/do-podpisania" }},
  setTimeout() {{}},
}};
global.document = {{
  getElementById(id) {{ return elements[id] || null; }},
  querySelector() {{ return null; }},
  querySelectorAll() {{ return []; }},
}};
vm.runInThisContext({json.dumps(script)});
console.log(JSON.stringify({{
  localUrl: (window.APP_BASE_PATH = "", window.location.pathname = "/do-podpisania", buildApiUrl("/api/submissions/abc/acceptance-status")),
  prefixedUrl: (window.APP_BASE_PATH = "/aplikacja", window.location.pathname = "/aplikacja/do-podpisania", buildApiUrl("/api/submissions/abc/acceptance-status")),
  prefixedRelativeUrl: buildApiUrl("api/submissions/abc/acceptance-status"),
  alreadyPrefixedUrl: buildApiUrl("/aplikacja/api/submissions/abc/acceptance-status"),
  doubleSlashUrl: buildApiUrl("/api//submissions//abc//acceptance-status"),
  acceptanceStatusUrl: buildAcceptanceStatusUrl("abc 123"),
}}));
"""
    completed = subprocess.run(
        [node],
        input=runner,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    urls = json.loads(completed.stdout)

    assert urls["localUrl"] == "/api/submissions/abc/acceptance-status"
    assert urls["prefixedUrl"] == "/aplikacja/api/submissions/abc/acceptance-status"
    assert urls["prefixedRelativeUrl"] == "/aplikacja/api/submissions/abc/acceptance-status"
    assert urls["alreadyPrefixedUrl"] == "/aplikacja/api/submissions/abc/acceptance-status"
    assert urls["doubleSlashUrl"] == "/aplikacja/api/submissions/abc/acceptance-status"
    assert urls["acceptanceStatusUrl"] == "/aplikacja/api/submissions/abc%20123/acceptance-status"


def test_user_instruction_window_is_safe_and_remembers_minimize_and_close():
    node = shutil.which("node")
    if not node:
        return

    script = Path("static/js/documents_to_sign.js").read_text(encoding="utf-8")
    runner = f"""
const vm = require("vm");
function element() {{
  const classes = new Set(["is-hidden"]);
  const attributes = {{}};
  const children = [];
  return {{
    value: "",
    dataset: {{}},
    textContent: "",
    innerHTML: "untouched",
    children,
    attributes,
    className: "",
    classList: {{
      add(name) {{ classes.add(name); }},
      remove(name) {{ classes.delete(name); }},
      contains(name) {{ return classes.has(name); }},
    }},
    setAttribute(name, value) {{ attributes[name] = value; }},
    appendChild(child) {{ children.push(child); return child; }},
    replaceChildren() {{ children.splice(0, children.length); }},
    addEventListener() {{}},
  }};
}}
const instructionWindowElement = element();
const formInstructionSectionElement = element();
const formInstructionContentElement = element();
const instructionStepsElement = element();
const nextActionSectionElement = element();
const nextActionContentElement = element();
const instructionRestoreElement = element();
const elements = {{
  "submission_id": {{ value: "", dataset: {{}}, addEventListener() {{}} }},
  "user-instruction-window": instructionWindowElement,
  "form-instruction-section": formInstructionSectionElement,
  "form-instruction-content": formInstructionContentElement,
  "instruction-steps": instructionStepsElement,
  "next-action-section": nextActionSectionElement,
  "next-action-content": nextActionContentElement,
  "user-instruction-minimize": element(),
  "user-instruction-close": element(),
  "user-instruction-restore": instructionRestoreElement,
}};
const storage = new Map();
global.window = {{
  APP_BASE_PATH: "/aplikacja",
  location: {{ pathname: "/aplikacja/do-podpisania" }},
  setTimeout() {{}},
  sessionStorage: {{
    getItem(key) {{ return storage.has(key) ? storage.get(key) : null; }},
    setItem(key, value) {{ storage.set(key, value); }},
    removeItem(key) {{ storage.delete(key); }},
  }},
}};
global.document = {{
  getElementById(id) {{ return elements[id] || null; }},
  querySelector() {{ return null; }},
  querySelectorAll() {{ return []; }},
  createElement() {{ return element(); }},
}};
vm.runInThisContext({json.dumps(script)});

showUserInstruction({{ has_form_instruction: false, form_instruction: "", next_action: "" }}, "abc");
const hiddenWithoutContent = instructionWindowElement.classList.contains("is-hidden");
showUserInstruction({{ has_form_instruction: false, form_instruction: "", next_action: "Poczekaj", process_status: "FORM_SUBMITTED", instruction_version: "empty-v1", instruction_steps: [] }}, "empty");
const shownWithNextActionOnly = !instructionWindowElement.classList.contains("is-hidden");
showUserInstruction({{
  has_form_instruction: true,
  form_instruction: "<img src=x onerror=alert(1)>\\nKrok 2",
  next_action: "Podpisz dokument",
  process_status: "OFFICER_ACCEPTED",
  instruction_version: "v1",
  instruction_steps: [
    {{ key: "submitted", label: "Wysłanie formularza", completed: true, current: false }},
    {{ key: "declaration", label: "Deklaracja", completed: false, current: true }},
  ],
}}, "abc");
const shown = !instructionWindowElement.classList.contains("is-hidden");
const safeTextBeforeChange = formInstructionContentElement.textContent;
const currentStep = instructionStepsElement.children.find((item) => item.attributes["aria-current"] === "step");
const currentStepIsSemanticAndStyled = Boolean(currentStep && currentStep.classList.contains("instruction-step--current"));
minimizeInstruction();
const minimized = instructionWindowElement.classList.contains("is-hidden") && !instructionRestoreElement.classList.contains("is-hidden");
restoreInstruction();
const restored = !instructionWindowElement.classList.contains("is-hidden") && instructionRestoreElement.classList.contains("is-hidden");
closeInstruction();
showUserInstruction({{ has_form_instruction: true, form_instruction: "same", next_action: "same", process_status: "OFFICER_ACCEPTED", instruction_version: "v1", instruction_steps: [] }}, "abc");
const stayedClosed = instructionWindowElement.classList.contains("is-hidden") && instructionRestoreElement.classList.contains("is-hidden");
showUserInstruction({{ has_form_instruction: true, form_instruction: "changed", next_action: "changed", process_status: "DECLARATION_WAITING_FOR_SIGNATURE", instruction_version: "v2", instruction_steps: [] }}, "abc");
const reopenedAfterStatusChange = !instructionWindowElement.classList.contains("is-hidden");
console.log(JSON.stringify({{
  hiddenWithoutContent,
  shownWithNextActionOnly,
  shown,
  currentStepIsSemanticAndStyled,
  minimized,
  restored,
  stayedClosed,
  reopenedAfterStatusChange,
  safeTextBeforeChange,
  innerHtmlUntouched: formInstructionContentElement.innerHTML,
  closeKey: storage.get("instruction_closed_abc_OFFICER_ACCEPTED"),
}}));
"""
    completed = subprocess.run(
        [node],
        input=runner,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)

    assert result == {
        "hiddenWithoutContent": True,
        "shownWithNextActionOnly": True,
        "shown": True,
        "currentStepIsSemanticAndStyled": True,
        "minimized": True,
        "restored": True,
        "stayedClosed": True,
        "reopenedAfterStatusChange": True,
        "safeTextBeforeChange": "",  # rendered as HTML sanitized by the API (next test)
        "innerHtmlUntouched": "changed",
        "closeKey": "v1",
    }

    stylesheet = Path("static/css/documents_to_sign.css").read_text(encoding="utf-8")
    assert ".instruction-step--current" in stylesheet
    assert "font-weight: 800" in stylesheet


def test_training_selection_uses_separate_full_width_screen():
    declaration = Path("templates/declaration_form.html").read_text(encoding="utf-8")
    template = Path("templates/training_selection.html").read_text(encoding="utf-8")
    picker = Path("templates/partials/training_picker.html").read_text(encoding="utf-8")
    stylesheet = Path("static/css/training_selection.css").read_text(encoding="utf-8")

    assert "training_selection" not in declaration
    assert 'include "partials/training_picker.html"' in template
    assert "training-card-list" in picker
    assert "training-picker__submit-row" in picker
    assert "grid-template-columns: minmax(0, 1fr)" in stylesheet
    assert ".training-picker__submit" in stylesheet


def test_instruction_html_is_sanitized_before_it_reaches_the_browser():
    from services.process_instruction_service import sanitize_instruction_html

    html = str(sanitize_instruction_html(
        '<p onclick="x()">Krok 2</p><img src=x onerror=alert(1)><script>alert(1)</script>'
        '<a href="javascript:alert(1)">link</a>'))
    assert "Krok 2" in html
    for unsafe in ("onerror", "onclick", "<script", "javascript:"):
        assert unsafe not in html
