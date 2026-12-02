(el) => {
  // FATOS de um controle deslizante: papel (input range nativo ou role=slider), nome, limites e valor atual como a tecnologia assistiva os recebe.
  const root = el.getRootNode();
  const byId = (id) => (id ? (root.getElementById ? root.getElementById(id) : document.getElementById(id)) : null);
  const native = el.tagName === 'INPUT' && (el.getAttribute('type') || '').toLowerCase() === 'range';
  const num = (v) => (v === null || v === '' || Number.isNaN(Number(v)) ? null : Number(v));
  const labelled = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean).map(byId).filter(Boolean).map((e) => (e.textContent || '').trim()).join(' ');
  const labels = native && el.labels ? Array.from(el.labels).map((l) => (l.textContent || '').trim()).join(' ') : '';
  const name = (el.getAttribute('aria-label') || labelled || labels || '').trim();
  const now = native ? num(el.value) : num(el.getAttribute('aria-valuenow'));
  return {
    tag: el.tagName.toLowerCase(), native, role: native ? 'slider' : el.getAttribute('role'),
    name, now, min: native ? num(el.min === '' ? 0 : el.min) : num(el.getAttribute('aria-valuemin')),
    max: native ? num(el.max === '' ? 100 : el.max) : num(el.getAttribute('aria-valuemax')),
    valuetext: el.getAttribute('aria-valuetext'), orientation: el.getAttribute('aria-orientation'),
    tabbable: el.tabIndex >= 0 && !el.disabled,
  };
}
