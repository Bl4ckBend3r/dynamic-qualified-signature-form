/*
 * Lista wiadomości systemowych: filtry działają też bez skryptu (zwykły formularz GET).
 * Skrypt wysyła formularz od razu po zmianie listy rozwijanej i filtruje wiersze podczas pisania,
 * a adres strony zachowuje filtry, więc powrót z edytora wraca do tego samego widoku.
 */
const root = document.querySelector(".mtm");
const form = root?.querySelector("[data-mtm-filters]");
if (form) {
  root.classList.add("is-ready");
  const rows = [...root.querySelectorAll("[data-mtm-row]")];
  const count = root.querySelector("[data-mtm-count]");
  const total = count?.textContent.match(/z (\d+)/)?.[1];
  const search = form.querySelector("[data-mtm-search]");
  form.querySelectorAll("select").forEach((select) => select.addEventListener("change", () => form.requestSubmit()));
  search.addEventListener("input", () => {
    const phrase = search.value.trim().toLocaleLowerCase("pl");
    let visible = 0;
    rows.forEach((row) => {
      row.hidden = Boolean(phrase) && !row.dataset.search.includes(phrase);
      if (!row.hidden) visible += 1;
    });
    if (count) count.textContent = `Wyświetlono ${visible} z ${total} ${root.dataset.noun || "wiadomości"}.`;
  });
  search.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  // Rozwinięte menu akcji zamyka się po kliknięciu obok lub klawiszem Escape.
  document.addEventListener("click", (event) => {
    root.querySelectorAll(".mtm-menu[open]").forEach((menu) => {
      if (!menu.contains(event.target)) menu.open = false;
    });
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    root.querySelectorAll(".mtm-menu[open]").forEach((menu) => {
      menu.open = false;
      menu.querySelector("summary").focus();
    });
  });
}
