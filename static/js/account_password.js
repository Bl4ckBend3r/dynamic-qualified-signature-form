// Formularz „Zmień hasło”: pokazywanie haseł, wskaźnik wymagań i podpowiedzi przy polach.
// Walidacja w przeglądarce tylko pomaga; o zmianie hasła zawsze decyduje serwer.
(() => {
  const form = document.querySelector("[data-account-password]");
  if (!form) return;
  const minLength = Number(form.dataset.minLength || 12);
  const maxLength = Number(form.dataset.maxLength || 4096);
  const input = (name) => form.querySelector(`[data-password-input="${name}"]`);
  const current = input("current_password");
  const next = input("new_password");
  const confirm = input("new_password_confirm");
  const submit = form.querySelector("[data-account-submit]");
  const summary = form.querySelector("[data-requirements-summary]");

  form.querySelectorAll("[data-password-toggle]").forEach((button) => {
    const target = document.getElementById(button.getAttribute("aria-controls"));
    const label = button.getAttribute("aria-label").replace(/^Pokaż hasło: /, "");
    button.addEventListener("click", () => {
      const show = target.type === "password";
      target.type = show ? "text" : "password";
      button.setAttribute("aria-pressed", String(show));
      button.textContent = show ? "Ukryj" : "Pokaż";
      button.setAttribute("aria-label", `${show ? "Ukryj" : "Pokaż"} hasło: ${label}`);
    });
  });

  const checks = {
    length: () => next.value.length >= minLength && next.value.length <= maxLength,
    different: () => next.value !== "" && next.value !== current.value,
    match: () => confirm.value !== "" && next.value === confirm.value,
  };
  let lastSummary = "";
  const updateRequirements = () => {
    let met = 0;
    Object.entries(checks).forEach(([key, check]) => {
      const item = form.querySelector(`[data-requirement="${key}"]`);
      const ok = check();
      if (ok) met += 1;
      item.dataset.state = ok ? "met" : "unmet";
      item.querySelector("[data-requirement-state]").textContent = ok ? ": spełnione" : ": niespełnione";
    });
    const text = next.value ? `Spełniono ${met} z ${Object.keys(checks).length} wymagań nowego hasła.` : "";
    if (text !== lastSummary) {
      lastSummary = text;
      summary.textContent = text;
    }
  };

  const setError = (field, message) => {
    const error = form.querySelector(`[data-error-for="${field.name}"]`);
    error.textContent = message;
    error.hidden = !message;
    if (message) field.setAttribute("aria-invalid", "true");
    else field.removeAttribute("aria-invalid");
  };

  [current, next, confirm].forEach((field) => {
    field.addEventListener("input", () => {
      updateRequirements();
      // Błąd znika, gdy użytkownik poprawia pole; nowy pojawi się dopiero przy wysyłce.
      if (field.getAttribute("aria-invalid") === "true") setError(field, "");
    });
  });

  form.addEventListener("submit", (event) => {
    if (form.dataset.submitting === "true") {
      event.preventDefault();
      return;
    }
    const problems = [];
    if (!current.value) problems.push([current, "Podaj aktualne hasło."]);
    if (!next.value) problems.push([next, "Podaj nowe hasło."]);
    else if (!checks.length()) problems.push([next, `Nowe hasło nie spełnia wymagań bezpieczeństwa. Hasło musi mieć minimum ${minLength} znaków.`]);
    else if (current.value && !checks.different()) problems.push([next, "Nowe hasło musi różnić się od aktualnego."]);
    if (!confirm.value) problems.push([confirm, "Powtórz nowe hasło."]);
    else if (next.value && !checks.match()) problems.push([confirm, "Podane hasła nie są identyczne."]);
    [current, next, confirm].forEach((field) => setError(field, ""));
    if (problems.length) {
      event.preventDefault();
      problems.forEach(([field, message]) => setError(field, message));
      problems[0][0].focus();
      return;
    }
    form.dataset.submitting = "true";
    submit.disabled = true;
    submit.setAttribute("aria-busy", "true");
    submit.textContent = "Zmienianie hasła…";
  });

  // Powrót z pamięci podręcznej przeglądarki (przycisk Wstecz) odblokowuje formularz.
  window.addEventListener("pageshow", () => {
    form.dataset.submitting = "false";
    submit.disabled = false;
    submit.removeAttribute("aria-busy");
    submit.textContent = "Zmień hasło";
  });

  updateRequirements();
  const firstInvalid = form.querySelector("[aria-invalid='true']");
  if (firstInvalid) firstInvalid.focus();
})();
