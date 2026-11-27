/* 顶栏实时指标：主机网速 / 解码帧率 / 推理吞吐（图片每秒）。
 *
 * 数据来自 /index/openTopMetrics，后端已做 1.5 秒缓存；这里 2 秒轮询，
 * 页面隐藏时暂停，恢复可见立即刷新一次。接口失败只把指标变灰，不弹提示。
 */
(function () {
    var root = document.getElementById('topbarMetrics');
    if (!root) return;

    var elDown = document.getElementById('tmNetDown');
    var elUp = document.getElementById('tmNetUp');
    var elDecode = document.getElementById('tmDecodeValue');
    var elInfer = document.getElementById('tmInferValue');
    var elInferMeta = document.getElementById('tmInferMeta');

    var POLL_MS = 2000;
    var timer = null;
    var inFlight = false;

    function fmtRate(bps) {
        if (bps === null || bps === undefined || isNaN(bps)) return '--';
        var v = Number(bps);
        if (v < 1024) return v.toFixed(0) + ' B/s';
        if (v < 1024 * 1024) return (v / 1024).toFixed(1) + ' KB/s';
        if (v < 1024 * 1024 * 1024) return (v / 1024 / 1024).toFixed(1) + ' MB/s';
        return (v / 1024 / 1024 / 1024).toFixed(2) + ' GB/s';
    }

    function fmtFps(v) {
        if (v === null || v === undefined || isNaN(v)) return '--';
        var n = Number(v);
        if (n >= 100) return n.toFixed(0);
        if (n >= 10) return n.toFixed(1);
        return n.toFixed(1);
    }

    function setText(el, text) {
        if (el && el.textContent !== text) el.textContent = text;
    }

    function buildTitle(data) {
        var net = data.net || {};
        var decode = data.decode || {};
        var analysis = data.analysis || {};
        var inf = data.inference || {};
        var parts = [];
        parts.push('主机网卡  ↓ ' + fmtRate(net.rx_bps) + '  ↑ ' + fmtRate(net.tx_bps));
        parts.push('解码 ' + fmtFps(decode.fps) + ' fps · ' + (decode.streams || 0) + ' 路');
        parts.push('分析 ' + fmtFps(analysis.fps) + ' fps');
        var label = inf.source === 'inference' ? '推理池' : '分析帧率（推理池未启用）';
        parts.push(label + ' ' + fmtFps(inf.img_per_sec) + ' img/s'
            + (inf.source === 'inference' ? '（同一帧挂多个模型会重复计数）' : ''));
        if (inf.source === 'inference') {
            parts.push('worker ' + (inf.workers_alive || 0) + '/' + (inf.workers_effective || inf.workers || 0)
                + '（配置上限 ' + (inf.workers || 0) + '）');
            parts.push('队列 ' + (inf.backlog || 0));
            parts.push('batch ' + fmtFps(inf.forward_per_sec) + ' 次/s');
        }
        if (inf.degraded) parts.push('推理降级');
        return parts.join(' · ');
    }

    function apply(data) {
        var net = data.net || {};
        var decode = data.decode || {};
        var inf = data.inference || {};
        setText(elDown, fmtRate(net.rx_bps));
        setText(elUp, fmtRate(net.tx_bps));
        setText(elDecode, fmtFps(decode.fps));
        setText(elInfer, fmtFps(inf.img_per_sec));
        if (elInferMeta) {
            elInferMeta.textContent = inf.source === 'inference'
                ? ('池 ' + (inf.workers_alive || 0) + '/' + (inf.workers_effective || inf.workers || 0)
                   + ((inf.backlog || 0) > 0 ? ' · 队列' + inf.backlog : ''))
                : '';
        }
        root.title = buildTitle(data);
        root.classList.remove('is-error');
    }

    function tick() {
        if (document.hidden || inFlight) return;
        inFlight = true;
        fetch('/index/openTopMetrics', { credentials: 'same-origin', cache: 'no-store' })
            .then(function (resp) {
                if (!resp.ok) throw new Error('http ' + resp.status);
                return resp.json();
            })
            .then(function (res) {
                if (!res || res.code !== 1000 || !res.data) {
                    throw new Error((res && res.msg) || 'bad response');
                }
                apply(res.data);
            })
            .catch(function () {
                root.classList.add('is-error');
            })
            .then(function () {
                inFlight = false;
            });
    }

    function start() {
        if (timer) return;
        tick();
        timer = setInterval(tick, POLL_MS);
    }

    function stop() {
        if (!timer) return;
        clearInterval(timer);
        timer = null;
    }

    document.addEventListener('visibilitychange', function () {
        if (document.hidden) {
            stop();
        } else {
            tick();
            start();
        }
    });

    start();
})();
