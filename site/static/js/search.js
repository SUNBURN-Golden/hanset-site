/* Local search over published, escaped HTML records. No fetch or storage. */
(function () {
  'use strict';
  var input = document.getElementById('home-q');
  var results = document.getElementById('search-results');
  if (!input || !results) return;
  var records = Array.from(results.querySelectorAll('[data-search]'));
  var count = document.getElementById('search-count');
  var finder = document.getElementById('open-finder');
  function normalize(value) { return value.trim().toLowerCase().replace(/\s+/g, ' '); }
  function matchesWords(text, words) {
    var index = normalize(text);
    return words.every(function (word) { return index.includes(word); });
  }
  function apply(writeURL) {
    var query = normalize(input.value), words = query.split(' '), total = 0;
    records.forEach(function (record) {
      var matches = !!query && matchesWords(record.dataset.search, words);
      record.hidden = !matches;
      if (matches) total++;
    });
    results.hidden = !query;
    var ko = !!(document.documentElement && document.documentElement.lang === 'ko');
    count.textContent = !query ? '' : total === 0 ? (ko ? '맞는 장소가 없어요.' : 'No matching places.') : (ko ? total + '곳' : total + (total === 1 ? ' place' : ' places'));
    var params = new URLSearchParams();
    if (query) params.set('q', input.value.trim());
    if (finder) finder.search = params.toString();
    if (writeURL) {
      history.replaceState(null, '', location.pathname + (params.toString() ? '?' + params.toString() : '') + location.hash);
    }
  }
  function restore() { input.value = new URLSearchParams(location.search).get('q') || ''; apply(false); }
  input.addEventListener('input', function () { apply(true); });
  input.form.addEventListener('submit', function (event) { event.preventDefault(); apply(true); });
  window.addEventListener('popstate', restore);
  restore();
})();
