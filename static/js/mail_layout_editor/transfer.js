/* Eksport i import wyglądu. Plik nie zawiera logo (jego numer nie jest przenośny), stopki ani danych SMTP. */
const SIZE_LIMIT = 64 * 1024;
const LOCAL_KEYS = new Set(["logo_id"]);

export function exportLayout(values, spec) {
  const layout = Object.fromEntries(
    Object.entries(values)
      .filter(([key]) => !LOCAL_KEYS.has(key))
      .map(([key, value]) => [key, spec.numbers[key] ? Number(value) : value]),
  );
  const url = URL.createObjectURL(new Blob([JSON.stringify({ ...spec.export, layout }, null, 2)], { type: "application/json" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = "uklad-wiadomosci.json";
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/* Zwraca { patch, skipped } albo { error }; każda wartość przechodzi tę samą walidację co pola edytora. */
export async function readLayoutFile(file, spec, parse) {
  if (file.size > SIZE_LIMIT) return { error: "Plik jest za duży. To nie jest eksport układu wiadomości." };
  let data;
  try {
    data = JSON.parse(await file.text());
  } catch (_error) {
    return { error: "Nie udało się odczytać pliku. Wybierz plik JSON wyeksportowany z tego edytora." };
  }
  if (data?.format !== spec.export.format || !data.layout || typeof data.layout !== "object") return { error: "To nie jest plik z wyglądem wiadomości." };
  if (data.version !== spec.export.version) return { error: "Plik pochodzi z innej wersji edytora i nie można go wczytać." };
  const patch = {};
  const skipped = [];
  Object.entries(data.layout).forEach(([key, value]) => {
    const known = Object.hasOwn(spec.defaults, key) && !LOCAL_KEYS.has(key) && ["string", "number"].includes(typeof value);
    const result = known ? parse(key, String(value)) : { error: "unknown" };
    if (result.error) skipped.push(key);
    else patch[key] = result.value;
  });
  return Object.keys(patch).length ? { patch, skipped } : { error: "Plik nie zawiera żadnych poprawnych ustawień." };
}
