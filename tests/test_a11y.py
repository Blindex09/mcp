"""Testes das ferramentas de acessibilidade embutidas (a11y/)."""
import json

import pytest

from accessibility_mcp import server as mcp_server
from accessibility_mcp.a11y import audit
from accessibility_mcp.a11y.content_index import ContentIndex

BAD_HTML = "<html><head><title>t</title></head><body><img src='x.png'><button></button></body></html>"
GOOD_HTML = (
    "<!doctype html><html lang='en'><head><title>ok</title></head>"
    "<body><main><h1>Oi</h1><button>Enviar</button><a href='#a'>Link</a></main></body></html>"
)


@pytest.fixture(scope="module")
def index() -> ContentIndex:
    return ContentIndex()


def test_index_loads_content(index):
    assert "audit-checklist" in index.references
    assert "modal-native-dialog" in index.examples


def test_catalog_describes_every_item_for_the_model(index):
    cat = index.catalog()
    assert len(cat) == len(index.references) + len(index.examples) + len(index.templates)
    ref = next(c for c in cat if c["name"] == "audit-checklist")
    assert ref["kind"] == "reference" and ref["quando_usar"] and ref["secoes"]


def test_no_keyword_ranking_left():
    import accessibility_mcp.a11y.content_index as ci

    assert not hasattr(ci.ContentIndex, "search")


def test_read_is_name_only_no_path_traversal(index):
    assert index.read("reference", "../../mcp_server") is None
    assert index.read("reference", "..\\..\\pyproject") is None
    assert index.read("example", "/etc/passwd") is None
    assert index.read("reference", "audit-checklist.md")


def test_contrast_known_values():
    r = audit.contrast_report("#000", "#fff")
    assert r["ratio"] == 21.0 and r["AAA_text"]
    low = audit.contrast_report("#777777", "#ffffff")
    assert not low["AA_text"] and low["AA_ui_components"]
    assert audit.contrast_report("#777777", "#ffffff", size_px=24)["AA_text"]


def test_contrast_rejects_bad_color():
    with pytest.raises(ValueError):
        audit.contrast_report("red", "#fff")


@pytest.mark.parametrize(
    "url", ["file:///c:/secret.txt", "javascript:alert(1)", "chrome://settings", "ftp://x/y", "http://", "x"]
)
def test_validate_url_blocks_non_http(url):
    with pytest.raises(ValueError):
        audit.validate_url(url)


async def test_audit_requires_exactly_one_source():
    with pytest.raises(ValueError):
        await audit.run_axe(None, None)
    with pytest.raises(ValueError):
        await audit.run_axe("http://a.b", "<p>x</p>")


async def test_audit_rejects_bad_level():
    with pytest.raises(ValueError):
        await audit.run_axe(None, GOOD_HTML, "ZZ")


async def test_list_content_can_return_only_one_kind_to_spare_the_context():
    """Regressao real (achada usando o MCP para montar o site de pesquisas): o catalogo inteiro vinha sempre (~25 KB) mesmo quando so
    interessavam os exemplos de componente. O filtro e' por tipo (fato do catalogo), nunca por palavra-chave."""
    tool = mcp_server.mcp._tool_manager.get_tool("a11y_list_content")
    todos = json.loads(await tool.fn())
    exemplos = json.loads(await tool.fn(kind="example"))
    assert exemplos and {i["kind"] for i in exemplos} == {"example"} and len(exemplos) < len(todos)
    assert {i["kind"] for i in todos} >= {"reference", "example", "template", "script"}
    assert len(json.dumps(exemplos)) < len(json.dumps(todos)) / 2
    ruim = json.loads(await tool.fn(kind="receita"))
    assert "kind invalido" in ruim["error"] and "reference" in ruim["available"]


DARK_ONLY_BAD = ("<!doctype html><html lang='pt'><head><title>t</title><style>body{background:#fff;color:#111}"
                 "@media (prefers-color-scheme: dark){body{background:#222;color:#333}}</style></head><body><main><h1>Oi</h1><p>Texto comum</p></main></body></html>")


async def test_audit_rejects_unknown_color_scheme():
    with pytest.raises(ValueError):
        await audit.run_axe(None, GOOD_HTML, "AA", "chromium", "sepia")
    assert audit.check_color_scheme("") is None and audit.check_color_scheme(" Dark ") == "dark"


@pytest.mark.slow
async def test_audit_can_look_at_the_dark_theme_where_the_contrast_breaks():
    """Regressao real (achada testando o site de pesquisas): a auditoria so olhava o tema padrao, entao um contraste ruim so no escuro passava
    em branco e o escuro tinha que ser conferido na mao, cor por cor."""
    claro = await audit.run_axe(html=DARK_ONLY_BAD)
    assert claro["violations"] == []
    escuro = await audit.run_axe(html=DARK_ONLY_BAD, color_scheme="dark")
    assert "color-contrast" in {v["id"] for v in escuro["violations"]}
    explicit_light = await audit.run_axe(html=DARK_ONLY_BAD, color_scheme="light")
    assert explicit_light["violations"] == []


def test_summarize_axe_preserves_all_locations_and_explicit_truncation():
    nodes = [{"target": [f"#item-{i}"], "html": "x" * 300} for i in range(26)]
    raw = {"violations": [{"id": "contrast", "nodes": nodes}], "incomplete": [{"id": "review", "nodes": nodes}]}
    result = audit.summarize_axe(raw)
    for group in ("violations", "needs_manual_review"):
        assert len(result[group][0]["examples"]) == 26
        assert result[group][0]["examples"][-1]["target"] == ["#item-25"]
        assert len(result[group][0]["examples"][-1]["html"]) == 300
        assert result[group][0]["omitted_occurrences"] == 0
    limited = audit.summarize_axe(raw, max_nodes=5)
    assert limited["violations"][0]["omitted_occurrences"] == 21


def test_bold_large_text_threshold_uses_exact_fourteen_point_conversion():
    below = audit.contrast_report('#888888', '#ffffff', size_px=18.66, bold=True)
    exact = audit.contrast_report('#888888', '#ffffff', size_px=14 * 96 / 72, bold=True)
    assert below['large_text'] is False and below['AA_text'] is False
    assert exact['large_text'] is True and exact['AA_text'] is True


def test_summarize_axe_orders_by_impact():
    raw = {
        "violations": [
            {"id": "a", "impact": "minor", "nodes": [{}], "tags": ["wcag2a"]},
            {"id": "b", "impact": "critical", "nodes": [{}, {}], "tags": ["wcag2a", "cat.x"]},
        ],
        "passes": [1, 2, 3],
    }
    out = audit.summarize_axe(raw)
    assert [v["id"] for v in out["violations"]] == ["b", "a"]
    assert out["violations"][0]["occurrences"] == 2
    assert out["violations"][0]["wcag_tags"] == ["wcag2a"]
    assert out["passes"] == 3


async def test_tools_registered_on_server():
    names = {t.name for t in await mcp_server.mcp.list_tools()}
    assert {
        "a11y_list_content", "a11y_get_reference", "a11y_get_example", "a11y_get_template",
        "a11y_contrast", "a11y_audit", "a11y_aria_snapshot", "a11y_tab_order",
    } <= names


async def test_tool_get_reference_unknown_lists_available():
    out = await mcp_server.mcp.call_tool("a11y_get_reference", {"name": "../nope"})
    assert "nao encontrada" in json.dumps(out, default=str)


async def test_tool_audit_url_scheme_blocked():
    out = await mcp_server.mcp.call_tool("a11y_audit", {"url": "file:///c:/windows/win.ini"})
    assert "http" in json.dumps(out, default=str)


@pytest.mark.slow
async def test_audit_real_browser_finds_violations_and_passes_clean_page():
    bad = await audit.run_axe(html=BAD_HTML)
    ids = {v["id"] for v in bad["violations"]}
    assert {"image-alt", "button-name"} <= ids
    good = await audit.run_axe(html=GOOD_HTML)
    assert good["violations"] == []


@pytest.mark.slow
async def test_tab_order_and_aria_snapshot_real_browser():
    order = await audit.tab_order(html=GOOD_HTML)
    assert [s["element"]["tag"] for s in order] == ["button", "a"]
    tree = await audit.aria_snapshot(html=GOOD_HTML)
    assert "button" in tree and "Enviar" in tree


async def test_the_server_never_asks_a_model_to_choose_guides():
    """O servidor nao chama modelo: a escolha de guias e' do modelo do cliente, que le o catalogo de a11y_list_content."""
    nomes = {t.name for t in await mcp_server.mcp.list_tools()}
    assert "a11y_find" not in nomes
    out = json.dumps(await mcp_server.mcp.call_tool("a11y_list_content", {"kind": "reference"}), default=str)
    assert "audit-checklist" in out and "quando_usar" in out


def test_every_original_file_is_served(index):
    """Nada do web-accessibility fica inalcancavel: guias, exemplos, template React e scripts."""
    root = index.root
    on_disk = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and p.name not in (".gitignore", "catalog.json")}
    served = {f"references/{n}.md" for n in index.references} | set(index.templates)
    served |= {p.relative_to(root).as_posix() for p in index.examples.values()}
    served |= {"SKILL.md"}  # o SKILL.md e' entregue pelo README/instrucoes e pelos guias
    assert on_disk - served == set()
    assert "assets/accessible-ai-react/src/ai/turnReducer.js" in index.templates
    assert "scripts/audit-axe.js" in index.templates


def test_template_read_is_exact_key_only(index):
    assert index.read("template", "assets/accessible-ai-react/src/ai/turnReducer.js")
    assert index.read("template", "assets/../../mcp_server.py") is None
    assert index.read("template", "../pyproject.toml") is None
    assert index.read("template", "assets\\accessible-ai-react\\package.json")


def test_catalog_is_authored_by_ai_not_extracted_by_regex(index):
    """Toda descricao vem de catalog.json (texto escrito por IA); nada e resumido por regra."""
    assert index.catalog_problems() == {"sem_descricao": [], "descricao_orfa": []}
    cat = index.catalog()
    assert all(c["quando_usar"] and c["quando_usar"] != "(sem descricao no catalogo)" for c in cat)
    assert all(len(c["quando_usar"]) > 30 for c in cat if c["kind"] in ("reference", "example"))
    nvda = next(c for c in cat if c["name"] == "nvda-testing-guide")
    assert "NVDA" in nvda["quando_usar"] and "Before opening NVDA" not in nvda["quando_usar"]
    import accessibility_mcp.a11y.content_index as ci

    for gone in ("_first_paragraph", "_leading_comment", "_clip_heading"):
        assert not hasattr(ci, gone)  # sem extracao heuristica de resumo


def test_missing_or_orphan_description_is_detected(tmp_path):
    (tmp_path / "references").mkdir()
    (tmp_path / "references" / "novo.md").write_text("# Novo\n\n## A\ntexto", encoding="utf-8")
    (tmp_path / "catalog.json").write_text('{"reference": {"velho": "x"}}', encoding="utf-8")
    from accessibility_mcp.a11y.content_index import ContentIndex

    idx = ContentIndex(tmp_path)
    assert idx.catalog_problems() == {"sem_descricao": ["reference:novo"], "descricao_orfa": ["reference:velho"]}
    assert idx.catalog()[0]["quando_usar"] == "(sem descricao no catalogo)"


async def test_aria_snapshot_shows_the_role_that_element_internals_gives_a_custom_element():
    """Regressao real (achada medindo o site de exemplos): o aria_snapshot do Playwright nao ve o papel vindo de ElementInternals; o Chromium (CDP) ve."""
    html = (
        '<!doctype html><html lang="pt"><head><title>t</title></head><body><main><caixa-bom>Receber novidades</caixa-bom>'
        "<script>customElements.define('caixa-bom',class extends HTMLElement{constructor(){super();this.i=this.attachInternals();this.i.role='checkbox';this.i.ariaChecked='false';}"
        "connectedCallback(){this.tabIndex=0;}});</script></main></body></html>"
    )
    from accessibility_mcp.a11y import audit

    texto = await audit.aria_snapshot(None, html)
    assert 'caixa-bom: checkbox "Receber novidades" [checked=false]' in texto
    plain = await audit.aria_snapshot(None, "<!doctype html><html lang='pt'><head><title>t</title></head><body><button>Ok</button></body></html>")
    assert "Elementos personalizados" not in plain


async def test_tab_order_checks_shift_tab_back_and_reports_facts_when_backward_differs():
    """Ordem de foco: Tab para frente E Shift+Tab de volta. Com tabindex positivo a volta nao bate com a ordem do DOM: so fatos."""
    ordered = await audit.tab_order(html="<button>A</button><button>B</button><button>C</button>")
    assert [s["element"]["name"] for s in ordered] == ["A", "B", "C"]
    assert ordered[0].get("shift_tab_back") is None  # a primeira parada nao tem anterior
    assert all(s["shift_tab_back"]["matches_previous_stop"] and s["tab_after_shift_tab"]["returns_to_this_stop"] for s in ordered[1:])
    plain = await audit.tab_order(html="<button>A</button><button>B</button>", check_reverse=False)
    assert all("shift_tab_back" not in s for s in plain)


def test_axe_level_tags_include_wcag22_and_aaa_and_reject_bad_locale():
    assert "wcag22a" in audit._LEVEL_TAGS["A"]
    assert "wcag22a" in audit._LEVEL_TAGS["AA"] and "wcag22aa" in audit._LEVEL_TAGS["AA"]
    assert "wcag21aaa" in audit._LEVEL_TAGS["AAA"] and "wcag22aaa" in audit._LEVEL_TAGS["AAA"]
    assert audit.check_locale("pt_BR") == "pt-br"
    assert audit.check_locale("") is None
    with pytest.raises(ValueError, match="locale"):
        audit.check_locale("fr-FR")


@pytest.mark.slow
async def test_axe_414_pt_br_and_compressed_aria_snapshot():
    res = await audit.run_axe(html=BAD_HTML, locale="pt-BR")
    assert res["axe_version"].startswith("4.14")
    helps = " ".join(v["help"] for v in res["violations"])
    assert "alternativo" in helps.lower() or "botões" in helps.lower() or "botoes" in helps.lower()

    big_html = (
        "<!doctype html><html lang='pt'><head><title>L</title></head><body><main>"
        + "<ul>" + "".join(f"<li>Registro {i}</li>" for i in range(125)) + "</ul>"
        + "<button>Salvar</button></main></body></html>"
    )
    full = await audit.aria_snapshot(html=big_html, compress=False)
    comp = await audit.aria_snapshot(html=big_html, compress=True)
    assert len(comp) < len(full) and 'button "Salvar"' in comp and "Registro 120" not in comp


STRICT_CSP_HTML = (
    "<!doctype html><html lang='pt'><head><title>CSP</title>"
    "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'self'; script-src 'self'; style-src 'self'\">"
    "</head><body><main><h1>Tela</h1><img src='a.png'><button></button></main></body></html>"
)


async def test_audit_runs_axe_under_strict_csp():
    res = await audit.run_axe(html=STRICT_CSP_HTML)
    ids = {v["id"] for v in res["violations"]}
    assert {"image-alt", "button-name"} <= ids


async def test_audit_use_session_audits_navigated_state_and_records_trace():
    from accessibility_mcp.a11y.session import SESSION

    spa_html = (
        "<!doctype html><html lang='pt'><head><title>SPA</title>"
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'self'; script-src 'self'; style-src 'self'\">"
        "</head><body><main><h1>Inicio</h1><button id='go'>Proxima</button><div id='view'></div>"
        "<script>document.getElementById('go').addEventListener('click', () => {"
        "document.getElementById('view').innerHTML = \"<img src='x.png'>\";});</script>"
        "</main></body></html>"
    )
    tool = mcp_server.mcp._tool_manager.get_tool("a11y_audit")
    await SESSION.open(None, spa_html)
    try:
        before = json.loads(await tool.fn(use_session=True))
        assert "image-alt" not in {v["id"] for v in before["violations"]}
        btn = (await SESSION.dossier())["elements"][0]["id"]
        await SESSION.act("click", btn)
        after = json.loads(await tool.fn(use_session=True))
        assert "image-alt" in {v["id"] for v in after["violations"]}
        assert isinstance(after.get("trace_step"), int)
        conflict = json.loads(await tool.fn(url="http://example.com", use_session=True))
        assert "error" in conflict
    finally:
        await SESSION.close()


def test_validate_cdp_url_loopback_only():
    for ok in ("http://127.0.0.1:9222", "http://localhost:9222", "ws://127.0.0.1:9222/devtools/browser/1"):
        assert audit.validate_cdp_url(ok) == ok
    for bad in (
        "http://example.com:9222",
        "http://192.168.1.10:9222",
        "http://127.0.0.1",
        "ftp://127.0.0.1:9222",
        "file:///c:/x",
    ):
        with pytest.raises(ValueError):
            audit.validate_cdp_url(bad)
