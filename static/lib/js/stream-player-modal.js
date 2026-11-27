/* 视频播放弹窗：直接在弹窗里渲染播放器（无 iframe），保留分发地址与参数信息 */
(function () {
    var EASY_PLAYER_SRC = '/static/lib/easyPlayer/js/easyplayer-pro.js';
    var player = null;
    var watchdog = null;
    var info = null;
    var timer = null;
    var frameTimer = null;
    var easyLoading = null;
    var recoverFails = 0;
    var recoverTimer = null;
    var runStartedAt = 0;

    function byId(id) { return document.getElementById(id); }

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

    function humanSpeed(bytes) {
        var value = Number(bytes || 0);
        if (!value) return '--';
        if (value >= 1024 * 1024) return (value / 1024 / 1024).toFixed(2) + ' MB/s';
        return (value / 1024).toFixed(0) + ' KB/s';
    }

    function formatDateTime(stamp) {
        var d = new Date(Number(stamp) * 1000);
        if (isNaN(d.getTime())) return '--';
        var p = function (n) { return n < 10 ? '0' + n : '' + n; };
        return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' '
            + p(d.getHours()) + ':' + p(d.getMinutes());
    }

    function tip(icon, text) {
        var el = byId('pmOverlay');
        if (!el) return;
        el.innerHTML = '<div class="pm-tip-icon">' + icon + '</div><div>' + text + '</div>';
        el.style.display = 'flex';
    }

    function hideTip() {
        var el = byId('pmOverlay');
        if (el) el.style.display = 'none';
    }

    function renderChips() {
        var el = byId('pmChips');
        if (!el) return;
        var s = info || {};
        var online = s.is_online == 1;
        var resolution = '--';
        if (s.video_width && s.video_height) resolution = s.video_width + '×' + s.video_height;
        var fps = s.video_fps ? (Math.round(s.video_fps * 10) / 10) + ' fps' : '--';
        el.innerHTML = [
            '<span class="pm-chip ' + (online ? 'is-on' : 'is-off') + '">' + (online ? '在线' : '离线') + '</span>',
            '<span class="pm-chip">编码 <b>' + String(s.video_codec_name || '--').toUpperCase() + '</b></span>',
            '<span class="pm-chip">分辨率 <b>' + resolution + '</b></span>',
            '<span class="pm-chip">帧率 <b>' + fps + '</b></span>',
            '<span class="pm-chip">码率 <b>' + humanSpeed(s.bytes_speed) + '</b></span>',
            '<span class="pm-chip">观看 <b>' + (s.totalReaderCount || 0) + '</b></span>'
        ].join('');
    }

    function renderUrls() {
        var box = byId('pmUrls');
        if (!box) return;
        var s = info || {};
        var urls = [
            { label: 'WS-fMP4', value: s.wsMp4Url },
            { label: 'HTTP-fMP4', value: s.httpMp4Url },
            { label: 'WS-FLV', value: s.wsFlvUrl },
            { label: 'HTTP-FLV', value: s.httpFlvUrl },
            { label: 'RTSP', value: s.rtspUrl },
            { label: 'RTMP', value: s.rtmpUrl }
        ];
        var html = '';
        urls.forEach(function (u) {
            if (!u.value) return;
            var safe = escapeHtml(u.value);
            html += '<div class="pm-url">'
                + '<div class="pm-url-head"><span class="pm-url-label">' + u.label + '</span>'
                + '<button type="button" class="pm-url-copy" data-url="' + safe + '">复制</button></div>'
                + '<div class="pm-url-value" title="' + safe + '">' + safe + '</div>'
                + '</div>';
        });
        box.innerHTML = html || '<div class="pm-empty">暂无可用地址</div>';
        box.querySelectorAll('.pm-url-copy').forEach(function (btn) {
            btn.addEventListener('click', function () {
                copyToClipboard(btn.getAttribute('data-url'));
            });
        });
    }

    function renderParams() {
        var box = byId('pmParams');
        if (!box) return;
        var s = info || {};
        var audio = '无';
        if (s.audio_codec_name) {
            audio = String(s.audio_codec_name).toUpperCase() + (s.audio_sample_rate ? ' · ' + s.audio_sample_rate + ' Hz' : '');
        }
        var rows = [
            ['编号', s.code || '--'],
            ['名称', s.nickname || '--'],
            ['接入协议', getPullStreamTypeName(s.pull_stream_type)],
            ['应用 / 流名', (s.app || '--') + ' / ' + (s.name || '--')],
            ['分辨率', (s.video_width && s.video_height) ? (s.video_width + '×' + s.video_height) : '--'],
            ['帧率', s.video_fps ? (Math.round(s.video_fps * 10) / 10) + ' fps' : '--'],
            ['码率', humanSpeed(s.bytes_speed)],
            ['音频', audio],
            ['在线时长', s.aliveSecond ? formatTime(s.aliveSecond) : '--'],
            ['观看人数', String(s.totalReaderCount || 0)],
            ['取流方式', s.origin_type_str || '--'],
            ['源地址', s.origin_url || '--'],
            ['建流时间', s.create_stamp ? formatDateTime(s.create_stamp) : '--']
        ];
        box.innerHTML = rows.map(function (row) {
            var value = escapeHtml(String(row[1]));
            return '<div class="pm-param"><span class="pm-param-k">' + row[0] + '</span>'
                + '<span class="pm-param-v" title="' + value + '">' + value + '</span></div>';
        }).join('');
    }

    function destroyPlayer() {
        if (watchdog) { watchdog.stop(); watchdog = null; }
        if (player) {
            try {
                var p = player.destroy();
                if (p && typeof p.catch === 'function') p.catch(function () {});
            } catch (e) {}
            player = null;
        }
        var box = byId('pmVideo');
        if (box) box.innerHTML = '';
    }

    // EasyPlayer 会给容器打 data-easy-prov 标记且 destroy() 不清除，复用同一
    // 节点重建会抛 “container has been created”，所以每次播放都换新节点。
    function freshVideoBox() {
        var old = byId('pmVideo');
        if (!old) return null;
        var box = document.createElement('div');
        box.id = 'pmVideo';
        box.className = 'pm-video';
        if (old.parentNode) old.parentNode.replaceChild(box, old);
        return box;
    }

    // 重连时把最后一帧冻结在画面上，避免整块闪成“正在连接”
    function freezeFrame() {
        var stage = byId('pmStage');
        var video = document.querySelector('#pmVideo video');
        if (!stage || !video || !video.videoWidth || !video.videoHeight) return;
        try {
            var canvas = document.createElement('canvas');
            canvas.className = 'pm-freeze-frame';
            canvas.width = video.videoWidth;
            canvas.height = video.videoHeight;
            canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
            canvas.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;'
                + 'object-fit:contain;background:#000;z-index:4;pointer-events:none;';
            stage.appendChild(canvas);
        } catch (e) {}
    }

    function clearFreeze() {
        var stage = byId('pmStage');
        if (!stage) return;
        stage.querySelectorAll('.pm-freeze-frame').forEach(function (el) {
            if (el.parentNode) el.parentNode.removeChild(el);
        });
    }

    // 播放框固定 16:9（非 16:9 码流在框内按比例留边），弹窗高度跟着框收口
    function fitStage() {
        var stage = byId('pmStage');
        if (!stage || !stage.parentElement) return;
        if (document.fullscreenElement === stage) return;
        var main = stage.parentElement;
        var body = stage.closest('.pm-body');
        var modal = stage.closest('.pm-modal');
        var header = modal ? modal.querySelector('.modal-header') : null;
        var bar = main.querySelector('.pm-bar');
        var availableWidth = main.clientWidth - 16;
        if (availableWidth <= 0) return;
        var barHeight = bar ? bar.offsetHeight : 44;
        // 以视口预算算高度，弹窗高度最终跟着画面收口，避免上下留一大片黑底
        var bodyBudget = window.innerHeight - 36 - (header ? header.offsetHeight : 56);
        var availableHeight = bodyBudget - barHeight - 16;
        if (availableHeight <= 0) return;
        var ratio = 16 / 9;
        var width = availableWidth;
        var height = width / ratio;
        if (height > availableHeight) {
            height = availableHeight;
            width = height * ratio;
        }
        stage.style.width = Math.round(width) + 'px';
        stage.style.height = Math.round(height) + 'px';
        if (body) body.style.height = Math.round(height + 16 + barHeight) + 'px';
    }

    function waitFirstFrame() {
        var startedAt = Date.now();
        if (frameTimer) clearInterval(frameTimer);
        frameTimer = setInterval(function () {
            var video = document.querySelector('#pmVideo video');
            pinVideoEl(video);
            if (video && video.videoWidth > 0 && video.readyState >= 3 && !video.paused) {
                hideTip();
                clearFreeze();
                // 只有稳定播放超过 1 分钟才算真正恢复，避免反复重连时退避被清零
                if (runStartedAt && Date.now() - runStartedAt > 60000) recoverFails = 0;
                runStartedAt = Date.now();
                clearInterval(frameTimer);
                frameTimer = null;
            } else if (Date.now() - startedAt > 15000) {
                clearInterval(frameTimer);
                frameTimer = null;
                hideTip();
            }
        }, 150);
    }

    // EasyPlayer 会给 video 打内联的 left/top/padding/object-fit，播放中还会再次套用，
    // 造成画面左移、左侧出现黑边。这里用内联 !important 锁定，并监听样式改动即时纠正。
    function pinVideoEl(v) {
        if (!v || !v.style) return;
        var st = v.style;
        var want = {
            position: 'absolute', left: '0px', top: '0px',
            width: '100%', height: '100%',
            padding: '0px', margin: '0px', border: '0px',
            transform: 'none', 'object-fit': 'contain', background: '#000'
        };
        Object.keys(want).forEach(function (k) {
            if (st.getPropertyValue(k) === want[k] && st.getPropertyPriority(k) === 'important') return;
            try { st.setProperty(k, want[k], 'important'); } catch (e) { st[k] = want[k]; }
        });
        if (v.__cxPin) return;
        v.__cxPin = true;
        ['loadedmetadata', 'resize', 'playing'].forEach(function (ev) {
            v.addEventListener(ev, function () { pinVideoEl(v); });
        });
        try {
            var busy = false;
            var obs = new MutationObserver(function () {
                if (busy) return;
                busy = true;
                pinVideoEl(v);
                busy = false;
            });
            obs.observe(v, { attributes: true, attributeFilter: ['style'] });
        } catch (e) {}
    }

    function startPlayback() {
        if (!info) return;
        var protocol = (document.body.getAttribute('data-default-protocol') || 'auto');
        var byProtocol = {
            ws_mp4: info.wsMp4Url, http_mp4: info.httpMp4Url,
            ws_flv: info.wsFlvUrl, http_flv: info.httpFlvUrl
        };
        var playUrl = byProtocol[protocol] || info.wsMp4Url || info.httpMp4Url || info.wsFlvUrl || info.httpFlvUrl;
        if (!playUrl) {
            tip('✕', '没有可用的播放地址');
            return;
        }
        tip('▶', '正在加载视频流…');
        ensureEasyPlayer().then(function () {
            destroyPlayer();
            var box = freshVideoBox();
            if (!box) return;
            player = new EasyPlayerPro({
                container: box,
                videoBuffer: 0.3,
                decoder: '/static/lib/easyPlayer/js/decoder-pro.js',
                isResize: true,
                loadingText: '加载中',
                debug: false,
                useMSE: true,
                useWCS: false,
                hasAudio: true,
                isNotMute: false,
                showBandwidth: false,
                operateBtns: { fullscreen: false, screenshot: false, play: false, audio: true, ptz: false },
                timeout: 30,
                loadingTimeout: 30,
                heartTimeout: 30,
                loadingTimeoutReplay: false,
                heartTimeoutReplay: false,
                widthOrHeightChangeReplay: false,
                forceNoOffscreen: true,
                replayShowLoadingIcon: false
            });
            var created = player;
            var perfPanel = box.querySelector('.easyplayer-performance-panel');
            if (perfPanel && perfPanel.parentNode) perfPanel.parentNode.removeChild(perfPanel);
            var playing = created.play(playUrl);
            if (playing && typeof playing.catch === 'function') {
                playing.catch(function (err) {
                    if (!player || player !== created) return;
                    // 切换/缓冲期间 EasyPlayer 会以 undefined reject，
                    // 真正是否失败由首帧超时和看门狗判断。
                    if (!err) return;
                    tip('✕', err.message || err.msg || '起播失败');
                });
            }
            [0, 150, 400, 900, 1800, 3200].forEach(function (ms) {
                setTimeout(function () {
                    pinVideoEl(document.querySelector('#pmVideo video'));
                }, ms);
            });
            if (window.PlayerWatchdog) {
                if (watchdog) watchdog.stop();
                watchdog = window.PlayerWatchdog.attach(box, function () {
                    var modal = byId('streamPlayerModal');
                    if (!info || !modal || !modal.classList.contains('show')) return;
                    var delay = Math.min(20000, 1500 * Math.pow(2, Math.min(recoverFails, 4)));
                    recoverFails += 1;
                    freezeFrame();
                    destroyPlayer();
                    tip('◌', '画面卡住，正在自动恢复…');
                    if (recoverTimer) clearTimeout(recoverTimer);
                    recoverTimer = setTimeout(function () {
                        recoverTimer = null;
                        if (info) startPlayback();
                    }, delay);
                }, { stallMs: 12000, graceMs: 15000, interval: 1000 });
            }
            waitFirstFrame();
        }).catch(function (error) {
            tip('✕', error.message || '播放器加载失败');
        });
    }

    function refresh() {
        if (!info || !info.app || !info.name) return;
        Api.get('/stream/openPlayer', { app: info.app, name: info.name }).then(function (res) {
            if (!res || res.code !== 1000) return;
            var fresh = (res.info && res.info.stream) || {};
            var wasOnline = info.is_online == 1;
            Object.keys(fresh).forEach(function (key) { info[key] = fresh[key]; });
            renderChips();
            renderParams();
            if (wasOnline && info.is_online != 1) {
                destroyPlayer();
                tip('○', '视频流已离线，等待恢复…');
            } else if (!wasOnline && info.is_online == 1) {
                startPlayback();
            }
        }).catch(function () {});
    }

    window.openPlayerModal = function (app, name, title) {
        var modal = byId('streamPlayerModal');
        if (!modal) {
            window.location.href = '/stream/player?app=' + encodeURIComponent(app || '') + '&name=' + encodeURIComponent(name || '');
            return;
        }
        info = { app: app || '', name: name || '', is_online: 0 };
        recoverFails = 0;
        runStartedAt = 0;
        if (recoverTimer) { clearTimeout(recoverTimer); recoverTimer = null; }
        var label = byId('streamPlayerName');
        if (label) label.textContent = title ? (' · ' + title) : '';
        var newTab = byId('streamPlayerNewTab');
        if (newTab) newTab.href = '/stream/player?app=' + encodeURIComponent(info.app) + '&name=' + encodeURIComponent(info.name);
        byId('pmUrls').innerHTML = '<div class="pm-empty">加载中…</div>';
        byId('pmParams').innerHTML = '<div class="pm-empty">加载中…</div>';
        byId('pmChips').innerHTML = '';
        modal.classList.add('show');
        requestAnimationFrame(fitStage);
        document.body.classList.add('modal-open');
        tip('▶', '正在读取视频流信息…');

        Api.get('/stream/openPlayer', { app: info.app, name: info.name }).then(function (res) {
            if (!res || res.code !== 1000) {
                tip('✕', (res && res.msg) || '获取视频流信息失败');
                return;
            }
            info = (res.info && res.info.stream) || info;
            renderChips();
            renderUrls();
            renderParams();
            fitStage();
            if (info.is_online == 1) {
                startPlayback();
            } else {
                tip('○', '视频流当前离线');
            }
        }).catch(function () {
            tip('✕', '获取视频流信息失败');
        });

        if (timer) clearInterval(timer);
        timer = setInterval(refresh, 5000);
    };

    window.stopPlayerModal = function () {
        if (recoverTimer) { clearTimeout(recoverTimer); recoverTimer = null; }
        destroyPlayer();
        clearFreeze();
        if (frameTimer) { clearInterval(frameTimer); frameTimer = null; }
        tip('■', '已停止');
    };

    window.playPlayerModal = function () {
        if (info) startPlayback();
    };

    window.togglePlayerFullscreen = function () {
        var stage = byId('pmStage');
        if (!stage) return;
        if (document.fullscreenElement) {
            document.exitFullscreen();
        } else if (stage.requestFullscreen) {
            stage.requestFullscreen();
        }
    };

    window.closePlayerModal = function () {
        var modal = byId('streamPlayerModal');
        if (recoverTimer) { clearTimeout(recoverTimer); recoverTimer = null; }
        destroyPlayer();
        clearFreeze();
        if (frameTimer) { clearInterval(frameTimer); frameTimer = null; }
        if (timer) { clearInterval(timer); timer = null; }
        info = null;
        recoverFails = 0;
        runStartedAt = 0;
        if (document.fullscreenElement) document.exitFullscreen();
        if (modal) modal.classList.remove('show');
        document.body.classList.remove('modal-open');
    };

    window.addEventListener('resize', function () {
        var modal = byId('streamPlayerModal');
        if (modal && modal.classList.contains('show')) fitStage();
    });

    document.addEventListener('fullscreenchange', function () {
        var modal = byId('streamPlayerModal');
        if (modal && modal.classList.contains('show') && !document.fullscreenElement) fitStage();
    });

    document.addEventListener('keydown', function (event) {
        if (event.key !== 'Escape') return;
        var modal = byId('streamPlayerModal');
        if (modal && modal.classList.contains('show') && !document.fullscreenElement) window.closePlayerModal();
    });

    document.addEventListener('dblclick', function (event) {
        var stage = byId('pmStage');
        if (stage && (event.target === stage || stage.contains(event.target))) {
            window.togglePlayerFullscreen();
        }
    });
})();
