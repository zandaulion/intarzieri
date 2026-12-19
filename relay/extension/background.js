// Întârzieri relay: takes one lookup at a time from the local relay server,
// opens the train's page in an ordinary tab of its own window, waits for the
// site to finish its own check and search, and posts the response back.
import { RELAY, TOKEN } from './config.js';

const SITE = 'https://mersultrenurilor.infofer.ro';
const JOB_TIMEOUT = 45000;
const HEADERS = { 'X-Relay-Token': TOKEN };

let running = false;

async function relay(path, init = {}) {
  const res = await fetch(RELAY + path, {
    ...init,
    headers: { ...HEADERS, ...(init.headers || {}) },
  });
  return res;
}

// Calling an extension API keeps the service worker awake between polls.
async function beat(note) {
  await chrome.storage.local.set({ beat: Date.now(), note: note || '' });
}

async function siteTab() {
  const [tab] = await chrome.tabs.query({ url: SITE + '/*' });
  if (tab) return tab;
  const win = await chrome.windows.create({ url: 'about:blank', focused: false });
  return win.tabs[0];
}

function waitComplete(tabId, ms) {
  return new Promise((resolve) => {
    const done = () => { chrome.tabs.onUpdated.removeListener(on); clearTimeout(t); resolve(); };
    const on = (id, info) => { if (id === tabId && info.status === 'complete') done(); };
    const t = setTimeout(done, ms);
    chrome.tabs.onUpdated.addListener(on);
  });
}

// Runs in the page. Reports what the page has got to.
function readPage() {
  const raw = window.__intarzieriRaw;
  const hidden = (id) => {
    const el = document.getElementById(id);
    return !el || el.classList.contains('d-none');
  };
  const results = document.getElementById('div-results');
  return {
    raw: typeof raw === 'string' ? raw : null,
    shown: results ? results.innerHTML.trim() : '',
    siteError: !hidden('div-error'),
    challenge: !hidden('div-recaptcha-v2') || !hidden('turnstile-error'),
    href: location.href,
  };
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function lookup(job) {
  const tab = await siteTab();
  const url = `${SITE}/ro-RO/Train/${encodeURIComponent(job.number)}?Date=${job.date}`;
  await chrome.tabs.update(tab.id, { url });
  await waitComplete(tab.id, 20000);

  const until = Date.now() + JOB_TIMEOUT;
  let refusals = 0;
  let lastRaw = null;
  let challengeSince = 0;
  while (Date.now() < until) {
    await sleep(700);
    let state;
    try {
      const [res] = await chrome.scripting.executeScript({
        target: { tabId: tab.id }, world: 'MAIN', func: readPage,
      });
      state = res && res.result;
    } catch (_e) {
      continue;                         // page reloading between checks
    }
    if (!state) continue;
    if (state.raw !== null && state.raw !== lastRaw) {
      lastRaw = state.raw;
      const t = state.raw.trim();
      if (t === 'ReCaptchaFailed') {
        // The page reloads itself to try again; allow that once, never a loop.
        if (++refusals >= 2) { await chrome.tabs.update(tab.id, { url: 'about:blank' }); return { error: 'ReCaptchaFailed' }; }
        continue;
      }
      if (t === 'ServiceTemporarilyUnavailable') return { error: t };
      return { html: state.raw };
    }
    if (state.siteError) return { error: 'site-error' };
    if (state.challenge) {
      // A visible check needs a person; say so instead of waiting it out.
      challengeSince = challengeSince || Date.now();
      if (Date.now() - challengeSince > 15000) return { error: 'challenge' };
    } else {
      challengeSince = 0;
    }
  }
  return { error: 'timeout' };
}

async function loop() {
  if (running) return;
  running = true;
  try {
    for (;;) {
      await beat('idle');
      let res;
      try {
        res = await relay('/next?wait=20');
      } catch (_e) {
        await beat('server unreachable');
        await sleep(10000);
        continue;
      }
      if (res.status === 204) continue;
      if (!res.ok) { await beat(`server ${res.status}`); await sleep(10000); continue; }
      const job = await res.json();
      await beat(`train ${job.number} ${job.date}`);
      let result;
      try {
        result = await lookup(job);
      } catch (e) {
        result = { error: 'extension: ' + String(e && e.message || e).slice(0, 150) };
      }
      try {
        await relay('/result', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: job.id, ...result }),
        });
      } catch (_e) { /* the server will time the job out */ }
    }
  } finally {
    running = false;
  }
}

chrome.alarms.create('wake', { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener(() => { loop(); });
chrome.runtime.onStartup.addListener(() => { loop(); });
chrome.runtime.onInstalled.addListener(() => { loop(); });
chrome.action.onClicked.addListener(() => { loop(); });
loop();
