-- SEC-045: szkolenia, w których zajętych miejsc jest więcej niż wynosi limit.
-- Tylko odczyt. MariaDB 10.6+ (JSON_TABLE). Wynik nie zawiera danych uczestników.
--
-- Miejsce liczone jak w aplikacji (SubmissionTrainingService.lock_for_agreement):
--   * zajęte: is_locked = 1 albo status z LOCKING_STATUSES;
--   * wolne: wybór bez wgranej podpisanej umowy, rezygnacja, anulowanie, usunięcie z listy;
--   * zgłoszenie w archiwum nie zajmuje miejsca. Kolumna dodatkowo_w_archiwum pokazuje, ile miejsc
--     potrzeba do przywrócenia tych zgłoszeń; aplikacja odmawia przywrócenia, gdy brakuje miejsc.
-- Limit (seat_limit): bieżący katalog formularza, także dla szkoleń archiwalnych w katalogu, a dla
-- szkolenia spoza katalogu limit zapisany przy wyborze (tu najwyższy z zapisanych).

SET NAMES utf8mb4;
SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;
START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY;

-- 1. Przekroczenia. Brak wierszy = brak przekroczeń.
WITH zajete AS (
    SELECT fs.form_slug,
           st.training_id,
           MAX(st.training_name_snapshot) AS nazwa,
           SUM(fs.deleted_at IS NULL) AS zajete_miejsca,
           SUM(fs.deleted_at IS NOT NULL) AS w_archiwum,
           MAX(CASE WHEN JSON_VALUE(st.training_snapshot, '$.capacity') REGEXP '^[0-9]+$'
                    THEN CAST(JSON_VALUE(st.training_snapshot, '$.capacity') AS SIGNED) END) AS limit_przy_wyborze
    FROM submission_trainings st
    JOIN form_submissions fs ON fs.id = st.submission_id
    WHERE st.is_locked = 1
       OR st.status IN ('agreement_uploaded_by_beneficiary', 'agreement_waiting_for_office_signature',
                        'agreement_signed_by_office', 'locked')
    GROUP BY fs.form_slug, st.training_id
),
katalog AS (
    SELECT f.slug,
           COALESCE(NULLIF(TRIM(t.id), ''), t.nazwa) AS training_id,
           MAX(t.nazwa) AS nazwa,
           MAX(CASE WHEN COALESCE(t.capacity, t.seat_limit) REGEXP '^[0-9]+$'
                    THEN CAST(COALESCE(t.capacity, t.seat_limit) AS SIGNED) END) AS limit_miejsc
    FROM forms f
    -- Dokumenty są zapisane jako lista albo (starsze formularze) jako obiekt.
    JOIN JSON_TABLE(JSON_EXTRACT(f.definition_json, '$.documents.declaration', '$.documents[*]'), '$[*]' COLUMNS (
             dokument VARCHAR(255) PATH '$.id',
             NESTED PATH '$.fields[*]' COLUMNS (
                 typ VARCHAR(64) PATH '$.type',
                 NESTED PATH '$.catalog[*]' COLUMNS (
                     id VARCHAR(255) PATH '$.id',
                     nazwa VARCHAR(512) PATH '$.name',
                     capacity VARCHAR(32) PATH '$.capacity',
                     seat_limit VARCHAR(32) PATH '$.seat_limit')))) t
    WHERE t.typ = 'training_selection'
      AND (t.dokument = 'declaration' OR JSON_TYPE(JSON_EXTRACT(f.definition_json, '$.documents')) = 'OBJECT')
    GROUP BY f.slug, COALESCE(NULLIF(TRIM(t.id), ''), t.nazwa)
),
wynik AS (
    SELECT z.form_slug, z.training_id,
           COALESCE(NULLIF(k.nazwa, ''), z.nazwa) AS nazwa,
           IF(k.training_id IS NULL, z.limit_przy_wyborze, k.limit_miejsc) AS limit_miejsc,
           z.zajete_miejsca, z.w_archiwum, z.limit_przy_wyborze,
           IF(k.training_id IS NULL, 'zapisany przy wyborze', 'katalog') AS zrodlo_limitu
    FROM zajete z
    LEFT JOIN katalog k
      ON CONVERT(k.slug USING utf8mb4) COLLATE utf8mb4_bin = CONVERT(z.form_slug USING utf8mb4) COLLATE utf8mb4_bin
     AND CONVERT(k.training_id USING utf8mb4) COLLATE utf8mb4_bin = CONVERT(z.training_id USING utf8mb4) COLLATE utf8mb4_bin
)
SELECT form_slug AS formularz,
       training_id AS identyfikator_szkolenia,
       nazwa AS nazwa_szkolenia,
       limit_miejsc AS skonfigurowany_limit,
       zajete_miejsca,
       zajete_miejsca - limit_miejsc AS miejsca_ponad_limit,
       w_archiwum AS dodatkowo_w_archiwum,
       limit_przy_wyborze AS najwyzszy_limit_przy_wyborze,
       zrodlo_limitu
FROM wynik
WHERE zajete_miejsca > limit_miejsc
ORDER BY miejsca_ponad_limit DESC, formularz, identyfikator_szkolenia;

-- 2. Kompletność: zgłoszenia ze starą podpisaną umową, których aplikacja nie przeniosła jeszcze
-- do submission_trainings. Nie liczy ich ani aplikacja, ani zapytanie 1. Oczekiwane: 0.
SELECT COUNT(*) AS zgloszenia_ze_starym_zapisem_umow
FROM form_submissions fs
WHERE fs.training_agreements REGEXP '"(signature_valid|signed)"[[:space:]]*:[[:space:]]*true'
  AND fs.deleted_at IS NULL
  AND NOT EXISTS (SELECT 1 FROM submission_trainings st WHERE st.submission_id = fs.id);

ROLLBACK;
