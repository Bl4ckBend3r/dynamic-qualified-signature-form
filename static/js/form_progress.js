// Postęp wypełniania w wyglądach „Kapsuły” i „Poświata”: ile wymaganych pól jest już gotowych.
(() => {
    "use strict";

    const form = document.getElementById("public-submission-form");
    const header = form?.parentElement.querySelector(".card-header");
    if (!header) return;
    const progress = document.createElement("div");
    const text = document.createElement("span");
    progress.className = "form-progress";
    progress.hidden = true;
    progress.append(text);

    const isReady = (row) => {
        const controls = [...row.querySelectorAll("input:not([type=hidden]), select, textarea")]
            .filter((control) => control.closest(".form-row") === row);
        const options = controls.filter((control) => control.matches("[type=checkbox], [type=radio]"));
        if (options.length) return options.some((option) => option.checked);
        const isFilled = (control) => control.value.trim() !== "" && control.validity.valid;
        const required = controls.filter((control) => control.required);
        return required.length ? required.every(isFilled) : controls.some(isFilled);
    };

    const show = () => {
        if (form.hidden) return;
        // Pola warunkowe liczą się dopiero wtedy, gdy je widać.
        const rows = [...form.querySelectorAll(".form-row")].filter((row) => row.getClientRects().length
            && [...row.querySelectorAll(".required-marker:not([hidden])")].some((marker) => marker.closest(".form-row") === row));
        const ready = rows.filter(isReady).length;
        progress.hidden = !rows.length;
        progress.style.setProperty("--done", rows.length ? ready / rows.length : 0);
        text.textContent = ready === rows.length ? "Wymagane pola gotowe" : `Wymagane pola: ${ready} z ${rows.length}`;
    };

    if (document.documentElement.classList.contains("public-glow")) header.append(progress);
    else header.after(progress);
    ["input", "change", "click"].forEach((name) => form.addEventListener(name, () => requestAnimationFrame(show)));
    requestAnimationFrame(show);
})();
