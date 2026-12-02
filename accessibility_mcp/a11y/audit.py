"""Auditoria automatizada: contraste WCAG (puro) e axe-core via Playwright.

Seguranca: so navega em http/https (nunca file:, chrome:, javascript:), tem
timeout agregado e roda um navegador headless descartavel por chamada.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import color_science
from .aria_compression import compress_aria_snapshot
from .patience import patient
from .provisioning import provisioner_for

AXE_PATH = Path(__file__).parent / "vendor" / "axe.min.js"
AXE_LOCALES: dict[str, Path] = {
    "pt-br": Path(__file__).parent / "vendor" / "axe_pt_BR.json",
}
NAV_TIMEOUT_MS = 30_000  # so a 1a espera; a MESMA navegacao e' tentada de novo com mais tempo (3x, 9x...), nao so o pedido inteiro
_LEVEL_TAGS = {
    "A": ["wcag2a", "wcag21a", "wcag22a"],
    "AA": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22a", "wcag22aa"],
    "AAA": ["wcag2a", "wcag2aa", "wcag2aaa", "wcag21a", "wcag21aa", "wcag21aaa", "wcag22a", "wcag22aa", "wcag22aaa"],
}


# ---------------------------------------------------------------- contraste


def _parse_hex(value: str) -> tuple[int, int, int]:
    return color_science.parse_color(value)


def _luminance(rgb: tuple[int, int, int]) -> float:
    return color_science.relative_luminance(rgb)


def contrast_report(
    fg: str, bg: str, size_px: float = 16, bold: bool = False, include_cvd: bool = False
) -> dict[str, Any]:
    fg_rgb = color_science.parse_color(fg)
    bg_rgb = color_science.parse_color(bg)
    ratio = color_science.wcag_contrast_ratio(fg_rgb, bg_rgb)
    large = size_px >= 24 or (bold and size_px >= 14 * 96 / 72)
    aa_threshold = 3.0 if large else 4.5
    aaa_threshold = 4.5 if large else 7.0
    lc = color_science.apca_contrast(fg_rgb, bg_rgb)
    out: dict[str, Any] = {
        "foreground": fg,
        "background": bg,
        "foreground_hex": color_science.rgb_to_hex(fg_rgb),
        "background_hex": color_science.rgb_to_hex(bg_rgb),
        "ratio": round(ratio, 2),
        "large_text": large,
        "AA_text": ratio >= aa_threshold,
        "AAA_text": ratio >= aaa_threshold,
        "AA_ui_components": ratio >= 3.0,
        "apca_lc": round(lc, 1),
        "apca_abs_lc": round(abs(lc), 1),
        "apca_note": color_science.apca_note(lc),
        "suggested_aa_fix": color_science.suggest_contrast_fix(fg_rgb, bg_rgb, aa_threshold),
        "suggested_aaa_fix": color_science.suggest_contrast_fix(fg_rgb, bg_rgb, aaa_threshold),
    }
    if include_cvd:
        out["cvd_simulation"] = color_science.cvd_contrast_report(fg_rgb, bg_rgb)
    return out


# --------------------------------------------------------------- navegador

def validate_url(url: str) -> str:
    p = urlparse(url.strip())
    if p.scheme not in ("http", "https") or not p.netloc:
        raise ValueError("so URLs http:// ou https:// sao permitidas")
    return url.strip()


_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def validate_cdp_url(cdp_url: str) -> str:
    """Aceita apenas endpoints CDP locais em loopback com porta explicita (ex.: http://127.0.0.1:9222)."""
    clean = cdp_url.strip()
    p = urlparse(clean)
    host = (p.hostname or "").lower()
    try:
        port = p.port
    except ValueError:
        port = None
    if p.scheme not in ("http", "https", "ws", "wss") or host not in _LOOPBACK_HOSTS or port is None or port < 1:
        raise ValueError(
            "cdp_url so permite endpoints locais em localhost/127.0.0.1/::1 com porta explicita (ex.: http://127.0.0.1:9222)"
        )
    return clean


async def _launch(pw: Any, browser: str = "chromium") -> Any:
    kind = getattr(pw, browser)
    try:
        return await kind.launch(headless=True)
    except Exception as first:  # binario da versao exata ausente: no Chromium, tenta outro instalado
        if browser == "chromium":
            root = Path.home() / "AppData" / "Local" / "ms-playwright"
            for exe in sorted(root.glob("chromium-*/chrome-win*/chrome.exe"), reverse=True):
                try:
                    return await kind.launch(headless=True, executable_path=str(exe))
                except Exception:  # noqa: BLE001, S112 - tenta o proximo binario
                    continue
        raise RuntimeError(
            f"{browser} do Playwright indisponivel. Rode: python -m playwright install {browser}"
        ) from first


COLOR_SCHEMES = ("light", "dark")


def check_locale(value: str | None) -> str | None:
    """'' / 'en' = padrao do axe-core (ingles); 'pt-BR' = pacote oficial em portugues."""
    raw = (value or "").strip().lower().replace("_", "-")
    if not raw or raw in ("en", "en-us"):
        return None
    if raw in ("pt", "pt-br"):
        return "pt-br"
    raise ValueError("locale invalido: use '' (en) ou 'pt-BR'")


def check_color_scheme(value: str | None) -> str | None:
    """'' ou None = o padrao do navegador; so 'light' e 'dark' existem como emulacao (prefers-color-scheme)."""
    scheme = (value or "").strip().lower()
    if not scheme:
        return None
    if scheme not in COLOR_SCHEMES:
        raise ValueError("color_scheme deve ser light ou dark")
    return scheme


async def _with_page(
    url: str | None, html: str | None, fn: Callable[[Any], Awaitable[Any]], browser: str = "chromium", color_scheme: str | None = None
) -> Any:
    """Abre a pagina e roda fn(page). A navegacao (e a verificacao em si) usa tempo ADAPTATIVO: se a pagina/o site
    demorar mais que a 1a espera, a MESMA tentativa de navegar e' refeita com mais tempo (3x, 9x, 27x...), num
    navegador novo - nunca so um relogio unico que desiste e deixa de verificar um site so porque ele e' lento."""
    if bool(url) == bool(html):
        raise ValueError("informe exatamente um entre url e html")
    if url:
        validate_url(url)  # antes de subir o navegador
    scheme = check_color_scheme(color_scheme)
    await provisioner_for(browser).ensure()  # instala Playwright/navegador sozinho se faltar
    from playwright.async_api import async_playwright

    async def attempt(timeout_s: float) -> Any:
        nav_ms = int(timeout_s * 1000)
        async with async_playwright() as pw:
            instance = await _launch(pw, browser)
            try:
                page_opts: dict[str, Any] = {"bypass_csp": True}
                if scheme:
                    page_opts["color_scheme"] = scheme
                page = await instance.new_page(**page_opts)
                page.set_default_timeout(nav_ms)  # piso para qualquer espera dentro de fn() sem timeout proprio
                if url:
                    await page.goto(url.strip(), wait_until="load", timeout=nav_ms)
                else:
                    await page.set_content(html or "", wait_until="load", timeout=nav_ms)
                return await fn(page)
            finally:
                await instance.close()

    return await patient(attempt, NAV_TIMEOUT_MS / 1000)


def summarize_axe(raw: dict[str, Any], max_nodes: int = 0) -> dict[str, Any]:
    def shape(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for v in items:
            out.append(
                {
                    "id": v.get("id"),
                    "impact": v.get("impact"),
                    "help": v.get("help"),
                    "wcag_tags": [t for t in v.get("tags", []) if t.startswith("wcag") or t == "best-practice"],
                    "help_url": v.get("helpUrl"),
                    "occurrences": len(v.get("nodes", [])),
                    "omitted_occurrences": max(0, len(v.get("nodes", [])) - max_nodes) if max_nodes > 0 else 0,
                    "examples": [
                        {
                            "target": n.get("target"),
                            "html": n.get("html") or "",
                            "fix": n.get("failureSummary"),
                        }
                        for n in (v.get("nodes", [])[:max_nodes] if max_nodes > 0 else v.get("nodes", []))
                    ],
                }
            )
        return out

    violations = shape(raw.get("violations", []))
    order = {"critical": 0, "serious": 1, "moderate": 2, "minor": 3}
    violations.sort(key=lambda v: order.get(v["impact"] or "minor", 4))
    out: dict[str, Any] = {
        "violations": violations,
        "needs_manual_review": shape(raw.get("incomplete", [])),
        "passes": len(raw.get("passes", [])),
        "note": (
            "Automatizado cobre so parte do WCAG; confirme com leitor de tela e teclado "
            "(ver referencia nvda-testing-guide)."
        ),
    }
    version = (raw.get("testEngine") or {}).get("version")
    if version:
        out["axe_version"] = str(version)
    return out


async def _inject_axe(page: Any, script: str, cdp: Any | None = None) -> None:
    """Injeta axe-core na pagina, contornando CSP estrita (script-src 'self') quando necessario."""
    if await page.evaluate("() => typeof window.axe === 'object'"):
        return
    if cdp is not None:
        try:
            await cdp.send("Page.setBypassCSP", {"enabled": True})
        except Exception:  # noqa: BLE001, S110 - melhor esforco em sessoes CDP
            pass
    try:
        await page.add_script_tag(content=script)
    except Exception:
        if cdp is None:
            raise
        await cdp.send("Runtime.evaluate", {"expression": script, "returnByValue": False})
        if not await page.evaluate("() => typeof window.axe === 'object'"):
            raise


async def run_axe_on_page(
    page: Any,
    level: str = "AA",
    locale: str | None = None,
    cdp: Any | None = None,
) -> dict[str, Any]:
    """Executa axe-core em uma pagina ja aberta (sessao ou pagina descartavel)."""
    tags = _LEVEL_TAGS.get(level.upper())
    if tags is None:
        raise ValueError("level deve ser A, AA ou AAA")
    loc = check_locale(locale)
    locale_cfg = json.loads(AXE_LOCALES[loc].read_text(encoding="utf-8")) if loc else None
    script = AXE_PATH.read_text(encoding="utf-8")
    await _inject_axe(page, script, cdp=cdp)
    if locale_cfg is not None:
        await page.evaluate("cfg => axe.configure({locale: cfg})", locale_cfg)
    raw = await page.evaluate(
        "tags => axe.run(document, {runOnly: {type: 'tag', values: tags}})", tags
    )
    return summarize_axe(raw)


async def run_axe(
    url: str | None = None,
    html: str | None = None,
    level: str = "AA",
    browser: str = "chromium",
    color_scheme: str | None = None,
    locale: str | None = None,
) -> dict[str, Any]:
    tags = _LEVEL_TAGS.get(level.upper())
    if tags is None:
        raise ValueError("level deve ser A, AA ou AAA")
    check_locale(locale)

    async def fn(page: Any) -> dict[str, Any]:
        return await run_axe_on_page(page, level=level, locale=locale)

    result: dict[str, Any] = await _with_page(url, html, fn, browser, color_scheme)
    return result


_AX_PROPS = ("checked", "expanded", "pressed", "selected", "disabled", "required", "invalid", "level")


async def custom_element_roles(page: Any) -> list[str]:
    """Papel, nome e estado que o CHROMIUM calcula para cada elemento personalizado (tag com hifen), inclusive dentro de Shadow DOM aberto.
    O aria_snapshot do Playwright monta a arvore pelo proprio DOM e nao enxerga o papel que vem de ElementInternals; o CDP enxerga. Outros navegadores: lista vazia."""
    try:
        cdp = await page.context.new_cdp_session(page)
    except Exception:  # noqa: BLE001 - Firefox e WebKit nao tem CDP
        return []
    try:
        await cdp.send("DOM.enable")
        await cdp.send("Accessibility.enable")
        raiz = (await cdp.send("DOM.getDocument", {"depth": -1, "pierce": True}))["root"]
        nos = (await cdp.send("Accessibility.getFullAXTree"))["nodes"]
    finally:
        await cdp.detach()
    por_no = {n["backendDOMNodeId"]: n for n in nos if "backendDOMNodeId" in n and not n.get("ignored")}
    linhas: list[str] = []

    def andar(no: dict[str, Any]) -> None:
        nome_tag = str(no.get("localName") or "")
        if "-" in nome_tag and no.get("backendNodeId") in por_no:
            ax = por_no[no["backendNodeId"]]
            papel = (ax.get("role") or {}).get("value")
            nome = ((ax.get("name") or {}).get("value") or "").strip()
            estados = "".join(f" [{p['name']}={p['value'].get('value')}]" for p in ax.get("properties", []) if p["name"] in _AX_PROPS)
            if papel and papel not in ("generic", "none"):
                linhas.append(f'- {nome_tag}: {papel}' + (f' "{nome}"' if nome else "") + estados)
        for filho in [*no.get("children", []), *no.get("shadowRoots", [])] + ([no["contentDocument"]] if no.get("contentDocument") else []):
            andar(filho)

    andar(raiz)
    return linhas


async def snapshot_com_papeis_do_navegador(page: Any, locator: Any) -> str:
    """O snapshot do Playwright mais, no Chromium, os papeis calculados dos elementos personalizados (ver custom_element_roles)."""
    texto = str(await locator.aria_snapshot())
    extra = await custom_element_roles(page)
    if not extra:
        return texto
    cabecalho = "# Elementos personalizados, como o Chromium calcula (o snapshot acima pode nao mostrar o papel que vem de ElementInternals):"
    return "\n".join([texto, "", cabecalho, *extra])


async def aria_snapshot(
    url: str | None = None, html: str | None = None, browser: str = "chromium", compress: bool = False
) -> str:
    async def fn(page: Any) -> str:
        return await snapshot_com_papeis_do_navegador(page, page.locator("body"))

    result: str = await _with_page(url, html, fn, browser)
    if compress:
        compressed, _ = compress_aria_snapshot(result)
        return compressed
    return result


_TAB_PROBE = """() => {
  let e = document.activeElement;
  while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;  // atravessa Shadow DOM aberto
  if (!e || e === document.body) return null;
  const r = e.getBoundingClientRect();
  const cs = getComputedStyle(e);
  // Identidade do no (nao da descricao): dois links com o mesmo texto e sem id continuam sendo dois elementos.
  const ids = (window.__a11yNodeIds = window.__a11yNodeIds || new WeakMap());
  if (!ids.has(e)) ids.set(e, (window.__a11yNodeSeq = (window.__a11yNodeSeq || 0) + 1));
  return {
    node: ids.get(e),
    tag: e.tagName.toLowerCase(),
    role: e.getAttribute('role'),
    name: (e.getAttribute('aria-label') || e.innerText || e.getAttribute('title')
           || e.getAttribute('alt') || '').trim().slice(0, 80),
    id: e.id || null,
    visible: r.width > 0 && r.height > 0,
    focus_style: {outline: cs.outlineStyle + ' ' + cs.outlineWidth + ' ' + cs.outlineColor + ' offset ' + cs.outlineOffset, box_shadow: cs.boxShadow}
  };
}"""


async def _focused_stop(page: Any) -> tuple[tuple[int, int], dict[str, Any]] | None:
    """Quem tem o foco AGORA e a IDENTIDADE do no (indice do frame, numero do no), atravessando iframes.

    A identidade vem do proprio no da pagina, nunca da descricao: dois links com o mesmo texto e o mesmo estilo
    sao dois elementos. None: o foco saiu da pagina."""
    info = await page.evaluate(_TAB_PROBE)
    if info is None:
        return None
    frame_index = 0
    if info["tag"] in ("iframe", "frame"):  # o foco esta dentro de um frame: pergunta a cada um quem o tem
        inner_found: tuple[int, dict[str, Any]] | None = None
        for i, fr in enumerate(page.frames):
            if i == 0:
                continue
            try:
                inner = await fr.evaluate(_TAB_PROBE)
            except Exception:  # noqa: BLE001, S112 - frame fechado ou em transicao
                continue
            if inner is None:
                continue
            if inner_found is None:
                inner_found = (i, inner)
            if inner["tag"] not in ("iframe", "frame"):  # frame aninhado: o foco real esta no mais fundo
                inner_found = (i, inner)
                break
        if inner_found is not None:
            frame_index, info = inner_found
    node = info.pop("node")
    return (frame_index, node), info


async def tab_stops(page: Any, steps: int, check_reverse: bool = False) -> list[dict[str, Any]]:
    """Aperta Tab ate o foco sair da pagina, dar a volta ou parar de mover; cada parada e um NO, nao uma descricao.

    check_reverse: em cada parada (da segunda em diante) aperta Shift+Tab e depois Tab, e registra em `shift_tab_back` se o foco
    voltou ao no ANTERIOR e em `tab_after_shift_tab` se o Tab seguinte o devolveu a esta parada. So fatos: quem julga e o modelo."""
    seen: list[dict[str, Any]] = []
    first: tuple[int, int] | None = None
    previous: tuple[int, int] | None = None
    for i in range(steps) if steps else itertools.count():
        await page.keyboard.press("Tab")
        got = await _focused_stop(page)
        if got is None:
            break  # o foco saiu da pagina (Chromium/WebKit no ultimo elemento)
        ident, info = got
        if first is None:
            first = ident
        elif ident in (first, previous):
            break  # deu a volta no ciclo, ou o foco parou de mover (Firefox no ultimo elemento)
        before = previous
        previous = ident
        seen.append({"step": i + 1, "element": info})
        if check_reverse and before is not None:
            await page.keyboard.press("Shift+Tab")
            back = await _focused_stop(page)
            back_fact: dict[str, Any] = {"matches_previous_stop": back is not None and back[0] == before}
            if back is None:
                back_fact["landed_on"] = "fora da pagina"
            elif back[0] != before:
                back_fact["landed_on"] = back[1]
            seen[-1]["shift_tab_back"] = back_fact
            await page.keyboard.press("Tab")
            again = await _focused_stop(page)
            seen[-1]["tab_after_shift_tab"] = {"returns_to_this_stop": again is not None and again[0] == ident}
            if again is None:
                break
            previous = again[0]
    return seen


async def tab_order(
    url: str | None = None, html: str | None = None, max_steps: int = 0, browser: str = "chromium", check_reverse: bool = True
) -> list[dict[str, Any]]:
    steps = max(0, int(max_steps))  # 0 = ate o foco sair, dar a volta ou parar de mover

    async def fn(page: Any) -> list[dict[str, Any]]:
        return await tab_stops(page, steps, check_reverse)

    result: list[dict[str, Any]] = await _with_page(url, html, fn, browser)
    return result
