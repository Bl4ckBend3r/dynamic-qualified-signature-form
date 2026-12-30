(() => {
    "use strict";

    const STORAGE_KEY = "ui-theme";
    const THEMES = new Set(["light", "dark"]);
    const root = document.documentElement;

    /* Motyw dla osób, które same go nie wybrały, ustawia administrator w „Wygląd strony”. */
    const preferredTheme = () => THEMES.has(root.dataset.defaultTheme) ? root.dataset.defaultTheme : (
        window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light"
    );

    const storedTheme = () => {
        if (THEMES.has(root.dataset.previewTheme)) return root.dataset.previewTheme;
        try {
            const value = window.localStorage.getItem(STORAGE_KEY);
            return THEMES.has(value) ? value : null;
        } catch (_error) {
            return null;
        }
    };

    const updateToggle = (toggle, theme) => {
        const nextTheme = theme === "dark" ? "light" : "dark";
        const nextLabel = nextTheme === "dark" ? "Włącz ciemny motyw" : "Włącz jasny motyw";
        toggle.setAttribute("aria-label", nextLabel);
        toggle.setAttribute("title", nextLabel);
        toggle.setAttribute("aria-pressed", theme === "dark" ? "true" : "false");
        const icon = toggle.querySelector("[data-theme-icon]");
        if (icon) icon.textContent = theme === "dark" ? "☀" : "☾";
        const label = toggle.querySelector("[data-theme-label]");
        if (label) label.textContent = theme === "dark" ? "Jasny" : "Ciemny";
    };

    const applyTheme = (theme) => {
        const safeTheme = THEMES.has(theme) ? theme : preferredTheme();
        root.dataset.theme = safeTheme;
        root.style.colorScheme = safeTheme;
        document.querySelectorAll("[data-theme-toggle]").forEach((toggle) => {
            updateToggle(toggle, safeTheme);
        });
        return safeTheme;
    };

    const saveTheme = (theme) => {
        try {
            window.localStorage.setItem(STORAGE_KEY, theme);
        } catch (_error) {
            // The applied theme still works for this page when storage is unavailable.
        }
    };

    const initialTheme = applyTheme(storedTheme() || preferredTheme());

    const bindToggles = () => {
        applyTheme(root.dataset.theme || initialTheme);
        document.querySelectorAll("[data-theme-toggle]").forEach((toggle) => {
            if (toggle.dataset.themeBound === "true") return;
            toggle.dataset.themeBound = "true";
            toggle.addEventListener("click", () => {
                const nextTheme = root.dataset.theme === "dark" ? "light" : "dark";
                applyTheme(nextTheme);
                saveTheme(nextTheme);
            });
        });
    };

    /* Gęstość widoku modułu wiadomości: ten sam mechanizm preferencji co motyw (localStorage, przed pierwszym rysowaniem). */
    const DENSITY_KEY = "ui-density";
    const DENSITIES = new Set(["compact", "standard", "comfortable"]);
    const storedDensity = () => {
        try {
            const value = window.localStorage.getItem(DENSITY_KEY);
            return DENSITIES.has(value) ? value : "standard";
        } catch (_error) {
            return "standard";
        }
    };
    const applyDensity = (density) => {
        const safeDensity = DENSITIES.has(density) ? density : "standard";
        root.dataset.density = safeDensity;
        document.querySelectorAll("[data-density-select]").forEach((select) => {
            select.value = safeDensity;
        });
        return safeDensity;
    };
    applyDensity(storedDensity());

    const bindDensity = () => {
        applyDensity(root.dataset.density);
        document.querySelectorAll("[data-density-select]").forEach((select) => {
            if (select.dataset.densityBound === "true") return;
            select.dataset.densityBound = "true";
            select.addEventListener("change", () => {
                const density = applyDensity(select.value);
                try {
                    window.localStorage.setItem(DENSITY_KEY, density);
                } catch (_error) {
                    // Bez pamięci przeglądarki ustawienie działa do końca wizyty na stronie.
                }
                window.dispatchEvent(new CustomEvent("ui-density-change", {detail: {density}}));
            });
        });
    };

    const bindAll = () => {
        bindToggles();
        bindDensity();
    };

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", bindAll, {once: true});
    } else {
        bindAll();
    }

    window.addEventListener("storage", (event) => {
        if (event.key === STORAGE_KEY || event.key === null) {
            applyTheme(storedTheme() || preferredTheme());
        }
        if (event.key === DENSITY_KEY || event.key === null) {
            applyDensity(storedDensity());
        }
    });
})();
