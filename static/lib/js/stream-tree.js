/* 视频管理：摄像头分类树（列表/实时画面共用同一份选择） */
(function () {
    var STORAGE_KEY = 'chaoxi.streamGroup';
    var activeGroup = -1;
    var onSelect = null;

    function esc(value) {
        return String(value == null ? '' : value)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;')
            .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }

    function node(group, name, total, online, offline) {
        var counts = '';
        if (online != null || offline != null) {
            counts = '<span class="c-on" title="在线 ' + (online || 0) + ' 路">● ' + (online || 0) + '</span>'
                + '<span class="c-off" title="离线 ' + (offline || 0) + ' 路">○ ' + (offline || 0) + '</span>';
        } else if (total != null && total !== '') {
            counts = '<span class="c-total">' + total + '</span>';
        }
        return '<button type="button" class="tree-node" data-group="' + group + '">'
            + '<span class="dot"></span><span class="name" title="' + esc(name) + '">'
            + esc(name) + '</span><span class="counts">' + counts + '</span></button>';
    }

    function paint(mount) {
        mount.querySelectorAll('.tree-node').forEach(function (btn) {
            var group = parseInt(btn.getAttribute('data-group'), 10);
            btn.classList.toggle('active', group === activeGroup);
            btn.addEventListener('click', function () {
                activeGroup = group;
                try { localStorage.setItem(STORAGE_KEY, String(group)); } catch (e) {}
                paint(mount);
                if (onSelect) onSelect(group);
            });
        });
    }

    window.StreamTree = {
        storageKey: STORAGE_KEY,
        saved: function () {
            var value = parseInt(localStorage.getItem(STORAGE_KEY) || '-1', 10);
            return isNaN(value) ? -1 : value;
        },
        init: function (options) {
            options = options || {};
            var mount = document.getElementById(options.mount || 'streamTree');
            if (!mount) return;
            onSelect = options.onSelect || function () {};
            activeGroup = options.selected != null ? Number(options.selected) : this.saved();

            Api.get('/stream/openCameraGroups').then(function (res) {
                if (!res || res.code !== 1000) {
                    mount.innerHTML = '<div class="tree-empty">分类加载失败，点击重试</div>';
                    mount.onclick = function () { window.StreamTree.init(options); };
                    return;
                }
                var groups = (res.data || []).filter(function (g) { return Number(g.state) === 1; });
                var summary = res.summary || {};
                var html = '<div class="stream-tree-head"><span>摄像头分类</span>'
                    + '<button type="button" class="tree-manage" id="treeManageBtn">管理分组</button></div>'
                    + '<div class="stream-tree-body">'
                    + node(-1, '全部摄像头', summary.total, summary.online, summary.offline)
                    + node(0, '未分组', summary.ungrouped, summary.ungrouped_online, summary.ungrouped_offline);
                if (groups.length) {
                    html += '<div class="tree-sep"></div>';
                    groups.forEach(function (group) {
                        html += node(Number(group.id), group.name, group.stream_count || 0,
                            group.online_count || 0, group.offline_count || 0);
                    });
                }
                html += '</div>';
                mount.innerHTML = html;
                var manage = document.getElementById('treeManageBtn');
                if (manage && typeof options.onManage === 'function') {
                    manage.addEventListener('click', options.onManage);
                }
                paint(mount);
            }).catch(function () {
                mount.innerHTML = '<div class="tree-empty">分类加载失败，点击重试</div>';
                mount.onclick = function () { window.StreamTree.init(options); };
            });
        },
        setActive: function (group) {
            activeGroup = Number(group);
            var mount = document.getElementById('streamTree');
            if (mount) paint(mount);
        },
        current: function () { return activeGroup; }
    };
})();
