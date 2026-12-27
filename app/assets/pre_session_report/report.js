'use strict';

let token = '';
let pending;

const report = document.querySelector('#report');
const status = document.querySelector('#status');
const context = document.querySelector('#context');
const period = document.querySelector('#period');
const headings = {
  last_session: 'Where we left off',
  since_last_session: 'Key insights',
  carry_forward: 'Further discussion needed',
};
const NO_MOOD_INSIGHT = 'There isn’t enough information to summarize mood for this period.';
const metricNames = { mood: 'Whole-day mood', energy: 'Energy', sleep_quality: 'Sleep quality', motivation: 'Motivation' };
const outcomeNames = { completed: 'Completed', partly_completed: 'Partially completed', stopped_early: 'Stopped early', skipped: 'Skipped' };
const scheduleNames = { unknown: 'Schedule unknown', unscheduled: 'No set schedule' };
const dayMs = 86_400_000;
const shortDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });
const longDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function dateNode(day, format = shortDate) {
  const date = node('time', format.format(new Date(day)));
  date.dateTime = day;
  return date;
}

function disclosure(label, content, accessibleLabel) {
  const details = node('details');
  const summary = node('summary');
  const mark = node('span', null, 'disclosure-mark');
  mark.setAttribute('aria-hidden', 'true');
  if (accessibleLabel) summary.setAttribute('aria-label', accessibleLabel);
  summary.append(typeof label === 'string' ? node('span', label) : label, mark);
  details.append(summary, content);
  return details;
}

function recordDetail(record) {
  const detail = node('div', null, 'record');
  const meta = node('div', null, 'record-meta');
  const date = node('span', null, 'muted');
  date.append(dateNode(record.day));
  if (record.reported_date_only) date.append(' (report date)');
  meta.append(node('span', outcomeNames[record.outcome], 'pill ' + record.outcome), date);
  detail.append(meta);
  if (record.note) detail.append(node('p', record.note, 'copy'));
  return detail;
}

function actionRow(action) {
  const item = node('li', null, 'action');
  const heading = node('div');
  heading.append(node('h3', action.title));
  if (scheduleNames[action.schedule]) {
    heading.append(node('p', scheduleNames[action.schedule], 'muted'));
  }
  item.append(heading);
  const outcomes = node('span', null, 'outcomes');
  for (const [outcome, label] of Object.entries(outcomeNames)) {
    const count = action.records.filter(record => record.outcome === outcome).length;
    if (count) outcomes.append(node('span', label + (action.records.length > 1 ? ' · ' + count : ''), 'pill ' + outcome));
  }
  if (action.in_progress) outcomes.append(node('span', 'In progress', 'pill'));
  if (action.records.length) {
    const records = node('ul', null, 'record-list');
    records.setAttribute('role', 'list');
    for (const record of action.records) {
      const row = node('li');
      row.append(recordDetail(record));
      records.append(row);
    }
    item.append(disclosure(outcomes, records, 'Recorded outcomes for ' + action.title));
  } else if (action.in_progress) item.append(outcomes);
  else item.append(node('p', 'No outcome recorded', 'muted'));
  return item;
}

function svgNode(tag, props) {
  const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [name, value] of Object.entries(props)) element.setAttribute(name, value);
  return element;
}

function chart(series, start, end) {
  const figure = node('div', null, 'figure');
  figure.setAttribute('aria-hidden', 'true');
  const axis = node('div', null, 'axis');
  const plot = svgNode('svg', { class: 'chart', focusable: 'false' });
  const first = Date.parse(start);
  const span = Date.parse(end) - first;
  const xFor = stamp => span ? ((stamp - first) / span) * 100 + '%' : '50%';
  const yFor = value => 100 - value * 10 + '%';
  for (const score of [10, 5, 0]) {
    const y = yFor(score);
    axis.append(node('span', String(score)));
    plot.append(svgNode('line', { x1: '0%', x2: '100%', y1: y, y2: y, class: 'grid' }));
  }

  let previous;
  const points = [];
  for (const rating of series.ratings) {
    const stamp = Date.parse(rating.day);
    const x = xFor(stamp), y = yFor(rating.value);
    if (previous && stamp - previous.stamp === dayMs) {
      plot.append(svgNode('line', { x1: previous.x, y1: previous.y, x2: x, y2: y, class: 'trace' }));
    }
    points.push(svgNode('circle', { cx: x, cy: y, r: 4, class: 'point' }));
    previous = { stamp, x, y };
  }
  plot.append(...points);
  const dates = node('div', null, 'date-axis');
  dates.append(dateNode(start));
  if (end !== start) dates.append(dateNode(end));
  figure.append(axis, plot, dates);
  return figure;
}

function ratingRows(series, start, end) {
  const list = node('dl');
  const ratings = new Map(series.ratings.map(rating => [rating.day, rating.value]));
  const last = Date.parse(end);
  for (let stamp = Date.parse(start); stamp <= last; stamp += dayMs) {
    const day = new Date(stamp).toISOString().slice(0, 10);
    const value = ratings.get(day);
    const row = node('div', null, 'daily');
    const date = node('dt');
    date.append(dateNode(day));
    row.append(date, value === undefined
      ? node('dd', 'Not recorded', 'missing')
      : node('dd', value + ' out of 10'));
    list.append(row);
  }
  return list;
}

function metricCard(series, data, multipleMoodScales = false) {
  const name = metricNames[series.metric] + (multipleMoodScales ? ' · scale ' + series.number : '');
  const range = series.low === series.high ? 'Score ' + series.low : 'Range ' + series.low + '–' + series.high;
  const card = node('div', null, 'metric');
  const meta = node('div', null, 'metric-meta');
  const coverage = node('p');
  coverage.append(node('strong', series.rated_days + ' of ' + data.facts.eligible_days + ' days'), ' recorded');
  meta.append(coverage, node('p', range + ' / 10', 'range'));
  const start = data.period_start;
  const end = data.period_end;
  card.append(node('h3', name), meta, chart(series, start, end),
    disclosure(name + ' by day', ratingRows(series, start, end)));
  return card;
}

function moodEvidence(data) {
  const evidence = node('div', null, 'mood-evidence');
  const primary = data.facts.metrics.filter(series => series.metric === 'mood');
  const other = data.facts.metrics.filter(series => series.metric !== 'mood');
  if (primary.length) {
    evidence.append(...primary.map(series => metricCard(series, data, primary.length > 1)));
  } else {
    const message = other.length ? 'No whole-day mood ratings in this period.' : 'No numeric check-ins in this period.';
    evidence.append(node('p', message, 'muted'));
  }
  // Keep these words the same as coverageNotes in the app.
  const ratedLastDay = data.facts.metrics.some(series => series.ratings.some(rating => rating.day === data.period_end));
  const daysBefore = data.facts.eligible_days - (ratedLastDay ? 0 : 1);
  if (data.facts.metrics.some(series => series.rated_days < daysBefore)) {
    evidence.append(node('p', 'Gaps show days without a saved rating.', 'muted'));
  }
  if (data.facts.metrics.length && !ratedLastDay) {
    const note = node('p', null, 'muted');
    note.append(dateNode(data.period_end), ' is the day of this report. It has no rating.');
    evidence.append(note);
  }
  const ratedFirstDay = data.facts.metrics.some(series => series.ratings.some(rating => rating.day === data.period_start));
  if (ratedFirstDay && data.facts.partial_first_day) {
    evidence.append(node('p', 'First-day ratings were entered after the previous session began.', 'muted'));
  }
  if (other.length) {
    const metrics = node('div', null, 'other-metrics');
    metrics.append(...other.map(series => metricCard(series, data)));
    evidence.append(disclosure('Other recorded ratings', metrics));
  }
  return evidence;
}

function reportSection(key, title, className = 'section') {
  const section = node('section', null, className);
  const heading = node('h2', title);
  heading.id = 'section-' + key;
  section.setAttribute('aria-labelledby', heading.id);
  section.append(heading);
  return section;
}

function render(data) {
  const start = data.period_start;
  const end = data.period_end;
  period.replaceChildren(dateNode(end, longDate));
  if (start !== end) {
    const format = start.slice(0, 4) === end.slice(0, 4) ? shortDate : longDate;
    period.prepend(dateNode(start, format), ' – ');
  }
  const sections = [];
  const pointsFor = key => data.sections.find(section => section.key === key)?.points ?? [];
  const addPoints = (key, title, points, bulleted) => {
    if (!points.length) return;
    const section = reportSection(key, title, key === 'carry_forward' ? 'section discussion' : key === 'priority' ? 'section priority' : 'section');
    if (bulleted) {
      const list = node('ul', null, 'recap');
      list.append(...points.map(point => node('li', point)));
      section.append(list);
    } else section.append(node('p', points[0], 'copy'));
    sections.push(section);
  };
  const priority = data.sections.find(section => section.key === 'since_last_session')?.priority_points ?? [];
  addPoints('priority', 'Important for this session', priority, true);
  addPoints('last_session', headings.last_session, pointsFor('last_session'), true);
  const progress = reportSection('progress', 'What has been done', 'section');
  progress.append(moodEvidence(data), node('h3', 'Agreed actions'));
  if (data.facts.actions.length) {
    const actions = node('ul', null, 'action-list');
    actions.setAttribute('role', 'list');
    actions.append(...data.facts.actions.map(actionRow));
    progress.append(actions);
  } else progress.append(node('p', 'No agreed actions in this report.', 'muted'));
  sections.push(progress);
  const insights = [...new Map([...pointsFor('since_last_session'), ...pointsFor('mood')]
    .filter(point => point !== NO_MOOD_INSIGHT && !priority.includes(point))
    .map(point => [point.trim().toLowerCase(), point])).values()];
  addPoints('since_last_session', headings.since_last_session, insights, true);
  const discussion = pointsFor('carry_forward');
  addPoints('carry_forward', headings.carry_forward, discussion, discussion.length > 1);
  if (data.note) {
    const note = reportSection('note', 'Personal note');
    note.append(node('p', data.note, 'copy'));
    sections.push(note);
  }
  if (data.simulated) {
    context.textContent = 'Demo report from a fictional session. “You” refers to the patient.';
  }
  report.replaceChildren(...sections);
  for (const item of [period, context, report]) item.hidden = false;
  status.hidden = true;
}

function showStatus(message) {
  report.replaceChildren();
  for (const item of [period, context, report]) item.hidden = true;
  status.hidden = false;
  status.textContent = message;
}

async function load() {
  pending?.abort();
  const controller = new AbortController();
  pending = controller;
  try {
    if (!/^[A-Za-z0-9_-]{43}$/.test(token)) throw new Error();
    const response = await fetch('/pre-session-report/snapshot', {
      method: 'POST',
      headers: { 'X-Moodi-Report': token },
      cache: 'no-store',
      credentials: 'omit',
      redirect: 'error',
      signal: controller.signal,
    });
    if (!response.ok) throw new Error();
    const data = await response.json();
    if (!controller.signal.aborted) render(data);
  } catch {
    if (!controller.signal.aborted) {
      showStatus('This report link is unavailable. Ask the patient for a new link.');
    }
  }
}

function openFragment() {
  token = window.location.hash.slice(1);
  if (window.location.hash) window.history.replaceState(null, '', window.location.pathname);
  showStatus('Loading report…');
  void load();
}

openFragment();
window.addEventListener('hashchange', openFragment);
window.addEventListener('pageshow', event => {
  if (event.persisted) void load();
});
