// Stan zapisu formularza ustawień. Zapis pozostaje zwykłym wysłaniem formularza.
(() => {
    const form = document.querySelector("[data-form-tabbed]");
    const status = form?.querySelector("[data-save-state]");
    if (!form || !status) return;
    const label = status.querySelector("[data-save-state-label]");
    const button = form.querySelector("[data-save-form]");
    const LABELS = {
        dirty: "Niezapisane zmiany",
        saving: "Zapisywanie…",
    };
    let beforeSaving = "clean";

    function setState(state) {
        if (status.dataset.saveState === state) return;
        status.dataset.saveState = state;
        label.textContent = LABELS[state];
    }
    const markDirty = () => setState("dirty");

    form.addEventListener("input", markDirty);
    form.addEventListener("change", markDirty);
    // Kreator workflow oznacza zmiany po kliknięciu (np. dodanie etapu) bez zdarzenia input.
    form.addEventListener("click", () => window.setTimeout(() => {
        if (status.dataset.saveState !== "saving" && typeof formIsDirty !== "undefined" && formIsDirty
            && status.dataset.saveState !== "error") markDirty();
    }));
    // Rejestrowane po walidacji workflow, więc widzi zatrzymane wysłanie.
    form.addEventListener("submit", (event) => {
        if (event.defaultPrevented || event.submitter?.hasAttribute("formaction")) return;
        if (status.dataset.saveState === "saving") {
            event.preventDefault();
            return;
        }
        beforeSaving = status.dataset.saveState;
        setState("saving");
        button?.setAttribute("aria-disabled", "true");
    });
    window.addEventListener("pageshow", (event) => {
        if (!event.persisted || status.dataset.saveState !== "saving") return;
        button?.removeAttribute("aria-disabled");
        setState(beforeSaving === "clean" ? "dirty" : beforeSaving);
    });
})();
