"""Bancada de avaliacao: mutacoes na pagina boa e o axe sozinho x o conjunto de ferramentas (sem modelo)."""
import pytest

from accessibility_mcp.a11y import bench


def test_every_mutation_changes_exactly_the_page_it_claims_and_names_real_wcag_criteria():
    from accessibility_mcp.a11y import wcag

    base = bench.base_html()
    names = [m.name for m in bench.MUTATIONS]
    assert len(names) == len(set(names)) >= 12
    for m in bench.MUTATIONS:
        mutated = m.apply(base)
        assert mutated != base, m.name
        assert m.criteria and all(c in wcag.CRITERIA for c in m.criteria), m.name
    with pytest.raises(ValueError):
        bench._swap(("trecho que nao existe", "x"))(base)  # mutacao desatualizada falha alto, nao em silencio


async def test_facts_bench_toolset_beats_axe_alone_and_the_clean_page_raises_no_alarm():
    report = await bench.run_facts()
    s = report["summary"]
    assert s["false_alarms_on_clean_page"] == []  # a pagina boa nao pode disparar nenhum detector
    assert s["missed_by_everything"] == []
    assert s["toolset_recall"] == 1.0 and s["axe_recall"] < s["toolset_recall"]
    # o que so o comportamento e os fatos enxergam: controle so de mouse, titulos, alvo pequeno, armadilha, dialogo, estado e status
    assert set(s["only_the_behavior_and_fact_tools_caught"]) >= {"div_vira_botao", "armadilha_teclado", "dialogo_sem_foco", "sem_estado_expandido", "status_mudo", "alvo_pequeno", "slider_vira_div", "ordenacao_sem_aria_sort", "carrossel_mudo"}
    assert {"sem_alt", "sem_lang", "botao_sem_nome"}.isdisjoint(s["only_the_behavior_and_fact_tools_caught"])  # o axe tambem acha esses


# ------------------------------------------------------------------------------------------------ modo real (a parte pura, sem rede)
def _page_map(lang="en", title="t", unnamed=0, alts=("x",)):
    return {
        "document": {"lang": lang, "title": title},
        "forms": {"fields_without_any_name": unnamed},
        "images": {"items": [{"tag": "img", "alt": a} for a in alts]},
    }


def test_real_sites_file_has_the_w3c_truth_with_both_results():
    from accessibility_mcp.a11y.bench import load_sites

    sites = load_sites()
    ruim, bom = (next(x for x in sites["verdade"] if x["nome"] == n)["criterios"] for n in ("w3c_ruim", "w3c_bom"))
    assert sum(1 for r in ruim.values() if r == "Fail") == 19 and set(ruim.values()) == {"Fail", "Pass"}
    assert set(bom.values()) == {"Pass"}
    assert all(o["observado_em"] and isinstance(o["axe_regras"], list) for o in sites["observacoes"])


def test_criteria_from_facts_uses_axe_tags_and_page_map_facts_only():
    from accessibility_mcp.a11y.bench import criteria_from_facts

    axe_raw = {"violations": [{"id": "image-alt", "wcag_tags": ["wcag2a", "wcag111"]}, {"id": "target-size", "wcag_tags": ["wcag22aa", "wcag258"]}]}
    assert criteria_from_facts(axe_raw, _page_map()) == {"1.1.1", "2.5.8"}
    facts = criteria_from_facts({"violations": []}, _page_map(lang=None, title=" ", unnamed=1, alts=(None,)))
    assert facts == {"3.1.1", "2.4.2", "3.3.2", "4.1.2", "1.1.1"}
    assert criteria_from_facts({"violations": []}, _page_map()) == set()


def test_score_site_separates_found_missed_false_alarms_and_outside_report():
    from accessibility_mcp.a11y.bench import score_site

    truth = {"1.1.1": "Fail", "2.1.1": "Fail", "3.1.1": "Pass", "1.4.3": "Pass"}
    r = score_site(truth, {"1.1.1", "3.1.1", "2.5.8"})
    assert r["found"] == ["1.1.1"] and r["missed"] == ["2.1.1"] and r["false_alarms"] == ["3.1.1"]
    assert r["outside_report"] == ["2.5.8"] and r["recall"] == 0.5
    assert score_site({"1.1.1": "Pass"}, set())["recall"] is None
