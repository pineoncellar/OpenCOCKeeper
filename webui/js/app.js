/*- encoding: utf-8 -*/
/*
@File     :   app.js
@Desc     :   WebUI 核心状态管理 — Tab 路由 + SSE 连接 + 事件分派
@Note     :   全局单例 App 对象，各组件通过 App 访问共享状态
*/

const App = {
    // ====================================================================
    // 初始化
    // ====================================================================

    async init() {
        this.traceViewer = new TraceViewer();
        // 状态：TraceViewer 选中世界时回调——同步顶栏下拉 + 重连 SSE 过滤
        this.traceViewer.onWorldChange = (worldId) => this._onTraceWorldChange(worldId);
        this.stateInspector = null;   // 状态：Worlds 面板懒初始化（首次点击时才建）
        this.configEditor = null;     // 状态：Config 面板懒初始化
        this.promptEditor = null;     // 状态：提示词编辑器懒初始化
        this.gameClient = null;       // 状态：Game 面板懒初始化
        this._inspectorInited = false;
        this._configInited = false;
        this._gameInited = false;
        this._connStatus = document.getElementById('conn-status');
        this._statusTime = document.getElementById('status-time');
        this._worldFilter = document.getElementById('world-filter');
        this._knownWorlds = new Set();   // 已见过的 world_id 集合（填充下拉框）
        this._currentWorldFilter = '';   // 当前筛选的 world_id（'' = 全部）
        this._activeTab = 'trace';       // 当前激活的顶部 Tab

        this._initTabs();
        this._initWorldFilter();
        this._initSSE();
        // 状态：Trace 面板初始加载世界列表（REST 读回历史）
        this.traceViewer.init();
        this._startClock();
    },

    // 状态：TraceViewer 世界选择回调——同步下拉并重连 SSE（按世界过滤）
    _onTraceWorldChange(worldId) {
        this._currentWorldFilter = worldId || '';
        if (this._worldFilter) {
            this._worldFilter.value = this._currentWorldFilter;
        }
        this._initSSE();
    },

    // ====================================================================
    // Tab 路由
    // ====================================================================

    _initTabs() {
        const nav = document.getElementById('tab-nav');
        nav.addEventListener('click', (e) => {
            const btn = e.target.closest('.tab-btn');
            if (!btn || btn.disabled) return;

            // 状态：切换 Tab 激活状态
            document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');

            // 状态：切换面板可见性
            const tab = btn.dataset.tab;
            this._activeTab = tab;
            document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
            const panel = document.getElementById('panel-' + tab);
            if (panel) panel.classList.add('active');

            // 状态：Worlds 面板首次打开懒初始化，后续切回自动刷新世界列表与详情
            if (tab === 'worlds') {
                if (!this._inspectorInited) {
                    this._inspectorInited = true;
                    const container = document.getElementById('state-inspector-container');
                    if (container) {
                        this.stateInspector = new StateInspector(container);
                        this.stateInspector.init();
                    }
                } else if (this.stateInspector) {
                    this.stateInspector.refresh();
                }
            }

            // 状态：Config 面板首次打开时懒初始化配置编辑器与提示词编辑器
            if (tab === 'config' && !this._configInited) {
                this._configInited = true;
                const container = document.getElementById('config-editor-container');
                if (container) {
                    this.configEditor = new ConfigEditor(container);
                    this.configEditor.init();
                }
                const promptContainer = document.getElementById('prompt-editor-container');
                if (promptContainer) {
                    this.promptEditor = new PromptEditor(promptContainer);
                    this.promptEditor.init();
                }
                this._initConfigSubnav();
            }

            // 状态：Game 面板首次打开时懒初始化跑团终端，并联动 Worlds 实时刷新
            if (tab === 'game' && !this._gameInited) {
                this._gameInited = true;
                const container = document.getElementById('game-client-container');
                if (container) {
                    this.gameClient = new GameClient(container);
                    this.gameClient.onSessionChange = (data) => this._onGameSessionChange(data);
                    this.gameClient.init();
                }
            }
        });
    },

    // ====================================================================
    // Config 面板子 Tab（业务配置 / 提示词）
    // ====================================================================

    _initConfigSubnav() {
        const subnav = document.querySelector('#panel-config .config-subnav');
        if (!subnav) return;
        subnav.addEventListener('click', (e) => {
            const btn = e.target.closest('.config-subtab');
            if (!btn) return;
            const sub = btn.dataset.subtab;
            // 状态：切换子 Tab 激活态与容器可见性
            subnav.querySelectorAll('.config-subtab').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            const configBox = document.getElementById('config-editor-container');
            const promptBox = document.getElementById('prompt-editor-container');
            if (configBox) configBox.style.display = sub === 'config' ? '' : 'none';
            if (promptBox) promptBox.style.display = sub === 'prompts' ? '' : 'none';
        });
    },

    // ====================================================================
    // 世界筛选
    // ====================================================================

    _initWorldFilter() {
        if (!this._worldFilter) return;
        this._worldFilter.addEventListener('change', () => {
            const value = this._worldFilter.value;
            if (value) {
                // 状态：下拉选中某世界 → 联动左侧列表选中并重连 SSE
                this.traceViewer.selectWorld(value);
            } else {
                // 状态：全部世界 → 仅重连 SSE（不过滤），左侧列表视图不动
                this._currentWorldFilter = '';
                this._initSSE();
            }
        });
    },

    _trackWorld(worldId, { refreshInspector = true } = {}) {
        // 状态：把新出现的 world_id 加入下拉框选项并刷新左侧世界列表（排除空 world）
        if (!worldId) return;
        if (!this._knownWorlds.has(worldId)) {
            this._knownWorlds.add(worldId);
            // 状态：SSE 出现新世界 → 同步刷新 Trace 与 Worlds 两处世界列表（兼容 CLI 开团）
            this.traceViewer.loadWorlds();
            if (refreshInspector && this.stateInspector) {
                this.stateInspector.refresh({ reloadDetail: this._activeTab === 'worlds' });
            }
        }
        if (!this._worldFilter) return;
        const exists = Array.from(this._worldFilter.options).some(o => o.value === worldId);
        if (exists) return;
        const opt = document.createElement('option');
        opt.value = worldId;
        opt.textContent = `世界: ${worldId}`;
        this._worldFilter.appendChild(opt);
    },

    _onGameSessionChange(data) {
        // 状态：跑团终端 /world start|load|delete|archive 后联动刷新 Worlds 面板
        if (data && data.world_id) {
            this._trackWorld(data.world_id, { refreshInspector: false });
        }
        if (this.stateInspector) {
            this.stateInspector.refresh({ reloadDetail: this._activeTab === 'worlds' });
        }
    },

    // ====================================================================
    // SSE 连接
    // ====================================================================

    _initSSE() {
        if (this.sse) {
            this.sse.disconnect();
        }
        // 状态：带世界过滤的连接 URL
        const url = this._currentWorldFilter
            ? `/api/trace/stream?world_id=${encodeURIComponent(this._currentWorldFilter)}`
            : '/api/trace/stream';
        this.sse = new SSEClient(url, {
            onEvent: (data) => this._onTraceEvent(data),
            onStatus: (status) => this._onConnStatus(status),
            onError: (err) => console.warn('SSE error:', err),
        });
        this.sse.connect();
    },

    _onTraceEvent(event) {
        // 状态：记录世界并转发给 TraceViewer；Worlds 面板可见时同步落库后的状态变化
        this._trackWorld(event.world_id || '');
        this.traceViewer.pushEvent(event);
        if (
            this.stateInspector
            && this._activeTab === 'worlds'
            && (event.event_type === 'narration' || event.event_type === 'storylets_updated')
        ) {
            this.stateInspector.refresh({ reloadDetail: true });
        }
    },

    _onConnStatus(status) {
        const el = this._connStatus;
        el.textContent = status === 'connected' ? '● 已连接' :
            status === 'connecting' ? '● 连接中' : '● 已断开';
        el.className = 'conn-status ' + status;
    },

    // ====================================================================
    // 时钟
    // ====================================================================

    _startClock() {
        const update = () => {
            const now = new Date();
            this._statusTime.textContent = now.toLocaleTimeString('zh-cn');
        };
        update();
        setInterval(update, 10000);
    },
};

// ====================================================================
// 入口
// ====================================================================

document.addEventListener('DOMContentLoaded', () => App.init());