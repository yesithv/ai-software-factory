"""The whole user interface must be in English (en-US), including flash messages, errors and script texts.

Every page and state is rendered with English fixture data, so any Spanish text found here comes from the
Factory itself (templates, messages or scripts), never from issue content.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

from app.config import PROJECT_ROOT
from app.domain.errors import GitHubError, LLMError
from app.ports.llm import LLMHealth
from tests.conftest import analyze, set_csrf

SPANISH_CHARACTERS = re.compile(r"[áéíóúñüÁÉÍÓÚÑÜ¿¡]")
SPANISH_WORDS = re.compile(
    r"\b(el|la|los|las|del|para|por|con|una|que|sin|está|más|también|aquí|guardar|cancelar|analizar|análisis|"
    r"proyectos?|ejecuci[oó]n(es)?|configuraci[oó]n|historial|buscar|volver|actualizar|editar|nuevo|nueva|estado|"
    r"pendiente|requisitos|preguntas|criterios|sugerencias?|repositorio|error al|por favor|cargando)\b",
    re.IGNORECASE,
)
VISIBLE_ATTRIBUTES = {"title", "aria-label", "placeholder", "alt", "value", "data-confirm"}


class VisibleText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self._skip += 1
        hidden_value = tag == "input" and dict(attrs).get("type") == "hidden"
        self.parts.extend(value for name, value in attrs
                          if value and name in VISIBLE_ATTRIBUTES and not (hidden_value and name == "value"))

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip())


def visible_text(html: str) -> str:
    parser = VisibleText()
    parser.feed(html)
    return "\n".join(parser.parts)


def spanish_fragments(text: str) -> list[str]:
    return [line for line in text.splitlines() if SPANISH_CHARACTERS.search(line) or SPANISH_WORDS.search(line)]


def assert_english(client, path: str, expected_status: int = 200, *, method: str = "get", data: dict | None = None):
    response = getattr(client, method)(path, data=data, follow_redirects=method == "post")
    assert response.status_code == expected_status, path
    html = response.get_data(as_text=True)
    assert '<html lang="en-US">' in html, path
    assert spanish_fragments(visible_text(html)) == [], path
    return html


def test_every_page_and_state_is_in_english(client, app, fake_github, fake_llm):
    for path in ("/", "/projects/", "/projects/new", "/projects/demo/edit", "/issues/", "/issues/?q=zzz-no-match",
                 "/issues/?label=bug", "/issues/84", "/executions/", "/settings/"):
        assert_english(client, path)

    analyze(client, 84)
    run_ok = app.extensions["factory"].runs.latest_for_issue("demo", 84)
    assert run_ok.proposal_id is not None
    for path in ("/", "/issues/84", f"/issues/84/proposals/{run_ok.proposal_id}", "/executions/",
                 f"/executions/{run_ok.id}"):
        assert_english(client, path)

    fake_llm.responses = [LLMError("Could not connect to Ollama at http://127.0.0.1:11434.", code="LLM_UNAVAILABLE")]
    analyze(client, 86)
    run_failed = app.extensions["factory"].runs.latest_for_issue("demo", 86)
    assert run_failed.error_code == "LLM_UNAVAILABLE"
    assert_english(client, f"/executions/{run_failed.id}")
    assert_english(client, "/executions/?state=failed")

    token = set_csrf(client)
    assert_english(client, "/settings/test-github", method="post", data={"csrf_token": token})
    fake_llm.health = LLMHealth(ok=False, provider="fake-llm", base_url="http://127.0.0.1:11434", model="fake-model:1b",
                                error_code="LLM_UNAVAILABLE", message="Could not connect to Ollama.")
    assert_english(client, "/settings/test-ollama", method="post", data={"csrf_token": token})
    assert_english(client, "/")
    assert_english(client, "/issues/87/analyze", method="post", data={"csrf_token": token})

    fake_github.error = GitHubError("GitHub rate limit exceeded.", code="GITHUB_RATE_LIMITED", detail="HTTP 403")
    assert_english(client, "/issues/")
    assert_english(client, "/")
    fake_github.error = None

    assert_english(client, "/does-not-exist", 404)
    assert_english(client, "/issues/12345", 404)
    assert_english(client, "/executions/999999", 404)
    assert_english(client, "/projects/activate", 400, method="post", data={"slug": "demo"})


def test_page_scripts_only_contain_english_texts():
    source = (PROJECT_ROOT / "app" / "static" / "js" / "app.js").read_text(encoding="utf-8")
    literals = re.findall(r"\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`", source)
    assert literals, "No string literals found in app.js"
    assert spanish_fragments("\n".join(literals)) == []


def test_detector_finds_spanish_text():
    html = '<p>Analizar issue</p><button title="Guardar cambios">Save</button><script>"más"</script>'
    assert spanish_fragments(visible_text(html)) == ["Analizar issue", "Guardar cambios"]
    assert spanish_fragments("Configuración del proyecto") == ["Configuración del proyecto"]
