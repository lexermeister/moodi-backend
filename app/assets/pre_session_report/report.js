'use strict';

let token = '';
let pending;

const report = document.querySelector('#report');
const status = document.querySelector('#status');
const context = document.querySelector('#context');
const period = document.querySelector('#period');
const headings = {
  last_session: 'Where we left off',
  since_last_session: 'What I did',
  mood: 'How I felt',
  carry_forward: 'What to discuss',
};
const metricNames = { mood: 'Whole-day mood', energy: 'Energy', sleep_quality: 'Sleep quality', motivation: 'Motivation' };
const outcomeNames = { completed: 'Completed', partly_completed: 'Partially completed', stopped_early: 'Stopped early', skipped: 'Skipped' };
const dayMs = 86_400_000;
const shortDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });
const longDate = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeZone: 'UTC' });

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function rows(values) {
  const list = node('dl');
  for (const [label, value] of values) {
    const row = node('div', null, 'daily');
    row.append(node('dt', label), node('dd', value));
    list.append(row);
  }
  return list;
}

function disclosure(label, content) {
  const details = node('details');
  details.append(node('summary', label), content);
  return details;
}

function actionCard(action) {
  const card = node('div', null, 'action');
  card.append(node('h3', action.title));
  const parts = [];
  for (const [outcome, label] of Object.entries(outcomeNames)) {
    const count = action.records.filter(record => record.outcome === outcome).length;
    if (count) parts.push(label + ' ' + count);
  }
  if (action.in_progress) parts.push('In progress');
  if (!parts.length) parts.push('Not recorded');
  card.append(node('p', parts.join(' · ')));
  const schedule = { unknown: 'Schedule unknown', unscheduled: 'No set schedule' }[action.schedule];
  if (schedule) card.append(node('p', schedule, 'muted'));
  if (action.records.length) {
    const values = action.records.map(record => [
      shortDate.format(new Date(record.day)) + (record.reported_date_only ? ' (report date)' : ''),
      outcomeNames[record.outcome],
    ]);
    card.append(disclosure('Recorded outcomes for ' + action.title, rows(values)));
  }
  return card;
}

function svgNode(tag, props) {
  const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [name, value] of Object.entries(props)) element.setAttribute(name, value);
  return element;
}

function chart(series, start, end) {
  const chart = svgNode('svg', { viewBox: '0 0 256 112', class: 'chart', 'aria-hidden': 'true' });
  const first = Date.parse(start);
  const days = Math.round((Date.parse(end) - first) / dayMs);
  const xFor = day => days === 0 ? 138 : 25 + 222 * ((Date.parse(day) - first) / dayMs) / days;
  const scoreY = value => 90 - value * 8;
  for (const score of [10, 5, 0]) {
    const y = scoreY(score);
    const label = svgNode('text', { x: 0, y: y + 4, class: 'axis' });
    label.textContent = score;
    chart.append(svgNode('line', { x1: 25, x2: 247, y1: y, y2: y, class: 'grid' }), label);
  }
  let previous;
  for (const rating of series.ratings) {
    const x = xFor(rating.day), y = scoreY(rating.value);
    if (previous && Date.parse(rating.day) - Date.parse(previous.day) === dayMs) {
      chart.append(svgNode('line', {
        x1: xFor(previous.day), y1: scoreY(previous.value), x2: x, y2: y, class: 'trace',
      }));
    }
    chart.append(svgNode('circle', { cx: x, cy: y, r: 3, class: 'point' }));
    previous = rating;
  }
  for (const [day, x, anchor] of [[start, 25, 'start'], [end, 247, 'end']]) {
    if (x === 247 && start === end) continue;
    const text = svgNode('text', { x, y: 109, 'text-anchor': anchor, class: 'axis' });
    text.textContent = shortDate.format(new Date(day));
    chart.append(text);
  }
  return chart;
}

function metricCard(series, data, multipleMoodScales) {
  const name = metricNames[series.metric] + (series.metric === 'mood' && multipleMoodScales ? ' · scale ' + series.number : '');
  const summary = series.rated_days + ' of ' + data.facts.eligible_days + ' days recorded';
  const range = series.low === series.high ? series.low : series.low + '–' + series.high;
  const card = node('div', null, 'metric');
  card.append(node('h3', name), node('p', summary + ' · ' + range + ' out of 10', 'muted'));
  const figure = chart(series, data.period_start, data.period_end);
  card.append(figure);
  const ratings = new Map(series.ratings.map(rating => [rating.day, rating.value]));
  const values = [];
  for (let stamp = Date.parse(data.period_start); stamp <= Date.parse(data.period_end); stamp += dayMs) {
    const date = new Date(stamp);
    const value = ratings.get(date.toISOString().slice(0, 10));
    values.push([shortDate.format(date), value === undefined ? 'Not recorded' : value + ' out of 10']);
  }
  card.append(disclosure(name + ' by day', rows(values)));
  return card;
}

function render(data) {
  const start = longDate.format(new Date(data.period_start));
  const end = longDate.format(new Date(data.period_end));
  period.textContent = start === end ? end : start + ' – ' + end;
  const cards = [];
  for (const section of data.sections) {
    const card = node('section', null, section.key === 'carry_forward' ? 'card discussion' : 'card');
    card.append(node('h2', headings[section.key]));
    if (section.points.length > 1 || (section.key === 'last_session' && section.points.length)) {
      const list = node('ul');
      list.append(...section.points.map(point => node('li', point)));
      card.append(list);
    } else if (section.points.length === 1) {
      card.append(node('p', section.points[0]));
    }
    if (section.key === 'since_last_session') {
      if (data.facts.actions.length) card.append(...data.facts.actions.map(actionCard));
      else card.append(node('p', 'No agreed actions in this report.', 'muted'));
    }
    if (section.key === 'mood') {
      if (data.facts.metrics.length) {
        const multipleMoodScales = data.facts.metrics.filter(series => series.metric === 'mood').length > 1;
        card.append(node('p', 'Blank days have no saved rating.', 'muted'));
        if (data.facts.partial_first_day) {
          card.append(node('p', 'Ratings on the first day were entered after the previous session began.', 'muted'));
        }
        const primary = data.facts.metrics.filter(series => series.metric === 'mood');
        const secondary = data.facts.metrics.filter(series => series.metric !== 'mood');
        card.append(...primary.map(series => metricCard(series, data, multipleMoodScales)));
        if (secondary.length) {
          const metrics = node('div');
          metrics.append(...secondary.map(series => metricCard(series, data, false)));
          card.append(disclosure('Other recorded ratings', metrics));
        }
      } else {
        card.append(node('p', 'No numeric check-ins in this period.', 'muted'));
      }
    }
    if (section.points.length || section.key === 'since_last_session' || section.key === 'mood') cards.push(card);
  }
  if (data.note) {
    const note = node('section', null, 'card');
    note.append(node('h2', 'Personal note'), node('p', data.note));
    cards.push(note);
  }
  report.replaceChildren(...cards);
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
