// GPU selection and alerts use the same snapshot and the same per-node rules.
// No allocation requests or notification preferences are sent to a server.
function gpuMatches(nodes, filter, details = {}) {
  const matches = [];
  for (const [id, summary] of Object.entries(nodes)) {
    if ((filter.node && id !== filter.node) || !validGpuSample(summary)) continue;
    // A single-server detail request can finish one sample ahead of the fleet.
    // Never offer a previous allocation after that newer sample revoked it.
    const detail = details[id];
    const sameService = detail && detail.instance_id === summary.instance_id;
    if (sameService && detail.sample_seq >= summary.sample_seq && !validGpuSample(detail)) continue;
    const useDetail = sameService && detail.sample_seq > summary.sample_seq;
    const node = useDetail ? detail : summary;
    const candidates = [];
    for (const gpu of (useDetail ? node.gpus : node.gpus_brief) || []) {
      if (gpu.recommendation_state !== 'ready' || gpu.allocation_state !== 'free' || !gpu.free || gpu.stale
          || !gpu.processes_valid || !gpu.utilization_valid || !gpu.memory_valid
          || !Number.isFinite(gpu.utilization) || gpu.utilization < 0 || gpu.utilization > 100
          || !Number.isInteger(gpu.index) || gpu.index < 0 || !Number.isFinite(gpu.idle_seconds)
          || gpu.idle_seconds < filter.minutes * 60 || (filter.model && gpu.name !== filter.model)
          || gpuMemoryPercent(gpu) === null || !gpuTemperatureSafe(gpu)) continue;
      const available = gpu.memory_total - gpu.memory_used;
      if (available >= filter.gib * 1024) candidates.push({ ...gpu, available });
    }
    if (candidates.length < filter.count) continue;
    candidates.sort((a, b) => b.available - a.available || a.temperature - b.temperature
      || b.idle_seconds - a.idle_seconds || a.index - b.index);
    const cards = candidates.slice(0, filter.count).sort((a, b) => a.index - b.index);
    matches.push({ id, name: node.name || id, cards, minMemory: Math.min(...cards.map(g => g.available)),
      hottest: Math.max(...cards.map(g => g.temperature)), idle: Math.min(...cards.map(g => g.idle_seconds)) });
  }
  return matches.sort((a, b) => b.minMemory - a.minMemory || a.hottest - b.hottest
    || b.idle - a.idle || a.id.localeCompare(b.id));
}

function validGpuSample(node) {
  return node.status === 'online' && node.gpu_inventory_valid && Number.isSafeInteger(node.sample_seq)
    && Number.isFinite(node._clientReceivedAt) && Number.isFinite(node.stale_after_seconds)
    && node.stale_after_seconds > 0 && Number.isFinite(node.sample_age_seconds)
    && node.sample_age_seconds >= 0 && !clientDataIsStale(node);
}

// Do not repeat a notification while the condition remains true. A new match
// inside the cooldown is delivered after it expires only if still confirmed.
function gpuAlertDue(watch, matched, now) {
  if (!matched) watch.announced = false;
  if (!matched || watch.announced || now < watch.nextAllowed) return false;
  watch.announced = true;
  watch.nextAllowed = now + 5 * 60 * 1000;
  return true;
}

window.gpuAdvisor = (() => {
  let form, node, model, count, memory, minutes, mode, toggle, status, filters;
  let testButton, delivery, lastNotification;
  let onceCompleted = false;
  let watch = null, backgroundTimer = null, backgroundRequest = null;
  let lastResult = '';
  const byId = id => document.getElementById(id);
  const shortName = name => String(name || '').replace(/^NVIDIA\s+/, '');
  const indices = group => group.cards.map(g => g.index).join(',');
  const freeMemory = mib => (Math.floor(mib / 1024 * 10) / 10).toFixed(1) + ' GiB';
  const matches = filter => gpuMatches(servers, filter, cache);

  function init() {
    // Keep the actual form across incremental dashboard rebuilds and tab switches.
    form = byId('gpu-advisor-template')?.content?.firstElementChild;
    if (!form) return;
    const field = id => form.querySelector('#advisor-' + id);
    node = field('node'); model = field('model'); count = field('count-input');
    memory = field('memory'); minutes = field('idle'); mode = field('mode');
    toggle = field('toggle'); status = field('status'); filters = field('filters');
    testButton = field('test'); delivery = field('delivery');
    filters.addEventListener('input', render);
    mode.addEventListener('change', () => { onceCompleted = false; updateControls(); });
    testButton?.addEventListener('click', () => sendDesktop('这是测试通知，不会改变 GPU 订阅。', true));
    window.addEventListener('focus', updateControls);
    form.addEventListener('submit', onSubmit);
    updateControls();
  }

  function readFilter() {
    if (![count, memory, minutes].every(input => input.validity.valid && Number.isFinite(input.valueAsNumber))) return null;
    return { node: node.value, model: model.value, count: count.valueAsNumber,
      gib: memory.valueAsNumber, minutes: minutes.valueAsNumber };
  }

  function updateOptions(select, options) {
    // Never silently broaden a rule when the chosen node or model disappears.
    const chosen = select.value;
    if (chosen && !options.has(chosen)) options.set(chosen, chosen + '（暂无数据）');
    const key = JSON.stringify([...options]);
    if (select.dataset.options === key) return;
    select.dataset.options = key;
    select.replaceChildren(select.options[0], ...Array.from(options, ([value, label]) => new Option(label, value)));
    select.value = chosen;
  }

  function mount() {
    if (!form) return;
    const slot = byId('advisor-slot');
    if (!slot) return;
    if (form.parentNode !== slot) slot.append(form);
    updateOptions(node, new Map(Object.entries(servers).map(([id, s]) => [id, s.name || id])));
    const names = Object.values(servers).flatMap(s => (s.gpus_brief || []).map(g => g.name)).filter(Boolean);
    updateOptions(model, new Map([...new Set(names)].sort().map(name => [name, shortName(name)])));
    render();
  }

  function render() {
    if (!form?.isConnected) return;
    const filter = readFilter();
    const groups = filter ? matches(filter) : [];
    setText('advisor-count', filter ? `${groups.length} 台匹配` : '请检查条件');
    let html = '';
    if (groups.length) {
      html = groups.map((group, i) => {
        const command = `CUDA_VISIBLE_DEVICES=${indices(group)}`;
        const cards = group.cards.map(g => `<span><b>GPU ${g.index}</b> ${esc(shortName(g.name))} · ${freeMemory(g.available)} 可用 · ${esc(g.temperature)}°C · 空闲 ${Math.floor(g.idle_seconds / 60)} 分钟</span>`).join('');
        return `<div class="advisor-result"><strong>${i ? '备选' : '首选'} · ${esc(group.name)}</strong>
          <div class="advisor-cards">${cards}</div>
          <button type="button" class="cuda-copy-btn" data-advisor-node="${esc(group.id)}" data-copy="${command}" data-copy-label="${esc(group.name)} · ${command}">复制 ${command}</button></div>`;
      }).join('');
    } else {
      html = `<p class="advisor-empty">${filter ? `暂无匹配。每张卡都要满足条件，温度未知或超过 ${GPU_TEMP_THRESHOLD}°C 的卡不参与推荐。` : '卡数和分钟数应为正整数，显存最低为 0，最多保留一位小数。'}</p>`;
    }
    if (lastResult !== html) { byId('advisor-results').innerHTML = html; lastResult = html; }
  }

  function desktopPermission() {
    return window.isSecureContext && window.Notification ? window.Notification.permission : 'unsupported';
  }

  function updateControls() {
    if (!form) return;
    const permission = desktopPermission();
    if (watch && !watch.requesting && permission !== 'granted') {
      const reason = permission === 'denied'
        ? '桌面通知权限已撤销，桌面提醒已停止。请重新允许通知后再开启。'
        : '桌面通知不可用，桌面提醒已停止。';
      stopWatch(reason, true);
      return;
    }
    mode.disabled = filters.disabled = Boolean(watch);
    if (testButton) testButton.hidden = permission !== 'granted';
    toggle.disabled = !watch && (!autoRefresh || permission === 'denied' || permission === 'unsupported');
    toggle.textContent = watch ? '取消提醒' : '开启桌面提醒';
    toggle.classList.toggle('watching', Boolean(watch));
    const frequency = mode.value === 'repeat' ? '条件先不满足、再满足时提醒，至少间隔 5 分钟。' : '满足条件后自动停止。';
    if (permission === 'unsupported') status.textContent = '当前页面不支持桌面通知，仍可手动选卡。';
    else if (permission === 'denied') status.textContent = '桌面通知已被阻止，请在浏览器的站点设置中允许通知。';
    else if (!autoRefresh) status.textContent = '刷新已暂停，恢复后才能检查条件。';
    else if (onceCompleted) status.textContent = '单次提醒已结束。如需继续监测，请选择「持续提醒」并重新开启。';
    else if (!watch) status.textContent = `仅本标签页有效，刷新或关闭后失效。${frequency}`;
    else if (watch.requesting) status.textContent = '等待桌面通知授权…';
    else status.textContent = `正在监测 · 桌面提醒。${frequency}`;
  }

  function deliveryStatus(message = '', failed = false) {
    if (!delivery) return;
    delivery.textContent = message;
    delivery.classList.toggle('failed', failed);
  }

  function sendDesktop(text, test = false, onFailure = null) {
    lastNotification = null;
    const failed = () => {
      deliveryStatus(`${test ? '测试通知发送失败' : '本次桌面通知发送失败'}，请检查浏览器的通知权限。`, true);
      if (onFailure) onFailure();
      updateControls();
    };
    try {
      if (desktopPermission() !== 'granted') return failed();
      // Each eligible alert is a new event. A shared tag can silently replace
      // the last notification; deduplication already happens in gpuAlertDue.
      const notification = new window.Notification(test ? 'GPU 桌面通知测试' : 'GPU 空闲提醒', { body: text });
      lastNotification = notification;
      notification.onclick = () => { window.focus(); notification.close(); };
      notification.onerror = () => { if (lastNotification === notification) failed(); };
      deliveryStatus(test ? '已请求浏览器发送测试通知。若未弹出，请检查系统通知横幅和勿扰设置。' : '');
    } catch (_) {
      // Keep the subscription's preference: retry at the next eligible event.
      failed();
    }
  }

  function stopWatch(message = '', failed = false) {
    watch = null;
    if (message) deliveryStatus(message, failed);
    else deliveryStatus();
    updateControls();
    syncBackground();
  }

  function cancel() {
    stopWatch();
  }

  async function onSubmit(event) {
    event.preventDefault();
    if (watch) { cancel(); return; }
    const filter = readFilter();
    if (!filter || !autoRefresh) return;
    onceCompleted = false;
    lastNotification = null;
    deliveryStatus();
    const rule = { filter, once: mode.value === 'once', nextAllowed: 0, requesting: true };
    watch = rule;
    updateControls();
    let permission = desktopPermission();
    if (permission === 'default') {
      try { permission = await window.Notification.requestPermission(); }
      catch (_) { permission = 'error'; }
    }
    if (watch !== rule) return;
    if (permission !== 'granted') {
      const message = permission === 'denied'
        ? '桌面通知权限已被阻止，未开启桌面提醒。请在浏览器站点设置中允许通知。'
        : '未获得桌面通知权限，未开启桌面提醒。';
      stopWatch(message, true);
      return;
    }
    rule.requesting = false;
    rule.started = freshnessClock();
    updateControls();
    syncBackground();
  }

  function observe(startedAt) {
    if (!watch || watch.requesting || !autoRefresh || startedAt < watch.started) return;
    const permission = desktopPermission();
    if (permission !== 'granted') {
      stopWatch(permission === 'denied'
        ? '桌面通知权限已撤销，桌面提醒已停止。请重新允许通知后再开启。'
        : '桌面通知不可用，桌面提醒已停止。', true);
      return;
    }
    const best = matches(watch.filter)[0];
    if (!gpuAlertDue(watch, Boolean(best), freshnessClock())) return;
    const text = `${best.name} · GPU ${indices(best)} 满足条件，每卡至少 ${freeMemory(best.minMemory)} 可用，已空闲 ${Math.floor(best.idle / 60)} 分钟`;
    const once = watch.once;
    if (once) {
      onceCompleted = true;
      cancel();
    }
    sendDesktop(text, false, once
      ? () => deliveryStatus('单次桌面提醒发送失败，订阅已结束，请重新开启。', true)
      : null);
  }

  // Ordinary polling stays suspended in hidden tabs. Only an explicit alert
  // keeps a low-frequency summary read alive, never a probe or a history read.
  function syncBackground() {
    clearTimeout(backgroundTimer);
    if (backgroundRequest) backgroundRequest.abort();
    backgroundRequest = null;
    if (!watch || watch.requesting || !document.hidden || !autoRefresh) return;
    backgroundTimer = setTimeout(async () => {
      const controller = new AbortController();
      backgroundRequest = controller;
      try { await refreshServerSummary({ signal: controller.signal, timeoutToast: false }); }
      catch (_) { /* No observations on failure. Retry on the next tick. */ }
      finally {
        if (backgroundRequest === controller) { backgroundRequest = null; syncBackground(); }
      }
    }, 15000);
  }

  function canCopy(button) {
    const filter = readFilter();
    return filter && matches(filter).some(group => group.id === button.dataset.advisorNode
      && button.dataset.copy === `CUDA_VISIBLE_DEVICES=${indices(group)}`);
  }

  return { init, mount, render, observe, canCopy, syncBackground, updateControls };
})();
