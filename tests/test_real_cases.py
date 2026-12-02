"""Casos reais de sites (exemplos real-case-*): cada par bom e ruim e' medido de verdade, para o exemplo nunca ensinar o que as ferramentas nao confirmam."""
import re
from pathlib import Path

import pytest

from accessibility_mcp.a11y.probes import run_probe
from accessibility_mcp.a11y.session import SESSION

EXAMPLES = Path(__file__).resolve().parents[1] / "accessibility_mcp" / "a11y" / "content" / "examples"
HEAD = '<!doctype html><html lang="en"><head><title>caso</title><style>.icon-menu-home{display:inline-block;width:20px;height:17px;background:#06c}.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);white-space:nowrap}</style></head><body>'


def section(example: str, ident: str) -> str:
    text = (EXAMPLES / f"{example}.html").read_text(encoding="utf-8")
    found = re.search(rf'<section id="{ident}">(.*?)</section>', text, re.DOTALL)
    assert found, f"{example}: sem a secao {ident}"
    return found.group(1)


async def names(example: str, ident: str) -> dict[str, str]:
    await SESSION.open(None, HEAD + section(example, ident) + "</body></html>")
    try:
        d = await SESSION.dossier()
        return {e["tag"]: ((e.get("computed") or {}).get("name") or "") for e in d["elements"]}
    finally:
        await SESSION.close()


@pytest.mark.parametrize("example,tag,bad,good", [
    ("real-case-nav-image-links", "a", "", "Home"),
    ("real-case-select-navigates-on-change", "select", "", "Explore Site by Topic:"),
    ("real-case-icon-only-link", "a", "", "Home"),
])
async def test_real_case_name_is_missing_in_the_bad_code_and_present_in_the_good(example, tag, bad, good):
    assert (await names(example, "ruim")).get(tag) == bad
    assert (await names(example, "bom")).get(tag) == good


async def test_nav_image_link_with_blur_is_skipped_by_tab_and_the_good_one_is_not():
    results = {}
    for ident in ("ruim", "bom"):
        await SESSION.open(None, HEAD + section("real-case-nav-image-links", ident) + "</body></html>")
        try:
            results[ident] = (await run_probe(SESSION, "tab_walk"))["stops_total"]
        finally:
            await SESSION.close()
    assert results == {"ruim": 0, "bom": 1}


async def test_image_link_names_come_from_alt_and_an_empty_alt_leaves_the_link_without_name():
    assert (await names("real-case-image-link-names", "ruim")).get("a") == ""
    good = await names("real-case-image-link-names", "bom")
    assert good["a"] == "WebAIM - Web Accessibility In Mind"
    assert good["input"] in ("Search:", "Submit Search")
    await SESSION.open(None, HEAD + section("real-case-image-link-names", "bom") + "</body></html>")
    try:
        assert (await SESSION.page_map())["main"]["forms"]["fields_without_any_name"] == 0
    finally:
        await SESSION.close()
