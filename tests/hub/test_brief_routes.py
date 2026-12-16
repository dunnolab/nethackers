"""The HTTP surface of the brief: which representation a client gets, and the
header that stops a cache handing it to the wrong one."""

import warnings

import pytest
from fastapi.testclient import TestClient

from nethackers.hub.api import create_app
from nethackers.hub.auth import LocalStubAuth
from nethackers.hub.store import Store

CLAUDE_CODE = "text/markdown, text/html, */*"
BROWSER = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
           "image/avif,image/webp,*/*;q=0.8")


@pytest.fixture()
def client(tmp_path):
    store = Store(str(tmp_path / "hub.db"))
    store.init_schema()
    return TestClient(create_app(store, LocalStubAuth({})))


def test_a_markdown_client_gets_markdown(client):
    r = client.get("/", headers={"Accept": CLAUDE_CODE})
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/markdown; charset=utf-8"
    assert r.text.startswith("# NetHackers")


def test_a_browser_still_gets_the_page(client):
    r = client.get("/", headers={"Accept": BROWSER})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "<title>NetHackers</title>" in r.text


def test_curl_still_gets_the_page(client):
    r = client.get("/", headers={"Accept": "*/*"})
    assert r.headers["content-type"].startswith("text/html")


def test_the_html_version_is_still_stamped(client):
    """The masthead reads {{version}} from the installed package at serve time
    -- the markdown branch must not have bypassed that substitution."""
    r = client.get("/", headers={"Accept": BROWSER})
    assert "{{version}}" not in r.text


@pytest.mark.parametrize("accept", [CLAUDE_CODE, BROWSER, "*/*"])
def test_vary_accept_on_both_branches(client, accept):
    """I2. Without this a cache keyed on the URL alone hands one visitor's
    markdown to the next visitor's browser."""
    r = client.get("/", headers={"Accept": accept})
    assert "accept" in r.headers["vary"].lower()


def test_html_revalidation_is_specific_to_the_negotiated_page(client):
    page = client.get("/")
    tag = page.headers["etag"]
    assert tag.startswith('W/"') and page.headers["cache-control"] == "no-cache"
    for value in (tag, '*', '"old", ' + tag.removeprefix("W/")):
        for method in (client.get, client.head):
            cached = method("/", headers={"If-None-Match": value})
            assert cached.status_code == 304 and not cached.content
            for key in ("etag", "vary", "cache-control"):
                assert cached.headers[key] == page.headers[key]
    changed = client.get("/", headers={"If-None-Match": '"old"'})
    assert changed.status_code == 200 and changed.content == page.content
    brief = client.get("/", headers={"If-None-Match": tag, "Accept": CLAUDE_CODE})
    assert brief.status_code == 200 and "etag" not in brief.headers
    assert brief.headers["content-type"].startswith("text/markdown")


def test_head_is_not_405(client):
    """Some fetchers probe before they get; today this is a 405."""
    r = client.head("/", headers={"Accept": CLAUDE_CODE})
    assert r.status_code == 200


@pytest.mark.parametrize("path", ["/index.md", "/llms.txt"])
def test_head_on_the_fixed_urls_is_not_405(client, path):
    """FIX4: `/index.md` is exactly where the page's `<link
    rel="alternate">` sends every fetcher that does not negotiate, and some
    fetchers probe before they get, same as `/` (D10)."""
    r = client.head(path)
    assert r.status_code == 200


@pytest.mark.parametrize("path", ["/index.md", "/llms.txt"])
def test_the_fixed_urls_serve_text_plain(client, path):
    """D4: ChatGPT's reader rejects a text/markdown body as non-renderable and
    Firefox downloads it instead of displaying it. A client that followed a
    link has told us nothing about what it can read."""
    r = client.get(path)
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/plain; charset=utf-8"
    assert r.text.startswith("# NetHackers")


def test_the_two_fixed_urls_are_the_same_document(client):
    assert client.get("/index.md").text == client.get("/llms.txt").text


def test_no_406_is_ever_returned(client):
    r = client.get("/", headers={"Accept": "application/vnd.made-up"})
    assert r.status_code == 200


def test_the_page_advertises_its_markdown_alternate(client):
    """The only lever that reaches the OpenAI fetch path: ChatGPT-User and
    Codex send a browser-style Accept and never ask for markdown, but that
    fetcher is reported to read this hint and request the .md sibling. Every
    site in the 2026-09-16 survey ships it."""
    page = client.get("/", headers={"Accept": BROWSER}).text
    assert '<link rel="alternate" type="text/markdown" href="/index.md">' in page


def test_the_document_routes_are_not_in_the_api_schema(client):
    """FIX3: `/`, `/index.md` and `/llms.txt` are documents, not API
    endpoints. Before this fix, dropping `response_class=HTMLResponse`
    documented all three as `content: {"application/json": ...}}` -- the
    brief itself points agents at `/openapi.json` as "the full contract",
    so the feature was advertising the artifact it had degraded."""
    schema = client.get("/openapi.json").json()
    for path in ("/", "/index.md", "/llms.txt"):
        assert path not in schema["paths"]


def test_generating_the_schema_raises_no_duplicate_operation_id_warning(client):
    """`/` pairs GET and HEAD on one route (D10). Documented with one
    `unique_id` for both methods, FastAPI raised `UserWarning: Duplicate
    Operation ID index__head for function index` on every `/docs` load.
    `include_in_schema=False` (FIX3) is what actually silences it -- the
    routes never reach the code path that assigns per-method operation
    ids."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        client.app.openapi()
    dupes = [w for w in caught if "Duplicate Operation ID" in str(w.message)]
    assert not dupes
