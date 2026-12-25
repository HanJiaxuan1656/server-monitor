// 每个小时合并原始计数，不对不同采样量的卡直接平均。覆盖不足的时段不参与高低比较。
function analysisHours(data, cards, mode) {
  const cells = data.expected_slots.map((expected, i) => {
    let sum = 0, count = 0, slots = 0;
    for (const card of cards) {
      const h = card.hours[i];
      sum += mode === 'free' ? h.free * 100 : h.util_sum;
      count += mode === 'free' ? h.known : h.valid;
      slots += mode === 'free' ? h.state_slots : h.util_slots;
    }
    const possible = expected * cards.length;
    const coverage = possible ? slots / possible : 0;
    return { expected, possible, slots, count, sum, coverage,
      value: count && coverage >= 0.5 ? sum / count : null };
  });
  const comparable = Array(24).fill(null);
  // 只比较已结束的整点小时；缺失的天数仍计入覆盖率分母。
  const currentHour = Number(data.as_of.slice(0, 2));
  cells.forEach((cell, i) => {
    const hour = i % 24;
    if (!cell.expected || (i >= cells.length - 24 && hour >= currentHour)) return;
    const row = comparable[hour] ||= {hour, sum:0, count:0, slots:0, possible:0};
    row.possible += cell.possible;
    row.slots += cell.slots;
    row.count += cell.count;
    row.sum += cell.sum;
  });
  const ranked = comparable.filter(row => row && row.count && row.slots >= row.possible / 2)
    .map(row => ({hour:row.hour, value:row.sum / row.count})).sort((a,b) => a.value - b.value);
  return {cells, ranked};
}

window.gpuAnalysis = (() => {
  const cache = new Map();
  const ttl = 60000;
  let root, server, gpu, user, date, status, results;
  let days = 7, mode = 'util', pending = null, data = null, failure = null;
  let rule = 'high_memory', page = 0, scope = '', focusPeriod = null;
  const pageSize = 5;
  const byId = id => root.querySelector('#an-' + id);
  const percent = n => n == null ? '未知' : `${Number(n.toFixed(1))}%`;
  const clock = hour => String(hour).padStart(2, '0') + ':00';
  const name = owner => owner === 'unknown' ? '未知用户' : owner;
  const cards = () => data.gpus.filter(card => !gpu.value || String(card.gpu_index) === gpu.value);
  const hourLabel = hour => `${clock(hour)}–${clock(hour + 1)}`;
  const cardHours = ms => (ms / 3600000).toFixed(3);

  function options(select, pairs, selected) {
    const signature = JSON.stringify(pairs);
    if (select.dataset.options !== signature) {
      select.dataset.options = signature;
      select.replaceChildren(...pairs.map(([value, label]) => new Option(label, value)));
    }
    const value = pairs.some(([key]) => key === selected) ? selected : pairs[0]?.[0] || '';
    if (select.value !== value) select.value = value;
  }

  function selectButton(attribute, choice) {
    root.querySelectorAll(`[${attribute}]`).forEach(button => {
      const active = button.getAttribute(attribute) === choice;
      button.classList.toggle('active', active);
      button.setAttribute('aria-pressed', String(active));
    });
  }

  function init() {
    root = document.getElementById('gpu-analysis-template').content.firstElementChild;
    server = byId('server'); gpu = byId('gpu'); user = byId('user'); date = byId('date');
    status = byId('status'); results = byId('results');
    server.addEventListener('change', () => { gpu.value = user.value = ''; load(); });
    gpu.addEventListener('change', () => { focusPeriod = null; renderCharts(); });
    user.addEventListener('change', () => { focusPeriod = null; renderDaily(); });
    date.addEventListener('change', () => { focusPeriod = null; renderTracks(); });
    // 热力图只有一个 Tab 停靠点，方向键移动，回车选中日期。
    byId('heat').addEventListener('keydown', event => {
      const step = {ArrowLeft:-1, ArrowRight:1, ArrowUp:-24, ArrowDown:24}[event.key];
      if (!step || !event.target.hasAttribute('data-an-hour')) return;
      event.preventDefault();
      const target = Number(event.target.dataset.anHour) + step;
      byId('heat').querySelector(`[data-an-hour="${target}"]`)?.focus();
    });
    root.addEventListener('click', event => {
      const button = event.target.closest('button');
      if (!button) return;
      const d = button.dataset;
      if (button.id === 'an-reload' || button.hasAttribute('data-an-retry')) load(true);
      else if (d.anDays) {
        days = Number(d.anDays);
        selectButton('data-an-days', d.anDays);
        load();
      } else if (d.anRule) {
        rule = d.anRule;
        selectButton('data-an-rule', rule);
        renderEfficiency();
      } else if (button.id === 'an-prev' || button.id === 'an-next') {
        page += button.id === 'an-prev' ? -1 : 1;
        renderEfficiency();
      } else if (button.id === 'an-clear-focus') {
        focusPeriod = null;
        renderTracks();
        date.focus({preventScroll:true});
      } else if (d.anJump) {
        // 整卡时段展示所有同期用户；查看单条长时进程时才限定用户。
        gpu.value = d.anGpu;
        date.value = d.anJump;
        focusPeriod = {start:Number(d.anStart), end:Number(d.anEnd), range:d.anRange};
        user.value = d.anUser || '';
        renderCharts();
        date.focus({preventScroll:true});
        byId('tracks').scrollIntoView({block:'center'});
      } else if (d.anMode) {
        mode = d.anMode;
        selectButton('data-an-mode', mode);
        renderHeat();
      } else if (d.anDate) {
        focusPeriod = null;
        date.value = d.anDate;
        renderTracks();
      }
    });
    function inspect(event) {
      const target = event.target.closest('[data-an-info]');
      if (!target) return;
      if (event.type === 'focusin' && target.hasAttribute('data-an-hour')) {
        const previous = byId('heat').querySelector('[data-an-hour][tabindex="0"]');
        if (previous) previous.tabIndex = -1;
        target.tabIndex = 0;
      }
      const label = byId(target.closest('#an-tracks') ? 'track-detail' : 'inspect');
      label.textContent = target.dataset.anInfo;
    }
    for (const event of ['pointerover', 'focusin', 'click']) root.addEventListener(event, inspect);
  }

  function updateServers(preferred) {
    const entries = Object.entries(servers).map(([id, node]) => [id, node.name || id]);
    const before = server.value;
    options(server, entries, preferred || before);
    if (server.value !== before) gpu.value = user.value = '';
  }

  function mount(dashboard, previousNode) {
    if (!root) init();
    dashboard.replaceChildren(root);
    updateServers(previousNode);
    load();
  }

  function unavailable(message) {
    data = null;
    results.hidden = true;
    gpu.disabled = true;
    status.innerHTML = esc(message) + '<button type="button" class="hist-range" data-an-retry>重试</button>';
  }

  function cancel() {
    if (!pending) return;
    pending.controller.abort();
    pending = null;
    if (!data) unavailable('已暂停加载');
  }

  function reset() {
    cancel();
    cache.clear();
    failure = focusPeriod = null;
    if (root) unavailable('监控服务已重启，请重新加载分析');
  }

  async function load(force = false) {
    if (current !== ANALYSIS_ID || !root?.isConnected || document.hidden) return;
    updateServers();
    const id = server.value;
    if (!id) { cancel(); unavailable('暂无可分析的服务器'); return; }
    const key = id + '|' + days;
    if (pending?.key === key) return;
    cancel();
    const now = Date.now();
    if (!force && failure?.key === key && now >= failure.at && now - failure.at < ttl) return;
    failure = null;
    let cached = cache.get(key);
    if (cached && now < cached.at) { cache.clear(); cached = null; }
    // 使用服务端提供的午夜边界，不依赖查看者所在时区或与服务端的时钟偏差。
    if (cached && now - cached.at >= cached.payload.next_midnight_ms - cached.payload.range_end) {
      cache.delete(key);
      cached = null;
    }
    if (!force && cached && now - cached.at < ttl) {
      if (data !== cached.payload) render(cached.payload);
      return;
    }
    if (!cached || cached.payload !== data) {
      data = null;
      results.hidden = true;
      gpu.disabled = true;
      status.textContent = '正在读取 GPU 历史采样…';
    }
    const controller = new AbortController();
    pending = {key, controller};
    try {
      const payload = await apiFetchJson(`/api/gpu-analysis/${encodeURIComponent(id)}?days=${days}`, {
        signal:controller.signal, timeoutMs:RANGE_REQUEST_TIMEOUT_MS, timeoutToast:false,
      });
      if (controller.signal.aborted || current !== ANALYSIS_ID || !root.isConnected) return;
      if (payload?.server_id !== id || payload.days !== days || !Array.isArray(payload.gpus)
          || payload.dates?.length !== days || payload.expected_slots?.length !== days * 24) {
        throw apiError('数据格式异常', 'INVALID_JSON');
      }
      render(payload);
      rememberRangeResponse(cache, key, payload);
      while (cache.size > 4) cache.delete(cache.keys().next().value);
    } catch (error) {
      if (controller.signal.aborted) return;
      failure = {key, at:Date.now()};
      cache.delete(key);
      unavailable('资源分析读取失败：' + error.message);
    } finally {
      if (pending?.controller === controller) pending = null;
    }
  }

  function render(payload) {
    // 跟随“今天”跨日；手动选择的历史日期只要仍在范围内就保留。
    if (data?.server_id !== payload.server_id || data?.days !== payload.days || !payload.dates.includes(date.value)
        || (focusPeriod && !payload.gpus.some(card => String(card.gpu_index) === gpu.value))) {
      focusPeriod = null;
    }
    const selectedDate = !focusPeriod && date.value === date.dataset.today ? payload.dates.at(-1) : date.value;
    date.dataset.today = payload.dates.at(-1);
    data = payload;
    const indices = data.gpus.map(card => [String(card.gpu_index), `GPU ${card.gpu_index}`]);
    options(gpu, [['', '全部 GPU'], ...indices], gpu.value);
    gpu.disabled = !indices.length;
    status.textContent = `${data.dates[0]} 至 ${data.dates.at(-1)} ${data.as_of} · 监控服务本地时间`;
    results.hidden = !indices.length;
    if (!indices.length) { status.textContent += ' · 该时段暂无 GPU 采样或已确认进程'; return; }
    options(date, [...data.dates].reverse().map(day => [day, day]), selectedDate);
    renderCharts();
  }

  function renderCharts() {
    const owners = new Set();
    for (const card of cards()) for (const day of card.tracks) for (const row of day) owners.add(row.user);
    options(user, [['', '全部用户'], ...[...owners].sort().map(id => [id, name(id)])], user.value);
    user.disabled = !owners.size;
    renderHeat();
    renderEfficiency();
    renderDaily();
  }

  function renderHeat() {
    const free = mode === 'free';
    const metric = free ? '可分配采样占比' : '平均利用率';
    const {cells, ranked} = analysisHours(data, cards(), mode);
    const total = field => cells.reduce((n, cell) => n + cell[field], 0);
    const count = total('count');
    const coverage = total('possible') ? total('slots') / total('possible') : 0;
    const extreme = item => ranked.length < 2 || ranked[0].value === ranked.at(-1).value
      ? '—' : `${hourLabel(item.hour)} · ${percent(item.value)}`;
    const facts = [[metric, percent(count && coverage >= 0.5 ? total('sum') / count : null)],
      ['有效采样覆盖率', percent(coverage * 100)],
      [free ? '可分配占比最高' : '高负载时段', extreme(ranked.at(-1))],
      [free ? '可分配占比最低' : '低负载时段', extreme(ranked[0])]];
    byId('facts').innerHTML = facts.map(([key, value]) => `<span>${key}<b>${value}</b></span>`).join('');
    const focused = document.activeElement?.dataset.anHour;
    let html = '<span>日期 / 时</span>' + Array.from({length:24}, (_, h) =>
      `<span class="${h % 3 ? 'an-minor-hour' : ''}">${String(h).padStart(2,'0')}</span>`).join('');
    cells.forEach((cell, i) => {
      const day = data.dates[Math.floor(i / 24)], h = i % 24;
      if (!h) html += `<button class="an-date-label" data-an-date="${esc(day)}">${esc(day.slice(5))}</button>`;
      if (!cell.expected) { html += '<span class="an-future"></span>'; return; }
      const color = cell.value == null ? 'an-missing' : 'an-l' + Math.min(4, Math.floor(cell.value / 20));
      const description = `${day} ${hourLabel(h)} · ${metric} ${percent(cell.value)} · 覆盖 ${percent(cell.coverage * 100)} · ${cell.count} 个有效样本`;
      html += `<button class="${color}" data-an-hour="${i}" tabindex="${i ? -1 : 0}" data-an-date="${esc(day)}" data-an-info="${esc(description)}" aria-label="${esc(description)}"></button>`;
    });
    byId('heat').innerHTML = html;
    selectButton('data-an-date', date.value);
    byId('inspect').textContent = '悬停或点选色块查看数值，点击可切换下方时间轴日期。';
    byId('quality').textContent = (free ? '仅统计有明确可分配状态的采样，升级前的旧记录不参与计算。' : '低利用率不代表可分配。')
      + ` 按当前 ${data.sample_interval_ms / 1000} 秒采样间隔估算覆盖率，覆盖率低于 50% 时显示斜纹。时段比较按每天同一小时汇总，不含尚未结束的小时。`;
    if (focused !== undefined) byId('heat').querySelector(`[data-an-hour="${focused}"]`)?.focus({preventScroll:true});
  }

  function renderLowLoadSummary(selected) {
    const box = byId('low-summary');
    box.hidden = rule === 'long_runs';
    if (box.hidden) return;
    let count = 0, duration = 0, affected = 0, available = 0;
    for (const {efficiency} of selected) {
      const summary = efficiency.low_load_summary;
      count += summary.count;
      duration += summary.duration_ms;
      if (summary.count) affected++;
      available += Number(efficiency.high_memory.sufficient) + Number(efficiency.low_compute.sufficient);
    }
    if (!available) {
      box.textContent = '低负载合计：两项规则均缺少连续有效采样，暂时无法统计。';
      return;
    }
    const partial = available < selected.length * 2 ? ' · 部分规则采样不足' : '';
    box.innerHTML = `<strong>低负载合计</strong><span>去重后 <b>${count}</b> 个时段</span>
      <span>累计 <b>${fmtDuration(duration)}</b></span><span>涉及 <b>${affected}</b> 张 GPU</span>
      <span class="an-summary-note">同卡重叠只计一次，跨卡分别累计${partial}</span>`;
  }

  function renderEfficiency() {
    const key = JSON.stringify([server.value, days, gpu.value, rule]);
    if (key !== scope) { scope = key; page = 0; }
    const long = rule === 'long_runs';
    const high = rule === 'high_memory';
    const selected = cards();
    renderLowLoadSummary(selected);
    const rules = data.efficiency_rules;
    const usePercent = high || rules.low_compute_memory_mode === 'percent';
    const rows = [];
    let insufficient = 0;
    for (const card of selected) {
      const group = card.efficiency[rule];
      if (!long && !group.sufficient) insufficient++;
      for (const item of long ? group : group.episodes) rows.push({index:card.gpu_index, item});
    }
    rows.sort((a, b) => b.item.last_seen - a.item.last_seen || a.index - b.index);
    const memoryLimit = high ? `${rules.high_memory_percent}%`
      : usePercent ? `${rules.low_compute_memory_percent}%` : `${rules.low_compute_memory_mib} MiB`;
    const utilLimit = high ? rules.high_memory_util_below : rules.low_compute_util_below;
    const criteria = long ? `单个已确认进程在所选窗口内的首末观测相隔至少 ${rules.long_run_hours} 小时`
      : `${usePercent ? '显存占用' : '已用显存'}超过 ${memoryLimit}，且整卡利用率低于 ${utilLimit}%，持续至少 ${rules.low_load_minutes} 分钟`;
    const evidence = insufficient ? ` · ${insufficient} 张卡连续采样不足` : '';
    const summary = insufficient === selected.length ? '' : ` · 本规则 ${rows.length} ${long ? '条进程记录' : '个时段'}`;
    byId('criteria').textContent = criteria + summary + evidence;
    byId('caution').textContent = long ? '运行时间长不代表资源浪费。每张卡分别计数，进程可能已结束。'
      : '同期进程仅供核对，整卡利用率不能归因于某个用户。推理服务等待请求或训练加载数据时也可能出现低负载。';
    const pages = Math.ceil(rows.length / pageSize);
    page = Math.max(0, Math.min(page, pages - 1));
    byId('paging').hidden = pages <= 1;
    byId('page').textContent = `${page + 1} / ${pages}`;
    byId('prev').disabled = !page;
    byId('next').disabled = page + 1 >= pages;
    const box = byId('findings');
    if (!rows.length) {
      let message = long ? `没有观测满 ${rules.long_run_hours} 小时的进程` : '在可判断的采样中未发现符合条件的时段';
      if (insufficient === selected.length) {
        message = `没有连续 ${rules.low_load_minutes} 分钟的有效采样，暂时无法判断。`;
        if (data.sample_interval_ms > rules.effective_gap_ms) {
          message += `当前采样间隔超过允许的 ${rules.effective_gap_ms / 1000} 秒。`;
        } else if (!usePercent) message += '旧记录未保存已用显存的 MiB 数，可切换到“高显存低负载”。';
      }
      box.innerHTML = `<div class="an-empty">${esc(message)}</div>`;
      return;
    }
    const visible = rows.slice(page * pageSize, (page + 1) * pageSize);
    box.innerHTML = visible.map(({index, item}) => {
      const start = item.start_label, end = item.end_label;
      const stop = start.slice(0,10) === end.slice(0,10) ? end.slice(11) : end.slice(5);
      const range = `${start.slice(5)} – ${stop}`;
      const proc = row => `${esc(name(row.user))} · PID ${Number(row.pid)}`;
      const others = long ? 0 : item.process_count - item.processes.length;
      const related = long ? proc(item) : item.processes.map(proc).join('，') || '无已确认进程';
      const memory = long ? (item.peak_process_mem === null ? '未知' : `${Number(item.peak_process_mem)} MiB`)
        : usePercent ? percent(item.min_memory) : `${Number(item.min_memory)} MiB`;
      return `<div class="an-finding">
        <div><strong>GPU ${Number(index)}</strong><span>${esc(range)}</span></div>
        <div><strong>${fmtDuration(item.duration_ms)}</strong><span>${long ? '观测时长' : `${Number(item.samples)} 次采样`}</span></div>
        <div><strong>${memory}</strong><span>${long ? '进程峰值显存' : '最低显存占用'}</span></div>
        ${long ? '' : `<div><strong>${percent(item.avg_utilization)}</strong><span>平均利用率</span></div>`}
        <div class="an-related"><strong>${related}${others ? ` 等 ${Number(item.process_count)} 条` : ''}</strong><span>${long ? '已确认进程' : '同期进程'}</span></div>
        <button type="button" class="hist-range" data-an-jump="${esc(start.slice(0,10))}" data-an-gpu="${Number(index)}"
          data-an-start="${Number(item.first_seen)}" data-an-end="${Number(item.last_seen)}" data-an-range="${esc(range)}"
          data-an-user="${long ? esc(item.user) : ''}">查看时间轴</button>
      </div>`;
    }).join('');
  }

  function renderProfile(rows) {
    const box = byId('profile');
    box.hidden = !user.value;
    if (box.hidden) return;
    const profiles = cards().flatMap(card => card.efficiency.profiles).filter(row => row.user === user.value);
    const visits = profiles.reduce((sum, row) => sum + row.task_count, 0);
    const memories = profiles.map(row => row.peak_process_mem).filter(n => n !== null);
    const latest = profiles.reduce((a, b) => a.last_seen > b.last_seen ? a : b);
    const hours = cardHours(rows.reduce((sum, row) => sum + (row.value || 0), 0));
    const facts = [['占用卡时', hours + ' h'], ['用过的 GPU', profiles.length + ' 张'], ['按卡进程数', visits],
      ['单进程峰值显存', memories.length ? Math.max(...memories) + ' MiB' : '未知'],
      ['最长单次观测', fmtDuration(Math.max(...profiles.map(row => row.longest_ms)))], ['最近使用', latest.last_label]];
    box.innerHTML = facts.map(([label, value]) => `<span>${label}<b>${esc(value)}</b></span>`).join('');
  }

  function renderDaily() {
    const selected = cards();
    const rows = data.dates.map((day, i) => {
      const tracks = selected.flatMap(card => card.tracks[i]).filter(row => !user.value || row.user === user.value);
      return {day, value:tracks.length ? tracks.reduce((ms, row) => ms + row.duration_ms, 0) : null};
    });
    renderProfile(rows);
    const peak = Math.max(1, ...rows.map(row => row.value));
    byId('days').innerHTML = '<div class="an-scroll"><div class="an-bars">' + rows.map(({day, value}) => {
      const text = value == null ? '—' : cardHours(value);
      return `<button data-an-date="${esc(day)}" aria-label="${esc(day)} ${value == null ? '无确认记录' : text + ' 卡时'}">
        <span class="an-column"><b>${text}</b><i style="height:${Math.round((value || 0) / peak * 92)}px"></i></span>
        <span>${esc(day.slice(5))}</span></button>`;
    }).join('') + '</div></div>';
    renderTracks();
  }

  function renderTracks() {
    const i = data.dates.indexOf(date.value);
    const length = data.day_lengths_ms[i];
    const focus = byId('focus');
    focus.hidden = !focusPeriod;
    let targetRow = '';
    if (focusPeriod) {
      const midnight = data.range_start + data.day_lengths_ms.slice(0, i).reduce((a, b) => a + b, 0);
      const left = (focusPeriod.start - midnight) / length * 100;
      const right = Math.min(100, (focusPeriod.end - midnight) / length * 100);
      byId('focus-label').textContent = `定位时段：${focusPeriod.range}`
        + (focusPeriod.end > midnight + length ? '（显示起始日）' : '');
      // 定位来自整卡采样，即使当天没有用户轨道也应绘制，不能计入用户卡时。
      targetRow = `<div class="an-row"><span>GPU ${Number(gpu.value)} · 定位时段</span>
        <div class="an-target-lane"><span class="an-band" style="left:min(${left}%,100% - 4px);width:${right - left}%"></span></div>
        <span>—</span></div>`;
    }
    selectButton('data-an-date', date.value);
    const bar = byId('days').querySelector('.active');
    if (bar) {
      const scroller = byId('days').querySelector('.an-scroll');
      const offset = bar.getBoundingClientRect().left - scroller.getBoundingClientRect().left;
      if (offset < 0 || offset + bar.offsetWidth > scroller.clientWidth) {
        scroller.scrollLeft += offset - (scroller.clientWidth - bar.offsetWidth) / 2;
      }
    }
    const axis = Array.from({length:9}, (_, n) => {
      const label = length === 86400000 ? clock(n * 3) : `${n * 12.5}%`;
      return `<span>${label}</span>`;
    }).join('');
    let rows = '';
    for (const card of cards()) for (const row of card.tracks[i]) {
      if (user.value && row.user !== user.value) continue;
      const label = `GPU ${card.gpu_index} · ${name(row.user)}`;
      const spans = row.spans.map(([start, stop, range]) => {
        const info = esc(`${label} · ${range}${start === stop ? '（单点观测）' : ''}`);
        return `<button data-an-info="${info}" aria-label="${info}" style="left:min(${start * 100 / length}%,100% - 2px);width:${(stop-start) * 100 / length}%"></button>`;
      }).join('');
      rows += `<div class="an-row"><span title="${esc(label)}">${esc(label)}</span><div class="an-lane">${spans}</div><span>${cardHours(row.duration_ms)} h</span></div>`;
    }
    const empty = '<div class="an-empty">该日期和筛选条件下暂无已确认进程</div>';
    byId('tracks').innerHTML = rows || targetRow ? `<div class="an-scroll"><div class="an-plot">
      <div class="an-row"><span>显卡 / 用户</span><div class="an-axis">${axis}</div><span>卡时</span></div>
      ${targetRow}${rows || empty}</div></div><div id="an-track-detail" aria-live="polite"></div>` : empty;
  }

  return {mount, load, reset, cancel};
})();
