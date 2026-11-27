/* 监控墙：4/6/9/16 分屏、点击/拖拽上墙、布局记忆 */
(function () {
    var LS_KEY = 'chaoxi.wall.v1';
    var FIT_KEY = 'chaoxi.wall.fit';
    var RATIO_KEY = 'chaoxi.wall.ratio';
    var CAP = { 1: 1, 4: 4, 6: 6, 9: 9, 16: 16 };
    var EASY_PLAYER_SRC = '/static/lib/easyPlayer/js/easyplayer-pro.js';

    var cameras = [];
    var groups = [];
    var byKey = {};
    var players = {};
    var easyLoading = null;
    var activeIdx = 0;

    // 后端会带 online（按 ZLM 实际在线流计算）；老接口没有时退回 forward_state。
    function camOnline(camera) {
        if (!camera) return false;
        return typeof camera.online === 'boolean' ? camera.online : camera.forward_state == 1;
    }
    var statusTimer = null;
    var resizeTimer = null;
    var resizeTick = null;
    var gridRo = null;
    var state = loadState();
    var fitMode = (function () {
        try { return localStorage.getItem(FIT_KEY) === 'cover' ? 'cover' : 'contain'; }
        catch (e) { return 'contain'; }
    })();
    var ratioMode = (function () {
        try {
            var v = localStorage.getItem(RATIO_KEY);
            return (v === 'auto' || v === '4:3') ? v : '16:9';
        } catch (e) { return '16:9'; }
    })();

    function $(sel, root) { return (root || document).querySelector(sel); }
    function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

    function loadState() {
        try {
            var raw = JSON.parse(localStorage.getItem(LS_KEY) || '{}');
            var layout = CAP[raw.layout] ? raw.layout : 4;
            var cells = new Array(16).fill(null);
            if (Array.isArray(raw.cells)) {
                for (var i = 0; i < Math.min(16, raw.cells.length); i++) {
                    var item = raw.cells[i];
                    if (item && item.app && item.name) cells[i] = item;
                }
            }
            return { layout: layout, cells: cells };
        } catch (e) {
            return { layout: 4, cells: new Array(16).fill(null) };
        }
    }

    function saveState() {
        try {
            localStorage.setItem(LS_KEY, JSON.stringify({ layout: state.layout, cells: state.cells }));
        } catch (e) {}
    }

    function cellKey(item) { return item ? item.app + '/' + item.name : ''; }

    function ensureEasyPlayer() {
        if (window.EasyPlayerPro) return Promise.resolve();
        if (easyLoading) return easyLoading;
        easyLoading = new Promise(function (resolve, reject) {
            var script = document.createElement('script');
            script.src = EASY_PLAYER_SRC;
            script.onload = function () { resolve(); };
            script.onerror = function () { easyLoading = null; reject(new Error('播放器脚本加载失败')); };
            document.head.appendChild(script);
        });
        return easyLoading;
    }

    function grid() { return document.getElementById('wallGrid'); }

    function cellEl(idx) { return $('.wall-cell[data-idx="' + idx + '"]'); }

    function tip(idx, icon, text, sub) {
        var el = cellEl(idx);
        if (!el) return;
        var box = $('.wall-cell-tip', el);
        if (!box) return;
        box.innerHTML = '<div class="tip-icon">' + icon + '</div><div>' + text + '</div>'
            + (sub ? '<div class="tip-sub">' + sub + '</div>' : '');
        el.classList.remove('is-playing');
    }

    // 每个格子的运行态。放在 players 外面，destroy 播放器后重连参数仍然保留，
    // 这样才能“记住哪条线路能出帧”“失败几次了”“上一次的画面”。
    var cells = {};
    var retryGateAt = 0;

    function rt(idx) {
        if (!cells[idx]) {
            cells[idx] = {
                gen: 0, urlIndex: 0, urlFails: 0, failCount: 0,
                candLen: 4, retry: null, hasFrame: false, poster: '', frameAt: 0,
                proto: '', reconnects: 0, lastReason: '', connectedAt: 0
            };
        }
        return cells[idx];
    }

    function resetRuntime(idx) {
        var st = rt(idx);
        if (st.retry) { clearTimeout(st.retry); st.retry = null; }
        st.gen += 1;
        st.urlIndex = 0;
        st.urlFails = 0;
        st.failCount = 0;
        st.candLen = 4;
        st.hasFrame = false;
        st.poster = '';
        st.frameAt = 0;
        st.proto = '';
        st.reconnects = 0;
        st.lastReason = '';
        st.connectedAt = 0;
    }

    // 重连前抓一帧，重连期间用静态图垫底，避免整格闪成“正在连接”。
    function capturePoster(idx) {
        var st = rt(idx);
        var el = cellEl(idx);
        var video = el ? $('video', el) : null;
        if (!video || !video.videoWidth || !video.videoHeight) return;
        try {
            var canvas = document.createElement('canvas');
            canvas.width = video.videoWidth;
            canvas.height = video.videoHeight;
            canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
            st.poster = canvas.toDataURL('image/jpeg', 0.6);
        } catch (e) {}
    }

    function applyPoster(idx) {
        var st = rt(idx);
        var el = cellEl(idx);
        var poster = el ? $('.wall-cell-poster', el) : null;
        if (!poster || !st.poster) return;
        poster.style.backgroundImage = 'url("' + st.poster + '")';
        poster.style.backgroundSize = fitMode === 'cover' ? 'cover' : 'contain';
        poster.style.display = 'block';
    }

    function clearPoster(idx) {
        var st = rt(idx);
        st.poster = '';
        var el = cellEl(idx);
        var poster = el ? $('.wall-cell-poster', el) : null;
        if (poster) {
            poster.style.backgroundImage = '';
            poster.style.display = 'none';
        }
    }

    function setReconnecting(idx, on, text) {
        var el = cellEl(idx);
        if (!el) return;
        el.classList.toggle('is-reconnecting', !!on);
        var badge = $('.wall-cell-retry', el);
        if (badge) {
            badge.textContent = text || '重连中…';
            badge.style.display = on ? '' : 'none';
        }
    }

    function stopCell(idx, opts) {
        var item = players[idx];
        if (item && item.watchdog) {
            try { item.watchdog.stop(); } catch (e) {}
        }
        if (item && item.player) {
            destroyPlayer(item.player);
        }
        delete players[idx];
        var el = cellEl(idx);
        if (!el) return;
        el.classList.remove('is-playing');
        if (!opts || !opts.keepFrame) {
            el.classList.remove('is-reconnecting');
            var body = $('.wall-cell-body', el);
            if (body) {
                body.innerHTML = '';
                body.style.backgroundImage = '';
            }
            var poster = $('.wall-cell-poster', el);
            if (poster) {
                poster.style.backgroundImage = '';
                poster.style.display = 'none';
            }
        }
    }

    // EasyPlayer 的 destroy() 返回 Promise，内部关闭解码器时会以 undefined
    // reject；不接住就会在控制台刷 Uncaught (in promise) undefined。
    function destroyPlayer(player) {
        if (!player) return;
        try {
            var p = player.destroy();
            if (p && typeof p.catch === 'function') p.catch(function () {});
        } catch (e) {}
    }

    function dropPerformancePanel(body) {
        if (!body) return;
        var panel = body.querySelector('.easyplayer-performance-panel');
        if (panel && panel.parentNode) panel.parentNode.removeChild(panel);
    }

    function stopAll() {
        Object.keys(players).forEach(function (idx) { stopCell(Number(idx)); });
        Object.keys(cells).forEach(function (idx) {
            if (cells[idx].retry) {
                clearTimeout(cells[idx].retry);
                cells[idx].retry = null;
            }
        });
    }

    function scheduleRetry(idx, assignment) {
        var st = rt(idx);
        if (st.retry) clearTimeout(st.retry);
        var gen = st.gen;
        // 失败越多退避越久：3s → 6s → 12s → 24s → 30s（上限）
        var step = Math.max(0, Math.min(st.failCount - 1, 4));
        var delay = Math.min(30000, 3000 * Math.pow(2, step));
        delay += Math.floor(Math.random() * 800);
        // 全局节流：多路同时掉线时把重连摊开，避免 16 路齐刷刷重建把服务打满
        var at = Math.max(Date.now() + delay, retryGateAt);
        retryGateAt = at + 250;
        st.retry = setTimeout(function () {
            st.retry = null;
            if (st.gen !== gen) return;
            if (state.cells[idx] !== assignment) return;
            playCell(idx);
        }, Math.max(0, at - Date.now()));
    }

    function failCell(idx, assignment, text, st, gen) {
        if (st.gen !== gen) return;
        st.failCount += 1;
        st.urlFails += 1;
        // 连续两次都出不了帧才换线路；能出帧的地址不再被无脑轮换
        if (st.urlFails >= 2 && st.candLen > 1) {
            st.urlIndex = (st.urlIndex + 1) % st.candLen;
            st.urlFails = 0;
        }
        st.lastReason = text || '连接失败';
        if (st.hasFrame) {
            setReconnecting(idx, true, '重连中…');
            if (!st.poster) applyPoster(idx);
        } else {
            setReconnecting(idx, false);
            tip(idx, '○', text, '等待自动重连');
        }
        scheduleRetry(idx, assignment);
    }

    function playCell(idx, urlIndex) {
        var assignment = state.cells[idx];
        var el = cellEl(idx);
        if (!assignment || !el) return;
        var st = rt(idx);
        var gen = ++st.gen;
        if (st.retry) { clearTimeout(st.retry); st.retry = null; }
        var keepFrame = st.hasFrame;
        if (keepFrame) st.reconnects += 1;
        if (keepFrame) capturePoster(idx);
        stopCell(idx, { keepFrame: keepFrame });
        if (keepFrame) {
            applyPoster(idx);
            setReconnecting(idx, true, '重连中…');
        } else {
            setReconnecting(idx, false);
            tip(idx, '◌', '正在连接…', assignment.nickname || assignment.name);
        }

        function alive() {
            return st.gen === gen && state.cells[idx] === assignment;
        }

        Api.get('/stream/openPlayer', { app: assignment.app, name: assignment.name }).then(function (res) {
            if (!alive()) return;
            if (!res || res.code !== 1000) {
                failCell(idx, assignment, '获取流信息失败', st, gen);
                return;
            }
            var info = (res.info && res.info.stream) || {};
            if (info.is_online != 1) {
                failCell(idx, assignment, '无信号', st, gen);
                return;
            }
            // 优先 WebSocket 长连接，HTTP-MP4 放最后：部分浏览器会把它当成
            // 有限长度的文件，播到结尾触发 ended。
            var sources = [
                { url: info.wsMp4Url, label: 'WS-FMP4' },
                { url: info.wsFlvUrl, label: 'WS-FLV' },
                // HTTP-MP4（fMP4）在反向代理下最稳；HTTP-FLV 在部分 ZLM 版本
                // 会迟迟不吐数据，放最后避免每次起播先干等一轮超时。
                { url: info.httpMp4Url, label: 'HTTP-MP4' },
                { url: info.httpFlvUrl, label: 'HTTP-FLV' }
            ].filter(function (x) { return !!x.url; });
            var candidates = sources.map(function (x) { return x.url; });
            if (!candidates.length) {
                failCell(idx, assignment, '没有可播放地址', st, gen);
                return;
            }
            st.candLen = candidates.length;
            var wanted = parseInt(urlIndex, 10);
            if (!isNaN(wanted) && wanted >= 0) st.urlIndex = wanted;
            var index = st.urlIndex % candidates.length;
            st.urlIndex = index;
            st.candLabels = sources.map(function (x) { return x.label; });
            st.proto = sources[index].label;
            var url = candidates[index];
            ensureEasyPlayer().then(function () {
                if (!alive()) return;
                var body = freshCellBody(el);
                var player = new EasyPlayerPro({
                    container: body,
                    videoBuffer: 0.3,
                    decoder: '/static/lib/easyPlayer/js/decoder-pro.js',
                    isResize: true,
                    loadingText: '',
                    debug: false,
                    useMSE: true,
                    useWCS: false,
                    hasAudio: false,
                    isNotMute: false,
                    showBandwidth: false,
                    operateBtns: {
                        // EasyPlayer 在 play/audio 等按钮全关时不会创建控件 DOM，
                        // 但播放状态回调仍访问 MSE 单选框，导致 null.checked。
                        // 保留 play 生成控件结构，界面由 CSS 隐藏。
                        fullscreen: false, screenshot: false, play: true,
                        audio: false, ptz: false
                    },
                    // 播放器内建的重连会和看门狗叠加，导致每 12 秒闪一次“正在连接”；
                    // 统一交给 PlayerWatchdog 单点决策。
                    timeout: 30,
                    loadingTimeout: 30,
                    heartTimeout: 30,
                    loadingTimeoutReplay: false,
                    heartTimeoutReplay: false,
                    widthOrHeightChangeReplay: false,
                    replayShowLoadingIcon: false,
                    forceNoOffscreen: true
                });
                players[idx] = {
                    player: player, watchdog: null, startedAt: Date.now(), gen: gen
                };
                dropPerformancePanel(body);
                ensureCellResizeObserver(idx);
                var playing = player.play(url);
                if (playing && typeof playing.catch === 'function') {
                    playing.catch(function (err) {
                        // EasyPlayer 的 play() 会在切换/缓冲期间以 undefined
                        // reject，但视频随后往往能正常出帧。这里只记录原因，
                        // 是否真正失败交给 waitFrame 和看门狗判断，避免重连风暴。
                        st.playError = (err && (err.message || err.msg)) || '';
                    });
                }
                schedulePin(idx);
                // 布局切换后容器尺寸刚变化，延迟校正一次，避免画面按旧尺寸渲染
                setTimeout(function () {
                    if (players[idx] && players[idx].player === player) {
                        try { player.resize(); } catch (e) {}
                        fitVideo(idx);
                    }
                }, 400);
                waitFrame(idx, assignment, player, gen, Date.now());
            }).catch(function (err) {
                if (!alive()) return;
                failCell(idx, assignment,
                    (err && (err.message || err.msg)) || '播放器初始化失败', st, gen);
            });
        }).catch(function () {
            if (!alive()) return;
            failCell(idx, assignment, '获取流信息失败', st, gen);
        });
    }

    function waitFrame(idx, assignment, player, gen, startedAt) {
        var st = rt(idx);
        if (st.gen !== gen) return;
        var item = players[idx];
        if (!item || item.player !== player) return;
        var el = cellEl(idx);
        if (!el) return;
        fitVideo(idx);
        var video = $('video', el);
        if (video && video.videoWidth > 0 && video.readyState >= 3) {
            st.hasFrame = true;
            st.frameAt = Date.now();
            st.connectedAt = Date.now();
            st.urlFails = 0;
            clearPoster(idx);
            setReconnecting(idx, false);
            el.classList.add('is-playing');
            attachWatchdog(idx, el, assignment, gen);
            return;
        }
        // 首次出帧给 22 秒（H.265 转码副本启动慢），已出过帧的重连给 14 秒
        var limit = st.hasFrame ? 14000 : 22000;
        if (Date.now() - startedAt > limit) {
            if (st.gen !== gen) return;
            capturePoster(idx);
            stopCell(idx, { keepFrame: st.hasFrame });
            if (st.hasFrame) applyPoster(idx);
            failCell(idx, assignment, '加载超时', st, gen);
            return;
        }
        setTimeout(function () {
            if (st.gen !== gen) return;
            if (!players[idx] || players[idx].player !== player) return;
            if (!state.cells[idx] || cellKey(state.cells[idx]) !== cellKey(assignment)) return;
            waitFrame(idx, assignment, player, gen, startedAt);
        }, 400);
    }

    function attachWatchdog(idx, el, assignment, gen) {
        var item = players[idx];
        if (!item || item.watchdog || !window.PlayerWatchdog) return;
        if (item.gen !== gen) return;
        item.watchdog = window.PlayerWatchdog.attach(el, function (reason) {
            if (item.gen !== gen) return;
            if (!state.cells[idx] || cellKey(state.cells[idx]) !== cellKey(assignment)) return;
            restartCell(idx, reason);
        }, { stallMs: 12000, graceMs: 15000, interval: 1000 });
    }

    function restartCell(idx, reason) {
        var assignment = state.cells[idx];
        if (!assignment) return;
        var st = rt(idx);
        var gen = ++st.gen;
        st.lastReason = reason === 'ended' ? '流结束(ended)' : '无新帧(看门狗)';
        // 直播流出现 ended，多半是选到了有限长度的 HTTP-MP4 地址；换下一个候选，
        // 否则会一直卡在“连上 16 秒就结束”的循环里。
        if (reason === 'ended' && st.candLen > 1) {
            st.urlIndex = (st.urlIndex + 1) % st.candLen;
            st.urlFails = 0;
        }
        // 只有稳定播放超过 1 分钟才清空失败计数，避免“出一帧就断”的源
        // 反复以最短间隔重连。
        if (st.frameAt && Date.now() - st.frameAt > 60000) st.failCount = 0;
        st.failCount += 1;
        capturePoster(idx);
        stopCell(idx, { keepFrame: true });
        st.hasFrame = true;
        applyPoster(idx);
        setReconnecting(idx, true, reason === 'ended' ? '信号中断，重连中…' : '画面卡住，重连中…');
        if (st.retry) clearTimeout(st.retry);
        var step = Math.max(0, Math.min(st.failCount - 1, 4));
        var delay = Math.min(20000, 1500 * Math.pow(2, step));
        st.retry = setTimeout(function () {
            st.retry = null;
            if (st.gen !== gen) return;
            if (state.cells[idx] === assignment) playCell(idx);
        }, delay + Math.floor(Math.random() * 800));
    }

    function resizeAll() {
        applyGridRatio();
        Object.keys(players).forEach(function (idx) {
            var p = players[idx] && players[idx].player;
            if (p && typeof p.resize === 'function') {
                try { p.resize(); } catch (e) {}
            }
            fitVideo(Number(idx));
        });
    }

    function layoutDims(layout) {
        if (layout === 6) return { cols: 3, rows: 2 };
        if (layout === 9) return { cols: 3, rows: 3 };
        if (layout === 16) return { cols: 4, rows: 4 };
        if (layout === 4) return { cols: 2, rows: 2 };
        return { cols: 1, rows: 1 };
    }

    // 锁定格子比例后，网格按“能放下的最大比例框”居中排布：
    // 同样 16:9 的码流在任何窗口/显示器上都刚好铺满格子，不会再出现上下黑边。
    function applyGridRatio() {
        var g = grid();
        if (!g) return;
        if (ratioMode === 'auto') {
            g.classList.remove('ratio-locked');
            g.style.gridTemplateColumns = '';
            g.style.gridTemplateRows = '';
            g.style.justifyContent = '';
            g.style.alignContent = '';
            return;
        }
        var dims = layoutDims(state.layout);
        var gap = 6;
        var pad = 6;
        var availW = g.clientWidth - pad * 2 - gap * (dims.cols - 1);
        var availH = g.clientHeight - pad * 2 - gap * (dims.rows - 1);
        if (availW <= 0 || availH <= 0) return;
        var ratio = ratioMode === '16:9' ? 16 / 9 : 4 / 3;
        var cellW = Math.min(availW / dims.cols, (availH / dims.rows) * ratio);
        var cellH = cellW / ratio;
        cellW = Math.max(40, Math.floor(cellW));
        cellH = Math.max(30, Math.floor(cellH));
        g.classList.add('ratio-locked');
        g.style.gridTemplateColumns = 'repeat(' + dims.cols + ', ' + cellW + 'px)';
        g.style.gridTemplateRows = 'repeat(' + dims.rows + ', ' + cellH + 'px)';
        g.style.justifyContent = 'center';
        g.style.alignContent = 'center';
    }

    function setRatioMode(mode) {
        ratioMode = (mode === '16:9' || mode === '4:3') ? mode : 'auto';
        try { localStorage.setItem(RATIO_KEY, ratioMode); } catch (e) {}
        var sel = document.getElementById('wallRatio');
        if (sel && sel.value !== ratioMode) sel.value = ratioMode;
        applyGridRatio();
        setTimeout(resizeAll, 60);
    }

    function fitVideo(idx) {
        var el = cellEl(idx);
        if (!el) return;
        $$('video', el).forEach(function (v) {
            protectVideo(v);
            pinVideo(v);
        });
    }

    // EasyPlayer 构造时会给容器打 data-easy-prov 标记，destroy() 也不会清掉。
    // 复用同一个容器重建会直接抛 “container has been created”，所以每次
    // 起播都换一个全新的容器节点，旧节点的播放器/观察者一起被丢弃。
    function freshCellBody(el) {
        var old = $('.wall-cell-body', el);
        var body = document.createElement('div');
        body.className = 'wall-cell-body';
        if (old && old.parentNode) old.parentNode.replaceChild(body, old);
        else el.appendChild(body);
        return body;
    }

    function pinVideo(v) {
        if (!v || !v.style) return;
        var st = v.style;
        var want = {
            position: 'absolute', left: '0px', top: '0px',
            width: '100%', height: '100%',
            padding: '0px', margin: '0px', border: '0px',
            transform: 'none', 'object-fit': fitMode, background: '#050b14'
        };
        Object.keys(want).forEach(function (k) {
            // 只有值确实不同才写，避免触发 MutationObserver 自循环
            if (st.getPropertyValue(k) === want[k] && st.getPropertyPriority(k) === 'important') return;
            try { st.setProperty(k, want[k], 'important'); } catch (e) { st[k] = want[k]; }
        });
    }

    // EasyPlayer 会按自己的缩放逻辑给 video 打 left/top/padding/object-fit 内联样式，
    // 播放中还会再次套用，导致画面左侧出现固定黑边。这里用内联 !important 锁定，
    // 并监听样式变更即时纠正。
    function protectVideo(v) {
        if (!v || v.__cxPin) return;
        v.__cxPin = true;
        pinVideo(v);
        ['loadedmetadata', 'resize', 'playing'].forEach(function (ev) {
            v.addEventListener(ev, function () { pinVideo(v); });
        });
        try {
            var busy = false;
            var obs = new MutationObserver(function () {
                if (busy) return;
                busy = true;
                pinVideo(v);
                busy = false;
            });
            obs.observe(v, { attributes: true, attributeFilter: ['style'] });
            v.__cxPinObs = obs;
        } catch (e) {}
    }

    function schedulePin(idx) {
        [0, 150, 400, 900, 1800, 3200, 6000].forEach(function (ms) {
            setTimeout(function () {
                if (players[idx]) fitVideo(idx);
            }, ms);
        });
    }

    function ensureCellResizeObserver(idx) {
        var el = cellEl(idx);
        if (!el || el.__cxRO) return;
        try {
            el.__cxRO = new ResizeObserver(function () { fitVideo(idx); });
            el.__cxRO.observe(el);
        } catch (e) {}
    }

    function applyFitMode() {
        var btn = document.getElementById('wallFit');
        var g = grid();
        if (g) g.classList.toggle('fit-cover', fitMode === 'cover');
        if (btn) {
            btn.textContent = fitMode === 'cover' ? '填充' : '适应';
            btn.title = fitMode === 'cover'
                ? '当前：铺满窗口（可能裁边），点击切换为完整画面'
                : '当前：完整画面（可能有黑边），点击切换为铺满窗口';
        }
        Object.keys(players).forEach(function (k) {
            fitVideo(Number(k));
            applyPoster(Number(k));
        });
    }

    function toggleFitMode() {
        fitMode = fitMode === 'cover' ? 'contain' : 'cover';
        try { localStorage.setItem(FIT_KEY, fitMode); } catch (e) {}
        applyFitMode();
    }

    var layoutEpoch = 0;

    // 批量起播时稍微错开，避免 16 路同时向媒体服务要流。
    function playAllUsed(cap) {
        var epoch = ++layoutEpoch;
        for (var i = 0; i < cap; i++) {
            if (!state.cells[i]) continue;
            (function (idx) {
                setTimeout(function () {
                    if (epoch !== layoutEpoch) return;
                    if (state.cells[idx]) playCell(idx);
                }, idx * 90);
            })(i);
        }
    }

    function renderGrid() {
        stopAll();
        layoutEpoch += 1;
        for (var r = 0; r < 16; r++) resetRuntime(r);
        activeIdx = Math.min(activeIdx, CAP[state.layout] - 1);
        var g = grid();
        g.setAttribute('data-layout', String(state.layout));
        g.innerHTML = '';
        for (var i = 0; i < CAP[state.layout]; i++) {
            var cell = document.createElement('div');
            cell.className = 'wall-cell' + (i === activeIdx ? ' active' : '');
            cell.setAttribute('data-idx', String(i));
            cell.innerHTML =
                '<div class="wall-cell-head">'
                + '<span class="wall-cell-title"></span>'
                + '<span class="wall-cell-badge" style="display:none">在线</span>'
                + '<button type="button" class="wall-cell-btn" data-act="full" title="全屏">⛶</button>'
                + '<button type="button" class="wall-cell-btn" data-act="close" title="关闭">×</button>'
                + '</div>'
                + '<div class="wall-cell-body"></div>'
                + '<div class="wall-cell-poster" style="display:none"></div>'
                + '<div class="wall-cell-retry" style="display:none"></div>'
                + '<div class="wall-cell-tip"><div class="tip-icon">＋</div><div>点击左侧摄像头</div>'
                + '<div class="tip-sub">或拖拽到窗口</div></div>';
            g.appendChild(cell);
        }
        bindGridEvents();
        renderCells();
        applyGridRatio();
    }

    function renderCells() {
        for (var i = 0; i < CAP[state.layout]; i++) {
            var el = cellEl(i);
            var item = state.cells[i];
            if (!el) continue;
            $('.wall-cell-title', el).textContent = item ? (item.nickname || item.name) : '';
            el.classList.toggle('active', i === activeIdx);
            if (item) {
                var online = camOnline(byKey[cellKey(item)]);
                var badge = $('.wall-cell-badge', el);
                badge.style.display = online ? '' : 'none';
            }
        }
        $$('.wall-cam').forEach(function (row) {
            var onWall = state.cells.slice(0, CAP[state.layout]).some(function (c) {
                return c && cellKey(c) === row.getAttribute('data-key');
            });
            row.classList.toggle('on-wall', onWall);
        });
        updateMeta();
    }

    function updateMeta() {
        var used = state.cells.slice(0, CAP[state.layout]).filter(Boolean).length;
        var meta = document.getElementById('wallMeta');
        if (meta) meta.innerHTML = '已上墙 <b>' + used + '</b> / ' + CAP[state.layout];
    }

    function setActive(idx) {
        activeIdx = idx;
        $$('.wall-cell').forEach(function (el) {
            el.classList.toggle('active', Number(el.getAttribute('data-idx')) === idx);
        });
    }

    function assign(item, idx) {
        var cap = CAP[state.layout];
        if (idx == null || idx < 0 || idx >= cap) {
            idx = -1;
            for (var i = 0; i < cap; i++) {
                if (!state.cells[i]) { idx = i; break; }
            }
            if (idx < 0) { showToast('窗口已占满，先关闭一路或切换更大布局', 'warning'); return; }
        }
        var key = cellKey(item);
        for (var j = 0; j < cap; j++) {
            if (state.cells[j] && cellKey(state.cells[j]) === key) {
                state.cells[j] = null;
                stopCell(j);
                resetRuntime(j);
                tip(j, '＋', '点击左侧摄像头', '或拖拽到窗口');
            }
        }
        state.cells[idx] = {
            app: item.app, name: item.name, code: item.code,
            nickname: item.nickname || item.name
        };
        saveState();
        setActive(idx);
        renderCells();
        playCell(idx);
    }

    function clearCell(idx) {
        state.cells[idx] = null;
        stopCell(idx);
        resetRuntime(idx);
        var el = cellEl(idx);
        if (el) {
            $('.wall-cell-body', el).innerHTML = '';
            $('.wall-cell-title', el).textContent = '';
            var retry = $('.wall-cell-retry', el);
            if (retry) retry.style.display = 'none';
            tip(idx, '＋', '点击左侧摄像头', '或拖拽到窗口');
        }
        saveState();
        renderCells();
    }

    function bindGridEvents() {
        $$('.wall-cell').forEach(function (cell) {
            var idx = Number(cell.getAttribute('data-idx'));
            cell.addEventListener('click', function (e) {
                if (e.target.closest('.wall-cell-btn')) return;
                setActive(idx);
            });
            cell.addEventListener('dblclick', function (e) {
                if (e.target.closest('.wall-cell-btn')) return;
                toggleFullscreen(cell);
            });
            cell.addEventListener('dragover', function (e) {
                e.preventDefault();
                cell.classList.add('drag-over');
            });
            cell.addEventListener('dragleave', function () {
                cell.classList.remove('drag-over');
            });
            cell.addEventListener('drop', function (e) {
                e.preventDefault();
                cell.classList.remove('drag-over');
                var key = e.dataTransfer.getData('text/plain');
                var cam = byKey[key];
                if (cam) assign(cam, idx);
            });
            var closeBtn = $('.wall-cell-btn[data-act="close"]', cell);
            if (closeBtn) {
                closeBtn.addEventListener('click', function (e) {
                    e.stopPropagation();
                    clearCell(idx);
                });
            }
            var fullBtn = $('.wall-cell-btn[data-act="full"]', cell);
            if (fullBtn) {
                fullBtn.addEventListener('click', function (e) {
                    e.stopPropagation();
                    toggleFullscreen(cell);
                });
            }
        });
    }

    function toggleFullscreen(el) {
        if (document.fullscreenElement) {
            document.exitFullscreen();
        } else if (el.requestFullscreen) {
            el.requestFullscreen();
        }
    }

    function switchLayout(layout) {
        if (!CAP[layout]) return;
        for (var i = CAP[layout]; i < 16; i++) {
            if (state.cells[i]) {
                state.cells[i] = null;
            }
        }
        state.layout = layout;
        saveState();
        updateLayoutButtons();
        renderGrid();
        playAllUsed(CAP[layout]);
        setTimeout(resizeAll, 500);
    }

    function updateLayoutButtons() {
        $$('.wall-layout-btn').forEach(function (btn) {
            btn.classList.toggle('active', Number(btn.getAttribute('data-layout')) === state.layout);
        });
    }

    function renderCameraList() {
        var box = document.getElementById('wallCamList');
        var keyword = (document.getElementById('wallSearch').value || '').trim().toLowerCase();
        var groupName = {};
        groups.forEach(function (g) { groupName[g.id] = g.name; });
        var filtered = cameras.filter(function (c) {
            if (!keyword) return true;
            return String(c.nickname || '').toLowerCase().indexOf(keyword) >= 0
                || String(c.code || '').toLowerCase().indexOf(keyword) >= 0;
        });
        var buckets = {};
        filtered.forEach(function (c) {
            var gid = c.camera_group_id || 0;
            (buckets[gid] = buckets[gid] || []).push(c);
        });
        var gids = Object.keys(buckets).sort(function (a, b) {
            if (Number(a) === 0) return 1;
            if (Number(b) === 0) return -1;
            return Number(a) - Number(b);
        });
        var html = '';
        gids.forEach(function (gid) {
            var rows = buckets[gid];
            var online = rows.filter(camOnline).length;
            html += '<div class="wall-group-title"><span>' + escapeHtml(groupName[gid] || (Number(gid) ? ('分组 ' + gid) : '未分组'))
                + '</span><span>' + online + '/' + rows.length + '</span></div>';
            rows.forEach(function (c) {
                var key = c.app + '/' + c.name;
                var label = c.nickname || c.name;
                var title = label + (c.code ? ' · ' + c.code : '');
                html += '<div class="wall-cam" draggable="true" data-key="' + escapeHtml(key) + '">'
                    + '<span class="wall-dot' + (camOnline(c) ? ' on' : '') + '"></span>'
                    + '<span class="wall-cam-name" title="' + escapeHtml(title) + '">'
                    + escapeHtml(label) + '</span>'
                    + '</div>';
            });
        });
        box.innerHTML = html || '<div class="wall-hint">没有匹配的摄像头</div>';
        var total = cameras.length;
        var onlineTotal = cameras.filter(camOnline).length;
        document.getElementById('wallCount').textContent = onlineTotal + ' 在线 / ' + total + ' 路';

        $$('.wall-cam', box).forEach(function (row) {
            var key = row.getAttribute('data-key');
            row.addEventListener('click', function () {
                var cam = byKey[key];
                if (cam) assign(cam, activeIdx);
            });
            row.addEventListener('dragstart', function (e) {
                e.dataTransfer.setData('text/plain', key);
                e.dataTransfer.effectAllowed = 'copy';
            });
        });
        renderCells();
    }

    function loadData(initial) {
        return Api.get('/stream/openWall').then(function (res) {
            if (!res || res.code !== 1000) {
                if (initial) showToast((res && res.msg) || '监控墙数据加载失败', 'error');
                return;
            }
            var data = res.data || {};
            cameras = data.cameras || [];
            groups = data.groups || [];
            byKey = {};
            cameras.forEach(function (c) { byKey[c.app + '/' + c.name] = c; });
            if (initial) {
                // 丢弃已经删除的摄像头
                for (var i = 0; i < state.cells.length; i++) {
                    if (state.cells[i] && !byKey[cellKey(state.cells[i])]) state.cells[i] = null;
                }
                saveState();
            }
            renderCameraList();
            if (initial) {
                playAllUsed(CAP[state.layout]);
            }
        });
    }

    function autoFill() {
        var cap = CAP[state.layout];
        var used = {};
        state.cells.slice(0, cap).forEach(function (c) {
            if (c) used[cellKey(c)] = true;
        });
        var ordered = cameras.filter(function (c) { return !used[c.app + '/' + c.name]; })
            .sort(function (a, b) { return (camOnline(b) ? 1 : 0) - (camOnline(a) ? 1 : 0); });
        var cursor = 0;
        for (var i = 0; i < cap && cursor < ordered.length; i++) {
            if (state.cells[i]) continue;
            var cam = ordered[cursor++];
            state.cells[i] = { app: cam.app, name: cam.name, code: cam.code, nickname: cam.nickname || cam.name };
        }
        saveState();
        renderGrid();
        playAllUsed(cap);
    }

    function clearAll() {
        stopAll();
        for (var i = 0; i < 16; i++) resetRuntime(i);
        state.cells = new Array(16).fill(null);
        saveState();
        renderGrid();
        renderCells();
    }

    // ---------------- 画面诊断浮层 ----------------
    var debugEnabled = false;
    var debugOnlyBad = false;
    var debugTimer = null;
    var frameMeter = typeof WeakMap === 'function' ? new WeakMap() : null;

    function fmtDuration(ms) {
        var s = Math.max(0, Math.floor(ms / 1000));
        var m = Math.floor(s / 60);
        var h = Math.floor(m / 60);
        if (h) return h + ':' + ('0' + (m % 60)).slice(-2) + ':' + ('0' + (s % 60)).slice(-2);
        return ('0' + m).slice(-2) + ':' + ('0' + (s % 60)).slice(-2);
    }

    function fmtAspect(w, h) {
        if (!w || !h) return '--';
        return (w / h).toFixed(2) + ':1';
    }

    function meterVideo(v) {
        var now = Date.now();
        var quality = {};
        try { quality = v.getVideoPlaybackQuality ? v.getVideoPlaybackQuality() : {}; } catch (e) {}
        var frames = Number(quality.totalVideoFrames);
        if (!isFinite(frames)) frames = Number(v.webkitDecodedFrameCount || v.mozDecodedFrames || 0);
        if (frames < 0 || !isFinite(frames)) frames = 0;
        var rec = frameMeter ? frameMeter.get(v) : null;
        if (!rec) {
            rec = { frames: frames, at: now, lastFrameAt: frames ? now : 0, fps: 0 };
            if (frameMeter) frameMeter.set(v, rec);
        } else if (now - rec.at >= 900) {
            var delta = frames - rec.frames;
            rec.fps = delta > 0 ? delta * 1000 / (now - rec.at) : 0;
            if (delta > 0) rec.lastFrameAt = now;
            rec.frames = frames;
            rec.at = now;
        }
        return {
            fps: rec.fps,
            age: rec.lastFrameAt ? now - rec.lastFrameAt : -1,
            dropped: Number(quality.droppedVideoFrames || 0)
        };
    }

    function debugWanted(page) {
        var m = location.search.match(/[?&]debug=([01])(?:&|$)/);
        if (m) return m[1] === '1';
        return !!(page && page.getAttribute('data-wall-debug') === '1');
    }

    function collectCellDebug(i) {
        var item = state.cells[i];
        var st = rt(i);
        var el = cellEl(i);
        var body = el ? $('.wall-cell-body', el) : null;
        var video = el ? $('video', el) : null;
        if (!item) return null;
        var row = {
            idx: i, name: item.nickname || item.name || '', st: st,
            playing: !!(el && el.classList.contains('is-playing')),
            reconnecting: !!(el && el.classList.contains('is-reconnecting')),
            video: video, body: body
        };
        if (!video || !body) {
            row.state = st.gen ? 'bad' : 'empty';
            row.reason = '未起播';
            return row;
        }
        var meter = meterVideo(video);
        row.fps = meter.fps;
        row.age = meter.age;
        row.dropped = meter.dropped;
        row.vw = video.videoWidth || 0;
        row.vh = video.videoHeight || 0;
        row.cw = body.clientWidth || 0;
        row.ch = body.clientHeight || 0;
        var buffer = 0;
        try {
            if (video.buffered && video.buffered.length) {
                buffer = video.buffered.end(video.buffered.length - 1) - video.currentTime;
            }
        } catch (e) {}
        row.buffer = buffer;
        row.ct = Number(video.currentTime) || 0;
        row.readyState = video.readyState;
        row.paused = !!video.paused;
        row.ended = !!video.ended;
        row.errorCode = video.error ? video.error.code : 0;

        var hasSize = !!(row.vw && row.vh && row.cw && row.ch);
        row.dw = row.dh = 0;
        row.cropL = row.cropR = row.cropT = row.cropB = 0;
        if (fitMode === 'cover') {
            var coverScale = hasSize ? Math.max(row.cw / row.vw, row.ch / row.vh) : 0;
            row.dw = coverScale ? Math.round(row.vw * coverScale) : 0;
            row.dh = coverScale ? Math.round(row.vh * coverScale) : 0;
            row.cropL = row.cropR = Math.max(0, Math.round((row.dw - row.cw) / 2));
            row.cropT = row.cropB = Math.max(0, Math.round((row.dh - row.ch) / 2));
            row.barL = row.barR = row.barT = row.barB = 0;
        } else {
            var scale = hasSize ? Math.min(row.cw / row.vw, row.ch / row.vh) : 0;
            row.dw = scale ? Math.round(row.vw * scale) : 0;
            row.dh = scale ? Math.round(row.vh * scale) : 0;
            row.barL = row.barR = scale ? Math.max(0, Math.round((row.cw - row.dw) / 2)) : 0;
            row.barT = row.barB = scale ? Math.max(0, Math.round((row.ch - row.dh) / 2)) : 0;
        }
        row.padded = !!(row.barL > 2 || row.barR > 2 || row.barT > 2 || row.barB > 2);

        var inline = video.style || {};
        row.styleLeft = inline.left || '';
        row.styleTop = inline.top || '';
        row.stylePadding = inline.padding || '';
        row.objectFit = inline.objectFit || '';
        try {
            var vr = video.getBoundingClientRect();
            var br = body.getBoundingClientRect();
            row.offX = Math.round(vr.left - br.left);
            row.offY = Math.round(vr.top - br.top);
            row.diffW = Math.round(vr.width - br.width);
            row.diffH = Math.round(vr.height - br.height);
        } catch (e) {}
        row.shifted = Math.abs(row.offX || 0) > 2 || Math.abs(row.offY || 0) > 2;
        row.cellRatio = (row.cw && row.ch) ? row.cw / row.ch : 0;
        row.verdictCls = 'wd-note';
        if (!row.vw || !row.vh) {
            row.verdict = '无画面数据';
            row.verdictCls = 'wd-bad';
        } else if (row.shifted || Math.abs(row.diffW || 0) > 2 || Math.abs(row.diffH || 0) > 2) {
            row.verdict = '定位异常';
            row.verdictCls = 'wd-bad';
        } else if (row.padded) {
            row.verdict = '正常·比例留边';
            row.verdictCls = 'wd-note';
        } else if (fitMode === 'cover' && (row.cropL > 2 || row.cropT > 2)) {
            row.verdict = '正常·铺满裁切';
            row.verdictCls = 'wd-note';
        } else {
            row.verdict = '正常';
            row.verdictCls = 'wd-ok';
        }

        var healthy = row.playing && !row.reconnecting && !row.paused && !row.ended
            && !row.errorCode && (row.age < 0 || row.age < 3000);
        row.state = row.reconnecting ? 'warn' : (healthy ? 'ok' : (row.playing ? 'warn' : 'bad'));
        if (row.state !== 'ok' && row.verdictCls !== 'wd-bad') {
            row.verdict = row.reconnecting ? '卡顿/重连中' : (row.playing ? '卡顿' : '未起播');
            row.verdictCls = row.state === 'warn' ? 'wd-warn' : 'wd-bad';
        }
        if (row.state !== 'ok') row.reason = row.st.lastReason || '';
        return row;
    }

    function debugRowHtml(row) {
        if (!row) {
            return '<div class="wd-cell wd-empty"><div class="wd-row wd-name">'
                + '<b>--</b> 空窗口</div></div>';
        }
        var cls = row.state === 'ok' ? 'wd-ok' : (row.state === 'warn' ? 'wd-warn' : 'wd-bad');
        var head = '<b>' + ('0' + (row.idx + 1)).slice(-2) + '</b> '
            + escapeHtml(row.name)
            + '<span class="wd-uptime">' + (row.playing && row.st.connectedAt
                ? '在播 ' + fmtDuration(Date.now() - row.st.connectedAt) : '未在播') + '</span>';
        if (!row.video) {
            return '<div class="wd-cell ' + cls + '"><div class="wd-row wd-name">' + head + '</div>'
                + '<div class="wd-row">未起播 · ' + escapeHtml(row.reason || '等待连接') + '</div></div>';
        }
        var verdict = '<span class="wd-verdict ' + row.verdictCls + '">' + escapeHtml(row.verdict) + '</span>';
        var sizeLine = '画面 <b>' + row.vw + '×' + row.vh + '</b> (' + fmtAspect(row.vw, row.vh) + ')'
            + ' · 格子 <b>' + row.cw + '×' + row.ch + '</b> (' + fmtAspect(row.cw, row.ch) + ')'
            + ' · 显示 <b>' + row.dw + '×' + row.dh + '</b>';
        var barLine = fitMode === 'cover'
            ? '裁切 左<b>' + row.cropL + '</b> 右<b>' + row.cropR + '</b>'
                + ' 上<b>' + row.cropT + '</b> 下<b>' + row.cropB + '</b>'
                + ' · 模式 <b>填充(铺满，可能裁掉边缘)</b>'
            : '黑边 左<b>' + row.barL + '</b> 右<b>' + row.barR + '</b>'
                + ' 上<b>' + row.barT + '</b> 下<b>' + row.barB + '</b>'
                + ' · 模式 <b>适应(完整画面)</b>';
        var perfLine = '帧率 <b>' + row.fps.toFixed(1) + '</b>'
            + ' · 帧龄 <b>' + (row.age < 0 ? '--' : (row.age / 1000).toFixed(1) + 's') + '</b>'
            + ' · 缓冲 <b>' + row.buffer.toFixed(1) + 's</b>'
            + ' · 丢帧 <b>' + row.dropped + '</b>'
            + ' · 就绪 <b>' + row.readyState + '</b>';
        var lineLine = '线路 <b>' + escapeHtml(row.st.proto || '--') + '</b>'
            + ' · 重连 <b>' + row.st.reconnects + '</b>'
            + ' · 原因 <b>' + escapeHtml(row.reason || '-') + '</b>';
        var geomLine = '偏移 x<b>' + (row.offX || 0) + '</b> y<b>' + (row.offY || 0) + '</b>'
            + ' · 尺寸差 w<b>' + (row.diffW || 0) + '</b> h<b>' + (row.diffH || 0) + '</b>'
            + ' · 样式 left=' + escapeHtml(row.styleLeft || 'auto')
            + ' top=' + escapeHtml(row.styleTop || 'auto')
            + ' pad=' + escapeHtml(row.stylePadding || '0')
            + ' fit=' + escapeHtml(row.objectFit || 'css');
        return '<div class="wd-cell ' + cls + '">'
            + '<div class="wd-row wd-name">' + head + verdict + '</div>'
            + '<div class="wd-row">' + sizeLine + '</div>'
            + '<div class="wd-row">' + barLine + '</div>'
            + '<div class="wd-row">' + perfLine + '</div>'
            + '<div class="wd-row">' + lineLine + '</div>'
            + '<div class="wd-row wd-geom">' + geomLine + '</div>'
            + '</div>';
    }

    function renderDebug() {
        if (!debugEnabled) return;
        var panel = document.getElementById('wallDebug');
        var box = document.getElementById('wallDebugBody');
        if (!panel || !box) return;
        var cap = CAP[state.layout];
        var html = [];
        var bad = 0;
        var padded = 0;
        var reconnecting = 0;
        var rows = [];
        for (var i = 0; i < cap; i++) {
            var row = collectCellDebug(i);
            rows.push(row);
            if (row) {
                if (row.state === 'bad' || row.state === 'warn') bad += 1;
                if (row.padded) padded += 1;
                if (row.reconnecting) reconnecting += 1;
            }
            if (debugOnlyBad && row && (row.state === 'ok' || row.state === 'empty')) continue;
            html.push(debugRowHtml(row));
        }
        var brief = document.getElementById('wallDebugBrief');
        if (brief) {
            brief.textContent = cap + ' 路 · 异常 ' + bad + ' · 留边 ' + padded
                + (reconnecting ? ' · 重连中 ' + reconnecting : '')
                + ' · ' + (fitMode === 'cover' ? '填充' : '适应')
                + ' · 格比 ' + (ratioMode === 'auto' ? '随窗口' : ratioMode)
                + ' · ' + window.innerWidth + '×' + window.innerHeight
                + ' @' + (window.devicePixelRatio || 1) + 'x'
                + (document.hidden ? ' · 页面在后台' : '');
        }
        panel.__rows = rows;
        if (panel.classList.contains('folded')) return;
        box.innerHTML = html.join('') || '<div class="wd-cell wd-ok"><div class="wd-row">暂无异常</div></div>';
    }

    function debugReportText() {
        var panel = document.getElementById('wallDebug');
        var rows = (panel && panel.__rows) || [];
        var lines = [];
        lines.push('监控墙诊断 ' + new Date().toLocaleString());
        lines.push('视口 ' + window.innerWidth + '×' + window.innerHeight
            + ' DPR ' + (window.devicePixelRatio || 1)
            + ' 布局 ' + state.layout + ' 模式 ' + (fitMode === 'cover' ? '填充' : '适应')
            + ' 格比 ' + (ratioMode === 'auto' ? '随窗口' : ratioMode)
            + ' 页面隐藏 ' + (document.hidden ? '是' : '否'));
        rows.forEach(function (row) {
            if (!row) return;
            lines.push('#' + (row.idx + 1) + ' ' + row.name + ' [' + row.state + ']');
            if (!row.video) {
                lines.push('  未起播 ' + (row.reason || ''));
                return;
            }
            lines.push('  判定 ' + row.verdict + ' 画面 ' + row.vw + '×' + row.vh
                + ' 格子 ' + row.cw + '×' + row.ch + ' 显示 ' + row.dw + '×' + row.dh);
            lines.push(fitMode === 'cover'
                ? '  裁切 L' + row.cropL + ' R' + row.cropR + ' T' + row.cropT + ' B' + row.cropB
                    + ' 模式 填充(铺满)'
                : '  黑边 L' + row.barL + ' R' + row.barR + ' T' + row.barT + ' B' + row.barB
                    + ' 模式 适应');
            lines.push('  帧率 ' + row.fps.toFixed(1) + ' 帧龄 ' + row.age + 'ms 缓冲 '
                + row.buffer.toFixed(1) + 's 丢帧 ' + row.dropped + ' 就绪 ' + row.readyState
                + ' paused ' + (row.paused ? 1 : 0) + ' ended ' + (row.ended ? 1 : 0)
                + ' err ' + row.errorCode);
            lines.push('  线路 ' + (row.st.proto || '-') + ' 重连 ' + row.st.reconnects
                + ' 原因 ' + (row.reason || '-'));
            lines.push('  偏移 x' + (row.offX || 0) + ' y' + (row.offY || 0)
                + ' 尺寸差 w' + (row.diffW || 0) + ' h' + (row.diffH || 0)
                + ' style left=' + (row.styleLeft || 'auto')
                + ' top=' + (row.styleTop || 'auto')
                + ' pad=' + (row.stylePadding || '0')
                + ' fit=' + (row.objectFit || 'css'));
        });
        return lines.join('\n');
    }

    function copyText(text) {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(function () {
                showToast('诊断信息已复制', 'success');
            }).catch(function () { fallbackCopy(text); });
        } else {
            fallbackCopy(text);
        }
    }

    function fallbackCopy(text) {
        var area = document.createElement('textarea');
        area.value = text;
        area.style.cssText = 'position:fixed;left:-9999px;top:0';
        document.body.appendChild(area);
        area.select();
        try { document.execCommand('copy'); showToast('诊断信息已复制', 'success'); }
        catch (e) { showToast('复制失败，请手动选择面板文字', 'error'); }
        document.body.removeChild(area);
    }

    function initDebugPanel() {
        var page = document.getElementById('wallPage');
        if (!page || !debugWanted(page) || document.getElementById('wallDebug')) return;
        debugEnabled = true;
        try { debugOnlyBad = localStorage.getItem('chaoxi.wall.debugOnly') === '1'; } catch (e) {}
        var panel = document.createElement('div');
        panel.className = 'wall-debug';
        panel.id = 'wallDebug';
        panel.innerHTML = '<div class="wall-debug-head">'
            + '<span class="wd-title" title="临时开关：地址后加 ?debug=1 开启、?debug=0 关闭；长期开关：系统设置 → 基础配置 → 监控墙诊断浮层">画面诊断</span>'
            + '<span class="wd-brief" id="wallDebugBrief">--</span>'
            + '<button type="button" class="wd-btn" data-act="only">仅异常</button>'
            + '<button type="button" class="wd-btn" data-act="replay">重播全部</button>'
            + '<button type="button" class="wd-btn" data-act="copy">复制</button>'
            + '<button type="button" class="wd-btn" data-act="fold">收起</button>'
            + '</div>'
            + '<div class="wall-debug-body" id="wallDebugBody"></div>'
            + '<div class="wall-debug-foot">'
            + '<div>· <b>黑边</b>：画面按比例缩放后必然留出的像素，属正常留边；'
            + '<b>偏移/尺寸差</b>超过 2px 才是播放器定位异常。</div>'
            + '<div>· <b>帧龄</b>&gt;3s 视为卡住；<b>缓冲</b>长期为 0 或 &lt;0.3s 是上游供流不稳；'
            + '<b>丢帧</b>持续增长是解码/网络不稳；<b>readyState</b> 4 可播 / 3 缓冲 / 2 加载 / 0-1 无数据。</div>'
            + '<div>· 16:9 码流把<b>格比</b>锁到 16:9 后，任何窗口都是零黑边；临时开关 ?debug=1，'
            + '长期开关在 系统设置 → 基础配置 → 监控墙诊断浮层。</div>'
            + '</div>';
        page.appendChild(panel);
        if (debugOnlyBad) panel.classList.add('only-bad');
        var folded = false;
        try { folded = localStorage.getItem('chaoxi.wall.debugFold') === '1'; } catch (e) {}
        if (folded) {
            panel.classList.add('folded');
            panel.querySelector('[data-act="fold"]').textContent = '展开';
        }
        panel.addEventListener('click', function (e) {
            var btn = e.target.closest('.wd-btn');
            if (!btn) return;
            var act = btn.getAttribute('data-act');
            if (act === 'only') {
                debugOnlyBad = !debugOnlyBad;
                panel.classList.toggle('only-bad', debugOnlyBad);
                try { localStorage.setItem('chaoxi.wall.debugOnly', debugOnlyBad ? '1' : '0'); } catch (err) {}
                renderDebug();
            } else if (act === 'copy') {
                copyText(debugReportText());
            } else if (act === 'replay') {
                playAllUsed(CAP[state.layout]);
            } else if (act === 'fold') {
                panel.classList.toggle('folded');
                var isFolded = panel.classList.contains('folded');
                btn.textContent = isFolded ? '展开' : '收起';
                try { localStorage.setItem('chaoxi.wall.debugFold', isFolded ? '1' : '0'); } catch (err) {}
            }
        });
        renderDebug();
        if (debugTimer) clearInterval(debugTimer);
        debugTimer = setInterval(renderDebug, 1000);
    }

    function init() {
        var page = document.getElementById('wallPage');
        if (!page) return;
        updateLayoutButtons();
        renderGrid();
        if (window.ResizeObserver) {
            try {
                gridRo = new ResizeObserver(function () { applyGridRatio(); });
                gridRo.observe(grid());
            } catch (e) {}
        }
        loadData(true).then(function () {
            statusTimer = setInterval(function () { loadData(false); }, 20000);
        });

        $$('.wall-layout-btn').forEach(function (btn) {
            btn.addEventListener('click', function () {
                switchLayout(Number(btn.getAttribute('data-layout')));
            });
        });
        document.getElementById('wallAutoFill').addEventListener('click', autoFill);
        document.getElementById('wallClear').addEventListener('click', clearAll);
        document.getElementById('wallFullscreen').addEventListener('click', function () {
            toggleFullscreen(page);
        });
        var fitBtn = document.getElementById('wallFit');
        if (fitBtn) fitBtn.addEventListener('click', toggleFitMode);
        var ratioSel = document.getElementById('wallRatio');
        if (ratioSel) {
            ratioSel.value = ratioMode;
            ratioSel.addEventListener('change', function () { setRatioMode(ratioSel.value); });
        }
        document.getElementById('wallSearch').addEventListener('input', renderCameraList);

        applyFitMode();
        initDebugPanel();
        document.addEventListener('fullscreenchange', function () {
            setTimeout(resizeAll, 300);
        });
        window.addEventListener('resize', function () {
            if (resizeTimer) clearTimeout(resizeTimer);
            resizeTimer = setTimeout(resizeAll, 250);
        });
        document.addEventListener('keydown', function (e) {
            if (e.target && /INPUT|TEXTAREA|SELECT/.test(e.target.tagName)) return;
            if (CAP[e.key]) switchLayout(Number(e.key));
            if (e.key === 'f' || e.key === 'F') toggleFullscreen(page);
        });
        function cleanupPage() {
            layoutEpoch += 1;
            stopAll();
            if (statusTimer) { clearInterval(statusTimer); statusTimer = null; }
            if (debugTimer) { clearInterval(debugTimer); debugTimer = null; }
            if (resizeTimer) { clearTimeout(resizeTimer); resizeTimer = null; }
            if (resizeTick) { clearInterval(resizeTick); resizeTick = null; }
            if (gridRo) { try { gridRo.disconnect(); } catch (e) {} gridRo = null; }
        }
        window.addEventListener('pagehide', cleanupPage);
        window.addEventListener('beforeunload', cleanupPage);
        resizeTick = setInterval(function () { resizeAll(); }, 60000);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
