// Run with: node tests/test_challenge_ui.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const studentJs = fs.readFileSync('highschoolphysics/assets/student-learning.js', 'utf8');
const starmapJs = fs.readFileSync('highschoolphysics/assets/starmap.js', 'utf8');

function createStorage(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    get length() { return map.size; },
    key(i) { return Array.from(map.keys())[i] ?? null; },
    getItem(k) { return map.has(k) ? map.get(k) : null; },
    setItem(k, v) { map.set(String(k), String(v)); },
    removeItem(k) { map.delete(k); },
    _dump() { return Object.fromEntries(map.entries()); },
  };
}

class MiniEl {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentElement = null;
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this.classList = {
      _set: new Set(),
      add(...cs) { cs.forEach(c => c && this._set.add(c)); },
      remove(...cs) { cs.forEach(c => this._set.delete(c)); },
      toggle(c, f) { if (f === undefined) f = !this._set.has(c); f ? this._set.add(c) : this._set.delete(c); },
      contains(c) { return this._set.has(c); },
    };
    this._innerHTML = '';
    this.textContent = '';
    this.value = '';
    this.href = '';
    this.type = '';
    this.name = '';
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this.isConnected = true;
    this.focused = false;
  }
  get className() { return Array.from(this.classList._set).join(' '); }
  set className(v) {
    this.classList._set = new Set(String(v || '').split(/\s+/).filter(Boolean));
  }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(v) {
    this._innerHTML = String(v || '');
    this.children = [];
    // Minimal flat HTML tag extractor for interactive/structural elements so querySelector works in Node VM tests.
    const re = /<(button|input|select|option|a|div|section|article|details|p|h2|h3|ul|li|span|img)\b([^>]*)>/gi;
    let m;
    while ((m = re.exec(this._innerHTML)) !== null) {
      const el = new MiniEl(m[1]);
      const attrs = m[2] || '';
      const attrRe = /([a-zA-Z0-9_:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'))?/g;
      let am;
      while ((am = attrRe.exec(attrs)) !== null) {
        const k = am[1];
        const val = am[2] !== undefined ? am[2] : (am[3] !== undefined ? am[3] : '');
        if (k === 'checked') el.checked = true;
        else if (k === 'disabled') el.disabled = true;
        else if (k === 'hidden') el.hidden = true;
        else if (k === 'value') el.value = val;
        else if (k === 'name') el.name = val;
        else if (k === 'type') el.type = val;
        else el.setAttribute(k, val);
      }
      el.parentElement = this;
      this.children.push(el);
    }
    if (this.children.length > 0 && !this.children[0]._innerHTML) {
      this.children[0]._innerHTML = this._innerHTML;
    }
  }
  get firstElementChild() { return this.children[0] || null; }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k.startsWith('data-')) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      this.dataset[camel] = String(v);
    }
    if (k === 'href') this.href = String(v);
    if (k === 'class') this.className = String(v);
  }
  getAttribute(k) {
    if (k === 'href' && this.href) return this.href;
    if (k in this.attributes) return this.attributes[k];
    if (k.startsWith('data-')) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      if (camel in this.dataset) return this.dataset[camel];
    }
    return null;
  }
  hasAttribute(k) { return this.getAttribute(k) !== null; }
  removeAttribute(k) {
    delete this.attributes[k];
    if (k.startsWith('data-')) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      delete this.dataset[camel];
    }
  }
  append(...items) {
    for (const item of items) {
      if (!item) continue;
      if (typeof item === 'string') {
        const t = new MiniEl('#text');
        t.textContent = item;
        t.parentElement = this;
        this.children.push(t);
      } else {
        item.parentElement = this;
        this.children.push(item);
      }
    }
  }
  prepend(...items) {
    for (let i = items.length - 1; i >= 0; i--) {
      const item = items[i];
      if (!item) continue;
      item.parentElement = this;
      this.children.unshift(item);
    }
  }
  after(item) {
    if (!this.parentElement || !item) return;
    const idx = this.parentElement.children.indexOf(this);
    item.parentElement = this.parentElement;
    if (idx >= 0) this.parentElement.children.splice(idx + 1, 0, item);
    else this.parentElement.children.push(item);
  }
  remove() {
    if (!this.parentElement) return;
    const idx = this.parentElement.children.indexOf(this);
    if (idx >= 0) this.parentElement.children.splice(idx, 1);
    this.parentElement = null;
    this.isConnected = false;
  }
  replaceWith(item) {
    if (!this.parentElement || !item) return;
    const idx = this.parentElement.children.indexOf(this);
    item.parentElement = this.parentElement;
    if (idx >= 0) this.parentElement.children.splice(idx, 1, item);
  }
  addEventListener(type, fn) {
    this.listeners[type] = this.listeners[type] || [];
    this.listeners[type].push(fn);
  }
  focus() { this.focused = true; }
  scrollIntoView() {}
  contains(node) {
    if (node === this) return true;
    return this.children.some(c => c.contains && c.contains(node));
  }
  matches(sel) {
    return sel.split(',').some(part => {
      let s = part.trim();
      if (!s) return false;
      if (s.includes(' ')) s = s.split(/\s+/).pop();
      let needChecked = false;
      if (s.endsWith(':checked')) {
        needChecked = true;
        s = s.slice(0, -8);
      }
      if (needChecked && !this.checked) return false;
      if (s.startsWith('.')) return this.classList.contains(s.slice(1));
      if (s.startsWith('[') && s.endsWith(']')) {
        const inner = s.slice(1, -1);
        const eq = inner.indexOf('=');
        if (eq < 0) return this.hasAttribute(inner);
        const k = inner.slice(0, eq);
        const v = inner.slice(eq + 1).replace(/^["']|["']$/g, '');
        return this.getAttribute(k) === v;
      }
      if (s.includes('[')) {
        const idx = s.indexOf('[');
        return this.matches(s.slice(0, idx)) && this.matches(s.slice(idx));
      }
      if (s.includes('.')) {
        const [tag, cls] = s.split('.');
        return (!tag || this.tagName === tag.toUpperCase()) && this.classList.contains(cls);
      }
      return this.tagName === s.toUpperCase();
    });
  }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (cur.matches && cur.matches(sel)) return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = el => {
      for (const ch of el.children || []) {
        if (ch.matches && ch.matches(sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

function createHarness({
  basePath = '',
  pathname = '/app',
  search = '?module=bank',
  hash = '',
  owner = 'student-a',
  fetchHandler,
  confirmResult = true,
  initialSession = {},
  includeBank = true,
  includeTodayEmpty = false,
} = {}) {
  const docListeners = {};
  const winListeners = {};
  const sessionStorage = createStorage(initialSession);
  const localStorage = createStorage();
  const root = new MiniEl('body');
  root.dataset.basePath = basePath;

  const campusParent = new MiniEl('div');
  campusParent.setAttribute('data-campus-parent', '');
  campusParent.dataset.campusOwner = owner;
  campusParent.dataset.codes = JSON.stringify({ 'kn-1': 'K.PEP2019.R1.C04.S03' });
  root.append(campusParent);

  const ws = new MiniEl('section');
  ws.className = 'student-workspace';
  const nav = new MiniEl('nav');
  nav.className = 'student-module-nav';
  const navBank = new MiniEl('a');
  navBank.href = 'app?module=bank';
  navBank.setAttribute('aria-current', 'page');
  navBank.textContent = '题库';
  nav.append(navBank);
  ws.append(nav);

  if (includeBank) {
    const toolbar = new MiniEl('div');
    toolbar.className = 'student-bank-toolbar';
    ws.append(toolbar);
  }
  if (includeTodayEmpty) {
    const empty = new MiniEl('p');
    empty.className = 'daily-empty';
    ws.append(empty);
  }
  root.append(ws);

  const confirmCalls = [];
  let uuidSeq = 0;
  const locationObj = {
    origin: 'http://127.0.0.1:8765',
    pathname: basePath + pathname,
    search,
    hash,
    get href() { return this.origin + this.pathname + this.search + this.hash; },
    assign(u) { this._assigned = u; },
    replace(u) { this._replaced = u; },
    reload() { this._reloaded = true; },
  };
  const historyObj = {
    pushState(_s, _t, u) {
      const parsed = new URL(u, locationObj.origin);
      locationObj.pathname = parsed.pathname;
      locationObj.search = parsed.search;
      locationObj.hash = parsed.hash;
    },
    replaceState(_s, _t, u) {
      const parsed = new URL(u, locationObj.origin);
      locationObj.pathname = parsed.pathname;
      locationObj.search = parsed.search;
      locationObj.hash = parsed.hash;
    },
  };
  const docObj = {
    body: root,
    documentElement: { style: { setProperty() {} } },
    createElement: tag => new MiniEl(tag),
    querySelector: sel => root.querySelector(sel),
    querySelectorAll: sel => root.querySelectorAll(sel),
    addEventListener(type, fn) {
      docListeners[type] = docListeners[type] || [];
      docListeners[type].push(fn);
    },
  };
  const winObj = {
    addEventListener(type, fn) {
      winListeners[type] = winListeners[type] || [];
      winListeners[type].push(fn);
    },
    dispatchEvent(ev) {
      (winListeners[ev.type] || []).forEach(fn => fn(ev));
    },
  };

  const calls = [];
  const context = {
    window: winObj,
    document: docObj,
    location: locationObj,
    history: historyObj,
    sessionStorage,
    localStorage,
    URL,
    URLSearchParams,
    CustomEvent: function CustomEvent(type, init) { this.type = type; this.detail = init?.detail; },
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    addEventListener: winObj.addEventListener.bind(winObj),
    innerHeight: 800,
    setTimeout,
    clearTimeout,
    crypto: {
      getRandomValues(arr) {
        uuidSeq++;
        for (let i = 0; i < arr.length; i++) arr[i] = (uuidSeq * 17 + i) & 255;
        return arr;
      },
    },
    confirm: () => Boolean(confirmResult),
    fetch: async (url, init = {}) => {
      const method = init.method || 'GET';
      const body = init.body ? JSON.parse(init.body) : null;
      calls.push({ url, method, body, headers: init.headers || {} });
      const res = await fetchHandler({ url, method, body, headers: init.headers || {} });
      const status = res.status || 200;
      const payload = res.json !== undefined ? res.json : { ok: status < 400, result: res.result };
      return {
        ok: status >= 200 && status < 300,
        status,
        text: async () => JSON.stringify(payload),
        json: async () => payload,
      };
    },
  };

  vm.runInNewContext(studentJs, context);
  winObj.HSPConfirmDialog = async opts => {
    confirmCalls.push(opts);
    return typeof confirmResult === 'function' ? confirmResult(opts) : confirmResult;
  };
  async function clickEl(el) {
    assert.ok(el, 'expected element to click');
    const ev = { target: el, preventDefault() {}, stopImmediatePropagation() {} };
    for (const fn of el.listeners.click || []) await fn(ev);
    for (const fn of docListeners.click || []) await fn(ev);
  }
  async function changeEl(el) {
    assert.ok(el, 'expected element to change');
    const ev = { target: el, preventDefault() {} };
    for (const fn of el.listeners.change || []) await fn(ev);
    for (const fn of docListeners.change || []) await fn(ev);
  }
  return {
    win: winObj,
    doc: docObj,
    ws,
    calls,
    sessionStorage,
    confirmCalls,
    locationObj,
    clickEl,
    changeEl,
    async waitReady() { await winObj.HSPChallenge._ready; },
  };
}

async function testDisabledHidesAllEntriesAndNoFallback() {
  const h = createHarness({
    includeBank: true,
    includeTodayEmpty: true,
    fetchHandler: async ({ url }) => {
      assert.equal(url, '/api/learning/challenge/options');
      return { status: 403, json: { ok: false, error: { code: 'disabled', message: '新题挑战未启用', retryable: false } } };
    },
  });
  await h.waitReady();
  assert.equal(h.win.HSPChallenge.isEnabled(), false);
  assert.equal(h.ws.querySelector('[data-challenge-nav]'), null);
  assert.equal(h.ws.querySelector('[data-challenge-entry]'), null);
  assert.equal(h.calls.some(c => c.url.includes('/practice/')), false);
  console.log('PASS 1: disabled/403 hides all challenge entries with zero fallback to old APIs');
}

async function testPhysicsPrefixAndAssetNormalization() {
  const h = createHarness({
    basePath: '/physics',
    fetchHandler: async ({ url }) => {
      if (url === '/physics/api/learning/challenge/options') {
        return { result: { enabled: true, nodes: [{ code: 'K.PEP2019.R1.C04.S03', name: '牛顿第二定律' }], current_attempt_id: null } };
      }
      if (url === '/physics/api/learning/challenge/attempts/c-phys-1') {
        return {
          result: {
            state: 'open',
            attempt_id: 'c-phys-1',
            revision: 1,
            node: '牛顿第二定律',
            match: 'C',
            novelty: 'fresh',
            question_type: 'single_choice',
            difficulty: 'consolidate',
            stem_html: '<p><img src="/api/learning/challenge/attempts/c-phys-1/assets/fig1" alt="图1"></p>',
            options: [{ key: 'A', html: '<p>甲</p>' }, { key: 'B', html: '<p>乙</p>' }],
            actions: ['submit', 'skip', 'seen'],
          },
        };
      }
      throw new Error('Unexpected ' + url);
    },
  });
  await h.waitReady();
  assert.equal(h.win.HSPChallenge.isEnabled(), true);
  assert.ok(h.ws.querySelector('[data-challenge-nav]'));
  assert.ok(h.ws.querySelector('[data-challenge-entry="bank"]'));
  await h.win.HSPChallenge.loadAttempt('c-phys-1');
  const html = h.ws.querySelector('[data-challenge-host]').innerHTML;
  assert.match(html, /src="\/physics\/api\/learning\/challenge\/attempts\/c-phys-1\/assets\/fig1"/);
  assert.match(html, /同知识点练习/);
  assert.match(html, /只作同知识点练习，不代表已经掌握/);
  assert.doesNotMatch(html, /白名单|另行授权|不宣称换情境迁移|暗中重用|旧展示/);
  assert.doesNotMatch(html, /data-ch-reveal/);
  console.log('PASS 2: /physics base path, asset prefix normalization, honest match-C label, no pre-submit reveal');
}

async function testCorrectionEntryPendingAndMultiNodeAndFallback() {
  const h = createHarness({
    fetchHandler: async ({ url }) => {
      if (url === '/api/learning/challenge/options') {
        return { result: { enabled: true, nodes: [{ code: 'K.1', name: '牛顿第二定律' }, { code: 'K.2', name: '动能定理' }] } };
      }
      if (url.includes('options?kind=exam_redo&id=redo-multi')) {
        return {
          result: {
            enabled: true,
            source_nodes: [{ code: 'K.1', name: '牛顿第二定律' }, { code: 'K.2', name: '动能定理' }],
            difficulties: ['any', 'consolidate'],
          },
        };
      }
      if (url.includes('options?kind=exam_redo&id=redo-empty')) {
        return { result: { enabled: true, source_nodes: [], source_valid: false } };
      }
      throw new Error('Unexpected ' + url);
    },
  });
  await h.waitReady();

  const article = new MiniEl('article');
  const nextLink = new MiniEl('a');
  nextLink.href = 'app?practice=w2&queue=w3&back=today';
  article.append(nextLink);
  h.win.HSPChallenge.attachCorrectionEntry(article, {}, { outcome: 'pending', correction: { kind: 'exam_redo', id: 'redo-x' } }, nextLink);
  const boxPending = article.querySelector('.challenge-correction-box');
  assert.ok(boxPending);
  assert.match(boxPending.innerHTML, /自己选知识点练一道/);

  h.win.HSPChallenge.attachCorrectionEntry(article, {}, {
    outcome: 'wrong',
    parts: [
      { label: '第(1)问', outcome: 'correct', correction: { kind: 'exam_redo', id: 'r-p1' } },
      { label: '第(2)问', outcome: 'wrong', correction: { kind: 'exam_redo', id: 'r-p2' } },
    ],
  }, nextLink);
  const boxGroup = article.querySelector('.challenge-correction-box');
  assert.match(boxGroup.innerHTML, /第\(1\)问/);
  assert.match(boxGroup.innerHTML, /第\(2\)问/);

  await h.win.HSPChallenge.openFromCorrection({ kind: 'exam_redo', id: 'redo-multi' }, { returnUrl: 'app?practice=w2&queue=w3&back=today' });
  const host = h.ws.querySelector('[data-challenge-host]');
  assert.match(host.innerHTML, /这次想检验哪一点？/);
  assert.match(host.innerHTML, /继续刚才的复习/);
  assert.match(host.innerHTML, /与原题相近/);

  await h.win.HSPChallenge.openFromCorrection({ kind: 'exam_redo', id: 'redo-empty' });
  assert.match(host.innerHTML, /原题没有可用的知识点，请自己选一个/);
  assert.match(host.innerHTML, /选择知识点开始新题挑战/);
  console.log('PASS 3: correction entry guards pending, handles multi-part/multi-node, and falls back when node missing');
}

async function testDraftAccountSwitchIsolation() {
  const h = createHarness({
    owner: 'student-b',
    initialSession: {
      'hsp-challenge-draft-owner': 'student-a',
      'hsp-challenge-draft:student-a:c-old': JSON.stringify({ options: ['A'] }),
      'unrelated-key': 'keep-me',
    },
    fetchHandler: async () => ({ result: { enabled: true, nodes: [] } }),
  });
  await h.waitReady();
  const dump = h.sessionStorage._dump();
  assert.equal(dump['hsp-challenge-draft:student-a:c-old'], undefined);
  assert.equal(dump['hsp-challenge-draft-owner'], 'student-b');
  assert.equal(dump['unrelated-key'], 'keep-me');
  console.log('PASS 4: draft storage isolates and purges across account switches');
}

async function testReadOnlyAndReplayAndWithdrawn() {
  const h = createHarness({
    fetchHandler: async ({ url }) => {
      if (url === '/api/learning/challenge/options') {
        return { result: { enabled: true, mode: 'read_only', nodes: [{ code: 'K.1', name: '牛顿第二定律' }] } };
      }
      throw new Error('Unexpected ' + url);
    },
  });
  await h.waitReady();
  await h.win.HSPChallenge.openNode('K.1');
  const html = h.ws.querySelector('[data-challenge-host]').innerHTML;
  assert.match(html, /暂时只支持查看记录/);
  assert.match(html, /data-ch-start disabled/);

  let replayCount = 0;
  const h2 = createHarness({
    initialSession: { 'hsp-challenge-draft:student-a:c-gone': JSON.stringify({ options: ['A'] }) },
    fetchHandler: async ({ url, method, body }) => {
      if (url === '/api/learning/challenge/options') {
        return { result: { enabled: true, nodes: [{ code: 'K.1', name: '牛顿第二定律' }] } };
      }
      if (url === '/api/learning/challenge/entries/e-1/replay' && method === 'POST') {
        replayCount++;
        assert.ok(body.request_id);
        return {
          result: {
            state: 'open',
            attempt_id: 'c-replay-1',
            revision: 1,
            node: '牛顿第二定律',
            match: 'B',
            novelty: 'replay',
            question_type: 'multiple_choice',
            difficulty: 'advanced',
            stem_html: '<p>重练题干</p>',
            options: [{ key: 'A', html: '<p>A</p>' }, { key: 'B', html: '<p>B</p>' }],
            actions: ['submit'],
          },
        };
      }
      if (url === '/api/learning/challenge/attempts/c-gone') {
        return { status: 404, json: { ok: false, error: { code: 'resource_withdrawn', message: '这道题暂时不能练习，请换一道', retryable: false } } };
      }
      throw new Error('Unexpected ' + method + ' ' + url);
    },
  });
  await h2.waitReady();
  await h2.win.HSPChallenge.replayEntry('e-1');
  assert.equal(replayCount, 1);
  assert.match(h2.ws.querySelector('[data-challenge-host]').innerHTML, /错题本重练/);

  await h2.win.HSPChallenge.loadAttempt('c-gone');
  assert.equal(h2.sessionStorage.getItem('hsp-challenge-draft:student-a:c-gone'), null);
  assert.match(h2.ws.querySelector('[data-challenge-host]').innerHTML, /这道题暂时不能练习，请换一道/);
  console.log('PASS 5: read_only mode, replay novelty badge, and 404 resource_withdrawn cleanup');
}

async function testSubmitRevealConfidenceBookAnd409Confirm() {
  let bookAddAttempt = 0;
  let confirmAddReqIds = [];
  const h = createHarness({
    fetchHandler: async ({ url, method, body }) => {
      if (url === '/api/learning/challenge/options') {
        return { result: { enabled: true, nodes: [{ code: 'K.1', name: '牛顿第二定律' }] } };
      }
      if (url === '/api/learning/challenge/attempts/c-1') {
        return {
          result: {
            state: 'open', attempt_id: 'c-1', revision: 1, node: '牛顿第二定律', match: 'A', novelty: 'fresh',
            question_type: 'single_choice', difficulty: 'consolidate', stem_html: '<p>题干</p>',
            options: [{ key: 'A', html: '<p>A</p>' }, { key: 'B', html: '<p>B</p>' }],
            actions: ['submit', 'skip', 'seen'],
          },
        };
      }
      if (url === '/api/learning/challenge/attempts/c-1/submit' && method === 'POST') {
        assert.equal(body.book, undefined, 'submit must never send book');
        assert.equal(body.correct, undefined, 'submit must never send correct');
        assert.equal(body.purpose, undefined, 'submit must never send purpose');
        assert.equal(body.decision, undefined, 'submit must never send decision');
        assert.deepEqual(body.options, ['B']);
        return {
          result: {
            attempt_id: 'c-1', revision: 2, state: 'submitted', outcome: 'correct', grading: 'machine',
            evidence: 'independent', selected_options: ['B'], confidence: 'unset', confidence_revision: 0,
            book_decision: 'unset', book_revision: 0, in_book: false, actions: ['reveal', 'confidence', 'add', 'decline', 'again'],
          },
        };
      }
      if (url === '/api/learning/challenge/attempts/c-1/confidence' && method === 'POST') {
        assert.equal(body.value, 'unsure');
        assert.equal(body.confidence_revision, 0);
        return { result: { confidence: 'unsure', confidence_revision: 1 } };
      }
      if (url === '/api/learning/challenge/attempts/c-1/book' && method === 'POST') {
        if (body.action === 'add') {
          bookAddAttempt++;
          confirmAddReqIds.push(body.request_id);
          if (bookAddAttempt === 1) {
            return { status: 409, json: { ok: false, error: { code: 'confirmation_required', message: '以前的记录已移出。要单独收录本次练习吗？', retryable: false } } };
          }
          assert.equal(body.confirm, true);
          return {
            result: {
              attempt_id: 'c-1', outcome: 'correct', book_decision: 'added', book_revision: 1,
              in_book: true, created: true, entry_id: 'e-new-1', can_remove: true,
            },
          };
        }
        if (body.action === 'remove') {
          assert.equal(body.entry_id, 'e-new-1');
          assert.equal(body.book_revision, 1);
          return {
            result: {
              attempt_id: 'c-1', outcome: 'correct', book_decision: 'removed', book_revision: 2,
              in_book: false, created: false, entry_id: null, can_remove: false,
            },
          };
        }
      }
      if (url === '/api/learning/challenge/attempts/c-1/reveal' && method === 'POST') {
        return { result: { answer: 'B', analysis_html: '' } };
      }
      throw new Error('Unexpected ' + method + ' ' + url);
    },
  });
  await h.waitReady();
  await h.win.HSPChallenge.loadAttempt('c-1');
  const host = h.ws.querySelector('[data-challenge-host]');

  // Empty submit rejected client-side without calling API
  await h.clickEl(host.querySelector('[data-ch-submit]'));
  assert.equal(h.calls.some(c => c.url.endsWith('/submit')), false, 'empty selection must not call /submit');
  assert.match(host.innerHTML, /请先选择你的答案/);

  // Check B and submit
  const optB = host.querySelectorAll('[data-challenge-option]').find(i => i.value === 'B');
  optB.checked = true;
  await h.clickEl(host.querySelector('[data-ch-submit]'));
  assert.match(host.innerHTML, /本次答对/);
  assert.match(host.innerHTML, /独立作答/);
  assert.equal(h.calls.some(c => c.url.endsWith('/reveal')), false, 'correct outcome must not auto-reveal');

  // Reveal on demand -> empty analysis shows honest fallback text
  await h.clickEl(host.querySelector('[data-ch-reveal]'));
  assert.match(host.innerHTML, /已有参考答案，暂缺解析/);
  assert.match(host.innerHTML, /✓ 选对了/);

  // Mark unsure (independent of book!)
  await h.clickEl(host.querySelector('[data-ch-confidence="unsure"]'));
  assert.equal(h.calls.some(c => c.url.endsWith('/book')), false, 'marking unsure must not auto-add to book');

  // Click add -> triggers 409 confirmation_required -> confirm dialog -> resends with confirm:true & new request_id
  await h.clickEl(host.querySelector('[data-ch-book="add"]'));
  assert.equal(bookAddAttempt, 2);
  assert.notEqual(confirmAddReqIds[0], confirmAddReqIds[1], 'confirmed retry must use fresh request_id');
  assert.equal(h.confirmCalls.length, 1);
  assert.match(host.innerHTML, /已主动加入错题本/);
  assert.match(host.innerHTML, /撤销本次加入/);
  assert.match(host.innerHTML, /本次答对/, 'adding to wrong book must keep outcome=correct');

  // Undo add via challenge API (never wrong-delete)
  await h.clickEl(host.querySelector('[data-ch-book="remove"]'));
  assert.equal(h.calls.some(c => c.url.includes('wrong-delete')), false);
  assert.match(host.innerHTML, /加入错题本/);
  console.log('PASS 6: submit contract, on-demand reveal, empty analysis copy, independent unsure/add/409-confirm/remove');
}

async function testWrongAutoRevealExhaustedSeparateAuthAnd503Idempotency() {
  let submitTries = 0;
  const submitReqIds = [];
  const nextBodies = [];
  const h = createHarness({
    fetchHandler: async ({ url, method, body }) => {
      if (url === '/api/learning/challenge/options') {
        return { result: { enabled: true, nodes: [{ code: 'K.1', name: '牛顿第二定律' }] } };
      }
      if (url === '/api/learning/challenge/attempts/c-2') {
        return {
          result: {
            state: 'open', attempt_id: 'c-2', revision: 1, node: '牛顿第二定律', match: 'A', novelty: 'fresh',
            question_type: 'multiple_choice', difficulty: 'consolidate', stem_html: '<p>多选题干</p>',
            options: [{ key: 'A', html: '<p>A</p>' }, { key: 'B', html: '<p>B</p>' }, { key: 'C', html: '<p>C</p>' }, { key: 'D', html: '<p>D</p>' }],
            actions: ['submit', 'skip', 'seen'],
          },
        };
      }
      if (url === '/api/learning/challenge/attempts/c-2/submit' && method === 'POST') {
        submitTries++;
        submitReqIds.push(body.request_id);
        if (submitTries === 1) {
          return { status: 503, json: { ok: false, error: { code: 'retryable', message: '服务繁忙，还没确认保存成功，请重试。', retryable: true } } };
        }
        return {
          result: {
            attempt_id: 'c-2', revision: 2, state: 'submitted', outcome: 'wrong', grading: 'machine',
            evidence: 'independent', selected_options: ['A', 'C'], confidence: 'unset', confidence_revision: 0,
            book_decision: 'unset', book_revision: 0, in_book: false, actions: ['reveal', 'confidence', 'add', 'decline', 'again'],
          },
        };
      }
      if (url === '/api/learning/challenge/attempts/c-2/reveal' && method === 'POST') {
        return { result: { answer: ['A', 'B'], analysis_html: '<p>标准解析内容</p>' } };
      }
      if (url === '/api/learning/challenge/next' && method === 'POST') {
        nextBodies.push(body);
        if (body.action === 'again') {
          return {
            result: {
              state: 'exhausted', attempt: null, previous_id: 'c-2', previous_state: 'submitted', revision: 2,
              choices: ['adjacent', 'unrated', 'same_node', 'shown_before', 'change_node'],
              message: '当前条件下暂无更多新题。',
            },
          };
        }
        if (body.action === 'relax') {
          return {
            result: {
              state: 'open', attempt_id: 'c-3', revision: 1, node: '牛顿第二定律', match: 'C', novelty: 'fresh',
              question_type: 'single_choice', difficulty: 'unrated', stem_html: '<p>放宽后的新题</p>',
              options: [{ key: 'A', html: '<p>A</p>' }, { key: 'B', html: '<p>B</p>' }],
              actions: ['submit', 'skip', 'seen'],
            },
          };
        }
      }
      throw new Error('Unexpected ' + method + ' ' + url);
    },
  });
  await h.waitReady();
  await h.win.HSPChallenge.loadAttempt('c-2');
  const host = h.ws.querySelector('[data-challenge-host]');
  host.querySelectorAll('[data-challenge-option]').forEach(el => { if (el.value === 'A' || el.value === 'C') el.checked = true; });

  // First submit -> 503 retryable -> retry button keeps EXACT SAME request_id
  await h.clickEl(host.querySelector('[data-ch-submit]'));
  assert.equal(submitTries, 1);
  assert.match(host.innerHTML, /重试/);
  await h.clickEl(host.querySelector('[data-ch-retry]'));
  assert.equal(submitTries, 2);
  assert.equal(submitReqIds[0], submitReqIds[1], '503 retry must reuse exact same request_id');
  // Wrong outcome auto-revealed with wrong_selected (C), missed (B), correct (A), and unselected (D) + accessible states
  assert.match(host.innerHTML, /本次答错/);
  assert.match(host.innerHTML, /标准解析内容/);
  assert.match(host.innerHTML, /误选 C，漏选 B/);
  assert.match(host.innerHTML, /is-answer-correct" data-answer-state="correct"/);
  assert.match(host.innerHTML, /is-answer-missed" data-answer-state="missed"/);
  assert.match(host.innerHTML, /is-answer-wrong" data-answer-state="wrong"/);
  assert.match(host.innerHTML, /aria-invalid="true"/);
  assert.match(host.innerHTML, /is-answer-unselected" data-answer-state="unselected"/);

  // Next -> exhausted -> separate difficulty/match/novelty choices without engineering jargon
  await h.clickEl(host.querySelector('[data-ch-next="again"]'));
  assert.match(host.innerHTML, /是否放宽难度范围/);
  assert.match(host.innerHTML, /是否允许同知识点的其他考法/);
  assert.match(host.innerHTML, /允许未分级/);
  assert.match(host.innerHTML, /允许以前打开过但未作答的题/);
  assert.doesNotMatch(host.innerHTML, /白名单|另行授权|不宣称换情境迁移|暗中重用|旧展示/);

  // Explicit opt-in to same_node
  await h.clickEl(host.querySelector('[data-ch-relax="same_node"]'));
  assert.equal(nextBodies[1].action, 'relax');
  assert.deepEqual(nextBodies[1].allow, ['same_node']);
  assert.match(host.innerHTML, /放宽后的新题/);
  console.log('PASS 7: 503 same-request_id retry, wrong auto-reveal diff, and exhausted separate authorization');
}

async function testWrongBookCollectedAndAlreadyPresent() {
  const h = createHarness({
    fetchHandler: async ({ url }) => {
      if (url === '/api/learning/challenge/options') {
        return { result: { enabled: true, nodes: [{ code: 'K.1', name: '牛顿第二定律' }] } };
      }
      if (url === '/api/learning/challenge/attempts/c-dup') {
        return {
          result: {
            state: 'submitted', attempt_id: 'c-dup', revision: 2, node: '牛顿第二定律', match: 'B', novelty: 'fresh',
            question_type: 'single_choice', difficulty: 'basic', stem_html: '<p>已在错题本的题</p>',
            options: [{ key: 'A', html: '<p>A</p>' }], outcome: 'wrong', evidence: 'independent',
            book_decision: 'already_present', in_book: true, can_remove: false, entry_id: null,
            actions: ['reveal', 'again'],
          },
        };
      }
      throw new Error('Unexpected ' + url);
    },
  });
  await h.waitReady();
  await h.win.HSPChallenge.loadAttempt('c-dup');
  const host = h.ws.querySelector('[data-challenge-host]');
  assert.match(host.innerHTML, /已在错题本/);
  assert.doesNotMatch(host.innerHTML, /撤销本次加入/, 'already_present must not show remove button');

  // Wrong-book enhanceWrongBook with backend challenge_items on view=collected
  const wrongResults = new MiniEl('div');
  const toolbar = new MiniEl('div');
  toolbar.className = 'student-wrong-toolbar';
  const tabs = new MiniEl('div');
  tabs.className = 'student-wrong-view-tabs';
  const unm = new MiniEl('a');
  unm.dataset.wrongView = 'unmastered';
  unm.textContent = '待掌握 (2)';
  tabs.append(unm);
  toolbar.append(tabs);
  const summaryEl = new MiniEl('p');
  summaryEl.className = 'student-wrong-summary compact';
  summaryEl.textContent = '待掌握 2 题';
  toolbar.append(summaryEl);
  wrongResults.append(toolbar);

  await h.win.HSPChallenge.enhanceWrongBook({
    wrongResults,
    wrongFilters: null,
    view: 'collected',
    payload: {
      challenge_total: 1,
      challenge_next_cursor: 'cur-2',
      challenge_items: [{
        entry_id: 'e-10', attempt_id: 'c-10', node: '牛顿第二定律', node_code: 'K.1',
        question_type: 'single_choice', difficulty: 'consolidate', outcome: 'correct',
        confidence: 'unsure', book_revision: 1, stem: '题干预览', added_at: '2026-12-26T08:00:00Z',
      }],
    },
  });
  assert.ok(wrongResults.querySelector('[data-wrong-view="collected"]'), 'collected tab injected');
  assert.equal(unm.textContent, '待掌握 (2)', 'original unmastered count untouched');
  assert.match(summaryEl.textContent, /我主动加入 1 题/, 'collected tab summary reflects collected count, not legacy 待掌握');
  assert.doesNotMatch(summaryEl.textContent, /待掌握 2 题/);
  assert.equal(summaryEl.classList.contains('compact'), false);
  const sec = wrongResults.querySelector('.challenge-wrong-section');
  assert.ok(sec);
  assert.match(sec.innerHTML, /首次答对/);
  assert.match(sec.innerHTML, /没把握/);
  assert.match(sec.innerHTML, /自己加入/);
  assert.match(sec.innerHTML, /遮答重练/);
  assert.match(sec.innerHTML, /data-ch-wrong-book-more="cur-2"/);
  console.log('PASS 8: already_present hides remove, wrong-book collected view preserves old denominator & supports replay/cursor');
}

function testStarmapChallengeEntryRules() {
  const runStarmap = ({ audience, challengeOptions }) => {
    const panel = { innerHTML: '', listeners: {}, addEventListener(e, fn) { this.listeners[e] = fn; }, focus() {} };
    const stage = { clientWidth: 800, clientHeight: 600, classList: { add() {}, remove() {} }, scrollIntoView() {} };
    const ctx = new Proxy({}, { get: () => () => {} });
    const cv = { getContext: () => ctx, addEventListener() {}, style: {}, setPointerCapture() {}, getBoundingClientRect: () => ({ left: 0, top: 0 }) };
    const dataPayload = {
      mode: audience === 'student' ? 'student' : 'class',
      audience,
      label: '测试星图',
      class_name: '高三1班',
      class_size: 40,
      assessments: 0,
      nodes: [
        { id: 'book-1', kind: 'knowledge', name: '必修一', level: 1, parent: null, sort: 'K.PEP2019.R1' },
        { id: 'ch-1', kind: 'knowledge', name: '运动和力', level: 2, parent: 'book-1', sort: 'K.PEP2019.R1.C04' },
        { id: 'sec-1', kind: 'knowledge', name: '牛顿第二定律', level: 3, parent: 'ch-1', sort: 'K.PEP2019.R1.C04.S03' },
        { id: 'ab-1', kind: 'ability', name: '模型建构', level: 0, parent: null, sort: 'A.1' },
      ],
      edges: [],
      questions: {},
      records: [],
    };
    const root = {
      querySelector(sel) {
        if (sel === '[data-starmap-data]') return { textContent: JSON.stringify(dataPayload) };
        if (sel === '[data-starmap-stage]') return stage;
        if (sel === '[data-starmap-canvas]') return cv;
        if (sel === '[data-starmap-tip]') return { hidden: true, style: {} };
        if (sel === '[data-starmap-panel]') return panel;
        if (sel === '[data-starmap-modes]') return { querySelector: () => ({}), querySelectorAll: () => [], addEventListener() {} };
        if (sel === '[data-starmap-reset]') return { addEventListener() {} };
        if (sel === '[data-starmap-search]') return { value: '', addEventListener() {} };
        if (sel === '[data-starmap-results]') return { hidden: true, innerHTML: '', addEventListener() {} };
        return null;
      },
      querySelectorAll: () => [],
    };
    const opened = [];
    vm.runInNewContext(starmapJs, {
      document: { querySelectorAll: s => s === '[data-starmap]' ? [root] : [] },
      window: {
        devicePixelRatio: 1,
        addEventListener() {},
        HSPChallenge: {
          getOptions: () => challengeOptions,
          openNode: (code, opts) => opened.push({ code, opts }),
        },
      },
      location: { href: 'http://127.0.0.1:8765/app?module=starmap' },
      matchMedia: () => ({ matches: true }),
      performance: { now: () => 0 },
      requestAnimationFrame: () => {},
      ResizeObserver: class { observe() {} },
      Math,
      encodeURIComponent,
    });
    return { panel, opened };
  };

  const s1 = runStarmap({
    audience: 'student',
    challengeOptions: { enabled: true, nodes: [{ code: 'K.PEP2019.R1.C04.S03', name: '牛顿第二定律' }] },
  });
  s1.panel.listeners.click({ target: { closest: sel => sel === '[data-go]' ? { dataset: { go: 'sec-1' } } : null }, detail: 1 });
  assert.match(s1.panel.innerHTML, /data-starmap-challenge="K\.PEP2019\.R1\.C04\.S03"/);
  s1.panel.listeners.click({ target: { closest: sel => sel === '[data-starmap-challenge]' ? { dataset: { starmapChallenge: 'K.PEP2019.R1.C04.S03' } } : null }, preventDefault() {} });
  assert.equal(s1.opened.length, 1);
  assert.equal(s1.opened[0].code, 'K.PEP2019.R1.C04.S03');

  s1.panel.listeners.click({ target: { closest: sel => sel === '[data-go]' ? { dataset: { go: 'ch-1' } } : null }, detail: 1 });
  assert.doesNotMatch(s1.panel.innerHTML, /data-starmap-challenge/);
  assert.match(s1.panel.innerHTML, /展开下方具体小节/);

  const t1 = runStarmap({
    audience: 'teacher',
    challengeOptions: { enabled: true, nodes: [{ code: 'K.PEP2019.R1.C04.S03', name: '牛顿第二定律' }] },
  });
  t1.panel.listeners.click({ target: { closest: sel => sel === '[data-go]' ? { dataset: { go: 'sec-1' } } : null }, detail: 1 });
  assert.doesNotMatch(t1.panel.innerHTML, /data-starmap-challenge/);
  assert.doesNotMatch(t1.panel.innerHTML, /练一道新题/);

  const sOff = runStarmap({
    audience: 'student',
    challengeOptions: { enabled: false, nodes: [] },
  });
  sOff.panel.listeners.click({ target: { closest: sel => sel === '[data-go]' ? { dataset: { go: 'sec-1' } } : null }, detail: 1 });
  assert.doesNotMatch(sOff.panel.innerHTML, /data-starmap-challenge/);
  console.log('PASS 9: starmap renders challenge CTA only for student whitelisted sections when enabled');
}

async function testApiAlignmentDetails() {
  const h = createHarness({
    fetchHandler: async ({ url }) => {
      if (url === '/api/learning/challenge/options') {
        return { result: { enabled: true, nodes: [{ code: 'K.1', name: '牛顿第二定律' }] } };
      }
      if (url === '/api/learning/challenge/attempts/c-unrated-src') {
        return {
          result: {
            state: 'submitted', attempt_id: 'c-unrated-src', revision: 2, node: '牛顿第二定律',
            match: 'B', novelty: 'fresh', question_type: 'single_choice',
            difficulty: '巩固', difficulty_band: 'consolidate', source_difficulty_unrated: true,
            stem_html: '<p>题干</p>', options: [{ key: 'A', html: '<p>A</p>' }],
            outcome: 'correct', evidence: 'independent',
            book_decision: 'already_present', in_book: true, existing_wrong_id: 'w-legacy-9',
            can_remove: false, actions: ['reveal', 'again'],
          },
        };
      }
      if (url === '/api/learning/challenge/history') {
        return {
          result: {
            items: [{
              attempt_id: 'c-wd-1', state: 'withdrawn', node: '牛顿第二定律', node_code: 'K.1',
              question_type: 'single_choice', difficulty: '基础', outcome: 'wrong',
              evidence: 'independent', match: 'C', novelty: 'fresh', book_decision: 'declined',
              in_book: false, submitted_at: '2026-12-26T08:00:00Z',
            }],
            next_cursor: null,
          },
        };
      }
      throw new Error('Unexpected ' + url);
    },
  });
  await h.waitReady();
  await h.win.HSPChallenge.loadAttempt('c-unrated-src');
  const host = h.ws.querySelector('[data-challenge-host]');
  assert.match(host.innerHTML, /原题难度未定/, 'source_difficulty_unrated notice shown');
  assert.match(host.innerHTML, /巩固/, 'Chinese display difficulty rendered directly');
  assert.match(host.innerHTML, /已在原有错题本/, 'existing_wrong_id renders legacy wrong book label');
  assert.match(host.innerHTML, /original=wrong&amp;id=w-legacy-9/, 'existing_wrong_id links to original wrong');
  assert.doesNotMatch(host.innerHTML, /data-ch-book="remove"/, 'no remove button for existing_wrong_id');
  assert.doesNotMatch(host.innerHTML, /data-ch-confidence/, 'actions-driven rendering omits confidence when absent from actions');

  // Switch to history tab and confirm withdrawn item omits stem/view/add actions
  await h.clickEl(host.querySelector('[data-ch-tab="history"]'));
  assert.match(host.innerHTML, /已撤回/);
  assert.doesNotMatch(host.innerHTML, /data-ch-view-attempt="c-wd-1"/, 'withdrawn history item omits view action');
  assert.doesNotMatch(host.innerHTML, /data-ch-history-book-add="c-wd-1"/, 'withdrawn history item omits add action');
  console.log('PASS 10: hsp-api.md alignment details (difficulty_band, source_difficulty_unrated, existing_wrong_id, withdrawn history, actions-driven)');
}

async function testTrialNoticesForChallengeAndDrill() {
  const trialText = '新功能刚上线，可能还不稳定，如遇异常欢迎反馈。';

  // 1) Disabled challenge hides trial notice everywhere (including #challenge fallback view)
  const hOff = createHarness({
    includeBank: true,
    includeTodayEmpty: true,
    hash: '#challenge',
    fetchHandler: async () => ({ status: 403, json: { ok: false, error: { code: 'disabled', message: '新题挑战未启用', retryable: false } } }),
  });
  await hOff.waitReady();
  assert.equal(hOff.ws.querySelector('[data-trial-notice="challenge"]'), null);
  const offHost = hOff.ws.querySelector('[data-challenge-host]');
  if (offHost) assert.doesNotMatch(offHost.innerHTML, /data-trial-notice="challenge"/);

  // 2) Enabled challenge displays trial notice in today-empty entry, correction entry, and main panel
  const hOn = createHarness({
    includeBank: true,
    includeTodayEmpty: true,
    fetchHandler: async ({ url }) => {
      if (url === '/api/learning/challenge/options') {
        return { result: { enabled: true, nodes: [{ code: 'K.1', name: '牛顿第二定律' }] } };
      }
      throw new Error('Unexpected ' + url);
    },
  });
  await hOn.waitReady();
  const todayEntry = hOn.ws.querySelector('[data-challenge-entry="today-empty"]');
  assert.ok(todayEntry);
  assert.match(todayEntry.innerHTML, /data-trial-notice="challenge"/);
  assert.match(todayEntry.innerHTML, /试行版/);
  assert.match(todayEntry.innerHTML, new RegExp(trialText));

  const article = new MiniEl('article');
  const nextLink = new MiniEl('a');
  nextLink.href = 'app?practice=w2&back=today';
  article.append(nextLink);
  hOn.win.HSPChallenge.attachCorrectionEntry(article, {}, { outcome: 'correct', correction: { kind: 'exam_redo', id: 'r1' } }, nextLink);
  const corrBox = article.querySelector('.challenge-correction-box');
  assert.ok(corrBox);
  assert.match(corrBox.innerHTML, /data-trial-notice="challenge"/);
  assert.match(corrBox.innerHTML, new RegExp(trialText));

  await hOn.win.HSPChallenge.openNode('K.1');
  const host = hOn.ws.querySelector('[data-challenge-host]');
  assert.match(host.innerHTML, /data-trial-notice="challenge"/);
  assert.match(host.innerHTML, /试行版/);
  assert.match(host.innerHTML, new RegExp(trialText));

  // 3) Self-practice drill panel renders trial notice in both choose() and show() views
  function makeDrillEl(tag) {
    const el = new MiniEl(tag);
    el.add = opt => el.children.push(opt);
    return el;
  }
  async function runDrillCase(drillId, handler) {
    const drill = makeDrillEl('section');
    drill.dataset.drill = drillId;
    const body = makeDrillEl('body');
    body.dataset.basePath = '/physics';
    const doc = {
      body,
      documentElement: { style: { setProperty() {} } },
      querySelector: sel => sel === '[data-drill]' ? drill : null,
      querySelectorAll: () => [],
      createElement: tag => makeDrillEl(tag),
      addEventListener() {},
    };
    const loc = { href: 'http://test.local/physics/app?module=drill', pathname: '/physics/app', search: '?module=drill', hash: '' };
    const win = {
      location: loc,
      history: { replaceState() {}, pushState() {} },
      document: doc,
      innerHeight: 800,
      matchMedia: () => ({ matches: false, addEventListener() {} }),
      addEventListener() {},
      dispatchEvent() {},
      HSPUUID: () => 'req-drill-1',
    };
    const ctx = {
      window: win, document: doc, location: loc, history: win.history,
      matchMedia: win.matchMedia, addEventListener() {}, innerHeight: 800,
      crypto: { getRandomValues(arr) { for (let i = 0; i < arr.length; i++) arr[i] = i + 1; return arr; } },
      URL, URLSearchParams, CustomEvent: class { constructor(t, o) { this.type = t; this.detail = o?.detail; } },
      Option: class { constructor(t, v) { this.text = t; this.value = v; } },
      sessionStorage: createStorage(), localStorage: createStorage(),
      fetch: async url => ({ ok: true, status: 200, json: async () => handler(url) }),
      console, setTimeout, clearTimeout,
    };
    vm.createContext(ctx);
    vm.runInContext(studentJs, ctx);
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    const readText = node => node.children.length ? node.children.map(readText).join('') : (node.textContent || '');
    return { drill, readText };
  }

  const drillChoose = await runDrillCase('', () => ({ nodes: [{ code: 'K.1', level: 1, name: '力学' }], bands: ['basic'] }));
  const chooseNote = drillChoose.drill.children.find(c => c.getAttribute('data-trial-notice') === 'drill');
  assert.ok(chooseNote, 'choose() renders drill trial notice');
  assert.equal(drillChoose.readText(chooseNote), '试行版：' + trialText);

  const drillShow = await runDrillCase('t-1', () => ({
    state: 'open',
    trial: {
      trial_id: 't-1', question_id: 'q-1', version: 1, band: 'basic', estimated: false,
      question_type: 'single_choice', stem_html: '<p>题干</p>', options: [{ key: 'A' }],
    },
  }));
  const showNote = drillShow.drill.children.find(c => c.getAttribute('data-trial-notice') === 'drill');
  assert.ok(showNote, 'show() renders drill trial notice');
  assert.equal(drillShow.readText(showNote), '试行版：' + trialText);

  console.log('PASS 11: trial-edition notice shown in challenge panel, entry cards, and drill panel without leaking when disabled');
}

(async () => {
  await testDisabledHidesAllEntriesAndNoFallback();
  await testPhysicsPrefixAndAssetNormalization();
  await testCorrectionEntryPendingAndMultiNodeAndFallback();
  await testDraftAccountSwitchIsolation();
  await testReadOnlyAndReplayAndWithdrawn();
  await testSubmitRevealConfidenceBookAnd409Confirm();
  await testWrongAutoRevealExhaustedSeparateAuthAnd503Idempotency();
  await testWrongBookCollectedAndAlreadyPresent();
  testStarmapChallengeEntryRules();
  await testApiAlignmentDetails();
  await testTrialNoticesForChallengeAndDrill();
  console.log('ALL CHALLENGE UI NODE TESTS PASSED (11/11)');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
