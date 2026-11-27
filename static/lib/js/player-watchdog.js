/* 播放看门狗：多信号判断画面是否真的卡住，卡住时回调页面重建播放器。
 *
 * 旧实现只依赖 requestVideoFrameCallback 的链式回调：EasyPlayer 内部重排
 * MSE / 替换 video 元素后，回调链可能断掉，lastFrameAt 永不更新，于是把正常
 * 播放误判成卡死，页面不断重建播放器，表现为“一直正在连接”。
 *
 * 新实现同时参考“已解码帧数增长”“currentTime 前进”“rVFC 回调”三个信号，
 * 只有三者都不再前进才判定卡死；同时在新 video 元素上重新挂载回调。
 */
(function () {
    function attach(target, onStall, options) {
        options = options || {};
        var stallMs = options.stallMs || 12000;
        var graceMs = options.graceMs || 15000;
        var interval = options.interval || 1000;
        var startedAt = Date.now();
        var lastProgressAt = startedAt;
        var lastTime = null;
        var lastFrames = -1;
        var timer = null;
        var stopped = false;
        var fired = false;
        var video = null;
        var rfcPending = false;
        var rfcHandle = null;

        function getVideo() {
            if (typeof target === 'function') return target();
            if (target && target.tagName === 'VIDEO') return target;
            return target ? target.querySelector('video') : null;
        }

        function readFrames(el) {
            try {
                var quality = el.getVideoPlaybackQuality ? el.getVideoPlaybackQuality() : null;
                if (quality && typeof quality.totalVideoFrames === 'number') return quality.totalVideoFrames;
                if (typeof el.webkitDecodedFrameCount === 'number') return el.webkitDecodedFrameCount;
                if (typeof el.mozDecodedFrames === 'number') return el.mozDecodedFrames;
            } catch (e) {}
            return -1;
        }

        function armCallback() {
            if (stopped || rfcPending) return;
            var el = video;
            if (!el || !el.requestVideoFrameCallback) return;
            rfcPending = true;
            try {
                rfcHandle = el.requestVideoFrameCallback(function () {
                    rfcPending = false;
                    rfcHandle = null;
                    if (stopped || el !== video) return;
                    lastProgressAt = Date.now();
                    armCallback();
                });
            } catch (e) {
                rfcPending = false;
                rfcHandle = null;
            }
        }

        function disarmCallback() {
            var el = video;
            if (!el || rfcHandle === null || !el.cancelVideoFrameCallback) {
                rfcHandle = null;
                rfcPending = false;
                return;
            }
            try { el.cancelVideoFrameCallback(rfcHandle); } catch (e) {}
            rfcHandle = null;
            rfcPending = false;
        }

        function attachTo(el) {
            disarmCallback();
            video = el;
            lastTime = null;
            lastFrames = -1;
            lastProgressAt = Date.now();
            armCallback();
        }

        function sample() {
            if (stopped) return;
            var next = getVideo();
            if (next !== video) attachTo(next);
            if (document.hidden) {
                lastProgressAt = Date.now();
                return;
            }
            if (!video) return;
            var now = Date.now();
            if (video.ended || (video.error && video.error.code)) {
                fire('ended');
                return;
            }

            var time = 0;
            var frames = -1;
            try {
                time = Number(video.currentTime) || 0;
                frames = readFrames(video);
            } catch (e) {}
            var progressed = false;
            if (lastTime !== null && time > lastTime + 0.005) progressed = true;
            if (frames >= 0 && lastFrames >= 0 && frames > lastFrames) progressed = true;
            lastTime = time;
            if (frames >= 0) lastFrames = frames;
            if (progressed) lastProgressAt = now;

            if (now - startedAt < graceMs) return;

            var idle = now - lastProgressAt;
            if (idle > 3000 && video.paused) {
                disarmCallback();
                try {
                    var playing = video.play();
                    if (playing && playing.catch) playing.catch(function () {});
                } catch (e) {}
                armCallback();
            }
            if (idle > stallMs) fire('stalled');
        }

        function fire(reason) {
            if (fired || stopped) return;
            fired = true;
            stop();
            if (typeof onStall === 'function') onStall(reason);
        }

        function stop() {
            stopped = true;
            if (timer) { clearInterval(timer); timer = null; }
            disarmCallback();
        }

        function reset() {
            startedAt = Date.now();
            lastProgressAt = Date.now();
            lastTime = null;
            lastFrames = -1;
            fired = false;
        }

        video = getVideo();
        armCallback();
        timer = setInterval(sample, interval);
        return { stop: stop, reset: reset };
    }

    window.PlayerWatchdog = { attach: attach };
})();
