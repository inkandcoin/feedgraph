// @ts-check
/* FeedGraph · 多语言引擎与词典注册表
   新增语言只需调用 window.FGI18N.register(code, { name, native }, dict)，
   语言切换器会自动列出所有已注册语言。 */
(function () {
  const LANG_KEY = 'fg_lang';
  const DEFAULT_LANG = 'zh-CN';

  /** @type {Record<string, { name: string, native: string, dict: Record<string, string> }>} */
  const LOCALES = {};

  /**
   * 注册或合并一个语言包。
   * @param {string} code
   * @param {{ name: string, native?: string }} meta
   * @param {Record<string, string>} dict
   */
  function register(code, meta, dict) {
    const prev = LOCALES[code];
    LOCALES[code] = {
      name: meta.name || code,
      native: meta.native || meta.name || code,
      dict: Object.assign({}, prev ? prev.dict : {}, dict || {}),
    };
  }

  /** @param {string} raw @returns {string} */
  function resolveCode(raw) {
    if (!raw) return DEFAULT_LANG;
    if (LOCALES[raw]) return raw;
    const low = raw.toLowerCase();
    if (low.startsWith('zh')) return LOCALES['zh-CN'] ? 'zh-CN' : DEFAULT_LANG;
    const prefix = low.split('-')[0];
    const hit = Object.keys(LOCALES).find(k => k.toLowerCase() === low || k.toLowerCase().split('-')[0] === prefix);
    return hit || DEFAULT_LANG;
  }

  /** @returns {string} */
  function getLang() {
    try {
      const saved = localStorage.getItem(LANG_KEY);
      if (saved && LOCALES[saved]) return saved;
    } catch (_) {}
    if (typeof navigator !== 'undefined' && navigator.language) {
      return resolveCode(navigator.language);
    }
    return DEFAULT_LANG;
  }

  /**
   * 翻译键；找不到时回落默认语言或 key 本身。
   * @param {string} key
   * @param {Record<string, string | number>} [vars]
   * @returns {string}
   */
  function t(key, vars) {
    const lang = getLang();
    const cur = LOCALES[lang] && LOCALES[lang].dict;
    const def = LOCALES[DEFAULT_LANG] && LOCALES[DEFAULT_LANG].dict;
    let s = (cur && cur[key] !== undefined) ? cur[key]
      : ((def && def[key] !== undefined) ? def[key] : key);
    if (vars) {
      s = s.replace(/\{(\w+)\}/g, (_, k) => (vars[k] !== undefined ? String(vars[k]) : `{${k}}`));
    }
    return s;
  }

  /** @param {ParentNode} [root] */
  function apply(root) {
    const scope = root || document;
    const lang = getLang();
    if (scope === document && document.documentElement) {
      document.documentElement.lang = lang;
      const pageTitleKey = document.body && document.body.dataset.i18nTitle;
      if (pageTitleKey) document.title = t(pageTitleKey);
    }
    scope.querySelectorAll('[data-i18n]').forEach(el => {
      const key = el.getAttribute('data-i18n');
      if (!key) return;
      let vars;
      const rawVars = el.getAttribute('data-i18n-vars');
      if (rawVars) {
        try { vars = JSON.parse(rawVars); } catch (_) {}
      }
      el.textContent = t(key, vars);
    });
    scope.querySelectorAll('[data-i18n-html]').forEach(el => {
      const key = el.getAttribute('data-i18n-html');
      if (key) el.innerHTML = t(key);
    });
    scope.querySelectorAll('[data-i18n-placeholder]').forEach(el => {
      const key = el.getAttribute('data-i18n-placeholder');
      if (key && 'placeholder' in el) /** @type {HTMLInputElement} */ (el).placeholder = t(key);
    });
    scope.querySelectorAll('[data-i18n-title]').forEach(el => {
      const key = el.getAttribute('data-i18n-title');
      if (key) /** @type {HTMLElement} */ (el).title = t(key);
    });
    scope.querySelectorAll('[data-i18n-aria]').forEach(el => {
      const key = el.getAttribute('data-i18n-aria');
      if (key) el.setAttribute('aria-label', t(key));
    });
    scope.querySelectorAll('[data-fg-lang]').forEach(sel => {
      if (sel instanceof HTMLSelectElement) sel.value = lang;
    });
  }

  /** @param {string} code */
  function setLang(code) {
    const next = resolveCode(code);
    try { localStorage.setItem(LANG_KEY, next); } catch (_) {}
    apply(document);
    if (typeof document !== 'undefined') {
      document.dispatchEvent(new CustomEvent('fg:langchange', { detail: { lang: next } }));
    }
  }

  /** @returns {Array<{ code: string, name: string, native: string }>} */
  function locales() {
    return Object.keys(LOCALES).map(code => ({
      code,
      name: LOCALES[code].name,
      native: LOCALES[code].native,
    }));
  }

  /* ========================================================================
     内置语言包：zh-CN（默认）与 en
     ======================================================================== */
  register('zh-CN', { name: 'Chinese (Simplified)', native: '简体中文' }, {
    'nav.graphs': '首页',
    'nav.feeds': '订阅',
    'nav.settings': '设置',
    'nav.lang_label': '切换语言',
    'theme.to_light': '切换到亮色模式',
    'theme.to_dark': '切换到暗色模式',
    'common.save': '保存',
    'common.cancel': '取消',
    'common.ok': '确定',
    'common.delete': '删除',
    'common.loading': '读取中…',
    'common.failed': '失败',
    'common.saved': '已保存',
    'common.copied': '已复制',
    'common.copy_failed': '复制失败，请手动选中',
    'common.never': '从未',
    'common.just_now': '刚刚',
    'common.mins_ago': '{n} 分钟前',
    'common.hours_ago': '{n} 小时前',

    'title.graphs': 'FeedGraph',
    'title.feeds': 'FeedGraph · 订阅',
    'title.settings': 'FeedGraph · 设置',
    'title.canvas': 'FeedGraph · 画布',
    'title.login': 'FeedGraph · 登录',

    'login.headline': '一条 feed 进，<br>一份<em>中文日报</em>出。',
    'login.lede': '把外文 RSS 抓下来、取全文、翻成中文、按天压成一条，产出一条能订阅的 Atom。图里的每个节点本身也是一个订阅地址，所以调试和细分订阅不用为了看一眼再跑一遍。',
    'login.step1.k': '源', 'login.step1.v': '一个 URL，或一份几十条的清单',
    'login.step2.k': '筛', 'login.step2.v': '时效、长度、值不值得整篇译',
    'login.step3.k': '读', 'login.step3.v': 'feed 只给摘要时，打开文章页取回正文',
    'login.step4.k': '译', 'login.step4.v': '逐块翻译，原文一个字不改',
    'login.step5.k': '合', 'login.step5.v': '按周期把 N 条压成一条日报',
    'login.step6.k': '发', 'login.step6.v': 'Atom + JSON Feed + 能直接读的页面',
    'login.foot': '自托管 · 引擎零第三方依赖 · 原文是真相，产物随时能重算',
    'login.title': '登录',
    'login.user': '用户名',
    'login.password': '口令',
    'login.submit': '登录',
    'login.help_summary': '进不去？',
    'login.help_body': '在这台机器的终端里跑 <code>feedgraph user set &lt;名字&gt;</code> 重设口令。在设置好用户之前，FeedGraph 只允许本机直连访问。',

    'graphs.heading': '图',
    'graphs.new_btn': '+ 新建图',
    'graphs.new_name': '图名称（例如：每周精选）',
    'graphs.new_id': 'id（可留空，如 weekly）',
    'graphs.create_open': '创建并打开',
    'graphs.empty': '还没有图。点上面的「+ 新建图」开始。',
    'graphs.badge_current': '当前',
    'graphs.badge_running': '运行中',
    'graphs.badge_paused': '已暂停',
    'graphs.meta': '{nodes} 个节点 · {srcs} 个源',
    'graphs.open_canvas': '打开画布',
    'graphs.subs': '订阅',
    'graphs.rhythm': '运行周期',
    'graphs.pause': '暂停',
    'graphs.resume': '继续',
    'graphs.need_name': '写个名字',
    'graphs.created': '已创建',
    'graphs.invalid_rhythm': '这组设置不成立',
    'graphs.mode.off': '不自动运行',
    'graphs.mode.minute': '按分钟',
    'graphs.mode.hour': '按小时',
    'graphs.mode.day': '每天',
    'graphs.mode.week': '每周',
    'graphs.mode.month': '每月',
    'graphs.mode.raw': '自定义',
    'graphs.never_run': '还没跑过',
    'graphs.last_run': '上次 {when}',
    'graphs.ok': '成功',
    'graphs.err': '失败',
    'graphs.unrecorded': '结果未记录',
    'graphs.src_delta': '源 +{n}',
    'graphs.out_delta': '出 +{n}',
    'graphs.out_mod': '（改 {n}）',
    'graphs.unit_min': '{n} 分钟',
    'graphs.unit_hour': '{n} 小时',
    'graphs.unit_m': '{n} 分',
    'graphs.unit_day': '{n} 号',
    'graphs.next_prefix': '下次 ',
    'graphs.preview_fail': '预览失败',

    'feeds.heading': '订阅',
    'feeds.no_token': '还没有订阅令牌。阅读器要它才能订阅，<a href="/settings">去设置生成</a>——生成后会自动存进这个浏览器，下面的复制按钮就会带上。',
    'feeds.copy_atom': '复制 Atom',
    'feeds.copy_json': '复制 JSON',
    'feeds.meta': '{count} 条 · 最近 {date}',
    'feeds.empty_run': '发布节点还没跑过。到画布上点一次「运行」。',
    'feeds.empty_sink': '还没有正式发布的 feed。在画布上加一个 <code>sink.rss</code> 节点，把想发布的产物接进去。',

    'settings.heading': '设置',
    'settings.logout': '退出登录',
    'settings.ep_title': '模型端点',
    'settings.ep_add': '+ 添加端点',
    'settings.mt_title': '翻译端点',
    'settings.mt_add': '+ 添加翻译端点',
    'settings.mt_none': '尚未配置翻译端点（使用免费引擎如 Edge / Google 时无需配置；使用 DeepL / DeepLX 时在此添加）。',
    'settings.mt_engine': '引擎',
    'settings.mt_url': 'API URL（DeepL 官方留空；DeepLX 填完整接口地址）',
    'settings.mt_name_ph': 'DeepL 官方 / 自建 DeepLX',
    'settings.mt_url_ph': '留空 = DeepL 官方免费版，或 https://deeplx.example.com/translate',
    'settings.mt_saved': '翻译端点已保存',
    'settings.mt_deleted': '已删除翻译端点',
    'settings.ep_fetching': '正在拉取…',
    'settings.ep_fetch_fail': '拉取失败',
    'settings.ep_no_models': '网关没返回模型列表，直接在上面手填',
    'settings.ep_pick_head': '拉取到 {n} 个模型，勾选要保留的',
    'settings.ep_pick_all': '全选',
    'settings.ep_pick_none': '全清',
    'settings.ep_picked': '已勾选 {n} 个，点「保存」生效',
    'settings.ep_testing': '测试中…',
    'settings.ep_test_fail': '测试失败',
    'settings.ep_test_ok': '连通，共 {n} 个模型',
    'settings.ep_set_default': '已设为默认端点',
    'settings.ep_del_confirm': '删除端点 {id}？',
    'common.save_failed': '保存失败',
    'settings.user_title': '用户',
    'settings.tokens_title': '访问令牌',
    'settings.token_ph': '新令牌备注（例如：iPhone Reeder）',
    'settings.token_mint': '生成令牌',
    'settings.site_title': '站点与数据',
    'settings.ep_name': '名称',
    'settings.ep_name_ph': '主网关 / OpenRouter',
    'settings.ep_id': 'ID（留空按名称生成）',
    'settings.ep_url': 'Base URL（到 /v1 为止）',
    'settings.ep_key': 'API Key',
    'settings.ep_key_set': '（已设 {hint}，留空不改）',
    'settings.ep_key_keep': '留空保持不变',
    'settings.ep_models': '模型',
    'settings.ep_models_ph': '逗号或换行分隔',
    'settings.ep_test': '测试连通',
    'settings.ep_fetch': '拉取模型列表',
    'settings.ep_default': '设为默认',
    'settings.ep_collapse': '收起',
    'settings.ep_edit': '编辑',
    'settings.ep_default_badge': '默认',
    'settings.ep_nokey_badge': '无密钥',
    'settings.ep_none': '还没有模型端点。',
    'settings.ep_deleted': '已删除端点',
    'settings.ep_del_fail': '删除失败',
    'settings.ep_saved': '端点已保存',
    'settings.ep_save_fail': '保存失败',
    'settings.user_name': '用户名',
    'settings.user_pw': '口令',
    'settings.user_pw_change': '修改口令',
    'settings.user_pw_old': '旧口令',
    'settings.user_pw_new': '新口令（至少 8 位）',
    'settings.user_pw_new2': '再输一次新口令',
    'settings.user_since': '创建时间',
    'settings.user_none': '尚未创建用户。请在终端执行 <code class="fg-code">feedgraph user set &lt;用户名&gt;</code>。',
    'settings.pw_need_old': '先填旧口令',
    'settings.pw_too_short': '新口令至少 8 位',
    'settings.pw_mismatch': '两次输入的新口令不一样',
    'settings.pw_changed': '已修改',
    'settings.token_unnamed': '未命名',
    'settings.token_rename_title': '点一下改名',
    'settings.token_last_used': '最后使用 {when}',
    'settings.token_none': '还没有令牌。',
    'settings.token_need_name': '名字不能为空',
    'settings.token_renamed': '已改名',
    'settings.token_rename_fail': '改名失败',
    'settings.token_del_confirm': '删除这条令牌？用它连着的设备会立刻断开，且无法恢复。',
    'settings.token_deleted': '令牌已删除',
    'settings.token_del_fail': '删除失败',
    'settings.token_minted': '已生成 {id}：{token}（仅显示这一次；已存在本机浏览器，/feeds 的复制按钮会自动带上）',
    'settings.site_url': '站点地址',
    'settings.site_hint': '要改它：在 config.toml 的 <code class="fg-code">[site] base_url</code>，或设环境变量 <code class="fg-code">{env}</code>，然后重启。',
    'settings.site_unset': '未配置 <code class="fg-code">base_url</code>：请在 <code class="fg-code">config.toml</code> 的 <code class="fg-code">[site]</code> 中配置或设置环境变量 <code class="fg-code">{env}</code>。',
    'settings.data_log': '日志',
    'settings.data_derive': '派生缓存',
    'settings.data_out': '静态产出',

    'canvas.home_title': '回到 FeedGraph 首页',
    'canvas.add_node': '+ 节点',
    'canvas.fit': '适应',
    'canvas.fit_title': '缩放适应窗口',
    'canvas.run': '立即运行',
    'canvas.run_title': '立刻跑一趟（不影响定时节奏）',
    'canvas.subs': '订阅',
    'canvas.subs_title': '这张图的订阅列表',
    'canvas.rename': '改名',
    'canvas.rename_title': '改这张图的名字',
    'canvas.duplicate': '复制',
    'canvas.duplicate_title': '复制这张图',
    'canvas.drop': '删除图',
    'canvas.drop_title': '删除这张图',
    'canvas.side_head': '节点',
    'canvas.side_none': '未选中',
    'canvas.side_empty': '点击任意节点查看配置与输出。<br>从节点右侧圆点拖到另一节点可连线；悬停节点点右侧「+」可快速追加下游。<br>点击连线可删除，选中节点按 Delete 可删除。',
    'canvas.palette_title': '添加节点',
    'canvas.default_unconfigured': '默认（未配置）',
    'canvas.default_with': '默认（{label}）',
    'canvas.save_params': '保存参数',
    'canvas.rename_node': '改名',
    'canvas.not_run': '未运行',
    'canvas.no_params': '（无参数）',
    'canvas.fetch_once': '抓一次',
    'canvas.clear_cache': '清缓存',
    'canvas.clear_cache_title': '清空这个节点的派生缓存，下次运行重新算',
    'canvas.delete_node': '删除',
    'canvas.bulk_import': '批量导入',
    'canvas.find_feed': '从网页找 feed',
    'canvas.never_fetched': '还没抓过。点下面的「抓一次」。',
    'canvas.feed_filled': '已填入 feed 地址，点「抓一次」验证',
    'canvas.tab_config': '配置',
    'canvas.tab_output': '输出',
    'canvas.params_head': '参数',
    'canvas.inputs_head': '输入',
  });

  register('en', { name: 'English', native: 'EN' }, {
    'nav.graphs': 'Graphs',
    'nav.feeds': 'Feeds',
    'nav.settings': 'Settings',
    'nav.lang_label': 'Switch language',
    'theme.to_light': 'Switch to light mode',
    'theme.to_dark': 'Switch to dark mode',
    'common.save': 'Save',
    'common.cancel': 'Cancel',
    'common.ok': 'OK',
    'common.delete': 'Delete',
    'common.loading': 'Loading…',
    'common.failed': 'Failed',
    'common.saved': 'Saved',
    'common.copied': 'Copied',
    'common.copy_failed': 'Copy failed — please select manually',
    'common.never': 'Never',
    'common.just_now': 'Just now',
    'common.mins_ago': '{n} min ago',
    'common.hours_ago': '{n} hr ago',

    'title.graphs': 'FeedGraph',
    'title.feeds': 'FeedGraph · Feeds',
    'title.settings': 'FeedGraph · Settings',
    'title.canvas': 'FeedGraph · Canvas',
    'title.login': 'FeedGraph · Sign in',

    'login.headline': 'One feed in,<br>a <em>curated digest</em> out.',
    'login.lede': 'Fetch external RSS feeds, extract full text, translate, and bundle into daily digests served as Atom and JSON Feed. Every node in a graph is also a live feed endpoint, so you can inspect or subscribe at any stage.',
    'login.step1.k': 'Source', 'login.step1.v': 'A feed URL or a curated list of dozens of feeds',
    'login.step2.k': 'Filter', 'login.step2.v': 'Recency, length, and AI relevance scoring',
    'login.step3.k': 'Read', 'login.step3.v': 'Extract full article text when feeds only give snippets',
    'login.step4.k': 'Translate', 'login.step4.v': 'Block-by-block translation keeping originals intact',
    'login.step5.k': 'Merge', 'login.step5.v': 'Combine N entries into a periodic digest',
    'login.step6.k': 'Publish', 'login.step6.v': 'Atom + JSON Feed + clean reader pages',
    'login.foot': 'Self-hosted · Zero external engine deps · Source is truth, outputs are reproducible',
    'login.title': 'Sign in',
    'login.user': 'Username',
    'login.password': 'Password',
    'login.submit': 'Sign in',
    'login.help_summary': 'Trouble signing in?',
    'login.help_body': 'Run <code>feedgraph user set &lt;name&gt;</code> in the host terminal to reset your password. Before a user is created, FeedGraph only accepts local connections.',

    'graphs.heading': 'Graphs',
    'graphs.new_btn': '+ New Graph',
    'graphs.new_name': 'Graph name (e.g. Weekly Digest)',
    'graphs.new_id': 'ID (optional, e.g. weekly)',
    'graphs.create_open': 'Create & Open',
    'graphs.empty': 'No graphs yet. Click "+ New Graph" above to get started.',
    'graphs.badge_current': 'Current',
    'graphs.badge_running': 'Running',
    'graphs.badge_paused': 'Paused',
    'graphs.meta': '{nodes} nodes · {srcs} sources',
    'graphs.open_canvas': 'Open Canvas',
    'graphs.subs': 'Feeds',
    'graphs.rhythm': 'Schedule',
    'graphs.pause': 'Pause',
    'graphs.resume': 'Resume',
    'graphs.need_name': 'Please enter a name',
    'graphs.created': 'Created',
    'graphs.invalid_rhythm': 'Invalid schedule settings',
    'graphs.mode.off': 'Manual only',
    'graphs.mode.minute': 'Every N min',
    'graphs.mode.hour': 'Every N hr',
    'graphs.mode.day': 'Daily',
    'graphs.mode.week': 'Weekly',
    'graphs.mode.month': 'Monthly',
    'graphs.mode.raw': 'Custom cron',
    'graphs.never_run': 'Never run',
    'graphs.last_run': 'Last {when}',
    'graphs.ok': 'OK',
    'graphs.err': 'Failed',
    'graphs.unrecorded': 'Unrecorded',
    'graphs.src_delta': 'in +{n}',
    'graphs.out_delta': 'out +{n}',
    'graphs.out_mod': ' (updated {n})',
    'graphs.unit_min': '{n} min',
    'graphs.unit_hour': '{n} hr',
    'graphs.unit_m': ':{n}',
    'graphs.unit_day': 'Day {n}',
    'graphs.next_prefix': 'Next ',
    'graphs.preview_fail': 'Preview failed',

    'feeds.heading': 'Feeds',
    'feeds.no_token': 'No feed token yet. Readers need a token to subscribe — <a href="/settings">create one in Settings</a> and it will be saved in this browser for the copy buttons below.',
    'feeds.copy_atom': 'Copy Atom',
    'feeds.copy_json': 'Copy JSON',
    'feeds.meta': '{count} items · Updated {date}',
    'feeds.empty_run': 'The publish node has not run yet. Open the canvas and click "Run now".',
    'feeds.empty_sink': 'No published feeds yet. Add a <code>sink.rss</code> node on the canvas and connect your output.',

    'settings.heading': 'Settings',
    'settings.logout': 'Sign out',
    'settings.ep_title': 'Model Endpoints',
    'settings.ep_add': '+ Add Endpoint',
    'settings.mt_title': 'Translation Endpoints',
    'settings.mt_add': '+ Add Translation Endpoint',
    'settings.mt_none': 'No translation endpoints configured (optional for built-in Edge/Google; add here for DeepL / DeepLX).',
    'settings.mt_engine': 'Engine',
    'settings.mt_url': 'API URL (blank for official DeepL Free, or full DeepLX URL)',
    'settings.mt_name_ph': 'Official DeepL / Self-hosted DeepLX',
    'settings.mt_url_ph': 'Blank = DeepL Free API, or https://deeplx.example.com/translate',
    'settings.mt_saved': 'Translation endpoint saved',
    'settings.mt_deleted': 'Translation endpoint deleted',
    'settings.ep_fetching': 'Fetching…',
    'settings.ep_fetch_fail': 'Fetch failed',
    'settings.ep_no_models': 'No models returned by gateway; enter manually above',
    'settings.ep_pick_head': 'Fetched {n} models — select which to keep',
    'settings.ep_pick_all': 'All',
    'settings.ep_pick_none': 'None',
    'settings.ep_picked': 'Selected {n}; click Save to apply',
    'settings.ep_testing': 'Testing…',
    'settings.ep_test_fail': 'Test failed',
    'settings.ep_test_ok': 'Connected ({n} models)',
    'settings.ep_set_default': 'Set as default endpoint',
    'settings.ep_del_confirm': 'Delete endpoint {id}?',
    'common.save_failed': 'Save failed',
    'settings.user_title': 'User',
    'settings.tokens_title': 'Access Tokens',
    'settings.token_ph': 'Token label (e.g. iPhone Reeder)',
    'settings.token_mint': 'Create Token',
    'settings.site_title': 'Site & Data',
    'settings.ep_name': 'Name',
    'settings.ep_name_ph': 'Primary / OpenRouter',
    'settings.ep_id': 'ID (auto-generated if empty)',
    'settings.ep_url': 'Base URL (up to /v1)',
    'settings.ep_key': 'API Key',
    'settings.ep_key_set': ' (set {hint}, leave blank to keep)',
    'settings.ep_key_keep': 'Leave blank to keep existing',
    'settings.ep_models': 'Models',
    'settings.ep_models_ph': 'Comma or newline separated',
    'settings.ep_test': 'Test',
    'settings.ep_fetch': 'Fetch Models',
    'settings.ep_default': 'Set Default',
    'settings.ep_collapse': 'Collapse',
    'settings.ep_edit': 'Edit',
    'settings.ep_default_badge': 'Default',
    'settings.ep_nokey_badge': 'No Key',
    'settings.ep_none': 'No model endpoints yet.',
    'settings.ep_deleted': 'Endpoint deleted',
    'settings.ep_del_fail': 'Delete failed',
    'settings.ep_saved': 'Endpoint saved',
    'settings.ep_save_fail': 'Save failed',
    'settings.user_name': 'Username',
    'settings.user_pw': 'Password',
    'settings.user_pw_change': 'Change password',
    'settings.user_pw_old': 'Current password',
    'settings.user_pw_new': 'New password (at least 8 chars)',
    'settings.user_pw_new2': 'Confirm new password',
    'settings.user_since': 'Created at',
    'settings.user_none': 'No user yet. Run <code class="fg-code">feedgraph user set &lt;name&gt;</code> in the terminal.',
    'settings.pw_need_old': 'Enter current password',
    'settings.pw_too_short': 'New password must be at least 8 characters',
    'settings.pw_mismatch': 'Passwords do not match',
    'settings.pw_changed': 'Password updated',
    'settings.token_unnamed': 'Unnamed',
    'settings.token_rename_title': 'Click to rename',
    'settings.token_last_used': 'Last used {when}',
    'settings.token_none': 'No tokens yet.',
    'settings.token_need_name': 'Name cannot be empty',
    'settings.token_renamed': 'Renamed',
    'settings.token_rename_fail': 'Rename failed',
    'settings.token_del_confirm': 'Delete this token? Devices using it will immediately lose access.',
    'settings.token_deleted': 'Token deleted',
    'settings.token_del_fail': 'Delete failed',
    'settings.token_minted': 'Created {id}: {token} (shown once; saved in this browser for /feeds copy buttons)',
    'settings.site_url': 'Site URL',
    'settings.site_hint': 'To change it: set <code class="fg-code">[site] base_url</code> in config.toml or env <code class="fg-code">{env}</code>, then restart.',
    'settings.site_unset': '<code class="fg-code">base_url</code> is not set: configure <code class="fg-code">[site]</code> in <code class="fg-code">config.toml</code> or env <code class="fg-code">{env}</code>.',
    'settings.data_log': 'Logs',
    'settings.data_derive': 'Derive cache',
    'settings.data_out': 'Published output',

    'canvas.home_title': 'Back to FeedGraph Home',
    'canvas.add_node': '+ Node',
    'canvas.fit': 'Fit',
    'canvas.fit_title': 'Fit graph to view',
    'canvas.run': 'Run now',
    'canvas.run_title': 'Run once immediately (does not affect schedule)',
    'canvas.subs': 'Feeds',
    'canvas.subs_title': 'Feeds from this graph',
    'canvas.rename': 'Rename',
    'canvas.rename_title': 'Rename this graph',
    'canvas.duplicate': 'Duplicate',
    'canvas.duplicate_title': 'Duplicate this graph',
    'canvas.drop': 'Delete',
    'canvas.drop_title': 'Delete this graph',
    'canvas.side_head': 'Node',
    'canvas.side_none': 'None selected',
    'canvas.side_empty': 'Click any node to inspect its config and output.<br>Drag from the right port to connect; hover and click "+" to append a downstream node.<br>Click a wire to disconnect, or press Delete on a selected node.',
    'canvas.palette_title': 'Add Node',
    'canvas.default_unconfigured': 'Default (not configured)',
    'canvas.default_with': 'Default ({label})',
    'canvas.save_params': 'Save Params',
    'canvas.rename_node': 'Rename',
    'canvas.not_run': 'Not run',
    'canvas.no_params': '(no params)',
    'canvas.fetch_once': 'Fetch once',
    'canvas.clear_cache': 'Clear cache',
    'canvas.clear_cache_title': 'Clear derived cache for this node',
    'canvas.delete_node': 'Delete',
    'canvas.bulk_import': 'Bulk Import',
    'canvas.find_feed': 'Find feed from URL',
    'canvas.never_fetched': 'Never fetched. Click "Fetch once" below.',
    'canvas.feed_filled': 'Feed URL filled — click "Fetch once" to verify',
    'canvas.tab_config': 'Config',
    'canvas.tab_output': 'Output',
    'canvas.params_head': 'Parameters',
    'canvas.inputs_head': 'Inputs',
  });

  /** @type {any} */ (window).FGI18N = {
    DEFAULT_LANG,
    register,
    getLang,
    setLang,
    t,
    apply,
    locales,
  };
})();
