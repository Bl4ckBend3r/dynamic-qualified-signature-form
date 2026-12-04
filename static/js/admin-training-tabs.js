
(() => {
    "use strict";

    const page = document.querySelector(
        ".training-detail-page"
    );

    const nav = page?.querySelector(
        "[data-training-tabs]"
    );

    if (!page || !nav) return;

    const tabs = [
        ...nav.querySelectorAll("a[data-training-tab]")
    ].filter((tab) => {
        const id = tab.getAttribute("href")?.slice(1);

        return id && page.querySelector(
            `.training-section#${CSS.escape(id)}`
        );
    });

    if (!tabs.length) return;

    const entries = tabs.map((tab) => {
        const id = tab.getAttribute("href").slice(1);

        const panel = page.querySelector(
            `.training-section#${CSS.escape(id)}`
        );

        tab.id = `training-tab-${id}`;

        tab.setAttribute("role", "tab");
        tab.setAttribute("aria-controls", id);

        panel.setAttribute("role", "tabpanel");
        panel.setAttribute("aria-labelledby", tab.id);
        panel.setAttribute("tabindex", "0");

        return { tab, panel, id };
    });

    nav.setAttribute("role", "tablist");

    function activate(
        id,
        { focus = false, updateUrl = false } = {}
    ) {
        const active =
            entries.find((item) => item.id === id) ||
            entries[0];

        entries.forEach(({ tab, panel }) => {
            const selected = tab === active.tab;

            tab.setAttribute(
                "aria-selected",
                String(selected)
            );

            tab.tabIndex = selected ? 0 : -1;

            panel.hidden = !selected;
        });

        if (
            updateUrl &&
            window.location.hash !== `#${active.id}`
        ) {
            window.history.pushState(
                null,
                "",
                `#${active.id}`
            );
        }

        if (focus) {
            active.tab.focus();
        }
    }

    /* Początkowa zakładka */

    const initialId = decodeURIComponent(
        window.location.hash.slice(1)
    );

    activate(initialId);

    page.setAttribute(
        "data-training-tabs-ready",
        "true"
    );

    /* Kliknięcie zakładki */

    nav.addEventListener("click", (event) => {
        const tab = event.target.closest(
            "a[data-training-tab]"
        );

        if (
            !tab ||
            !nav.contains(tab) ||
            event.defaultPrevented ||
            event.button !== 0 ||
            event.metaKey ||
            event.ctrlKey ||
            event.shiftKey ||
            event.altKey
        ) {
            return;
        }

        event.preventDefault();

        activate(
            tab.getAttribute("href").slice(1),
            { updateUrl: true }
        );
    });

    /* Nawigacja klawiaturą */

    nav.addEventListener("keydown", (event) => {
        const index = entries.findIndex(
            ({ tab }) => tab === document.activeElement
        );

        if (index === -1) return;

        if (event.key === " ") {
            event.preventDefault();
            entries[index].tab.click();
            return;
        }

        let next = index;

        if (event.key === "ArrowRight") {
            next = (index + 1) % entries.length;
        } else if (event.key === "ArrowLeft") {
            next = (index - 1 + entries.length) %
                   entries.length;
        } else if (event.key === "Home") {
            next = 0;
        } else if (event.key === "End") {
            next = entries.length - 1;
        } else {
            return;
        }

        event.preventDefault();

        activate(entries[next].id, {
            focus: true,
            updateUrl: true
        });
    });

    /* Obsługa cofania i linków do zakładek */

    const syncWithUrl = () => {
        activate(
            decodeURIComponent(
                window.location.hash.slice(1)
            )
        );
    };

    window.addEventListener(
        "popstate",
        syncWithUrl
    );

    window.addEventListener(
        "hashchange",
        syncWithUrl
    );

    const statusLabels = {
        present: ["Obecny", "✓"], absent: ["Nieobecny", "×"],
        excused: ["Usprawiedliwiony", "○"], pending: ["Oczekuje", "…"],
    };
    page.querySelectorAll("[data-attendance-session]").forEach((card) => {
        const bulk = card.querySelector("[data-attendance-bulk]");
        if (!bulk) return;
        const rows = [...card.querySelectorAll("[data-attendance-row]")];
        const search = card.querySelector("[data-attendance-search]");
        const filters = [...card.querySelectorAll("[data-attendance-filter]")];
        const selected = bulk.querySelector("[data-attendance-selected]");
        const error = card.querySelector("[data-attendance-error]");
        const message = card.querySelector("[data-attendance-message]");
        const empty = card.querySelector("[data-attendance-empty]");
        let activeFilter = "all";
        let busy = false;

        const update = () => {
            const query = search.value.trim().toLocaleLowerCase();
            const counts = {all: 0, present: 0, absent: 0, excused: 0, pending: 0};
            let visible = 0;
            rows.forEach((row) => {
                const matchesSearch = row.dataset.search.includes(query);
                if (matchesSearch) {
                    counts.all += 1;
                    counts[row.dataset.status] += 1;
                }
                row.hidden = !matchesSearch || (activeFilter !== "all" && row.dataset.status !== activeFilter);
                if (row.hidden) row.querySelector("[data-attendance-choice]").checked = false;
                else visible += 1;
            });
            card.querySelectorAll("[data-attendance-count]").forEach((node) => {
                node.textContent = counts[node.dataset.attendanceCount];
            });
            const count = rows.filter((row) => !row.hidden && row.querySelector("[data-attendance-choice]").checked).length;
            selected.textContent = `Zaznaczono: ${count}`;
            bulk.querySelectorAll("[data-attendance-submit]").forEach((button) => {
                button.disabled = busy || count === 0;
            });
            if (empty) empty.hidden = visible !== 0;
        };

        const setStatus = (row, status) => {
            row.dataset.status = status;
            const state = row.querySelector("[data-attendance-state]");
            state.className = `attendance-state attendance-state--${status}`;
            state.querySelector("[aria-hidden]").textContent = statusLabels[status][1];
            state.querySelector("[data-attendance-state-label]").textContent = statusLabels[status][0];
            row.querySelectorAll("[data-attendance-action]").forEach((button) => {
                const active = button.value === status;
                button.classList.toggle("is-active", active);
                button.setAttribute("aria-pressed", String(active));
            });
        };

        const save = async (form, status) => {
            busy = true;
            error.hidden = true;
            message.textContent = "Zapisywanie…";
            card.querySelectorAll("[data-attendance-action]").forEach((button) => { button.disabled = true; });
            update();
            try {
                const data = new FormData(form);
                data.set("status", status);
                const response = await fetch(form.action, {
                    method: "POST", body: data, credentials: "same-origin",
                    headers: {Accept: "application/json"},
                });
                const result = await response.json().catch(() => null);
                if (!response.ok || !result?.ok) throw new Error(result?.error || "Nie udało się zapisać obecności.");
                const updated = new Set(result.participant_ids.map(String));
                rows.forEach((row) => {
                    if (updated.has(row.dataset.participantId)) {
                        setStatus(row, result.status);
                        row.querySelector("[data-attendance-choice]").checked = false;
                    }
                });
                message.textContent = "Zmiany zapisane.";
            } catch (failure) {
                error.textContent = failure.message || "Nie udało się zapisać obecności.";
                error.hidden = false;
                message.textContent = "";
            } finally {
                busy = false;
                card.querySelectorAll("[data-attendance-action]").forEach((button) => { button.disabled = false; });
                update();
            }
        };

        filters.forEach((button) => button.addEventListener("click", () => {
            activeFilter = button.dataset.attendanceFilter;
            filters.forEach((item) => {
                const active = item === button;
                item.classList.toggle("is-active", active);
                item.setAttribute("aria-pressed", String(active));
            });
            update();
        }));
        search.addEventListener("input", update);
        card.querySelectorAll("[data-attendance-choice]").forEach((choice) => choice.addEventListener("change", update));
        bulk.querySelector("[data-attendance-select-all]").addEventListener("click", () => {
            rows.forEach((row) => { if (!row.hidden) row.querySelector("[data-attendance-choice]").checked = true; });
            update();
        });
        bulk.querySelector("[data-attendance-select-none]").addEventListener("click", () => {
            rows.forEach((row) => { row.querySelector("[data-attendance-choice]").checked = false; });
            update();
        });
        bulk.addEventListener("submit", (event) => {
            event.preventDefault();
            if (!busy && event.submitter?.value) save(bulk, event.submitter.value);
        });
        card.querySelectorAll("[data-attendance-inline]").forEach((form) => form.addEventListener("submit", (event) => {
            event.preventDefault();
            if (!busy && event.submitter?.value) save(form, event.submitter.value);
        }));
        update();
    });
})();
