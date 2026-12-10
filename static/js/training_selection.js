document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("[data-training-picker], [data-document-trainings]").forEach(scope => {
        const groupedInputs = [...scope.querySelectorAll('input[type="checkbox"][data-selection-group]')];
        const contractedGroups = [...scope.querySelectorAll("[data-contracted-selection-group]")]
            .map(input => input.dataset.contractedSelectionGroup.trim().toLocaleLowerCase("pl-PL"))
            .filter(Boolean);

        groupedInputs.forEach(input => {
            if (!input.dataset.trainingBaseDisabled) {
                input.dataset.trainingBaseDisabled = input.disabled ? "true" : "false";
            }
        });

        const updateSelectionGroups = () => {
            const selectedGroups = new Set(contractedGroups);
            groupedInputs.filter(input => input.checked).forEach(input => {
                const group = input.dataset.selectionGroup.trim().toLocaleLowerCase("pl-PL");
                if (group) selectedGroups.add(group);
            });

            groupedInputs.forEach(input => {
                const group = input.dataset.selectionGroup.trim().toLocaleLowerCase("pl-PL");
                const blockedByGroup = Boolean(group) && !input.checked && selectedGroups.has(group);
                input.disabled = input.dataset.trainingBaseDisabled === "true" || blockedByGroup;
            });
        };

        groupedInputs.forEach(input => input.addEventListener("change", updateSelectionGroups));
        updateSelectionGroups();
    });

    document.querySelectorAll("[data-training-disclosure]").forEach(disclosure => {
        const toggle = disclosure.querySelector("[data-training-disclosure-toggle]");
        const panel = disclosure.querySelector("[data-training-disclosure-panel]");
        if (!toggle || !panel) return;
        toggle.addEventListener("click", () => {
            const expanded = toggle.getAttribute("aria-expanded") === "true";
            toggle.setAttribute("aria-expanded", expanded ? "false" : "true");
            toggle.textContent = expanded ? "Wybierz szkolenia" : "Ukryj wybór szkoleń";
            panel.hidden = expanded;
        });
    });

    document.querySelectorAll("[data-training-picker]").forEach(picker => {
    const inputs = [...picker.querySelectorAll("[data-training-price]")];
    const usedNode = picker.querySelector("[data-training-used]");
    const remainingNode = picker.querySelector("[data-training-remaining]");
    const progress = picker.querySelector("[data-training-progress]");
    const alertNode = picker.querySelector("[data-training-limit-alert]");
    const submitButton = picker.querySelector("[data-training-submit]");
    const currency = picker.dataset.trainingCurrency || "PLN";
    const rawLimit = picker.dataset.trainingLimit;
    const limit = rawLimit === "" ? null : Number(rawLimit);
    const formatter = new Intl.NumberFormat("pl-PL", {
        style: "currency",
        currency,
        useGrouping: "always",
    });

    const selectedTotal = () => {
        const selected = new Map();
        inputs.forEach(input => {
            if (input.type === "hidden" || input.checked) {
                selected.set(input.value, Number(input.dataset.trainingPrice || 0));
            }
        });
        return [...selected.values()].reduce((total, price) => total + price, 0);
    };

    const update = () => {
        const selected = selectedTotal();
        const locked = Number(picker.dataset.trainingLockedTotal || 0);
        const exceeded = limit !== null && selected > limit;

        if (usedNode) usedNode.textContent = formatter.format(locked);
        if (remainingNode && limit !== null) {
            remainingNode.textContent = formatter.format(Math.max(0, limit - selected));
        }
        if (progress && limit !== null) {
            progress.value = Math.min(selected, Math.max(limit, 1));
        }
        if (alertNode) {
            alertNode.hidden = !exceeded;
            alertNode.textContent = exceeded
                ? `Wybrane szkolenia przekraczają limit o ${formatter.format(selected - limit)}. Odznacz szkolenie, aby zapisać wybór.`
                : "";
        }
        if (submitButton) {
            submitButton.disabled = exceeded;
        }

        inputs.filter(input => input.type === "checkbox").forEach(input => {
            const card = input.closest("[data-training-card]");
            if (!card) return;
            card.classList.toggle("is-selected", input.checked);
            const status = card.querySelector("[data-training-status]");
            if (status) {
                status.textContent = input.checked ? "Wybrane" : input.dataset.trainingDefaultStatus || "Dostępne";
            }
        });
    };

    inputs.forEach(input => input.addEventListener("change", update));
    picker.addEventListener("submit", event => {
        if (limit === null) return;
        const used = selectedTotal();
        if (used > limit) {
            event.preventDefault();
            update();
            alertNode?.focus();
        }
    });
    update();
    });
});
