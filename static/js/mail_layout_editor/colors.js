/* Obliczenia kolorów według WCAG 2.2 (względna luminancja i współczynnik kontrastu). */
const HEX = /^#[0-9a-f]{6}$/;

/* Zwraca zapis #rrggbb albo null; brakujący „#” jest uzupełniany. */
export function normalizeHex(text) {
  const value = String(text || "").trim().toLowerCase();
  const candidate = value.startsWith("#") ? value : `#${value}`;
  return HEX.test(candidate) ? candidate : null;
}

const channels = (hex) => [1, 3, 5].map((start) => parseInt(hex.slice(start, start + 2), 16));

function luminance(hex) {
  const [r, g, b] = channels(hex).map((value) => {
    const part = value / 255;
    return part <= 0.04045 ? part / 12.92 : ((part + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

export function contrast(first, second) {
  const [light, dark] = [luminance(first), luminance(second)].sort((a, b) => b - a);
  return (light + 0.05) / (dark + 0.05);
}

function mix(hex, target, share) {
  const goal = channels(target);
  return `#${channels(hex)
    .map((value, index) => Math.round(value + (goal[index] - value) * share).toString(16).padStart(2, "0"))
    .join("")}`;
}

/* Najmniejsza zmiana koloru w stronę czerni lub bieli, która spełnia minimum na wszystkich tłach naraz. */
export function readableColor(color, backgrounds, minimum) {
  for (let step = 1; step <= 50; step += 1) {
    for (const target of ["#000000", "#ffffff"]) {
      const candidate = mix(color, target, step / 50);
      if (backgrounds.every((background) => contrast(candidate, background) >= minimum)) return candidate;
    }
  }
  return null;
}
