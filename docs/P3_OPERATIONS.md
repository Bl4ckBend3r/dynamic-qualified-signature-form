# P3 — obserwowalność, odtwarzanie awaryjne i wydajność

Ten runbook opisuje operacje utrzymaniowe dla PostgreSQL i MariaDB. Wszystkie próby restore i obciążenia wykonuj wyłącznie w środowisku odizolowanym. Migracje uruchamia job/pre-deploy, nigdy każdy worker aplikacji.

## Obserwowalność

### Konfiguracja

| Zmienna | Domyślna | Znaczenie |
|---|---:|---|
| `SERVICE_NAME` | `dynamic-qualified-signature-form` | nazwa usługi w logach |
| `LOG_FORMAT` | `text` | `text` albo JSON |
| `LOG_LEVEL` | `INFO` | poziom loggera procesu |
| `METRICS_ENABLED` | `true` | udostępnienie `/metrics` |
| `METRICS_TOKEN` | pusty | token Bearer lub `X-Metrics-Token`; bez tokenu tylko loopback i tylko poza produkcją |
| `TRUSTED_PROXY_HOPS` | `0` | liczba jawnie zaufanych proxy |

`services/observability.py` dodaje `request_id` i `correlation_id` do logów requestu oraz `X-Request-ID` do odpowiedzi. Przekazany przez klienta identyfikator jest honorowany tylko za zaufanym proxy i przy bezpiecznym formacie; inaczej powstaje UUID. Nieoczekiwane wyjątki są logowane ze stack trace po stronie serwera, a klient otrzymuje kontrolowane 500 z request ID.

Log JSON zawiera czas UTC, poziom, logger, zdarzenie, środowisko i nazwę usługi, a dla HTTP także metodę, endpoint, status i czas. Nie loguj payloadów, tokenów, PESEL-i, adresów e-mail, pełnych prywatnych nazw plików ani URL-i storage. Redaktor jest ostatnią barierą, nie zgodą na umieszczanie sekretów w komunikacie.

Zdarzenia domenowe obejmują utworzenie zgłoszenia, zapis wyboru i blokadę miejsca szkoleniowego, odrzucenie z powodu capacity, generację dokumentu, wynik weryfikacji podpisu, decyzję urzędnika, przejście workflow, błąd wysyłki maila, awarię storage i błąd readiness.

### Metryki i alerty

`/metrics` wystawia liczbę i czas requestów, czas/awarie operacji PDF, podpisu, storage i maila, odrzucenia capacity oraz błędy readiness. Etykiety mają ograniczoną kardynalność (`method`, endpoint Flask, klasa statusu, stabilna operacja/typ); nie zawierają ID zgłoszeń, tokenów ani ścieżek.

W produkcji ustaw długi `METRICS_TOKEN` i ogranicz endpoint również sieciowo. Docelowe alerty powinny co najmniej obejmować wzrost 5xx, p95/p99, błędy storage/maila/podpisu, brak świeżego backupu, nieudany restore test i readiness. Konkretne progi, kanały eskalacji i okna czasowe: **DO USTALENIA z właścicielem**.

`/live` odpowiada wyłącznie, czy proces HTTP żyje; nie dowodzi gotowości zależności. `/ready` sprawdza bazę i zgodność schematu i powinien sterować dopuszczeniem ruchu. Odpowiedź 503 z `/ready` oznacza pozostawienie instancji poza ruchem i diagnostykę po request ID/logach, nie restart w nieskończonej pętli.

## Backup

`scripts/maintenance/backup_restore.py` używa natywnego `pg_dump --format=custom`/`pg_restore` albo `mariadb-dump --single-transaction`/`mariadb`. Poświadczenia nie trafiają do argumentów komendy: PostgreSQL używa `PGPASSWORD`, MariaDB tymczasowego pliku klienta z ograniczonymi uprawnieniami.

```powershell
python -m scripts.maintenance.backup_restore backup --database-url $env:DATABASE_URL --output-dir C:\isolated\p3-backup --storage-source C:\isolated\storage
python -m scripts.maintenance.backup_restore verify --manifest C:\isolated\p3-backup\manifest-YYYYMMDDTHHMMSSZ.json
```

Manifest zapisuje czas UTC, silnik, rozmiar i SHA-256 dumpu, bieżącą rewizję i dynamicznie wyznaczony pojedynczy head Alembic, commit SHA oraz inventory/checksumy kontrolowanego storage. Nie zapisuje URL bazy ani haseł.

Opcja `--storage-source` służy testowej, kontrolowanej kopii lokalnego drzewa. Produkcyjny Nextcloud wymaga snapshotu/backupów infrastrukturalnych wykonanych spójnie z bazą; kopiowanie luźnych plików przez WebDAV nie jest snapshotem. Retencja dzienna/tygodniowa/miesięczna, szyfrowanie, klucze, kopia off-site, RPO i RTO: **DO USTALENIA z właścicielem i infrastrukturą**.

## Izolowany restore i test DR

Restore odmawia pracy, jeśli nie są spełnione wszystkie warunki:

- `P3_ALLOW_ISOLATED_RESTORE=true`;
- host jest lokalny lub nazwanym serwisem CI;
- nazwa bazy zawiera `test`, `restore` albo `_dr`;
- silnik odpowiada manifestowi;
- baza docelowa i katalog storage są puste;
- checksumy backupu są poprawne.

```powershell
$env:P3_ALLOW_ISOLATED_RESTORE='true'
python -m scripts.maintenance.backup_restore restore --manifest C:\isolated\p3-backup\manifest-YYYYMMDDTHHMMSSZ.json --database-url $env:RESTORE_DATABASE_URL --storage-destination C:\isolated\restored-storage
$env:DATABASE_URL=$env:RESTORE_DATABASE_URL
alembic upgrade head
python -m scripts.maintenance.verify_restore_integrity --database-url $env:RESTORE_DATABASE_URL --storage-root C:\isolated\restored-storage --expectations C:\isolated\fixture-expectations.json
```

Nigdy nie uruchamiaj tej procedury na produkcji. Po odtworzeniu sprawdź: SHA-256 każdego pliku, rewizję/current/head, wymagane tabele, dokładne liczniki fixture, osierocone relacje, dokument wygenerowany, dokument podpisany i załącznik, a także `/ready`. `.github/workflows/p3-restore.yml` wykonuje pełny test osobno dla PostgreSQL i MariaDB cyklicznie/manualnie, przerywa na błędzie i zachowuje artefakty przez 7 dni.

### Procedura incydentowa

1. Potwierdź incydent i wyznacz osobę decyzyjną; zabezpiecz logi i request ID.
2. Zatrzymaj dopływ zapisów: maintenance/read-only albo wyłączenie ruchu do workerów.
3. Wybierz wspólny punkt backupu DB i snapshotu Nextcloud zgodny z zaakceptowanym RPO.
4. Zweryfikuj manifest i SHA-256 przed restore.
5. Odtwórz DB odpowiednim narzędziem do nowej, pustej instancji tego samego silnika.
6. Odtwórz snapshot storage bez modyfikowania dokumentów i zweryfikuj inventory/checksumy.
7. Odczytaj `alembic current` oraz pojedynczy `alembic heads`.
8. Jeśli backup jest starszy od aplikacji, wykonaj `alembic upgrade head` raz, jako kontrolowany krok deploymentu. Worker nie migruje bazy.
9. Uruchom kontrolę integralności i wymagaj `/ready` = 200.
10. Wykonaj smoke odczytu formularza, zgłoszenia i trzech klas dokumentów bez wysyłania maili.
11. Po akceptacji właściciela stopniowo dopuść ruch i obserwuj błędy/latencję; zachowaj raport incydentu.

## Wydajność i konkurencja

Zainstaluj `requirements-dev.txt`. Dane są syntetyczne (`example.invalid`); dostępne rozmiary to 100, 1000 i 10000 zgłoszeń.

```powershell
python -m performance.seed_data --database-url $env:PERF_DATABASE_URL --submissions 1000 --output performance-context.json
locust -f performance\submissions_list.py --headless -u 10 -r 2 -t 60s --host http://127.0.0.1:8000 --csv p3-lists
locust -f performance\public_status.py --headless -u 10 -r 2 -t 60s --host http://127.0.0.1:8000 --csv p3-status
python -m performance.submissions_benchmark --sizes 100,1000 --repetitions 10 --output report.json
python -m performance.pdf_generation --concurrency 1,5,10,20 --repetitions 4 --output pdf-report.json
```

Listy obejmują wszystkie/moje/nieprzypisane/przeterminowane, filtrowanie i paginację; status publiczny sprawdza token poprawny, błędny i należący do innego zgłoszenia. Raportuj p50/p95/p99, throughput, błędy, liczbę zapytań SQL i szczyt pamięci PDF. Warianty PDF: simple, medium, tabela i logo; pliki wynikowe są usuwane.

`performance/check_regression.py` porównuje raport z zaakceptowanym baseline. Tolerancję p95, error rate i throughput zatwierdza właściciel przed włączeniem blokady CI; nie ustanawiaj arbitralnego SLA. `.github/workflows/p3-performance.yml` uruchamia krótki PR smoke oraz pełniejszy profil nightly/manualnie. Testów obciążeniowych nie uruchamiaj na produkcji.

Realna konkurencja miejsc używa `P3_POSTGRES_TEST_URL` i `P3_MARIADB_TEST_URL`. `tests/test_training_concurrency_integration.py` wymaga dokładnie jednego sukcesu dla 10 prób na jedno miejsce oraz 15 sukcesów dla 50 prób przy capacity 20 i pięciu istniejących blokadach, bez duplikatów i z końcowym stanem 20. Sprawdza też nakładające się wgranie umowy, przywrócenie z archiwum, zmianę limitu i rezygnację; ta część działa zawsze na SQLite, a na serwerach po ustawieniu zmiennych.

Na MariaDB aplikacja łączy się w trybie `READ COMMITTED` (`database.py`, SEC-045), tak jak domyślnie PostgreSQL. Bez tego dwie osoby mogły dostać to samo ostatnie miejsce. Serwer z włączonym logiem binarnym musi mieć `binlog_format` `MIXED` albo `ROW`; przy `STATEMENT` zapisy kończą się błędem. Sprawdzenie: `SELECT @@log_bin, @@binlog_format;`.

Limitu miejsc nie można obniżyć poniżej liczby zajętych miejsc, wgranie umowy sprawdza bieżący limit z katalogu, a zgłoszenia z archiwum nie da się przywrócić, gdy na jego szkoleniu brakuje miejsc.

Przekroczenia limitu miejsc sprzed tych poprawek pokazuje `scripts/maintenance/check_training_seat_excess.sql` (tylko odczyt, MariaDB 10.6+, bez danych uczestników). Uruchamiaj je kontem, które ma tylko uprawnienie `SELECT`: `mariadb --host=… --user=… -p --table NAZWA_BAZY < scripts/maintenance/check_training_seat_excess.sql`. Skrypt niczego nie poprawia. Druga tabela wyniku pokazuje dawne podpisane umowy, których aplikacja nie liczy jeszcze jako zajęte miejsca: sprawdź je przed zwiększeniem naboru.

Edytor formularza i strona SLA odmawiają zapisu, gdy te same dane zmieniła w międzyczasie inna osoba. Po wdrożeniu poproś administratorów o odświeżenie otwartych edytorów: strony otwarte wcześniej nie wykrywają takich konfliktów.

Testy integracyjne na bazach (tylko jednorazowe, puste serwery; konto musi móc tworzyć bazy):

| Zmienna | Wartość | Testy |
|---|---|---|
| `P0_MARIADB_ADMIN_DATABASE_URL`, `P0_POSTGRES_ADMIN_DATABASE_URL` | konto administratora serwera (`mysql+pymysql://…`, `postgresql+psycopg://…`); test sam tworzy i usuwa bazę `p0_test_*` | `test_mail_template_versions_schema.py`, `test_p0_database_integration.py` |
| `P0_MIGRATED_DATABASE_URL` | baza po `alembic upgrade head` | `test_submission_assignment_migration.py -k upgraded_database` |
| `P3_MARIADB_TEST_URL`, `P3_POSTGRES_TEST_URL` | baza po `alembic upgrade head` | `test_training_concurrency_integration.py` |

`DATABASE_URL` nie działa w testach: `tests/conftest.py` celowo go usuwa.

## Interpretacja i dalsze decyzje

- Wzrost liczby zapytań wraz z rozmiarem danych sugeruje N+1; stała liczba nie dowodzi jeszcze poprawnego planu zapytania.
- Indeks dodawaj dopiero po zebraniu planu/slow query na docelowym dialekcie i sprawdzeniu kosztu zapisu.
- Jedna próbka PDF jest smoke testem, nie baseline p95/p99.
- Alerty, retencja, RPO/RTO i tolerancja regresji pozostają decyzjami właściciela.

## Pierwsze uruchomienie na pustej bazie

```bash
docker compose up -d                          # serwis migrate tworzy schemat, role i uprawnienia
docker compose exec app flask --app app:create_app create-admin --email <adres>   # pyta o hasło
curl -s http://127.0.0.1:8000/ready           # {"database":"ok","schema":"ok","status":"ready"}
```

Formularze nie są potrzebne do startu i nie powstają automatycznie: brak `sample_form_2` jest tylko odnotowany. Slug podany jawnie w `FORM_VERSION_MIGRATION_SLUGS` musi istnieć. `alembic upgrade head` działa od zera na MariaDB, PostgreSQL i SQLite.

## Sesje panelu (SEC-042)

- „Wyloguj” kończy tylko bieżącą sesję, także jej skopiowane ciasteczko. Inne urządzenia pozostają zalogowane.
- Wszystkie sesje konta kończą: zmiana hasła, blokada lub dezaktywacja, zmiana roli, odebranie uprawnień i przycisk „Wyloguj wszędzie” na liście użytkowników.
- Wymaga rewizji 20261224_0059 (tabela `revoked_admin_sessions`); bez niej `/ready` zwraca 503. Downgrade kończy wszystkie sesje panelu.

## Kontenery bez roota (SEC-039)

`app`, `office-agreements` i `migrate` działają jako `APP_UID:APP_GID` (domyślnie 10001), bez uprawnień systemowych (`cap_drop: ALL`, `no-new-privileges`) i z obrazem tylko do odczytu. Zapisywać można w wolumenie `formularze_tmp` i w `/tmp` w pamięci (512 MB).

Przejście ze starego obrazu, w katalogu wdrożenia:

```bash
docker compose stop app office-agreements
stat -c '%u %g %a' .env                       # właściciel pliku
# w .env ustaw APP_UID i APP_GID na te wartości; jeśli to 0, najpierw: chown 10001:10001 .env
docker compose build
# jednorazowo: pliki w wolumenie należą jeszcze do roota
docker compose run --rm --no-deps --user root --cap-add CHOWN --cap-add DAC_READ_SEARCH \
  app sh -c 'chown -R "$0" /tmp/formularze' "<APP_UID>:<APP_GID>"
docker compose up -d
docker compose exec app id                    # uid różny od 0
docker inspect formularze-app --format '{{.State.Health.Status}}'
```

- Nie używaj `chmod 777`. Aplikacja nie wystartuje, gdy nie może pisać do `TEMP_DIR`.
- Gdy w `.env` nie ma `FORM_SHARE_TOKEN_ENCRYPTION_KEY`, serwis `migrate` go dopisuje, więc `APP_UID` musi móc pisać w katalogu wdrożenia. Gdy klucz już jest, wystarczy odczyt.
- `docker compose up` uruchamia `alembic upgrade head`. Zanim to zrobisz, wykonaj kopię bazy.
- Powrót: poprzedni obraz działa jako root i odczyta te same pliki.

## Sprawdzenie starszych obrazów (SEC-040)

Obrazy zbudowane przed 2026-12-24 kopiowały cały katalog projektu. Plik usunięty w późniejszej warstwie nadal jest w obrazie, dlatego sprawdzaj wszystkie warstwy:

```bash
docker image ls -a                            # wybierz obrazy aplikacji, także bez nazwy
docker save <obraz> -o obraz.tar
python scripts/maintenance/inspect_image_layers.py obraz.tar
rm obraz.tar                                  # kopia zawiera to samo co obraz
```

Skrypt tylko czyta. Sprawdza wszystkie warstwy oraz zmienne i historię budowania, i wypisuje same liczby; ścieżki pokaże `--names` (mogą zawierać nazwiska). Kod 1: znaleziono pliki do oceny, 2: obrazu nie dało się sprawdzić, więc nie uznawaj go za czysty. Skrypt ocenia nazwy plików i klucze prywatne, a nie treść dokumentów.

Gdy coś znajdzie:

1. Nie wysyłaj obrazu do rejestru ani innym osobom. Jeśli już tam jest, zablokuj dostęp i ustal, kto go pobrał.
2. Wymień sekrety, które były w obrazie (`SECRET_KEY`, hasła bazy, Nextcloud i SMTP, tokeny). `MAIL_ENCRYPTION_KEYS` rotuj, a `FORM_SHARE_TOKEN_ENCRYPTION_KEY` wymień dopiero po ustaleniu skutków dla istniejących linków.
3. Przy danych uczestników oceń naruszenie ochrony danych z inspektorem (72 godziny na zgłoszenie do UODO).
4. Zbuduj i uruchom nowy obraz, sprawdź go tym samym skryptem.
5. Dopiero wtedy usuń stary: `docker ps -a --filter ancestor=<obraz>`, potem `docker image rm <obraz>`, pamięć podręczną budowania (`docker builder prune`) oraz kopię w rejestrze i jego kopiach zapasowych. Wolumenów to nie dotyczy.

## Czyszczenie jawnych tokenów: rewizja 20261224_0058 (SEC-021)

Rewizja leży w `migrations/pending/`, więc `alembic upgrade head` kończy na `20261228_0060`. Jawna aktualizacja do tej rewizji, niezależnie od późniejszych plików:

```bash
alembic upgrade 20261228_0060
alembic heads                                 # 20261228_0060 (head)
```

Po przeniesieniu pliku do `migrations/versions/` rewizję 0058 wykona **każde** `alembic upgrade head`, także serwis `migrate` w Compose, `manage.py db-upgrade` i `AUTO_DB_MIGRATE=true`. Przenieś plik dopiero po kopii bazy i decyzji właściciela. Graf: 0057 → 0059 → 0060 → 0058 (numer 0058 powstał wcześniej, ale rewizja wychodzi z 0060).

```bash
python manage.py participant-tokens-check     # musi zwrócić WYNIK: OK
# zatrzymaj aplikację, wykonaj kopię bazy i odtwórz ją próbnie w osobnej bazie
mv migrations/pending/20261224_0058_*.py migrations/versions/
alembic upgrade 20261224_0058
python manage.py participant-tokens-check --after
```

W Dockerze migracje są w obrazie, więc samo przeniesienie pliku nic nie zmienia, dopóki nie zbudujesz obrazu:

```bash
docker compose run --rm --no-deps migrate python manage.py participant-tokens-check
docker compose stop app office-agreements     # potem kopia bazy
mv migrations/pending/20261224_0058_*.py migrations/versions/
docker compose build
docker compose run --rm migrate alembic upgrade 20261224_0058
docker compose run --rm --no-deps migrate python manage.py participant-tokens-check --after
docker compose up -d
```

Razem z przeniesieniem pliku trzeba zmienić w `tests/test_security_stage8.py` ścieżkę `CLEAR` i oczekiwany head.

Skutki: działające linki działają dalej do swojej daty ważności, wygasłe i unieważnione pozostają odrzucone. Tokenów nie da się odczytać z bazy, więc uczestnikowi, który zgubił link, wysyła się nowy. Kopia sprzed migracji zawiera jawne tokeny: zaszyfruj ją i usuń po upływie ustalonego czasu.

Wycofanie:
- Kod bez pliku 0058 zatrzyma się na `Can't locate revision identified by '20261224_0058'`. Przed powrotem do takiego obrazu wykonaj nowym obrazem `alembic downgrade 20261228_0060` (zmienia tylko numer rewizji).
- Nie schodź poniżej 0056, gdy tokeny są już wyczyszczone: znikną skróty i żaden link nie zadziała.
- Powrót do jawnych tokenów: tylko odtworzenie kopii, z utratą zgłoszeń przyjętych po niej.

Kontrola wypisuje tylko liczby. „Wspólne dla kilku zgłoszeń” oznacza, że po migracji link zadziała tylko dla jednego z nich; pozostałym wyślij nowy. Downgrade nie przywraca tokenów, jedyną drogą powrotu jest kopia bazy.

## Dane bez bazy: podział dane.csv (SEC-022)

Dotyczy tylko instalacji bez bazy, czyli z pustym `DATABASE_URL` (sprawdź w środowisku kontenera: `docker compose exec app python -c "from config import Config; print(bool(Config.DATABASE_URL))"`, `False` = bez bazy). Z bazą aplikacja nie czyta ani nie zapisuje `dane.csv` i konwersja nie jest potrzebna. Stare pliki `dane.csv` sprzed przejścia na bazę mogą nadal zawierać formuły i jawne tokeny: nie otwieraj ich wprost w arkuszu, tylko importuj kolumny jako tekst, a zbędne usuń zgodnie z retencją.

Konwersji wymaga każdy formularz, dla którego podgląd pokazuje „do rozdzielenia”. Oryginalne wartości (także `=1+2` czy `+48…`) trafiają bez zmian do `dane.source.json`; apostrof przed formułą ma tylko eksport `dane.csv`, z którego usunięte są też kolumny tokenów.

```bash
python manage.py csv-store-split              # podgląd, niczego nie zmienia
python manage.py csv-store-split --slug <formularz> --confirm
```

Zatrzymaj aplikację przed `--confirm`. Polecenie zapisuje kopię w `formularze-kopie-csv/<formularz>/`, poza katalogami formularzy, tworzy `dane.source.json`, porównuje dane i dopiero wtedy zamienia `dane.csv` w bezpieczny eksport. Po przerwaniu uruchom je ponownie. Plik w kodowaniu innym niż UTF-8 zostanie odrzucony. Kopia zawiera dane osobowe: nie udostępniaj tego katalogu (gdy jest udostępniony, polecenie odmówi pracy) i usuń kopię, gdy nie będzie potrzebna.

Odtworzenie danych sprzed podziału (aplikacja zatrzymana):

1. Zachowaj osobno `dane.source.json`, bo zawiera zgłoszenia przyjęte po podziale.
2. Skopiuj `formularze-kopie-csv/<formularz>/dane.backup-<czas>.csv` na `dane.csv` w katalogu formularza.
3. Usuń `dane.source.json` z katalogu formularza. Bez tego kroku aplikacja dalej czyta ten plik i pomija przywrócony `dane.csv`.
4. Uruchom podgląd: formularz ma mieć status „do rozdzielenia”. Zgłoszenia przyjęte po podziale trzeba dopisać ręcznie.

Zapisy są kolejkowane między workerami i serwerami: katalog `.dane.lock` obok danych w Nextcloud jest blokadą, bo jego utworzenie udaje się tylko jednemu. Równoległy zapis czeka do 30 s, a potem kończy się błędem zamiast nadpisać cudze dane. Blokada po awarii procesu jest przejmowana po 90 s. Blokady WebDAV `LOCK` nie użyto, bo w próbie na Nextcloud 35 dostało ją kilka procesów naraz. Nie sprawdzono Nextcloud z object storage jako głównym magazynem ani w klastrze; tam używaj bazy danych.

Unieważnienie linków uczestnika: `python manage.py participant-links-revoke <submission_id>`.

## Kolejność wdrożenia wersji po audycie

1. **Konfiguracja w `.env`:** `SECRET_KEY`, `TRUSTED_HOSTS` (publiczne nazwy oraz `127.0.0.1`; bez tego aplikacja nie wystartuje), `MAIL_ENCRYPTION_KEYS` (niezależny od `SECRET_KEY`, kopia w menedżerze haseł), `METRICS_TOKEN`, `SMTP_ALLOWED_HOSTS` przy wewnętrznym serwerze poczty z panelu, `SMTP_CA_FILE` przy prywatnym CA (plik zamontowany w `app` i `office-agreements`), `APP_UID`/`APP_GID`, `APP_BIND_ADDRESS=127.0.0.1` za proxy na tym samym serwerze i wtedy `TRUSTED_PROXY_HOPS`. Opis: `.env.example`.
2. **Próba:** odtwórz bieżącą kopię bazy w osobnej bazie i wykonaj na niej `alembic upgrade 20261228_0060`.
3. **Zatrzymaj** `app` i `office-agreements`. Zapisz etykietę obecnego obrazu (`docker image tag <obraz> <nazwa>:przed-audytem`).
4. **Kopia** bazy, plików Nextcloud z tego samego momentu i `.env`; sprawdź sumy i odtworzenie.
5. **Obraz i uprawnienia:** `docker compose build`, potem jednorazowy `chown` wolumenu (sekcja „Kontenery bez roota”).
6. **Migracja i start:** `docker compose up -d` (serwis `migrate` wykona `alembic upgrade head`, czyli 0060).
7. **Kontrola:** `/live` i `/ready` = 200, `docker compose exec app python manage.py db-check`, `id` różny od 0, `healthy`; logowanie, otwarcie formularza i linku uczestnika, test poczty, PDF, `/metrics` tylko z tokenem.
8. **Po starcie:** `mail-passwords-reencrypt --dry-run`, potem bez tej opcji. Stare obrazy sprawdź według SEC-040. Osobno, po decyzji: 0058.

### Wycofanie

Stary obraz nie zna rewizji 0056–0060, więc jego serwis `migrate` zatrzyma się na `Can't locate revision`. Są dwie drogi:

- **Odtworzenie kopii z kroku 4 i stary obraz.** Najpewniejsze zaraz po wdrożeniu; przepadają zgłoszenia przyjęte po kopii.
- **Downgrade nowym obrazem:** `docker compose run --rm migrate alembic downgrade 20261222_0055`, potem stary obraz. Zgłoszenia zostają, ale:
  - linki wydane przez nową wersję przestają działać (starsze działają, o ile nie wykonano 0058) i w starej wersji nie mają terminu ważności; ponowny upgrade daje jawnym tokenom w bazie nową pełną ważność, także tym już wygasłym. Linki unieważnione w aplikacji nie wracają, bo unieważnienie czyści jawny token;
  - „Regulamin poufny” znów jest publiczny;
  - wszystkie sesje panelu się kończą;
  - stara wersja nie odczyta haseł SMTP zapisanych z `MAIL_ENCRYPTION_KEYS`; trzeba wpisać je ponownie.
