/* Venue detail helpers: optional visit-date guidance and on-device copy of the
   public Korean name · address. No storage, geolocation, or network access. */
(function () {
  'use strict';
  var ko = !!(document.documentElement && document.documentElement.lang === 'ko');
  function msg(koText, enText) { return ko ? koText : enText; }

  // Optional planned-visit date: only ever repeats already-published facts.
  var box = document.getElementById('visit-date');
  var input = document.getElementById('visit-date-input');
  var status = document.getElementById('visit-date-status');
  if (box && input && status) {
    var occurrences = (box.getAttribute('data-occurrences') || '').split(',').filter(Boolean);
    var sundayClosure = box.getAttribute('data-sunday-closure') === '1';
    var sunday = box.getAttribute('data-sunday') || '';
    var until = box.getAttribute('data-until') || '';
    function update() {
      var iso = input.value;
      if (!iso) return;
      var weekday = new Date(iso + 'T00:00:00').getDay();
      var isSunday = weekday === 0;
      if (occurrences.indexOf(iso) !== -1) {
        status.textContent = msg('이 날짜는 확인된 휴무일이에요.', 'This date is a confirmed closed day.');
      } else if ((sundayClosure || sunday === 'no') && isSunday) {
        // `sunday === 'no'` also covers structured Sunday evidence (e.g. an
        // official page stating Sunday closure) with no closed_days record.
        status.textContent = msg('일요일 휴무가 확인됐어요.', 'Closed on Sundays — confirmed.');
      } else if (sunday === 'yes' && isSunday) {
        status.textContent = msg('일요일 운영이 확인됐어요.', 'Open on Sundays — confirmed.');
      } else if (until && iso > until) {
        status.textContent = msg('휴무 정보가 지난 범위예요 — 가기 전에 확인해 주세요.', 'Closure info covers an earlier range — check before you go.');
      } else {
        status.textContent = msg('가기 전에 확인해 주세요.', 'Check before you go.');
      }
    }
    input.addEventListener('change', update);
  }

  // Copy the public name · address on this device. Blocked clipboard falls back
  // to a selectable textarea; no automatic external request is ever made.
  var btn = document.getElementById('copy-name-addr');
  var fallback = document.getElementById('copy-name-addr-fallback');
  if (btn) {
    btn.addEventListener('click', function () {
      var text = btn.getAttribute('data-copy') || '';
      function done() {
        var ok = document.getElementById('copy-name-addr-ok');
        if (ok) ok.hidden = false;
      }
      function fail() {
        if (fallback) {
          fallback.hidden = false;
          fallback.value = text;
          fallback.select();
        }
      }
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, fail);
      } else {
        fail();
      }
    });
  }
})();
