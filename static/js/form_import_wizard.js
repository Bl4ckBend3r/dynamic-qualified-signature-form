/*
 * Kreator importu formularza (panel administracyjny).
 * Bez zależności zewnętrznych. Dane kreatora są trzymane wyłącznie w pamięci
 * strony; hasło SMTP nie trafia do localStorage ani sessionStorage.
 */
(function () {
  "use strict";

  const STEPS = ["file", "fields", "basic", "mail", "appearance", "summary"];
  const STEP_TITLES = {
    file: "Import pliku",
    fields: "Weryfikacja pól",
    basic: "Informacje podstawowe",
    mail: "Poczta",
    appearance: "Logo i wygląd",
    summary: "Podsumowanie",
  };
  const CHOICE_TYPES = new Set(["select", "radio", "checkbox"]);
  const NON_INPUT_TYPES = new Set(["section", "static_text"]);
  const RESERVED_NAMES = new Set(["submission_id", "form_slug", "process_status", "current_stage", "csrf_token"]);
  const NAME_RE = /^[A-Za-z][A-Za-z0-9_]{0,79}$/;
  const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
  const HEX_RE = /^#[0-9a-fA-F]{6}$/;
  const ALLOWED_EXTENSIONS = [".json", ".html", ".htm", ".docx"];
  const CONFIDENCE_TEXT = {
    high: "Zgodne z plikiem",
    medium: "Wykryte automatycznie – sprawdź",
    low: "Niepewne – sprawdź",
  };

  function transliterate(value) {
    return String(value || "")
      .replace(/ł/g, "l")
      .replace(/Ł/g, "L")
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "");
  }

  function slugify(value) {
    return transliterate(value).trim().toLowerCase().replace(/[^a-z0-9_-]+/g, "_").replace(/^[_-]+|[_-]+$/g, "").slice(0, 100);
  }

  function nameFromLabel(value) {
    let name = transliterate(value).toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 60);
    if (name && /^\d/.test(name)) name = `pole_${name}`;
    return name;
  }

  function formatBytes(size) {
    if (size >= 1024 * 1024) return `${(size / (1024 * 1024)).toFixed(1).replace(".", ",")} MB`;
    if (size >= 1024) return `${Math.round(size / 1024)} KB`;
    return `${size} B`;
  }

  function contrastRatio(foreground, background) {
    const luminance = (hex) => {
      const channels = [1, 3, 5].map((index) => parseInt(hex.slice(index, index + 2), 16) / 255)
        .map((value) => (value <= 0.03928 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4));
      return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
    };
    const [lighter, darker] = [luminance(foreground), luminance(background)].sort((a, b) => b - a);
    return (lighter + 0.05) / (darker + 0.05);
  }

  function init(root) {
    const form = root.querySelector("[data-wizard-form]");
    const csrf = form.querySelector('input[name="csrf_token"]').value;
    const fieldTypeLabels = JSON.parse(root.dataset.fieldTypes || "{}");
    const maxBytes = Number(root.dataset.maxBytes || 0);
    const live = root.querySelector("[data-wizard-live]");
    const wizardError = root.querySelector("[data-wizard-error]");
    const fileInput = root.querySelector("[data-file-input]");
    const dropzone = root.querySelector("[data-dropzone]");
    const fileCard = root.querySelector("[data-file-card]");
    const progress = root.querySelector("[data-progress]");
    const progressBar = root.querySelector("[data-progress-bar]");
    const progressLabel = root.querySelector("[data-progress-label]");
    const rowsBody = root.querySelector("[data-fields-body]");
    const rowTemplate = document.querySelector("[data-row-template]");
    const nextButton = root.querySelector("[data-wizard-next]");
    const backButton = root.querySelector("[data-wizard-back]");
    const submitButton = root.querySelector("[data-wizard-submit]");
    const cancelButton = root.querySelector("[data-wizard-cancel]");
    const slugInput = root.querySelector("[data-slug-input]");
    const titleInput = form.elements.namedItem("title");

    const state = {
      step: "file",
      maxReached: 0,
      file: null,
      analysis: null,
      token: "",
      rows: [],
      dirtyRows: false,
      busy: false,
      saved: false,
      slugTouched: Boolean(slugInput.value),
      slugStatus: null,
      slugRequest: 0,
      serverRowErrors: {},
      stepErrors: {},
      newRowCounter: 0,
    };

    root.classList.add("fiw--enhanced");
    // The non-JavaScript fallback posts everything at once; the wizard uses its own requests.
    form.setAttribute("novalidate", "");

    // ------------------------------------------------------------------ helpers
    function announce(message) {
      live.textContent = "";
      window.setTimeout(() => { live.textContent = message; }, 30);
    }

    function setBusy(busy) {
      state.busy = busy;
      [nextButton, backButton, submitButton, cancelButton].forEach((button) => { button.disabled = busy; });
      root.querySelectorAll("[data-step-button]").forEach((button) => {
        button.disabled = busy || STEPS.indexOf(button.dataset.stepButton) > state.maxReached;
      });
      root.setAttribute("aria-busy", String(busy));
    }

    function showWizardError(message) {
      wizardError.textContent = message || "";
      wizardError.hidden = !message;
    }

    function fieldError(name, message) {
      const target = root.querySelector(`[data-error-for="${name}"]`);
      const control = form.elements.namedItem(name);
      if (target) {
        target.textContent = message || "";
        target.hidden = !message;
      }
      const controls = control instanceof RadioNodeList ? Array.from(control) : control ? [control] : [];
      controls.forEach((element) => {
        if (element.setAttribute) {
          if (message) element.setAttribute("aria-invalid", "true");
          else element.removeAttribute("aria-invalid");
        }
      });
    }

    function clearStepErrors(step) {
      const panel = root.querySelector(`[data-step="${step}"]`);
      panel.querySelectorAll("[data-error-for]").forEach((element) => fieldError(element.dataset.errorFor, ""));
    }

    function value(name) {
      const element = form.elements.namedItem(name);
      if (!element) return "";
      if (element instanceof RadioNodeList) return element.value;
      return String(element.value || "").trim();
    }

    // ---------------------------------------------------------------- navigation
    function goTo(step, { focus = true } = {}) {
      const index = STEPS.indexOf(step);
      if (index < 0 || index > state.maxReached) return;
      state.step = step;
      root.querySelectorAll("[data-step]").forEach((panel) => {
        const current = panel.dataset.step === step;
        panel.hidden = !current;
        panel.classList.toggle("is-current", current);
      });
      backButton.hidden = index === 0;
      nextButton.hidden = step === "summary";
      submitButton.hidden = step !== "summary";
      if (step === "summary") renderSummary();
      if (step === "appearance") updatePreview();
      updateStepIndicators();
      if (focus) {
        const heading = root.querySelector(`#fiw-title-${step}`);
        if (heading) heading.focus();
      }
      announce(`Etap ${index + 1} z ${STEPS.length}: ${STEP_TITLES[step]}`);
    }

    function stepHasErrors(step) {
      if (step === "fields") return state.analysis && validateRows().blocking > 0;
      return Boolean(state.stepErrors[step] && state.stepErrors[step].length);
    }

    function updateStepIndicators() {
      STEPS.forEach((step, index) => {
        const item = root.querySelector(`[data-step-item="${step}"]`);
        const button = item.querySelector("[data-step-button]");
        const label = item.querySelector("[data-step-state]");
        const current = step === state.step;
        const reachable = index <= state.maxReached;
        const errors = reachable && !current && stepHasErrors(step);
        let text = "Niedostępny";
        if (current) text = "Bieżący";
        else if (errors) text = "Wymaga poprawek";
        else if (index < state.maxReached) text = "Ukończony";
        else if (reachable) text = "Dostępny";
        label.textContent = text;
        item.classList.toggle("is-current", current);
        item.classList.toggle("is-complete", text === "Ukończony");
        item.classList.toggle("has-errors", errors);
        button.disabled = state.busy || !reachable;
        if (current) button.setAttribute("aria-current", "step");
        else button.removeAttribute("aria-current");
      });
    }

    async function next() {
      if (state.busy) return;
      showWizardError("");
      if (state.step === "file") {
        if (!state.analysis) {
          await analyze();
          return;
        }
      }
      if (!validateStep(state.step)) {
        announce("Popraw błędy na tym etapie, aby przejść dalej.");
        return;
      }
      if (state.step === "basic" && !(await ensureSlugChecked())) return;
      const index = STEPS.indexOf(state.step);
      state.maxReached = Math.max(state.maxReached, index + 1);
      goTo(STEPS[index + 1]);
    }

    function back() {
      const index = STEPS.indexOf(state.step);
      if (index > 0) goTo(STEPS[index - 1]);
    }

    // --------------------------------------------------------------------- file
    function resetAnalysis() {
      state.analysis = null;
      state.token = "";
      state.rows = [];
      state.dirtyRows = false;
      state.maxReached = 0;
      state.serverRowErrors = {};
      rowsBody.replaceChildren();
      updateStepIndicators();
    }

    function discardServerImport() {
      if (!state.token) return;
      const body = new FormData();
      body.append("csrf_token", csrf);
      fetch(root.dataset.cancelUrl.replace("__token__", encodeURIComponent(state.token)), {
        method: "POST", body, credentials: "same-origin", keepalive: true,
      }).catch(() => {});
    }

    function selectFile(file) {
      fieldError("form_file", "");
      showWizardError("");
      if (!file) return;
      if (state.analysis && state.dirtyRows && !window.confirm("Nowy plik zastąpi zmiany wprowadzone w tabeli pól. Kontynuować?")) {
        return;
      }
      const lower = file.name.toLowerCase();
      const extension = lower.slice(lower.lastIndexOf("."));
      let problem = "";
      if (!ALLOWED_EXTENSIONS.includes(extension)) problem = "Nieobsługiwany format pliku. Wybierz plik JSON, HTML albo DOCX.";
      else if (file.size === 0) problem = "Wybrany plik jest pusty.";
      else if (maxBytes && file.size > maxBytes) problem = `Plik jest za duży (${formatBytes(file.size)}). Maksymalny rozmiar to ${root.dataset.maxSizeLabel}.`;
      discardServerImport();
      resetAnalysis();
      if (problem) {
        state.file = null;
        fileCard.hidden = true;
        fieldError("form_file", problem);
        announce(problem);
        return;
      }
      state.file = file;
      fileCard.hidden = false;
      fileCard.querySelector("[data-file-name]").textContent = file.name;
      fileCard.querySelector("[data-file-ext]").textContent = extension.replace(".", "").toUpperCase();
      fileCard.querySelector("[data-file-size]").textContent = formatBytes(file.size);
      dropzone.classList.add("has-file");
      announce(`Wybrano plik ${file.name}. Kliknij „Dalej”, aby go przeanalizować.`);
    }

    function removeFile() {
      if (state.analysis && state.dirtyRows && !window.confirm("Usunięcie pliku odrzuci zmiany wprowadzone w tabeli pól. Kontynuować?")) return;
      discardServerImport();
      resetAnalysis();
      state.file = null;
      fileInput.value = "";
      fileCard.hidden = true;
      dropzone.classList.remove("has-file");
      fileInput.focus();
      announce("Plik został usunięty.");
    }

    function setProgress(mode, percent, label) {
      progress.hidden = mode === "hidden";
      if (mode === "determinate") progressBar.value = percent;
      else progressBar.removeAttribute("value");
      progressLabel.textContent = label || "";
    }

    function analyze() {
      if (!state.file) {
        fieldError("form_file", "Wybierz plik formularza.");
        fileInput.focus();
        return Promise.resolve();
      }
      setBusy(true);
      const body = new FormData();
      body.append("csrf_token", csrf);
      body.append("form_file", state.file);
      return new Promise((resolve) => {
        const request = new XMLHttpRequest();
        request.open("POST", root.dataset.analyzeUrl);
        request.responseType = "json";
        request.setRequestHeader("Accept", "application/json");
        request.upload.addEventListener("progress", (event) => {
          if (event.lengthComputable) {
            const percent = Math.round((event.loaded / event.total) * 100);
            setProgress("determinate", percent, `Przesyłanie pliku… ${percent}%`);
          } else {
            setProgress("indeterminate", 0, "Przesyłanie pliku…");
          }
        });
        request.upload.addEventListener("load", () => setProgress("indeterminate", 0, "Analizowanie dokumentu…"));
        setProgress("indeterminate", 0, "Przesyłanie pliku…");
        announce("Przesyłanie i analiza pliku.");
        request.addEventListener("load", () => {
          setBusy(false);
          setProgress("hidden");
          const data = request.response || {};
          if (request.status === 413) {
            fieldError("form_file", `Plik jest za duży. Maksymalny rozmiar to ${root.dataset.maxSizeLabel}.`);
          } else if (request.status >= 400 || !data.ok) {
            fieldError("form_file", data.error || "Nie udało się przeanalizować pliku.");
            announce(data.error || "Błąd importu pliku.");
          } else {
            applyAnalysis(data);
          }
          resolve();
        });
        request.addEventListener("error", () => {
          setBusy(false);
          setProgress("hidden");
          fieldError("form_file", "Brak połączenia z serwerem. Spróbuj ponownie.");
          resolve();
        });
        request.send(body);
      });
    }

    function applyAnalysis(data) {
      state.analysis = data;
      state.token = data.token;
      state.rows = data.rows.map((row) => ({
        id: row.key,
        key: row.key,
        name: row.name,
        label: row.label,
        type: row.type,
        required: row.required,
        options: row.options,
        confidence: row.confidence,
        notes: row.notes,
        extra: row.extra_properties,
        original: { name: row.name, label: row.label, type: row.type, required: row.required },
        optionsOpen: false,
      }));
      state.serverRowErrors = {};
      const verifyWrap = root.querySelector("[data-verify-wrap]");
      verifyWrap.hidden = data.verified_source;
      root.querySelector("[data-fields-intro]").textContent = data.verified_source
        ? "Pola pochodzą z pliku JSON. Zmiany w tabeli zastąpią wartości z pliku, dlatego zmienione wiersze są oznaczane."
        : "Pola zostały wykryte automatycznie. Sprawdź każdy wiersz, zwłaszcza oznaczone jako niepewne.";
      const nested = root.querySelector("[data-nested-fields]");
      nested.hidden = !data.nested_document_fields;
      nested.textContent = data.nested_document_fields
        ? `Plik zawiera także ${data.nested_document_fields} pól dokumentów. Zostaną zaimportowane bez zmian.`
        : "";
      fillList(root.querySelector("[data-analysis-warnings]"), root.querySelector("[data-analysis-warning-list]"), data.warnings);
      fillList(root.querySelector("[data-analysis-errors]"), root.querySelector("[data-analysis-error-list]"), data.errors);
      const meta = data.meta || {};
      [["name", meta.name], ["title", meta.title], ["description", meta.description], ["label_text", meta.label_text]].forEach(([name, metaValue]) => {
        const element = form.elements.namedItem(name);
        if (element && !element.value && metaValue) element.value = metaValue;
      });
      if (!state.slugTouched) slugInput.value = meta.slug || slugify(meta.title || "");
      scheduleSlugCheck();
      renderRows();
      state.maxReached = Math.max(state.maxReached, 1);
      const issues = validateRows();
      announce(`Analiza zakończona. Wykryto ${issues.fieldCount} pól, ostrzeżenia: ${issues.warnings}, błędy blokujące: ${issues.blocking}.`);
      goTo("fields");
    }

    function fillList(container, list, items) {
      list.replaceChildren(...(items || []).map((item) => {
        const entry = document.createElement("li");
        entry.textContent = item;
        return entry;
      }));
      container.hidden = !(items && items.length);
    }

    // ---------------------------------------------------------------- field table
    function typeOptions(current) {
      const types = new Set(state.analysis.field_types);
      if (current) types.add(current);
      const options = [];
      if (!current) options.push(new Option("— wybierz typ —", ""));
      types.forEach((type) => options.push(new Option(fieldTypeLabels[type] || type, type, false, type === current)));
      return options;
    }

    function rowProblems(row, duplicates) {
      const problems = [];
      if (!row.type) problems.push("Wybierz typ pola.");
      const optionalLabel = row.type === "static_text" || (row.key && !row.original.label);
      if (!row.label.trim() && !optionalLabel) problems.push("Podaj etykietę.");
      if (row.type && !NON_INPUT_TYPES.has(row.type)) {
        if (!row.name) problems.push("Podaj nazwę techniczną.");
        else if (row.name !== row.original.name && !NAME_RE.test(row.name)) {
          problems.push("Nazwa techniczna: tylko litery bez polskich znaków, cyfry i „_”, zaczyna się od litery.");
        } else if (RESERVED_NAMES.has(row.name)) problems.push(`Nazwa „${row.name}” jest zarezerwowana.`);
        if (row.name && duplicates.has(row.name)) problems.push(`Nazwa „${row.name}” powtarza się.`);
      }
      (state.serverRowErrors[row.id] || []).forEach((message) => {
        if (!problems.includes(message)) problems.push(message);
      });
      return problems;
    }

    function rowWarnings(row) {
      const warnings = [];
      if (row.key && state.analysis.verified_source) {
        const changed = ["name", "label", "type", "required"].filter((key) => row[key] !== row.original[key]);
        if (changed.length) warnings.push("Zmieniono właściwości zaimportowane z pliku JSON.");
        if (row.name !== row.original.name) warnings.push("Zmiana nazwy może przerwać odwołania w warunkach, dokumentach lub workflow.");
        if (row.type !== row.original.type && row.extra.length) warnings.push(`Zmiana typu usunie właściwości: ${row.extra.join(", ")}.`);
      }
      if (row.key && !state.analysis.verified_source && row.confidence !== "high") warnings.push(CONFIDENCE_TEXT[row.confidence]);
      if (CHOICE_TYPES.has(row.type) && !row.options.length) warnings.push("Pole wyboru nie ma opcji. Uzupełnij je w edytorze pól.");
      return warnings.concat(row.notes || []);
    }

    function validateRows() {
      const counts = {};
      state.rows.forEach((row) => {
        if (!NON_INPUT_TYPES.has(row.type) && row.name) counts[row.name] = (counts[row.name] || 0) + 1;
      });
      const duplicates = new Set(Object.keys(counts).filter((name) => counts[name] > 1));
      let blocking = 0;
      let warnings = (state.analysis && state.analysis.warnings.length) || 0;
      let fieldCount = 0;
      let sections = 0;
      let required = 0;
      state.rows.forEach((row) => {
        row.problems = rowProblems(row, duplicates);
        row.warnings = rowWarnings(row);
        blocking += row.problems.length ? 1 : 0;
        warnings += row.warnings.length ? 1 : 0;
        if (row.type === "section") sections += 1;
        else if (!NON_INPUT_TYPES.has(row.type)) {
          fieldCount += 1;
          if (row.required) required += 1;
        }
      });
      const formErrors = [];
      if (state.analysis && state.analysis.format !== "json" && fieldCount === 0) {
        formErrors.push("Formularz musi zawierać co najmniej jedno pole do wypełnienia.");
      }
      return { blocking: blocking + formErrors.length, warnings, fieldCount, sections, required, formErrors };
    }

    function renderStats(issues) {
      const stats = {
        fields: issues.fieldCount, sections: issues.sections, required: issues.required,
        optional: issues.fieldCount - issues.required, warnings: issues.warnings, errors: issues.blocking,
      };
      Object.entries(stats).forEach(([key, count]) => {
        root.querySelector(`[data-stat="${key}"]`).textContent = String(count);
      });
      fieldError("fields", issues.formErrors.join(" "));
    }

    function renderRows({ focusRow = null, focusSelector = "" } = {}) {
      const issues = validateRows();
      renderStats(issues);
      let section = "";
      const fragments = state.rows.map((row, index) => {
        const tr = rowTemplate.content.firstElementChild.cloneNode(true);
        const position = index + 1;
        const descriptor = row.label || row.name || `wiersz ${position}`;
        tr.dataset.rowId = row.id;
        tr.classList.toggle("is-section", row.type === "section");
        tr.classList.toggle("has-errors", row.problems.length > 0);
        tr.querySelector("[data-row-number]").textContent = String(position);
        const label = tr.querySelector("[data-row-label]");
        label.value = row.label;
        label.setAttribute("aria-label", `Etykieta, wiersz ${position}`);
        const name = tr.querySelector("[data-row-name]");
        name.value = row.name;
        name.setAttribute("aria-label", `Nazwa techniczna, wiersz ${position}`);
        name.disabled = NON_INPUT_TYPES.has(row.type);
        const type = tr.querySelector("[data-row-type]");
        type.replaceChildren(...typeOptions(row.type));
        type.setAttribute("aria-label", `Typ pola, wiersz ${position}`);
        if (row.type === "section") section = row.label;
        tr.querySelector("[data-row-section]").textContent = row.type === "section" ? "—" : (section || "—");
        const required = tr.querySelector("[data-row-required]");
        required.checked = Boolean(row.required);
        required.disabled = NON_INPUT_TYPES.has(row.type);
        required.setAttribute("aria-label", `Wymagane, wiersz ${position}`);
        const status = tr.querySelector("[data-row-status]");
        status.id = `fiw-row-status-${row.id}`;
        [label, name, type, required].forEach((element) => element.setAttribute("aria-describedby", status.id));
        if (row.problems.length) {
          [label, name, type].forEach((element) => element.setAttribute("aria-invalid", "true"));
        }
        status.replaceChildren(statusBadge(row));
        const details = row.problems.concat(row.warnings);
        if (details.length) {
          const list = document.createElement("ul");
          list.className = "fiw-row__messages";
          details.forEach((message) => {
            const item = document.createElement("li");
            item.textContent = message;
            list.append(item);
          });
          status.append(list);
        }
        tr.querySelector("[data-row-up-text]").textContent = `Przesuń wyżej: ${descriptor}`;
        tr.querySelector("[data-row-down-text]").textContent = `Przesuń niżej: ${descriptor}`;
        tr.querySelector("[data-row-delete-text]").textContent = `Usuń: ${descriptor}`;
        tr.querySelector("[data-row-up]").disabled = index === 0;
        tr.querySelector("[data-row-down]").disabled = index === state.rows.length - 1;
        const optionsButton = tr.querySelector("[data-row-options]");
        optionsButton.hidden = !row.options.length;
        optionsButton.setAttribute("aria-expanded", String(row.optionsOpen));
        optionsButton.querySelector("[data-row-options-text]").textContent = `${row.optionsOpen ? "Ukryj" : "Pokaż"} opcje (${row.options.length}): ${descriptor}`;
        const rows = [tr];
        if (row.optionsOpen && row.options.length) {
          const optionsRow = document.createElement("tr");
          optionsRow.className = "fiw-row-options";
          const cell = document.createElement("td");
          cell.colSpan = 8;
          cell.id = `fiw-row-options-${row.id}`;
          optionsButton.setAttribute("aria-controls", cell.id);
          const heading = document.createElement("p");
          heading.textContent = `Opcje pola „${descriptor}” (edycja opcji w edytorze pól):`;
          const list = document.createElement("ul");
          row.options.forEach((option) => {
            const item = document.createElement("li");
            item.textContent = option.label === option.value ? option.label : `${option.label} (${option.value})`;
            list.append(item);
          });
          cell.append(heading, list);
          optionsRow.append(cell);
          rows.push(optionsRow);
        }
        return rows;
      });
      rowsBody.replaceChildren(...fragments.flat());
      root.querySelector("[data-fields-empty]").hidden = state.rows.length > 0;
      updateStepIndicators();
      if (focusRow) {
        const target = rowsBody.querySelector(`[data-row-id="${focusRow}"] ${focusSelector || "[data-row-label]"}`);
        if (target && !target.disabled) target.focus();
        else rowsBody.querySelector(`[data-row-id="${focusRow}"] [data-row-label]`)?.focus();
      }
    }

    function statusBadge(row) {
      const badge = document.createElement("span");
      let text = "Poprawne";
      let kind = "ok";
      if (row.problems.length) {
        text = "Błąd";
        kind = "error";
      } else if (row.warnings.length) {
        text = row.key && !state.analysis.verified_source && row.confidence !== "high" ? "Do sprawdzenia" : "Uwaga";
        kind = "warning";
      } else if (!row.key) {
        text = "Dodane ręcznie";
      }
      badge.className = `fiw-badge fiw-badge--${kind}`;
      badge.textContent = text;
      return badge;
    }

    function rowById(id) {
      return state.rows.find((row) => row.id === id);
    }

    rowsBody.addEventListener("input", (event) => {
      const tr = event.target.closest("[data-row]");
      if (!tr) return;
      const row = rowById(tr.dataset.rowId);
      if (event.target.matches("[data-row-label]")) {
        const previousSuggestion = nameFromLabel(row.label);
        row.label = event.target.value;
        if (!row.key && !NON_INPUT_TYPES.has(row.type) && (!row.name || row.name === previousSuggestion)) {
          row.name = nameFromLabel(row.label);
          tr.querySelector("[data-row-name]").value = row.name;
        }
      } else if (event.target.matches("[data-row-name]")) {
        row.name = event.target.value.trim();
      } else {
        return;
      }
      state.dirtyRows = true;
      delete state.serverRowErrors[row.id];
      refreshRowStatus();
    });

    function refreshRowStatus() {
      // Update badges and counters without rebuilding inputs (keeps caret position).
      const issues = validateRows();
      renderStats(issues);
      state.rows.forEach((row, index) => {
        const tr = rowsBody.querySelector(`[data-row-id="${row.id}"]`);
        if (!tr) return;
        const descriptor = row.label || row.name || `wiersz ${index + 1}`;
        tr.querySelector("[data-row-up-text]").textContent = `Przesuń wyżej: ${descriptor}`;
        tr.querySelector("[data-row-down-text]").textContent = `Przesuń niżej: ${descriptor}`;
        tr.querySelector("[data-row-delete-text]").textContent = `Usuń: ${descriptor}`;
        const optionsText = tr.querySelector("[data-row-options-text]");
        optionsText.textContent = `${row.optionsOpen ? "Ukryj" : "Pokaż"} opcje (${row.options.length}): ${descriptor}`;
        tr.classList.toggle("has-errors", row.problems.length > 0);
        const status = tr.querySelector("[data-row-status]");
        status.replaceChildren(statusBadge(row));
        const details = row.problems.concat(row.warnings);
        if (details.length) {
          const list = document.createElement("ul");
          list.className = "fiw-row__messages";
          details.forEach((message) => {
            const item = document.createElement("li");
            item.textContent = message;
            list.append(item);
          });
          status.append(list);
        }
        tr.querySelectorAll("[data-row-label], [data-row-name], [data-row-type]").forEach((element) => {
          if (row.problems.length) element.setAttribute("aria-invalid", "true");
          else element.removeAttribute("aria-invalid");
        });
      });
      updateStepIndicators();
    }

    rowsBody.addEventListener("change", (event) => {
      const tr = event.target.closest("[data-row]");
      if (!tr) return;
      const row = rowById(tr.dataset.rowId);
      if (event.target.matches("[data-row-type]")) {
        const nextType = event.target.value;
        if (row.key && state.analysis.verified_source && row.extra.length && nextType !== row.original.type
          && !window.confirm(`Zmiana typu usunie właściwości z pliku JSON: ${row.extra.join(", ")}. Kontynuować?`)) {
          event.target.value = row.type;
          return;
        }
        row.type = nextType;
        if (!CHOICE_TYPES.has(row.type) && row.key) row.options = row.type === row.original.type ? row.options : [];
        if (NON_INPUT_TYPES.has(row.type)) row.required = false;
        state.dirtyRows = true;
        delete state.serverRowErrors[row.id];
        renderRows({ focusRow: row.id, focusSelector: "[data-row-type]" });
      } else if (event.target.matches("[data-row-required]")) {
        row.required = event.target.checked;
        state.dirtyRows = true;
        refreshRowStatus();
      }
    });

    rowsBody.addEventListener("click", (event) => {
      const button = event.target.closest("button");
      if (!button) return;
      const tr = button.closest("[data-row]");
      if (!tr) return;
      const index = state.rows.findIndex((row) => row.id === tr.dataset.rowId);
      const row = state.rows[index];
      if (button.matches("[data-row-up]") && index > 0) {
        state.rows.splice(index - 1, 0, state.rows.splice(index, 1)[0]);
        state.dirtyRows = true;
        renderRows({ focusRow: row.id, focusSelector: index - 1 === 0 ? "[data-row-down]" : "[data-row-up]" });
        announce(`Przeniesiono wyżej. Pozycja ${index} z ${state.rows.length}.`);
      } else if (button.matches("[data-row-down]") && index < state.rows.length - 1) {
        state.rows.splice(index + 1, 0, state.rows.splice(index, 1)[0]);
        state.dirtyRows = true;
        renderRows({ focusRow: row.id, focusSelector: index + 1 === state.rows.length - 1 ? "[data-row-up]" : "[data-row-down]" });
        announce(`Przeniesiono niżej. Pozycja ${index + 2} z ${state.rows.length}.`);
      } else if (button.matches("[data-row-options]")) {
        row.optionsOpen = !row.optionsOpen;
        renderRows({ focusRow: row.id, focusSelector: "[data-row-options]" });
      } else if (button.matches("[data-row-delete]")) {
        const descriptor = row.label || row.name || `wiersz ${index + 1}`;
        state.rows.splice(index, 1);
        state.dirtyRows = true;
        const neighbour = state.rows[Math.min(index, state.rows.length - 1)];
        renderRows({ focusRow: neighbour ? neighbour.id : null, focusSelector: "[data-row-delete]" });
        if (!neighbour) root.querySelector('[data-add-row="text"]').focus();
        announce(`Usunięto: ${descriptor}.`);
      }
    });

    root.querySelectorAll("[data-add-row]").forEach((button) => {
      button.addEventListener("click", () => {
        state.newRowCounter += 1;
        const type = button.dataset.addRow;
        const row = {
          id: `new${state.newRowCounter}`, key: "", name: "", label: "", type,
          required: type !== "section", options: [], confidence: "high", notes: [], extra: [],
          original: { name: "", label: "", type: "", required: false }, optionsOpen: false,
        };
        state.rows.push(row);
        state.dirtyRows = true;
        renderRows({ focusRow: row.id });
        announce(type === "section" ? "Dodano nagłówek sekcji na końcu tabeli." : "Dodano pole na końcu tabeli.");
      });
    });

    function serializeRows() {
      return JSON.stringify(state.rows.map((row) => ({
        id: row.id, key: row.key, name: row.name, label: row.label.trim(), type: row.type, required: Boolean(row.required),
      })));
    }

    // ------------------------------------------------------------ step checks
    function validateStep(step) {
      clearStepErrors(step);
      const errors = [];
      const add = (field, message) => errors.push({ field, message });
      if (step === "fields") {
        const issues = validateRows();
        renderRows();
        if (issues.blocking) add("fields", issues.formErrors[0] || "Popraw wiersze oznaczone jako „Błąd”.");
        const verify = form.elements.namedItem("fields_verified");
        if (!state.analysis.verified_source && !verify.checked) add("fields_verified", "Potwierdź, że sprawdzono pola wykryte automatycznie.");
      } else if (step === "basic") {
        if (!value("name")) add("name", "Podaj nazwę administracyjną.");
        if (!value("title")) add("title", "Podaj tytuł publiczny.");
        if (!slugify(value("slug"))) add("slug", "Podaj adres formularza (slug).");
        else if (state.slugStatus && state.slugStatus.slug === slugify(value("slug")) && !state.slugStatus.available) add("slug", state.slugStatus.message);
        if (!/^-?\d{1,6}$/.test(value("sort_order") || "0")) add("sort_order", "Kolejność musi być liczbą całkowitą.");
      } else if (step === "mail" && value("mail_mode") === "custom") {
        if (!value("form_smtp_mail_from")) add("form_smtp_mail_from", "Podaj adres nadawcy.");
        else if (!EMAIL_RE.test(value("form_smtp_mail_from"))) add("form_smtp_mail_from", "Adres nadawcy jest nieprawidłowy.");
        if (value("form_smtp_reply_to") && !EMAIL_RE.test(value("form_smtp_reply_to"))) add("form_smtp_reply_to", "Adres do odpowiedzi jest nieprawidłowy.");
        if (!value("form_smtp_host")) add("form_smtp_host", "Podaj adres serwera SMTP.");
        const port = Number(value("form_smtp_port"));
        if (!Number.isInteger(port) || port < 1 || port > 65535) add("form_smtp_port", "Port musi być liczbą od 1 do 65535.");
        const timeout = Number(value("form_smtp_timeout") || 10);
        if (!Number.isInteger(timeout) || timeout < 1 || timeout > 120) add("form_smtp_timeout", "Limit czasu musi wynosić od 1 do 120 sekund.");
        if (value("form_smtp_user") && !form.elements.namedItem("form_smtp_password").value) add("form_smtp_password", "Podaj hasło użytkownika SMTP.");
      } else if (step === "appearance") {
        ["label_color", "label_background"].forEach((name) => {
          if (!HEX_RE.test(value(name))) add(name, "Kolor musi mieć format #RRGGBB.");
        });
      }
      errors.forEach((error) => fieldError(error.field, error.message));
      state.stepErrors[step] = errors;
      if (errors.length) {
        const first = errors[0].field === "fields"
          ? rowsBody.querySelector('[aria-invalid="true"]')
          : form.elements.namedItem(errors[0].field);
        const focusTarget = first instanceof RadioNodeList ? first[0] : first;
        if (focusTarget && focusTarget.focus) focusTarget.focus();
      }
      updateStepIndicators();
      return errors.length === 0;
    }

    // --------------------------------------------------------------------- slug
    let slugTimer = 0;
    function scheduleSlugCheck() {
      window.clearTimeout(slugTimer);
      slugTimer = window.setTimeout(checkSlug, 350);
      updatePublicUrl();
    }

    function updatePublicUrl() {
      const slug = slugify(slugInput.value);
      root.querySelector("[data-public-url-preview]").textContent = slug ? root.dataset.publicUrl.replace("__slug__", slug) : "—";
    }

    async function checkSlug() {
      const slug = slugify(slugInput.value);
      const status = root.querySelector("[data-slug-status]");
      if (!slug) {
        state.slugStatus = null;
        status.textContent = "";
        return null;
      }
      const requestId = ++state.slugRequest;
      status.textContent = "Sprawdzanie dostępności adresu…";
      try {
        const response = await fetch(`${root.dataset.slugUrl}?slug=${encodeURIComponent(slug)}`, {
          credentials: "same-origin", headers: { Accept: "application/json" },
        });
        const data = await response.json();
        if (requestId !== state.slugRequest) return state.slugStatus;
        state.slugStatus = data;
        status.textContent = data.message;
        status.classList.toggle("is-error", !data.available);
        fieldError("slug", data.available ? "" : data.message);
        return data;
      } catch (error) {
        status.textContent = "Nie udało się sprawdzić adresu. Zostanie sprawdzony przy zapisie.";
        return null;
      }
    }

    async function ensureSlugChecked() {
      const slug = slugify(value("slug"));
      const status = state.slugStatus && state.slugStatus.slug === slug ? state.slugStatus : await checkSlug();
      if (status && !status.available) {
        fieldError("slug", status.message);
        slugInput.focus();
        state.stepErrors.basic = [{ field: "slug", message: status.message }];
        updateStepIndicators();
        return false;
      }
      return true;
    }

    slugInput.addEventListener("input", () => {
      state.slugTouched = Boolean(slugInput.value.trim());
      scheduleSlugCheck();
    });
    slugInput.addEventListener("blur", () => {
      const normalized = slugify(slugInput.value);
      if (normalized !== slugInput.value) {
        slugInput.value = normalized;
        scheduleSlugCheck();
      }
    });
    titleInput.addEventListener("input", () => {
      if (!state.slugTouched) {
        slugInput.value = slugify(titleInput.value);
        scheduleSlugCheck();
      }
      updatePreview();
    });

    // ---------------------------------------------------------------- mail step
    function syncMailMode() {
      root.querySelector("[data-mail-custom]").hidden = value("mail_mode") !== "custom";
    }
    root.querySelectorAll("[data-mail-mode]").forEach((input) => input.addEventListener("change", syncMailMode));
    root.querySelectorAll("[data-smtp-security]").forEach((input) => input.addEventListener("change", () => {
      const port = form.elements.namedItem("form_smtp_port");
      if (input.value === "ssl" && port.value === "587") port.value = "465";
      if (input.value === "starttls" && port.value === "465") port.value = "587";
    }));
    syncMailMode();

    // ------------------------------------------------------------- appearance
    function updatePreview() {
      const labelText = value("label_text") || "Etykieta projektu";
      const color = value("label_color");
      const background = value("label_background");
      const logoOption = form.elements.namedItem("logo_id").selectedOptions[0];
      const logoUrl = logoOption ? logoOption.dataset.logoUrl || "" : "";
      const alignment = value("logo_alignment") || "left";
      root.querySelectorAll(".fiw-preview").forEach((preview) => {
        const label = preview.querySelector("[data-preview-label]");
        label.textContent = labelText;
        if (HEX_RE.test(color)) label.style.color = color;
        if (HEX_RE.test(background)) label.style.backgroundColor = background;
        preview.querySelector("[data-preview-title]").textContent = value("title") || "Tytuł formularza";
        const description = value("description").replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim();
        const descriptionElement = preview.querySelector("[data-preview-description]");
        descriptionElement.textContent = description.length > 160 ? `${description.slice(0, 157)}…` : description;
        descriptionElement.hidden = !description;
        const wrap = preview.querySelector("[data-preview-logo-wrap]");
        wrap.dataset.align = alignment;
        const image = preview.querySelector("[data-preview-logo]");
        image.hidden = !logoUrl;
        if (logoUrl) {
          image.src = logoUrl;
          image.alt = `Logo: ${logoOption.textContent.trim()}`;
        } else {
          image.removeAttribute("src");
        }
      });
      const contrast = root.querySelector("[data-contrast]");
      if (HEX_RE.test(color) && HEX_RE.test(background)) {
        const ratio = contrastRatio(color, background);
        const formatted = ratio.toFixed(1).replace(".", ",");
        contrast.textContent = ratio >= 4.5
          ? `Kontrast ${formatted}:1 – tekst etykiety jest czytelny (WCAG AA).`
          : `Uwaga: kontrast ${formatted}:1 jest za niski. Wybierz ciemniejszy tekst albo jaśniejsze tło (minimum 4,5:1).`;
        contrast.classList.toggle("is-warning", ratio < 4.5);
      }
    }
    ["label_text", "label_color", "label_background", "logo_id", "description"].forEach((name) => {
      const element = form.elements.namedItem(name);
      element.addEventListener("input", updatePreview);
      element.addEventListener("change", updatePreview);
    });
    root.querySelectorAll("[data-logo-alignment]").forEach((input) => input.addEventListener("change", updatePreview));

    // ------------------------------------------------------------------ summary
    function summaryWarnings() {
      const warnings = [];
      const issues = validateRows();
      if (state.analysis.warnings.length) warnings.push(`Uwagi z analizy pliku: ${state.analysis.warnings.length}.`);
      const uncertain = state.rows.filter((row) => row.key && !state.analysis.verified_source && row.confidence !== "high").length;
      if (uncertain) warnings.push(`Pola wykryte automatycznie, oznaczone do sprawdzenia: ${uncertain}.`);
      const changedJson = state.analysis.verified_source
        ? state.rows.filter((row) => row.key && ["name", "label", "type", "required"].some((key) => row[key] !== row.original[key])).length
        : 0;
      if (changedJson) warnings.push(`Zmienione pola z pliku JSON: ${changedJson}.`);
      const emptyChoices = state.rows.filter((row) => CHOICE_TYPES.has(row.type) && !row.options.length).length;
      if (emptyChoices) warnings.push(`Pola wyboru bez opcji: ${emptyChoices}. Uzupełnij je w edytorze pól.`);
      if (value("mail_mode") === "system" && root.querySelector('[data-mail-mode][value="system"]').closest("label").textContent.includes("nie jest jeszcze skonfigurowana")) {
        warnings.push("Poczta systemowa nie jest skonfigurowana. Wiadomości nie zostaną wysłane, dopóki ktoś jej nie ustawi.");
      }
      const color = value("label_color");
      const background = value("label_background");
      if (HEX_RE.test(color) && HEX_RE.test(background) && contrastRatio(color, background) < 4.5) {
        warnings.push("Kolory etykiety projektu mają za niski kontrast.");
      }
      if (issues.blocking) warnings.push("Tabela pól zawiera błędy blokujące.");
      return warnings;
    }

    function renderSummary() {
      const issues = validateRows();
      const modeLabels = { system: "Poczta systemowa", custom: "Indywidualny serwer SMTP", disabled: "Bez wysyłki" };
      const logoOption = form.elements.namedItem("logo_id").selectedOptions[0];
      const mail = value("mail_mode") === "custom"
        ? `${modeLabels.custom}: ${value("form_smtp_host")}:${value("form_smtp_port")}, nadawca ${value("form_smtp_mail_from")}`
        : modeLabels[value("mail_mode")] || "—";
      const entries = [
        ["file", "Importowany plik", `${state.file ? state.file.name : state.analysis.file.name} (${state.analysis.file.extension}, ${state.analysis.file.size_label})`],
        ["basic", "Nazwa administracyjna", value("name")],
        ["basic", "Tytuł publiczny", value("title")],
        ["basic", "Adres (slug)", `${slugify(value("slug"))} – ${root.dataset.publicUrl.replace("__slug__", slugify(value("slug")))}`],
        ["fields", "Pola i sekcje", `${issues.fieldCount} pól (wymagane: ${issues.required}), ${issues.sections} sekcji`],
        ["mail", "Poczta", mail],
        ["appearance", "Logo", logoOption && logoOption.value ? logoOption.textContent.trim() : "Bez logo"],
        ["basic", "Status publikacji", `Wersja robocza (nieopublikowana). ${form.elements.namedItem("is_active").checked ? "Aktywny" : "Nieaktywny"}, ${form.elements.namedItem("is_public").checked ? "widoczny publicznie po publikacji" : "niewidoczny publicznie"}.`],
      ];
      const summary = root.querySelector("[data-summary]");
      summary.replaceChildren(...entries.map(([step, term, description]) => {
        const wrapper = document.createElement("div");
        const dt = document.createElement("dt");
        dt.textContent = term;
        const dd = document.createElement("dd");
        const text = document.createElement("span");
        text.textContent = description || "—";
        const edit = document.createElement("button");
        edit.type = "button";
        edit.className = "fiw-link-button";
        edit.dataset.editStep = step;
        edit.textContent = "Zmień";
        edit.setAttribute("aria-label", `Zmień: ${term}`);
        dd.append(text, edit);
        wrapper.append(dt, dd);
        return wrapper;
      }));
      fillList(root.querySelector("[data-summary-warnings]"), root.querySelector("[data-summary-warning-list]"), summaryWarnings());
    }

    root.querySelector("[data-summary]").addEventListener("click", (event) => {
      const button = event.target.closest("[data-edit-step]");
      if (button) goTo(button.dataset.editStep);
    });

    // ------------------------------------------------------------------- submit
    async function submit(event) {
      event.preventDefault();
      if (state.busy || state.saved) return;
      showWizardError("");
      for (const step of ["fields", "basic", "mail", "appearance"]) {
        if (!validateStep(step)) {
          goTo(step);
          validateStep(step);
          announce(`Popraw błędy w etapie „${STEP_TITLES[step]}”.`);
          return;
        }
      }
      root.querySelector("[data-fields-json]").value = serializeRows();
      const body = new FormData(form);
      body.delete("form_file");
      setBusy(true);
      submitButton.textContent = "Zapisywanie…";
      announce("Zapisywanie formularza.");
      try {
        const response = await fetch(root.dataset.createUrl.replace("__token__", encodeURIComponent(state.token)), {
          method: "POST", body, credentials: "same-origin", headers: { Accept: "application/json" },
        });
        let data = {};
        try { data = await response.json(); } catch (error) { data = {}; }
        if (response.ok && data.ok) {
          state.saved = true;
          announce("Formularz został utworzony. Przechodzenie do edytora.");
          window.location.assign(data.redirect);
          return;
        }
        if (response.status === 409 && data.redirect) {
          state.saved = true;
          showWizardError(`${data.error} `);
          const link = document.createElement("a");
          link.href = data.redirect;
          link.textContent = "Przejdź do edytora formularza";
          wizardError.append(link);
          return;
        }
        handleServerErrors(data, response.status);
      } catch (error) {
        showWizardError("Brak połączenia z serwerem. Formularz nie został zapisany. Spróbuj ponownie.");
      } finally {
        if (!state.saved) {
          setBusy(false);
          submitButton.textContent = "Utwórz wersję roboczą";
        }
      }
    }

    function handleServerErrors(data, status) {
      if (data.row_errors) state.serverRowErrors = data.row_errors;
      const steps = data.steps || {};
      const failing = STEPS.filter((step) => steps[step] && steps[step].length);
      failing.forEach((step) => {
        state.stepErrors[step] = steps[step];
      });
      if (failing.length) {
        const step = failing[0];
        goTo(step);
        if (step === "fields") renderRows();
        steps[step].forEach((error) => fieldError(error.field, error.message));
        showWizardError(`Nie zapisano formularza. Popraw błędy w etapie „${STEP_TITLES[step]}”.`);
        updateStepIndicators();
        return;
      }
      if (status === 410) {
        resetAnalysis();
        goTo("file");
      }
      showWizardError(data.error || "Nie udało się zapisać formularza.");
    }

    // ------------------------------------------------------------------- wiring
    fileInput.addEventListener("change", () => selectFile(fileInput.files[0]));
    root.querySelector("[data-file-remove]").addEventListener("click", removeFile);
    ["dragenter", "dragover"].forEach((type) => dropzone.addEventListener(type, (event) => {
      event.preventDefault();
      dropzone.classList.add("is-dragover");
    }));
    ["dragleave", "drop"].forEach((type) => dropzone.addEventListener(type, (event) => {
      event.preventDefault();
      dropzone.classList.remove("is-dragover");
    }));
    dropzone.addEventListener("drop", (event) => {
      const files = event.dataTransfer && event.dataTransfer.files;
      if (!files || !files.length) return;
      if (files.length > 1) {
        fieldError("form_file", "Upuść tylko jeden plik.");
        return;
      }
      selectFile(files[0]);
    });
    nextButton.addEventListener("click", next);
    backButton.addEventListener("click", back);
    form.addEventListener("submit", submit);
    form.addEventListener("keydown", (event) => {
      // Enter in a text field must not submit the whole wizard.
      if (event.key === "Enter" && event.target.matches("input:not([type=checkbox]):not([type=radio]):not([type=file])")) {
        event.preventDefault();
        if (!event.target.closest("[data-fields-table]")) next();
      }
    });
    root.querySelectorAll("[data-step-button]").forEach((button) => {
      button.addEventListener("click", () => goTo(button.dataset.stepButton));
    });
    cancelButton.addEventListener("click", () => {
      if (state.analysis && !window.confirm("Przerwać tworzenie formularza? Wprowadzone dane zostaną utracone.")) return;
      discardServerImport();
      state.saved = true;
      window.location.assign(root.dataset.listUrl);
    });
    window.addEventListener("beforeunload", (event) => {
      if (state.analysis && !state.saved) {
        event.preventDefault();
        event.returnValue = "";
      }
    });

    goTo("file", { focus: false });
    updatePreview();
    updatePublicUrl();
  }

  document.querySelectorAll("[data-import-wizard]").forEach(init);
})();
