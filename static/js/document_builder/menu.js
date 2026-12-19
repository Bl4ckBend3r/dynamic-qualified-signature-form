/* Rozwijane menu paska narzędzi: mysz, klawiatura i zamykanie kliknięciem poza menu. */
export function initializeMenus(root) {
  const menus = [...root.querySelectorAll("[data-builder-menu]")].map((node) => ({
    toggle: node.querySelector("[data-builder-menu-toggle]"),
    list: node.querySelector("[data-builder-menu-list]"),
    node,
  }));
  const items = (menu) => [...menu.list.querySelectorAll("button:not([disabled]):not([hidden])")];

  function close(menu, { focus = false } = {}) {
    if (menu.list.hidden) return;
    menu.list.hidden = true;
    menu.toggle.setAttribute("aria-expanded", "false");
    if (focus) menu.toggle.focus();
  }
  function open(menu) {
    menus.forEach((other) => close(other));
    menu.list.hidden = false;
    menu.toggle.setAttribute("aria-expanded", "true");
    // Menu przy prawej krawędzi otwiera się w lewo, żeby nie poszerzać strony.
    menu.list.classList.remove("is-end");
    if (menu.list.getBoundingClientRect().right > document.documentElement.clientWidth - 8) menu.list.classList.add("is-end");
  }

  menus.forEach((menu) => {
    menu.toggle.addEventListener("click", (event) => {
      if (!menu.list.hidden) close(menu);
      else {
        open(menu);
        // Otwarcie z klawiatury przenosi fokus; myszą zaznaczenie w dokumencie zostaje nienaruszone.
        if (event.detail === 0) items(menu)[0]?.focus();
      }
    });
    menu.node.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !menu.list.hidden) {
        event.preventDefault();
        event.stopPropagation();
        close(menu, { focus: true });
        return;
      }
      const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
      if (!step || event.target.matches("input, select")) return;
      event.preventDefault();
      if (menu.list.hidden) open(menu);
      const options = items(menu);
      const index = options.indexOf(document.activeElement);
      options[(index + step + options.length) % options.length]?.focus();
    });
    menu.list.addEventListener("click", (event) => {
      if (event.target.closest("button") && !event.target.closest("[data-builder-menu-keep]")) close(menu);
    });
  });
  document.addEventListener("pointerdown", (event) => {
    menus.forEach((menu) => {
      if (!menu.node.contains(event.target)) close(menu);
    });
  });
  root.addEventListener("focusin", (event) => {
    menus.forEach((menu) => {
      if (!menu.node.contains(event.target)) close(menu);
    });
  });
}
