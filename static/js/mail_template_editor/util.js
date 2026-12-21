/* Małe narzędzia wspólne dla modułów edytora wiadomości. */
export function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  Object.entries(attributes || {}).forEach(([name, value]) => {
    if (value === undefined || value === null || value === false) return;
    if (name === "on") Object.entries(value).forEach(([event, handler]) => node.addEventListener(event, handler));
    else if (name === "class") node.className = value;
    else if (["value", "checked", "disabled", "hidden"].includes(name)) node[name] = value;
    else node.setAttribute(name, value === true ? "" : String(value));
  });
  node.append(...children.flat(2).filter((child) => child !== null && child !== undefined && child !== false && child !== ""));
  return node;
}

export async function postForm(url, body) {
  const response = await fetch(url, { method: "POST", body, headers: { Accept: "application/json" } });
  const payload = await response
    .json()
    .catch(() => ({ ok: false, error: "Nieoczekiwana odpowiedź serwera. Zaloguj się ponownie w nowej karcie." }));
  return { status: response.status, payload };
}
