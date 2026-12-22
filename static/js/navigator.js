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
  let selectedWork = '';
  let requestId = 0;
  let trendId = 0;
  let points = [];
  let focused = '';
  const series = [
    ['완료', '완료', '#198852'], ['partners', '관리 협력사', '#2743aa'],
    ['진행중', '진행중', '#548dff'], ['미완료', '미완료', '#e34b52'], ['기한초과', '기한초과', '#c98600']
  ];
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
  function track(counts) {
    const total = Object.values(counts).reduce((sum, n) => sum + n, 0);
    const summary = el('div', undefined, 'nv-work-summary');
    const numbers = el('div', undefined, 'nv-work-counts');
    const bar = el('div', undefined, 'nv-track');
    bar.setAttribute('aria-hidden', 'true');
    data.statuses.forEach(status => {
      const amount = counts[status.key];
      const item = el('span');
      const dot = el('i', undefined, 'nv-dot');
      dot.style.background = status.color;
      item.append(dot, status.label + ' ', el('strong', fmt(amount)));
      if (status.key === '기한초과' && amount) item.classList.add('nv-overdue');
      item.title = `${status.label} ${count(amount)} (${rate(amount, total)})`;
      numbers.append(item);
      if (!amount) return;
      const segment = el('span', undefined, 'nv-segment');
      segment.style.width = `${100 * amount / total}%`;
      segment.style.background = status.color;
      segment.title = item.title;
      bar.append(segment);
    });
    summary.append(bar, numbers);
    return summary;
  }
  function bars(rows) {
    const wrapper = el('div', undefined, 'nv-bars');
    rows.forEach(row => {
      const line = el('div', undefined, 'nv-bar-row');
      if (selectedWork && selectedWork !== row.id) line.classList.add('nv-unmarked');
      const label = el('div', undefined, 'nv-work-label');
      const name = el('button', row.name, 'nv-bar-name');
      name.setAttribute('aria-pressed', String(selectedWork === row.id));
      name.addEventListener('click', () => {
        $('nv-dialog').close();
        loadDashboard(row.id);
      });
      label.append(name);
      const linked = /^https?:\/\//i.test(row.dashboard_url);
      const link = el(linked ? 'a' : 'button', undefined, 'nv-external');
      const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      icon.setAttribute('viewBox', '0 0 24 24');
      icon.setAttribute('aria-hidden', 'true');
      const path = document.createElementNS(icon.namespaceURI, 'path');
      path.setAttribute('d', 'M10 5H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-5M14 3h7v7M21 3 10 14');
      icon.append(path);
      link.append(icon);
      if (linked) {
        link.href = row.dashboard_url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.title = row.name + ' 업무 대시보드 바로가기';
      } else {
        link.disabled = true;
        link.title = row.name + ' 대시보드 주소 미설정';
      }
      link.setAttribute('aria-label', link.title);
      label.append(link);
      name.title = row.scope ? `${row.name} · ${row.scope === 'company' ? '업체 공통' : '사업장 단위'}` : row.name;
      line.append(label, track(row.counts));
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
    const totals = Object.fromEntries(data.statuses.map(status => [status.key,
      rows.reduce((sum, row) => sum + (row.counts[status.key] || 0), 0)]));
    rows.push({name: '합계', total: rows.reduce((sum, row) => sum + row.total, 0), counts: totals});
    const result = table(['사업장', '대상', ...data.statuses.map(s => s.label)],
      rows.map(r => [r.name, fmt(r.total), ...data.statuses.map(s => fmt(r.counts[s.key] ?? 0))]));
    result.classList.add('nv-totals');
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
  function groupTable() {
    const groups = new Map();
    data.work.forEach(work => {
      if (!groups.has(work.category)) groups.set(work.category, [0, 0, 0, 0]);
      const values = groups.get(work.category);
      values[0] += work.counts['완료'] || 0;
      values[1] += work.counts['진행중'] || 0;
      values[2] += (work.counts['미완료'] || 0) + (work.counts['기한초과'] || 0);
      values[3] += work.total;
    });
    const sums = [0, 0, 0, 0];
    const rows = Array.from(groups, ([name, values]) => {
      values.forEach((value, index) => { sums[index] += value; });
      return [name, ...values.map(fmt)];
    });
    rows.push(['합계', ...sums.map(fmt)]);
    const result = table(['파트', '완료', '진행중', '비정상', '합계'], rows);
    result.classList.add('nv-totals');
    return result;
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
        note: rate(summary.counts[s.key], summary.total), color: s.color, key: s.key}))
    ];
    $('nv-kpis').replaceChildren(...cards.map(card => {
      const article = el('article', undefined, 'nv-card nv-kpi');
      if (card.key) article.dataset.status = card.key;
      const dot = el('span', undefined, 'nv-kpi-dot'); dot.style.background = card.color;
      const body = el('div'); const value = el('strong', card.value); value.style.color = card.color;
      body.append(el('h2', card.label), value, el('small', card.note)); article.append(dot, body);
      return article;
    }));
    const rowLimit = window.innerHeight < 800 ? 3 : 4;
    const workRows = data.work_bars || data.work;
    $('nv-work').replaceChildren(bars(workRows));
    if (data.site_work_linked || data.sites.length) $('nv-sites').replaceChildren(siteTable());
    else empty($('nv-sites'), '미연계 · 사업장별 집계 대상이 아닙니다.');
    $('nv-groups').replaceChildren(groupTable());
    $('nv-mark').hidden = !selectedWork;
    $('nv-mark').textContent = selectedWork ? data.work[0]?.name || selectedWork : '';
    $('nv-reset').disabled = !selectedWork;
    $('nv-exception-count').textContent = data.exceptions_linked ? `${count(data.exceptions.length)}` : '미연계';
    if (data.exceptions.length) $('nv-exceptions').replaceChildren(exceptionTable(data.exceptions.slice(0, rowLimit)));
    else empty($('nv-exceptions'), data.exceptions_linked ? '비정상 진행 항목이 없습니다.' : '아직 연계되지 않은 항목입니다.');
    updateDownload();

    document.querySelector('[data-dialog="work"]').hidden = workRows.length <= rowLimit && data.statuses.length <= 3;
    document.querySelector('[data-dialog="sites"]').hidden = !data.site_work_linked && !data.sites.length;
  }
  document.querySelectorAll('[data-dialog]').forEach(button => button.addEventListener('click', () => {
    if (!data) return;
    const type = button.dataset.dialog;
    if (type === 'work') {
      const workRows = data.work_bars || data.work;
      openDialog('업무별 현황', [legend(), bars(workRows), table(['업무', ...data.statuses.map(s => s.label)], workRows.map(r => [r.name, ...data.statuses.map(s => fmt(r.counts[s.key]))]))]);
    }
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
      const response = await fetch(withWork($('nv-download').dataset.export, selectedWork), {cache: 'no-store', credentials: 'same-origin'});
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
  function withWork(url, work) {
    const target = new URL(url, location.href);
    if (work) target.searchParams.set('work', work);
    return target;
  }
  $('nv-reset').addEventListener('click', () => loadDashboard(''));
  window.addEventListener('resize', () => { if (data) render(); });
  async function loadDashboard(work = '') {
    const current = ++requestId;
    try {
      const response = await fetch(withWork(root.dataset.api, work), {cache: 'no-store', credentials: 'same-origin'});
      const result = await response.json();
      if (current !== requestId) return;
      if (response.status === 202 && result.preparing) {
        $('nv-message').textContent = '서버에서 첫 현황을 준비하고 있습니다. 준비되면 자동으로 표시됩니다.';
        window.setTimeout(() => { if (current === requestId) loadDashboard(work); }, 2000);
        return;
      }
      if (!response.ok) throw new Error(result.error || '현황을 불러오지 못했습니다.');
      selectedWork = work;
      data = result;
      render();
      if (work) $('nv-work').querySelector('[aria-pressed="true"]')?.scrollIntoView({block: 'nearest'});
      loadTrend();
      $('nv-message').textContent = '';
    } catch (error) {
      if (current !== requestId) return;
      $('nv-message').textContent = error.message;
    }
    root.setAttribute('aria-busy', 'false');
  }
  function trendAxis(unit) {
    const groups = [];
    const labels = points.map(({date}, index) => {
      const [year, month, day] = date.split('-');
      if (unit === 'year') return year;
      const byMonth = unit === 'day' || unit === 'week';
      const title = byMonth ? `${year}년 ${Number(month)}월` : `${year}년`;
      const last = groups[groups.length - 1];
      if (last && last.title === title) last.end = index;
      else groups.push({title, short: byMonth ? year.slice(2) + '.' + month : year, start: index, end: index});
      if (byMonth) return day;
      return unit === 'month' ? Number(month) + '월' : 'Q' + Math.ceil(Number(month) / 3);
    });
    return {labels, groups};
  }
  function drawTrend() {
    const chart = $('nv-chart');
    if (!points.length || !chart.clientWidth) return;
    const plot = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    plot.setAttribute('role', 'img');
    plot.setAttribute('aria-label', '기간별 협력사 수와 업무 건수');
    function shape(tag, attrs, text) {
      const node = document.createElementNS(plot.namespaceURI, tag);
      Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, value));
      if (text !== undefined) node.textContent = text;
      plot.append(node);
      return node;
    }
    const lines = series.filter(([key]) => !focused || key === focused);
    const value = (point, key) => key === 'partners' ? point.partners : point.counts[key] || 0;
    const endpoints = [points[0], points[points.length - 1]];
    const margin = Math.max(36, ...endpoints.flatMap(point =>
      lines.map(([key]) => fmt(value(point, key)).length * 8 + 8)));
    const unit = $('nv-unit').value;
    const {labels, groups} = trendAxis(unit);
    const minStep = {day: 20, week: 20, month: 27, quarter: 24, year: 36}[unit];
    const groupIndex = group => (group.start + group.end) / 2;
    const gap = groups.slice(1).reduce((smallest, group, index) =>
      Math.min(smallest, groupIndex(group) - groupIndex(groups[index])), Infinity);
    const step = Math.max((chart.clientWidth - margin * 2) / 30, minStep, 38 / gap);
    const position = index => margin + (index + 0.5) * step;
    const compact = gap * step < (unit === 'day' || unit === 'week' ? 78 : 48);
    const width = Math.max(chart.clientWidth, margin * 2 + points.length * step);
    plot.style.width = width + 'px';
    chart.replaceChildren(plot);
    chart.scrollLeft = width - chart.clientWidth;
    const height = chart.clientHeight;
    plot.setAttribute('viewBox', `0 0 ${width} ${height}`);
    const baseline = height - (groups.length ? 40 : 24);
    const rowHeight = baseline / lines.length;
    const names = $('nv-trend-names');
    names.style.height = baseline + 'px';
    names.replaceChildren(...lines.map(([, name, color]) => {
      const label = el('div', name);
      label.style.setProperty('--series', color);
      return label;
    }));
    for (const group of groups) {
      const boundary = position(group.start) - step / 2;
      if (group.start) {
        shape('line', {x1: boundary, x2: boundary, y1: 10, y2: baseline + 20,
          stroke: '#cbd8eb', 'stroke-dasharray': '3 3'});
      }
      shape('text', {x: position(groupIndex(group)), y: height - 6, 'text-anchor': 'middle', 'font-weight': 600},
        compact ? group.short : group.title);
    }
    lines.forEach(([key, , color], row) => {
      const values = points.map(point => value(point, key));
      const low = Math.min(...values);
      const high = Math.max(...values);
      const middle = (row + 0.5) * rowHeight;
      const range = Math.max(0, rowHeight - 20);
      const coords = values.map((amount, index) => {
        const offset = high === low ? 0 : (0.5 - (amount - low) / (high - low)) * range;
        return [position(index), middle + offset];
      });
      const bottom = (row + 1) * rowHeight;
      shape('line', {x1: 0, x2: width, y1: bottom, y2: bottom, stroke: '#e3ebf6'});
      shape('polyline', {points: coords.join(' '), stroke: color, fill: 'none', 'stroke-width': 2.3});
      coords.forEach(([cx, cy], index) => {
        const endpoint = index === 0 || index === coords.length - 1;
        shape('circle', {cx, cy, r: endpoint ? 4 : 2.6, fill: color, stroke: 'white'});
        if (endpoint) {
          shape('text', {x: cx + (index ? 8 : -8), y: cy + 4, 'text-anchor': index ? 'start' : 'end',
            class: 'nv-point-value'}, fmt(values[index]));
        }
      });
    });
    const tooltip = el('div', '', 'nv-tooltip');
    tooltip.hidden = true;
    points.forEach((point, index) => {
      const center = position(index);
      shape('text', {x: center, y: baseline + 17, 'text-anchor': 'middle'}, labels[index]);
      const hot = shape('rect', {x: center - step / 2, width: step, height: baseline + 20,
        fill: 'transparent', tabindex: 0});
      const label = [point.date, ...lines.map(([key, name]) =>
        name + '  ' + fmt(value(point, key)) + (key === 'partners' ? '개사' : '건'))].join('\n');
      hot.setAttribute('aria-label', label);
      hot.onfocus = hot.onmouseenter = () => {
        tooltip.textContent = label;
        tooltip.hidden = false;
        const right = chart.scrollLeft + chart.clientWidth;
        tooltip.style.left = Math.max(chart.scrollLeft, center + 10 + tooltip.offsetWidth > right
          ? center - tooltip.offsetWidth - 10 : center + 10) + 'px';
      };
      hot.onblur = hot.onmouseleave = () => { tooltip.hidden = true; };
    });
    chart.append(tooltip);
  }
  async function loadTrend() {
    const current = ++trendId;
    const unit = $('nv-unit').value;
    const url = withWork(root.dataset.trend, selectedWork);
    url.searchParams.set('unit', unit);
    const basis = {day: '일별', week: '금요일 기준', month: '월말 기준', quarter: '분기 말 기준', year: '연말 기준'};
    $('nv-unit-note').textContent = data.history_failed ? '저장 실패 · 이전 자료 표시' : basis[unit] + ' · 최근 30개 기간 · 지표별 독립 눈금';
    points = [];
    $('nv-trend-names').replaceChildren();
    empty($('nv-chart'), '추이를 불러오는 중입니다.');
    try {
      const response = await fetch(url, {cache: 'no-store'});
      const result = await response.json();
      if (current !== trendId) return;
      if (!response.ok) throw new Error(result.error);
      points = result;
      if (points.length) drawTrend();
      else empty($('nv-chart'), '선택한 기간에 저장된 자료가 없습니다.');
    } catch (error) {
      if (current === trendId) empty($('nv-chart'), '추이 자료를 불러오지 못했습니다.');
    }
  }
  for (const [key, name, color] of series) {
    const button = el('button', name);
    button.style.setProperty('--series', color);
    button.title = '선택한 지표만 표시 · 다시 클릭하면 전체 표시';
    button.setAttribute('aria-pressed', 'false');
    button.onclick = () => {
      focused = focused === key ? '' : key;
      for (const other of $('nv-series').children) {
        other.classList.toggle('nv-dim', Boolean(focused) && other !== button);
        other.setAttribute('aria-pressed', String(Boolean(focused) && other === button));
      }
      drawTrend();
    };
    $('nv-series').append(button);
  }
  $('nv-unit').onchange = loadTrend;
  new ResizeObserver(drawTrend).observe($('nv-chart'));
  loadDashboard();
})();
