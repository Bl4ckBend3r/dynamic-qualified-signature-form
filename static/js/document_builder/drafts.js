/*
 * Szkice lokalne z poprzedniej wersji edytora.
 *
 * Edytor nie zapisuje już treści dokumentów w localStorage, ponieważ mogą zawierać dane osobowe.
 * Szkice pozostawione wcześniej można jeszcze przywrócić; znikają po zapisie albo odrzuceniu.
 */
import { readText, textPaths } from "./model.js";
import { parseJson, storage } from "./dom.js";

const SCHEMA_VERSION = 1;

const timestamp = (value) => {
  const parsed = Date.parse(String(value || ""));
  return Number.isFinite(parsed) ? parsed : null;
};

function blockHasContent(block) {
  if (!block || typeof block !== "object") return false;
  const paths = textPaths(block);
  if (paths.length) return paths.some((path) => readText(block, path).trim());
  if (block.type === "criteria_table") return Array.isArray(block.criteria) && block.criteria.length > 0;
  if (block.type === "training_table") return Array.isArray(block.columns) && block.columns.length > 0;
  if (["participant_data", "participant_contact", "project_info"].includes(block.type)) return Array.isArray(block.fields) && block.fields.length > 0;
  return block.type === "participant_address" || (block.type === "form_field" && Boolean(String(block.field || "").trim()));
}

function documentHasContent(value) {
  if (!Array.isArray(value?.blocks) || !value.blocks.length) return false;
  const emptyParagraph = value.blocks.some((block) => block?.type === "paragraph" && Array.isArray(block.runs) && !readText(block, "content").trim());
  return !emptyParagraph && value.blocks.some(blockHasContent);
}

export function createDrafts({ key, legacyKey, formId, documentType, backendUpdatedAt, backendIsNew }) {
  function read(storageKey, legacy) {
    const raw = storage.get(storageKey);
    if (!raw) return null;
    const value = parseJson(raw, null);
    const envelope = legacy && value ? { schemaVersion: SCHEMA_VERSION, formId, documentType, savedAt: value.savedAt, document: value.document } : value;
    const valid =
      Number(envelope?.schemaVersion) === SCHEMA_VERSION &&
      Number(envelope.formId) === formId &&
      envelope.documentType === documentType &&
      timestamp(envelope.savedAt) !== null &&
      Number(envelope.document?.version) === SCHEMA_VERSION &&
      (!envelope.document.document_type || envelope.document.document_type === documentType) &&
      documentHasContent(envelope.document);
    if (valid) return envelope;
    storage.remove(storageKey);
    return null;
  }

  const discard = () => {
    storage.remove(key);
    storage.remove(legacyKey);
  };

  return {
    discard,
    load() {
      let draft = read(key, false);
      if (legacyKey && legacyKey !== key) {
        const legacy = draft ? null : read(legacyKey, true);
        storage.remove(legacyKey);
        if (legacy) {
          // Przeniesienie istniejącego szkicu pod aktualny klucz, bez dopisywania nowych treści.
          storage.set(key, JSON.stringify(legacy));
          draft = legacy;
        }
      }
      if (!draft) return null;
      const backend = timestamp(backendUpdatedAt);
      if (backendIsNew || (backend !== null && timestamp(draft.savedAt) > backend)) return draft.document;
      storage.remove(key);
      return null;
    },
  };
}
