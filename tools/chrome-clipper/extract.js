/* Injected in the isolated world only after the worker has granted begin. */
globalThis.HANSETExtract = function (expectedURL, documentKey) {
  const P = globalThis.HANSETPrivacy;
  if (P.safeURL(location.href) !== expectedURL) throw Error('document_mismatch');
  const inert = new Set(['template', 'noscript', 'script', 'style', 'textarea', 'title', 'iframe']);
  const blocked = new Set([...inert, 'svg', 'nav', 'header', 'footer', 'form', 'input', 'select',
    'option', 'optgroup', 'button', 'fieldset', 'legend', 'label', 'datalist', 'output']);
  function hiddenStyle(css) {
    // Match MinimalHTML even when a later declaration overrides the hiding rule.
    return css.replace(/\/\*[\s\S]*?\*\//g, '').toLowerCase().split(';').some(rule => {
      const colon = rule.indexOf(':');
      if (colon < 0) return false;
      const key = rule.slice(0, colon).trim();
      const value = rule.slice(colon + 1).replace(/\s+/g, '').replace(/!important$/, '');
      return (key === 'display' && value === 'none') ||
        (key === 'visibility' && ['hidden', 'collapse'].includes(value));
    });
  }
  function restricted(el) {
    const attr = name => el.getAttribute(name) || '';
    return el.hasAttribute('hidden') || el.hasAttribute('contenteditable') ||
      attr('aria-hidden').trim().toLowerCase() === 'true' ||
      /private|profile|message|comment|chat/i.test(attr('id') + ' ' + attr('class')) ||
      hiddenStyle(attr('style'));
  }
  function excluded(el) {
    if (blocked.has(el.localName) || restricted(el)) return true;
    const style = getComputedStyle(el);
    return style.display === 'none' || ['hidden', 'collapse'].includes(style.visibility);
  }
  function documentTitle() {
    // Head metadata has no layout. Only explicit restrictions apply.
    for (let el = document.head; el; el = el.parentElement) {
      if (restricted(el)) return '';
    }
    for (const el of document.head?.children || []) {
      if (el.localName === 'title' && !restricted(el)) return el.textContent;
    }
    return '';
  }

  const region = Array.from(document.querySelectorAll('main, article')).find(candidate => {
    for (let el = candidate.parentElement; el; el = el.parentElement) {
      if (inert.has(el.localName)) return false;
    }
    return true;
  });
  if (!region) throw Error('missing_minimal_region');
  for (let el = region; el; el = el.parentElement) {
    if (excluded(el)) throw Error('private_region');
  }
  if (!region.getClientRects().length) throw Error('private_region');

  // Snapshot both lists before pruning. Only connected originals have computed styles.
  const copy = region.cloneNode(true);
  const originals = region.querySelectorAll('*');
  const clones = copy.querySelectorAll('*');
  for (let i = 0; i < originals.length; i++) {
    if (excluded(originals[i])) clones[i].remove();
  }
  const excerpt = P.cleanText(copy.textContent.slice(0, 24000)).slice(0, 2000);
  if (!excerpt) throw Error('empty_region');
  if (P.safeURL(location.href) !== expectedURL) throw Error('document_mismatch');
  return {title: P.cleanText(documentTitle()).slice(0, 240), excerpt, locator: region.localName,
    facts: [], published_at: null, document_key: documentKey, final_url: expectedURL};
};
