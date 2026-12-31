'use strict';

const POLL_MS = 2000;
const base = location.pathname.replace(/\/+$/, '');
const $ = (id) => document.getElementById(id);
const tiles = new Map();   // load -> tile
let signedIn = false;
let asking = false;        // one poll at a time
let answering = true;      // whether the lights did, last time
let changes = 0;           // counts changes: a poll that began before one is out of date

function say(text) {
  if ($('message').textContent !== text) $('message').textContent = text;
  $('message').hidden = !text;
}

async function call(path, body) {
  const options = { cache: 'no-store', signal: AbortSignal.timeout(20000) };
  if (body) {
    options.method = 'POST';
    options.headers = { 'Content-Type': 'application/json' };
    options.body = JSON.stringify(body);
  }
  const answer = await fetch(base + path, options);
  return { status: answer.status, body: await answer.json() };
}

function showLogin(text) {
  signedIn = false;
  tiles.clear();
  $('lights').replaceChildren();
  $('lights').hidden = $('logout').hidden = true;
  $('login').hidden = false;
  say(text);
}

function makeTile(light) {
  const item = $('light').content.firstElementChild.cloneNode(true);
  const tile = {
    load: light.load, name: light.name, level: null, answering: true, item,
    level_text: item.querySelector('.level'),
    power: item.querySelector('.power'),
    slider: item.querySelector('.slider'),
    dragging: false, sending: false, next: null,
  };
  item.querySelector('.name').textContent = light.name;
  tile.slider.setAttribute('aria-label', `${light.name} brightness`);
  tile.power.addEventListener('click', () => change(tile, { on: !(tile.level > 0) }));
  tile.slider.addEventListener('input', () => {
    tile.dragging = true;
    tile.level_text.textContent = `${tile.slider.value} %`;
  });
  tile.slider.addEventListener('change', () => {
    tile.dragging = false;
    change(tile, { level: Number(tile.slider.value) });
  });
  // Let go where the drag began: there is no change event then.
  for (const end of ['pointerup', 'touchend', 'blur']) {
    tile.slider.addEventListener(end, () => setTimeout(() => {
      if (!tile.dragging) return;
      tile.dragging = false;
      if (!tile.sending) draw(tile);
    }, 200));
  }
  $('lights').append(item);
  return tile;
}

function showLights(state) {
  if (state.answering && !answering) say('');   // they are back: the old error is over
  answering = state.answering;
  for (const light of state.lights) {
    if (!tiles.has(light.load)) tiles.set(light.load, makeTile(light));
    const tile = tiles.get(light.load);
    tile.level = light.level;
    tile.answering = state.answering;
    if (!tile.dragging && !tile.sending) draw(tile);
  }
  $('lights').hidden = $('logout').hidden = false;
  $('login').hidden = true;
}

function draw(tile) {
  const known = tile.level !== null;
  const on = tile.level > 0;
  tile.item.classList.toggle('lost', !known);
  tile.level_text.textContent = on ? `${tile.level} %` : known ? 'Off' : tile.answering ? 'Level not known' : 'No Response';
  tile.power.textContent = on ? 'On' : known ? 'Off' : '–';
  tile.power.setAttribute('aria-pressed', String(on));
  tile.power.setAttribute('aria-label', `${tile.name}, ${on ? 'on' : known ? 'off' : 'no response'}`);
  tile.power.disabled = tile.slider.disabled = !tile.answering;
  tile.slider.value = tile.level ?? 0;
}

async function change(tile, wanted) {
  tile.next = wanted;          // while one is under way, only the newest is kept
  if (tile.sending) return;
  tile.sending = true;
  say('');
  while (tile.next && signedIn) {
    const now = tile.next;
    tile.next = null;
    changes += 1;
    if (now.on !== undefined) tile.level_text.textContent = now.on ? 'Switching on…' : 'Switching off…';
    else tile.level_text.textContent = `Setting ${now.level} %…`;
    try {
      const { status, body } = await call(`/lights/${tile.load}`, now);
      if (status === 401) return showLogin('Please sign in again.');
      if (!signedIn) return;
      if (body.lights) showLights(body);
      if (status !== 200 && !tile.next) say(body.error);
    } catch {
      say(`${tile.name}: the lights program cannot be reached, so the change may not have arrived.`);
    }
    changes += 1;
  }
  tile.sending = false;
  if (!tile.dragging) draw(tile);
}

let unreachable = false;

async function refresh(ask) {
  if (asking) return;
  asking = true;
  const before = changes;
  try {
    const { status, body } = await call(ask ? '/lights?ask=1' : '/lights');
    if (unreachable) {
      unreachable = false;
      say('');
    }
    if (status === 401) {
      if (signedIn) showLogin('Please sign in again.');
      else if ($('login').hidden) showLogin('');
    } else if (status !== 200) {
      say(body.error);
    } else if (before === changes) {
      signedIn = true;
      showLights(body);
    }
  } catch {
    unreachable = true;
    say('The lights program cannot be reached.');
    for (const tile of tiles.values()) {
      tile.level = null;
      tile.answering = false;
      if (!tile.sending && !tile.dragging) draw(tile);
    }
  } finally {
    asking = false;
  }
}

$('login').addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = $('login').querySelector('button');
  button.disabled = true;
  say('');
  try {
    const { status, body } = await call('/login', { username: $('username').value, password: $('password').value });
    if (status === 200) {
      $('password').value = '';
      signedIn = true;
      await refresh(true);
    } else {
      say(body.error);
    }
  } catch {
    say('The lights program cannot be reached.');
  }
  button.disabled = false;
});

$('logout').addEventListener('click', async () => {
  try {
    await call('/logout', {});
    showLogin('');
  } catch {
    say('Not signed out: the lights program cannot be reached.');
  }
});

document.addEventListener('visibilitychange', () => {
  if (!document.hidden) refresh(true);
});
setInterval(() => {
  if (!document.hidden && (signedIn || unreachable)) refresh(false);
}, POLL_MS);
refresh(true);
