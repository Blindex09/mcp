() => {
  let e = document.activeElement;
  while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;  // atravessa Shadow DOM (aberto)
  if (!e || e === document.body || e === document.documentElement) return null;
  // Nome acessivel aproximado: aria-labelledby, aria-label, rotulo, conteudo (texto, alt de imagem, title de SVG, aria-label de filho), title, placeholder.
  const hidden = (n) => n.nodeType === 1 && (n.getAttribute('aria-hidden') === 'true' || (() => { const c = getComputedStyle(n); return c.display === 'none' || c.visibility === 'hidden'; })());
  const content = (n, depth) => {
    if (depth > 12) return '';
    if (n.nodeType === 3) return n.data;
    if (n.nodeType !== 1 || hidden(n)) return '';
    const tag = n.tagName.toLowerCase();
    const al = n.getAttribute('aria-label');
    if (al && al.trim()) return al;
    if (tag === 'img' || tag === 'area') return n.getAttribute('alt') || '';
    if (tag === 'svg') { const t = n.querySelector(':scope > title'); return t ? t.textContent : ''; }
    if (tag === 'input') return n.type === 'image' ? (n.getAttribute('alt') || '') : (['button', 'submit', 'reset'].includes(n.type) ? (n.value || '') : '');
    return Array.from(n.childNodes).map((c) => content(c, depth + 1)).join(' ');
  };
  const labelled = (e.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
    .map((id) => document.getElementById(id)).filter(Boolean).map((n) => content(n, 0)).join(' ');
  const name = (labelled || e.getAttribute('aria-label') || (e.labels && e.labels[0] && e.labels[0].innerText)
    || content(e, 0) || e.innerText || e.getAttribute('title') || e.getAttribute('alt') || e.getAttribute('placeholder') || '')
    .trim().replace(/\s+/g, ' ').slice(0, 80);
  const cs = getComputedStyle(e);
  // Identidade do no (nao da descricao): dois links com o mesmo texto e sem id continuam sendo dois elementos.
  const ids = (window.__a11yNodeIds = window.__a11yNodeIds || new WeakMap());
  if (!ids.has(e)) ids.set(e, (window.__a11yNodeSeq = (window.__a11yNodeSeq || 0) + 1));
  return {
    node: ids.get(e),
    id: e.getAttribute('data-a11y-id'), tag: e.tagName.toLowerCase(), role: e.getAttribute('role'),
    name: name, type: e.getAttribute('type'),
    focus_style: {outline: cs.outlineStyle + ' ' + cs.outlineWidth + ' ' + cs.outlineColor + ' offset ' + cs.outlineOffset, box_shadow: cs.boxShadow},
  };
}
