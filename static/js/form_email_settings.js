// Zakładka „E-mail”: zależności pól, podsumowanie i diagnostyka.
// Ostateczną walidację wykonuje serwer (FormEmailSettingsService); tu są te same reguły dla wygody.
(() => {
    const root = document.querySelector("[data-email-settings]");
    const form = root?.closest("form");
    if (!root || !form) return;
    const one = (selector) => root.querySelector(selector);
    const all = (selector) => Array.from(root.querySelectorAll(selector));

    const MODE_LABELS = { system: "Poczta systemowa", custom: "Własna poczta SMTP", disabled: "Wyłączona wysyłka" };
    const SECURITY_PORTS = { starttls: "587", ssl: "465" };
    const SECURITY_HELP = {
        starttls: "Połączenie zostanie zaszyfrowane po nawiązaniu. Najczęstszy wybór.",
        ssl: "Połączenie jest szyfrowane od początku.",
        none: "Hasło i treść wiadomości przejdą przez sieć jawnym tekstem. Używaj tylko w zaufanej sieci wewnętrznej.",
    };

    const modes = all("[data-mail-mode]");
    const recipient = one("[data-recipient]");
    const password = one("[data-smtp-password]");
    const clearPassword = one("[data-smtp-clear-password]");
    const passwordState = one("[data-password-state]");
    const security = one("[data-smtp-security]");
    const port = one("[data-smtp-port]");
    const customPanel = one('[data-mode-panel="custom"]');
    const passwordSaved = root.dataset.passwordSaved === "true";
    const toggles = Object.fromEntries(all("[data-email-toggle]").map((input) => [input.dataset.emailToggle, input]));
    const stepInputs = all('[name="document_notification_steps"]');

    const mode = () => modes.find((input) => input.checked)?.value || "system";
    const setText = (element, text) => { if (element && element.textContent !== text) element.textContent = text; };
    const selectedSteps = () => stepInputs.filter((input) => input.checked && !input.disabled);
    // Ten sam wzorzec co EMAIL_REGEX po stronie serwera.
    const isEmail = (value) => /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(value.trim());

    // Migawka ustawień wysyłki, których dotyczy test połączenia.
    const deliveryControls = () => [...modes.filter((input) => input.checked),
        ...(mode() === "custom" ? Array.from(customPanel.querySelectorAll("input, select")) : [])];
    const deliveryState = () => JSON.stringify(deliveryControls().map((input) =>
        [input.name, input.type === "checkbox" ? input.checked : input.value]));
    const savedDelivery = deliveryState();
    const deliveryChanged = () => root.dataset.saveFailed === "true" || deliveryState() !== savedDelivery;
    let edited = root.dataset.saveFailed === "true";
    let lastSecurity = security?.value;

    /* Błędy pól ------------------------------------------------------------ */
    const errorFor = (name) => one(`[data-error-for="${name}"]`);
    function showError(control, message) {
        const error = errorFor(control.name);
        if (!error) return;
        error.textContent = message;
        error.hidden = !message;
        if (message) control.setAttribute("aria-invalid", "true");
        else control.removeAttribute("aria-invalid");
    }
    function messageFor(control) {
        const state = control.validity;
        if (control.name === "new_submission_notification_email") {
            return state.valueMissing ? "Podaj adres e-mail odbiorcy albo wyłącz powiadomienia." : "Adres e-mail odbiorcy jest nieprawidłowy.";
        }
        if (control.name === "form_smtp_host") return "Podaj adres serwera SMTP.";
        if (control.name === "form_smtp_mail_from") return state.valueMissing ? "Podaj adres nadawcy." : "Adres nadawcy jest nieprawidłowy.";
        if (control.name === "form_smtp_reply_to") return "Adres do odpowiedzi jest nieprawidłowy.";
        if (control.name === "form_smtp_port") return "Port musi być liczbą od 1 do 65535.";
        if (control.name === "form_smtp_timeout") return "Limit czasu musi być liczbą sekund od 1 do 120.";
        return control.validationMessage;
    }
    function reveal(control) {
        control.closest("details")?.setAttribute("open", "");
        const body = control.closest("[data-when-sending]");
        if (body) body.hidden = false;
    }
    let focusQueued = false;
    root.addEventListener("invalid", (event) => {
        const control = event.target;
        if (!errorFor(control.name)) return;
        event.preventDefault();
        reveal(control);
        showError(control, messageFor(control));
        if (focusQueued) return;
        focusQueued = true;
        // Po przełączeniu zakładki przez główny skrypt pole jest już widoczne.
        window.setTimeout(() => { focusQueued = false; control.focus(); });
    }, true);

    /* Zależności ------------------------------------------------------------ */
    function syncPassword() {
        if (!password) return;
        const typed = password.value !== "";
        if (clearPassword) {
            if (typed) clearPassword.checked = false;
            clearPassword.disabled = typed;
        }
        setText(passwordState, typed && passwordSaved ? "Hasło zostanie zmienione"
            : typed ? "Nowe hasło zostanie zapisane"
            : clearPassword?.checked ? "Hasło zostanie usunięte"
            : passwordSaved ? "Hasło zapisane. Zostaw puste, aby go nie zmieniać."
            : "Brak zapisanego hasła");
    }

    function syncSteps() {
        const count = selectedSteps().length;
        setText(one("[data-steps-count]"), `Wybrano ${count} z ${stepInputs.filter((input) => !input.disabled).length}`);
        const warning = one("[data-steps-empty-warning]");
        if (warning) warning.hidden = count > 0;
    }

    function issues() {
        const found = [];
        const current = mode();
        if (current === "disabled") return found;
        if (current === "system" && root.dataset.systemAvailable !== "true") {
            found.push(["mail_mode", "Poczta systemowa nie jest skonfigurowana."]);
        }
        if (current === "custom") {
            if (!one('[name="form_smtp_host"]').value.trim()) found.push(["form_smtp_host", "Podaj adres serwera SMTP."]);
            if (!one('[name="form_smtp_mail_from"]').value.trim()) found.push(["form_smtp_mail_from", "Podaj adres nadawcy."]);
        }
        if (toggles.system.checked && (toggles.submissions.checked || toggles.documents.checked) && !isEmail(recipient.value)) {
            found.push(["new_submission_notification_email", "Podaj odbiorcę powiadomień administracyjnych."]);
        }
        if (toggles.system.checked && toggles.documents.checked && !selectedSteps().length) {
            found.push(["document_notification_steps", "Wybierz etapy, dla których wysyłać powiadomienia o dokumentach."]);
        }
        return found;
    }

    function syncSummary() {
        const sending = mode() !== "disabled";
        const system = toggles.system.checked;
        const state = (input) => !input.checked ? "Wyłączone" : sending && system ? "Włączone" : "Wstrzymane";
        setText(one('[data-summary="mode"]'), MODE_LABELS[mode()]);
        setText(one('[data-summary="system"]'), sending && system ? "Włączone" : "Wyłączone");
        setText(one('[data-summary="submissions"]'), state(toggles.submissions));
        setText(one('[data-summary="documents"]'), state(toggles.documents));
        setText(one('[data-summary="recipient"]'), recipient.value.trim() || "Nie podano");
        setText(one("[data-recipient-echo]"), recipient.value.trim() || "nie podano");
        Object.entries(toggles).forEach(([key, input]) => {
            const text = key === "system" ? (input.checked ? "Włączone" : "Wyłączone") : state(input);
            const badge = one(`[data-toggle-state="${key}"]`);
            setText(badge, text);
            badge.dataset.state = text === "Włączone" ? "on" : text === "Wstrzymane" ? "paused" : "off";
        });

        const found = issues();
        const box = one("[data-email-issues]");
        const signature = JSON.stringify(found);
        if (box.dataset.signature !== signature) {
            box.dataset.signature = signature;
            box.hidden = !found.length;
            box.querySelector("ul").replaceChildren(...found.map(([target, message]) => {
                const item = document.createElement("li");
                const button = document.createElement("button");
                button.type = "button";
                button.className = "es-link";
                button.dataset.issueTarget = target;
                button.textContent = message;
                item.append(button);
                return item;
            }));
        }
        if (!edited) return;
        const pill = one("[data-email-status]");
        const [key, text] = !sending ? ["disabled", "Wysyłka wyłączona"]
            : found.length ? ["incomplete", "Wymaga uzupełnienia"]
            : !deliveryChanged() && root.dataset.savedStatus === "verified" ? ["verified", "Połączenie zweryfikowane"]
            : !deliveryChanged() && root.dataset.savedStatus === "failed" ? ["failed", "Błąd ostatniego testu"]
            : ["configured", "Skonfigurowano"];
        pill.dataset.state = key;
        setText(pill.querySelector("[data-pill-label]"), text);
    }

    function syncDiagnostics() {
        const changed = deliveryChanged();
        const reason = changed ? "Zapisz zmiany w sposobie wysyłki, aby przetestować nową konfigurację."
            : root.dataset.savedMode === "disabled" ? "Włącz wysyłkę i zapisz zmiany, aby wykonać test." : "";
        const note = one("[data-test-blocked]");
        note.hidden = !reason;
        setText(note, reason);
        all("[data-test-button]").forEach((button) => {
            button.disabled = Boolean(reason);
            if (!running) button.removeAttribute("aria-disabled");
            else button.setAttribute("aria-disabled", "true"); // Przycisk zachowuje fokus w trakcie testu.
        });
    }

    function sync() {
        const current = mode();
        const sending = current !== "disabled";
        all("[data-mode-panel]").forEach((panel) => { panel.hidden = panel.dataset.modePanel !== current; });
        // Nieaktywne pola SMTP nie są wysyłane ani walidowane; serwer zachowuje zapisane wartości.
        if (customPanel) customPanel.disabled = current !== "custom";
        all("[data-smtp-required]").forEach((input) => { input.required = current === "custom"; });
        all("[data-when-sending]").forEach((item) => { item.hidden = !sending; });
        all("[data-when-disabled]").forEach((item) => { item.hidden = sending; });
        one("[data-system-off]").hidden = toggles.system.checked;
        one("[data-documents-config]").hidden = !toggles.documents.checked;
        recipient.required = sending && toggles.system.checked && (toggles.submissions.checked || toggles.documents.checked);
        if (!recipient.required && !recipient.value) showError(recipient, "");
        if (security) setText(one("[data-security-help]"), SECURITY_HELP[security.value]);
        syncPassword();
        syncSteps();
        syncSummary();
        syncDiagnostics();
    }

    function onEdit(event) {
        // Adres testowy i wyszukiwarka nie są ustawieniami formularza.
        if (event.target.matches("[data-test-recipient], [data-steps-search]")) return;
        edited = true;
        const control = event.target;
        if (control === security && port) {
            if (port.value === SECURITY_PORTS[lastSecurity] && SECURITY_PORTS[security.value]) port.value = SECURITY_PORTS[security.value];
            lastSecurity = security.value;
        }
        if (control.name && errorFor(control.name) && control.getAttribute("aria-invalid") === "true" && control.validity.valid) {
            showError(control, "");
        }
        if (control.name === "document_notification_steps" || control.name === "mail_mode") {
            const error = errorFor(control.name);
            if (error) error.hidden = true;
        }
        sync();
    }
    root.addEventListener("input", onEdit);
    root.addEventListener("change", onEdit);
    all("[data-test-recipient], [data-steps-search]").forEach((input) => {
        ["input", "change"].forEach((type) => input.addEventListener(type, (event) => event.stopPropagation()));
    });

    /* Etapy ----------------------------------------------------------------- */
    const search = one("[data-steps-search]");
    function filterSteps() {
        const query = (search?.value || "").trim().toLocaleLowerCase("pl");
        let visible = 0;
        all("[data-step-option]").forEach((option) => {
            option.hidden = !option.textContent.toLocaleLowerCase("pl").includes(query);
            if (!option.hidden) visible += 1;
        });
        const empty = one("[data-steps-no-match]");
        if (empty) empty.hidden = visible > 0;
    }
    search?.addEventListener("input", filterSteps);
    search?.addEventListener("keydown", (event) => { if (event.key === "Enter") event.preventDefault(); });
    function setAllSteps(checked) {
        const changed = stepInputs.filter((input) => !input.disabled && !input.closest("[data-step-option]").hidden && input.checked !== checked);
        changed.forEach((input) => { input.checked = checked; });
        changed[0]?.dispatchEvent(new Event("change", { bubbles: true }));
    }
    one("[data-steps-all]")?.addEventListener("click", () => setAllSteps(true));
    one("[data-steps-none]")?.addEventListener("click", () => setAllSteps(false));

    // Etap usunięty w kreatorze workflow (jeszcze przed zapisem) nie może trafić do powiadomień.
    function syncRemovedSteps() {
        const cards = Array.from(document.querySelectorAll("[data-workflow-step] [data-step-id]"));
        if (!cards.length) return;
        const ids = new Set(cards.map((input) => input.value.trim()));
        stepInputs.forEach((input) => {
            input.disabled = !ids.has(input.value);
            input.closest("[data-step-option]").querySelector("[data-step-removed]").hidden = !input.disabled;
        });
        sync();
    }
    form.addEventListener("submit", syncRemovedSteps, true);

    /* Nawigacja ------------------------------------------------------------- */
    root.addEventListener("click", (event) => {
        const go = event.target.closest("[data-goto-tab]");
        if (go) {
            const tab = document.querySelector(`[data-form-tab-target="${go.dataset.gotoTab}"]`);
            tab?.click();
            tab?.focus();
            return;
        }
        const issue = event.target.closest("[data-issue-target]");
        if (!issue) return;
        const controls = all(`[name="${issue.dataset.issueTarget}"]`);
        const control = controls.find((input) => input.checked) || controls[0]
            || one("[data-documents-config] [data-goto-tab]");
        control?.focus();
    });

    // Przeglądarka nie przewija pola, które jest w oknie, ale pod przyklejonym paskiem zapisu.
    const saveBar = form.querySelector(".admin-form-tab-save");
    root.addEventListener("focusin", (event) => {
        if (!saveBar || getComputedStyle(saveBar).position !== "sticky") return;
        const field = event.target.closest(".es-field") || event.target;
        const overlap = Math.min(field.getBoundingClientRect().bottom, event.target.getBoundingClientRect().bottom + 80)
            - saveBar.getBoundingClientRect().top + 16;
        if (overlap > 0) window.scrollBy({ top: overlap, behavior: "instant" });
    });

    const note = form.querySelector(":scope > .admin-required-note");
    function onTab(tab) {
        if (note) note.hidden = tab === "emails"; // W tej zakładce wymagane pola zależą od wybranych ustawień.
        if (tab === "emails") syncRemovedSteps();
    }
    document.addEventListener("form-tab:change", (event) => onTab(event.detail.tab));

    /* Diagnostyka ------------------------------------------------------------ */
    const CATEGORY_LABELS = {
        configuration: "Błąd konfiguracji", connection: "Błąd połączenia", authentication: "Błąd logowania",
        encryption: "Błąd szyfrowania", limit: "Zbyt wiele testów", recipient: "Błędny adres",
    };
    const result = one("[data-test-result]");
    const testRecipient = one("[data-test-recipient]");
    let running = false;

    function showResult(state, title, text) {
        const heading = document.createElement("strong");
        heading.textContent = title;
        const body = document.createElement("span");
        body.textContent = text;
        result.dataset.state = state;
        result.replaceChildren(heading, body);
    }

    document.querySelectorAll("[data-email-test]").forEach((testForm) => testForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (running) return;
        const message = testForm.dataset.emailTest === "message";
        if (message) {
            const valid = isEmail(testRecipient.value);
            showError(testRecipient, valid ? "" : "Podaj poprawny adres e-mail, na który wysłać wiadomość testową.");
            if (!valid) { testRecipient.focus(); return; }
        }
        const button = all("[data-test-button]").find((item) => item.getAttribute("form") === testForm.id);
        const label = button.textContent;
        running = true;
        button.setAttribute("aria-busy", "true");
        button.textContent = message ? "Wysyłanie…" : "Testowanie…";
        showResult("running", message ? "Wysyłanie wiadomości testowej…" : "Trwa test połączenia…", "To może potrwać kilkanaście sekund.");
        syncDiagnostics();
        try {
            const response = await fetch(testForm.action, {
                method: "POST", body: new FormData(testForm), credentials: "same-origin",
                headers: { Accept: "application/json" },
            });
            if (!(response.headers.get("content-type") || "").includes("application/json")) throw new Error(String(response.status));
            const payload = await response.json();
            showResult(payload.ok ? "ok" : "error",
                payload.ok ? "Test zakończony powodzeniem" : CATEGORY_LABELS[payload.category] || "Test nie powiódł się",
                `${payload.message} (${payload.tested_at})`);
            if (payload.ok || ["connection", "authentication", "encryption"].includes(payload.category)) {
                root.dataset.savedStatus = payload.ok ? "verified" : "failed";
                edited = true;
            }
        } catch (error) {
            showResult("error", "Nie udało się wykonać testu", "Serwer aplikacji nie odpowiedział poprawnie. Odśwież stronę i spróbuj ponownie.");
        } finally {
            running = false;
            button.removeAttribute("aria-busy");
            button.textContent = label;
            sync();
        }
    }));

    sync();
    onTab(form.querySelector("[data-active-tab-input]")?.value || "basic");
})();
