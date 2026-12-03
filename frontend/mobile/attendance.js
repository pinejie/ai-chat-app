/* 考勤打卡页逻辑（管理员代打卡）。协议见 backend/app/attendance.py：
   GET  /api/attendance/persons?q=       人员搜索
   GET  /api/attendance/detail?userId&start&end   周期考勤（周/月）
   POST /api/attendance/punch            打卡 {userId,kind,kqdate,signTime,signFrom}
   POST /api/attendance/undo             撤销 {userId,kqdate}
   鉴权与聊天页同一 cookie（zd_auth），401 时跳 /m/ 登录。 */
(function () {
  'use strict';

  const $ = id => document.getElementById(id);
  const esc = s => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

  /* ---------------- 状态 ---------------- */
  let person = null;          // {id,name,dept,company}
  let view = 'week';          // week | month
  let anchor = new Date();    // 当前周期锚点
  let rows = [];

  /* ---------------- 工具 ---------------- */
  function pad(n) { return String(n).padStart(2, '0'); }
  function fmtDate(d) { return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()); }

  function periodRange() {
    const a = new Date(anchor);
    if (view === 'week') {
      const dow = (a.getDay() + 6) % 7;            // 周一=0
      const mon = new Date(a); mon.setDate(a.getDate() - dow);
      const sun = new Date(mon); sun.setDate(mon.getDate() + 6);
      return [mon, sun];
    }
    return [new Date(a.getFullYear(), a.getMonth(), 1),
            new Date(a.getFullYear(), a.getMonth() + 1, 0)];
  }

  function periodLabel() {
    const [s, e] = periodRange();
    if (view === 'week') {
      const tag = fmtDate(anchor) === fmtDate(new Date()) ? ' · 本周' : '';
      return fmtDate(s).slice(5) + ' ~ ' + fmtDate(e).slice(5) + tag;
    }
    return s.getFullYear() + '年' + (s.getMonth() + 1) + '月';
  }

  function shiftPeriod(dir) {
    const a = new Date(anchor);
    if (view === 'week') a.setDate(a.getDate() + dir * 7);
    else a.setMonth(a.getMonth() + dir);
    anchor = a;
    load();
  }

  function toast(msg, isErr) {
    const t = $('toast');
    t.textContent = msg;
    t.classList.toggle('err', !!isErr);
    t.classList.remove('hidden');
    clearTimeout(t._tm);
    t._tm = setTimeout(() => t.classList.add('hidden'), 2600);
  }

  async function api(path, opts) {
    const r = await fetch(path, Object.assign({ credentials: 'same-origin' }, opts));
    if (r.status === 401) { location.href = '/m/'; return null; }
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      // detail 已是后端人话；空/裸状态码时按状态给兜底话术
      const friendly = { 400: '参数不完整，请重选日期和时间',
                         409: '该人员这天已打过卡或数据冲突，刷新页面确认后再试',
                         502: '考勤数据库暂时连不上，请稍后再试',
                         503: '服务繁忙，请稍后再试',
                         504: '服务繁忙，请稍后再试' };
      const msg = (typeof data.detail === 'string' && data.detail && !/^HTTP \d+$/.test(data.detail))
        ? data.detail : friendly[r.status] || '系统开小差了，请稍后再试';
      throw new Error(msg);
    }
    return data;
  }

  /* ---------------- 状态占位 ---------------- */
  function ph(msg, retry) {
    const el = $('phState');
    $('dayList').classList.add('hidden');
    el.style.display = '';
    el.textContent = msg;
    if (retry) {
      const b = document.createElement('button');
      b.className = 'person-switch';
      b.style.marginTop = '10px';
      b.textContent = '重试';
      b.addEventListener('click', load);
      el.appendChild(document.createElement('br'));
      el.appendChild(b);
    }
  }
  function phClear() {
    $('phState').style.display = 'none';
    $('dayList').classList.remove('hidden');
  }

  /* ---------------- 考勤加载 ---------------- */
  async function load() {
    if (!person) return;
    $('periodLabel').textContent = periodLabel();
    const [s, e] = periodRange();
    ph('加载中…');
    try {
      const data = await api(`/api/attendance/detail?userId=${person.id}&start=${fmtDate(s)}&end=${fmtDate(e)}`);
      rows = data.items || [];
      render(data.summary || {});
      phClear();
    } catch (err) {
      ph('考勤数据加载失败：' + err.message, true);
    }
  }

  function stateOf(r) {
    if (!r) return { txt: '—', cls: 'st-rest' };
    if ((r.absenteeismmins || 0) > 0) return { txt: '旷工', cls: 'st-miss' };
    if ((r.belatemins || 0) > 0) return { txt: '迟到 ' + r.belatemins + '分', cls: 'st-late' };
    if ((r.leaveearlymins || 0) > 0) return { txt: '早退 ' + r.leaveearlymins + '分', cls: 'st-late' };
    if ((r.forgotcheckMins || 0) > 0) return { txt: '漏签', cls: 'st-miss' };
    if ((r.attendancemins || 0) > 0) return { txt: '正常', cls: 'st-normal' };
    if ((r.leaveMins || 0) > 0) return { txt: '请假', cls: 'st-rest' };
    if ((r.evectionMins || 0) > 0 || (r.outMins || 0) > 0) return { txt: '出差/外出', cls: 'st-rest' };
    if (!(r.workdays > 0)) return { txt: '休息', cls: 'st-rest' };
    return { txt: '未打卡', cls: 'st-miss' };
  }

  function render(summary) {
    $('cNormal').textContent = summary.normal || 0;
    $('cLate').textContent = summary.late || 0;
    $('cMiss').textContent = summary.miss || 0;
    $('cAbs').textContent = summary.absent || 0;

    const list = $('dayList');
    list.innerHTML = rows.map(r => {
      const dt = new Date(r.kqdate + 'T00:00:00');
      const wd = '周' + '日一二三四五六'.charAt(dt.getDay());
      const st = stateOf(r);
      const hasCard = r.signintime || r.signouttime;
      // 只在「有异常或没打全卡」时才给补卡入口；正常出勤不需要
      const fixable = r.workdays > 0 && st.txt !== '正常' && st.txt !== '休息';
      return `<div class="day-row">
        <div class="day-date"><div class="d">${esc(fmtDate(dt).slice(5))}</div><div class="w">${wd}</div></div>
        <div class="day-mid"><div class="day-time">
          <span class="t">↑ ${esc((r.signintime || '—').trim())}</span>
          <span class="t">↓ ${esc((r.signouttime || '—').trim())}</span>
        </div></div>
        <span class="day-state ${st.cls}">${esc(st.txt)}</span>
        ${fixable ? `<button class="person-switch" data-fix="${esc(r.kqdate)}" data-has="${hasCard ? 1 : 0}">补卡</button>` : ''}
      </div>`;
    }).join('');
  }

  /* ---------------- 人员 ---------------- */
  function setPerson(p, silent) {
    person = p;
    $('pAvatar').textContent = p.name.charAt(0);
    $('pName').textContent = p.name;
    $('pDept').textContent = [p.company, p.dept].filter(Boolean).join(' · ') || ('工号 ' + (p.workcode || '—'));
    $('fPerson').value = p.name + (p.dept ? '（' + p.dept + '）' : '');
    if (!silent) load();
  }

  async function searchPersons(q) {
    const list = $('personList');
    list.innerHTML = '<div class="ph" style="border:none">搜索中…</div>';
    try {
      const data = await api('/api/attendance/persons?q=' + encodeURIComponent(q || ''));
      const items = data.items || [];
      if (!items.length) { list.innerHTML = '<div class="ph" style="border:none">无匹配人员</div>'; return; }
      list.innerHTML = items.map(p => `
        <div class="person-row" data-id="${p.id}">
          <div class="person-avatar">${esc(p.name.charAt(0))}</div>
          <div class="person-info">
            <div class="person-name">${esc(p.name)}</div>
            <div class="person-dept">${esc([p.company, p.dept].filter(Boolean).join(' · '))} · ${esc(p.workcode || '')}</div>
          </div>
          ${person && p.id === person.id ? '<span class="tag">当前</span>' : ''}
        </div>`).join('');
      list.querySelectorAll('.person-row').forEach(row => {
        row.addEventListener('click', () => {
          const p = items.find(x => String(x.id) === row.dataset.id);
          if (p) { closeSheets(); setPerson(p); }
        });
      });
    } catch (err) {
      list.innerHTML = '<div class="ph" style="border:none;color:var(--danger2)">搜索失败：' + esc(err.message) + '</div>';
    }
  }

  /* ---------------- 弹层 ---------------- */
  function openSheet(mask, sheet) {
    $(mask).classList.remove('hidden');
    $(sheet).classList.remove('hidden');
  }
  function closeSheets() {
    ['maskPerson', 'sheetPerson', 'maskPunch', 'sheetPunch'].forEach(id => $(id).classList.add('hidden'));
  }
  document.querySelectorAll('.sheet-mask, [data-close]').forEach(el =>
    el.addEventListener('click', closeSheets));

  /* ---------------- 打卡 ---------------- */
  let punchKind = 'in';

  function openPunch(kind) {
    punchKind = kind;
    $('punchTitle').textContent = kind === 'in' ? '打上班卡' : '打下班卡';
    $('fDate').value = fmtDate(anchor);
    // 默认时间：以班次时间为基准随机偏移（上班=班次前5分钟内不含班次点，
    // 下班=班次后30分钟内含班次点），秒数一并随机，像真人打的。
    // 随机只对当天生效；补历史日期时班次可能不同，仍用当天班次时间做基准。
    const d = rows.find(r => r.kqdate === fmtDate(anchor))
           || rows.find(r => r.workbegintime || r.workendtime) || {};
    const base = ((kind === 'in' ? d.workbegintime : d.workendtime) || '').trim().slice(0, 5);
    const fallback = kind === 'in' ? '08:00' : '17:00';
    const bm = base ? base.split(':').map(Number) : null;
    $('fTime').value = randTime(bm, kind) || fallback;
    openSheet('maskPunch', 'sheetPunch');
  }

  // 班次时间(HH:MM) + 随机偏移 → HH:MM:SS；无班次返回 null（用兜底值）
  function randTime(bm, kind) {
    if (!bm) return null;
    let total = bm[0] * 3600 + bm[1] * 60;
    total += kind === 'in'
      ? -(1 + Math.floor(Math.random() * 299))            // -1s ~ -4m59s
      : Math.floor(Math.random() * 1801);                 // 0s ~ +30m
    total = Math.max(0, Math.min(total, 86399));
    const p = n => String(n).padStart(2, '0');
    return p(Math.floor(total / 3600)) + ':' + p(Math.floor(total % 3600 / 60)) + ':' + p(total % 60);
  }

  async function confirmPunch() {
    if (!person) { toast('请先选择人员', true); return; }
    const kqdate = $('fDate').value;
    const signTime = $('fTime').value;
    const signFrom = $('fFrom').value;
    if (!kqdate || !signTime) { toast('请选择日期和时间', true); return; }
    const btn = $('btnPunchConfirm');
    btn.disabled = true; btn.textContent = '打卡中…';
    try {
      const res = await api('/api/attendance/punch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ userId: person.id, kind: punchKind, kqdate, signTime, signFrom })
      });
      closeSheets();
      toast('打卡成功：' + kqdate + ' ' + signTime);
      load();
    } catch (err) {
      toast('打卡失败：' + err.message, true);
    } finally {
      btn.disabled = false; btn.textContent = '确认打卡';
    }
  }

  /* ---------------- 明暗切换（默认浅色柔和） ---------------- */
  $('btnTheme').addEventListener('click', () => {
    const cur = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = cur;
    try { localStorage.setItem('att-theme', cur); } catch (e) {}
    $('btnTheme').textContent = cur === 'dark' ? '浅' : '深';
  });
  $('btnTheme').textContent =
    document.documentElement.dataset.theme === 'dark' ? '浅' : '深';

  /* ---------------- 绑定 ---------------- */
  $('segView').addEventListener('click', e => {
    if (e.target.tagName !== 'BUTTON') return;
    $('segView').querySelectorAll('button').forEach(b => b.classList.remove('on'));
    e.target.classList.add('on');
    view = e.target.dataset.v;
    load();
  });
  $('navPrev').addEventListener('click', () => shiftPeriod(-1));
  $('navNext').addEventListener('click', () => shiftPeriod(1));
  $('btnToday').addEventListener('click', () => { anchor = new Date(); load(); });
  $('btnPerson').addEventListener('click', () => {
    $('personSearch').value = '';
    openSheet('maskPerson', 'sheetPerson');
    searchPersons('');
  });
  let searchTimer = null;
  $('personSearch').addEventListener('input', e => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => searchPersons(e.target.value.trim()), 350);
  });
  $('btnPunchIn').addEventListener('click', () => openPunch('in'));
  $('btnPunchOut').addEventListener('click', () => openPunch('out'));
  $('btnPunchConfirm').addEventListener('click', confirmPunch);
  $('dayList').addEventListener('click', e => {
    const b = e.target.closest('[data-fix]');
    if (!b) return;
    openPunch(b.dataset.has === '1' ? 'out' : 'in');
    $('fDate').value = b.dataset.fix;
  });

  /* ---------------- 启动 ---------------- */
  // 默认带出王国栋（管理员常用），搜不到就停在「请选择人员」状态
  (async () => {
    try {
      const data = await api('/api/attendance/persons?q=' + encodeURIComponent('wangguodong'));
      const p = (data.items || []).find(x => x.name === '王国栋')
             || (data.items || [])[0];
      if (p) setPerson(p);
      else ph('请先点「切换」选择人员');
    } catch (err) {
      ph('人员加载失败：' + err.message, true);
    }
  })();
})();
