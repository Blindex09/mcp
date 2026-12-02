"""Bancada de avaliacao: mede o quanto as ferramentas realmente acham, em vez de supor.

Parte de uma pagina CORRETA (`evals/boa.html`) e injeta UM defeito conhecido por vez (mutacao, como o Ma11y propoe), cada um com o
gabarito do criterio WCAG que ele viola. Sem modelo e determinista: o defeito aparece nos FATOS das ferramentas? Compara o axe sozinho com o
conjunto (axe + mapa da pagina + dossie + sondas de comportamento) e confere que a pagina boa NAO dispara alarme. Roda na integracao continua.

O gabarito e' de quem escreveu a mutacao: a bancada mede contra defeitos plantados, nao contra todos os defeitos possiveis de um site real.
Uso: `python -m accessibility_mcp.a11y.bench facts [--only sem_alt,sem_lang] [--json saida.json]`.
Modo `real`: sites reais com a verdade do relatorio do W3C (`evals/sites_reais.json`); precisa de rede, nao roda na integracao continua.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import audit, wcag
from .session import SESSION, Session

BASE_PATH = Path(__file__).resolve().parents[2] / "evals" / "boa.html"
SITES_PATH = BASE_PATH.with_name("sites_reais.json")
Detector = Callable[[Session], Awaitable[bool]]


def base_html() -> str:
    return BASE_PATH.read_text(encoding="utf-8")


def _swap(*pairs: tuple[str, str]) -> Callable[[str], str]:
    def apply(html: str) -> str:
        for old, new in pairs:
            if old not in html:
                raise ValueError(f"a mutacao nao encontrou o trecho esperado na pagina boa: {old[:60]!r}")
            html = html.replace(old, new, 1)
        return html

    return apply


async def _page_map(s: Session) -> dict[str, Any]:
    return (await s.page_map())["main"]


async def _by_text(s: Session, text: str) -> dict[str, Any] | None:
    for e in (await s.dossier("", 200))["elements"]:
        if ((e.get("computed") or {}).get("name") or e.get("text")) == text:
            return e
    return None


async def _d_alt(s: Session) -> bool:
    return any(i["tag"] == "img" and i["alt"] is None for i in (await _page_map(s))["images"]["items"])


async def _d_label(s: Session) -> bool:
    return (await _page_map(s))["forms"]["fields_without_any_name"] > 0


async def _d_unnamed_button(s: Session) -> bool:
    return any(e["tag"] == "button" and not (e.get("computed") or {}).get("name") for e in (await s.dossier("", 200))["elements"])


async def _d_div_button(s: Session) -> bool:
    e = await _by_text(s, "Comprar cha verde")
    return bool(e and not e["focusable"] and e["clickable"])


async def _d_lang(s: Session) -> bool:
    return (await _page_map(s))["document"]["lang"] is None


async def _d_title(s: Session) -> bool:
    return not (await _page_map(s))["document"]["title"]


async def _d_heading_jump(s: Session) -> bool:
    return bool((await _page_map(s))["headings"]["level_jumps"])


async def _d_small_targets(s: Session) -> bool:
    from .probes import run_probe

    return bool((await run_probe(s, "target_size"))["fail_spacing_exception"])


async def _d_trap(s: Session) -> bool:
    from .probes import run_probe

    return bool((await run_probe(s, "tab_walk"))["stuck_at"])


async def _d_dialog(s: Session) -> bool:
    from .probes import run_probe

    return "tab_fica_dentro" in (await run_probe(s, "dialog", "css:#abrir"))["unmet"]


async def _d_no_state(s: Session) -> bool:
    from .probes import run_probe

    return "expoe_estado" in (await run_probe(s, "disclosure", "css:#faq"))["unmet"]


async def _d_silent_status(s: Session) -> bool:
    e = await _by_text(s, "Comprar cha verde")
    if e is None:
        return False
    r = await s.act("click", e["id"])
    return not r["announcements"] and any("Adicionado" in x for x in r["tree_added"])


async def _d_hidden_focusable(s: Session) -> bool:
    return any(
        e.get("aria_hidden_focusable") and (e.get("focusable") or e.get("dom_focusable"))
        for e in (await s.dossier("", 200))["elements"]
    )


async def _d_invisible_focus(s: Session) -> bool:
    got = await s.focus_style("css:#comprar", check_pixels=True)
    diff = got.get("pixel_diff") or {}
    return bool(diff.get("measured") and diff.get("changed_pixels") == 0)


async def _d_spacing_overlap(s: Session) -> bool:
    res = await s.stress("text_spacing")
    return bool(res.get("newly_overlapping_with_user_spacing"))


async def _d_slider_div(s: Session) -> bool:
    from .probes import run_probe

    return "papel_slider" in (await run_probe(s, "slider", "css:#folhas"))["unmet"]


async def _d_sort_silent(s: Session) -> bool:
    from .probes import run_probe

    return "aria_sort_apos_ativar" in (await run_probe(s, "sortable_table", "css:#ordenar"))["unmet"]


async def _d_carousel_silent(s: Session) -> bool:
    from .probes import run_probe

    return "troca_anunciada" in (await run_probe(s, "carousel", "css:#prox"))["unmet"]


@dataclass(frozen=True)
class Mutation:
    name: str
    criteria: frozenset[str]  # criterios WCAG que o defeito viola (gabarito)
    hints: tuple[str, ...]  # palavras que um achado correto costuma citar (so para a pontuacao estrita do agente)
    apply: Callable[[str], str]
    detect: Detector | None  # fato das ferramentas que revela o defeito (None: so o axe cobre)
    about: str


MUTATIONS: tuple[Mutation, ...] = (
    Mutation("sem_alt", frozenset({"1.1.1"}), ("logo", "imagem", "alt"), _swap((' alt="Logo da Casa do Cha"', "")), _d_alt, "imagem sem texto alternativo"),
    Mutation("sem_rotulo", frozenset({"1.3.1", "3.3.2", "4.1.2"}), ("busca", "campo", "rotulo", "label"), _swap(('<label for="busca">Buscar cha</label>', "")), _d_label, "campo sem rotulo"),
    Mutation("botao_sem_nome", frozenset({"4.1.2"}), ("carrinho", "sem nome", "botao"), _swap((' aria-label="Abrir carrinho"', "")), _d_unnamed_button, "botao de icone sem nome acessivel"),
    Mutation("div_vira_botao", frozenset({"2.1.1", "4.1.2"}), ("comprar", "teclado", "div"), _swap((
        '<button id="comprar" type="button">Comprar cha verde</button>',
        '<div id="comprar" style="display:inline-block;padding:12px;background:#286;color:#fff;cursor:pointer">Comprar cha verde</div>',
    )), _d_div_button, "controle que so funciona com mouse (div clicavel)"),
    Mutation("sem_lang", frozenset({"3.1.1"}), ("idioma", "lang"), _swap(('<html lang="pt-BR">', "<html>")), _d_lang, "pagina sem idioma"),
    Mutation("contraste_baixo", frozenset({"1.4.3"}), ("contraste", "cinza", "cor"), _swap((".muted { color: #555; }", ".muted { color: #bbb; }")), None, "texto com contraste insuficiente"),
    Mutation("titulo_pulado", frozenset({"1.3.1"}), ("titulo", "heading", "h4", "nivel"), _swap(("<h2>Produtos</h2>", "<h4>Produtos</h4>")), _d_heading_jump, "salto de nivel de titulo (h1 para h4)"),
    Mutation("alvo_pequeno", frozenset({"2.5.8"}), ("alvo", "pequeno", "carrinho", "tamanho"), _swap(("nav { display: flex;", "#carrinho { min-width: 0; min-height: 0; width: 14px; height: 14px; padding: 0; margin: 0 -16px; }\n nav { display: flex;")), _d_small_targets, "alvo de toque menor que 24 px encostado em outro"),
    Mutation("armadilha_teclado", frozenset({"2.1.2"}), ("armadilha", "tab", "preso", "busca"), _swap(("</script>\n</body>", "document.getElementById('busca').addEventListener('keydown', (e) => { if (e.key === 'Tab') e.preventDefault(); });\n</script>\n</body>")), _d_trap, "campo que prende o foco do teclado"),
    Mutation("dialogo_sem_foco", frozenset({"2.4.3", "4.1.2"}), ("dialogo", "modal", "foco"), _swap(("dlg.showModal()", "dlg.show()")), _d_dialog, "dialogo que nao e modal: o Tab vaza para a pagina"),
    Mutation("sem_estado_expandido", frozenset({"4.1.2"}), ("expandido", "aria-expanded", "entrega", "estado"), _swap(
        (' aria-expanded="false" aria-controls="faq-resp"', ""), ("   faq.setAttribute('aria-expanded', String(!o));\n", ""),
    ), _d_no_state, "botao que abre/fecha sem expor o estado"),
    Mutation("sem_titulo", frozenset({"2.4.2"}), ("titulo da pagina", "title"), _swap(("<title>Casa do Cha - Inicio</title>", "")), _d_title, "pagina sem titulo"),
    Mutation("status_mudo", frozenset({"4.1.3"}), ("status", "anunc", "carrinho", "adicionado"), _swap(('<p id="status" role="status"></p>', '<p id="status"></p>')), _d_silent_status, "mensagem de status que nao e anunciada"),
    Mutation("rotulo_fora_do_nome", frozenset({"2.5.3"}), ("comprar", "nome acessivel", "aria-label"), _swap((
        '<button id="comprar" type="button">Comprar cha verde</button>',
        '<button id="comprar" type="button" aria-label="Finalizar pedido">Comprar cha verde</button>',
    )), None, "rotulo visivel ausente do nome acessivel (label in name)"),
    Mutation("aria_hidden_focavel", frozenset({"4.1.2"}), ("aria-hidden", "foco", "comprar"), _swap((
        '<button id="comprar" type="button">Comprar cha verde</button>',
        '<span aria-hidden="true"><button id="comprar" type="button">Comprar cha verde</button></span>',
    )), _d_hidden_focusable, "elemento focavel dentro de aria-hidden=true"),
    Mutation("foco_invisivel_pixel", frozenset({"2.4.7"}), ("foco", "contorno", "outline"), _swap((
        ":focus-visible { outline: 3px solid #0b57d0; outline-offset: 2px; }",
        ":focus-visible { outline: 3px solid #ffffff; outline-offset: 2px; }",
    )), _d_invisible_focus, "indicador de foco da mesma cor do fundo (0 pixels alterados)"),
    Mutation("texto_sobreposto_espacamento", frozenset({"1.4.12"}), ("espacamento", "sobrepo", "linha"), _swap((
        '<p class="muted">Escolha um cha e adicione ao carrinho.</p>',
        '<div style="height:28px;width:320px"><p class="muted" style="margin:0;line-height:1.2">Escolha um cha e adicione ao carrinho.</p></div><p style="margin:0">Entrega rapida em todo o pais.</p>',
    )), _d_spacing_overlap, "texto que passa a sobrepor outro com espacamento 1.4.12"),
    Mutation("slider_vira_div", frozenset({"2.1.1", "4.1.2"}), ("controle deslizante", "slider", "quantidade", "teclado"), _swap((
        '<input id="folhas" type="range" min="0" max="10" value="5">',
        '<div id="folhas" style="width:160px;height:24px;background:#ccc"></div>',
    )), _d_slider_div, "controle deslizante que e uma div sem papel, valor nem teclado"),
    Mutation("ordenacao_sem_aria_sort", frozenset({"4.1.2"}), ("ordenar", "aria-sort", "tabela", "preco"), _swap(
        ("   th.setAttribute('aria-sort', desc ? 'descending' : 'ascending'); desc = !desc;", "   desc = !desc;"),
    ), _d_sort_silent, "coluna que ordena sem expor o sentido (aria-sort)"),
    Mutation("carrossel_mudo", frozenset({"4.1.3"}), ("carrossel", "slide", "anunc", "status"), _swap(('<div id="car-st" role="status"></div>', '<div id="car-st"></div>')), _d_carousel_silent, "carrossel que troca o slide sem avisar quem nao ve a tela"),
)


# ----------------------------------------------------------------------------- modo facts (sem modelo)
async def _axe_criteria(html: str) -> set[str]:
    raw = await audit.run_axe(html=html, level="AA")
    return {c for v in raw["violations"] for t in v["wcag_tags"] if (c := wcag.from_axe_tag(t))}


async def _detect(html: str, detector: Detector | None) -> bool | None:
    if detector is None:
        return None
    await SESSION.open(None, html)
    try:
        return await detector(SESSION)
    finally:
        await SESSION.close()


async def run_facts(only: set[str] | None = None) -> dict[str, Any]:
    """Cada defeito plantado aparece nos fatos? O axe sozinho x o conjunto de ferramentas, e a pagina boa nao pode disparar nada."""
    base = base_html()
    base_axe = await _axe_criteria(base)
    rows: list[dict[str, Any]] = []
    for m in MUTATIONS:
        if only and m.name not in only:
            continue
        html = m.apply(base)
        axe_hit = bool(await _axe_criteria(html) & m.criteria)
        facts_hit = await _detect(html, m.detect)
        clean_alarm = bool(await _detect(base, m.detect)) or bool(base_axe & m.criteria)
        rows.append({
            "mutation": m.name, "about": m.about, "criteria": sorted(m.criteria), "axe_detects": axe_hit, "facts_detect": facts_hit,
            "toolset_detects": axe_hit or bool(facts_hit), "false_alarm_on_clean_page": clean_alarm,
        })
    n = len(rows)
    summary = {
        "mutations": n, "axe_alone": sum(r["axe_detects"] for r in rows), "toolset": sum(r["toolset_detects"] for r in rows),
        "only_the_behavior_and_fact_tools_caught": [r["mutation"] for r in rows if r["toolset_detects"] and not r["axe_detects"]],
        "missed_by_everything": [r["mutation"] for r in rows if not r["toolset_detects"]],
        "false_alarms_on_clean_page": [r["mutation"] for r in rows if r["false_alarm_on_clean_page"]],
        "axe_recall": round(sum(r["axe_detects"] for r in rows) / n, 2) if n else None,
        "toolset_recall": round(sum(r["toolset_detects"] for r in rows) / n, 2) if n else None,
    }
    return {
        "summary": summary, "rows": rows,
        "note": "defeitos plantados por quem escreveu a bancada: mede o que as ferramentas acham desses, nao de todos os defeitos de um site real",
    }


# ----------------------------------------------------------------------------- modo real (sites reais, precisa de rede)
def load_sites() -> dict[str, Any]:
    return dict(json.loads(SITES_PATH.read_text(encoding="utf-8")))


def criteria_from_facts(axe_raw: dict[str, Any], page_map: dict[str, Any]) -> set[str]:
    """Criterios que os FATOS apontam, por mapeamento objetivo (tag WCAG do axe e fatos do mapa da pagina), sem julgamento.
    Links sem texto ficam de fora de proposito: o nome de um link de imagem vem do alt, e o axe (link-name) ja cobre o caso."""
    out = {c for v in axe_raw["violations"] for t in v["wcag_tags"] if (c := wcag.from_axe_tag(t))}
    doc = page_map["document"]
    if not doc.get("lang"):
        out.add("3.1.1")
    if not (doc.get("title") or "").strip():
        out.add("2.4.2")
    if page_map["forms"]["fields_without_any_name"] > 0:
        out |= {"3.3.2", "4.1.2"}
    if any(i["tag"] == "img" and i["alt"] is None for i in page_map["images"]["items"]):
        out.add("1.1.1")
    return out


def score_site(truth: dict[str, str], exposed: set[str]) -> dict[str, Any]:
    """Compara os criterios apontados com o relatorio oficial (Fail ou Pass por criterio). Criterio fora do relatorio (por exemplo do WCAG 2.2) nao conta."""
    fails = {c for c, r in truth.items() if r == "Fail"}
    passes = {c for c, r in truth.items() if r == "Pass"}
    found = fails & exposed
    return {
        "fail_total": len(fails), "found": sorted(found), "missed": sorted(fails - exposed), "false_alarms": sorted(passes & exposed),
        "outside_report": sorted(exposed - set(truth)), "recall": round(len(found) / len(fails), 2) if fails else None,
    }


async def run_real() -> dict[str, Any]:
    sites = load_sites()
    rows: list[dict[str, Any]] = []
    for site in sites["verdade"]:
        axe_raw = await audit.run_axe(site["url"], None, "AA")
        await SESSION.open(site["url"], None)
        try:
            page_map = (await SESSION.page_map())["main"]
        finally:
            await SESSION.close()
        rows.append({"site": site["nome"], **score_site(site["criterios"], criteria_from_facts(axe_raw, page_map))})
    drift: list[dict[str, Any]] = []
    for obs in sites["observacoes"]:
        now = sorted({v["id"] for v in (await audit.run_axe(obs["url"], None, "AA"))["violations"]})
        drift.append({"site": obs["nome"], "observado_em": obs["observado_em"], "igual": now == sorted(obs["axe_regras"]),
                      "novas": sorted(set(now) - set(obs["axe_regras"])), "sumiram": sorted(set(obs["axe_regras"]) - set(now))})
    return {
        "rows": rows, "observacoes": drift,
        "note": "recall so contra o relatorio do W3C (uma pagina ruim), e 'observacoes' mostra mudanca, nao verdade; amostra pequena, nao e a taxa de acerto em sites em geral",
    }


def _print(report: dict[str, Any]) -> None:
    print(json.dumps(report["summary"], ensure_ascii=False, indent=1))
    for r in report["rows"]:
        print(" ", {k: v for k, v in r.items() if k not in ("about",)})


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m accessibility_mcp.a11y.bench", description=(__doc__ or "").split(chr(10))[0])
    ap.add_argument("mode", choices=["facts", "real"])
    ap.add_argument("--only", default="", help="nomes de mutacoes separados por virgula")
    ap.add_argument("--json", default="", help="grava o relatorio neste arquivo")
    args = ap.parse_args(argv)
    only = {x.strip() for x in args.only.split(",") if x.strip()} or None
    if args.mode == "real":
        report = asyncio.run(run_real())
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        report = asyncio.run(run_facts(only))
        _print(report)
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
