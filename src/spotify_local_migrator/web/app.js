'use strict';
const $ = (id) => document.getElementById(id);
const choices = new Map();
let capture = null;
let generation = null;
let busy = false;

async function api(action, data) {
  const res = await fetch(`/api/${action}`, data === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Repair-Request': 'workbench' },
    body: JSON.stringify(data),
  });
  const result = await res.json();
  if (!res.ok) throw new Error(result.error || 'Request failed.');
  return result;
}
function notice(message, error = false) {
  const panel = $('notice');
  panel.hidden = !message;
  panel.textContent = message;
  panel.classList.toggle('error', error);
}
function updateControls() {
  for (const id of ['login', 'load', 'browse', 'capture-file', 'playlist-list']) $(id).disabled = busy;
  $('scan').disabled = $('rescan').disabled = busy || !capture;
  $('stage').disabled = busy || !choices.size || !generation;
  $('count').textContent = `${choices.size} selected`;
}
async function run(message, operation) {
  if (busy) return;
  busy = true;
  notice(message);
  updateControls();
  try {
    await operation();
    if ($('notice').textContent === message) notice('');
  } catch (error) {
    notice(error.message, true);
    $('notice').scrollIntoView({ block: 'nearest' });
  } finally {
    busy = false;
    updateControls();
  }
}
function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (className) element.className = className;
  return element;
}
function runtime(ms) {
  if (ms == null) return '';
  const sec = Math.round(ms / 1000);
  return `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, '0')}`;
}
function metadata(track) {
  return [track.artists.join(' / '), track.album, runtime(track.duration_ms)].filter(Boolean).join(' • ');
}
function renderResults(data) {
  choices.clear();
  generation = data.generation;
  $('rows').replaceChildren();
  $('done').hidden = true;
  $('matches-only').checked = false;
  const matched = data.rows.filter((row) => row.candidates.length).length;
  const index = data.index;
  $('index-info').textContent = index
    ? `${matched} of ${data.rows.length} entries have candidates in ${index.files} indexed audio files.` +
      ((index.unreadable_files || index.unreadable_directories)
        ? ` Skipped ${index.unreadable_files} unreadable files and ${index.unreadable_directories} unreadable folders.` : '')
    : 'No local entries fit this selection. Try a different mode or playlist.';
  for (const row of data.rows) {
    const group = node('fieldset', '', 'match');
    group.classList.toggle('unmatched', !row.candidates.length);
    group.append(node('legend', `#${row.position}  ${row.title || '(unknown title)'}`));
    group.append(node('p', metadata(row) || 'No other playlist metadata', 'muted old-metadata'));
    if (!row.candidates.length) group.append(node('p', 'No plausible file found.', 'muted'));
    for (const [i, track] of row.candidates.entries()) {
      const label = node('label', '', 'candidate');
      const radio = node('input');
      radio.type = 'radio';
      radio.name = `position-${row.position}`;
      radio.addEventListener('change', () => {
        choices.set(row.position, i);
        $('done').hidden = true;
        updateControls();
      });
      const info = node('span');
      info.append(node('strong', track.title));
      const details = [metadata(track), `Matched by ${track.source}`];
      if (row.duration_ms != null) {
        const delta = (track.duration_ms - row.duration_ms) / 1000;
        details.push(`${delta > 0 ? '+' : ''}${delta.toFixed(1)} s`);
      }
      info.append(node('span', details.filter(Boolean).join(' · '), 'muted candidate-meta'));
      info.append(node('code', track.path));
      label.append(radio, info);
      group.append(label);
    }
    if (row.candidates.length) {
      const clear = node('button', 'Clear choice', 'clear');
      clear.addEventListener('click', () => {
        const selected = group.querySelector('input:checked');
        if (selected) selected.checked = false;
        choices.delete(row.position);
        updateControls();
      });
      group.append(clear);
    }
    $('rows').append(group);
  }
  $('results').hidden = false;
}
function showCapture(info) {
  capture = info;
  choices.clear();
  generation = null;
  $('results').hidden = true;
  $('loaded').textContent = `${info.name} · ${info.total} entries · ${info.local} local · ${info.missing} missing duration`;
  $('loaded').hidden = false;
  $('mode').value = info.missing ? 'missing' : 'all';
  $('positions-row').hidden = true;
}
async function scan(refresh) {
  await run(refresh ? 'Rebuilding the audio file index…' : 'Comparing playlist metadata with local files…', async () => {
    const roots = $('roots').value.split('\n').map((value) => value.trim()).filter(Boolean);
    const mode = $('mode').value;
    const positions = mode === 'positions' ? $('positions').value.split(/[\s,]+/).filter(Boolean).map(Number) : [];
    const results = await api('scan', { capture_id: capture?.id, roots, mode, positions, refresh });
    renderResults(results);
  });
}
$('login').onclick = () => run('Opening Spotify authorization…', async () => {
  const { url } = await api('login', { client_id: $('client-id').value });
  window.location.assign(url);
});
$('browse').onclick = () => run('Fetching your playlists…', async () => {
  const playlists = await api('playlists', {});
  const list = $('playlist-list');
  list.replaceChildren(new Option('Choose a playlist…', ''));
  for (const playlist of playlists) list.add(new Option(playlist.name, playlist.id));
  list.hidden = false;
  if (!playlists.length) notice('Spotify returned no playlists for this account.');
});
$('playlist-list').onchange = () => { if ($('playlist-list').value) $('playlist').value = $('playlist-list').value; };
$('load').onclick = () => run('Reading the playlist from Spotify…', async () => {
  showCapture(await api('load', { playlist: $('playlist').value }));
});
$('capture-file').onchange = () => run('Opening the saved scan…', async () => {
  const file = $('capture-file').files[0];
  if (!file) return;
  try {
    if (file.size > 32 * 1024 * 1024) throw new Error('The saved scan exceeds 32 MB.');
    showCapture(await api('load', { capture: JSON.parse(await file.text()) }));
  } finally {
    $('capture-file').value = '';
  }
});
$('mode').onchange = () => { $('positions-row').hidden = $('mode').value !== 'positions'; };
$('scan').onclick = () => scan(false);
$('rescan').onclick = () => scan(true);
$('matches-only').onchange = () => {
  for (const row of $('rows').querySelectorAll('.unmatched')) row.hidden = $('matches-only').checked;
};
$('stage').onclick = () => run('Copying your approved files…', async () => {
  const result = await api('stage', { generation, choices: Object.fromEntries(choices),
    directory: $('stage-folder').value.trim() || '~/spotify-repair' });
  $('destination').textContent = `${result.files} files for ${result.occurrences} playlist entries → ${result.directory}`;
  $('done').hidden = false;
  $('done').scrollIntoView({ block: 'nearest' });
});
api('status').then((state) => {
  $('connection').textContent = state.connected ? 'Spotify connected · read only' : 'Offline · Spotify not connected';
  $('connection').classList.toggle('connected', state.connected);
  $('redirect').textContent = state.redirect_uri;
  $('client-hint').textContent = state.configured ? '(already configured; leave blank to use it)' : '';
  if (state.login_message) notice(state.login_message, !state.connected);
}).catch((error) => notice(error.message, true));
