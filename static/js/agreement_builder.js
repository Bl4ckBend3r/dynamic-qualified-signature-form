/*
 * Strona formularza: wybór źródła dokumentu, pliki DOCX, katalog zmiennych i okno kreatora.
 * Sam kreator znajduje się w static/js/document_builder/ (wejście: main.js).
 */
(function () {
  "use strict";

  const formatLastSaved = (value) => {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value || "");
    const pad = (part) => String(part).padStart(2, "0");
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}, ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  };
  let agreementBuilderWindow = null;
  let agreementBuilderIdentity = null;

  function updateLastSavedStatus(status, value) {
    if (!status || !value) return;
    status.replaceChildren("Ostatni zapis: ");
    const time = document.createElement("time");
    time.dateTime = value;
    time.dataset.documentLastSaved = "";
    time.textContent = formatLastSaved(value);
    status.append(time);
  }

  function initializePopupButtons() {
    document
      .querySelectorAll(
        "[data-agreement-builder-popup], [data-document-builder-popup]",
      )
      .forEach((button) => {
        button.addEventListener("click", () => {
          const formId = String(button.dataset.formId || "");
          const documentType = String(
            button.dataset.documentType || "agreement",
          );
          const identity = `${button.dataset.documentId || documentType}:${formId}`;
          const builderUrl = button.dataset.builderUrl;
          const launcher = button.closest(
            '[data-source-panel="builder"], .agreement-builder-launcher, .document-builder-launcher',
          );
          const error = launcher?.querySelector(
            "[data-agreement-builder-popup-error], [data-document-builder-popup-error]",
          );
          if (agreementBuilderWindow && !agreementBuilderWindow.closed) {
            if (agreementBuilderIdentity !== identity) {
              agreementBuilderWindow.location.href = builderUrl;
              agreementBuilderIdentity = identity;
            }
            agreementBuilderWindow.focus();
            if (error) error.hidden = true;
            return;
          }
          const width = Math.min(screen.availWidth, 1800);
          const height = Math.min(screen.availHeight, 1100);
          agreementBuilderWindow = window.open(
            builderUrl,
            "agreementBuilder",
            `popup=yes,width=${width},height=${height},left=0,top=0,resizable=yes,scrollbars=yes`,
          );
          if (!agreementBuilderWindow) {
            if (error) {
              error.textContent =
                "Przeglądarka zablokowała otwarcie kreatora w nowym oknie. Zezwól na wyskakujące okna dla tej strony i spróbuj ponownie.";
              error.hidden = false;
            }
            return;
          }
          agreementBuilderIdentity = identity;
          agreementBuilderWindow.focus();
          if (error) error.hidden = true;
        });
      });
    window.addEventListener("message", (event) => {
      if (
        event.origin !== window.location.origin ||
        !["agreement-builder-saved", "document-builder-saved"].includes(
          event.data?.type,
        )
      )
        return;
      const button = event.data.documentType
        ? document.querySelector(
            `[data-document-builder-popup][data-document-type="${String(event.data.documentType)}"][data-form-id="${String(event.data.formId)}"]`,
          )
        : document.querySelector(
            `[data-agreement-builder-popup][data-form-id="${String(event.data.formId)}"]`,
          );
      const scope = button?.closest("[data-document-source-scope]");
      const status = scope?.querySelector(
        "[data-agreement-builder-parent-status], [data-document-builder-parent-status]",
      );
      updateLastSavedStatus(
        status,
        event.data.updatedAt || new Date().toISOString(),
      );
      if (event.data.activated) {
        const radio = scope?.querySelector(
          'input[type="radio"][value="builder"]',
        );
        if (radio) {
          radio.checked = true;
          radio.dispatchEvent(new Event("change", { bubbles: true }));
        }
      }
    });
  }

  function initializeSourceSwitching() {
    ["contract", "declaration"].forEach((prefix) => {
      const radios = [
        ...document.querySelectorAll(`input[name="${prefix}_template_source"]`),
      ];
      if (!radios.length) return;
      const scope =
        radios[0].closest("[data-document-source-scope]") || document;
      const sync = () => {
        const source =
          radios.find((radio) => radio.checked)?.value || "builder";
        scope.querySelectorAll("[data-source-panel]").forEach((panel) => {
          panel.hidden = panel.dataset.sourcePanel !== source;
        });
        scope
          .querySelectorAll("[data-document-variable-catalog]")
          .forEach((catalog) => {
            catalog.hidden = source === "builder";
          });
        scope
          .querySelectorAll("[data-document-source-option]")
          .forEach((option) => {
            const active = option.dataset.source === source;
            option.classList.toggle("is-active", active);
            option.dataset.active = String(active);
          });
        scope.dataset.templateSource = source;
      };
      radios.forEach((radio) => radio.addEventListener("change", sync));
      sync();
    });
  }

  function initializeLastSavedTimestamps() {
    document.querySelectorAll("[data-document-last-saved]").forEach((time) => {
      const value = time.getAttribute("datetime") || time.textContent;
      time.textContent = formatLastSaved(value);
    });
  }

  function initializeDocxDropzones() {
    document.querySelectorAll(".document-docx-dropzone").forEach((dropzone) => {
      const input = dropzone.querySelector('input[type="file"]');
      if (!input) return;
      ["dragenter", "dragover"].forEach((eventName) =>
        dropzone.addEventListener(eventName, (event) => {
          event.preventDefault();
          dropzone.classList.add("is-dragover");
        }),
      );
      ["dragleave", "drop"].forEach((eventName) =>
        dropzone.addEventListener(eventName, () => {
          dropzone.classList.remove("is-dragover");
        }),
      );
      dropzone.addEventListener("drop", (event) => {
        event.preventDefault();
        const files = event.dataTransfer?.files;
        if (
          !files?.length ||
          !String(files[0].name || "")
            .toLocaleLowerCase("pl-PL")
            .endsWith(".docx")
        )
          return;
        input.files = files;
        input.dispatchEvent(new Event("change", { bubbles: true }));
      });
    });
  }

  async function copyText(value) {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(value);
      return;
    }
    const fallback = document.createElement("textarea");
    fallback.value = value;
    fallback.setAttribute("readonly", "");
    fallback.style.position = "fixed";
    fallback.style.opacity = "0";
    document.body.append(fallback);
    fallback.select();
    const copied = document.execCommand("copy");
    fallback.remove();
    if (!copied) throw new Error("copy_failed");
  }

  function initializeVariableCatalogs() {
    document
      .querySelectorAll("[data-document-variable-catalog]")
      .forEach((catalog) => {
        const search = catalog.querySelector("[data-document-variable-search]");
        const status = catalog.querySelector(
          "[data-document-variable-copy-status]",
        );
        const empty = catalog.querySelector("[data-document-variable-empty]");
        let statusTimer = null;
        const filter = () => {
          const query = String(search?.value || "")
            .trim()
            .toLocaleLowerCase("pl-PL");
          let visibleCount = 0;
          catalog
            .querySelectorAll("[data-document-variable-card]")
            .forEach((item) => {
              const visible =
                !query ||
                String(item.dataset.variableSearchText || "")
                  .toLocaleLowerCase("pl-PL")
                  .includes(query);
              item.hidden = !visible;
              if (visible) visibleCount += 1;
            });
          catalog
            .querySelectorAll("[data-document-variable-category]")
            .forEach((category) => {
              category.hidden = !category.querySelector(
                "[data-document-variable-card]:not([hidden])",
              );
            });
          if (empty) empty.hidden = visibleCount > 0;
        };
        search?.addEventListener("input", filter);
        catalog.addEventListener("click", async (event) => {
          const item = event.target.closest("[data-document-variable-card]");
          if (!item || !catalog.contains(item)) return;
          const value = item.dataset.copyVariable || "";
          try {
            await copyText(value);
            item.classList.add("is-copied");
            if (status) status.textContent = `Skopiowano: ${value}`;
            window.clearTimeout(statusTimer);
            statusTimer = window.setTimeout(() => {
              item.classList.remove("is-copied");
              if (status) status.textContent = "";
            }, 1400);
          } catch (_) {
            if (status)
              status.textContent =
                "Nie udało się skopiować zmiennej. Zaznacz ją ręcznie.";
          }
        });
        filter();
      });
  }

  document.addEventListener("DOMContentLoaded", () => {
    initializeSourceSwitching();
    initializeLastSavedTimestamps();
    initializeDocxDropzones();
    initializeVariableCatalogs();
    initializePopupButtons();
  });
})();
