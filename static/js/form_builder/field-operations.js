/*
 * Czyste, niemutujące operacje na stanie pól edytora.
 * Każda operacja zwraca nową tablicę i podmienia wyłącznie obiekty na zmienionej ścieżce,
 * dzięki czemu historia Undo/Redo przechowuje tanie referencje zamiast głębokich kopii.
 */
import { FIELD_TYPE_META, OPTION_TYPES } from "./field-catalog.js";
import { serializeFields, uniqueFieldName, withKey } from "./serialization.js";

export function locate(fields, key) {
  for (let index = 0; index < fields.length; index += 1) {
    const field = fields[index];
    if (field._key === key) return { field, parentKey: null, index, siblings: fields };
    if (Array.isArray(field.fields)) {
      const childIndex = field.fields.findIndex((child) => child._key === key);
      if (childIndex >= 0) {
        return { field: field.fields[childIndex], parentKey: field._key, index: childIndex, siblings: field.fields };
      }
    }
  }
  return null;
}

const replaceSiblings = (fields, parentKey, mutate) => {
  if (!parentKey) return mutate([...fields]);
  return fields.map((field) =>
    field._key === parentKey ? { ...field, fields: mutate([...(field.fields || [])]) } : field,
  );
};

export function updateField(fields, key, patch) {
  const found = locate(fields, key);
  if (!found) return fields;
  const changed = Object.entries(patch).some(([name, value]) => found.field[name] !== value);
  if (!changed) return fields;
  return replaceSiblings(fields, found.parentKey, (siblings) => {
    siblings[found.index] = { ...found.field, ...patch };
    return siblings;
  });
}

export function insertField(fields, field, { parentKey = null, index = null } = {}) {
  return replaceSiblings(fields, parentKey, (siblings) => {
    const target = index === null ? siblings.length : Math.max(0, Math.min(index, siblings.length));
    siblings.splice(target, 0, field);
    return siblings;
  });
}

export function removeField(fields, key) {
  const found = locate(fields, key);
  if (!found) return fields;
  return replaceSiblings(fields, found.parentKey, (siblings) => {
    siblings.splice(found.index, 1);
    return siblings;
  });
}

/* Przeniesienie w obrębie tego samego kontenera (pola główne albo jedna grupa). */
export function moveField(fields, key, targetIndex, patch = null) {
  const found = locate(fields, key);
  if (!found) return fields;
  return replaceSiblings(fields, found.parentKey, (siblings) => {
    const [item] = siblings.splice(found.index, 1);
    const adjusted = found.index < targetIndex ? targetIndex - 1 : targetIndex;
    siblings.splice(Math.max(0, Math.min(adjusted, siblings.length)), 0, patch ? { ...item, ...patch } : item);
    return siblings;
  });
}

/*
 * Przesunięcie o jedną pozycję. Na granicy sekcji pole najpierw "przechodzi"
 * do sąsiedniej sekcji (zmiana właściwości section bez zmiany kolejności),
 * tak jak przesuwanie elementu przez nagłówek sekcji w kreatorach formularzy.
 */
export function moveBy(fields, key, delta) {
  const found = locate(fields, key);
  if (!found) return fields;
  const neighbour = found.siblings[found.index + delta];
  if (!neighbour) return fields;
  if (!found.parentKey && (neighbour.section || "") !== (found.field.section || "")) {
    return updateField(fields, key, { section: neighbour.section || "" });
  }
  return replaceSiblings(fields, found.parentKey, (siblings) => {
    [siblings[found.index], siblings[found.index + delta]] = [siblings[found.index + delta], siblings[found.index]];
    return siblings;
  });
}

export function sectionRuns(fields) {
  const runs = [];
  fields.forEach((field, index) => {
    const section = field.section || "";
    const last = runs[runs.length - 1];
    if (last && last.section === section) last.keys.push(field._key);
    else runs.push({ section, start: index, keys: [field._key] });
  });
  return runs;
}

export function sectionNames(fields) {
  return [...new Set(fields.map((field) => field.section || "").filter(Boolean))];
}

export function moveToSection(fields, key, section) {
  const found = locate(fields, key);
  if (!found || found.parentKey) return fields;
  const runs = sectionRuns(fields.filter((field) => field._key !== key));
  const run = [...runs].reverse().find((candidate) => candidate.section === section);
  const remaining = fields.filter((field) => field._key !== key);
  const insertAt = run ? run.start + run.keys.length : remaining.length;
  const result = [...remaining];
  result.splice(insertAt, 0, { ...found.field, section });
  return result;
}

export function renameSectionRun(fields, runStart, newName) {
  const runs = sectionRuns(fields);
  const run = runs.find((candidate) => candidate.start === runStart);
  if (!run) return fields;
  const keys = new Set(run.keys);
  return fields.map((field) => (keys.has(field._key) ? { ...field, section: newName } : field));
}

/* Nowa sekcja od wskazanego pola do końca jego bieżącej sekcji. */
export function splitSection(fields, key, name) {
  const index = fields.findIndex((field) => field._key === key);
  if (index < 0) return fields;
  const run = sectionRuns(fields).find((candidate) => candidate.keys.includes(key));
  const keys = new Set(run.keys.slice(run.keys.indexOf(key)));
  return fields.map((field) => (keys.has(field._key) ? { ...field, section: name } : field));
}

export function createField(type, siblings, workflowSteps, { nested = false } = {}) {
  const name = uniqueFieldName(siblings, type);
  const field = {
    id: null,
    name,
    label: FIELD_TYPE_META[type]?.defaultLabel || `Nowe pole ${name}`,
    type,
    required: false,
    width: "full",
    width_span: 12,
    placeholder: "",
    section: "",
    document_label: "",
    options: OPTION_TYPES.has(type) ? ["Opcja 1", "Opcja 2"] : [],
  };
  if (type === "checkbox") field.options = [{ value: "Tak", label: "Opcja 1" }];
  if (!nested) {
    field.availability = workflowSteps.map((step, index) => ({
      step: step.id,
      visible: index === 0,
      editable: index === 0 && type !== "static_text",
      required: false,
    }));
    field.document_usage = { declaration: false };
  }
  if (type === "static_text") field.content_html = "";
  if (type === "file") {
    field.allowed_extensions = ["pdf"];
    field.verify_electronic_signature = false;
  }
  if (type === "repeatable_group") {
    Object.assign(field, { fields: [], min_items: 1, max_items: 20, add_label: "Dodaj", item_label: "Element", options: [] });
  }
  return withKey(field);
}

export function duplicateField(fields, key) {
  const found = locate(fields, key);
  if (!found) return { fields, key: null };
  const source = serializeFields([found.field])[0];
  const copy = withKey({
    ...structuredClone(source),
    _key: undefined,
    id: null,
    name: uniqueFieldName(found.siblings, found.field.type, `${found.field.name}_kopia`),
    label: `${found.field.label || found.field.name} (kopia)`,
  });
  return {
    fields: insertField(fields, copy, { parentKey: found.parentKey, index: found.index + 1 }),
    key: copy._key,
  };
}

/* Pola, których warunki widoczności lub wymagalności odwołują się do wskazanej nazwy. */
export function conditionDependents(fields, name) {
  const refers = (rule) => {
    if (!rule || typeof rule !== "object") return false;
    if (Array.isArray(rule)) return rule.some(refers);
    if (rule.field === name) return true;
    return Object.values(rule).some((value) => typeof value === "object" && refers(value));
  };
  return fields.filter((field) => field.name !== name && (refers(field.visible_if) || refers(field.required_if)));
}

export function conditionFieldNames(rule, result = new Set()) {
  if (!rule || typeof rule !== "object") return result;
  if (Array.isArray(rule)) {
    rule.forEach((item) => conditionFieldNames(item, result));
    return result;
  }
  if (typeof rule.field === "string") result.add(rule.field);
  Object.values(rule).forEach((value) => {
    if (value && typeof value === "object") conditionFieldNames(value, result);
  });
  return result;
}

export function flatFields(fields) {
  return fields.flatMap((field) => [
    { field, parentKey: null },
    ...(Array.isArray(field.fields) ? field.fields.map((child) => ({ field: child, parentKey: field._key })) : []),
  ]);
}
