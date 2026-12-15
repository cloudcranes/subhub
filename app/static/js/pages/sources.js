/* sources.js — 片源智能优选：渠道健康、失败候选与偏好设置 */
let SP_STATE = null, SP_GEN = 0, SP_BUSY = false;

const SP_KIND = { share: '123 分享', magnet: '磁力' };
const SP_CODEC = { auto: '自动', hevc: 'HEVC / x265', av1: 'AV1', h264: 'H.264 / x264' };

function spPct(v) {
  if (v == null) return '—';
  return Math.round(Number(v) * 100) + '%';
}

function spBool(v) {
  return v === true || v === 1 || v === '1';
}

function spRenderSettings(st) {
  const s = st || {};
  const el = $('#spsettings');
  if (!el) return;
  const opts = ['auto', 'hevc', 'av1', 'h264'].map(k =>
    `<option value="${k}"${(s.prefer_codec || 'hevc') === k ? ' selected' : ''}>${esc(SP_CODEC[k] || k)}</option>`
  ).join('');
  el.innerHTML = `<div class="sp-form">
    <label class="field"><span>偏好编码</span><select id="spcodec">${opts}</select></label>
    <label class="field"><span>最少做种数（0=不限，仅对已知做种来源生效）</span>
      <input id="spseeders" type="number" min="0" max="10000" value="${int(s.min_seeders)}"></label>
    <label class="field"><span>失败冷却（小时）</span>
      <input id="spcooldown" type="number" min="1" max="720" value="${int(s.fail_cooldown_hours) || 24}"></label>
    <label class="setcheck"><input type="checkbox" id="sphdr" ${spBool(s.prefer_hdr) ? 'checked' : ''}>偏好 HDR / 杜比视界</label>
    <label class="setcheck"><input type="checkbox" id="spcnsub" ${spBool(s.prefer_cnsub) ? 'checked' : ''}>偏好中字</label>
    <label class="setcheck"><input type="checkbox" id="spbluray" ${spBool(s.prefer_bluray) ? 'checked' : ''}>偏好 BluRay / REMUX</label>
    <label class="setcheck"><input type="checkbox" id="spatmos" ${spBool(s.prefer_atmos) ? 'checked' : ''}>偏好 Atmos 音轨</label>
    <label class="setcheck"><input type="checkbox" id="spskip" ${spBool(s.skip_failed) ? 'checked' : ''}>直接跳过冷却期内的失败候选</label>
  </div>
  <div class="form-actions"><button class="act" id="spSave" onclick="spSaveSettings()">保存偏好</button></div>`;
}

function spRenderSummary(sum) {
  const s = sum || {};
  const rows = [
    ['渠道数', int(s.channels)],
    ['成功', int(s.ok)],
    ['失败', int(s.fail)],
    ['成功率', spPct(s.success_rate)],
    ['冷却中候选', int(s.blocked)],
    ['失败候选', int(s.recent_failures)],
  ];
  const el = $('#spstats');
  if (el) el.innerHTML = rows.map(([k, v]) =>
    `<div class="rs"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join('');
}

function spRenderChannels(list) {
  const el = $('#spchannels');
  if (!el) return;
  if (!list || !list.length) {
    el.innerHTML = '<div class="empty">暂无渠道健康记录。预演或转存后会按来源累计成功率。</div>';
    return;
  }
  el.innerHTML = '<div class="table-wrap"><table class="sp-table"><thead><tr>'
    + '<th>渠道</th><th>成功</th><th>失败</th><th>成功率</th><th>最近成功</th><th>最近失败</th><th>最近错误</th>'
    + '</tr></thead><tbody>' + list.map(x => {
      const rate = x.success_rate;
      const cls = rate == null ? '' : (rate >= 0.7 ? 'ok' : (rate >= 0.4 ? 'warn' : 'bad'));
      return `<tr>
        <td><b>${esc(x.channel || '未知')}</b></td>
        <td>${int(x.ok)}</td><td>${int(x.fail)}</td>
        <td><span class="sp-rate ${cls}">${esc(spPct(rate))}</span></td>
        <td class="small">${esc(x.last_ok_text || '—')}</td>
        <td class="small">${esc(x.last_fail_text || '—')}</td>
        <td class="small sp-err">${esc(x.last_error || '—')}</td>
      </tr>`;
    }).join('') + '</tbody></table></div>';
}

function spRenderFailures(list) {
  const el = $('#spfailures');
  if (!el) return;
  if (!list || !list.length) {
    el.innerHTML = '<div class="empty">暂无失败候选记录。</div>';
    return;
  }
  el.innerHTML = '<div class="table-wrap"><table class="sp-table"><thead><tr>'
    + '<th>候选</th><th>类型</th><th>渠道</th><th>成功/失败</th><th>最近失败</th><th>原因</th><th>状态</th>'
    + '</tr></thead><tbody>' + list.map(x => `<tr>
      <td class="mono small">${esc(x.key || '')}</td>
      <td>${esc(SP_KIND[x.kind] || x.kind || '')}</td>
      <td>${esc(x.channel || '未知')}</td>
      <td>${int(x.ok)} / ${int(x.fail)}</td>
      <td class="small">${esc(x.last_fail_text || '—')}</td>
      <td class="small sp-err">${esc(x.last_error || '—')}</td>
      <td>${x.blocked ? '<span class="tag warn">冷却中</span>' : '<span class="small">可重试</span>'}</td>
    </tr>`).join('') + '</tbody></table></div>';
}

function spRender() {
  const st = SP_STATE || {};
  spRenderSummary(st.summary || {});
  spRenderSettings(st.settings || {});
  spRenderChannels(st.channels || []);
  spRenderFailures(st.failures || []);
  const upd = $('#spupdated');
  if (upd) upd.textContent = st.updated_text ? ('最近更新：' + st.updated_text) : '';
}

async function loadSourcePick() {
  const gen = ++SP_GEN;
  try {
    const r = await api('/api/source_pick', { timeout: 20000 });
    if (gen !== SP_GEN) return;
    SP_STATE = r || {};
    spRender();
  } catch (e) {
    if (gen !== SP_GEN) return;
    const el = $('#spchannels');
    if (el) el.innerHTML = '<div class="empty">加载失败：' + esc(e.message || e) + '</div>';
  }
}

async function spSaveSettings() {
  if (SP_BUSY) return;
  const val = id => { const el = $('#' + id); return el ? el.value : ''; };
  const chk = id => { const el = $('#' + id); return !!(el && el.checked); };
  const body = {
    prefer_codec: val('spcodec') || 'hevc',
    prefer_hdr: chk('sphdr'),
    prefer_cnsub: chk('spcnsub'),
    prefer_bluray: chk('spbluray'),
    prefer_atmos: chk('spatmos'),
    skip_failed: chk('spskip'),
    min_seeders: int(val('spseeders')),
    fail_cooldown_hours: int(val('spcooldown')) || 24,
  };
  SP_BUSY = true;
  const btn = $('#spSave');
  if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
  try {
    const r = await api('/api/source_pick/settings', { method: 'POST', body: JSON.stringify(body) });
    if (r && r.settings) {
      SP_STATE = Object.assign({}, SP_STATE || {}, { settings: r.settings, summary: r.summary || (SP_STATE || {}).summary });
      spRender();
    }
    toast('偏好已保存', 'ok');
  } catch (e) {
    toast('保存失败：' + (e.message || e), 'err');
  } finally {
    SP_BUSY = false;
    const b = $('#spSave');
    if (b) { b.disabled = false; b.textContent = '保存偏好'; }
  }
}

async function spResetHealth() {
  if (SP_BUSY) return;
  if (!(await confirmDialog('清空全部渠道与候选健康记录？偏好设置会保留。', { confirmText: '清空记录', danger: true }))) return;
  SP_BUSY = true;
  try {
    await api('/api/source_pick/reset', { method: 'POST', body: JSON.stringify({ confirm: true }) });
    toast('健康记录已清空', 'ok');
    await loadSourcePick();
  } catch (e) {
    toast('清空失败：' + (e.message || e), 'err');
  } finally {
    SP_BUSY = false;
  }
}
