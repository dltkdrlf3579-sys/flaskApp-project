(() => {
  'use strict';
  const root = document.getElementById('navigator');
  const siteOrder = JSON.parse(root.dataset.siteOrder);
  const mainSiteOrder = siteOrder.filter(name => name !== '미확정');
  const $ = id => document.getElementById(id);
  const fmt = value => Number(value).toLocaleString('ko-KR');
  const count = value => `${fmt(value)}건`;
  const rate = (value, total) => total ? `${(value * 100 / total).toFixed(1)}%` : '—';
  let data;
  let selectedPartner;
  let downloading = false;
  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function empty(target, message = '조회 범위에 해당하는 데이터가 없습니다.') {
    target.replaceChildren(el('p', message, 'nv-empty'));
  }
  function legend() {
    const wrapper = el('div', undefined, 'nv-legend');
    data.statuses.forEach(status => {
      const label = el('span');
      const dot = el('i', undefined, 'nv-dot');
      dot.style.background = status.color;
      label.append(dot, document.createTextNode(status.label));
      wrapper.append(label);
    });
    return wrapper;
  }
  function track(counts, showNumbers = true) {
    const total = Object.values(counts).reduce((sum, n) => sum + n, 0);
    const bar = el('div', undefined, 'nv-track');
    bar.setAttribute('role', 'img');
    bar.setAttribute('aria-label', data.statuses.map(s => `${s.label} ${count(counts[s.key])}`).join(', '));
    data.statuses.forEach(status => {
      const n = counts[status.key];
      if (!n) return;
      const segment = el('span', showNumbers && n / total >= 0.08 ? fmt(n) : '', 'nv-segment');
      segment.style.width = `${100 * n / total}%`;
      segment.style.background = status.color;
      segment.title = `${status.label} ${count(n)} (${rate(n, total)})`;
      bar.append(segment);
    });
    return bar;
  }
  function bars(rows) {
    const wrapper = el('div', undefined, 'nv-bars');
    rows.forEach(row => {
      const line = el('div', undefined, 'nv-bar-row');
      const name = el('span', row.name, 'nv-bar-name');
      name.title = row.scope ? `${row.name} · ${row.scope === 'company' ? '업체 공통' : '사업장 단위'}` : row.name;
      line.append(name, track(row.counts), el('span', fmt(row.total), 'nv-bar-total'));
      wrapper.append(line);
    });
    if (!rows.length) empty(wrapper);
    return wrapper;
  }
  function table(headers, rows) {
    const tableNode = el('table', undefined, 'nv-table');
    const head = el('thead');
    const hrow = el('tr');
    headers.forEach(h => { const th = el('th', h); th.scope = 'col'; hrow.append(th); });
    head.append(hrow);
    const body = el('tbody');
    rows.forEach(row => {
      const tr = el('tr');
      row.forEach(value => {
        const cell = el('td');
        if (value instanceof Node) cell.append(value);
        else { cell.textContent = value; cell.title = value; }
        tr.append(cell);
      });
      body.append(tr);
    });
    tableNode.append(head, body);
    return tableNode;
  }
  function siteTable(includeOtherSites = false) {
    const sitesByName = new Map(data.sites.map(row => [row.name, row]));
    const names = includeOtherSites ? siteOrder : mainSiteOrder;
    const rows = names.map(name => sitesByName.get(name) || {name, total: 0, counts: {}});
    if (includeOtherSites) rows.push(...data.sites.filter(row => !siteOrder.includes(row.name)));
    const result = table(['사업장', '대상', ...data.statuses.map(s => s.label)],
      rows.map(r => [r.name, fmt(r.total), ...data.statuses.map(s => fmt(r.counts[s.key] ?? 0))]));
    result.style.minWidth = `${(data.statuses.length + 2) * 62}px`;
    return result;
  }
  function statusBadge(label) {
    const badge = el('span', label, 'nv-badge');
    const status = data.statuses.find(s => s.label === label);
    if (status) {
      badge.style.color = status.color;
      badge.style.background = `${status.color}18`;
    }
    return badge;
  }
  function exceptionTable(rows) {
    const result = table(['협력사', '사업장', '해당 업무', '확인 내용', '담당', '상태'],
      rows.map(r => [r.partner_name, r.site || '업체 공통', r.work_name, r.issue, r.owner_name, statusBadge(r.status)]));
    result.classList.add('nv-exception-table');
    return result;
  }
  function openDialog(title, nodes) {
    $('nv-dialog-title').textContent = title;
    const body = $('nv-dialog-body');
    body.replaceChildren(...nodes);
    if (!$('nv-dialog').open) $('nv-dialog').showModal();
    body.scrollTop = 0;
    body.scrollLeft = 0;
  }
  function partnerDetails(partner) {
    const nodes = [];
    if (partner.company_work.length) {
      nodes.push(el('h3', '업체 공통 업무', 'nv-detail-heading'),
        table(['업무', '대상', ...data.statuses.map(s => s.label)], partner.company_work.map(r =>
          [r.name, fmt(r.total), ...data.statuses.map(s => fmt(r.counts[s.key]))])));
    }
    if (partner.site_work.length) {
      nodes.push(el('h3', '사업장별 업무', 'nv-detail-heading'),
        table(['사업장', '업무', '대상', ...data.statuses.map(s => s.label)], partner.site_work.map(r =>
          [r.site, r.name, fmt(r.total), ...data.statuses.map(s => fmt(r.counts[s.key]))])));
    }
    return nodes;
  }
  function showPartner(partner) {
    selectedPartner = partner;
    const target = $('nv-partner');
    if (!partner) { empty(target, '조회 가능한 협력사가 없습니다.'); return; }
    const heading = el('div', undefined, 'nv-partner-heading');
    heading.append(el('strong', partner.name));
    const stats = el('div', undefined, 'nv-partner-stats');
    [['전체 업무', partner.total, null], ...data.statuses.map(s => [s.label, partner.counts[s.key], s.color])].forEach(([label, n, color]) => {
      const box = el('div');
      const value = el('strong', count(n));
      if (color) value.style.color = color;
      box.append(el('small', label), value); stats.append(box);
    });
    const foot = el('div', undefined, 'nv-partner-footer');
    const detail = el('button', '상세 현황 보기 ›', 'nv-link');
    detail.addEventListener('click', () => {
      openDialog(`${partner.name} · 업무 현황`, partnerDetails(partner));
    });
    foot.append(el('span', `Gate 미완료 ${count(partner.gate_incomplete)}`, partner.gate_incomplete ? 'nv-danger' : ''), detail);
    target.replaceChildren(heading, el('div', `사업자번호 ${partner.id}`, 'nv-partner-info'), stats, track(partner.counts, false), foot);
  }
  function updateDownload() {
    const button = $('nv-download');
    button.disabled = downloading || !data || !data.exceptions_linked || !data.exceptions.length;
    $('nv-download-label').textContent = downloading ? '다운로드 중…' : '엑셀 다운로드';
    button.setAttribute('aria-busy', String(downloading));
    button.title = data && data.exceptions_linked && data.exceptions.length
      ? '조회 권한 범위의 전체 비정상 항목 다운로드' : '다운로드할 항목이 없습니다.';
  }
  function render() {
    const summary = data.summary;
    $('nv-time').textContent = `조회 기준 ${data.queried_at}${data.refresh_failed ? ' · 갱신 실패, 이전 자료 표시' : ''}`;
    $('nv-sample').hidden = !data.sample;
    const cards = [
      {label: '관리 대상 협력사', value: `${fmt(summary.partners)}개사`, note: '현재 조회 범위 기준', color: '#2f5fd3'},
      {label: '전체 대상 업무', value: count(summary.total), note: '연계 업무 합계', color: '#2f5fd3'},
      ...data.statuses.map(s => ({label: s.label, value: count(summary.counts[s.key]),
        note: rate(summary.counts[s.key], summary.total), color: s.color, key: s.key})),
      {label: 'Gate 업무 미완료', value: count(data.gate.incomplete), note: '필수 업무 확인 필요', color: '#ef5350'}
    ];
    $('nv-kpis').replaceChildren(...cards.map(card => {
      const article = el('article', undefined, 'nv-card nv-kpi');
      if (card.key) article.dataset.status = card.key;
      const dot = el('span', undefined, 'nv-kpi-dot'); dot.style.background = card.color;
      const body = el('div'); const value = el('strong', card.value); value.style.color = card.color;
      body.append(el('h2', card.label), value, el('small', card.note)); article.append(dot, body);
      return article;
    }));
    $('nv-legend').replaceChildren(...legend().childNodes);
    const rowLimit = window.innerHeight < 800 ? 3 : 4;
    $('nv-work').replaceChildren(bars(data.work.slice(0, rowLimit)));
    if (data.site_work_linked || data.sites.length) $('nv-sites').replaceChildren(siteTable());
    else empty($('nv-sites'), '사업장 단위 업무가 아직 연계되지 않았습니다.');
    const gateTotal = data.gate.completed + data.gate.incomplete;
    $('nv-gate-total').textContent = count(gateTotal);
    $('nv-gate-completed').textContent = count(data.gate.completed);
    $('nv-gate-incomplete').textContent = count(data.gate.incomplete);
    const angle = gateTotal ? 360 * data.gate.completed / gateTotal : 0;
    $('nv-donut').style.background = gateTotal ? `conic-gradient(#32a56a 0deg ${angle}deg, #ef5350 ${angle}deg 360deg)` : '#e9eef5';
    $('nv-donut').setAttribute('aria-label', `Gate 전체 ${count(gateTotal)}, 완료 ${count(data.gate.completed)}, 미완료 ${count(data.gate.incomplete)}`);
    $('nv-exception-count').textContent = data.exceptions_linked ? `${count(data.exceptions.length)}` : '미연계';
    if (data.exceptions.length) $('nv-exceptions').replaceChildren(exceptionTable(data.exceptions.slice(0, rowLimit)));
    else empty($('nv-exceptions'), data.exceptions_linked ? '비정상 진행 항목이 없습니다.' : '아직 연계되지 않은 항목입니다.');
    updateDownload();
    showPartner(selectedPartner || data.partners[0]);
    document.querySelector('[data-dialog="work"]').hidden = data.work.length <= rowLimit && data.statuses.length <= 3;
    document.querySelector('[data-dialog="sites"]').hidden = !data.site_work_linked && !data.sites.length;
  }
  document.querySelectorAll('[data-dialog]').forEach(button => button.addEventListener('click', () => {
    if (!data) return;
    const type = button.dataset.dialog;
    if (type === 'work') openDialog('업무별 현황', [legend(), bars(data.work), table(['업무', ...data.statuses.map(s => s.label)], data.work.map(r => [r.name, ...data.statuses.map(s => fmt(r.counts[s.key]))]))]);
    if (type === 'sites') openDialog('사업장별 업무 현황', [el('p', '사업장 단위 업무 기준', 'nv-muted'), siteTable(true)]);
    if (type === 'exceptions') openDialog('비정상 진행 현황', [data.exceptions.length ? exceptionTable(data.exceptions) : el('p', data.exceptions_linked ? '비정상 진행 항목이 없습니다.' : '아직 연계되지 않은 항목입니다.', 'nv-empty')]);
  }));
  $('nv-close').addEventListener('click', () => $('nv-dialog').close());
  $('nv-download').addEventListener('click', async () => {
    if (downloading || !data || !data.exceptions_linked || !data.exceptions.length) return;
    downloading = true;
    updateDownload();
    $('nv-message').textContent = '';
    try {
      const response = await fetch($('nv-download').dataset.export, {cache: 'no-store', credentials: 'same-origin'});
      if (!response.ok) {
        const error = await response.json();
        throw new Error(error.error || '엑셀을 내려받지 못했습니다.');
      }
      const url = URL.createObjectURL(await response.blob());
      const link = el('a');
      link.href = url;
      const filename = /filename="?([^";]+)"?/.exec(response.headers.get('Content-Disposition') || '');
      link.download = filename ? filename[1] : 'navigator_exceptions.xlsx';
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      $('nv-message').textContent = error.message;
    } finally {
      downloading = false;
      updateDownload();
    }
  });
  $('nv-search').addEventListener('submit', event => {
    event.preventDefault();
    if (!data) return;
    const query = $('nv-search-input').value.trim().replace(/\s+/g, ' ').toLocaleLowerCase();
    const number = query.replace(/[-\s]/g, '');
    const matches = data.partners.filter(p => p.name.toLocaleLowerCase().includes(query) || p.id === number);
    if (matches.length === 1) { showPartner(matches[0]); return; }
    const nodes = matches.map(p => {
      const button = el('button', `${p.name} · ${p.id} · 전체 ${count(p.total)}`, 'nv-result');
      button.addEventListener('click', () => { showPartner(p); $('nv-dialog').close(); });
      return button;
    });
    openDialog('협력사 검색', nodes.length ? nodes : [el('p', '검색 결과가 없습니다.', 'nv-empty')]);
  });
  window.addEventListener('resize', () => { if (data) render(); });
  async function loadDashboard() {
    try {
      const response = await fetch(root.dataset.api, {cache: 'no-store', credentials: 'same-origin'});
      const result = await response.json();
      if (response.status === 202 && result.preparing) {
        $('nv-message').textContent = '서버에서 첫 현황을 준비하고 있습니다. 준비되면 자동으로 표시됩니다.';
        window.setTimeout(loadDashboard, 2000);
        return;
      }
      if (!response.ok) throw new Error(result.error || '현황을 불러오지 못했습니다.');
      data = result;
      render();
      $('nv-message').textContent = '';
    } catch (error) {
      $('nv-message').textContent = error.message;
    }
    root.setAttribute('aria-busy', 'false');
  }
  loadDashboard();
})();
