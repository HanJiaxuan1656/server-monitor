// 历史统计独立于实时选卡。复用同一个面板，刷新节点卡片时不重建筛选框。
window.usageSummary = (() => {
  const ttl = 60000;
  const responses = new Map();
  let panel, server, user, status, results;
  let hours = 24, pending = null, displayed = null, failed = null;
  const ownerName = name => name === 'unknown' ? '未知用户' : name;

  function init() {
    panel = document.getElementById('usage-summary-template')?.content?.firstElementChild;
    if (!panel) return;
    server = panel.querySelector('#usage-summary-server');
    user = panel.querySelector('#usage-summary-user');
    status = panel.querySelector('#usage-summary-status');
    results = panel.querySelector('#usage-summary-results');
    panel.addEventListener('toggle', () => panel.open ? load() : cancel());
    server.addEventListener('change', () => { user.value = ''; load(); });
    user.addEventListener('change', renderUsers);
    panel.addEventListener('click', event => {
      if (event.target.closest('[data-usage-retry]')) return load(true);
      const button = event.target.closest('[data-usage-summary-hours]');
      if (!button) return;
      const next = Number(button.dataset.usageSummaryHours);
      if (hours !== next) user.value = '';
      hours = next;
      panel.querySelectorAll('[data-usage-summary-hours]').forEach(item => {
        item.classList.toggle('active', item === button);
        item.setAttribute('aria-pressed', String(item === button));
      });
      load();
    });
  }

  function mount() {
    if (!panel) return;
    const slot = document.getElementById('usage-summary-slot');
    if (!slot) return;
    if (panel.parentNode !== slot) slot.append(panel);
    const entries = Object.entries(servers).map(([id, node]) => [id, node.name || id]);
    const key = JSON.stringify(entries);
    if (server.dataset.options === key) return;
    const previous = server.value;
    server.dataset.options = key;
    server.replaceChildren(new Option('全部服务器', ''), ...entries.map(([id, name]) => new Option(name, id)));
    server.value = entries.some(([id]) => id === previous) ? previous : '';
    server.parentElement.hidden = entries.length === 1;
    reset();
  }

  function tableHTML(items, isUser) {
    if (!items.length) return emptyStateHTML(isUser ? '暂无已确认进程' : '暂无 GPU 记录', '可切换统计时段或服务器');
    const metric = isUser ? '单进程峰值显存' : '平均利用率';
    const rows = items.map(item => {
      const label = isUser ? esc(ownerName(item.user))
        : `${esc(servers[item.server_id]?.name || item.server_id)} · GPU ${Number(item.gpu_index)}`;
      const value = isUser ? (metricValue(item.peak_process_mem) === null ? '未知' : `${Number(item.peak_process_mem)} MiB`)
        : percentText(item.avg_utilization);
      const last = fmtUsageTimeFull(item.last_seen);
      const duration = item.task_count ? Number(item.gpu_hours).toFixed(3) + ' h' : '无确认记录';
      return `<tr><td>${label}</td><td class="num">${duration}</td>
        <td class="num" data-label="进程数">${Number(item.task_count)}</td>
        <td class="num" data-label="${metric}">${value}</td>
        <td class="num" data-label="最近使用" title="${esc(last)}">${esc(last.slice(5, 16)) || '未知'}</td></tr>`;
    }).join('');
    return `<div class="hist-table-scroll"><table class="hist-table"><thead><tr>
      <th>${isUser ? '用户' : '服务器 / GPU'}</th><th class="num">占用卡时</th><th class="num">进程数</th>
      <th class="num">${metric}</th><th class="num">最近使用</th>
      </tr></thead><tbody>${rows}</tbody></table></div>`;
  }

  function renderUsers() {
    if (!displayed) return;
    const rows = displayed.users.filter(row => !user.value || row.user === user.value);
    setHTMLIfChanged('usage-summary-users', tableHTML(rows, true));
  }

  function render(payload) {
    if (displayed === payload) return;
    displayed = payload;
    const names = payload.users.map(row => row.user);
    const selected = user.value;
    const key = JSON.stringify(names);
    if (user.dataset.options !== key) {
      user.dataset.options = key;
      user.replaceChildren(new Option('全部用户', ''), ...names.map(name => new Option(ownerName(name), name)));
      user.value = names.includes(selected) ? selected : '';
    }
    user.disabled = !names.length;
    renderUsers();
    setHTMLIfChanged('usage-summary-gpus', tableHTML(payload.gpus, false));
    setText('usage-summary-note', payload.coverage_note + ' 平均利用率包含空闲时的有效采样，不按用户拆分。');
    status.textContent = `截至 ${fmtUsageTimeFull(payload.range_end)} · ${Number(payload.total_tasks)} 条进程记录`;
    results.hidden = false;
  }

  function unavailable(reason) {
    displayed = null;
    results.hidden = true;
    status.innerHTML = esc(reason) + '<button type="button" class="hist-range" data-usage-retry>重试</button>';
  }

  function cancel() {
    if (!pending) return;
    pending.controller.abort();
    pending = null;
    if (!displayed) unavailable('已暂停加载');
  }

  function reset() {
    cancel();
    responses.clear();
    failed = displayed = null;
    if (!panel) return;
    user.value = '';
    results.hidden = true;
    if (panel.open) unavailable('统计范围已更新，请重新加载');
    else status.textContent = '';
  }

  async function load(force = false) {
    if (!panel?.isConnected || !panel.open || document.hidden) return;
    const key = hours + '|' + server.value;
    if (pending?.key === key) return;
    cancel();
    const now = Date.now();
    const cached = responses.get(key);
    const rolledBack = cached && now < cached.at;
    if (rolledBack) responses.clear();
    if (!force && failed?.key === key && now >= failed.at && now - failed.at < ttl) return;
    failed = null;
    if (!force && cached && !rolledBack && now - cached.at < ttl) return render(cached.payload);
    if (!cached || rolledBack || displayed !== cached.payload) {
      displayed = null;
      results.hidden = true;
      status.textContent = '正在加载 GPU 使用统计…';
    }
    const controller = new AbortController();
    pending = { key, controller };
    const query = '?hours=' + hours + (server.value ? '&server_id=' + encodeURIComponent(server.value) : '');
    try {
      const payload = await apiFetchJson('/api/usage-summary' + query, {
        signal: controller.signal, timeoutMs: RANGE_REQUEST_TIMEOUT_MS, timeoutToast: false,
      });
      if (controller.signal.aborted || !panel.isConnected || !panel.open) return;
      if (!Array.isArray(payload?.users) || !Array.isArray(payload.gpus)) throw apiError('数据格式异常', 'INVALID_JSON');
      rememberRangeResponse(responses, key, payload);
      render(payload);
    } catch (error) {
      if (controller.signal.aborted) return;
      failed = { key, at: Date.now() };
      responses.delete(key);
      unavailable('GPU 使用统计读取失败：' + (error.message || '请稍后重试'));
    } finally {
      if (pending?.controller === controller) pending = null;
    }
  }

  return { init, mount, load, cancel, reset };
})();
