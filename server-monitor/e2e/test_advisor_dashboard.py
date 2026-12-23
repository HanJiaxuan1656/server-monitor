"""End-to-end GPU recommendations and notifications on synthetic nodes only."""
import time

from playwright.sync_api import expect


def setup_cards(live, node, *cards):
    monitor = live.monitor
    with monitor.cache_lock:
        data = monitor.server_cache[node]
        base = monitor.server_cache['node-a']['gpus'][0]
        data['gpus'] = [dict(base, **card) for card in cards]
        monitor._last_success_mono[node] = time.monotonic()


def start(page, live):
    page.goto(live.url)
    expect(page.locator('#gpu-advisor')).to_be_visible()
    page.wait_for_function('() => !isFetching')


def install_notifications(page, permission='granted'):
    page.add_init_script('''
        window.notices = [];
        window.Notification = class {
          static permission = 'default';
          static async requestPermission() { return this.permission = '%s'; }
          constructor(title, options) {
            if (window.failNextNotice) {
              window.failNextNotice = false;
              throw new Error('simulated transient failure');
            }
            // Model replacement of an outstanding same-tag notification.
            const index = window.notices.findIndex(n => options.tag && n.tag === options.tag);
            Object.assign(this, {title, ...options});
            if (index < 0) window.notices.push(this);
            else window.notices[index] = this;
          }
        };
    ''' % permission)


def test_hottest_and_unknown_cards_remain_free_but_are_not_offered(page, live_server):
    setup_cards(live_server, 'node-a', {'index': 0, 'idle_seconds': 240, 'temperature': 81},
                {'index': 1, 'idle_seconds': 240, 'temperature': None})
    start(page, live_server)
    expect(page.locator('#fl-gpu-free')).to_have_text('2')
    expect(page.locator('#fl-free-pool')).to_contain_text('高温空闲')
    expect(page.locator('#fl-free-pool')).to_contain_text('温度未知')
    expect(page.locator('#advisor-count')).to_have_text('0 台匹配')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)
    page.locator('[data-sid="node-a"]').click()
    expect(page.locator('#gpu-idle-0')).to_contain_text('高温空闲')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)


def test_filter_same_node_ranking_copy_and_preserve_inputs(page, live_server):
    setup_cards(live_server, 'node-a', {'index': 0, 'temperature': 50, 'idle_seconds': 180},
                {'index': 1, 'temperature': 35, 'idle_seconds': 180},
                {'index': 3, 'temperature': 35, 'idle_seconds': 240},
                {'index': 4, 'temperature': 35, 'idle_seconds': 60, 'name': 'A100'})
    setup_cards(live_server, 'node-b', {'index': 0, 'temperature': 30, 'idle_seconds': 360})
    start(page, live_server)
    results = page.locator('#advisor-results')
    expect(results.locator('strong').first).to_have_text('首选 · node-b')
    page.locator('#advisor-count-input').fill('2')
    page.locator('#advisor-idle').fill('3')
    page.locator('#advisor-memory').fill('24')
    page.locator('#advisor-model').select_option('NVIDIA Test GPU')
    expect(results.locator('button')).to_have_attribute('data-copy', 'CUDA_VISIBLE_DEVICES=1,3')
    expect(results).not_to_contain_text('node-b')
    page.evaluate('''() => { Object.defineProperty(navigator, 'clipboard', {configurable:true,
        value:{writeText:async t => { window.copied = t; }}}); }''')
    results.locator('button').click()
    assert page.evaluate('() => window.copied') == 'CUDA_VISIBLE_DEVICES=1,3'
    page.locator('#advisor-node').select_option('node-b')
    expect(results).to_contain_text('暂无匹配')
    page.locator('#advisor-node').select_option('')
    page.locator('#advisor-memory').fill('24.1')
    expect(results).to_contain_text('暂无匹配')
    page.locator('#advisor-memory').fill('24')
    page.locator('#advisor-count-input').fill('4')
    expect(results).to_contain_text('暂无匹配')
    page.locator('#advisor-count-input').fill('2')
    page.locator('[data-sid="node-a"]').click()
    expect(page.locator('#gpu-idle-0')).to_contain_text('可推荐')
    page.locator('[data-sid="__overview__"]').click()
    expect(page.locator('#advisor-idle')).to_have_value('3')
    expect(results.locator('button')).to_have_attribute('data-copy', 'CUDA_VISIBLE_DEVICES=1,3')
    page.locator('#toggleRefreshBtn').click()
    page.evaluate('''() => { servers['node-a']._clientReceivedAt -= 46000; refreshClientFreshness(); }''')
    expect(results.locator('button')).to_have_count(0)


def test_once_notification_only_for_subsequent_confirmed_match(page, live_server):
    install_notifications(page)
    start(page, live_server)
    expect(page.locator('#advisor-desktop')).to_have_count(0)
    page.get_by_role('button', name='开启桌面提醒').click()
    expect(page.locator('#advisor-status')).to_contain_text('正在监测')
    expect(page.locator('#advisor-node')).to_be_disabled()
    setup_cards(live_server, 'node-a', {'idle_seconds': 59})
    page.evaluate('() => fetchAll()')
    assert page.evaluate('() => notices.length') == 0
    setup_cards(live_server, 'node-a', {'idle_seconds': 60})
    live_server.monitor._last_success_mono['node-a'] -= 50
    page.evaluate('() => fetchAll()')
    assert page.evaluate('() => notices.length') == 0
    setup_cards(live_server, 'node-a', {'idle_seconds': 60})
    page.evaluate('() => fetchAll()')
    expect(page.locator('#advisor-toggle')).to_have_text('开启桌面提醒')
    assert 'node-a · GPU 0' in page.evaluate('() => notices[0].body')
    expect(page.locator('#gpu-notice, #toast.show')).to_have_count(0)
    expect(page.locator('#advisor-node')).to_be_enabled()
    page.evaluate('() => fetchAll()')
    assert len(page.evaluate('() => notices')) == 1


def test_rearming_once_does_not_replace_previous_desktop_notification(page, live_server):
    install_notifications(page)
    setup_cards(live_server, 'node-a', {'idle_seconds': 120})
    start(page, live_server)
    for n in (1, 2):
        page.locator('#advisor-toggle').click()
        page.evaluate('() => fetchAll()')
        expect(page.locator('#advisor-toggle')).to_have_text('开启桌面提醒')
        assert page.evaluate('() => notices.length') == n
    expect(page.locator('#advisor-status')).to_contain_text('已结束')
    page.evaluate('() => notices[1].onerror()')
    expect(page.locator('#advisor-delivery')).to_contain_text('单次桌面提醒发送失败，订阅已结束，请重新开启')
    expect(page.locator('#gpu-notice, #toast.show')).to_have_count(0)


def test_desktop_test_is_independent_and_ignores_late_errors(page, live_server):
    install_notifications(page)
    start(page, live_server)
    page.locator('#advisor-toggle').click()
    expect(page.locator('#advisor-status')).to_contain_text('正在监测')
    page.locator('#advisor-test').click()
    page.locator('#advisor-test').click()
    assert page.evaluate('() => notices.map(n => n.title)') == ['GPU 桌面通知测试'] * 2
    expect(page.locator('#gpu-notice, #toast.show')).to_have_count(0)
    expect(page.locator('#advisor-toggle')).to_have_text('取消提醒')
    setup_cards(live_server, 'node-a', {'idle_seconds': 120})
    page.evaluate('() => fetchAll()')
    expect(page.locator('#advisor-status')).to_contain_text('已结束')
    assert page.evaluate('() => notices[2].title') == 'GPU 空闲提醒'
    page.evaluate('() => notices[1].onerror()')
    expect(page.locator('#advisor-delivery')).to_be_empty()


def test_repeat_retries_desktop_after_transient_failure_and_cooldown(page, live_server):
    install_notifications(page)
    start(page, live_server)
    page.locator('#advisor-mode').select_option('repeat')
    page.locator('#advisor-toggle').click()
    expect(page.locator('#advisor-status')).to_contain_text('正在监测')
    # Exercise the real summary path but advance only the browser's monotonic clock.
    page.evaluate('''() => {
        window.failNextNotice = true;
        window.tick = performance.now() + 10;
        freshnessClock = () => window.tick;
    }''')
    setup_cards(live_server, 'node-a', {'idle_seconds': 120})
    page.evaluate('() => fetchAll()')
    expect(page.locator('#advisor-delivery')).to_contain_text('本次桌面通知发送失败')
    expect(page.locator('#gpu-notice, #toast.show')).to_have_count(0)
    setup_cards(live_server, 'node-a', {'idle_seconds': 0})
    page.evaluate('() => fetchAll()')
    page.evaluate('() => { window.tick += 299999; }')
    setup_cards(live_server, 'node-a', {'idle_seconds': 120})
    page.evaluate('() => fetchAll()')
    assert page.evaluate('() => notices.length') == 0
    page.evaluate('() => { window.tick += 1; return fetchAll(); }')
    expect(page.locator('#advisor-delivery')).to_be_empty()
    assert page.evaluate('() => notices.length') == 1
    page.evaluate('() => fetchAll()')
    assert page.evaluate('() => notices.length') == 1


def test_denied_permission_never_starts_a_page_only_subscription(page, live_server):
    install_notifications(page, 'denied')
    start(page, live_server)
    page.locator('#advisor-mode').select_option('repeat')
    page.locator('#advisor-toggle').click()
    expect(page.locator('#advisor-status')).to_contain_text('桌面通知已被阻止')
    expect(page.locator('#advisor-toggle')).to_be_disabled()
    expect(page.locator('#advisor-mode')).to_be_enabled()
    setup_cards(live_server, 'node-a', {'idle_seconds': 60})
    page.evaluate('() => fetchAll()')
    expect(page.locator('#advisor-count')).to_have_text('1 台匹配')
    expect(page.locator('#gpu-notice, #toast.show')).to_have_count(0)
    assert page.evaluate('() => notices.length') == 0


def test_dismissed_permission_can_be_retried_and_revocation_stops_watch(page, live_server):
    install_notifications(page, 'default')
    start(page, live_server)
    page.locator('#advisor-toggle').click()
    expect(page.locator('#advisor-delivery')).to_contain_text('未开启桌面提醒')
    expect(page.locator('#advisor-toggle')).to_be_enabled()
    page.evaluate("() => { Notification.permission = 'granted'; }")
    page.locator('#advisor-mode').select_option('repeat')
    page.locator('#advisor-toggle').click()
    expect(page.locator('#advisor-toggle')).to_have_text('取消提醒')
    page.evaluate("() => { Notification.permission = 'denied'; }")
    page.evaluate('() => fetchAll()')
    expect(page.locator('#advisor-delivery')).to_contain_text('桌面通知权限已撤销')
    expect(page.locator('#advisor-toggle')).to_be_disabled()
    expect(page.locator('#advisor-node')).to_be_enabled()
    expect(page.locator('#advisor-test')).to_be_hidden()


def test_repeat_pause_and_cancel(page, live_server):
    install_notifications(page)
    start(page, live_server)
    page.locator('#advisor-mode').select_option('repeat')
    page.locator('#advisor-toggle').click()
    page.locator('#toggleRefreshBtn').click()
    setup_cards(live_server, 'node-a', {'idle_seconds': 60})
    page.evaluate('() => fetchAll()')
    assert page.evaluate('() => notices.length') == 0
    page.locator('#toggleRefreshBtn').click()
    page.wait_for_function('() => notices.length === 1')
    page.evaluate('() => fetchAll()')
    expect(page.locator('#gpu-notice, #toast.show')).to_have_count(0)
    page.locator('#advisor-toggle').click()
    expect(page.locator('#advisor-mode')).to_be_enabled()
    assert page.evaluate('() => notices.length') == 1


def test_manual_cancel_clears_previous_delivery_error(page, live_server):
    install_notifications(page)
    start(page, live_server)
    page.locator('#advisor-mode').select_option('repeat')
    page.locator('#advisor-toggle').click()
    page.evaluate('() => { window.failNextNotice = true; }')
    setup_cards(live_server, 'node-a', {'idle_seconds': 60})
    page.evaluate('() => fetchAll()')
    expect(page.locator('#advisor-delivery')).to_contain_text('本次桌面通知发送失败')
    page.get_by_role('button', name='取消提醒').click()
    expect(page.locator('#advisor-delivery')).to_be_empty()
    expect(page.locator('#advisor-toggle')).to_have_text('开启桌面提醒')


def test_hidden_watch_polls_only_summary_and_stops_after_once(page, live_server):
    page.clock.install()
    install_notifications(page)
    start(page, live_server)
    page.locator('#advisor-toggle').click()
    expect(page.locator('#advisor-status')).to_contain_text('正在监测')
    page.evaluate('''() => {
      Object.defineProperty(document, 'hidden', {configurable:true, get:() => true});
      document.dispatchEvent(new Event('visibilitychange'));
    }''')
    requests = []
    page.on('request', lambda r: requests.append(r.url))
    setup_cards(live_server, 'node-a', {'idle_seconds': 180})
    page.clock.fast_forward(16000)
    page.wait_for_function('() => notices.length === 1')
    page.clock.fast_forward(60000)
    assert requests == [live_server.url + '/api/servers']


def test_single_node_layout_and_validation(page, live_server):
    install_notifications(page)
    live_server.monitor.SERVERS.pop('node-b')
    setup_cards(live_server, 'node-a', {'idle_seconds': 180})
    page.set_viewport_size({'width': 390, 'height': 844})
    start(page, live_server)
    expect(page.locator('#advisor-count')).to_have_text('1 台匹配')
    assert page.locator('#gpu-advisor').evaluate('el => el.scrollWidth <= el.clientWidth')
    page.locator('#advisor-count-input').fill('0')
    expect(page.locator('#advisor-count')).to_have_text('请检查条件')
    expect(page.locator('#advisor-results button')).to_have_count(0)
    page.locator('#advisor-toggle').click()
    expect(page.locator('#advisor-node')).to_be_enabled()
