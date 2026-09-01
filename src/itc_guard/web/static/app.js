/* ITC Guard — browser side.
 *
 * This file renders. It does not compute. Every rupee figure arrives from the
 * Python engine as a decimal *string* and is formatted for display without
 * ever being turned into a JavaScript number, because 0.1 + 0.2 is not 0.3 in
 * binary floating point and paise are the units this tool argues in.
 *
 * The one exception is sorting, which parses to compare and never to display.
 */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const state = {
  session: null,
  mapping: null,
  result: null,
  tab: 'actions',
  // True when there is no server behind this page: the published demo is
  // static files and a result computed at build time. Detected rather than
  // configured, so the same code runs in both places and neither can be told
  // it is the other.
  demo: false,
};

/* ── formatting ─────────────────────────────────────────────────── */

// Indian grouping: 12,34,567.89 rather than 1,234,567.89. Accountants here
// read lakhs and crores, and Western grouping makes them count digits.
const inr = new Intl.NumberFormat('en-IN', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

function money(str) {
  if (str === null || str === undefined || str === '') return '—';
  const negative = String(str).trim().startsWith('-');
  const digits = String(str).replace('-', '');
  const [whole, frac = '00'] = digits.split('.');
  const grouped = inr.format(Number(`${whole}.${frac}`));
  return `${negative ? '−' : ''}₹${grouped}`;
}

function num(str) {
  const value = Number(String(str ?? '0').replace(/[^0-9.\-]/g, ''));
  return Number.isFinite(value) ? value : 0;
}

function day(iso) {
  if (!iso) return '—';
  const [y, m, d] = iso.split('-');
  const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
    'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  return `${d} ${months[Number(m) - 1]} ${y}`;
}

function pct(value) {
  return value === null || value === undefined ? '—' : `${Math.round(value * 100)}%`;
}

function titleise(slug) {
  return String(slug).replace(/[_.]/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

const esc = (value) => String(value ?? '')
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;');

/* ── chrome ─────────────────────────────────────────────────────── */

let busyTimer;
function busy(on, text = 'Working\u2026') {
  clearInterval(busyTimer);
  $('#loading').hidden = !on;
  if (!on) return;

  // A spinner alone cannot be told apart from a hung page. Counting the
  // seconds out loud is the difference between "this is slow" and "this is
  // broken", and only one of those is worth waiting through.
  const started = Date.now();
  const paint = () => {
    const seconds = Math.round((Date.now() - started) / 1000);
    $('#loading-text').textContent = seconds < 2
      ? text
      : `${text}  ${seconds}s`;
  };
  paint();
  busyTimer = setInterval(paint, 500);
}

let toastTimer;
function toast(message, bad = false) {
  const el = $('#toast');
  el.textContent = message;
  el.className = `toast${bad ? ' bad' : ''}`;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, bad ? 7000 : 3500);
}

function show(view) {
  ['load', 'columns', 'results'].forEach((name) => {
    $(`#view-${name}`).hidden = name !== view;
  });
  const order = ['load', 'columns', 'results'];
  const at = order.indexOf(view);
  $('#steps').hidden = false;
  $$('#steps .step').forEach((btn, i) => {
    btn.classList.toggle('current', i === at);
    btn.classList.toggle('done', i < at);
    btn.disabled = i > at && !(i === 2 && state.result);
  });
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

//: Long enough for fifteen periods on a slow machine, short enough that a
//: genuinely stuck request admits it rather than spinning until tomorrow.
const TIMEOUT_MS = 180000;

async function api(path, options = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), TIMEOUT_MS);
  const started = performance.now();
  let response;
  try {
    response = await fetch(path, { ...options, signal: controller.signal });
  } catch (error) {
    if (error.name === 'AbortError') {
      throw new Error(
        `${path} gave no answer within ${TIMEOUT_MS / 1000}s. The server may `
        + 'have stopped - check the terminal you started it in.',
      );
    }
    throw new Error(
      `Could not reach ${path}. The server is probably no longer running; `
      + 'check the terminal you started it in.',
    );
  } finally {
    clearTimeout(timer);
  }
  console.info(`${path} → ${response.status} in ${Math.round(performance.now() - started)}ms`);
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try {
      const body = await response.json();
      if (body.detail) detail = typeof body.detail === 'string'
        ? body.detail : JSON.stringify(body.detail);
    } catch { /* the status line is all we have */ }
    throw new Error(detail);
  }
  return response.json();
}

/* ── demo mode ──────────────────────────────────────────────────── */

function detectDemo() {
  // Declared by the build, not discovered by probing for a missing endpoint.
  // A failed request would work, but it leaves a 404 in every visitor's
  // console - an error that is not an error, which is exactly the kind of
  // noise that trains people to ignore the console.
  return document.body.dataset.mode === 'demo';
}

function announceDemo() {
  document.body.classList.add('is-demo');
  // The walkthrough is built here rather than sitting hidden in the markup:
  // a browser fetches a <video> poster even when the element is hidden, which
  // put a 404 in the console of every local run for a file only the published
  // demo ships.
  $('#walkthrough').innerHTML = `
    <video controls muted loop playsinline preload="none"
           poster="/poster.jpg" width="1280" height="720">
      <source src="/itc-guard.mp4" type="video/mp4">
    </video>
    <figcaption>
      Forty seconds, start to finish. Not a mock-up &mdash; a real browser
      driving this app, recorded by <code>tools/record_demo_video.py</code>.
      Every figure in it came out of the reconciliation engine.
    </figcaption>`;
  $('#walkthrough').hidden = false;
  $('#samples').innerHTML = `
    <button class="sample" data-sample="synthetic">
      <span class="row"><strong>Synthetic sample</strong>
        <span class="detail">15 periods, every awkward case on purpose</span></span>
      <span class="caveat">Fabricated. No real business, GSTIN or invoice appears
        in it.</span>
    </button>`;
  $('#samples .sample').onclick = () => startDemo();

  $('#upload-form').innerHTML = `
    <div class="banner info">
      <strong>Uploading is switched off here, on purpose.</strong>
      A purchase register is a business's complete buying history. This page is
      a demonstration, not a service, so there is no server to send one to and
      nothing to trust us with. To reconcile real files, run it on your own
      machine &mdash; the whole tool is one command.
    </div>
    <pre class="report">pip install itc-guard
python -m itc_guard.web</pre>`;
}

async function startDemo() {
  busy(true, 'Loading the prepared result\u2026');
  try {
    state.session = { session: 'demo', label: 'Synthetic sample', has_register: true };
    state.mapping = await api('/demo-mapping.json');
    renderMapping();
    show('columns');
  } catch (error) {
    toast(error.message, true);
  } finally {
    busy(false);
  }
}

/* ── 1. load ────────────────────────────────────────────────────── */

async function loadSamples() {
  const health = await api('/api/health');
  const box = $('#samples');
  if (!health.samples.length) {
    box.innerHTML = '<p class="empty">No bundled samples are installed.</p>';
    return;
  }
  box.innerHTML = health.samples.map((s) => `
    <button class="sample" data-sample="${esc(s.id)}">
      <span class="row"><strong>${esc(s.name)}</strong>
        <span class="detail">${esc(s.detail)}</span></span>
      <span class="caveat">${esc(s.caveat)}</span>
    </button>`).join('');
  $$('#samples .sample').forEach((btn) => {
    btn.onclick = () => startSample(btn.dataset.sample);
  });
}

async function startSample(id) {
  busy(true, 'Reading the bundled files…');
  try {
    state.session = await api('/api/session/sample', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ sample: id }),
    });
    await afterLoad();
  } catch (error) {
    toast(error.message, true);
  } finally {
    busy(false);
  }
}

async function startUpload(event) {
  event.preventDefault();
  const exports = $('#in-exports').files;
  if (!exports.length) { toast('At least one GSTR-2B export is needed', true); return; }

  const form = new FormData();
  [...exports].forEach((file) => form.append('exports', file));
  if ($('#in-register').files[0]) form.append('register_file', $('#in-register').files[0]);
  if ($('#in-ims').files[0]) form.append('ims_file', $('#in-ims').files[0]);

  busy(true, 'Reading your files…');
  try {
    state.session = await api('/api/session/upload', { method: 'POST', body: form });
    await afterLoad();
  } catch (error) {
    toast(error.message, true);
  } finally {
    busy(false);
  }
}

async function afterLoad() {
  if (!state.session.has_register) {
    // No register means nothing to reconcile against, but the exports can
    // still be read and reported on.
    await reconcile({});
    return;
  }
  busy(true, 'Working out which column holds what…');
  state.mapping = await api(`/api/session/${state.session.session}/mapping`);
  renderMapping();
  show('columns');
}

/* ── 2. mapping ─────────────────────────────────────────────────── */

const FIELD_NOTES = {
  supplier_gstin: 'The supplier’s GSTIN. Checked against the real check-digit rule.',
  supplier_name: 'Used only when a GSTIN is missing or mistyped.',
  document_number: 'The invoice or note number as your books record it.',
  document_date: 'The document date, not the date you entered it.',
  taxable_value: 'Value before tax.',
  igst: 'Integrated tax.',
  cgst: 'Central tax.',
  sgst: 'State or UT tax.',
  cess: 'Cess, if any.',
  total: 'Invoice total including tax.',
};

function renderMapping() {
  const { mapping, file, sheet, rows, digest, preview } = state.mapping;

  $('#mapping-meta').innerHTML = [
    `<span class="chip">${esc(file)}</span>`,
    sheet ? `<span class="chip">sheet: ${esc(sheet)}</span>` : '',
    `<span class="chip">${rows} rows</span>`,
    `<span class="chip">header on row ${mapping.header_row + 1}</span>`,
    `<span class="chip mono">${esc(String(digest).slice(0, 12))}</span>`,
  ].filter(Boolean).join('');

  const options = (selected) => [
    `<option value=""${selected === null ? ' selected' : ''}>— not mapped —</option>`,
    ...mapping.headers.map((header, i) => `<option value="${i}"${
      i === selected ? ' selected' : ''
    }>${i + 1}. ${esc(header || '(blank heading)')}</option>`),
  ].join('');

  $('#mapping-fields').innerHTML = mapping.fields.map((name) => {
    const proposal = mapping.proposals[name];
    const declined = mapping.declined[name];
    const required = mapping.required.includes(name);
    const selected = proposal ? proposal.column : null;

    let badge;
    if (proposal) {
      const tone = proposal.confidence >= 0.75 ? 'high' : 'mid';
      badge = `<span class="confidence ${tone}">${pct(proposal.confidence)}</span>`;
    } else {
      badge = '<span class="confidence none">not mapped</span>';
    }

    const evidence = proposal
      ? proposal.evidence.join('; ')
      : (declined && declined.length
        ? `Declined: ${declined.join('; ')}`
        : 'Nothing in this file looked like this field.');

    return `
      <div class="map-row ${required ? 'required' : ''} ${!proposal ? 'declined' : ''}">
        <div class="map-name">
          ${titleise(name)}${required ? ' <span class="req">*</span>' : ''}
          <span class="sub">${esc(FIELD_NOTES[name] || '')}</span>
        </div>
        <div>
          <select data-field="${esc(name)}">${options(selected)}</select>
          <div class="map-evidence">${esc(evidence)}</div>
        </div>
        <div>${badge}</div>
      </div>`;
  }).join('');

  $('#preview').innerHTML = preview.map((row, i) => {
    const cells = row.map((cell) => `<td>${esc(cell)}</td>`).join('');
    return i === mapping.header_row
      ? `<thead><tr>${row.map((c) => `<th>${esc(c)}</th>`).join('')}</tr></thead>`
      : `<tr>${cells}</tr>`;
  }).join('');
}

async function reconcile(columns) {
  busy(true, state.demo ? 'Loading the prepared result\u2026' : 'Reconciling…');
  try {
    // The demo has no server: the result was computed when the page was
    // built, by this same pipeline, and is served as a file.
    state.result = state.demo
      ? await api('/demo-result.json')
      : await api(`/api/session/${state.session.session}/reconcile`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          columns,
          header_row: state.mapping?.mapping.header_row,
        }),
      });
    renderResults();
    show('results');
  } catch (error) {
    toast(error.message, true);
  } finally {
    busy(false);
  }
}

function collectColumns() {
  const columns = {};
  $$('#mapping-fields select').forEach((select) => {
    if (select.value !== '') columns[select.dataset.field] = Number(select.value);
  });
  return columns;
}

/* ── 3. results ─────────────────────────────────────────────────── */

function renderResults() {
  const r = state.result;

  $('#warnings').innerHTML = [
    r.failure ? `<div class="banner risk"><strong>${esc(r.failure.summary)}</strong>
      ${esc(r.failure.detail)}</div>` : '',
    ...(r.warnings || []).map((w) => `<div class="banner warn">${esc(w)}</div>`),
  ].join('');

  renderTiles();
  renderTabs();
}

function renderTiles() {
  const r = state.result;
  const recon = r.reconciliation;
  const itc = r.itc;
  const tiles = [];

  if (recon) {
    tiles.push({
      k: 'ITC at risk', v: money(recon.at_risk), cls: 'risk',
      s: `across ${recon.exceptions} exception${recon.exceptions === 1 ? '' : 's'}`,
    });
    tiles.push({
      k: 'Matched', v: `${recon.matched} / ${recon.books_count}`,
      s: 'register documents paired',
    });
  }
  if (itc) {
    tiles.push({
      k: 'Eligible ITC', v: money(itc.eligible), cls: 'ok',
      s: `${itc.documents} document${itc.documents === 1 ? '' : 's'}`,
    });
    if (num(itc.eligibility_unknown) !== 0) {
      tiles.push({
        k: 'Eligibility unknown', v: money(itc.eligibility_unknown),
        s: `${itc.unknown_documents} document(s) carry no ITC field`,
      });
    }
    if (num(itc.reverse_charge) !== 0) {
      tiles.push({
        k: 'Reverse charge', v: money(itc.reverse_charge),
        s: 'not claimable on this reconciliation alone',
      });
    }
    if (num(itc.ineligible_declared) !== 0) {
      tiles.push({
        k: 'Declared ineligible', v: money(itc.ineligible_declared),
        s: `${itc.ineligible_documents} document(s)`,
      });
    }
  }

  $('#tiles').innerHTML = tiles.map((t) => `
    <div class="tile ${t.cls || ''}">
      <div class="k">${esc(t.k)}</div>
      <div class="v">${t.v}</div>
      <div class="s">${esc(t.s || '')}</div>
    </div>`).join('');
}

const TABS = [
  { id: 'actions', label: 'Do this next', count: (r) => (r.actions || []).length },
  { id: 'exceptions', label: 'Exceptions', count: (r) => (r.exception_rows || []).length },
  { id: 'revisions', label: 'Supplier revisions', count: (r) => (r.revisions || []).length },
  { id: 'matches', label: 'Matches', count: (r) => (r.matches || []).length },
  { id: 'suppliers', label: 'Suppliers', count: (r) => (r.suppliers || []).length },
  { id: 'sources', label: 'Sources', count: () => null },
];

function renderTabs() {
  const r = state.result;
  const available = TABS.filter((t) => {
    const n = t.count(r);
    return n === null || n > 0 || t.id === 'exceptions';
  });
  if (!available.some((t) => t.id === state.tab)) state.tab = available[0].id;

  $('#tabs').innerHTML = available.map((t) => {
    const n = t.count(r);
    return `<button class="tab ${t.id === state.tab ? 'active' : ''}" data-tab="${t.id}">
      ${esc(t.label)}${n === null ? '' : `<span class="count">${n}</span>`}
    </button>`;
  }).join('');

  $$('#tabs .tab').forEach((btn) => {
    btn.onclick = () => { state.tab = btn.dataset.tab; renderTabs(); };
  });

  const body = $('#tab-body');
  const renderers = {
    actions: renderActions,
    exceptions: renderExceptions,
    revisions: renderRevisions,
    matches: renderMatches,
    suppliers: renderSuppliers,
    sources: renderSources,
  };
  body.innerHTML = '';
  renderers[state.tab](body);
}

function table(headers, rows) {
  return `<div class="scroll-x"><table class="grid">
    <thead><tr>${headers.map((h) => {
    const cls = h.num ? ' class="num"' : '';
    return `<th${cls}>${esc(h.label ?? h)}</th>`;
  }).join('')}</tr></thead>
    <tbody>${rows.join('')}</tbody></table></div>`;
}

function renderActions(body) {
  const actions = state.result.actions || [];
  if (!actions.length) {
    body.innerHTML = '<p class="empty">Nothing at risk. Every register row is accounted for.</p>';
    return;
  }
  body.innerHTML = `
    <p class="cat-note">
      Suppliers ordered by what is at risk with them. A supplier who filed on
      time never appears here, whatever else disagrees.
    </p>
    ${table(
    ['#', 'Supplier', { label: 'At risk', num: true }, { label: 'Docs', num: true },
      'Filing record', 'Why'],
    actions.map((a, i) => `<tr>
        <td class="num">${i + 1}</td>
        <td><strong>${esc(a.name || a.identity)}</strong>
          <div class="explain mono">${esc(a.gstins.join(', '))}</div>
          ${a.merge_declined ? `<div class="near-miss">${esc(a.merge_declined)}</div>` : ''}</td>
        <td class="num">${money(a.amount)}</td>
        <td class="num">${a.documents}</td>
        <td>${esc(a.reliability)}</td>
        <td class="wrap">
          ${a.categories.map((c) => `<span class="pill plain">${esc(titleise(c))}</span>`).join(' ')}
          ${a.qualifier ? `<div class="explain">${esc(a.qualifier)}</div>` : ''}
        </td>
      </tr>`),
  )}`;
}

const CATEGORY_NOTES = {
  in_books_not_in_2b__supplier_not_filed:
    'Absent from GSTR-2B, and the supplier filed nothing covering the period. '
    + 'This is the nearest thing to evidence of non-filing the data offers.',
  in_books_not_in_2b__cannot_distinguish:
    'The supplier did file for the period, but this invoice is not in what they '
    + 'filed. That happens either because they left it out or because your own '
    + 'IMS action removed it, and GSTR-2B cannot tell the two apart. Check IMS '
    + 'before contacting anyone.',
  in_2b_but_details_disagree:
    'GSTR-2B carries this document, so the supplier has filed it. What is '
    + 'unresolved is which record is right — there is nobody to chase.',
  not_yet_observable:
    'Absent from every 2B loaded, but the 2B that would have carried it has not '
    + 'been generated yet or was not loaded. Absence here is silence, not evidence. '
    + 'Load more periods to settle these.',
  revised_by_supplier:
    'The supplier amended these after issuing them, so GSTR-2B holds a figure '
    + 'your register never saw. Not a dispute — a thing that happened.',
  in_2b_not_in_books:
    'In GSTR-2B and absent from your books. Possibly credit you have not claimed.',
  matched_tax_mismatch: 'Paired, but the tax figures do not agree.',
  duplicate_in_books: 'The same invoice appears more than once in your register.',
  ineligible_declared: 'The portal marked this credit unavailable.',
  eligibility_unknown: 'No ITC-availability field on the record, so eligibility is unknown — never assumed.',
  reverse_charge: 'You pay this tax yourself; GSTR-2B does not record that payment.',
  in_books_not_in_2b__excluded_by_ims: 'Absent because of your own IMS action. Nobody to chase.',
  held_pending_user_decision: 'Held back by amendment resolution, awaiting a decision.',
};

function renderExceptions(body) {
  const rows = state.result.exception_rows || [];
  if (!rows.length) {
    body.innerHTML = '<p class="empty">No exceptions.</p>';
    return;
  }
  const cats = state.result.reconciliation.categories;

  body.innerHTML = `
    <div class="toolbar">
      <input type="search" id="exc-filter" placeholder="Filter by supplier, number or GSTIN…">
      <div class="spacer"></div>
      <button class="ghost" id="dl-workbook">Download workbook</button>
    </div>
    <div id="exc-body"></div>`;

  const draw = (needle) => {
    const q = needle.trim().toLowerCase();
    const matches = (row) => !q || [
      row.document.supplier_name, row.document.supplier_gstin,
      row.document.number, row.explanation,
    ].some((v) => String(v || '').toLowerCase().includes(q));

    $('#exc-body').innerHTML = cats.map((cat) => {
      const inCat = rows.filter((r) => r.category === cat.category).filter(matches);
      if (!inCat.length) return '';
      return `<section class="cat-block">
        <div class="cat-head">
          <h3>${esc(titleise(cat.category))}
            <span class="pill ${cat.is_at_risk ? 'risk' : 'plain'}">
              ${cat.is_at_risk ? 'at risk' : 'not at risk'}</span></h3>
          <span class="amount">${money(cat.at_risk)} · ${inCat.length} of ${cat.documents}</span>
        </div>
        <p class="cat-note">${esc(CATEGORY_NOTES[cat.category] || '')}</p>
        ${table(
        ['Supplier', 'Document', 'Date', { label: 'Taxable', num: true },
          { label: 'At risk', num: true }, 'What we can say'],
        inCat.map((row) => `<tr>
            <td>${esc(row.document.supplier_name || '—')}
              <div class="explain mono">${esc(row.document.supplier_gstin)}</div></td>
            <td class="mono">${esc(row.document.number)}</td>
            <td>${day(row.document.date)}</td>
            <td class="num">${money(row.document.taxable)}</td>
            <td class="num">${money(row.at_risk)}</td>
            <td class="wrap"><div class="explain">${esc(row.explanation)}</div>
              ${row.near_misses.map((m) => `<div class="near-miss">${esc(m.described)}</div>`).join('')}
            </td>
          </tr>`),
      )}
      </section>`;
    }).join('') || '<p class="empty">Nothing matches that filter.</p>';
  };

  draw('');
  $('#exc-filter').oninput = (e) => draw(e.target.value);
  $('#dl-workbook').onclick = downloadWorkbook;
}

function renderRevisions(body) {
  const revisions = state.result.revisions || [];
  if (!revisions.length) {
    body.innerHTML = '<p class="empty">No supplier revisions in the loaded periods.</p>';
    return;
  }
  body.innerHTML = `
    <p class="cat-note">
      Invoices your suppliers changed after issuing them. This is the sentence a
      spreadsheet cannot give you: the original figure, the revised one, and the
      return it arrived in.
    </p>
    ${revisions.map((rev) => `
      <section class="cat-block">
        <div class="cat-head">
          <h3 class="mono">${esc(rev.original.number)}</h3>
          <span class="amount">${money(rev.original.taxable)} → ${money(rev.effective.taxable)}</span>
        </div>
        <p class="cat-note">${esc(rev.narrated)}</p>
      </section>`).join('')}`;
}

function renderMatches(body) {
  const matches = state.result.matches || [];
  const tiers = state.result.reconciliation.tiers;
  body.innerHTML = `
    <div class="toolbar">
      ${tiers.map((t) => `<span class="chip">${esc(t.label)}: ${t.count}</span>`).join('')}
      <div class="spacer"></div>
      <input type="search" id="match-filter" placeholder="Filter…">
    </div>
    <div id="match-body"></div>`;

  const draw = (needle) => {
    const q = needle.trim().toLowerCase();
    const shown = matches.filter((m) => !q || [
      m.books.number, m.portal.number, m.books.supplier_gstin, m.portal.supplier_name,
    ].some((v) => String(v || '').toLowerCase().includes(q)));

    $('#match-body').innerHTML = shown.length ? table(
      ['Your books', 'GSTR-2B', 'Tier', { label: 'Confidence', num: true },
        { label: 'Tax difference', num: true }, 'Why'],
      shown.map((m) => `<tr>
        <td class="mono">${esc(m.books.number)}<div class="explain">${day(m.books.date)}</div></td>
        <td class="mono">${esc(m.portal.number)}<div class="explain">${day(m.portal.date)}</div></td>
        <td>${esc(m.tier_label)}</td>
        <td class="num">${pct(m.confidence)}</td>
        <td class="num">${num(m.tax_delta) === 0 ? '—' : money(m.tax_delta)}</td>
        <td class="wrap"><div class="explain">${esc(m.reason)}</div></td>
      </tr>`),
    ) : '<p class="empty">Nothing matches that filter.</p>';
  };

  draw('');
  $('#match-filter').oninput = (e) => draw(e.target.value);
}

function renderSuppliers(body) {
  const suppliers = [...(state.result.suppliers || [])]
    .sort((a, b) => num(b.at_risk) - num(a.at_risk));
  body.innerHTML = `
    <p class="cat-note">
      Every supplier, joining what they cost you to how they file. Punctuality
      needs several periods: one GSTR-2B carries one filing per supplier, and a
      single filing shows no cadence.
    </p>
    ${table(
    ['Supplier', { label: 'Docs', num: true }, { label: 'Matched', num: true },
      { label: 'At risk', num: true }, 'Filing record'],
    suppliers.map((s) => `<tr>
        <td><strong>${esc(s.name || s.identity)}</strong>
          <div class="explain mono">${esc(s.identifiers)}</div></td>
        <td class="num">${s.documents}</td>
        <td class="num">${s.matched}</td>
        <td class="num">${money(s.at_risk)}</td>
        <td>${esc(s.reliability)}<div class="explain">${esc(s.filing_summary)}</div></td>
      </tr>`),
  )}`;
}

async function renderSources(body) {
  const r = state.result;
  const reg = r.register;

  body.innerHTML = `
    <div class="section-title"><h2>GSTR-2B exports</h2></div>
    ${table(
    ['File', 'Period', { label: 'Documents', num: true }, { label: 'Not read', num: true }, 'Conservation'],
    r.exports.map((e) => `<tr>
        <td class="mono">${esc(e.file)}${e.synthetic ? ' <span class="pill warn">synthetic</span>' : ''}</td>
        <td class="mono">${esc(e.period || '—')}</td>
        <td class="num">${e.documents}</td>
        <td class="num">${e.skipped}</td>
        <td>${e.conservation ? '<span class="pill ok">holds</span>'
      : '<span class="pill risk">violated</span>'}</td>
      </tr>`),
  )}

    ${reg ? `
      <div class="section-title"><h2>Purchase register</h2>
        <span class="note">${esc(reg.file)}</span></div>
      <div class="meta-strip">
        <span class="chip">${reg.rows_seen} rows read</span>
        <span class="chip">${reg.documents} documents after roll-up</span>
        <span class="chip">${reg.skipped.length} rows not used</span>
        <span class="chip">${reg.conservation ? 'every row accounted for'
        : 'ROWS UNACCOUNTED FOR'}</span>
      </div>
      <p class="cat-note">${esc(reg.date_evidence)}</p>
      ${reg.skipped.length ? table(
        [{ label: 'Row', num: true }, 'Why it was not used', 'Detail'],
        reg.skipped.map((s) => `<tr><td class="num">${s.row}</td>
          <td>${esc(s.why)}</td><td class="explain">${esc(s.detail)}</td></tr>`),
      ) : ''}

      <div class="section-title"><h2>Column mapping used</h2></div>
      ${table(
        ['Field', 'Column', 'Basis'],
        reg.mapping.fields.map((name) => {
          const p = reg.mapping.proposals[name];
          const declined = reg.mapping.declined[name];
          return `<tr>
            <td>${esc(titleise(name))}</td>
            <td>${p ? `${p.column + 1}. ${esc(p.header)}`
            : '<span class="pill warn">not mapped</span>'}</td>
            <td class="explain">${esc(p ? p.evidence.join('; ')
              : (declined || []).join('; ') || 'nothing looked like this field')}</td>
          </tr>`;
        }),
      )}` : ''}

    <div class="section-title"><h2>Full text report</h2>
      <span class="note">the same report the command line prints</span></div>
    <pre class="report" id="text-report">Loading…</pre>`;

  try {
    if (state.demo) {
      const response = await fetch('/report.txt');
      $('#text-report').textContent = await response.text();
    } else {
      const { text } = await api(`/api/session/${state.session.session}/report`);
      $('#text-report').textContent = text;
    }
  } catch (error) {
    $('#text-report').textContent = `Could not render the report: ${error.message}`;
  }
}

async function downloadWorkbook() {
  busy(true, 'Writing the workbook…');
  try {
    const response = await fetch(
      state.demo ? '/itc-guard.xlsx'
        : `/api/session/${state.session.session}/workbook`,
    );
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(body.detail || 'the workbook was refused');
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = 'itc-guard.xlsx';
    link.click();
    URL.revokeObjectURL(url);
    toast('Workbook saved');
  } catch (error) {
    toast(error.message, true);
  } finally {
    busy(false);
  }
}

/* ── wiring ─────────────────────────────────────────────────────── */

function initTheme() {
  const saved = (() => {
    try { return localStorage.getItem('itcguard-theme'); } catch { return null; }
  })();
  if (saved) document.documentElement.dataset.theme = saved;
  else if (window.matchMedia('(prefers-color-scheme: dark)').matches) {
    document.documentElement.dataset.theme = 'dark';
  }
  $('#theme-toggle').onclick = () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem('itcguard-theme', next); } catch { /* private window */ }
  };
}

async function init() {
  initTheme();
  $('#upload-form').onsubmit = startUpload;
  $('#back-to-load').onclick = () => show('load');
  $('#run-reconcile').onclick = () => reconcile(collectColumns());
  $$('#steps .step').forEach((btn) => {
    btn.onclick = () => show(btn.dataset.goto);
  });
  show('load');

  state.demo = detectDemo();
  if (state.demo) {
    announceDemo();
  } else {
    loadSamples().catch((error) => toast(error.message, true));
  }
}

document.addEventListener('DOMContentLoaded', init);
