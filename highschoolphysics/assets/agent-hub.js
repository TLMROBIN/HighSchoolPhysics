(() => {
  const root = document.querySelector('[data-agent-hub]');
  if (!root) return;

  const basePath = (document.body.getAttribute('data-base-path') || '').replace(/\/$/, '');
  const apiUrl = path => basePath + path;
  const liveBaseUrl = root.getAttribute('data-live-base-url') || (window.location.origin + basePath);

  const form = root.querySelector('[data-agent-token-form]');
  const statusEl = root.querySelector('[data-agent-status]');
  const tokenResultEl = root.querySelector('[data-agent-token-result]');
  const tokenListEl = root.querySelector('[data-agent-tokens]');
  const jobListEl = root.querySelector('[data-agent-jobs]');

  const FULL_PRESET = ['paper:ingest', 'bank:tag', 'assessment:manage', 'card:grade', 'decision:resolve'];
  const TAG_PRESET = ['bank:tag'];

  const SCOPE_LABELS = {
    'paper:ingest': '录题解析',
    'bank:tag': '题库打标',
    'assessment:manage': '组卷建考',
    'card:grade': '批改导卡',
    'decision:resolve': '待决裁定',
    'assessment:publish': '发布考试',
    'assessment:expand': '扩充班级',
    'assessment:append': '追加作答',
    'video:manage': '暂存视频',
    'video:publish': '开放视频',
  };

  const JOB_STATUS_LABELS = {
    created: '已创建',
    ingesting: '上传解析中',
    reviewing_paper: '待核原卷',
    tagging: '打标中',
    assessment_ready: '考试已建',
    grading: '批改中',
    awaiting_decisions: '待教师裁定',
    ready_to_publish: '待发布',
    published: '已发布',
    failed: '失败',
  };

  const setStatus = (msg, isError = false) => {
    if (!statusEl) return;
    statusEl.textContent = msg || '';
    statusEl.setAttribute('data-error', isError ? 'true' : 'false');
  };

  const el = (tag, props = {}, children = []) => {
    const node = document.createElement(tag);
    Object.entries(props).forEach(([k, v]) => {
      if (v === undefined || v === null) return;
      if (k === 'className') node.className = v;
      else if (k === 'text') node.textContent = v;
      else node.setAttribute(k, String(v));
    });
    children.forEach(child => {
      if (child !== null && child !== undefined) {
        node.append(typeof child === 'string' ? document.createTextNode(child) : child);
      }
    });
    return node;
  };

  const requestJson = async (path, payload) => {
    const opts = payload !== undefined
      ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }
      : { method: 'GET' };
    const resp = await fetch(apiUrl(path), opts);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || data.message || ('请求失败 (' + resp.status + ')'));
    }
    return data.result !== undefined ? data.result : data;
  };

  const copyText = async (text, label) => {
    try {
      await navigator.clipboard.writeText(text);
      setStatus('已复制' + label);
    } catch {
      setStatus('自动复制受限，请手动选中文本框复制' + label, true);
    }
  };

  const applyPreset = scopes => {
    if (!form) return;
    const wanted = new Set(scopes);
    form.querySelectorAll('input[name="scopes"]').forEach(box => {
      box.checked = wanted.has(box.value);
    });
  };

  root.querySelectorAll('[data-agent-preset]').forEach(btn => {
    btn.addEventListener('click', () => {
      const preset = btn.getAttribute('data-agent-preset');
      if (preset === 'full') {
        applyPreset(FULL_PRESET);
        setStatus('已切换为全流程推荐权限（默认不含发布考试）。');
      } else {
        applyPreset(TAG_PRESET);
        setStatus('已切换为仅题库打标权限。');
      }
    });
  });

  const renderTokens = tokens => {
    if (!tokenListEl) return;
    if (!tokens || !tokens.length) {
      tokenListEl.replaceChildren(el('p', { className: 'agent-hub-hint', text: '暂未创建 Agent 凭证。' }));
      return;
    }
    const tbody = el('tbody');
    tokens.forEach(t => {
      const scopeCell = el('td');
      (t.scopes || ['bank:tag']).forEach(s => {
        scopeCell.append(el('span', { className: 'agent-scope-pill', text: SCOPE_LABELS[s] || s }));
      });
      const actionCell = el('td');
      if (!t.revoked_at) {
        const revokeBtn = el('button', {
          type: 'button',
          className: 'agent-btn-danger',
          'aria-label': '撤销凭证 ' + t.name,
          text: '撤销',
        });
        revokeBtn.addEventListener('click', async () => {
          try {
            revokeBtn.disabled = true;
            await requestJson('/api/question-bank/tokens/revoke', { id: t.id });
            setStatus('已撤销凭证「' + t.name + '」。');
            await loadTokens();
          } catch (err) {
            revokeBtn.disabled = false;
            setStatus(err.message, true);
          }
        });
        actionCell.append(revokeBtn);
      } else {
        actionCell.append(el('span', { text: '已撤销' }));
      }
      tbody.append(el('tr', {}, [
        el('td', { text: t.name }),
        scopeCell,
        el('td', { text: (t.expires_at || '').slice(0, 19).replace('T', ' ') }),
        el('td', { text: t.last_used_at ? t.last_used_at.slice(0, 19).replace('T', ' ') : '未使用' }),
        el('td', { text: t.revoked_at ? '已撤销' : '有效' }),
        actionCell,
      ]));
    });
    const table = el('table', { className: 'agent-table' }, [
      el('caption', { text: '当前账号名下的 Agent 凭证' }),
      el('thead', {}, [
        el('tr', {}, [
          el('th', { scope: 'col', text: '名称' }),
          el('th', { scope: 'col', text: '权限范围' }),
          el('th', { scope: 'col', text: '过期时间 (UTC)' }),
          el('th', { scope: 'col', text: '最近使用' }),
          el('th', { scope: 'col', text: '状态' }),
          el('th', { scope: 'col', text: '操作' }),
        ]),
      ]),
      tbody,
    ]);
    tokenListEl.replaceChildren(el('div', { className: 'agent-table-wrap' }, [table]));
  };

  const renderJobs = jobs => {
    if (!jobListEl) return;
    if (!jobs || !jobs.length) {
      jobListEl.replaceChildren(el('p', { className: 'agent-hub-hint', text: '暂无 Agent 工作流记录。把指南和凭证发给 WorkBuddy 后，任务进度会显示在这里。' }));
      return;
    }
    const tbody = el('tbody');
    jobs.forEach(job => {
      const linkCell = el('td');
      if (job.assessment_id) {
        linkCell.append(el('a', {
          href: apiUrl('/exams?assessment_id=' + encodeURIComponent(job.assessment_id)),
          text: '查看考试与待决项',
        }));
      } else {
        linkCell.append(el('span', { text: '尚未建考' }));
      }
      const pendingInfo = job.summary
        ? ('已录 ' + (job.summary.graded_students || 0) + ' 人 · 待决 ' + (job.summary.pending_responses || 0) + ' 项 · 无名卡 ' + (job.summary.open_unmatched_cards || 0) + ' 张')
        : '—';
      tbody.append(el('tr', {}, [
        el('td', { text: job.title }),
        el('td', { text: job.mode === 'formal' ? '正式题库' : '日常训练' }),
        el('td', { text: JOB_STATUS_LABELS[job.status] || job.status }),
        el('td', { text: pendingInfo }),
        el('td', { text: (job.updated_at || '').slice(0, 19).replace('T', ' ') }),
        linkCell,
      ]));
    });
    const table = el('table', { className: 'agent-table' }, [
      el('caption', { text: '最近 20 个 Agent 工作流任务' }),
      el('thead', {}, [
        el('tr', {}, [
          el('th', { scope: 'col', text: '任务标题' }),
          el('th', { scope: 'col', text: '模式' }),
          el('th', { scope: 'col', text: '状态' }),
          el('th', { scope: 'col', text: '作答概况' }),
          el('th', { scope: 'col', text: '更新时间' }),
          el('th', { scope: 'col', text: '入口' }),
        ]),
      ]),
      tbody,
    ]);
    jobListEl.replaceChildren(el('div', { className: 'agent-table-wrap' }, [table]));
  };

  const loadTokens = async () => {
    const res = await requestJson('/api/question-bank/tokens');
    renderTokens(res.tokens || []);
  };

  const loadJobs = async () => {
    const res = await requestJson('/api/agent/jobs');
    renderJobs(res.jobs || []);
  };

  const buildStarterPrompt = token => [
    '请严格按照附带的 HighSchoolPhysics-Agent-Guide.md 处理我提供的试卷和答题卡文件夹。',
    '系统地址：' + liveBaseUrl,
    'Agent 凭证：' + token,
    '请先调用 GET /api/agent/me、/api/agent/health、/api/agent/classes 自检，然后按阶段完成题目录入、打标、建立未发布考试、答题卡批改与作答导入。',
    '遇到无法决断的评分口径、无名卡或缺卡名单，请通过 Decision Inbox 一次性汇总给我确认后再落分；未经我明确同意不要发布考试。',
  ].join('\n');

  if (form) {
    form.addEventListener('submit', async e => {
      e.preventDefault();
      const submitBtn = form.querySelector('button[type="submit"]');
      const nameInput = form.querySelector('input[name="name"]');
      const daysInput = form.querySelector('input[name="days"]');
      const scopes = Array.from(form.querySelectorAll('input[name="scopes"]:checked')).map(b => b.value);
      if (!scopes.length) {
        setStatus('请至少勾选一项权限范围。', true);
        const firstBox = form.querySelector('input[name="scopes"]');
        if (firstBox) firstBox.focus();
        return;
      }
      if (submitBtn) submitBtn.disabled = true;
      try {
        const result = await requestJson('/api/question-bank/tokens', {
          name: (nameInput ? nameInput.value : '').trim(),
          days: Number(daysInput ? daysInput.value : 30),
          scopes,
        });
        const input = el('input', {
          type: 'text',
          readonly: '',
          value: result.token,
          'aria-label': '新创建的 Agent 凭证',
        });
        const copyTokenBtn = el('button', { type: 'button', className: 'agent-btn-primary', text: '复制凭证' });
        copyTokenBtn.addEventListener('click', () => copyText(result.token, '凭证'));
        const copyPromptBtn = el('button', { type: 'button', className: 'agent-btn-secondary', text: '复制给 WorkBuddy 的开场提示词' });
        copyPromptBtn.addEventListener('click', () => copyText(buildStarterPrompt(result.token), '开场提示词'));
        const hideBtn = el('button', { type: 'button', className: 'agent-btn-secondary', text: '隐藏凭证' });
        hideBtn.addEventListener('click', () => tokenResultEl.replaceChildren());

        tokenResultEl.replaceChildren(
          el('div', { className: 'agent-token-result' }, [
            el('strong', { text: '凭证已创建（仅显示一次，请立即保存）：' }),
            input,
            el('div', { className: 'agent-token-actions' }, [copyTokenBtn, copyPromptBtn, hideBtn]),
          ])
        );
        input.focus();
        input.select();
        setStatus('凭证已创建，有效期至 ' + (result.expires_at || '') + '。');
        await loadTokens();
      } catch (err) {
        setStatus(err.message, true);
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  (async () => {
    try {
      await Promise.all([loadTokens(), loadJobs()]);
    } catch (err) {
      setStatus(err.message, true);
    }
  })();
})();
