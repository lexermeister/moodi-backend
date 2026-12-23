const byId = (id) => document.getElementById(id);
const status = byId('status');
const snapshot = byId('snapshot');
const decisionPanel = byId('decision');
const dialog = byId('confirm');
const submit = byId('submit');
const decisions = { approved: 'Approve', rejected: 'Reject' };
let selected;
let saving = false;
let readVersion = 0;
const currentToken = () => location.hash.slice(1);

function node(tag, value) {
  const element = document.createElement(tag);
  if (value !== undefined) element.textContent = value;
  return element;
}

function setStatus(state, message) {
  status.dataset.state = state;
  status.textContent = message;
}

function render({ status: state, snapshot: content }) {
  const summary = byId('summary');
  summary.replaceChildren();
  if (content.coverage_note) summary.append(node('p', content.coverage_note));
  if (!content.summary.length) summary.append(node('p', 'No summary points were shared.'));
  for (const section of content.summary) {
    const article = node('article');
    const list = node('ul');
    section.points.forEach(point => list.append(node('li', point)));
    article.append(node('h3', section.heading), list);
    summary.append(article);
  }

  const plan = byId('plan');
  plan.replaceChildren();
  if (!content.actions.length) plan.append(node('p', 'No actions were added to this plan.'));
  for (const action of content.actions) {
    const article = node('article');
    article.append(node('h3', action.title), node('p', action.instructions));
    const details = node('dl');
    for (const [label, value] of Object.entries(action.details)) {
      const pair = node('div');
      pair.append(node('dt', label), node('dd', value));
      details.append(pair);
    }
    if (details.childElementCount) article.append(details);
    plan.append(article);
  }

  decisionPanel.hidden = state !== 'pending';
  snapshot.hidden = false;
  const message = {
    pending: 'Pending review',
    approved: 'Approved · fictional decision saved',
    rejected: 'Rejected · fictional decision saved',
  };
  setStatus(state, message[state]);
}

async function request(path, token, body) {
  return fetch('/therapist-review/' + path, {
    method: 'POST',
    credentials: 'omit',
    cache: 'no-store',
    redirect: 'error',
    headers: { 'X-Moodi-Review': token, 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  });
}

async function refresh() {
  const token = currentToken();
  const version = ++readVersion;
  snapshot.hidden = true;
  setStatus('pending', 'Opening review…');
  if (!/^[A-Za-z0-9_-]{43}$/.test(token)) {
    setStatus('error', 'This review link is unavailable.');
    return;
  }
  try {
    const response = await request('snapshot', token);
    if (version !== readVersion) return;
    if (response.status === 404) {
      setStatus('error', 'This review link is no longer available. Ask for a new link.');
      return;
    }
    if (!response.ok) throw new Error('Review unavailable');
    const review = await response.json();
    if (version === readVersion) render(review);
  } catch {
    if (version === readVersion) {
      setStatus('error', 'Couldn’t open the review. Refresh to try again.');
    }
  }
}

function confirmDecision(decision) {
  selected = { decision, token: currentToken() };
  const label = decisions[decision];
  byId('confirm-title').textContent = label + ' this summary and action plan?';
  byId('confirm-text').textContent = 'Moodi will save this fictional decision for the shared version.';
  submit.textContent = 'Confirm ' + label.toLowerCase();
  dialog.showModal();
}

byId('approve').addEventListener('click', () => confirmDecision('approved'));
byId('reject').addEventListener('click', () => confirmDecision('rejected'));
byId('cancel').addEventListener('click', () => dialog.close());
dialog.addEventListener('cancel', (event) => {
  if (saving) event.preventDefault();
});
submit.addEventListener('click', async () => {
  if (saving) return;
  const { token, decision } = selected;
  saving = true;
  submit.disabled = true;
  byId('cancel').disabled = true;
  try {
    const response = await request('decision', token, { decision });
    if (token !== currentToken()) return;
    if (response.status === 404 || response.status === 409) {
      await refresh();
    } else if (response.ok) {
      const review = await response.json();
      if (token === currentToken()) {
        ++readVersion;
        render(review);
      }
    } else {
      throw new Error('Decision unavailable');
    }
  } catch {
    if (token === currentToken()) {
      setStatus('error', 'Couldn’t confirm the decision. Refresh to check its status.');
    }
  } finally {
    saving = false;
    submit.disabled = false;
    byId('cancel').disabled = false;
    dialog.close();
    status.tabIndex = -1;
    status.focus();
  }
});
window.addEventListener('hashchange', () => {
  dialog.close();
  void refresh();
});
window.addEventListener('pageshow', (event) => {
  if (event.persisted) void refresh();
});
void refresh();
