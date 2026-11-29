/* AI 实时预览弹窗：用 iframe 承载独立预览页，避免和列表页的定时刷新互相影响 */
(function () {
    function frame() { return document.getElementById('aiPreviewFrame'); }

    window.openAiPreview = function (streamId, name) {
        var modal = document.getElementById('aiPreviewModal');
        var iframe = frame();
        if (!modal || !iframe) {
            window.location.href = '/stream/live' + (streamId ? ('?stream_id=' + encodeURIComponent(streamId)) : '');
            return;
        }
        var title = document.getElementById('aiPreviewName');
        if (title) title.textContent = name ? (' · ' + name) : '';
        var query = streamId ? ('?stream_id=' + encodeURIComponent(streamId) + '&embed=1') : '?embed=1';
        iframe.src = '/stream/live' + query;
        var newTab = document.getElementById('aiPreviewNewTab');
        if (newTab) newTab.href = '/stream/live' + (streamId ? ('?stream_id=' + encodeURIComponent(streamId)) : '');
        modal.classList.add('show');
        document.body.classList.add('modal-open');
    };

    window.closeAiPreview = function () {
        var modal = document.getElementById('aiPreviewModal');
        var iframe = frame();
        if (iframe) iframe.src = 'about:blank';
        if (modal) modal.classList.remove('show');
        document.body.classList.remove('modal-open');
    };

    window.streamOpenAiPreview = function () {
        window.openAiPreview(null, null);
    };

    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape') {
            var modal = document.getElementById('aiPreviewModal');
            if (modal && modal.classList.contains('show')) window.closeAiPreview();
        }
    });
})();
