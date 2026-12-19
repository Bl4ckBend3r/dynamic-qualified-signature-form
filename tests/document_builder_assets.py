"""Dostęp testów do modułów edytora dokumentów (static/js/document_builder)."""
from pathlib import Path
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MODULES = PROJECT_ROOT / "static" / "js" / "document_builder"


def document_builder_scripts() -> str:
    """Kod edytora: plik strony formularza i wszystkie moduły kreatora."""
    files = [PROJECT_ROOT / "static" / "js" / "agreement_builder.js", *sorted(MODULES.glob("*.js"))]
    return "\n".join(path.read_text(encoding="utf-8") for path in files)


def fulfill_builder_module(route) -> bool:
    """Podaje prawdziwe moduły edytora stronom testowym działającym pod sztucznym adresem."""
    path = urlsplit(route.request.url).path
    if not path.startswith("/static/js/document_builder/"):
        return False
    route.fulfill(status=200, content_type="text/javascript; charset=utf-8", body=(MODULES / Path(path).name).read_text(encoding="utf-8"))
    return True
