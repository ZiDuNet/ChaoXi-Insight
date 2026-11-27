/* 通知中心：推流 / 拉流 / 解码 / 推理 / 服务异常
 * - 每 15 秒轮询 /system/openNotices（页面隐藏时暂停）
 * - 新增异常在右上角弹卡片，6 秒自动消失；点击打开详情
 * - 已读 / 忽略状态保存在 localStorage，24 小时内不再打扰
 */
(function () {
  'use strict';

  var POLL_MS = 15000;
  var TOAST_MS = 6000;
  var DISMISS_MS = 24 * 3600 * 1000;
  var READ_KEY = 'cx_notice_read';
  var DISMISS_KEY = 'cx_notice_dismissed';

  var state = { items: [], known: null, timer: null, loaded: false };

  function readMap(key) {
    try {
      var raw = localStorage.getItem(key);
      var data = raw ? JSON.parse(raw) : {};
      return data && typeof data === 'object' ? data : {};
    } catch (e) { return {}; }
  }

  function writeMap(key, data) {
    var now = Date.now();
    var out = {};
    Object.keys(data).forEach(function (id) {
      if (Number(data[id]) > now) out[id] = data[id];
    });
    try { localStorage.setItem(key, JSON.stringify(out)); } catch (e) {}
  }

  function markRead(ids) {
    var map = readMap(READ_KEY);
    var expire = Date.now() + DISMISS_MS;
    ids.forEach(function (id) { map[id] = expire; });
    writeMap(READ_KEY, map);
  }

  function isRead(id) {
    return !!readMap(READ_KEY)[id];
  }

  function isDismissed(id) {
    return !!readMap(DISMISS_KEY)[id];
  }

  function dismiss(id) {
    var map = readMap(DISMISS_KEY);
    map[id] = Date.now() + DISMISS_MS;
    writeMap(DISMISS_KEY, map);
  }

  function visibleItems() {
    return state.items.filter(function (item) { return !isDismissed(item.id); });
  }

  function unreadItems() {
    return visibleItems().filter(function (item) { return !isRead(item.id); });
  }

  function esc(text) {
    return String(text === undefined || text === null ? '' : text)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function durationText(seconds) {
    var value = Math.max(0, Number(seconds) || 0);
    if (value < 60) return '刚刚';
    if (value < 3600) return Math.floor(value / 60) + ' 分钟';
    return Math.floor(value / 3600) + ' 小时';
  }

  var KIND_LABEL = {
    push: '推流', pull: '拉流', decode: '解码',
    inference: '推理', analysis: '分析', service: '服务'
  };

  function renderList() {
    var listEl = document.getElementById('noticeList');
    var emptyEl = document.getElementById('noticeEmpty');
    var summaryEl = document.getElementById('noticeSummary');
    if (!listEl) return;
    var items = visibleItems();
    if (!items.length) {
      listEl.innerHTML = '';
      if (emptyEl) emptyEl.hidden = false;
    } else {
      if (emptyEl) emptyEl.hidden = true;
      listEl.innerHTML = items.map(function (item) {
        var unread = isRead(item.id) ? '' : ' unread';
        return '<div class="notice-item ' + esc(item.level) + unread + '" data-id="' + esc(item.id) + '">'
          + '<div class="ni-top"><span class="ni-kind">' + esc(KIND_LABEL[item.kind] || item.kind) + '</span>'
          + '<span class="ni-title">' + esc(item.title) + '</span>'
          + '<button type="button" class="ni-close" data-dismiss="' + esc(item.id) + '" title="忽略">✕</button></div>'
          + '<div class="ni-detail">' + esc(item.detail) + '</div>'
          + '<div class="ni-foot"><span>持续 ' + durationText(item.duration_sec) + '</span>'
          + (item.link ? '<a href="' + esc(item.link) + '">' + esc(item.action || '查看') + ' →</a>' : '')
          + '</div></div>';
      }).join('');
    }
    if (summaryEl) {
      var critical = items.filter(function (i) { return i.level === 'critical'; }).length;
      summaryEl.textContent = items.length
        ? (critical ? critical + ' 项严重 / ' : '') + items.length + ' 项异常'
        : '';
    }
  }

  function renderBadge() {
    var badge = document.getElementById('noticeBadge');
    if (!badge) return;
    var count = unreadItems().length;
    if (count > 0) {
      badge.hidden = false;
      badge.textContent = count > 99 ? '99+' : String(count);
      badge.classList.toggle('critical', visibleItems().some(function (i) {
        return i.level === 'critical' && !isRead(i.id);
      }));
    } else {
      badge.hidden = true;
    }
  }

  function toast(item) {
    var holder = document.getElementById('noticeToasts');
    if (!holder) return;
    trimToasts(holder);
    var el = document.createElement('div');
    el.className = 'notice-toast ' + item.level;
    el.innerHTML = '<div class="nt-head"><span class="nt-kind">' + esc(KIND_LABEL[item.kind] || item.kind)
      + '</span><b>' + esc(item.title) + '</b></div>'
      + '<div class="nt-detail">' + esc(item.detail) + '</div>'
      + (item.link ? '<a class="nt-link" href="' + esc(item.link) + '">' + esc(item.action || '查看') + ' →</a>' : '');
    holder.appendChild(el);
    var timer = setTimeout(function () {
      el.classList.add('leaving');
      setTimeout(function () { el.remove(); }, 300);
    }, TOAST_MS);
    el.addEventListener('click', function (ev) {
      if (ev.target.classList.contains('nt-link')) return;
      clearTimeout(timer);
      el.remove();
      openPanel(true);
    });
  }

  function toastRecovered(item) {
    toastRecoveredBatch([item]);
  }

  function toastRecoveredBatch(items) {
    if (!items || !items.length) return;
    var holder = document.getElementById('noticeToasts');
    if (!holder) return;
    trimToasts(holder);
    var el = document.createElement('div');
    el.className = 'notice-toast recovered';
    var title = items.length === 1 ? items[0].title : items.length + ' 项异常已恢复';
    var detail = items.length === 1 ? '' : '<div class="nt-detail">'
      + items.slice(0, 3).map(function (item) { return esc(item.title); }).join('、')
      + (items.length > 3 ? ' 等' : '') + '</div>';
    el.innerHTML = '<div class="nt-head"><span class="nt-kind">恢复</span><b>' + esc(title) + '</b></div>' + detail;
    holder.appendChild(el);
    setTimeout(function () {
      el.classList.add('leaving');
      setTimeout(function () { el.remove(); }, 300);
    }, 5000);
  }

  function trimToasts(holder) {
    while (holder.children.length >= 3) holder.removeChild(holder.firstElementChild);
  }

  function openPanel(force) {
    var panel = document.getElementById('noticePanel');
    var bell = document.getElementById('noticeBell');
    if (!panel || !bell) return;
    var show = typeof force === 'boolean' ? force : panel.hidden;
    panel.hidden = !show;
    bell.classList.toggle('active', show);
    if (show) {
      renderList();
      markRead(visibleItems().map(function (i) { return i.id; }));
      renderBadge();
    }
  }

  function apply(data) {
    var items = (data && data.items) || [];
    var previous = state.items;
    state.items = items;
    var ids = {};
    items.forEach(function (item) { ids[item.id] = true; });
    if (!state.loaded) {
      // 首次加载只建立基线，不弹历史异常，避免一进页面就刷屏。
      state.loaded = true;
      state.known = ids;
    } else {
      var known = state.known || {};
      items.forEach(function (item) {
        if (!known[item.id] && !isDismissed(item.id)) toast(item);
      });
      var recovered = previous.filter(function (item) { return !ids[item.id] && known[item.id]; });
      if (recovered.length) toastRecoveredBatch(recovered);
      state.known = ids;
    }
    renderList();
    renderBadge();
  }

  function poll() {
    if (document.hidden) return;
    fetch('/system/openNotices', { credentials: 'same-origin' })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (payload) {
        if (!payload || payload.code !== 1000) return;
        apply(payload.data || {});
      })
      .catch(function () {});
  }

  function bind() {
    var bell = document.getElementById('noticeBell');
    var panel = document.getElementById('noticePanel');
    var list = document.getElementById('noticeList');
    var readAll = document.getElementById('noticeReadAll');
    if (!bell || !panel) return;
    bell.addEventListener('click', function (ev) {
      ev.stopPropagation();
      openPanel();
    });
    document.addEventListener('click', function (ev) {
      if (!panel.hidden && !panel.contains(ev.target) && !bell.contains(ev.target)) openPanel(false);
    });
    if (readAll) {
      readAll.addEventListener('click', function (ev) {
        ev.stopPropagation();
        markRead(visibleItems().map(function (i) { return i.id; }));
        renderList();
        renderBadge();
      });
    }
    if (list) {
      list.addEventListener('click', function (ev) {
        var close = ev.target.closest ? ev.target.closest('[data-dismiss]') : null;
        if (close) {
          ev.stopPropagation();
          dismiss(close.getAttribute('data-dismiss'));
          renderList();
          renderBadge();
          return;
        }
        var card = ev.target.closest ? ev.target.closest('.notice-item') : null;
        if (card) {
          markRead([card.getAttribute('data-id')]);
          renderBadge();
          card.classList.remove('unread');
        }
      });
    }
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden) poll();
    });
  }

  function start() {
    bind();
    poll();
    state.timer = setInterval(poll, POLL_MS);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();
