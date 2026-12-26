import { escapeHtml, hotkeyLabel } from '../format.js';
import { initials } from '../auth.js';

const HOTKEY_PRESETS = ['caps lock', 'ctrl+windows', 'right ctrl', 'right alt', 'f8', 'scroll lock'];
const LANGUAGES = [
  ['de', 'Deutsch'], ['en', 'Englisch'], ['auto', 'Automatisch erkennen'], ['fr', 'Französisch'],
  ['es', 'Spanisch'], ['it', 'Italienisch'], ['nl', 'Niederländisch'], ['pl', 'Polnisch'], ['tr', 'Türkisch'],
];
const MODELS = [
  ['large-v3-turbo', 'Large v3 Turbo – schnell & genau (empfohlen)'],
  ['parakeet-tdt-0.6b-v3', 'Parakeet v3 – am schnellsten'],
  ['large-v3', 'Large v3 – maximal genau, langsamer'],
  ['medium', 'Medium – ausgewogen'],
  ['small', 'Small – sehr schnell'],
  ['base', 'Base – minimal'],
];
const UNLOAD_OPTIONS = [
  [2, 'Nach 2 Minuten'], [5, 'Nach 5 Minuten'], [15, 'Nach 15 Minuten'], [30, 'Nach 30 Minuten'], [0, 'Nie'],
];
const BROWSER_KEY_NAMES = { Control: 'ctrl', Meta: 'windows', Alt: 'alt', AltGraph: 'alt gr', Shift: 'shift', CapsLock: 'caps lock', ' ': 'space', ScrollLock: 'scroll lock', Pause: 'pause', Insert: 'insert' };
const MODIFIERS = ['ctrl', 'windows', 'alt', 'shift'];

const KEY_URL = 'https://elevenlabs.io/app/settings/api-keys';

let root;
let ctx;
let keyStored = false; // all the page ever learns about the key

export function init(el, context) {
  root = el;
  ctx = context;
  root.innerHTML = `
    <div class="page-head"><div><h1 class="page-title">Einstellungen</h1>
      <p class="page-sub" id="set-where"></p></div></div>

    <h2 class="section-title">Account</h2>
    <div class="settings-list card">
      <div class="setting-row account-row"><div class="account-id"><span class="avatar" id="acc-avatar"></span>
        <div><b id="acc-name"></b><p class="hint-text" id="acc-email"></p></div></div>
        <button class="btn" id="acc-edit"><span class="ic i-pencil"></span>Bearbeiten</button></div>
      <div class="setting-row"><div><b>Passwort</b><p class="hint-text">Schützt deinen Verlauf und deine Stats auf diesem PC.</p></div>
        <button class="btn" id="acc-pw"><span class="ic i-key-round"></span>Ändern</button></div>
      <div class="setting-row"><div><b>Abmelden</b><p class="hint-text">Diktieren ist erst nach erneutem Anmelden wieder möglich.</p></div>
        <button class="btn" id="acc-logout"><span class="ic i-log-out"></span>Abmelden</button></div>
      <div class="setting-row"><div><b>Account löschen</b><p class="hint-text">Entfernt Verlauf, Wörterbuch, Snippets, Audio und Einstellungen endgültig.</p></div>
        <button class="btn btn-danger" id="acc-delete"><span class="ic i-trash-2"></span>Löschen</button></div>
    </div>

    <h2 class="section-title">Allgemein</h2>
    <div class="settings-list card">
      <div class="setting-row"><div><b>Dein Name</b><p class="hint-text">Für die Begrüßung.</p></div>
        <input class="input narrow" id="set-name" maxlength="40" placeholder="Name"/></div>
      <div class="setting-row"><div><b>Diktier-Taste</b><p class="hint-text">Halten = sprechen. Kurz tippen = Freihand-Modus.</p></div>
        <div class="hotkey-picker"><span class="kbd" id="set-hotkey-label"></span>
          <select class="select narrow" id="set-hotkey-preset" aria-label="Voreinstellung"></select>
          <button class="btn" id="set-hotkey-record"><span class="ic i-keyboard"></span>Aufnehmen</button></div></div>
      <div class="setting-row"><div><b>Sitzungs-Taste</b><p class="hint-text">Startet und stoppt eine lange Aufnahme für Notizen. Ohne Taste ist sie aus.</p></div>
        <div class="hotkey-picker"><span class="kbd" id="set-session-label"></span>
          <button class="btn" id="set-session-record"><span class="ic i-keyboard"></span>Aufnehmen</button>
          <button class="btn btn-ghost" id="set-session-clear" title="Sitzungs-Taste entfernen" aria-label="Sitzungs-Taste entfernen"><span class="ic i-x"></span></button></div></div>
      <div class="setting-row"><div><b>Text beim Sprechen zeigen</b><p class="hint-text">Zeigt schon während des Sprechens, was du sagst. Beim Loslassen kommt der fertige Text.</p></div>
        <label class="switch"><input type="checkbox" id="set-live"/><i></i></label></div>
      <div class="setting-row"><div><b>So erscheint der Text</b><p class="hint-text">„Direkt ins Feld“ schreibt laufend mit, während du sprichst, und bessert beim Loslassen das Ende nach. Wechselst du währenddessen das Fenster, klickst woanders hin oder markierst etwas, hört Murmel auf zu schreiben und löscht nichts. „Grau an der Schreibmarke“ zeigt den Text nur als Vorschau. Die Vorschau erscheint auch, wenn Murmel das Textfeld nicht auslesen kann, beim Start etwas markiert ist oder die Diktier-Taste eine Tastenkombination ist.</p></div>
        <select class="select narrow" id="set-live-mode"><option value="type">Direkt ins Feld</option><option value="overlay">Grau an der Schreibmarke</option></select></div>
      <div class="setting-row"><div><b>Tippen für Freihand-Modus</b><p class="hint-text">Kurzes Antippen startet eine Aufnahme ohne Halten.</p></div>
        <label class="switch"><input type="checkbox" id="set-tap"/><i></i></label></div>
      <div class="setting-row"><div><b>Sounds</b><p class="hint-text">Kurzer Ton bei Start und Ende.</p></div>
        <label class="switch"><input type="checkbox" id="set-sounds"/><i></i></label></div>
      <div class="setting-row"><div><b>Hintergrund leiser</b><p class="hint-text">Andere Apps (z. B. YouTube, Musik) werden während der Aufnahme leiser und danach wiederhergestellt.</p></div>
        <label class="switch"><input type="checkbox" id="set-duck"/><i></i></label></div>
      <div class="setting-row"><div><b>Mit Windows starten</b><p class="hint-text">Murmel startet unsichtbar im Tray.</p></div>
        <label class="switch"><input type="checkbox" id="set-autostart"/><i></i></label></div>
    </div>

    <h2 class="section-title">Sprache & Erkennung</h2>
    <div class="settings-list card">
      <div class="setting-row"><div><b>Diktate erkennen</b><p class="hint-text" id="stt-hint"></p></div>
        <div class="segmented" id="set-stt"><button data-stt="local"><span class="ic i-monitor"></span>Auf diesem PC</button><button data-stt="elevenlabs"><span class="ic i-cloud"></span>ElevenLabs (Cloud)</button></div></div>
      <div class="setting-row"><div><b>ElevenLabs-Schlüssel</b><p class="hint-text" id="key-hint"></p></div>
        <div class="setting-actions"><button class="btn" id="key-edit"><span class="ic i-key-round"></span><span id="key-edit-label"></span></button>
          <button class="btn btn-danger" id="key-remove" hidden><span class="ic i-trash-2"></span>Entfernen</button></div></div>
      <div class="setting-row"><div><b>Sprache</b><p class="hint-text">Bei Whisper ist eine feste Sprache schneller und genauer als „Automatisch“. Parakeet erkennt die Sprache immer selbst.</p></div>
        <select class="select narrow" id="set-lang">${LANGUAGES.map(([v, l]) => `<option value="${v}">${l}</option>`).join('')}</select></div>
      <div class="setting-row"><div><b>Mikrofon</b></div><select class="select narrow" id="set-mic"></select></div>
      <div class="setting-row setting-note" id="local-note" hidden><p class="hint-text">Du diktierst gerade mit ElevenLabs. Die Einstellungen ab hier gelten deshalb nur für Notizen, Importe und als Ersatz, wenn ElevenLabs ausfällt.</p></div>
      <div class="setting-row"><div><b>Sprachmodell</b><p class="hint-text">Wird beim ersten Wechsel einmalig heruntergeladen. Parakeet kann 25 europäische Sprachen (Türkisch gehört nicht dazu). Es hört nicht auf Wörterbuch und Fachbegriffe, deine Ersetzungen wirken weiter.</p></div>
        <select class="select narrow" id="set-model">${MODELS.map(([v, l]) => `<option value="${v}">${l}</option>`).join('')}</select></div>
      <div class="setting-row"><div><b>Sprachmodell entladen</b><p class="hint-text" id="unload-hint"></p></div>
        <select class="select narrow" id="set-unload">${UNLOAD_OPTIONS.map(([v, l]) => `<option value="${v}">${l}</option>`).join('')}</select></div>
      <div class="setting-row"><div><b>Rechenwerk</b><p class="hint-text">GPU ist um ein Vielfaches schneller. Whisper nutzt CUDA, Parakeet Vulkan.</p></div>
        <select class="select narrow" id="set-device"><option value="auto">Automatisch</option><option value="cuda">GPU</option><option value="cpu">CPU</option></select></div>
      <div class="setting-row"><div><b>Genauigkeit</b><p class="hint-text">Höhere Beam-Suche = minimal genauer, etwas langsamer. Wirkt nur bei Whisper.</p></div>
        <div class="segmented" id="set-beam"><button data-beam="1">Schnell</button><button data-beam="3">Mittel</button><button data-beam="5">Genau</button></div></div>
    </div>

    <h2 class="section-title">Privatsphäre & Daten</h2>
    <div class="settings-list card">
      <div class="setting-row"><div><b>Zwischenablage wiederherstellen</b><p class="hint-text">Nach dem Einfügen kommt dein vorheriger Text zurück.</p></div>
        <label class="switch"><input type="checkbox" id="set-clip"/><i></i></label></div>
      <div class="setting-row"><div><b>Text in der Island zeigen</b><p class="hint-text">Ist gerade kein Textfeld aktiv, erscheint dein Diktat zum Kopieren in der Island. Funktioniert nicht überall, z. B. nicht zuverlässig in Chrome-basierten Apps.</p></div>
        <label class="switch"><input type="checkbox" id="set-copy"/><i></i></label></div>
      <div class="setting-row"><div><b>Audio speichern</b><p class="hint-text">Die letzten 200 Aufnahmen zum Nachhören im Verlauf.</p></div>
        <label class="switch"><input type="checkbox" id="set-audio"/><i></i></label></div>
      <div class="setting-row"><div><b>Datenordner</b><p class="hint-text">Verlauf, Wörterbuch, Einstellungen und Logs.</p></div>
        <button class="btn" id="set-folder"><span class="ic i-folder-open"></span>Öffnen</button></div>
    </div>
    <p class="about hint-text">Murmel · <span id="set-engine"></span><br>
      Whisper läuft mit faster-whisper · Parakeet TDT 0.6b v3 von <a href="https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3" target="_blank">NVIDIA</a> (<a href="https://creativecommons.org/licenses/by/4.0/" target="_blank">CC-BY 4.0</a>, als GGUF verkleinert) · läuft mit <a href="https://github.com/mudler/parakeet.cpp" target="_blank">parakeet.cpp</a> (MIT)</p>`;

  bind('#set-name', 'change', (e) => ({ user_name: e.target.value.trim() }));
  bind('#set-live', 'change', (e) => ({ dictation_live_text: e.target.checked }));
  bind('#set-live-mode', 'change', (e) => ({ dictation_live_mode: e.target.value }));
  bind('#set-tap', 'change', (e) => ({ tap_for_hands_free: e.target.checked }));
  bind('#set-sounds', 'change', (e) => ({ sounds: e.target.checked }));
  bind('#set-duck', 'change', (e) => ({ duck_audio: e.target.checked }));
  bind('#set-lang', 'change', (e) => ({ language: e.target.value }));
  bind('#set-mic', 'change', (e) => ({ mic_device: e.target.value === '' ? null : Number(e.target.value) }));
  bind('#set-model', 'change', (e) => ({ model: e.target.value }), () => (localModelInUse() ? 'Modell wird geladen – das kann beim ersten Mal etwas dauern.' : 'Gespeichert. Das Modell lädt, sobald es gebraucht wird.'));
  bind('#set-unload', 'change', (e) => ({ model_idle_unload_min: Number(e.target.value) }));
  bind('#set-device', 'change', (e) => ({ device: e.target.value }), () => (localModelInUse() ? 'Modell wird neu geladen …' : 'Gespeichert'));
  bind('#set-clip', 'change', (e) => ({ restore_clipboard: e.target.checked }));
  bind('#set-copy', 'change', (e) => ({ copy_fallback: e.target.checked }));
  bind('#set-audio', 'change', (e) => ({ keep_audio: e.target.checked }));
  bind('#set-hotkey-preset', 'change', (e) => ({ hotkey: e.target.value }));
  root.querySelector('#set-beam').addEventListener('click', async (e) => {
    const b = e.target.closest('[data-beam]');
    if (b) { await save({ beam_size: Number(b.dataset.beam) }); render(); }
  });
  root.querySelector('#set-stt').addEventListener('click', (e) => {
    const b = e.target.closest('[data-stt]');
    if (b) chooseStt(b.dataset.stt);
  });
  root.querySelector('#key-edit').addEventListener('click', () => editKey(false));
  root.querySelector('#key-remove').addEventListener('click', removeKey);
  root.querySelector('#set-hotkey-record').addEventListener('click', () => recordHotkey('hotkey', 'Neue Diktier-Taste'));
  root.querySelector('#set-session-record').addEventListener('click', () => recordHotkey('session_hotkey', 'Neue Sitzungs-Taste'));
  root.querySelector('#set-session-clear').addEventListener('click', async () => {
    if (await save({ session_hotkey: '' })) { ctx.toast('Sitzungs-Taste entfernt'); render(); }
  });
  root.querySelector('#set-autostart').addEventListener('change', async (e) => {
    e.target.checked = await window.murmel.setAutostart(e.target.checked);
  });
  root.querySelector('#set-folder').addEventListener('click', () => window.murmel.openDataDir());
  root.querySelector('#acc-edit').addEventListener('click', editProfile);
  root.querySelector('#acc-pw').addEventListener('click', changePassword);
  root.querySelector('#acc-logout').addEventListener('click', () => ctx.logout());
  root.querySelector('#acc-delete').addEventListener('click', deleteAccount);
}

async function chooseStt(engine) {
  if (engine === ctx.settings.stt_engine) return;
  if (engine === 'elevenlabs' && !keyStored) { editKey(true); return; }
  if (await save({ stt_engine: engine })) {
    ctx.toast(engine === 'local' ? 'Diktate laufen wieder auf diesem PC' : 'Diktate laufen jetzt über ElevenLabs');
    render();
  }
}

/** Asks for the user's own key. The engine checks and stores it; the page never gets it back. */
function editKey(thenSwitch) {
  let open = true;
  const { el, close } = ctx.modal(`
    <h3>Dein ElevenLabs-Schlüssel</h3>
    <p class="hint-text">Murmel bringt keinen Schlüssel mit, du brauchst einen eigenen: Öffne <a href="${KEY_URL}" target="_blank">elevenlabs.io → API Keys</a>, erstelle einen Schlüssel mit dem Recht „Speech to Text“ und füge ihn hier ein.${thenSwitch ? ' Danach laufen deine Diktate über ElevenLabs.' : ''}</p>
    <form id="key-form"><div class="field top-gap"><label for="key-value">API-Schlüssel</label>
      <input class="input" id="key-value" type="password" autocomplete="off" spellcheck="false" maxlength="200"/></div>
    <p class="hint-text top-gap">Er wird verschlüsselt auf diesem PC gespeichert und gilt nur für deinen Account. Beim Speichern prüft Murmel ihn kurz bei ElevenLabs, ohne Ton zu senden.</p>
    <div class="modal-actions"><button type="button" class="btn btn-ghost" data-close>Abbrechen</button><button type="submit" class="btn btn-light" id="key-save">Prüfen und speichern</button></div></form>`, { onClose: () => { open = false; } });
  el.querySelector('#key-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const button = el.querySelector('#key-save');
    button.disabled = true;
    const key = el.querySelector('#key-value').value;
    try {
      const { warning } = await ctx.call('elevenlabs_key_check', { key });
      if (!open) return; // cancelled during the check: nothing is stored
      close(); // from here on there is nothing left to cancel
      await ctx.call('elevenlabs_key_save', { key });
      keyStored = true;
      if (thenSwitch) await ctx.saveSettings({ stt_engine: 'elevenlabs' });
      ctx.toast(warning || (thenSwitch ? 'Schlüssel gespeichert, Diktate laufen jetzt über ElevenLabs' : 'Schlüssel gespeichert'), Boolean(warning));
      render();
    } catch (err) {
      if (!button.isConnected) render(); // it failed after the dialog was gone
      button.disabled = false;
      ctx.toast(err.message, true);
    }
  });
}

async function removeKey() {
  if (!await ctx.confirm('ElevenLabs-Schlüssel entfernen?', 'Deine Diktate laufen danach auf diesem PC. Bei ElevenLabs selbst bleibt der Schlüssel gültig, bis du ihn dort löschst.', 'Entfernen')) return;
  try {
    await ctx.saveSettings({ stt_engine: 'local' });
    await ctx.call('elevenlabs_key_remove');
    keyStored = false;
    ctx.toast('Schlüssel entfernt');
  } catch (err) {
    ctx.toast(err.message, true);
  }
  render();
}

function renderStt() {
  const cloud = ctx.settings.stt_engine === 'elevenlabs';
  const text = (sel, value) => { root.querySelector(sel).textContent = value; };
  text('#set-where', cloud
    ? 'Der Ton deiner Diktate und die Begriffe aus deinem Wörterbuch gehen zur Erkennung an ElevenLabs. Alles andere bleibt auf diesem PC.'
    : 'Alles läuft auf deinem PC, ohne Cloud und ohne Kosten.');
  root.querySelectorAll('#set-stt button').forEach((b) => {
    b.classList.toggle('active', b.dataset.stt === ctx.settings.stt_engine);
    b.setAttribute('aria-pressed', String(b.dataset.stt === ctx.settings.stt_engine));
  });
  text('#stt-hint', cloud
    ? 'Dein Ton geht beim Sprechen an ElevenLabs, dazu die Begriffe aus deinem Wörterbuch. Das braucht Internet und kostet dein Guthaben dort: laut Preisliste 0,22 $ je Stunde Ton, mit Begriffen im Wörterbuch 0,05 $ mehr (Stand Dezember 2026). Dafür liegt kein Sprachmodell im Speicher. Fällt ElevenLabs aus, erkennt dieser PC das Diktat. Notizen und Importe laufen immer auf diesem PC.'
    : 'Kostenlos und ohne Internet, das Sprachmodell belegt dafür Speicher und Grafikkarte. ElevenLabs entlastet den PC und ist je nach Rechner schneller. Dafür gehen dein Ton und die Begriffe aus deinem Wörterbuch ins Internet, und jede Stunde kostet Guthaben (laut Preisliste 0,22 $, mit Begriffen im Wörterbuch 0,05 $ mehr, Stand Dezember 2026). Notizen und Importe laufen immer auf diesem PC.');
  root.querySelector('#key-hint').innerHTML = keyStored
    ? 'Hinterlegt und verschlüsselt gespeichert, nur für deinen Account.'
    : `Nur für ElevenLabs nötig. Du brauchst einen eigenen Schlüssel mit dem Recht „Speech to Text“: <a href="${KEY_URL}" target="_blank">bei ElevenLabs erstellen</a>.`;
  text('#key-edit-label', keyStored ? 'Ändern' : 'Eingeben');
  root.querySelector('#key-remove').hidden = !keyStored;
  root.querySelector('#local-note').hidden = !cloud;
  root.querySelector('#set-unload').disabled = cloud;
  text('#unload-hint', cloud
    ? 'Mit ElevenLabs entlädt Murmel das Modell immer 2 Minuten nach der letzten Nutzung. Deine Auswahl gilt wieder, wenn du auf diesem PC diktierst.'
    : 'Gibt Arbeits- und Grafikspeicher frei, wenn du eine Weile nicht diktierst. Beim nächsten Diktat lädt es neu, während du schon sprichst.');
}

function renderAccount() {
  const a = ctx.account;
  if (!a) return;
  root.querySelector('#acc-avatar').textContent = initials(a.name);
  root.querySelector('#acc-name').textContent = a.name;
  root.querySelector('#acc-email').textContent = `${a.email} · seit ${new Date(a.created_at * 1000).toLocaleDateString('de-DE')}`;
}

function editProfile() {
  const a = ctx.account;
  const { el, close } = ctx.modal(`
    <h3>Profil bearbeiten</h3>
    <div class="field"><label for="ap-name">Name</label><input class="input" id="ap-name" maxlength="40" value="${escapeHtml(a.name)}"/></div>
    <div class="field top-gap"><label for="ap-mail">E-Mail</label><input class="input" id="ap-mail" type="email" maxlength="120" value="${escapeHtml(a.email)}"/></div>
    <div class="modal-actions"><button class="btn btn-ghost" data-close>Abbrechen</button><button class="btn btn-light" id="ap-save">Speichern</button></div>`);
  el.querySelector('#ap-save').addEventListener('click', async () => {
    try {
      await ctx.call('account_update', { name: el.querySelector('#ap-name').value, email: el.querySelector('#ap-mail').value });
      close();
      setTimeout(renderAccount, 50);
      ctx.toast('Profil gespeichert');
    } catch (err) {
      ctx.toast(err.message, true);
    }
  });
}

function changePassword() {
  const { el, close } = ctx.modal(`
    <h3>Passwort ändern</h3>
    <div class="field"><label for="pw-old">Aktuelles Passwort</label><input class="input" id="pw-old" type="password" autocomplete="current-password"/></div>
    <div class="field top-gap"><label for="pw-new">Neues Passwort</label><input class="input" id="pw-new" type="password" autocomplete="new-password" minlength="6"/></div>
    <div class="modal-actions"><button class="btn btn-ghost" data-close>Abbrechen</button><button class="btn btn-light" id="pw-save">Ändern</button></div>`);
  el.querySelector('#pw-save').addEventListener('click', async () => {
    try {
      await ctx.call('account_password', { old: el.querySelector('#pw-old').value, new: el.querySelector('#pw-new').value });
      close();
      ctx.toast('Passwort geändert');
    } catch (err) {
      ctx.toast(err.message, true);
    }
  });
}

function deleteAccount() {
  const { el, close } = ctx.modal(`
    <h3>Account endgültig löschen?</h3>
    <p class="hint-text">Alle Daten von <b>${escapeHtml(ctx.account.name)}</b> werden von diesem PC entfernt. Das kann nicht rückgängig gemacht werden.</p>
    <div class="field top-gap"><label for="del-pw">Passwort zur Bestätigung</label><input class="input" id="del-pw" type="password" autocomplete="current-password"/></div>
    <div class="modal-actions"><button class="btn btn-ghost" data-close>Abbrechen</button><button class="btn btn-danger" id="del-go">Endgültig löschen</button></div>`);
  el.querySelector('#del-go').addEventListener('click', async () => {
    try {
      await ctx.call('account_delete', { password: el.querySelector('#del-pw').value });
      close();
    } catch (err) {
      ctx.toast(err.message, true);
    }
  });
}

export async function show() {
  render();
  renderAccount();
  try {
    keyStored = (await ctx.call('elevenlabs_status')).stored;
    renderStt();
  } catch (err) {
    ctx.toast(err.message, true);
  }
  root.querySelector('#set-autostart').checked = await window.murmel.getAutostart();
  try {
    const mics = await ctx.call('microphones');
    const current = ctx.settings.mic_device;
    root.querySelector('#set-mic').innerHTML = ['<option value="">Systemstandard</option>',
      ...mics.map((m) => `<option value="${m.id}" ${m.id === current ? 'selected' : ''}>${escapeHtml(m.name)}</option>`)].join('');
  } catch (err) {
    ctx.toast(err.message, true);
  }
}

export function onEngineState(msg) {
  const el = root?.querySelector('#set-engine');
  if (el) el.textContent = msg.detail || msg.state;
}

const localModelInUse = () => ctx.settings.stt_engine === 'local';

function bind(sel, event, toPatch, notice) {
  root.querySelector(sel).addEventListener(event, async (e) => {
    if (await save(toPatch(e))) {
      if (notice) ctx.toast(notice());
      render();
    }
  });
}

async function save(patch) {
  try {
    await ctx.saveSettings(patch);
    return true;
  } catch (err) {
    ctx.toast(err.message, true);
    render();
    return false;
  }
}

function render() {
  const s = ctx.settings;
  root.querySelector('#set-name').value = s.user_name;
  root.querySelector('#set-hotkey-label').textContent = hotkeyLabel(s.hotkey);
  root.querySelector('#set-session-label').textContent = s.session_hotkey ? hotkeyLabel(s.session_hotkey) : 'aus';
  const presets = HOTKEY_PRESETS.includes(s.hotkey) ? HOTKEY_PRESETS : [...HOTKEY_PRESETS, s.hotkey];
  root.querySelector('#set-hotkey-preset').innerHTML = presets
    .map((h) => `<option value="${escapeHtml(h)}" ${h === s.hotkey ? 'selected' : ''}>${escapeHtml(hotkeyLabel(h))}</option>`).join('');
  root.querySelector('#set-live').checked = s.dictation_live_text;
  // the engine treats any other stored value as the preview
  root.querySelector('#set-live-mode').value = (s.dictation_live_mode ?? 'type') === 'type' ? 'type' : 'overlay';
  root.querySelector('#set-live-mode').disabled = !s.dictation_live_text;
  root.querySelector('#set-tap').checked = s.tap_for_hands_free;
  root.querySelector('#set-sounds').checked = s.sounds;
  root.querySelector('#set-duck').checked = s.duck_audio;
  root.querySelector('#set-lang').value = s.language;
  root.querySelector('#set-model').value = s.model;
  root.querySelector('#set-device').value = s.device;
  renderStt();
  root.querySelector('#set-unload').value = String(s.model_idle_unload_min);
  root.querySelector('#set-clip').checked = s.restore_clipboard;
  root.querySelector('#set-copy').checked = s.copy_fallback;
  root.querySelector('#set-audio').checked = s.keep_audio;
  root.querySelectorAll('#set-beam button').forEach((b) => b.classList.toggle('active', Number(b.dataset.beam) === s.beam_size));
  onEngineState(ctx.engine);
}

/** Captures a key combo in the page and saves it to the given setting. The current hotkey itself is swallowed by the engine. */
function recordHotkey(settingKey, title) {
  const { el, close } = ctx.modal(`
    <h3>${escapeHtml(title)}</h3>
    <p class="hint-text">Drücke die gewünschte Taste oder Kombination (z. B. Strg + Win). Loslassen übernimmt sie.</p>
    <div class="hotkey-capture"><span class="kbd" id="cap">…</span></div>
    <div class="modal-actions"><button class="btn btn-ghost" data-close>Abbrechen</button></div>`,
  { onClose: () => window.removeEventListener('keydown', down, true) });
  const held = new Set();
  let combo = [];
  const name = (e) => BROWSER_KEY_NAMES[e.key] || e.key.toLowerCase();
  function down(e) {
    if (e.key === 'Escape') return;
    e.preventDefault();
    held.add(name(e));
    combo = [...held].sort((a, b) => (MODIFIERS.indexOf(a) + 1 || 9) - (MODIFIERS.indexOf(b) + 1 || 9));
    el.querySelector('#cap').textContent = hotkeyLabel(combo.join('+'));
  }
  async function up(e) {
    e.preventDefault();
    window.removeEventListener('keyup', up, true);
    window.removeEventListener('keydown', down, true);
    if (!combo.length) { close(); return; }
    const picked = combo.join('+');
    if (await save({ [settingKey]: picked })) ctx.toast(`Neue Taste: ${hotkeyLabel(picked)}`);
    close();
    render();
  }
  window.addEventListener('keydown', down, true);
  window.addEventListener('keyup', up, true);
}
