/* cache.js — 本地缓存（localStorage）stale-while-revalidate 提速首屏 */
const Cache = (() => {
  const V = (function () {
    try {
      const cs = document.currentScript;
      if (cs && cs.src) { const m = cs.src.match(/[?&]v=([^&]+)/); if (m) return m[1]; }
      const ss = document.querySelectorAll('script[src*="static/js/"]');
      for (let i = 0; i < ss.length; i++) { const m2 = ss[i].src.match(/[?&]v=([^&]+)/); if (m2) return m2[1]; }
    } catch (e) {}
    return (typeof window !== 'undefined' && window.V) || 'v0';
  })();
  const PFX = 'subhub:c:' + V + ':';
  let ok = true;
  try { localStorage.setItem(PFX + '__t', '1'); localStorage.removeItem(PFX + '__t'); } catch (e) { ok = false; }
  // D5-P2：清理其它（旧）缓存版本前缀，避免升级后旧键永久残留占用配额。
  try {
    const stale = [];
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (k && k.indexOf('subhub:c:') === 0 && k.indexOf(PFX) !== 0) stale.push(k);
    }
    stale.forEach(k => { try { localStorage.removeItem(k); } catch (e) {} });
  } catch (e) {}
  function get(k, maxAgeMs) {
    if (!ok) return undefined;
    try {
      const raw = localStorage.getItem(PFX + k);
      if (!raw) return undefined;
      const o = JSON.parse(raw);
      if (!o || typeof o.t !== 'number') return undefined;
      if (maxAgeMs && (Date.now() - o.t) > maxAgeMs) return undefined;
      return o.v;
    } catch (e) { return undefined; }
  }
  function set(k, v) {
    if (!ok) return;
    const payload = JSON.stringify({ t: Date.now(), v: v });
    try { localStorage.setItem(PFX + k, payload); }
    catch (e) { prune(); try { localStorage.setItem(PFX + k, payload); } catch (_) {} }
  }
  function del(k) { try { localStorage.removeItem(PFX + k); } catch (e) {} }
  function prune() {
    try {
      const ks = [];
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        if (k && k.indexOf(PFX) === 0 && k !== PFX + '__t') ks.push(k);
      }
      ks.map(k => { try { return [k, (JSON.parse(localStorage.getItem(k)) || {}).t || 0]; } catch (e) { return [k, 0]; } })
        .sort((a, b) => a[1] - b[1])
        .slice(0, Math.max(1, ks.length >> 1))
        .forEach(p => { try { localStorage.removeItem(p[0]); } catch (e) {} });
    } catch (e) {}
  }
  return { get: get, set: set, del: del, prune: prune, ok: function () { return ok; } };
})();
