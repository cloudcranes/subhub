/* corrections.js — 人工集号纠偏记忆：查看、筛选、启停、删除与反推 season_map */
let EC_ITEMS = [], EC_FACETS = {}, EC_SUGGESTIONS = [];
let EC_FILTER = { q: '', source: '', enabled: 'all' };
let EC_GEN = 0, EC_SEARCH_TIMER = 0;

const EC_SOURCE_LABEL = {
  manual: '人工改名',
  rename: '人工改名',
  cloud_rename: '媒体库改名',
  review: '人工复核',
};
const EC_CONFIDENCE = {
  high: '高',
  medium: '中',
  low: '低 · 需核对',
};

function ecSourceLabel(s) {
  s = String(s == null ? '' : s);
  return EC_SOURCE_LABEL[s] || s || '未知来源';
}

function ecEp(season, episode) {
  return 'S' + String(int(season)).padStart(2, '0') + 'E'
    + String(int(episode)).padStart(2, '0');
}

function ecMapText(raw) {
  if (!raw) return '（空）';
  try {
    const o = JSON.parse(raw);
    if (o && typeof o === 'object' && !Array.isArray(o)) {
      return Object.keys(o).sort((a, b) => int(a) - int(b))
        .map(k => int(k) + ':' + int(o[k])).join(', ');
    }
  } catch (e) {}
  return String(raw);
}

function ecFilterPath(extra) {
  let p = '?limit=' + (extra || 1000);
  if (EC_FILTER.q) p += '&q=' + encodeURIComponent(EC_FILTER.q);
  if (EC_FILTER.source) p += '&source=' + encodeURIComponent(EC_FILTER.source);
  if (EC_FILTER.enabled !== 'all') p += '&enabled=' + encodeURIComponent(EC_FILTER.enabled);
  return p;
}

function ecSetEnabled(v, btn) {
  EC_FILTER.enabled = v || 'all';
  $$('#ecenabled .chip').forEach(x => {
    const on = x === btn;
    x.classList.toggle('on', on);
    x.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
  loadCorrections();
}

function ecSourceChanged(v) {
  EC_FILTER.source = v || '';
  loadCorrections();
}

function ecSearch(v) {
  clearTimeout(EC_SEARCH_TIMER);
  EC_SEARCH_TIMER = setTimeout(() => {
    EC_FILTER.q = String(v == null ? '' : v).trim();
    loadCorrections();
  }, 260);
}

function ecRenderStats() {
  const f = EC_FACETS || {};
  const rows = [
    ['总记录', int(f.total) || EC_ITEMS.length],
    ['启用中', int(f.enabled)],
    ['已停用', int(f.disabled)],
    ['累计命中', int(f.hits)],
    ['涉及剧集', int(f.shows)],
  ];
  const el = $('#ecstats');
  if (el) el.innerHTML = rows.map(([k, v]) =>
    `<div class="rs"><span>${esc(k)}</span><b>${int(v)}</b></div>`).join('');
}

function ecRenderSources() {
  const sel = $('#ecsource');
  if (!sel) return;
  const srcs = (EC_FACETS && EC_FACETS.sources) || [];
  const seen = new Set(srcs.map(x => String(x.source || '')));
  if (EC_FILTER.source) seen.add(EC_FILTER.source);
  sel.innerHTML = '<option value="">全部来源</option>' + [...seen].filter(Boolean).map(s =>
    `<option value="${attr(s)}"${EC_FILTER.source === s ? ' selected' : ''}>${esc(ecSourceLabel(s))}</option>`
  ).join('');
}

function ecRenderRows() {
  const body = $('#ecbody');
  if (!body) return;
  const count = $('#eccount');
  if (count) count.textContent = `共 ${EC_ITEMS.length} 条`;
  if (!EC_ITEMS.length) {
    body.innerHTML = '<div class="empty">暂无纠偏记录。在媒体库改名或人工复核中修正集号后会自动记录。</div>';
    return;
  }
  body.innerHTML = '<div class="table-wrap"><table class="ec-table"><thead><tr>'
    + '<th>剧名 / 键</th><th>纠偏</th><th>命中</th><th>来源</th><th>最近</th><th>状态</th><th>操作</th>'
    + '</tr></thead><tbody>' + EC_ITEMS.map(x => {
      const on = int(x.enabled) !== 0;
      const id = int(x.id);
      return `<tr class="${on ? '' : 'ec-off'}">
        <td><b>${esc(x.show_name || x.show_key || '未命名')}</b><div class="small mono">${esc(x.show_key || '')}</div></td>
        <td><span class="ec-map">${esc(ecEp(x.season, x.from_episode))} → ${esc(ecEp(x.to_season, x.to_episode))}</span></td>
        <td><span class="tag">${int(x.hits)} 次</span></td>
        <td>${esc(ecSourceLabel(x.source))}</td>
        <td class="small">${esc(ago(x.ts))}</td>
        <td><span class="ec-state ${on ? 'on' : 'off'}">${on ? '启用中' : '已停用'}</span></td>
        <td><div class="table-actions">
          <button class="btn-mini" onclick="ecToggle(${id},${on ? 0 : 1})">${on ? '停用' : '启用'}</button>
          <button class="btn-mini ec-danger" onclick="ecDelete(${id})">删除</button>
        </div></td>
      </tr>`;
    }).join('') + '</tbody></table></div>';
}

function ecRenderSuggestions() {
  const body = $('#ecsuggest');
  if (!body) return;
  if (!EC_SUGGESTIONS.length) {
    body.innerHTML = '<div class="empty">暂无可反推的季图建议。需要目标季 ≥ 2，且有绝对集号纠偏（如 S02E181→S02E11）及对应订阅。</div>';
    return;
  }
  body.innerHTML = EC_SUGGESTIONS.map((x, i) => {
    const conf = EC_CONFIDENCE[x.confidence] || x.confidence || '—';
    const warn = x.current_source === 'observed'
      ? '<div class="notice warn">当前季集数按已观察到的最大集号推断，应用前请核对。</div>' : '';
    const ev = (x.evidence || []).length
      ? `<div class="small mono ec-ev">${esc((x.evidence || []).join(' · '))}</div>` : '';
    return `<div class="ec-sug">
      <div class="ec-sug-head"><b>${esc(x.show_name || x.subscription_name || '')}</b>
        <span class="tag">置信度 ${esc(conf)}</span>${x.already ? '<span class="tag">已是此配置</span>' : ''}</div>
      <div class="small">订阅：${esc(x.subscription_name || '')} #${int(x.subscription_id)} · 第 ${int(x.season)} 季 · 支持 ${int(x.support)} 条 / 命中 ${int(x.hits)} 次</div>
      <div class="ec-sug-map"><span class="small">建议 season_map</span><code>${esc(x.season_map_text || '')}</code></div>
      <div class="small">${esc(x.reason || '')}</div>
      ${warn}${ev}
      <div class="form-actions">
        <button class="btn-mini" onclick="ecApply(${i})">${x.already ? '重新应用' : '核对并应用'}</button>
      </div>
    </div>`;
  }).join('');
}

async function loadEcSuggestions(gen) {
  try {
    const r = await api('/api/pan/episode_corrections/suggestions?limit=200', { timeout: 45000 });
    if (gen !== EC_GEN) return;
    EC_SUGGESTIONS = (r && r.items) || [];
    ecRenderSuggestions();
  } catch (e) {
    if (gen !== EC_GEN) return;
    const body = $('#ecsuggest');
    if (body) body.innerHTML = '<div class="empty">季图建议加载失败：' + esc(e.message || e) + '</div>';
  }
}

async function loadCorrections() {
  const gen = ++EC_GEN;
  try {
    const r = await api('/api/pan/episode_corrections' + ecFilterPath(1000), { timeout: 20000 });
    if (gen !== EC_GEN) return;
    EC_ITEMS = (r && r.items) || [];
    EC_FACETS = (r && r.facets) || {};
    ecRenderStats();
    ecRenderSources();
    ecRenderRows();
    loadEcSuggestions(gen);
  } catch (e) {
    if (gen !== EC_GEN) return;
    EC_ITEMS = [];
    const body = $('#ecbody');
    if (body) body.innerHTML = '<div class="empty">加载失败：' + esc(e.message || e) + '</div>';
    const count = $('#eccount');
    if (count) count.textContent = '加载失败';
  }
}

async function ecToggle(id, enabled) {
  try {
    const r = await api('/api/pan/episode_corrections/' + int(id), {
      method: 'POST', body: JSON.stringify({ enabled: int(enabled) ? 1 : 0 })
    });
    if (!r || !r.ok) throw new Error('记录不存在或已删除');
    toast(int(enabled) ? '已启用，后续换算会复用' : '已停用，后续换算不再复用', 'ok');
    loadCorrections();
  } catch (e) {
    toast('操作失败：' + (e.message || e), 'err');
  }
}

async function ecDelete(id) {
  const ok = await confirmDialog('删除这条纠偏记录？删除后不可恢复，后续换算也不再复用。', {
    title: '删除纠偏', confirmText: '删除', danger: true
  });
  if (!ok) return;
  try {
    const r = await api('/api/pan/episode_corrections/' + int(id), { method: 'DELETE' });
    if (!r || !r.ok) throw new Error('记录不存在或已删除');
    toast('已删除纠偏记录', 'ok');
    loadCorrections();
  } catch (e) {
    toast('删除失败：' + (e.message || e), 'err');
  }
}

async function ecApply(i) {
  const x = EC_SUGGESTIONS[i];
  if (!x) return;
  const val = await promptDialog(
    '应用到「' + (x.subscription_name || x.show_name || '') + '」的季集数覆盖；可先核对修改。',
    x.season_map_text || x.season_map || '',
    { title: '应用季图建议', confirmText: '应用' }
  );
  if (val === null) return;
  try {
    await api('/api/pan/episode_corrections/apply', {
      method: 'POST',
      body: JSON.stringify({ subscription_id: x.subscription_id, season_map: String(val || '').trim() })
    });
    toast('已应用到 ' + (x.subscription_name || '订阅'), 'ok');
    loadCorrections();
  } catch (e) {
    toast('应用失败：' + (e.message || e), 'err');
  }
}
