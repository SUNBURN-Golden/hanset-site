/* Shared Home/Finder explorer. Venue cards are built into HTML.
   URL state supports deep links; no storage or network access. */
(function () {
  'use strict';
  var list = document.getElementById('finder-list');
  if (!list) return;
  var $ = function (id) { return document.getElementById(id); };
  var cards = Array.from(list.querySelectorAll('.venue-card'));
  var form = document.querySelector('.filters');
  var fields = {sub: $('f-sub'), sort: $('f-sort'), q: $('f-q'), sunday: $('f-sunday'), price: $('f-price'), hyrox: $('f-hyrox'), cf: $('f-cf'), dropin: $('f-dropin'), cold: $('f-cold'), visitor: $('f-visitor')};
  var choices = {city: ['', 'seoul', 'busan', 'jeju', 'gyeonggi'], type: ['', 'box', 'sauna'], sub: ['', 'hotel', 'boutique', 'spa'], sort: ['', 'date', 'name'], sunday: ['', 'yes', 'no', 'unk'], price: ['', '1'], hyrox: ['', '1'], cf: ['', '1'], dropin: ['', '1'], cold: ['', '1'], visitor: ['', '1']};
  var flags = ['price', 'hyrox', 'cf', 'dropin', 'cold', 'visitor'];
  var st, view = 'list';
  function normalize(value) { return value.trim().toLowerCase().replace(/\s+/g, ' '); }
  function matchesWords(text, words) {
    var index = normalize(text);
    return words.every(function (word) { return index.includes(word); });
  }
  function readState() {
    var params = new URLSearchParams(location.search);
    st = {q: params.get('q') || ''};
    Object.keys(choices).forEach(function (key) {
      var value = params.get(key) || '';
      st[key] = choices[key].includes(value) ? value : '';
    });
    view = params.get('view') === 'map' || params.get('view') === 'area' ? 'map' : 'list';
    syncFields();
  }
  function syncFields() {
    Object.keys(fields).forEach(function (key) {
      if (!fields[key]) return;
      if (fields[key].type === 'checkbox') fields[key].checked = st[key] === '1';
      else fields[key].value = st[key];
    });
  }
  if (form) form.addEventListener('submit', function (event) { event.preventDefault(); });
  ['city', 'type'].forEach(function (group) {
    document.querySelectorAll('[data-seg="' + group + '"] button').forEach(function (button) {
      button.addEventListener('click', function () { st[group] = button.dataset.v; apply(true); });
    });
  });
  Object.keys(fields).forEach(function (key) {
    var field = fields[key];
    if (!field) return;
    field.addEventListener(key === 'q' ? 'input' : 'change', function () {
      st[key] = field.type === 'checkbox' ? (field.checked ? '1' : '') : field.value;
      apply(true);
    });
  });
  document.querySelectorAll('[data-reset]').forEach(function (button) {
    button.addEventListener('click', function () {
      Object.keys(st).forEach(function (key) { st[key] = ''; });
      view = 'list';
      syncFields();
      apply(true);
    });
  });
  function wideFinder() {
    return !!(window.matchMedia && window.matchMedia('(min-width:980px)').matches);
  }
  function setView(next, writeURL) {
    view = next === 'map' ? 'map' : 'list';
    var board = $('place-map');
    var wide = wideFinder();
    if (board) board.hidden = wide ? false : view !== 'map';
    if (list) list.hidden = wide ? false : view === 'map';
    if ($('view-list')) $('view-list').setAttribute('aria-pressed', String(view === 'list'));
    if ($('view-map')) $('view-map').setAttribute('aria-pressed', String(view === 'map'));
    if (writeURL) writeSearch();
  }
  ['view-list', 'view-map'].forEach(function (id) {
    if (!$(id)) return;
    $(id).addEventListener('click', function () { setView(id === 'view-map' ? 'map' : 'list', true); });
  });
  if (window.addEventListener) window.addEventListener('resize', function () { setView(view, false); });
  ['all', 'seoul', 'busan', 'jeju', 'gyeonggi'].forEach(function (city) {
    var button = $('jump-' + city);
    if (!button) return;
    button.addEventListener('click', function () {
      st.city = button.dataset.city || '';
      apply(true);
    });
  });
  function writeSearch() {
    var params = new URLSearchParams();
    Object.keys(st).forEach(function (key) { if (st[key]) params.set(key, st[key]); });
    if (view === 'map') params.set('view', 'map');
    var search = params.toString();
    history.replaceState(null, '', location.pathname + (search ? '?' + search : '') + location.hash);
  }
  function apply(writeURL) {
    var ordered = cards.slice();
    if (st.sort === 'date') ordered.sort(function (a, b) { return b.dataset.date.localeCompare(a.dataset.date); });
    else if (st.sort === 'name') ordered.sort(function (a, b) { return a.dataset.title.localeCompare(b.dataset.title, document.documentElement && document.documentElement.lang === 'ko' ? 'ko' : 'en'); });
    ordered.forEach(function (card) { list.appendChild(card); });
    var count = 0, words = normalize(st.q).split(' '), unknownSunday = false;
    ordered.forEach(function (card) {
      var d = card.dataset;
      var eligible = ['city', 'type', 'sub'].every(function (key) { return !st[key] || d[key] === st[key]; }) &&
        flags.every(function (key) { return st[key] !== '1' || d[key] === '1'; }) &&
        matchesWords(d.name, words);
      if (eligible && d.sunday === 'unk') unknownSunday = true;
      var matches = eligible && (!st.sunday || d.sunday === st.sunday);
      card.hidden = !matches;
      if (matches) count++;
    });
    document.querySelectorAll('[data-seg] button').forEach(function (button) {
      var group = button.closest('[data-seg]').dataset.seg;
      button.setAttribute('aria-pressed', String(button.dataset.v === st[group]));
    });
    ['all', 'seoul', 'busan', 'jeju', 'gyeonggi'].forEach(function (city) {
      var button = $('jump-' + city);
      if (!button) return;
      var value = button.dataset.city || '';
      button.setAttribute('aria-pressed', String(value === st.city));
    });
    if ($('f-count')) $('f-count').textContent = document.documentElement && document.documentElement.lang === 'ko' ? count + '곳' : count + (count === 1 ? ' place' : ' places');
    if ($('f-empty')) $('f-empty').hidden = count !== 0;
    var sundayHint = st.sunday === 'yes' && unknownSunday;
    if ($('f-no-match')) $('f-no-match').hidden = sundayHint;
    if ($('f-no-sunday')) $('f-no-sunday').hidden = !sundayHint;
    var moreCount = ['sub', 'sunday', 'price', 'hyrox', 'cf', 'sort'].filter(function (key) { return !!st[key]; }).length;
    if ($('f-more-count')) $('f-more-count').textContent = moreCount ? (document.documentElement && document.documentElement.lang === 'ko' ? '(' + moreCount + '개 적용)' : '(' + moreCount + ' applied)') : '';
    setView(view, false);
    if (writeURL) writeSearch();
  }
  window.addEventListener('popstate', function () { readState(); apply(false); });
  if (window.CSS && CSS.supports('appearance', 'base-select')) {
    document.querySelectorAll('.filters select').forEach(function (sel) {
      sel.addEventListener('pointerdown', function () {
        var room = window.innerHeight - sel.getBoundingClientRect().bottom;
        var need = sel.options.length * 48 + 24;
        if (room < need) window.scrollBy(0, need - room);
      });
    });
  }
  readState();
  apply(false);
})();
