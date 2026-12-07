// Run with: node tests/test_tag_jump_assets.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeElement(tag) {
  return {
    tagName: tag.toUpperCase(),
    children: [],
    dataset: {},
    attributes: {},
    listeners: {},
    className: '',
    textContent: '',
    innerHTML: '',
    value: '',
    hidden: false,
    disabled: false,
    open: false,
    title: '',
    append(...items) {
      for (const item of items) {
        if (typeof item === 'string') {
          this.children.push({ tagName: '#TEXT', textContent: item });
        } else if (item) {
          item.parentElement = this;
          this.children.push(item);
        }
      }
    },
    replaceChildren(...items) {
      this.children = [];
      this.append(...items);
    },
    addEventListener(event, fn) {
      this.listeners[event] = this.listeners[event] || [];
      this.listeners[event].push(fn);
    },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k]; },
    querySelectorAll(selector) {
      const out = [];
      const walk = (el) => {
        for (const ch of el.children || []) {
          if (selector === '[data-tag-id]' && ch.dataset && 'tagId' in ch.dataset) out.push(ch);
          if (selector === '[aria-pressed]' && ch.attributes && 'aria-pressed' in ch.attributes) out.push(ch);
          if (selector === '[data-group-ids]' && ch.dataset && 'groupIds' in ch.dataset) out.push(ch);
          if (selector === '.bank-tag-chip' && typeof ch.className === 'string' && ch.className.split(/\s+/).includes('bank-tag-chip')) out.push(ch);
          walk(ch);
        }
      };
      walk(this);
      return out;
    },
    querySelector(selector) {
      if (selector === '.bank-main') return { scrollIntoView() {} };
      return this.querySelectorAll(selector)[0] || null;
    },
    scrollIntoView() {},
  };
}

async function testQuestionBankUrlAndChipJump() {
  const source = fs.readFileSync('highschoolphysics/assets/question-bank.js', 'utf8');
  const namedNodes = new Map();
  const root = makeElement('section');
  root.dataset.actorId = 'teacher-1';
  root.querySelector = (selector) => {
    if (selector === '.bank-main') return { scrollIntoView() {} };
    if (!namedNodes.has(selector)) {
      const el = makeElement(selector.includes('select') ? 'select' : 'div');
      namedNodes.set(selector, el);
    }
    return namedNodes.get(selector);
  };
  const node = (name) => namedNodes.get(`[data-bank-${name}]`);
  const libraryCalls = [];
  const replacedUrls = [];

  const context = {
    document: {
      body: { dataset: { basePath: '' } },
      querySelector: () => root,
      createElement: (tag) => makeElement(tag),
    },
    location: {
      pathname: '/question-bank',
      search: '?tag_family=knowledge&tag_id=kn-1',
    },
    window: {},
    history: {
      replaceState(_state, _title, url) { replacedUrls.push(url); },
    },
    URLSearchParams,
    Option: function Option(text, value, _defaultSelected, selected) {
      return { text, value, selected: Boolean(selected) };
    },
    Uint8Array,
    Date,
    Math,
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    setTimeout,
    fetch: async (url) => {
      if (url.endsWith('/taxonomy')) {
        return {
          ok: true,
          json: async () => ({
            result: {
              knowledge: [
                { id: 'kn-root', name: '必修一', parent_id: null, path_text: '必修一' },
                { id: 'kn-1', name: '牛顿第一定律', parent_id: 'kn-root', path_text: '必修一 / 牛顿第一定律' },
              ],
              ability: [
                { id: 'ab-1', name: '模型建构', parent_id: null, path_text: '模型建构' },
              ],
              literacy: [],
            },
          }),
        };
      }
      if (url.includes('/library?')) {
        libraryCalls.push(url);
        return {
          ok: true,
          json: async () => ({
            result: {
              batches: [],
              papers: [],
              total: 1,
              scope_question_ids: ['q-1'],
              groups: [{
                id: 'g-1',
                question_ids: ['q-1'],
                number: '1',
                type_label: '单选题',
                tagged_count: 1,
                html: '<p>题干</p>',
                solution_html: '<p>解析</p>',
                tags: [
                  { tag_type: 'knowledge', tag_id: 'kn-1', name: '牛顿第一定律' },
                  { tag_type: 'ability', tag_id: 'ab-1', name: '模型建构' },
                ],
              }],
            },
          }),
        };
      }
      if (url.endsWith('/tokens')) {
        return { ok: true, json: async () => ({ result: { tokens: [] } }) };
      }
      throw new Error('Unexpected fetch: ' + url);
    },
  };

  vm.runInNewContext(source, context);
  await new Promise((r) => setTimeout(r, 30));

  assert.equal(libraryCalls.length, 1);
  const initialQs = new URLSearchParams(libraryCalls[0].split('?')[1]);
  assert.equal(initialQs.get('tag_family'), 'knowledge');
  assert.equal(initialQs.get('tag_id'), 'kn-1');
  assert.equal(initialQs.get('offset'), '0');
  assert.equal(initialQs.get('page_size'), '20');
  assert.equal(node('tag-current').textContent, '必修一 / 牛顿第一定律');

  const chips = node('results').querySelectorAll('.bank-tag-chip');
  assert.equal(chips.length, 2);
  const abilityChip = chips.find((c) => c.dataset.tagFamily === 'ability' && c.dataset.tagId === 'ab-1');
  assert.ok(abilityChip, 'ability chip should be rendered as a clickable button');
  await abilityChip.listeners.click[0]();

  assert.equal(libraryCalls.length, 2);
  const nextQs = new URLSearchParams(libraryCalls[1].split('?')[1]);
  assert.equal(nextQs.get('tag_family'), 'ability');
  assert.equal(nextQs.get('tag_id'), 'ab-1');
  assert.equal(nextQs.get('offset'), '0');
  assert.equal(nextQs.get('page_size'), '20');
  assert.ok(replacedUrls.some((u) => u.includes('tag_family=ability') && u.includes('tag_id=ab-1')));
  console.log('PASS question-bank.js URL tag load and clickable chip jump');
}

function testStarmapBankLinks() {
  const source = fs.readFileSync('highschoolphysics/assets/starmap.js', 'utf8');
  const runForAudience = (audience) => {
    const panel = { innerHTML: '', listeners: {}, addEventListener(e, fn) { this.listeners[e] = fn; }, focus() {} };
    const stage = { clientWidth: 800, clientHeight: 600, classList: { add() {}, remove() {} }, scrollIntoView() {} };
    const cv = {
      getContext: () => ({
        setTransform() {}, clearRect() {}, fillRect() {}, beginPath() {}, moveTo() {}, lineTo() {},
        quadraticCurveTo() {}, closePath() {}, stroke() {}, fill() {}, arc() {}, strokeText() {},
        fillText() {}, measureText: () => ({ width: 20 }),
        createRadialGradient: () => ({ addColorStop() {} }),
      }),
      addEventListener() {},
      getBoundingClientRect: () => ({ left: 0, top: 0 }),
    };
    const dataPayload = {
      mode: audience === 'student' ? 'student' : 'class',
      audience,
      label: '测试星图',
      class_name: '高三1班',
      class_size: 40,
      assessments: 1,
      nodes: [
        { id: 'kn-book', kind: 'knowledge', name: '必修一', level: 1, parent: null },
        { id: 'kn-ch', kind: 'knowledge', name: '运动和力', level: 2, parent: 'kn-book' },
        { id: 'kn-1', kind: 'knowledge', name: '牛顿定律', level: 3, parent: 'kn-ch' },
        { id: 'ab-1', kind: 'ability', name: '模型建构', level: 0, parent: null },
      ],
      edges: [],
      questions: {
        q1: { title: '周测1', no: '1', k: ['kn-1'], a: ['ab-1'], cr: 0.9, url: 'exams?id=e1' },
        q2: { title: '周测1', no: '2', k: ['kn-1'], a: ['ab-1'], cr: 0.9, url: 'exams?id=e1' },
        q3: { title: '周测1', no: '3', k: ['kn-1'], a: ['ab-1'], cr: 0.9, url: 'exams?id=e1' },
      },
      records: audience === 'student' ? [['q1', 'w'], ['q2', 'w'], ['q3', 'w']] : [['q1', 10, 40], ['q2', 12, 40], ['q3', 8, 40]],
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
    const context = {
      document: {
        querySelectorAll: (sel) => sel === '[data-starmap]' ? [root] : [],
      },
      window: { devicePixelRatio: 1 },
      matchMedia: () => ({ matches: true }),
      performance: { now: () => 0 },
      requestAnimationFrame: () => {},
      ResizeObserver: class { observe() {} },
      Math,
      encodeURIComponent,
    };
    vm.runInNewContext(source, context);
    return panel;
  };

  const studentPanel = runForAudience('student');
  assert.match(studentPanel.innerHTML, /href="app\?module=bank&amp;knowledge=kn-1"/);
  assert.match(studentPanel.innerHTML, /href="app\?module=bank&amp;ability=ab-1"/);
  studentPanel.listeners.click({ target: { closest: () => ({ dataset: { go: 'ab-1' } }) }, detail: 1 });
  assert.match(studentPanel.innerHTML, /class="starmap-bank-link" href="app\?module=bank&amp;ability=ab-1"/);

  const teacherPanel = runForAudience('teacher');
  assert.match(teacherPanel.innerHTML, /href="question-bank\?tag_family=knowledge&amp;tag_id=kn-1"/);
  assert.match(teacherPanel.innerHTML, /href="question-bank\?tag_family=ability&amp;tag_id=ab-1"/);
  teacherPanel.listeners.click({ target: { closest: () => ({ dataset: { go: 'kn-1' } }) }, detail: 1 });
  assert.match(teacherPanel.innerHTML, /class="starmap-bank-link" href="question-bank\?tag_family=knowledge&amp;tag_id=kn-1"/);
  console.log('PASS starmap.js student and teacher jump-to-bank links');
}

function testStarmapComprehensiveAndMatrix() {
  const source = fs.readFileSync('highschoolphysics/assets/starmap.js', 'utf8');
  const stage = { clientWidth: 800, clientHeight: 600, hidden: false, classList: { add() {}, remove() {} }, scrollIntoView() {} };
  const ctx = new Proxy({}, { get: () => () => {} });
  const cv = { getContext: () => ctx, addEventListener() {}, style: {}, setPointerCapture() {}, getBoundingClientRect: () => ({ left: 0, top: 0 }) };
  const panel = { innerHTML: '', listeners: {}, addEventListener(type, fn) { this.listeners[type] = fn; }, focus() {} };
  const matrix = { hidden: true, innerHTML: '', listeners: {}, addEventListener(type, fn) { this.listeners[type] = fn; } };
  const makeBtn = (attrs) => {
    const map = { ...attrs };
    return {
      dataset: { ...attrs },
      disabled: false,
      getAttribute: (k) => map[k],
      setAttribute: (k, v) => { map[k] = v; },
    };
  };
  const modeBtns = [
    makeBtn({ mode: 'comprehensive', 'aria-pressed': 'true' }),
    makeBtn({ mode: 'absolute', 'aria-pressed': 'false' }),
    makeBtn({ mode: 'relative', 'aria-pressed': 'false' }),
  ];
  const viewBtns = [
    makeBtn({ view: 'canvas', 'aria-pressed': 'true' }),
    makeBtn({ view: 'matrix', 'aria-pressed': 'false' }),
  ];
  const modesEl = {
    listeners: {},
    querySelector: (s) => modeBtns.find((b) => s.includes(b.dataset.mode)) || null,
    querySelectorAll: () => modeBtns,
    addEventListener(type, fn) { this.listeners[type] = fn; },
  };
  const viewsEl = {
    listeners: {},
    querySelectorAll: () => viewBtns,
    addEventListener(type, fn) { this.listeners[type] = fn; },
  };
  const payload = {
    mode: 'student',
    audience: 'student',
    label: '我的知识星图',
    class_size: 20,
    class_name: '高三(1)班',
    assessments: 1,
    self_weak: {},
    nodes: [
      { id: 'book-1', name: '必修一', kind: 'knowledge', depth: 1, level: 1, parent: null },
      { id: 'ch-1', name: '匀变速运动', kind: 'knowledge', depth: 2, level: 2, parent: 'book-1' },
      { id: 'kn-1', name: '自由落体', kind: 'knowledge', depth: 3, level: 3, parent: 'ch-1' },
      { id: 'kn-2', name: '追及相遇', kind: 'knowledge', depth: 3, level: 3, parent: 'ch-1' },
      { id: 'ab-1', name: '模型建构', kind: 'ability', depth: 0, level: 0, parent: null },
    ],
    edges: [],
    questions: {
      q1: { title: '周测', no: '1', k: ['kn-1'], a: ['ab-1'], cr: 0.5, url: 'app?practice=w1', date: '2026-10-01' },
      q2: { title: '周测', no: '2', k: ['kn-1'], a: ['ab-1'], cr: 0.5, url: 'app?practice=w2', date: '2026-10-01' },
      q3: { title: '周测', no: '3', k: ['kn-2'], a: ['ab-1'], cr: 0.5, url: 'app?practice=w3', date: '2026-10-01' },
      q4: { title: '周测', no: '4', k: ['kn-2'], a: ['ab-1'], cr: 0.5, url: 'app?practice=w4', date: '2026-10-01' },
    },
    records: [['q1', 'w'], ['q2', 'w'], ['q3', 'w'], ['q4', 'w']],
    review_state: {
      q1: { status: 'auto', credit: 1.0, count: 5, target: 5, manual_only: false },
      q2: { status: 'auto', credit: 1.0, count: 5, target: 5, manual_only: false },
      q3: { status: 'manual', credit: 0.0, count: 0, target: 5, manual_only: true },
      q4: { status: 'manual', credit: 0.0, count: 0, target: 5, manual_only: true },
    },
  };
  const root = {
    querySelector(sel) {
      if (sel === '[data-starmap-data]') return { textContent: JSON.stringify(payload) };
      if (sel === '[data-starmap-stage]') return stage;
      if (sel === '[data-starmap-canvas]') return cv;
      if (sel === '[data-starmap-tip]') return { hidden: true, style: {} };
      if (sel === '[data-starmap-panel]') return panel;
      if (sel === '[data-starmap-modes]') return modesEl;
      if (sel === '[data-starmap-views]') return viewsEl;
      if (sel === '[data-starmap-matrix]') return matrix;
      if (sel === '[data-starmap-reset]') return { addEventListener() {} };
      if (sel === '[data-starmap-search]') return { value: '', addEventListener() {} };
      if (sel === '[data-starmap-results]') return { hidden: true, innerHTML: '', addEventListener() {} };
      return null;
    },
    querySelectorAll: () => [],
  };
  vm.runInNewContext(source, {
    document: { querySelectorAll: (s) => s === '[data-starmap]' ? [root] : [] },
    window: { devicePixelRatio: 1 },
    matchMedia: () => ({ matches: true }),
    performance: { now: () => 0 },
    requestAnimationFrame: () => {},
    ResizeObserver: class { observe() {} },
    Math,
    encodeURIComponent,
  });

  // Switch to matrix view and verify both chapters/points appear cleanly.
  viewsEl.listeners.click({ target: { closest: () => viewBtns[1] } });
  assert.strictEqual(stage.hidden, true);
  assert.strictEqual(matrix.hidden, false);
  assert.match(matrix.innerHTML, /自由落体/);
  assert.match(matrix.innerHTML, /100%/);
  assert.match(matrix.innerHTML, /追及相遇/);
  assert.match(matrix.innerHTML, /0%/);

  // Clicking manual-only node shows comparison + non-inflation warning + wrong-book redo link.
  matrix.listeners.click({ target: { closest: () => ({ dataset: { go: 'kn-2' } }) } });
  assert.match(panel.innerHTML, /综合掌握度/);
  assert.match(panel.innerHTML, /手动标记已掌握/);
  assert.match(panel.innerHTML, /app\?module=wrong&amp;filters=1&amp;knowledge=kn-2&amp;view=unmastered/);
  console.log('PASS starmap.js comprehensive mode and chapter matrix');
}

(async () => {
  await testQuestionBankUrlAndChipJump();
  testStarmapBankLinks();
  testStarmapComprehensiveAndMatrix();
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
