(el) => {
  // FATOS de um carrossel a partir de um controle dele (anterior/proximo): marcacao do conjunto, dos slides, nomes dos controles e o conteudo visivel agora.
  const root = el.getRootNode();
  const byId = (id) => (id ? (root.getElementById ? root.getElementById(id) : document.getElementById(id)) : null);
  const found = el.closest('[aria-roledescription=carousel]') || el.closest('[role=region],[role=group],section');
  const box = found || el.parentElement;
  const vis = (e) => { const r = e.getBoundingClientRect(); const cs = getComputedStyle(e); return !e.hidden && r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
  const nameOf = (e) => ((e.getAttribute('aria-label') || '') || (e.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean).map(byId).filter(Boolean).map((x) => x.textContent.trim()).join(' ')).trim();
  const out = { container: !!found, tag: box ? box.tagName.toLowerCase() : null, roledescription: box ? box.getAttribute('aria-roledescription') : null,
    role: box ? box.getAttribute('role') || (box.tagName === 'SECTION' ? 'region (section)' : null) : null, name: box ? nameOf(box) : '', control_name: (nameOf(el) || el.textContent || '').trim(),
    controls_id: el.getAttribute('aria-controls') };
  if (!box) return { ...out, slides: [], visible: '' };
  const slides = Array.from(box.querySelectorAll('[aria-roledescription=slide]'));
  out.slides = slides.map((s) => ({ role: s.getAttribute('role'), name: nameOf(s), visible: vis(s) }));
  out.visible = Array.from(box.querySelectorAll('*')).filter((e) => e.children.length === 0 && vis(e) && (e.textContent || '').trim() && !e.closest('button,[role=button],[role=status],[aria-live]'))
    .map((e) => e.textContent.trim()).join(' | ').slice(0, 120);
  return out;
}
