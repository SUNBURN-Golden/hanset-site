/* On-device saved places. No network access. */
(function () {
  'use strict';
  var KEY = 'hanset-saved';
  function read() {
    try {
      var raw = localStorage.getItem(KEY);
      var data = raw ? JSON.parse(raw) : [];
      return Array.isArray(data) ? data.filter(function (item) { return typeof item === 'string' && item; }) : [];
    } catch (err) { return []; }
  }
  function write(items) {
    try { localStorage.setItem(KEY, JSON.stringify(items.slice(0, 80))); } catch (err) {}
  }
  function syncButtons() {
    var saved = read();
    Array.prototype.forEach.call(document.querySelectorAll('[data-save]'), function (button) {
      var on = saved.indexOf(button.getAttribute('data-save')) >= 0;
      button.setAttribute('aria-pressed', String(on));
      var ko = !!(document.documentElement && document.documentElement.lang === 'ko');
      button.textContent = on ? (ko ? '저장됨' : 'Saved') : (ko ? '저장' : 'Save');
    });
  }
  function renderList() {
    var list = document.getElementById('saved-list');
    var empty = document.getElementById('saved-empty');
    if (!list) return;
    var saved = read();
    var shown = 0;
    Array.prototype.forEach.call(list.querySelectorAll('[data-saved-item]'), function (item) {
      var on = saved.indexOf(item.getAttribute('data-saved-item')) >= 0;
      item.hidden = !on;
      if (on) shown++;
    });
    if (empty) empty.hidden = shown !== 0;
  }
  Array.prototype.forEach.call(document.querySelectorAll('[data-save]'), function (button) {
    button.addEventListener('click', function (event) {
      event.preventDefault();
      event.stopPropagation();
      var slug = button.getAttribute('data-save');
      var items = read();
      var index = items.indexOf(slug);
      if (index >= 0) items.splice(index, 1);
      else items.unshift(slug);
      write(items);
      syncButtons();
      renderList();
    });
  });
  syncButtons();
  renderList();
})();
