(el) => {
  // FATOS de uma coluna ordenavel: o controle dentro do cabecalho, o aria-sort de cada coluna e a primeira linha de dados.
  const th = el.closest('th,[role=columnheader]');
  const table = el.closest('table,[role=grid],[role=table],[role=treegrid]');
  const heads = table ? Array.from(table.querySelectorAll('th,[role=columnheader]')) : [];
  const sortOf = (h) => h.getAttribute('aria-sort');
  const row = table ? table.querySelector('tbody tr, [role=row]:not(:first-child)') : null;
  const asButton = el.tagName === 'BUTTON' || el.getAttribute('role') === 'button';
  return {
    tag: el.tagName.toLowerCase(), in_header: !!th, in_table: !!table, is_button: asButton, tabbable: el.tabIndex >= 0 && !el.disabled,
    name: (el.getAttribute('aria-label') || el.textContent || '').trim().slice(0, 60),
    header_sort: th ? sortOf(th) : null,
    sorted_columns: heads.filter((h) => ['ascending', 'descending'].includes(sortOf(h) || '')).map((h) => (h.textContent || '').trim().slice(0, 30)),
    first_row: row ? (row.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60) : null,
  };
}
