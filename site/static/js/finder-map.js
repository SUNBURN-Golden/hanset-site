/* Finder map and place sheet. Pins use published city/district only. */
(function () {
  'use strict';
  var map = document.getElementById('place-map');
  var world = document.getElementById('map-world');
  var sheet = document.getElementById('place-sheet');
  var list = document.getElementById('finder-list');
  if (!map || !world || !list) return;

  var pins = Array.prototype.slice.call(document.querySelectorAll('.place-pin'));
  var cards = Array.prototype.slice.call(list.querySelectorAll('.venue-card'));
  var scale = 1, panX = 0, panY = 0, drag = null;

  // Percent positions on the local Korea drawing, keyed by published district.
  var DISTRICTS = {
    'jung-gu, seoul': [43, 30],
    'gangnam-gu, seoul': [47, 35],
    'hannam-dong, yongsan-gu, seoul': [42, 33],
    'seocho-gu, seoul': [44, 37],
    'gangdong-gu, seoul': [51, 32],
    'yeongdeungpo-gu, seoul': [38, 34],
    'gwangjin-gu, seoul': [48, 30],
    'songpa-gu, seoul': [50, 35],
    'noryangjin': [40, 36],
    'noryangjin, dongjak-gu, seoul': [40, 36],
    'mapo-gu, seoul': [39, 29],
    'gangseo-gu, seoul': [36, 31],
    'gangbuk-gu, seoul': [43, 25],
    'gwanak-gu, seoul': [41, 39],
    'nowon-gu, seoul': [47, 25],
    'haeundae-gu, busan': [68, 68],
    'jung-gu, busan': [64, 70],
    'nam-gu, busan': [66, 69],
    'dongnae-gu, busan': [66, 66],
    'seo-gu, busan': [63, 69],
    'busan': [65, 68],
    'seogwipo, jeju': [46, 86],
    'jungmun, seogwipo, jeju': [42, 87],
    'jeju-si, jeju': [45, 84],
    'deogyang-gu, goyang, gyeonggi': [39, 28],
    'icheon, gyeonggi': [50, 36]
  };
  var CITIES = {seoul: [43, 32], busan: [65, 68], jeju: [45, 86], gyeonggi: [46, 32]};

  function placeKey(text) {
    return String(text || '').toLowerCase().split('·')[0].replace(/\(.*?\)/g, '').replace(/\s+/g, ' ').trim();
  }
  function coords(pin, card) {
    var key = placeKey(pin.getAttribute('data-place'));
    if (DISTRICTS[key]) return DISTRICTS[key];
    var city = card && card.dataset.city;
    return CITIES[city] || [50, 48];
  }
  function cardBySlug(slug) {
    for (var i = 0; i < cards.length; i++) if (cards[i].dataset.slug === slug) return cards[i];
    return null;
  }
  function applyTransform() {
    world.style.transform = 'translate(' + panX + 'px,' + panY + 'px) scale(' + scale + ')';
  }
  function layoutPins() {
    var groups = {};
    pins.forEach(function (pin) {
      var card = cardBySlug(pin.getAttribute('data-pin-slug'));
      pin.hidden = !card || card.hidden;
      if (pin.hidden) return;
      var frame = document.querySelector('.map-frame');
      var key = frame && frame.clientWidth < 520 ? ('city:' + card.dataset.city) : placeKey(pin.getAttribute('data-place'));
      (groups[key] ||= []).push(pin);
    });
    Object.keys(groups).forEach(function (key) {
      var items = groups[key];
      var card = cardBySlug(items[0].getAttribute('data-pin-slug'));
      var point = key.indexOf('city:') === 0 ? (CITIES[card.dataset.city] || [50, 48]) : coords(items[0], card);
      var cols = Math.ceil(Math.sqrt(items.length));
      var rows = Math.ceil(items.length / cols);
      var frame = document.querySelector('.map-frame');
      var gap = frame && frame.clientWidth < 520 ? 16 : 22;
      var step = Math.max(3.2, gap / Math.max(frame ? frame.clientWidth : 320, 1) * 100);
      items.forEach(function (pin, index) {
        var col = index % cols, row = Math.floor(index / cols);
        pin.style.left = (point[0] + (col - (cols - 1) / 2) * step) + '%';
        pin.style.top = (point[1] + (row - (rows - 1) / 2) * step) + '%';
      });
    });
  }
  function closeSheet() {
    if (!sheet) return;
    sheet.hidden = true;
    Array.prototype.forEach.call(sheet.querySelectorAll('[data-sheet]'), function (panel) { panel.hidden = true; });
  }
  function closeIfHidden() {
    if (!sheet || sheet.hidden) return;
    var open = sheet.querySelector('[data-sheet]:not([hidden])');
    if (!open) return;
    var card = cardBySlug(open.getAttribute('data-sheet'));
    if (!card || card.hidden) closeSheet();
  }
  function openSheet(slug) {
    if (!sheet) return;
    var found = false;
    Array.prototype.forEach.call(sheet.querySelectorAll('[data-sheet]'), function (panel) {
      var on = panel.getAttribute('data-sheet') === slug;
      panel.hidden = !on;
      if (on) found = true;
    });
    sheet.hidden = !found;
  }

  pins.forEach(function (pin) {
    pin.addEventListener('click', function () { openSheet(pin.getAttribute('data-pin-slug')); });
  });
  Array.prototype.forEach.call(document.querySelectorAll('[data-preview]'), function (button) {
    button.addEventListener('click', function (event) {
      event.preventDefault();
      event.stopPropagation();
      openSheet(button.getAttribute('data-preview'));
    });
  });
  var close = document.getElementById('sheet-close');
  if (close) close.addEventListener('click', closeSheet);
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') closeSheet();
  });

  var zoomIn = document.getElementById('map-zoom-in');
  var zoomOut = document.getElementById('map-zoom-out');
  if (zoomIn) zoomIn.addEventListener('click', function () { scale = Math.min(2.6, scale + 0.25); applyTransform(); });
  if (zoomOut) zoomOut.addEventListener('click', function () { scale = Math.max(1, scale - 0.25); if (scale === 1) { panX = 0; panY = 0; } applyTransform(); });

  map.addEventListener('pointerdown', function (event) {
    if (event.target.closest && event.target.closest('.place-pin, .map-tools, .area-cities')) return;
    drag = {x: event.clientX - panX, y: event.clientY - panY};
    map.setPointerCapture(event.pointerId);
  });
  map.addEventListener('pointermove', function (event) {
    if (!drag) return;
    panX = event.clientX - drag.x;
    panY = event.clientY - drag.y;
    applyTransform();
  });
  map.addEventListener('pointerup', function () { drag = null; });
  map.addEventListener('pointercancel', function () { drag = null; });

  if (window.MutationObserver) {
    var observer = new MutationObserver(function () { layoutPins(); closeIfHidden(); });
    cards.forEach(function (card) { observer.observe(card, {attributes: true, attributeFilter: ['hidden']}); });
  }
  layoutPins();
  applyTransform();
})();
