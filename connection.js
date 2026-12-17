(function () {
  'use strict';

  var VALID_BACKENDS = ['acp', 'agy', 'api', 'cli', 'auto'];
  var BACKEND_LABELS = {
    acp: 'Antigravity ACP',
    agy: '原 agy',
    api: 'API',
    cli: 'Claude CLI',
    auto: '自动'
  };
  var BACKEND_SHORT = {
    acp: 'ACP',
    agy: 'agy',
    api: 'API',
    cli: 'CLI',
    auto: '自动'
  };
  var FALLBACK_AGY_MODELS = [
    'gemini-4-carbon-high',
    'gemini-4-neon-low',
    'gemini-4-neon-high',
    'gemini-4-carbon-medium',
    'gemini-4-hydrogen-medium'
  ];

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearChildren(node) {
    if (!node) return;
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function isAbsolutePath(p) {
    var s = String(p || '').trim();
    if (!s || s.charAt(0) === '~') return false;
    if (s.charAt(0) === '/') return true;
    if (/^[A-Za-z]:[\\/]/.test(s)) return true;
    if (/^\\\\[^\\]+\\[^\\]+/.test(s)) return true;
    return false;
  }

  function parseActiveState(s) {
    if (!s || typeof s !== 'object') {
      return { connected: false, resolvedBackend: 'none' };
    }
    var act = s.active;
    if (typeof act === 'boolean') {
      return {
        connected: act,
        resolvedBackend: act ? (s.backend || 'auto') : 'none'
      };
    }
    if (typeof act === 'string') {
      var norm = act.trim().toLowerCase();
      if (!norm || norm === 'none' || norm === 'offline' || norm === 'false' || norm === '0') {
        return { connected: false, resolvedBackend: 'none' };
      }
      return { connected: true, resolvedBackend: norm };
    }
    return { connected: false, resolvedBackend: 'none' };
  }

  function initConnection() {
    var app = window.MahoyoApp;
    if (!app) return;

    var connPanel = document.getElementById('connPanel');
    var modelTag = document.getElementById('modelTag');
    var connGuide = document.getElementById('connGuide');
    var toolBar = document.getElementById('toolBar');
    var permDock = document.getElementById('permDock');
    var skinBeEl = document.getElementById('be');

    var serverReachable = null; // true | false | null
    var guideDismissed = false;
    var busyReq = false;
    var inFlightSettings = null;

    var serverState = {
      backend: 'auto',
      model: '',
      apiBase: '',
      apiStyle: 'auto',
      hasKey: false,
      hasAgy: false,
      hasCli: false,
      workspace: '',
      work: false,
      active: '',
      models: []
    };

    var formState = {
      backend: 'acp',
      model: '',
      apiBase: '',
      apiStyle: 'auto',
      work: false,
      workspace: ''
    };
    var formDirty = false;
    var candidateModels = [];
    var toolStepCount = 0;
    var toolHistory = [];
    var activePerms = Object.create(null);

    /* ---------- HTTP 辅助（所有同源 POST 均带 X-Mahoyo: 1 与 application/json） ---------- */
    function getBase() {
      return app.getBase();
    }

    function postJson(path, payload) {
      return fetch(getBase() + path, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Mahoyo': '1'
        },
        body: JSON.stringify(payload || {})
      }).then(function (r) {
        return r.text().then(function (txt) {
          var data = null;
          try { data = txt ? JSON.parse(txt) : {}; } catch (e) { data = null; }
          if (!r.ok) {
            var errMsg = (data && (data.error || data.message)) || txt || ('HTTP ' + r.status);
            var outErr = data && typeof data === 'object' ? data : {};
            outErr.ok = false;
            outErr.error = String(errMsg);
            return outErr;
          }
          return (data && typeof data === 'object') ? data : { ok: true };
        });
      });
    }

    /* ---------- 构建主画面模型标签与未连接引导 ---------- */
    var mtDot = el('span', 'mt-dot');
    var mtText = el('span', 'mt-text', '检测连接…');
    if (modelTag) {
      clearChildren(modelTag);
      modelTag.appendChild(mtDot);
      modelTag.appendChild(mtText);
      modelTag.addEventListener('click', function (e) {
        e.preventDefault();
        e.stopPropagation();
        app.openConn();
      });
    }

    var cgMsg = el('span', 'cg-msg', '');
    var cgOpenBtn = el('button', 'cg-open', '连接设置');
    cgOpenBtn.type = 'button';
    var cgCloseBtn = el('button', 'cg-close', '×');
    cgCloseBtn.type = 'button';
    cgCloseBtn.setAttribute('aria-label', '关闭提示');
    if (connGuide) {
      clearChildren(connGuide);
      connGuide.appendChild(cgMsg);
      connGuide.appendChild(cgOpenBtn);
      connGuide.appendChild(cgCloseBtn);
      connGuide.addEventListener('click', function (e) { e.stopPropagation(); });
      cgOpenBtn.addEventListener('click', function () {
        app.openConn();
      });
      cgCloseBtn.addEventListener('click', function () {
        guideDismissed = true;
        connGuide.hidden = true;
      });
    }

    /* ---------- 构建连接设置面板 DOM（纯 DOM 节点创建，防注入） ---------- */
    var ui = {};
    function buildPanelDom() {
      if (!connPanel) return;
      clearChildren(connPanel);

      var head = el('div', 'conn-head');
      var titleBox = el('div');
      titleBox.appendChild(el('h2', '', '连 接 设 置'));
      titleBox.appendChild(el('div', 'sub', 'C O N N E C T I O N · 聊天连接'));
      head.appendChild(titleBox);

      var badges = el('div', 'conn-badges');
      ui.pillActive = el('span', 'c-pill', '检测中…');
      ui.pillAgy = el('span', 'c-pill', 'agy: -');
      ui.pillCli = el('span', 'c-pill', 'claude: -');
      ui.pillKey = el('span', 'c-pill', 'Key: -');
      ui.btnRefresh = el('button', 'c-refresh', '刷新状态');
      ui.btnRefresh.type = 'button';
      badges.appendChild(ui.pillActive);
      badges.appendChild(ui.pillAgy);
      badges.appendChild(ui.pillCli);
      badges.appendChild(ui.pillKey);
      badges.appendChild(ui.btnRefresh);
      head.appendChild(badges);
      connPanel.appendChild(head);

      var scroll = el('div', 'conn-scroll');

      /* 1. 后端通道选择 */
      var rowBe = el('div', 'c-row');
      var lblBe = el('div', 'c-label', '连接通道');
      lblBe.appendChild(el('small', '', 'ACP / agy / API / CLI'));
      var ctrlBe = el('div', 'c-ctrl');
      ui.segBackend = el('div', 'seg');
      VALID_BACKENDS.forEach(function (k) {
        var b = el('button', '', BACKEND_LABELS[k]);
        b.type = 'button';
        b.dataset.v = k;
        ui.segBackend.appendChild(b);
      });
      ctrlBe.appendChild(ui.segBackend);
      rowBe.appendChild(lblBe);
      rowBe.appendChild(ctrlBe);
      scroll.appendChild(rowBe);

      /* 2. 登录状态与登录命令指引 */
      var rowGuide = el('div', 'c-row');
      var lblGuide = el('div', 'c-label', '登录状态');
      lblGuide.appendChild(el('small', '', '本机凭据与命令指引'));
      var ctrlGuide = el('div', 'c-ctrl stretch');
      ui.guideBox = el('div', 'c-guide-box');
      ctrlGuide.appendChild(ui.guideBox);
      rowGuide.appendChild(lblGuide);
      rowGuide.appendChild(ctrlGuide);
      scroll.appendChild(rowGuide);

      /* 3. API 专属设置（apiBase / apiStyle / apiKey） */
      ui.rowApiBase = el('div', 'c-row');
      var lblBase = el('div', 'c-label', '接口地址');
      lblBase.appendChild(el('small', '', '根地址或 /v1'));
      var ctrlBase = el('div', 'c-ctrl stretch');
      ui.inputApiBase = el('input', 'c-input');
      ui.inputApiBase.type = 'text';
      ui.inputApiBase.autocomplete = 'off';
      ui.inputApiBase.placeholder = 'https://api.anthropic.com 或中转站 https://.../v1';
      ctrlBase.appendChild(ui.inputApiBase);
      ui.rowApiBase.appendChild(lblBase);
      ui.rowApiBase.appendChild(ctrlBase);
      scroll.appendChild(ui.rowApiBase);

      ui.rowApiStyle = el('div', 'c-row');
      var lblStyle = el('div', 'c-label', '协议格式');
      lblStyle.appendChild(el('small', '', '自动探测或指定'));
      var ctrlStyle = el('div', 'c-ctrl');
      ui.segApiStyle = el('div', 'seg');
      [
        ['auto', '自动探测'],
        ['anthropic', 'Anthropic'],
        ['openai', 'OpenAI 兼容']
      ].forEach(function (pair) {
        var b = el('button', '', pair[1]);
        b.type = 'button';
        b.dataset.v = pair[0];
        ui.segApiStyle.appendChild(b);
      });
      ctrlStyle.appendChild(ui.segApiStyle);
      ui.rowApiStyle.appendChild(lblStyle);
      ui.rowApiStyle.appendChild(ctrlStyle);
      scroll.appendChild(ui.rowApiStyle);

      ui.rowApiKey = el('div', 'c-row');
      var lblKey = el('div', 'c-label', 'API Key');
      lblKey.appendChild(el('small', '', '不存浏览器，空则沿用'));
      var ctrlKey = el('div', 'c-ctrl stretch');
      ui.inputApiKey = el('input', 'c-input');
      ui.inputApiKey.type = 'password';
      ui.inputApiKey.autocomplete = 'new-password';
      ui.inputApiKey.spellcheck = false;
      ui.inputApiKey.placeholder = '输入 API Key（仅发往本机服务，留空沿用已有 Key）';
      ui.keyHint = el('div', 'c-hint', '');
      ctrlKey.appendChild(ui.inputApiKey);
      ctrlKey.appendChild(ui.keyHint);
      ui.rowApiKey.appendChild(lblKey);
      ui.rowApiKey.appendChild(ctrlKey);
      scroll.appendChild(ui.rowApiKey);

      /* 4. 模型选择（支持手填 + 候选下拉/芯片） */
      var rowModel = el('div', 'c-row');
      var lblModel = el('div', 'c-label', '模型型号');
      lblModel.appendChild(el('small', '', '可自由手填或点选'));
      var ctrlModel = el('div', 'c-ctrl stretch');
      var modelWrap = el('div', 'c-input-wrap');
      ui.inputModel = el('input', 'c-input');
      ui.inputModel.type = 'text';
      ui.inputModel.autocomplete = 'off';
      ui.inputModel.spellcheck = false;
      ui.inputModel.placeholder = '可直接手填模型 ID，或点下方候选…';
      ui.selectModel = el('select', 'c-select');
      ui.selectModel.setAttribute('aria-label', '从可用模型列表选择');
      modelWrap.appendChild(ui.inputModel);
      modelWrap.appendChild(ui.selectModel);
      ui.modelChips = el('div', 'c-chips');
      ctrlModel.appendChild(modelWrap);
      ctrlModel.appendChild(ui.modelChips);
      rowModel.appendChild(lblModel);
      rowModel.appendChild(ctrlModel);
      scroll.appendChild(rowModel);

      /* 5. 会话模式（纯聊天 / 工作模式）与明确绝对目录 */
      var rowWork = el('div', 'c-row');
      var lblWork = el('div', 'c-label', '协作模式');
      lblWork.appendChild(el('small', '', '纯聊天或读写项目'));
      var ctrlWork = el('div', 'c-ctrl');
      ui.segWork = el('div', 'seg');
      [
        ['chat', '纯聊天'],
        ['work', '工作模式']
      ].forEach(function (pair) {
        var b = el('button', '', pair[1]);
        b.type = 'button';
        b.dataset.v = pair[0];
        ui.segWork.appendChild(b);
      });
      ctrlWork.appendChild(ui.segWork);
      rowWork.appendChild(lblWork);
      rowWork.appendChild(ctrlWork);
      // 纯聊天界面不挂载工作控件。

      ui.rowWorkspace = el('div', 'c-row');
      var lblWs = el('div', 'c-label', '工作目录');
      lblWs.appendChild(el('small', '', '须明确填写绝对路径'));
      var ctrlWs = el('div', 'c-ctrl stretch');
      var wsWrap = el('div', 'c-input-wrap');
      ui.inputWorkspace = el('input', 'c-input');
      ui.inputWorkspace.type = 'text';
      ui.inputWorkspace.autocomplete = 'off';
      ui.inputWorkspace.spellcheck = false;
      ui.inputWorkspace.placeholder = '例如 /Users/name/project（工作模式必填完整绝对路径）';
      ui.btnUseServerWs = el('button', 'c-mini-btn', '填入当前目录');
      ui.btnUseServerWs.type = 'button';
      ui.btnUseServerWs.hidden = true;
      wsWrap.appendChild(ui.inputWorkspace);
      wsWrap.appendChild(ui.btnUseServerWs);
      ui.wsHint = el('div', 'c-hint', '');
      ctrlWs.appendChild(wsWrap);
      ctrlWs.appendChild(ui.wsHint);
      ui.rowWorkspace.appendChild(lblWs);
      ui.rowWorkspace.appendChild(ctrlWs);

      connPanel.appendChild(scroll);

      /* 状态反馈栏 */
      ui.statusBar = el('div', 'conn-status', '');
      ui.statusBar.hidden = true;
      connPanel.appendChild(ui.statusBar);

      /* 底部固定操作栏 */
      var foot = el('div', 'conn-foot');
      var leftActs = el('div', 'conn-actions-left');
      var rightActs = el('div', 'conn-actions-right');

      ui.btnTest = el('button', 'conn-btn', '测试连接');
      ui.btnTest.type = 'button';
      ui.btnSave = el('button', 'conn-btn primary', '保存并继续对话');
      ui.btnSave.type = 'button';
      ui.btnReset = el('button', 'conn-btn danger', '重置会话');
      ui.btnReset.type = 'button';
      ui.btnBack = el('button', 'conn-btn', '返 回');
      ui.btnBack.type = 'button';

      leftActs.appendChild(ui.btnTest);
      leftActs.appendChild(ui.btnSave);
      leftActs.appendChild(ui.btnReset);
      rightActs.appendChild(ui.btnBack);
      foot.appendChild(leftActs);
      foot.appendChild(rightActs);
      connPanel.appendChild(foot);

      bindPanelEvents();
    }

    function setStatus(kind, msg) {
      if (!ui.statusBar) return;
      if (!msg) {
        ui.statusBar.hidden = true;
        ui.statusBar.textContent = '';
        ui.statusBar.className = 'conn-status';
        return;
      }
      ui.statusBar.hidden = false;
      ui.statusBar.className = 'conn-status' + (kind === 'ok' ? ' is-ok' : kind === 'err' ? ' is-err' : '');
      ui.statusBar.textContent = msg;
    }

    function copyCmdButton(cmdText) {
      var wrap = el('span', 'c-guide-line');
      var codeEl = el('span', 'c-cmd', cmdText);
      var btn = el('button', 'c-mini-btn', '复制命令');
      btn.type = 'button';
      btn.addEventListener('click', function () {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(cmdText).then(function () {
            btn.textContent = '已复制';
            setTimeout(function () { btn.textContent = '复制命令'; }, 1400);
          }).catch(function () {
            setStatus('info', '请手动复制终端命令：' + cmdText);
          });
        } else {
          setStatus('info', '请手动复制终端命令：' + cmdText);
        }
      });
      wrap.appendChild(codeEl);
      wrap.appendChild(btn);
      return wrap;
    }

    function renderLoginGuide() {
      if (!ui.guideBox) return;
      clearChildren(ui.guideBox);
      var b = formState.backend;
      var actInfo = parseActiveState(serverState);

      if (serverReachable === false) {
        ui.guideBox.appendChild(el('div', '', '尚未检测到本机后端服务。请先在项目目录启动服务端（切勿在浏览器暴露密钥）：'));
        ui.guideBox.appendChild(copyCmdButton('python3 server.py'));
        return;
      }

      if (b === 'acp' || b === 'agy') {
        var desc = b === 'acp'
          ? 'Antigravity ACP · 使用已登录的账号，保持多轮对话。'
          : '原 agy（沙盒单次调用）：在隔离空目录以 stream-json 纯聊天模式运行，不读写工作目录。';
        ui.guideBox.appendChild(el('div', '', desc));
        var st = serverState.hasAgy
          ? ('本机状态：已检测到 agy 命令' + (actInfo.connected && actInfo.resolvedBackend === b ? ' · 当前正在使用该通道' : ' · 可点「测试连接」核验登录态'))
          : '本机状态：未检测到 agy 命令（请确认已安装 Antigravity CLI 且 ~/.local/bin 在 PATH 中）';
        ui.guideBox.appendChild(el('div', '', st));
        var cmdRow = el('div', 'c-guide-line');
        cmdRow.appendChild(el('span', '', '终端登录指引：'));
        cmdRow.appendChild(copyCmdButton('agy login'));
        cmdRow.appendChild(copyCmdButton('agy models'));
        ui.guideBox.appendChild(cmdRow);
      } else if (b === 'cli') {
        ui.guideBox.appendChild(el('div', '', 'Claude CLI 通道：调用本机 claude 命令行工具完成回复。'));
        var cliSt = serverState.hasCli
          ? ('本机状态：已检测到 claude 命令' + (actInfo.connected && actInfo.resolvedBackend === 'cli' ? ' · 当前已激活' : ' · 可点「测试连接」验证登录态'))
          : '本机状态：未检测到 claude 命令（请先安装 Claude Code CLI）';
        ui.guideBox.appendChild(el('div', '', cliSt));
        var cliRow = el('div', 'c-guide-line');
        cliRow.appendChild(el('span', '', '终端登录指引：'));
        cliRow.appendChild(copyCmdButton('claude auth login'));
        cliRow.appendChild(copyCmdButton('claude auth status'));
        ui.guideBox.appendChild(cliRow);
      } else if (b === 'api') {
        ui.guideBox.appendChild(el('div', '', 'API 直连 / 中转通道：支持 Anthropic 与 OpenAI 兼容协议。密钥只发送给本机后端，绝不保存在浏览器本地。'));
        var keySt = serverState.hasKey
          ? '凭据状态：服务端已配置 API Key（下方留空即自动沿用；填新值可覆盖或测试）。'
          : '凭据状态：服务端尚未配置 API Key，请在下方输入后测试并保存。';
        ui.guideBox.appendChild(el('div', '', keySt));
      } else {
        var resolvedTxt = actInfo.connected
          ? ('当前自动命中：' + (BACKEND_LABELS[actInfo.resolvedBackend] || actInfo.resolvedBackend))
          : '当前无已就绪通道，请完成下方任一登录或切到 API 配置 Key';
        ui.guideBox.appendChild(el('div', '', '自动模式：按服务端可用凭据自动选择后端（' + resolvedTxt + '）。'));
        var autoRow = el('div', 'c-guide-line');
        autoRow.appendChild(el('span', '', '快捷登录命令：'));
        autoRow.appendChild(copyCmdButton('agy login'));
        autoRow.appendChild(copyCmdButton('claude auth login'));
        ui.guideBox.appendChild(autoRow);
      }
    }

    function getEffectiveModels() {
      if (candidateModels && candidateModels.length) return candidateModels;
      if (formState.backend === serverState.backend && serverState.models && serverState.models.length) return serverState.models;
      if (formState.backend === 'acp' || formState.backend === 'agy' || formState.backend === 'auto') {
        return FALLBACK_AGY_MODELS;
      }
      return [];
    }

    function renderModelCandidates() {
      if (!ui.selectModel || !ui.modelChips) return;
      var list = getEffectiveModels();
      var cur = (ui.inputModel ? ui.inputModel.value : formState.model).trim();

      clearChildren(ui.selectModel);
      if (!list.length) {
        ui.selectModel.hidden = true;
      } else {
        ui.selectModel.hidden = false;
        var ph = el('option', '', '候选列表 (' + list.length + ')…');
        ph.value = '';
        ui.selectModel.appendChild(ph);
        list.forEach(function (m) {
          var opt = el('option', '', m);
          opt.value = m;
          if (m === cur) opt.selected = true;
          ui.selectModel.appendChild(opt);
        });
      }

      clearChildren(ui.modelChips);
      var chipSlice = list.slice(0, 24);
      chipSlice.forEach(function (m) {
        var chip = el('button', 'c-chip' + (m === cur ? ' on' : ''), m);
        chip.type = 'button';
        chip.addEventListener('click', function () {
          formDirty = true;
          formState.model = m;
          if (ui.inputModel) ui.inputModel.value = m;
          renderModelCandidates();
        });
        ui.modelChips.appendChild(chip);
      });
    }

    function syncFormVisibility() {
      if (!ui.segBackend) return;
      [].forEach.call(ui.segBackend.querySelectorAll('button'), function (b) {
        b.classList.toggle('on', b.dataset.v === formState.backend);
      });
      [].forEach.call(ui.segApiStyle.querySelectorAll('button'), function (b) {
        b.classList.toggle('on', b.dataset.v === formState.apiStyle);
      });
      [].forEach.call(ui.segWork.querySelectorAll('button'), function (b) {
        b.classList.toggle('on', (b.dataset.v === 'work') === !!formState.work);
      });

      var showApi = formState.backend === 'api';
      ui.rowApiBase.hidden = !showApi;
      ui.rowApiStyle.hidden = !showApi;
      ui.rowApiKey.hidden = !showApi;

      ui.inputApiKey.placeholder = serverState.hasKey
        ? '已配置（留空则沿用服务端现有 Key）'
        : '输入 API Key（仅发往本机服务，不存浏览器）';
      ui.keyHint.textContent = serverState.hasKey
        ? '同一地址留空可沿用原 Key。更换地址请重新填写。'
        : '页面绝不在浏览器本地留存任何密钥。';

      /* 工作目录区：工作模式明确要求填绝对路径，纯聊天亦可查看或预填 */
      ui.rowWorkspace.hidden = !formState.work && !formState.workspace && !serverState.workspace;
      var hasServerWs = !!(serverState.workspace && isAbsolutePath(serverState.workspace));
      var curWs = (ui.inputWorkspace ? ui.inputWorkspace.value : formState.workspace).trim();
      ui.btnUseServerWs.hidden = !(hasServerWs && curWs !== serverState.workspace);

      if (formState.work) {
        var okAbs = isAbsolutePath(curWs);
        var modeWarn = (formState.backend === 'api' || formState.backend === 'agy')
          ? '（提示：读写文件与工具审批需后端支持，建议搭配 Antigravity ACP 使用）'
          : '';
        ui.wsHint.textContent = okAbs
          ? ('已指定绝对目录，角色将在此目录内协作读写；危险操作会在页面弹出授权确认。' + modeWarn)
          : '请明确填写完整绝对目录路径（以 / 开头，例如 /Users/name/project；终端运行 pwd 可查看，勿用 ~ 或相对路径）。';
        ui.wsHint.style.color = okAbs ? 'rgba(207,214,222,.62)' : '#efb2b2';
      } else {
        ui.wsHint.textContent = '当前为纯聊天模式，不读写本地项目目录。切至「工作模式」后须指定绝对目录。';
        ui.wsHint.style.color = 'rgba(207,214,222,.52)';
      }

      renderLoginGuide();
      renderModelCandidates();
    }

    function updateStatusBadges() {
      var act = parseActiveState(serverState);
      var effBe = act.connected ? act.resolvedBackend : serverState.backend;
      var beShort = BACKEND_SHORT[effBe] || effBe || '未连接';
      var beFull = BACKEND_LABELS[effBe] || effBe || '未连接';
      var modelTxt = serverState.model || '';

      /* 1. 主画面低调模型标签 */
      if (modelTag && mtText) {
        modelTag.classList.toggle('is-active', serverReachable === true && act.connected);
        modelTag.classList.toggle('is-offline', serverReachable === false || !act.connected);
        if (serverReachable === false) {
          mtText.textContent = '离线 · 连接设置';
          modelTag.title = '未连接本机服务，点击查看连接设置与启动指引';
        } else if (!act.connected) {
          mtText.textContent = '未连接 · 点击配置';
          modelTag.title = '尚未激活可用模型后端，点击打开连接设置';
        } else {
          var workBadge = serverState.work ? ' · 工作' : '';
          mtText.textContent = beShort + workBadge + (modelTxt ? ' · ' + modelTxt : '');
          modelTag.title = '当前通道：' + beFull +
            (modelTxt ? '\n模型：' + modelTxt : '') +
            (serverState.work && serverState.workspace ? '\n工作目录：' + serverState.workspace : '') +
            '\n点击打开连接设置';
        }
      }

      /* 2. 未连接引导条 */
      if (connGuide) {
        if (serverReachable === true && act.connected) {
          connGuide.hidden = true;
          guideDismissed = false;
        } else if (!guideDismissed) {
          cgMsg.textContent = serverReachable === false
            ? '未检测到本机后端服务（先运行 python3 server.py），连接恢复后可重新发送。'
            : '尚未配置或登录可用模型通道（支持 Antigravity ACP / agy / API / Claude CLI）。';
          connGuide.hidden = false;
        }
      }

      /* 3. 皮肤设置面板原有的 #be 状态行同步 */
      if (skinBeEl) {
        if (serverReachable === false) {
          skinBeEl.textContent = '离线（点此查看连接设置）';
          skinBeEl.style.color = 'rgba(220,140,140,.9)';
        } else if (!act.connected) {
          skinBeEl.textContent = '未连接（点此配置连接）';
          skinBeEl.style.color = 'rgba(220,140,140,.9)';
        } else {
          skinBeEl.textContent = beFull + (modelTxt ? ' · ' + modelTxt : '') + (serverState.work ? ' · 工作模式' : '');
          skinBeEl.style.color = 'var(--accent)';
        }
        skinBeEl.style.cursor = 'pointer';
      }

      /* 4. 连接面板顶部状态胶囊 */
      if (ui.pillActive) {
        if (serverReachable === false) {
          ui.pillActive.textContent = '服务离线';
          ui.pillActive.className = 'c-pill warn';
        } else if (act.connected) {
          ui.pillActive.textContent = '当前通道：' + beFull + (modelTxt ? ' · ' + modelTxt : '');
          ui.pillActive.className = 'c-pill ok';
        } else {
          ui.pillActive.textContent = '未连接可用后端';
          ui.pillActive.className = 'c-pill warn';
        }
        ui.pillAgy.textContent = serverState.hasAgy ? 'agy: 已检测' : 'agy: 未检测';
        ui.pillAgy.className = 'c-pill ' + (serverState.hasAgy ? 'ok' : '');
        ui.pillCli.textContent = serverState.hasCli ? 'claude: 已检测' : 'claude: 未检测';
        ui.pillCli.className = 'c-pill ' + (serverState.hasCli ? 'ok' : '');
        ui.pillKey.textContent = serverState.hasKey ? 'Key: 已配置' : 'Key: 未配置';
        ui.pillKey.className = 'c-pill ' + (serverState.hasKey ? 'ok' : '');
      }

      app.setOnline(serverReachable === true, serverReachable === true && act.connected);
    }

    function applySettingsResponse(j, forceFormSync) {
      serverReachable = true;
      serverState.backend = VALID_BACKENDS.indexOf(j.backend) >= 0 ? j.backend : 'auto';
      serverState.model = typeof j.model === 'string' ? j.model : '';
      serverState.apiBase = typeof j.apiBase === 'string' ? j.apiBase : '';
      serverState.apiStyle = typeof j.apiStyle === 'string' && j.apiStyle ? j.apiStyle : 'auto';
      serverState.hasKey = !!j.hasKey;
      serverState.hasAgy = !!j.hasAgy;
      serverState.hasCli = !!j.hasCli;
      serverState.workspace = typeof j.workspace === 'string' ? j.workspace : '';
      serverState.work = false;
      serverState.active = j.active;
      serverState.models = Array.isArray(j.models)
        ? j.models.filter(function (x) { return typeof x === 'string' && x.trim(); })
        : [];

      if (serverState.models.length) {
        candidateModels = serverState.models.slice();
      }

      if (forceFormSync || !formDirty) {
        formState.backend = serverState.backend;
        formState.model = serverState.model;
        formState.apiBase = serverState.apiBase;
        formState.apiStyle = ['auto', 'anthropic', 'openai'].indexOf(serverState.apiStyle) >= 0
          ? serverState.apiStyle : 'auto';
        formState.work = serverState.work;
        formState.workspace = serverState.workspace;
        if (ui.inputModel) ui.inputModel.value = formState.model;
        if (ui.inputApiBase) ui.inputApiBase.value = formState.apiBase;
        if (ui.inputWorkspace) ui.inputWorkspace.value = formState.workspace;
        if (ui.inputApiKey) ui.inputApiKey.value = '';
        formDirty = false;
      }

      updateStatusBadges();
      syncFormVisibility();
    }

    function fetchSettings(forceFormSync) {
      if (inFlightSettings && !forceFormSync) return inFlightSettings;
      var base = getBase();
      var p = fetch(base + '/settings', { cache: 'no-cache' })
        .then(function (r) {
          if (r.status === 404) {
            return fetch(base + '/health', { cache: 'no-cache' }).then(function (hr) {
              if (!hr.ok) throw new Error('bad health');
              return hr.json().then(function (hj) {
                return {
                  backend: VALID_BACKENDS.indexOf(hj.backend) >= 0 ? hj.backend : 'auto',
                  model: hj.model || '',
                  apiBase: hj.base || '',
                  apiStyle: hj.style === 'openai' || hj.style === 'anthropic' ? hj.style : 'auto',
                  hasKey: !!hj.hasKey,
                  hasAgy: !!hj.hasAgy,
                  hasCli: !!hj.hasCli,
                  workspace: '',
                  work: false,
                  active: hj.backend && hj.backend !== 'none' ? hj.backend : '',
                  models: []
                };
              });
            });
          }
          if (!r.ok) throw new Error('HTTP ' + r.status);
          return r.json();
        })
        .catch(function (err) {
          var fb = app.getFallbackBase();
          if (base !== fb) {
            app.setBase(fb);
            return fetch(fb + '/settings', { cache: 'no-cache' }).then(function (r2) {
              if (!r2.ok) throw new Error('offline');
              return r2.json();
            });
          }
          throw err;
        })
        .then(function (j) {
          applySettingsResponse(j || {}, !!forceFormSync);
          return j;
        })
        .catch(function () {
          serverReachable = false;
          serverState.active = '';
          updateStatusBadges();
          syncFormVisibility();
          return null;
        })
        .finally(function () {
          if (inFlightSettings === p) inFlightSettings = null;
        });
      inFlightSettings = p;
      return p;
    }

    function collectPayload() {
      formState.model = (ui.inputModel.value || '').trim();
      formState.apiBase = (ui.inputApiBase.value || '').trim();
      formState.workspace = (ui.inputWorkspace.value || '').trim();
      return {
        backend: formState.backend,
        model: formState.model,
        apiBase: formState.backend === 'api' ? formState.apiBase : serverState.apiBase,
        apiStyle: formState.apiStyle,
        apiKey: formState.backend === 'api' ? ui.inputApiKey.value : '',
        work: false,
        workspace: ''
      };
    }

    function validateBeforeSubmit(payload) {
      if (payload.work && !isAbsolutePath(payload.workspace)) {
        setStatus('err', '工作模式下必须明确填写完整绝对目录路径（如 /Users/name/project，不能留空或使用 ~ / 相对路径）。');
        ui.inputWorkspace.focus();
        return false;
      }
      return true;
    }

    function setButtonsDisabled(dis) {
      busyReq = dis;
      if (!ui.btnTest) return;
      ui.btnTest.disabled = dis;
      ui.btnSave.disabled = dis;
      ui.btnReset.disabled = dis;
      ui.btnRefresh.disabled = dis;
    }

    function handleTest() {
      if (busyReq) return;
      var payload = collectPayload();
      if (!validateBeforeSubmit(payload)) return;
      setButtonsDisabled(true);
      setStatus('info', '正在测试连接…');

      postJson('/test', payload)
        .then(function (res) {
          serverReachable = true;
          if (Array.isArray(res.models) && res.models.length) {
            candidateModels = res.models.filter(function (x) { return typeof x === 'string' && x.trim(); });
            if (!ui.inputModel.value.trim() && candidateModels[0]) {
              formState.model = candidateModels[0];
              ui.inputModel.value = candidateModels[0];
            }
            renderModelCandidates();
          }
          if (res.ok) {
            app.sfxOk();
            setStatus('ok', '测试通过' + (res.message ? '：' + res.message : '（连接可用，尚未保存，不会清空当前对话）'));
          } else {
            setStatus('err', '测试未通过：' + (res.error || res.message || '请检查登录态或配置项'));
          }
        })
        .catch(function (err) {
          setStatus('err', '无法连接本机服务：' + String((err && err.message) || err));
        })
        .finally(function () {
          setButtonsDisabled(false);
        });
    }

    function handleSave() {
      if (busyReq) return;
      var payload = collectPayload();
      if (!validateBeforeSubmit(payload)) return;
      var next = payload.backend === 'auto'
        ? (serverState.hasKey ? 'api' : serverState.hasAgy ? 'acp' : serverState.hasCli ? 'cli' : 'none')
        : payload.backend;
      var changed = next !== serverState.active || (next === 'api' &&
        (payload.apiBase !== serverState.apiBase || !!payload.apiKey));
      if (!app.confirmConnection(changed)) return;
      setButtonsDisabled(true);
      setStatus('info', '正在保存连接设置…');

      postJson('/settings', payload)
        .then(function (res) {
          if (Array.isArray(res.models) && res.models.length) {
            candidateModels = res.models.filter(function (x) { return typeof x === 'string' && x.trim(); });
          }
          if (!res.ok) {
            setStatus('err', '保存失败：' + (res.error || res.message || '服务端拒绝了该配置'));
            return;
          }
          /* 保存成功：清空输入框中的 Key（绝不驻留），保留对话与当前会话标识 */
          ui.inputApiKey.value = '';
          formDirty = false;
          cleanupStreamOverlays();
          app.sfxOk();
          return fetchSettings(true).then(function () {
            renderModelCandidates();
            setStatus('ok', (res.message || '设置已保存生效') + '，下一条消息将接着当前对话。');
          });
        })
        .catch(function (err) {
          setStatus('err', '保存请求失败：' + String((err && err.message) || err));
        })
        .finally(function () {
          setButtonsDisabled(false);
        });
    }

    function resetSession(opts) {
      var options = opts || {};
      var fromMenu = !!options.fromMenu;
      if (!fromMenu && (busyReq || !app.confirmReset())) return Promise.resolve();
      if (!fromMenu) {
        setButtonsDisabled(true);
        setStatus('info', '正在重置会话…');
      }
      cleanupStreamOverlays();
      app.stopStreamIfBusy();

      return postJson('/reset', {})
        .then(function (res) {
          if (res && res.ok === false && serverReachable !== false) {
            if (!fromMenu) setStatus('err', '重置失败：' + (res.error || res.message || '未知错误'));
            return false;
          }
          app.clearContext(!fromMenu);
          app.sfxOk();
          if (!fromMenu) {
            setStatus('ok', (res && res.message) ? res.message : '已重置服务端会话并清空旧聊天上下文。');
          }
          return true;
        })
        .catch(function () {
          /* 离线时仍允许清空本地对话上下文 */
          app.clearContext(!fromMenu);
          if (!fromMenu) {
            setStatus('info', '本地对话上下文已清空（当前未连接后端服务）。');
          }
          return true;
        })
        .finally(function () {
          if (!fromMenu) setButtonsDisabled(false);
        });
    }

    function chooseBackend(next) {
      if (formState.backend === next) return;
      formState.backend = next;
      if (next !== 'acp') formState.work = false;
      ui.inputApiKey.value = '';
      candidateModels = [];
      formState.model = next === serverState.backend ? serverState.model :
        (next === 'acp' || next === 'agy' ? 'gemini-4-carbon-high' : '');
      ui.inputModel.value = formState.model;
    }

    function bindPanelEvents() {
      ui.segBackend.addEventListener('click', function (e) {
        var b = e.target.closest('button');
        if (!b) return;
        formDirty = true;
        chooseBackend(b.dataset.v);
        app.sfxOk();
        syncFormVisibility();
      });

      ui.segApiStyle.addEventListener('click', function (e) {
        var b = e.target.closest('button');
        if (!b) return;
        formDirty = true;
        formState.apiStyle = b.dataset.v;
        app.sfxOk();
        syncFormVisibility();
      });

      ui.segWork.addEventListener('click', function (e) {
        var b = e.target.closest('button');
        if (!b) return;
        formDirty = true;
        formState.work = b.dataset.v === 'work';
        if (formState.work) chooseBackend('acp');
        if (formState.work && !ui.inputWorkspace.value.trim() && serverState.workspace) {
          formState.workspace = serverState.workspace;
          ui.inputWorkspace.value = serverState.workspace;
        }
        app.sfxOk();
        syncFormVisibility();
      });

      ui.inputModel.addEventListener('input', function () {
        formDirty = true;
        formState.model = ui.inputModel.value.trim();
        [].forEach.call(ui.modelChips.querySelectorAll('.c-chip'), function (c) {
          c.classList.toggle('on', c.textContent === formState.model);
        });
      });

      ui.selectModel.addEventListener('change', function () {
        if (!ui.selectModel.value) return;
        formDirty = true;
        formState.model = ui.selectModel.value;
        ui.inputModel.value = formState.model;
        renderModelCandidates();
      });

      ui.inputApiBase.addEventListener('input', function () {
        formDirty = true;
        ui.inputApiKey.value = '';
        formState.apiBase = ui.inputApiBase.value.trim();
      });

      ui.inputWorkspace.addEventListener('input', function () {
        formDirty = true;
        formState.workspace = ui.inputWorkspace.value.trim();
        syncFormVisibility();
      });

      ui.btnUseServerWs.addEventListener('click', function () {
        if (!serverState.workspace) return;
        formDirty = true;
        formState.workspace = serverState.workspace;
        ui.inputWorkspace.value = serverState.workspace;
        syncFormVisibility();
      });

      ui.btnRefresh.addEventListener('click', function () {
        setStatus('info', '正在刷新连接状态…');
        fetchSettings(false).then(function (j) {
          setStatus(j ? 'ok' : 'err', j ? '状态已刷新。' : '未检测到本机后端服务。');
        });
      });

      ui.btnTest.addEventListener('click', handleTest);
      ui.btnSave.addEventListener('click', handleSave);
      ui.btnReset.addEventListener('click', function () { resetSession({ fromMenu: false }); });
      ui.btnBack.addEventListener('click', function () { app.closeConn(); });
    }

    if (skinBeEl) {
      skinBeEl.addEventListener('click', function () {
        app.closeSkinPanel();
        app.openConn();
      });
    }

    /* ---------- 聊天 SSE 工具旁白与权限审批（严格 textContent，忙时可点，结束/终止必清理） ---------- */
    function showToolNarration(text) {
      if (!toolBar) return;
      var cleanText = String(text || '').replace(/\s+/g, ' ').trim();
      if (!cleanText) return;
      toolStepCount += 1;
      toolHistory.push(toolStepCount + '. ' + cleanText);
      clearChildren(toolBar);
      var prefix = el('span', 'tb-prefix', '◇ 动作' + (toolStepCount > 1 ? ' (' + toolStepCount + ')' : ''));
      var body = el('span', 'tb-text', cleanText);
      toolBar.appendChild(prefix);
      toolBar.appendChild(body);
      toolBar.title = toolHistory.join('\n');
      toolBar.hidden = false;
    }

    function clearTools() {
      toolStepCount = 0;
      toolHistory = [];
      if (!toolBar) return;
      clearChildren(toolBar);
      toolBar.title = '';
      toolBar.hidden = true;
    }

    function removePermissionCard(id) {
      var key = String(id);
      var entry = activePerms[key];
      if (entry && entry.card && entry.card.parentNode) {
        entry.card.parentNode.removeChild(entry.card);
      }
      delete activePerms[key];
      if (permDock && !permDock.firstChild) {
        permDock.hidden = true;
      }
    }

    function clearPermissions() {
      Object.keys(activePerms).forEach(function (k) {
        removePermissionCard(k);
      });
      activePerms = Object.create(null);
      if (permDock) {
        clearChildren(permDock);
        permDock.hidden = true;
      }
    }

    function cleanupStreamOverlays() {
      clearPermissions();
      clearTools();
    }

    function showPermissionPrompt(perm) {
      if (!permDock || !perm || perm.id === undefined || perm.id === null) return;
      var permId = String(perm.id);
      if (activePerms[permId]) {
        removePermissionCard(permId);
      }

      var card = el('div', 'perm-card');
      card.addEventListener('click', function (e) { e.stopPropagation(); });

      var head = el('div', 'perm-head');
      head.appendChild(el('span', 'perm-tag', '权 限 确 认'));
      card.appendChild(head);

      var titleEl = el('div', 'perm-title', perm.title ? String(perm.title) : '请求执行受控操作');
      card.appendChild(titleEl);

      var optsWrap = el('div', 'perm-opts');
      var errEl = el('div', 'perm-err', '');
      errEl.hidden = true;

      var rawOpts = Array.isArray(perm.options) && perm.options.length
        ? perm.options
        : [
            { optionId: 'allow_once', name: '允许', kind: 'allow_once' },
            { optionId: 'reject_once', name: '拒绝', kind: 'reject_once' }
          ];

      var buttons = [];
      rawOpts.forEach(function (opt) {
        if (!opt || opt.optionId === undefined || opt.optionId === null) return;
        var optId = String(opt.optionId);
        var optName = opt.name ? String(opt.name) : optId;
        var kind = String(opt.kind || optId).toLowerCase();
        var cls = 'perm-btn';
        if (kind.indexOf('reject') >= 0 || kind.indexOf('deny') >= 0 || kind.indexOf('cancel') >= 0) {
          cls += ' is-reject';
        } else if (kind.indexOf('allow') >= 0 || kind.indexOf('approve') >= 0) {
          cls += ' is-allow';
        }
        var btn = el('button', cls, optName);
        btn.type = 'button';
        btn.addEventListener('click', function (e) {
          e.preventDefault();
          e.stopPropagation();
          errEl.hidden = true;
          buttons.forEach(function (b) { b.disabled = true; });
          postJson('/permission', { id: perm.id, optionId: opt.optionId })
            .then(function (res) {
              if (res && res.ok === false) {
                throw new Error(res.error || res.message || '权限提交失败');
              }
              app.sfxOk();
              removePermissionCard(permId);
              showToolNarration('已回应权限：' + optName);
            })
            .catch(function (err) {
              if (!activePerms[permId]) return;
              buttons.forEach(function (b) { b.disabled = false; });
              errEl.textContent = '提交失败：' + String((err && err.message) || err);
              errEl.hidden = false;
            });
        });
        buttons.push(btn);
        optsWrap.appendChild(btn);
      });

      card.appendChild(optsWrap);
      card.appendChild(errEl);
      activePerms[permId] = { card: card };
      permDock.appendChild(card);
      permDock.hidden = false;
      app.sfxOpen();
    }

    if (permDock) {
      permDock.addEventListener('click', function (e) { e.stopPropagation(); });
    }

    buildPanelDom();

    window.MahoyoConn = {
      refresh: function (forceSync) {
        setStatus('', '');
        return fetchSettings(!!forceSync);
      },
      onPanelOpen: function () {
        setStatus('', '');
        fetchSettings(false);
      },
      onPanelClose: function () {
        if (ui.inputApiKey) ui.inputApiKey.value = '';
        setStatus('', '');
      },
      resetSession: resetSession,
      onChatStart: function () {
        cleanupStreamOverlays();
      },
      onStreamOpen: function (ev) {
        if (ev && typeof ev.model === 'string' && ev.model) {
          serverState.model = ev.model;
          serverReachable = true;
          if (!parseActiveState(serverState).connected) {
            serverState.active = serverState.backend !== 'auto' ? serverState.backend : 'acp';
          }
          updateStatusBadges();
        }
      },
      onTool: function (txt) {
        if (connGuide && !connGuide.hidden) connGuide.hidden = true;
        showToolNarration(txt);
      },
      onPermission: function (perm) {
        if (connGuide && !connGuide.hidden) connGuide.hidden = true;
        showPermissionPrompt(perm);
      },
      onStreamEnd: function () {
        /* 流结束但打字机可能仍在吐字：立即清理所有未决权限框，工具旁白在打字结束或终止时一并清理 */
        clearPermissions();
      },
      onReplyFinish: function () {
        cleanupStreamOverlays();
      },
      onAbortOrError: function (isUnconfiguredErr) {
        cleanupStreamOverlays();
        if (isUnconfiguredErr) {
          guideDismissed = false;
          fetchSettings(false);
        }
      }
    };

    fetchSettings(true);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initConnection);
  } else {
    initConnection();
  }
})();
