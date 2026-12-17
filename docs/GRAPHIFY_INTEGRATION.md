# Integracja Graphify z projektem

Graphify buduje lokalny graf kodu (symbole, wywołania, importy), z którego
Claude Code korzysta przed przeszukiwaniem plików. W tym projekcie działa
wyłącznie lokalnie, w trybie *code-only*: bez modeli LLM, kluczy API
i Graphify Cloud.

## Wymagania

- Windows 10/11 z Git for Windows (hooki uruchamia jego powłoka `sh`),
- Python 3.12 w `PATH`,
- [uv](https://docs.astral.sh/uv/) do instalacji Graphify,
- Graphify 0.9.130 (wersja, na której sprawdzono integrację),
- Claude Code (opcjonalnie).

## Instalacja na nowym komputerze

Polecenia PowerShell, w katalogu głównym repozytorium:

```powershell
# 1. Graphify (pakiet nazywa się "graphifyy", polecenie "graphify")
uv tool install graphifyy==0.9.130
graphify --version

# 2. Lokalny graf, tylko kod
$env:GRAPHIFY_BACKEND = "none"
graphify extract . --code-only
graphify cluster-only . --no-label

# 3. Zabezpieczone hooki Git
python scripts/maintenance/install_graphify_hooks.py

# 4. Kontrola
python scripts/maintenance/install_graphify_hooks.py --check
graphify query "How does create_app register blueprints?"
```

Graf powstaje przed hookami, bo hooki aktualizują tylko istniejący graf
*code-only*. Jeśli `graphify` nie jest rozpoznawane, uruchom
`uv tool update-shell` i otwórz nowy terminal.

## Aktualizacja grafu

| Sposób | Kiedy |
|---|---|
| Automatycznie, w tle | po commicie, zmianie gałęzi, merge i rebase |
| `graphify update .` | po zmianach, których jeszcze nie ma w commicie |
| `graphify update . --force` | po dodaniu plików, większych zmianach i przed analizą zależności |
| `graphify extract . --code-only --force` | gdy graf jest uszkodzony lub reguły wykluczeń się zmieniły |

Przyrostowe `graphify update .` w wersji 0.9.130 ma dwa ograniczenia:

- gubi część krawędzi `INFERRED`; dla commita z 11 plikami były to 362 z około
  25 400 krawędzi, bez strat w krawędziach `EXTRACTED`,
- nowy plik spoza commita może zostać uznany za już przetworzony.

Pełny przebieg nie ma tych wad, dlatego wymusza go hook `post-commit`. Ręcznie
użyj `graphify update . --force`. Najbliższy commit i tak naprawia graf.

Koszt zmierzony na Windows 11: `git commit` trwa około 0,6 s zamiast 0,1 s,
a przebudowa w tle 17-20 s. Nie blokuje ona Gita, a serię commitów Graphify łączy
we wspólne przebiegi.

Przed nadpisaniem grafu Graphify może zapisać jego kopię w
`graphify-out/RRRR-MM-DD/`; stare kopie można usuwać.

## Hooki Git

Standardowe `graphify hook install` przebudowuje graf lokalnie, bez LLM, ale
zakres *code-only* zależy od pliku `graphify-out/.graphify_build.json`. Bez niego
przebudowa objęłaby także dokumentację. Dlatego hooki instaluje skrypt
`scripts/maintenance/install_graphify_hooks.py`, który:

- wywołuje `graphify hook install` (`post-commit`, `post-checkout`,
  `post-merge`, `post-rewrite`),
- przed każdym blokiem Graphify dodaje strażnika, który ustawia
  `GRAPHIFY_BACKEND=none`, pomija aktualizację bez poprawnego znacznika
  *code-only*, a w `post-commit` żąda pełnego przebiegu plikiem `.pending_full`,
- zachowuje istniejące hooki powłoki i zapisuje ich kopię `*.pre-graphify.bak`,
- przerywa pracę, gdy istniejący hook nie jest skryptem powłoki albo ustawiono
  `core.hooksPath`,
- przywraca poprzedni stan hooków, gdy któryś krok się nie powiedzie,
- nie zostawia sterownika scalania `graph.json`, bo graf nie jest wersjonowany.

Hooki są lokalne dla każdego klonu, więc skrypt uruchamia się raz na każdym
komputerze oraz po aktualizacji Graphify. Pozostałe polecenia:

```powershell
python scripts/maintenance/install_graphify_hooks.py --check
python scripts/maintenance/install_graphify_hooks.py --uninstall
```

Jednorazowe pominięcie aktualizacji: `$env:GRAPHIFY_SKIP_HOOK = "1"` przed
poleceniem Git. Log: `%USERPROFILE%\.cache\graphify-rebuild.log`.

Przy ustawionym `core.hooksPath` (np. Husky) trzeba ręcznie dodać do hooków tego
narzędzia blok strażnika z funkcji `build_guard` w skrypcie, a po nim blok Graphify.

### Po aktualizacji Graphify

`.pending_full` to wewnętrzny mechanizm Graphify, więc nowa wersja może go
zmienić. Skrypt ostrzega przy wersji innej niż sprawdzona. Wtedy:

1. uruchom ponownie skrypt i `python -m pytest -q tests/test_install_graphify_hooks.py`,
2. po commicie porównaj liczbę krawędzi w logu z wynikiem `graphify update . --force`,
3. jeśli są zgodne, zaktualizuj `TESTED_VERSION` w skrypcie i wersję w tym dokumencie.

## Claude Code

- `.claude/settings.json` uruchamia `graphify hook-guard` dla narzędzi
  `Bash|Grep` i `Read|Glob` oraz po kompaktowaniu kontekstu. Hook tylko
  podpowiada, niczego nie blokuje. `disableClaudeAiConnectors` pozostaje `true`.
- `CLAUDE.md` zawiera reguły Graphify i nadrzędną sekcję *Graphify local policy*.
  Po ponownym `graphify claude install` sprawdź, czy ta sekcja nadal istnieje
  i czy nie wróciła informacja o commitowaniu `graph.json`.
- **PowerShell:** matcher celowo go nie obejmuje. `hook-guard` 0.9.130 nie
  rozpoznaje `Select-String`, `Get-Content` ani `findstr`, a reaguje jedynie na
  `rg` i `git grep`. Użycie grafu zapewnia wtedy reguła w `CLAUDE.md`.
- **Limit podpowiedzi:** 5 na sesję (`GRAPHIFY_HOOK_NUDGE_CAP`), a po zapytaniu do
  grafu podpowiedzi milkną na 30 minut. Limit zostaje domyślny: reguły są stale
  w `CLAUDE.md`, licznik zeruje się po kompaktowaniu, a kolejne podpowiedzi tylko
  zużywałyby kontekst.

## Bezpieczeństwo danych

- `.graphifyignore` wyklucza dokumenty, arkusze, podpisane pliki, certyfikaty,
  klucze, kopie zapasowe, bazy, logi, `.env` oraz katalogi danych (`uploads/`,
  `storage/`, `output/`, `data/`, `tmp/`). Graphify stosuje też `.gitignore`.
- Wygrywa ostatnia pasująca reguła, więc sekcja ochrony danych musi pozostać na
  końcu pliku. Nie dodawaj po niej reguł z `!`.
- Nie używaj `--no-gitignore`, `--backend`, `--google-workspace`, `--postgres`,
  `graphify label`, `graphify add` ani pełnego `/graphify` na tym repozytorium.
- Wykluczenia działają na nazwy i ścieżki, nie na treść. Dane osobowe wpisane
  w kod lub testy trafią do grafu.

### Techniczne wymuszenie trybu lokalnego

| Ścieżka | Zabezpieczenie |
|---|---|
| Hooki Git | strażnik: `GRAPHIFY_BACKEND=none` i wymagany znacznik *code-only* |
| Polecenia w Claude Code | `.claude/settings.json`: zmienna `GRAPHIFY_BACKEND=none` oraz reguły `permissions.deny` dla Bash i PowerShell (m.in. `label`, `add`, `clone`, `prs`, `--backend`, `--no-gitignore`) |
| Zwykły terminal | brak wymuszenia w repozytorium; ustaw zmienną raz na komputerze: `setx GRAPHIFY_BACKEND none` |

Zmienna jest istotna także bez kluczy API: `graphify label` i `cluster-only` bez
niej używają polecenia `claude -p`, jeśli jest zainstalowane.

Graphify nie ma ustawienia projektowego, które trwale wyłącza LLM. Jawne
`--backend` ma pierwszeństwo przed zmienną, a reguły `deny` dopasowują tekst
polecenia, więc celowe obejście (np. własny skrypt) pozostaje możliwe. Pełny
`/graphify` może też czytać dokumenty samą sesją Claude; ogranicza to
`CLAUDE.md`, nie blokada techniczna.

## Git

| Element | Wersjonowany | Powód |
|---|---|---|
| `.graphifyignore`, `CLAUDE.md`, `.claude/` | tak | wspólne reguły zespołu |
| skrypt hooków i ta dokumentacja | tak | powtarzalna instalacja |
| `graphify-out/` (w tym `cache/`) | nie | około 38 MB plików generowanych, przepisywanych przy każdej przebudowie, ze ścieżkami lokalnymi |

Graf odtwarza się z kodu w kilkadziesiąt sekund, więc każdy klon buduje własny.
Jeśli zespół zechce go udostępniać, lepszy będzie artefakt CI niż commit.

## Rozwiązywanie problemów

| Objaw | Rozwiązanie |
|---|---|
| `no local code-only graph - update skipped` | `graphify extract . --code-only` |
| Hook działa, graf się nie zmienia | sprawdź `%USERPROFILE%\.cache\graphify-rebuild.log`, potem `graphify update .` |
| `NOT installed or NOT guarded` | uruchom ponownie skrypt instalacyjny |
| `installed (out of date…)` w `graphify hook status` | jak wyżej, po aktualizacji Graphify |
| `merge driver: not registered` | stan oczekiwany |
| Własny hook blokuje Graphify | usuń z niego końcowe `exit` lub `exec`; blok Graphify jest dopisywany na końcu |
| Brak podpowiedzi w Claude Code | wyczerpany limit 5 albo niedawne zapytanie do grafu; to nie awaria |
| Plik nieoczekiwanie w grafie | dodaj regułę na końcu `.graphifyignore` i wykonaj `extract . --code-only --force` |
