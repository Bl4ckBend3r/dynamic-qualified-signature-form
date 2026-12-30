// Podgląd wyglądu strony: ramka pokazuje prawdziwą stronę z ustawieniami, których jeszcze nie zapisano.
(() => {
    "use strict";

    const editor = document.querySelector("[data-look-editor]");
    if (!editor) return;
    const find = (name) => editor.querySelector(`[data-look-${name}]`);
    const frame = find("preview");
    const box = find("frame");
    const page = find("page");
    const reset = find("reset");
    const defaults = find("defaults");
    const state = find("state");
    let device = editor.clientWidth < 600 ? "phone" : "desktop";
    let theme = document.documentElement.dataset.theme === "dark" ? "dark" : "light";
    let shownPage = "";
    let timer = 0;
    let submitting = false;

    const settings = () => {
        const values = new URLSearchParams(new FormData(editor));
        values.delete("csrf_token");
        return values;
    };
    const saved = settings().toString();
    const isDirty = () => settings().toString() !== saved;

    const load = () => {
        const values = settings();
        values.set("podglad_wygladu", "1");
        values.set("motyw", theme);
        // Ta sama strona wraca do miejsca, które administrator właśnie oglądał.
        const top = shownPage === page.value ? frame.contentWindow.scrollY : 0;
        shownPage = page.value;
        frame.onload = () => {
            const view = frame.contentWindow;
            view.scrollTo(0, top);
            // Podgląd służy do oglądania: odnośniki prowadziłyby do strony z zapisanym wyglądem.
            const stop = (event) => event.preventDefault();
            view.document.addEventListener("submit", stop, true);
            view.document.addEventListener("click", (event) => {
                if (event.target.closest("a, button")) {
                    stop(event);
                    event.stopPropagation();
                }
            }, true);
        };
        frame.contentWindow.location.replace(`${page.value}?${values}`);
    };

    const fit = () => {
        const width = device === "phone" ? 390 : 1280;
        const scale = Math.min(1, box.clientWidth / width);
        frame.style.width = `${width}px`;
        frame.style.height = `${box.clientHeight / scale}px`;
        frame.style.transform = `scale(${scale})`;
        frame.style.left = `${Math.max(0, (box.clientWidth - width * scale) / 2)}px`;
    };

    const mark = () => {
        editor.querySelectorAll("[data-look-device]").forEach((button) => {
            button.setAttribute("aria-pressed", String(button.dataset.lookDevice === device));
        });
        editor.querySelectorAll("[data-look-theme]").forEach((button) => {
            button.setAttribute("aria-pressed", String(button.dataset.lookTheme === theme));
        });
        const {main_color: main, button_color: button, line_color: line} = editor.elements;
        editor.querySelectorAll("[data-colors]").forEach((preset) => {
            const colors = Object.entries(JSON.parse(preset.dataset.colors));
            preset.setAttribute("aria-pressed", String(colors.every(([name, value]) => editor.elements[name].value === value)));
        });
        editor.querySelectorAll("[data-look-main]").forEach((shape) => shape.setAttribute("fill", main.value));
        editor.querySelectorAll("[data-look-button]").forEach((shape) => shape.setAttribute("fill", button.value));
        editor.querySelectorAll("[data-look-line]").forEach((shape) => shape.setAttribute("stroke", line.value));
        const dirty = isDirty();
        reset.disabled = !dirty;
        const message = dirty ? "Niezapisane zmiany widzisz tylko Ty." : "Tak wygląda strona teraz.";
        if (state.textContent !== message) state.textContent = message;
    };

    const update = () => {
        mark();
        window.clearTimeout(timer);
        timer = window.setTimeout(load, 300);
    };

    editor.addEventListener("input", (event) => {
        if (event.target !== page) update();
    });
    page.addEventListener("change", load);
    editor.addEventListener("reset", () => window.setTimeout(update));
    editor.addEventListener("submit", () => { submitting = true; });
    window.addEventListener("pageshow", () => { submitting = false; });
    window.addEventListener("beforeunload", (event) => {
        if (!submitting && isDirty()) event.preventDefault();
    });
    editor.addEventListener("click", (event) => {
        const button = event.target.closest("button");
        if (!button) return;
        const values = button === defaults ? button.dataset.lookDefaults : button.dataset.colors;
        if (values) {
            Object.entries(JSON.parse(values)).forEach(([name, value]) => {
                editor.elements[name].value = value;
            });
            update();
        } else if (button.dataset.lookDevice) {
            device = button.dataset.lookDevice;
            mark();
            fit();
        } else if (button.dataset.lookTheme) {
            theme = button.dataset.lookTheme;
            mark();
            load();
        }
    });

    [find("toolbar"), box, reset, defaults].forEach((element) => { element.hidden = false; });
    new ResizeObserver(fit).observe(box);
    fit();
    mark();
    load();
})();
