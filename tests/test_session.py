"""Sessao de teste como usuario: dossie, acoes com efeito, personas impostas, design e estresse.

Roda Chromium de verdade contra paginas locais (html=), sem rede.
"""
import json

import pytest

from accessibility_mcp.a11y import audit
from accessibility_mcp.a11y.session import SESSION, SessionError, tree_diff

SITE = """<!doctype html><html lang="pt"><head><title>Loja</title>
<style>
 :root { --brand: #0a5; }
 body { font: 16px/1.5 Georgia, serif; }
 .card { width: 800px; }
 .clip { width: 60px; height: 20px; overflow: hidden; font-size: 14px; }
</style></head><body>
<header><nav aria-label="Principal"><a href="/a">Inicio</a> <a href="/b">Produtos</a></nav></header>
<main>
 <h1>Loja</h1>
 <label for="q">Buscar</label><input id="q" type="text" list="cats">
 <datalist id="cats"><option value="Camisas"><option value="Calcas"><option value="Sapatos"></datalist>
 <button id="tog" aria-expanded="false" aria-controls="panel">Detalhes</button>
 <div id="panel" hidden><p>Conteudo</p></div>
 <button id="say">Avisar</button><div id="live" role="status"></div>
 <div id="menu-trigger" role="button" tabindex="0" aria-haspopup="true" aria-expanded="false" aria-controls="m">Categorias</div>
 <ul id="m" hidden><li><a href="/c1">Camisas</a></li><li><a href="/c2">Calcas</a></li></ul>
 <button tabindex="-1" id="hidden-from-tab">Fora do Tab</button>
 <div class="card">largo demais para 320px</div>
 <div class="clip">texto que vai ser cortado quando o espacamento crescer</div>
 <button id="alert">Alerta</button><button id="pop">Popup</button>
</main>
<script>
 const tog = document.getElementById('tog');
 tog.addEventListener('click', () => { const o = tog.getAttribute('aria-expanded') === 'true';
   tog.setAttribute('aria-expanded', String(!o)); document.getElementById('panel').hidden = o; });
 document.getElementById('say').addEventListener('click', () => { document.getElementById('live').textContent = 'Item adicionado'; });
 document.getElementById('alert').addEventListener('click', () => alert('cuidado'));
 document.getElementById('pop').addEventListener('click', () => window.open('about:blank'));
</script></body></html>"""


@pytest.fixture()
async def site():
    await SESSION.open(None, SITE)
    yield SESSION
    await SESSION.close()


async def _by(session, **match):
    d = await session.dossier()
    for e in d["elements"]:
        name = (e.get("computed") or {}).get("name") or e.get("text")
        if all((name if k == "text" else e.get(k)) == v for k, v in match.items()):
            return e
    raise AssertionError(f"elemento nao achado: {match}")


async def test_reach_css_target_without_prior_dossier(site):
    result = await site.reach('css:#q')
    assert result['reached'] is True
    assert result['tab_presses'] == 3


def test_tree_diff_preserves_more_than_forty_changes():
    lines = [f'- text "Linha {i}"' for i in range(55)]
    assert tree_diff([], lines)['added'] == lines
    assert tree_diff(lines, [])['removed'] == lines


async def test_observation_preserves_long_tree_and_all_live_updates():
    html = '<!doctype html><html lang="pt"><title>Grande</title><body>'
    html += ''.join(f'<p>Linha {i}</p>' for i in range(450))
    html += ''.join(f'<div role="status" id="s{i}"></div>' for i in range(25))
    await SESSION.open(None, html + '</body></html>')
    try:
        await SESSION.page.evaluate('''() => {
          for (let i=0; i<25; i++) document.getElementById('s'+i).textContent = 'x'.repeat(250) + i;
        }''')
        result = await SESSION.observe()
        assert any('Linha 449' in line for line in result['accessibility_tree'])
        assert len(result['recent_announcements']) == 25
        assert result['recent_announcements'][-1]['text'] == 'x' * 250 + '24'
        assert (await SESSION.observe())['recent_announcements'] == []
    finally:
        await SESSION.close()


async def test_dossier_gives_facts_not_classification(site):
    d = await site.dossier()
    assert d["title"] == "Loja" and len(d["elements"]) >= 8
    kinds = {e["id"]: e for e in d["elements"]}
    field = next(e for e in kinds.values() if e["tag"] == "input")
    assert field["computed"]["properties"]["editable"] and field["relations"]["datalist_options"] == 3
    assert field["computed"]["role"] == "combobox" and field["computed"]["name"] == "Buscar"  # calculado pelo navegador
    assert field["attrs"]["label"] == "Buscar" and field["clickable"] is not None
    trigger = next(e for e in kinds.values() if e["role_attr"] == "button" and e["text"] == "Categorias")
    assert trigger["states"]["haspopup"] == "true" and trigger["relations"]["controls"] == "m"
    assert trigger["relations"]["popup_links"] == 2 and trigger["focusable"]
    assert trigger["context"]["landmark"] == "main" and trigger["context"]["heading"] == "Loja"
    assert trigger["style"]["font"] == "Georgia"  # div herda a fonte do site (campos nativos usam a do navegador)
    assert not any("class" in k or "kind" in k and k == "category" for k in field)  # nada classifica


async def test_dossier_scope_and_limits(site):
    d = await site.dossier("nav", 10)
    assert {e["tag"] for e in d["elements"]} == {"a"}
    empty = await site.dossier("#nao-existe")
    assert empty["elements"] == [] and "nenhum elemento interativo dentro de" in empty["scope_note"]
    limited = await site.dossier("", 2)
    assert len(limited["elements"]) == 2 and limited["not_listed_over_limit"] > 0


async def test_act_click_shows_state_change_in_tree(site):
    e = await _by(site, text="Detalhes")
    r = await site.act("click", e["id"])
    added = " ".join(r["tree_added"])
    assert "expanded" in added and "Conteudo" in " ".join(r["tree_added"])
    assert r["focus_after"]["name"] == "Detalhes"


async def test_act_captures_live_announcement(site):
    e = await _by(site, text="Avisar")
    r = await site.act("click", e["id"])
    assert r["announcements"] and r["announcements"][0]["text"] == "Item adicionado"


async def test_act_records_dialogs_and_blocks_popups(site):
    a = await _by(site, text="Alerta")
    b = await _by(site, text="Popup")
    assert (await site.act("click", a["id"]))["js_dialogs"] == ["alert: cuidado"]
    assert (await site.act("click", b["id"]))["popups_blocked"] == ["about:blank"]


async def test_act_rejects_bad_targets_and_actions(site):
    with pytest.raises(SessionError):
        await site.act("click", "javascript:alert(1)")
    with pytest.raises(SessionError):
        await site.act("explodir", "e1")
    with pytest.raises(SessionError):
        await site.act("click", "css:" + "a" * 400)


async def test_keyboard_persona_has_no_mouse_and_screen_reader_cannot_see():
    await SESSION.open(None, SITE, persona="keyboard")
    try:
        e = await _by(SESSION, text="Detalhes")
        for action in ("click", "hover", "focus"):
            with pytest.raises(SessionError, match="nao tem mouse"):
                await SESSION.act(action, e["id"])
        await SESSION.act("press", "", "Tab")  # teclado esta liberado
        assert await SESSION.screenshot()  # teclado ve a tela
    finally:
        await SESSION.close()
    await SESSION.open(None, SITE, persona="screen_reader")
    try:
        with pytest.raises(SessionError, match="nao ve a tela"):
            await SESSION.screenshot()
        assert (await SESSION.observe())["accessibility_tree"]
    finally:
        await SESSION.close()


async def test_keyboard_flow_opens_disclosure_with_enter():
    await SESSION.open(None, SITE, persona="keyboard")
    try:
        target = await _by(SESSION, text="Detalhes")
        r = await SESSION.reach(target["id"])
        assert r["reached"] and r["tab_presses"] >= 3  # 2 links + campo antes
        out = await SESSION.act("press", "", "Enter")
        assert "expanded" in " ".join(out["tree_added"])
    finally:
        await SESSION.close()


async def test_reach_reports_unreachable_element(site):
    e = await _by(site, text="Fora do Tab")
    r = await site.reach(e["id"], max_tabs=40)
    assert r["reached"] is False and r["reason"]


async def test_announce_returns_accessibility_entry(site):
    e = await _by(site, text="Detalhes")
    out = await site.announce(e["id"])
    assert "button" in out["accessibility_tree"] and "Detalhes" in out["accessibility_tree"]


async def test_personas_emulate_the_browser():
    await SESSION.open(None, SITE, persona="low_vision")
    try:
        assert SESSION.page.viewport_size["width"] == 320
    finally:
        await SESSION.close()
    await SESSION.open(None, SITE, persona="mobile_touch")
    try:
        assert await SESSION.page.evaluate("() => navigator.maxTouchPoints > 0") is True
    finally:
        await SESSION.close()
    await SESSION.open(None, SITE, persona="reduced_motion")
    try:
        assert await SESSION.page.evaluate("() => matchMedia('(prefers-reduced-motion: reduce)').matches")
    finally:
        await SESSION.close()


async def test_design_tokens_measure_what_the_site_uses(site):
    t = await site.design_tokens()
    assert t["css_variables"].get("--brand") == "#0a5"
    assert t["font_families"][0]["value"] == "Georgia"
    assert t["base"]["body_size"] == "16px" and t["type_styles"]


async def test_preview_css_is_temporary_and_safe(site):
    e = await _by(site, text="Detalhes")
    r = await site.preview_css(e["id"], "font-size: 22px; letter-spacing: 0.05em")
    assert r["after"]["font-size"] == "22px" and r["before"]["font-size"] != "22px"
    assert (await site.preview_css(e["id"], "", revert=True))["reverted"]
    assert await site.page.evaluate("id => getComputedStyle(document.querySelector(`[data-a11y-id=${id}]`)).fontSize", e["id"]) != "22px"
    for bad in ("background: url(http://x/y.png)", "x: y; @import 'a'", "color: red<script>", "font size: 1px"):
        with pytest.raises(SessionError):
            await site.preview_css(e["id"], bad)


async def test_stress_reflow_and_text_spacing(site):
    r = await site.stress("reflow_320")
    assert r["horizontal_scroll"] and any("largo demais" in o["text"] for o in r["overflowing_elements"])
    assert site.page.viewport_size["width"] != 320  # restaurou
    s = await site.stress("text_spacing")
    assert s["newly_clipped_with_user_spacing"] or s["clipped_before"] >= 1
    with pytest.raises(SessionError):
        await site.stress("outro")


async def test_screenshot_is_a_jpeg(site):
    data = await site.screenshot()
    assert data[:2] == b"\xff\xd8"
    e = await _by(site, text="Detalhes")
    assert (await site.screenshot(e["id"]))[:2] == b"\xff\xd8"


async def test_open_validates_and_replaces_previous_session():
    with pytest.raises(audit.ValueError if hasattr(audit, "ValueError") else ValueError):
        await SESSION.open("file:///c:/windows/win.ini", None)
    with pytest.raises(SessionError):
        await SESSION.open(None, None)
    with pytest.raises(SessionError, match="persona invalida"):
        await SESSION.open(None, SITE, persona="ninja")
    await SESSION.open(None, SITE)
    first = SESSION.page
    await SESSION.open(None, SITE)
    assert SESSION.page is not first
    assert await SESSION.close() is True and await SESSION.close() is False
    with pytest.raises(SessionError, match="nenhuma sessao"):
        await SESSION.observe()


def test_tree_diff_is_exact_about_what_changed():
    d = tree_diff(['- button "A"', '- text "x"'], ['- button "A" [expanded]', '- text "x"'])
    assert d == {"removed": ['- button "A"'], "added": ['- button "A" [expanded]']}


async def test_mcp_tools_registered_and_return_json():
    from accessibility_mcp import server as mcp_server

    names = {t.name for t in await mcp_server.mcp.list_tools()}
    assert {"a11y_open", "a11y_close", "a11y_dossier", "a11y_observe", "a11y_act", "a11y_reach",
            "a11y_announce", "a11y_screenshot", "a11y_design_tokens", "a11y_preview_css", "a11y_stress"} <= names
    tool = mcp_server.mcp._tool_manager.get_tool
    out = json.loads(await tool("a11y_dossier").fn())
    assert "nenhuma sessao" in out["error"]
    opened = json.loads(await tool("a11y_open").fn(html=SITE, persona="keyboard"))
    try:
        assert opened["persona"] == "keyboard"
        refused = json.loads(await tool("a11y_act").fn(action="click", target="e1"))
        assert "nao tem mouse" in refused["error"]
    finally:
        await tool("a11y_close").fn()


MIXED = """<!doctype html><html lang="pt"><head><title>m</title></head><body><main>
<button id="ok">Salvar</button>
<div id="fake">Comprar agora</div>
<x-chip tabindex="0" role="button" aria-label="Filtro">f</x-chip>
<span id="hid" aria-hidden="true">nada</span>
<script>document.getElementById('fake').addEventListener('click', () => {});</script></main></body></html>"""


async def test_discovery_comes_from_the_browser_not_from_a_tag_list():
    await SESSION.open(None, MIXED)
    try:
        d = await SESSION.dossier()
        by_tag = {e["tag"]: e for e in d["elements"]}
        # elemento que so tem addEventListener: o navegador diz que e clicavel, mas nao focavel nem tem papel
        fake = by_tag["div"]
        assert fake["clickable"] is True and fake["focusable"] is False
        assert fake["computed"]["role"] == "generic" and fake["computed"]["name"] == ""
        # elemento customizado que uma lista de tags nunca conheceria: entra porque o navegador o acha focavel
        chip = by_tag["x-chip"]
        assert chip["focusable"] is True and chip["computed"]["role"] == "button" and chip["computed"]["name"] == "Filtro"
        assert by_tag["button"]["computed"]["name"] == "Salvar"
        assert "span" not in by_tag  # aria-hidden e sem interacao: fora
        assert d["discovered_total"] == 3 and d["discovery_truncated"] is False
    finally:
        await SESSION.close()


async def test_ids_are_stable_between_dossier_calls_and_usable_as_targets():
    await SESSION.open(None, MIXED)
    try:
        first = {e["tag"]: e["id"] for e in (await SESSION.dossier())["elements"]}
        second = {e["tag"]: e["id"] for e in (await SESSION.dossier())["elements"]}
        assert first == second
        out = await SESSION.act("focus", first["x-chip"])
        assert out["focus_after"]["tag"] == "x-chip"
    finally:
        await SESSION.close()


async def test_discovery_limit_is_reported_not_hidden():
    await SESSION.open(None, MIXED)
    try:
        found, total = await SESSION._discover(limit=2)
        assert len(found) == 2 and total == 3
    finally:
        await SESSION.close()


async def test_settle_is_adaptive_it_waits_for_the_network_and_returns_fast_when_nothing_happens():
    import asyncio
    import time

    page_html = """<!doctype html><html lang="pt"><title>s</title><body><button id="go">Ir</button><div id="out"></div>
    <script>document.getElementById('go').addEventListener('click', async () => {
      const r = await fetch('http://slow.test/dado'); document.getElementById('out').textContent = await r.text(); });</script></body></html>"""
    await SESSION.open(None, page_html)
    try:
        async def slow(route):
            await asyncio.sleep(0.8)  # servidor lento: nenhum sleep fixo do harness cobriria isso por acaso
            await route.fulfill(body="chegou", headers={"access-control-allow-origin": "*", "content-type": "text/plain"})

        await SESSION.context.route("http://slow.test/**", slow)
        go = (await SESSION.dossier())["elements"][0]["id"]
        r = await SESSION.act("click", go)
        assert any("chegou" in x for x in r["tree_added"]), r["tree_added"]
        t = time.monotonic()
        quiet = await SESSION.act("hover", go)  # nada muda: volta logo, sem esperar o teto
        assert quiet["tree_added"] == [] and time.monotonic() - t < 1.5
    finally:
        await SESSION.close()


FOCUS_PAGE = """<!doctype html><html lang="pt"><title>f</title><style>
 #styled:focus { outline: 3px solid rgb(255, 0, 0); outline-offset: 2px; }
 #plain { outline: none; }
</style><body><button id="styled">Com estilo</button><button id="plain">Sem estilo</button>
<script>window.n = 0; for (const b of document.querySelectorAll('button')) { b.addEventListener('focus', () => window.n++); b.addEventListener('blur', () => window.n++); }</script>
</body></html>"""


async def test_focus_style_reports_measured_facts_without_firing_focus_events():
    await SESSION.open(None, FOCUS_PAGE)
    try:
        els = {e["text"]: e["id"] for e in (await SESSION.dossier())["elements"]}
        styled = await SESSION.focus_style(els["Com estilo"])
        assert styled["changed_on_focus"]["outline-color"][1] == "rgb(255, 0, 0)"
        assert "3px" in styled["outline_when_focused"] and styled["properties_changed"] >= 3
        plain = await SESSION.focus_style(els["Sem estilo"])
        assert "outline-width" not in plain["changed_on_focus"] or plain["changed_on_focus"]["outline-width"][1] == "0px"
        assert await SESSION.page.evaluate("() => window.n") == 0  # nenhum evento de foco/blur foi disparado
        assert "focus_indicator" not in json.dumps(styled)  # nada de veredito booleano
    finally:
        await SESSION.close()
    await SESSION.open(None, FOCUS_PAGE, persona="screen_reader")
    try:
        with pytest.raises(SessionError, match="nao ve a tela"):
            await SESSION.focus_style("e1")
    finally:
        await SESSION.close()


async def test_tab_order_and_reach_report_raw_focus_style_not_a_verdict():
    order = await audit.tab_order(html=FOCUS_PAGE)
    assert all("focus_style" in s["element"] and "focus_indicator" not in s["element"] for s in order)
    assert "3px" in order[0]["element"]["focus_style"]["outline"]


async def test_close_asks_a_long_running_operation_to_stop_instead_of_closing_under_it():
    from accessibility_mcp import server as mcp_server

    close = mcp_server.mcp._tool_manager.get_tool("a11y_close")
    async with SESSION.lock:  # simula uma operacao longa (varredura de Tab, sonda...) segurando a sessao
        out = json.loads(await close.fn())
    assert out["cancel_requested"] is True and SESSION.stop_requested is True
    SESSION.stop_requested = False


async def test_live_region_change_is_recorded_once_not_once_per_mutation_record():
    """Regressao: trocar textContent gera varios registros de mutacao; o anuncio deve aparecer uma vez."""
    page = """<!doctype html><html lang="pt"><title>l</title><body><button id="b">Ir</button><div id="s" role="status"></div>
    <script>document.getElementById('b').addEventListener('click', () => { document.getElementById('s').textContent = 'Feito'; });</script></body></html>"""
    await SESSION.open(None, page)
    try:
        b = (await SESSION.dossier())["elements"][0]["id"]
        r = await SESSION.act("click", b)
        assert [a["text"] for a in r["announcements"]] == ["Feito"]
    finally:
        await SESSION.close()


def _start_strict_csp_server():
    import http.server
    import threading

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/app.css":
                body = b".box{width:110px;height:22px;overflow:hidden;white-space:nowrap;font:14px/1.2 sans-serif}"
                ctype = "text/css; charset=utf-8"
            else:
                body = (
                    b"<!doctype html><html lang='pt'><head><title>CSP Sessao</title>"
                    b"<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'self'; script-src 'self'; style-src 'self'\">"
                    b"<link rel='stylesheet' href='/app.css'></head><body><main><h1>Tela</h1>"
                    b"<div class='box'>Texto que cabe</div><img src='x.png'></main></body></html>"
                )
                ctype = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args, **kwargs):
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/index.html"


async def test_session_stress_text_spacing_and_annotated_screenshot_work_under_strict_csp():
    srv, page_url = _start_strict_csp_server()
    try:
        await SESSION.open(page_url)
        res = await SESSION.stress("text_spacing")
        assert res["kind"] == "text_spacing" and res["clipped_before"] == 0 and res["newly_clipped_with_user_spacing"]
        img = await SESSION.screenshot(annotate=True)
        assert len(img) > 100 and SESSION.last_annotation is not None
        assert SESSION.last_annotation["violations"] >= 1
    finally:
        await SESSION.close()
        srv.shutdown()


async def test_session_cdp_attach_runs_audit_and_stress_and_disconnects_without_killing_app(tmp_path):
    import asyncio
    import socket
    import time

    import httpx
    from playwright.async_api import async_playwright

    srv, page_url = _start_strict_csp_server()

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        cdp_port = sock.getsockname()[1]

    async with async_playwright() as pw:
        exe = pw.chromium.executable_path

    proc = await asyncio.create_subprocess_exec(
        exe,
        "--headless",
        "--disable-gpu",
        "--disable-extensions",
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={tmp_path / 'cdp-profile'}",
        "--no-first-run",
        "--no-default-browser-check",
        "about:blank",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        cdp_base = f"http://127.0.0.1:{cdp_port}"
        deadline = time.monotonic() + 15.0
        ready = False
        async with httpx.AsyncClient(timeout=1.0) as client:
            while time.monotonic() < deadline:
                try:
                    r = await client.get(f"{cdp_base}/json/version")
                    if r.status_code == 200:
                        ready = True
                        break
                except (httpx.HTTPError, ValueError):
                    pass
                await asyncio.sleep(0.1)
        assert ready, "Chromium CDP nao subiu a tempo"

        # Simula o aplicativo externo ja aberto na pagina com CSP estrita antes de conectar a sessao MCP
        async with async_playwright() as pw:
            ext_browser = await pw.chromium.connect_over_cdp(cdp_base)
            ext_page = ext_browser.contexts[0].pages[0]
            await ext_page.goto(page_url, wait_until="load")
            await ext_browser.close()

        opened = await SESSION.open(cdp_url=cdp_base, target_filter="index.html")
        assert opened["attached_cdp"] is True and page_url in opened["opened"]
        axe_res = await audit.run_axe_on_page(SESSION.page, cdp=SESSION.cdp)
        assert "image-alt" in {v["id"] for v in axe_res["violations"]}
        spacing = await SESSION.stress("text_spacing")
        assert spacing["kind"] == "text_spacing" and spacing["newly_clipped_with_user_spacing"]
        reflow = await SESSION.stress("reflow_320")
        assert reflow["kind"] == "reflow_320"
        dossier = await SESSION.dossier()
        assert dossier["title"] == "CSP Sessao"
        closed = await SESSION.close()
        assert closed is True
        await asyncio.sleep(0.2)
        assert proc.returncode is None  # desconectou sem encerrar o processo do aplicativo
    finally:
        await SESSION.close()
        if proc.returncode is None:
            proc.terminate()
            await asyncio.sleep(0.3)
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
        srv.shutdown()
