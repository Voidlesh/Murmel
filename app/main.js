const { app, BrowserWindow, Tray, Menu, ipcMain, screen, nativeImage, shell, clipboard, dialog, powerSaveBlocker } = require('electron');
const { spawn } = require('child_process');
const net = require('net');
const path = require('path');
const fs = require('fs');

const ROOT = path.resolve(__dirname, '..');
const ENGINE_PORT = 47821;
const OVERLAY_SIZES = {
  horizontal: { width: 420, height: 260 }, // room for the copy panel above the pill
  vertical: { width: 240, height: 420 }, // room for the pill plus the tooltip beside it
};
const OVERLAY_EDGE_GAP = 2; // pill sits ~16px from the screen edge like the reference
const DOCKS = ['bottom', 'top', 'left', 'right'];
const ICON_PATH = path.join(__dirname, 'assets', 'icon.png');
const MINUTE_MS = 60 * 1000;
const DOCK_LABELS = { bottom: 'Unten', top: 'Oben', left: 'Links', right: 'Rechts' };
const ISLAND_HIDE_OPTIONS = [
  { label: 'Für 30 Minuten ausblenden', ms: 30 * MINUTE_MS },
  { label: 'Für 2 Stunden ausblenden', ms: 120 * MINUTE_MS },
  { label: 'Bis ich sie wieder einblende', ms: 0 },
];

let mainWindow = null;
let mainPage = null; // page to open when the window is created or has finished loading
let mainPlace = null; // size and position of the destroyed window, so it comes back where it was
let launchQueryUsed = false;
let overlayWindow = null;
let tray = null;
let engineProc = null;
let engineRestarts = [];
const ENGINE_RESTART_DELAY_MS = 2000;
const ENGINE_RESTART_WINDOW_MS = 10 * 60 * 1000;
const ENGINE_MAX_RESTARTS = 3; // more crashes in ten minutes means something is broken for good
let quitting = false;
let dock = 'bottom';

// keep Electron's cache out of the engine's data folder (%APPDATA%/Murmel holds the accounts)
app.setPath('userData', path.join(app.getPath('appData'), 'Murmel', 'ui'));

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', (_e, argv) => {
    if (!runCommands(argv)) showMain();
  });
  app.whenReady().then(start);
}

function portOpen(port) {
  return new Promise((resolve) => {
    const sock = net.connect({ port, host: '127.0.0.1' });
    sock.once('connect', () => { sock.destroy(); resolve(true); });
    sock.once('error', () => resolve(false));
  });
}

// the installed app ships the engine as a PyInstaller bundle; in dev mode it runs from the project venv
function engineCommand() {
  if (app.isPackaged) {
    const exe = path.join(process.resourcesPath, 'engine', 'murmel-engine.exe');
    return { command: exe, args: [], cwd: path.dirname(exe) };
  }
  return { command: path.join(ROOT, '.venv', 'Scripts', 'pythonw.exe'), args: ['-m', 'engine'], cwd: ROOT };
}

async function startEngine() {
  if (await portOpen(ENGINE_PORT)) return; // engine already running (dev mode)
  const { command, args, cwd } = engineCommand();
  if (!fs.existsSync(command)) {
    console.error('Engine fehlt:', command);
    return;
  }
  engineProc = spawn(command, args, { cwd, windowsHide: true, stdio: 'ignore' });
  engineProc.on('exit', (code) => {
    engineProc = null;
    setSessionPowerBlock(false); // a dead engine records nothing, so Windows may sleep again
    if (quitting) return;
    console.error('Engine beendet mit Code', code);
    // bring the engine back so the app keeps working; a cut-off session shows up as "Unterbrochen"
    const now = Date.now();
    engineRestarts = engineRestarts.filter((t) => now - t < ENGINE_RESTART_WINDOW_MS);
    if (engineRestarts.length < ENGINE_MAX_RESTARTS) {
      engineRestarts.push(now);
      setTimeout(() => { if (!quitting) startEngine(); }, ENGINE_RESTART_DELAY_MS);
    }
  });
}

// ---- closed (hidden) windows are destroyed after a while, so they cost no memory ----
const WINDOW_KEEP_MS = 5 * 60 * 1000;
let openDialogs = 0;

const placeOf = (win) => ({ bounds: win.getNormalBounds(), maximized: win.isMaximized() });

// the remembered bounds; only the size if the monitor they were on is gone
function restoredBounds(place) {
  if (!place) return {};
  const b = place.bounds;
  const onScreen = screen.getAllDisplays().some(({ workArea: a }) => (
    b.x < a.x + a.width && b.x + b.width > a.x && b.y < a.y + a.height && b.y + b.height > a.y));
  return onScreen ? b : { width: b.width, height: b.height };
}

// The renderer answers through window.murmelIdle() whether closing it now would lose anything.
// A busy window is asked again later; so is every window while a notes session records.
function destroyWhenIdle(win, remember) {
  let timer = null;
  let round = 0; // a show or a new hide makes an answer that is still on its way obsolete
  const cancel = () => { round += 1; clearTimeout(timer); };
  const schedule = () => { cancel(); timer = setTimeout(check, WINDOW_KEEP_MS); };
  const hidden = () => !win.isDestroyed() && !win.isVisible();
  async function check() {
    if (!hidden()) return;
    const mine = round;
    const blocked = () => powerBlockId !== null || openDialogs > 0;
    const answer = blocked() ? null : await win.webContents.executeJavaScript('window.murmelIdle?.()').catch(() => null);
    if (mine !== round || !hidden()) return;
    if (!answer?.idle || blocked()) { schedule(); return; }
    remember(answer, placeOf(win));
    win.destroy();
  }
  win.on('hide', schedule);
  win.on('show', cancel);
  win.on('closed', cancel);
}

// --page=insights --tab=voice --theme=light open the first window at a specific view
function launchQuery() {
  const query = {};
  if (launchQueryUsed) return query;
  launchQueryUsed = true;
  for (const key of ['page', 'tab', 'theme']) {
    const arg = process.argv.find((a) => a.startsWith(`--${key}=`));
    if (arg) query[key] = arg.slice(key.length + 3);
  }
  return query;
}

// only created when it is needed: a start with --hidden has no main window at all
function createMain() {
  const win = new BrowserWindow({
    width: 1400,
    height: 900,
    ...restoredBounds(mainPlace),
    minWidth: 1040,
    minHeight: 680,
    frame: false,
    backgroundColor: '#161616',
    icon: ICON_PATH,
    show: false,
    webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, sandbox: true },
  });
  mainWindow = win;
  const query = launchQuery();
  if (mainPage) query.page = mainPage;
  mainPage = null;
  win.loadFile(path.join(__dirname, 'renderer', 'index.html'), { query });
  win.webContents.on('did-finish-load', () => {
    if (mainPage) win.webContents.send('app:navigate', mainPage);
    mainPage = null;
  });
  win.on('close', (e) => {
    if (!quitting) { e.preventDefault(); win.hide(); }
  });
  win.on('closed', () => { mainWindow = null; });
  win.on('maximize', () => win.webContents.send('window:maximized', true));
  win.on('unmaximize', () => win.webContents.send('window:maximized', false));
  win.webContents.setWindowOpenHandler(({ url }) => { shell.openExternal(url); return { action: 'deny' }; });
  destroyWhenIdle(win, (answer, place) => { mainPage = answer.page; mainPlace = place; });
  return win;
}

// a new window is shown once it has painted, so there is no white flash
function showWhenReady(win, maximized) {
  win.once('ready-to-show', () => {
    if (maximized) win.maximize();
    win.show();
    win.focus();
  });
}

const dockFile = () => path.join(app.getPath('userData'), 'overlay.json');

function loadDock() {
  try {
    const saved = JSON.parse(fs.readFileSync(dockFile(), 'utf8')).dock;
    if (DOCKS.includes(saved)) dock = saved;
  } catch { /* first start: bottom */ }
}

function saveDock() {
  try { fs.writeFileSync(dockFile(), JSON.stringify({ dock })); } catch (err) { console.error('Dock nicht speicherbar', err); }
}

const overlaySize = () => OVERLAY_SIZES[dock === 'left' || dock === 'right' ? 'vertical' : 'horizontal'];

function placeOverlay() {
  const area = screen.getPrimaryDisplay().workArea;
  const size = overlaySize();
  const centerX = Math.round(area.x + (area.width - size.width) / 2);
  const centerY = Math.round(area.y + (area.height - size.height) / 2);
  const origin = {
    bottom: { x: centerX, y: area.y + area.height - size.height - OVERLAY_EDGE_GAP },
    top: { x: centerX, y: area.y + OVERLAY_EDGE_GAP },
    left: { x: area.x + OVERLAY_EDGE_GAP, y: centerY },
    right: { x: area.x + area.width - size.width - OVERLAY_EDGE_GAP, y: centerY },
  }[dock];
  overlayWindow.setBounds({ ...origin, ...size });
}

function createOverlay() {
  loadDock();
  overlayWindow = new BrowserWindow({
    ...overlaySize(),
    frame: false,
    transparent: true,
    resizable: false,
    movable: false,
    focusable: false,
    skipTaskbar: true,
    hasShadow: false,
    alwaysOnTop: true,
    show: false,
    webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, sandbox: true },
  });
  overlayWindow.setAlwaysOnTop(true, 'screen-saver');
  overlayWindow.setIgnoreMouseEvents(true, { forward: true });
  overlayWindow.loadFile(path.join(__dirname, 'renderer', 'overlay.html'));
  overlayWindow.once('ready-to-show', () => { placeOverlay(); overlayWindow.showInactive(); });
  screen.on('display-metrics-changed', placeOverlay);
  screen.on('display-added', placeOverlay);
  screen.on('display-removed', placeOverlay);
}

// ---- live text at the text cursor while dictating (the ghost window) ----
const GHOST_KEEP_MS = 60 * 1000; // a hidden ghost window is closed after this, so it costs no memory between dictations
const GHOST_MIN_WIDTH = 240;
const GHOST_MAX_WIDTH = 640;
const GHOST_EDGE_GAP = 8;
let ghostWindow = null;
let ghostTarget = null; // caret and work area in DIP for the text shown right now
let ghostPending = null; // the newest text, sent once the window has loaded
let ghostCloseTimer = null;

const clamp = (value, min, max) => Math.min(max, Math.max(min, value));

function createGhost() {
  ghostWindow = new BrowserWindow({
    width: 10,
    height: 10,
    frame: false,
    transparent: true,
    resizable: false,
    movable: false,
    focusable: false, // never take the focus away from the field the text goes into
    skipTaskbar: true,
    hasShadow: false,
    alwaysOnTop: true,
    show: false,
    webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, sandbox: true },
  });
  ghostWindow.setAlwaysOnTop(true, 'screen-saver');
  ghostWindow.setIgnoreMouseEvents(true);
  ghostWindow.loadFile(path.join(__dirname, 'renderer', 'ghost.html'));
  ghostWindow.webContents.on('did-finish-load', sendGhostText);
  ghostWindow.on('closed', () => { ghostWindow = null; });
}

function sendGhostText() {
  if (!ghostWindow || ghostWindow.webContents.isLoading() || !ghostPending) return;
  ghostWindow.webContents.send('ghost:text', ghostPending);
  ghostPending = null;
}

// the engine reports the caret in physical screen pixels; Electron places windows in DIP
function caretToDip([x, y, width, height]) {
  const rect = { x, y, width, height };
  return process.platform === 'win32' ? screen.screenToDipRect(null, rect) : rect;
}

const validAnchor = (anchor) => Array.isArray(anchor) && anchor.length === 4 && anchor.every(Number.isFinite);

function updateGhost(payload) {
  const text = String(payload?.text || '');
  const tail = String(payload?.tail || '');
  if (!payload || !validAnchor(payload.anchor) || !(text || tail)) { hideGhost(); return; }
  clearTimeout(ghostCloseTimer);
  if (!ghostWindow) createGhost();
  const caret = caretToDip(payload.anchor);
  const area = screen.getDisplayNearestPoint({ x: Math.round(caret.x), y: Math.round(caret.y) }).workArea;
  ghostTarget = { caret, area };
  ghostPending = {
    text,
    tail,
    fontSize: clamp(Math.round(caret.height * 0.75), 12, 28), // about the size of the text around the caret
    maxWidth: clamp(Math.round(area.x + area.width - caret.x - GHOST_EDGE_GAP), GHOST_MIN_WIDTH, GHOST_MAX_WIDTH),
  };
  sendGhostText();
}

// the ghost renderer measured its text: the window takes exactly that size, starting right after the caret
function placeGhost(size) {
  if (!ghostWindow || !ghostTarget) return;
  const { caret, area } = ghostTarget;
  const width = clamp(Math.ceil(Number(size?.width) || 0), 1, GHOST_MAX_WIDTH + 8);
  const height = clamp(Math.ceil(Number(size?.height) || 0), 1, area.height);
  const lineHeight = Number(size?.lineHeight) || caret.height;
  let x = Math.round(caret.x + caret.width + 1);
  let y = Math.round(caret.y + (caret.height - lineHeight) / 2); // first line on the caret's line
  x = clamp(x, area.x, area.x + area.width - width);
  if (y + height > area.y + area.height) y = Math.round(caret.y - height - 2); // no room below: grow upward
  y = clamp(y, area.y, area.y + area.height - height);
  ghostWindow.setBounds({ x, y, width, height });
  if (!ghostWindow.isVisible()) ghostWindow.showInactive();
}

function hideGhost() {
  ghostTarget = null;
  ghostPending = null;
  if (!ghostWindow) return;
  if (ghostWindow.isVisible()) ghostWindow.hide();
  clearTimeout(ghostCloseTimer);
  ghostCloseTimer = setTimeout(() => { if (ghostWindow && !ghostTarget) ghostWindow.destroy(); }, GHOST_KEEP_MS);
}

function createTray() {
  tray = new Tray(nativeImage.createFromPath(ICON_PATH).resize({ width: 16, height: 16 }));
  tray.setToolTip('Murmel');
  refreshTrayMenu();
  tray.on('click', () => showMain());
}

// ---- island visibility: hide for a while or until it is shown again ----
let islandTimer = null;

const islandVisible = () => Boolean(overlayWindow?.isVisible());

function setIslandVisible(visible, hideMs = 0) {
  clearTimeout(islandTimer);
  islandTimer = null;
  if (visible) {
    overlayWindow?.showInactive();
  } else {
    overlayWindow?.hide();
    if (hideMs) islandTimer = setTimeout(() => setIslandVisible(true), hideMs);
  }
  refreshTrayMenu();
}

function setDock(target) {
  if (!DOCKS.includes(target)) return;
  dock = target;
  saveDock();
  if (!overlayWindow) return;
  placeOverlay();
  overlayWindow.webContents.send('overlay:dock', dock);
  refreshTrayMenu();
}

// the island's actions run in the overlay renderer, so the menu only forwards the name
const overlayAction = (name) => overlayWindow?.webContents.send('overlay:action', name);

function openMain(page) {
  if (!app.isReady()) return;
  // a window that does not exist or is still loading gets the page once it can take it
  if (!mainWindow || mainWindow.webContents.isLoading()) mainPage = page;
  else mainWindow.webContents.send('app:navigate', page);
  showMain();
}

// menu entries shared by the island's right-click menu and the tray menu
function islandMenuItems() {
  const hide = islandVisible()
    ? {
      label: 'Island ausblenden',
      submenu: ISLAND_HIDE_OPTIONS.map(({ label, ms }) => ({ label, click: () => setIslandVisible(false, ms) })),
    }
    : { label: 'Island einblenden', click: () => setIslandVisible(true) };
  const position = {
    label: 'Position',
    submenu: DOCKS.map((target) => ({
      label: DOCK_LABELS[target], type: 'radio', checked: dock === target, click: () => setDock(target),
    })),
  };
  return [hide, position];
}

function islandContextMenu() {
  return Menu.buildFromTemplate([
    { label: 'Diktat starten / stoppen', click: () => overlayAction('toggle') },
    { label: 'Notizen-Aufnahme starten / öffnen', click: () => overlayAction('notes') },
    { type: 'separator' },
    ...islandMenuItems(),
    { type: 'separator' },
    { label: 'Einstellungen öffnen', click: () => openMain('settings') },
    { label: 'Murmel öffnen', click: () => showMain() },
  ]);
}

function trayMenuTemplate() {
  return [
    { label: 'Murmel öffnen', click: () => showMain() },
    { label: 'Einstellungen', click: () => openMain('settings') },
    { type: 'separator' },
    ...islandMenuItems(),
    { type: 'separator' },
    {
      label: 'Mit Windows starten',
      type: 'checkbox',
      checked: autostartEnabled(),
      click: (item) => setAutostart(item.checked),
    },
    { type: 'separator' },
    { label: 'Beenden', click: () => { quitting = true; app.quit(); } },
  ];
}

function refreshTrayMenu() {
  tray?.setContextMenu(Menu.buildFromTemplate(trayMenuTemplate()));
}

// unpackaged electron.exe needs the app folder, otherwise it would open the default Electron app
const launchArgs = (extra) => [...(app.isPackaged ? [] : [app.getAppPath()]), ...extra];

function autostartEnabled() {
  return app.getLoginItemSettings({ args: launchArgs(['--hidden']) }).openAtLogin;
}

function setAutostart(enabled) {
  // same args as the write, or Windows reports it as off
  app.setLoginItemSettings({ openAtLogin: Boolean(enabled), args: launchArgs(['--hidden']) });
  refreshTrayMenu();
  return autostartEnabled();
}

// taskbar jump list (right-click on the taskbar icon); labels are static, so each one is a command
function setJumpList() {
  const task = (title, args) => ({
    program: process.execPath,
    arguments: launchArgs(args).map((arg) => `"${arg}"`).join(' '),
    iconPath: process.execPath,
    iconIndex: 0,
    title,
  });
  app.setUserTasks([
    task('Diktat starten / stoppen', ['--toggle']),
    task('Notizen-Aufnahme starten', ['--notes']),
    task('Island einblenden', ['--show-island']),
    task('Island ausblenden', ['--hide-island']),
    task('Einstellungen', ['--page=settings']),
  ]);
}

const COMMANDS = {
  '--toggle': () => overlayAction('toggle'),
  '--notes': () => overlayAction('notes'),
  '--show-island': () => setIslandVisible(true),
  '--hide-island': () => setIslandVisible(false),
};

// runs command-line flags from a launch, the jump list or a second start; true if any flag was handled
function runCommands(argv) {
  let ran = false;
  for (const arg of argv) {
    if (COMMANDS[arg]) {
      COMMANDS[arg]();
      ran = true;
    } else if (arg.startsWith('--page=')) {
      openMain(arg.slice('--page='.length));
      ran = true;
    }
  }
  return ran;
}

let sessionWindow = null;
let sessionPlace = null;
let sessionPending = null; // session to switch to once the window has loaded

function createSession(id) {
  const win = new BrowserWindow({
    width: 460,
    height: 720,
    ...restoredBounds(sessionPlace),
    minWidth: 380,
    minHeight: 460,
    frame: false,
    backgroundColor: '#161616',
    icon: ICON_PATH,
    show: false,
    webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, sandbox: true },
  });
  sessionWindow = win;
  sessionPending = null;
  win.loadFile(path.join(__dirname, 'renderer', 'session.html'), { query: { session: String(id) } });
  win.webContents.on('did-finish-load', () => {
    if (sessionPending !== null) win.webContents.send('session:open', sessionPending);
    sessionPending = null;
  });
  win.on('close', (e) => {
    if (!quitting) { e.preventDefault(); win.hide(); }
  });
  win.on('closed', () => { sessionWindow = null; });
  win.webContents.setWindowOpenHandler(({ url }) => { shell.openExternal(url); return { action: 'deny' }; });
  destroyWhenIdle(win, (_answer, place) => { sessionPlace = place; });
}

function showSession(id) {
  if (!sessionWindow) {
    createSession(id);
    if (sessionPlace?.maximized) sessionWindow.maximize();
  } else if (sessionWindow.webContents.isLoading()) {
    sessionPending = id;
  } else {
    sessionWindow.webContents.send('session:open', id);
  }
  if (sessionWindow.isMinimized()) sessionWindow.restore();
  sessionWindow.show();
  sessionWindow.focus();
}

function showMain() {
  if (!app.isReady()) return; // start() creates the window itself
  if (!mainWindow) {
    showWhenReady(createMain(), mainPlace?.maximized);
    return;
  }
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

// the warnings of the running session, so a main window created later can still show them
let sessionWarnings = null;

// a running session keeps Windows awake: an online lecture can run an hour without any input
let powerBlockId = null;
function setSessionPowerBlock(on) {
  if (on && powerBlockId === null) powerBlockId = powerSaveBlocker.start('prevent-app-suspension');
  if (!on && powerBlockId !== null) { powerSaveBlocker.stop(powerBlockId); powerBlockId = null; }
  return powerBlockId !== null;
}

// while a dialog is open its window must stay
async function withDialog(open) {
  openDialogs += 1;
  try { return await open(); } finally { openDialogs -= 1; }
}

async function saveTextFile(_e, { defaultName, content, extension }) {
  const filters = extension === 'md'
    ? [{ name: 'Markdown', extensions: ['md'] }]
    : [{ name: 'Text', extensions: ['txt'] }];
  const { canceled, filePath } = await withDialog(() => dialog.showSaveDialog(mainWindow, {
    title: 'Transkript speichern',
    defaultPath: path.join(app.getPath('documents'), String(defaultName || `Transkript.${extension}`)),
    filters,
  }));
  if (canceled || !filePath) return null;
  await fs.promises.writeFile(filePath, String(content), 'utf8');
  return filePath;
}

async function pickAudioFile() {
  const { canceled, filePaths } = await withDialog(() => dialog.showOpenDialog(mainWindow, {
    title: 'Aufnahme importieren',
    properties: ['openFile'],
    filters: [
      { name: 'Audio und Video', extensions: ['wav', 'mp3', 'm4a', 'aac', 'flac', 'ogg', 'opus', 'mkv', 'mp4', 'mov', 'webm'] },
      { name: 'Alle Dateien', extensions: ['*'] },
    ],
  }));
  return canceled ? null : filePaths[0] || null;
}

function registerIpc() {
  ipcMain.handle('session:power', (_e, on) => setSessionPowerBlock(Boolean(on)));
  ipcMain.on('session:set-warnings', (_e, warnings) => { sessionWarnings = warnings; });
  ipcMain.handle('session:get-warnings', () => sessionWarnings);
  ipcMain.handle('file:save-text', saveTextFile);
  ipcMain.handle('file:pick-audio', pickAudioFile);
  ipcMain.handle('file:reveal', (_e, filePath) => shell.showItemInFolder(String(filePath)));
  ipcMain.handle('clipboard:write', (_e, text) => clipboard.writeText(String(text)));
  ipcMain.on('window:minimize', () => mainWindow?.minimize());
  ipcMain.on('window:maximize', () => (mainWindow?.isMaximized() ? mainWindow.unmaximize() : mainWindow?.maximize()));
  ipcMain.on('window:close', () => mainWindow?.hide());
  ipcMain.on('app:show', () => showMain());
  ipcMain.on('session:show', (_e, id) => showSession(Number(id)));
  ipcMain.on('session:close', () => sessionWindow?.hide());
  ipcMain.on('app:quit', () => { quitting = true; app.quit(); });
  ipcMain.on('overlay:interactive', (_e, interactive) => {
    overlayWindow?.setIgnoreMouseEvents(!interactive, { forward: true });
  });
  ipcMain.handle('overlay:get-dock', () => dock);
  ipcMain.handle('overlay:copy', (_e, text) => clipboard.writeText(text));
  // while dragging, the transparent window covers the whole work area so the pill can follow the cursor
  ipcMain.handle('overlay:drag-start', () => {
    overlayWindow?.setBounds(screen.getPrimaryDisplay().workArea);
    overlayWindow?.setIgnoreMouseEvents(false);
  });
  ipcMain.handle('overlay:drop', (_e, target) => {
    if (DOCKS.includes(target)) { dock = target; saveDock(); }
    if (!overlayWindow) return dock;
    placeOverlay();
    overlayWindow.setIgnoreMouseEvents(true, { forward: true });
    overlayWindow.webContents.send('overlay:dock', dock);
    return dock;
  });
  ipcMain.on('overlay:menu', () => islandContextMenu().popup({ window: overlayWindow }));
  ipcMain.on('ghost:update', (_e, payload) => updateGhost(payload));
  ipcMain.on('ghost:size', (_e, size) => placeGhost(size));
  ipcMain.handle('app:get-autostart', autostartEnabled);
  ipcMain.handle('app:set-autostart', (_e, enabled) => setAutostart(enabled));
  ipcMain.handle('app:open-data-dir', () => shell.openPath(path.join(app.getPath('appData'), 'Murmel')));
}

async function start() {
  app.setAppUserModelId('dev.murmel.app');
  registerIpc();
  await startEngine();
  // a second start may already have created the window while the engine was being looked for
  if (!mainWindow && !process.argv.includes('--hidden')) showWhenReady(createMain());
  createOverlay();
  createTray();
  setJumpList();
  overlayWindow.webContents.once('did-finish-load', () => runCommands(process.argv));
}

app.on('before-quit', () => {
  quitting = true;
  // the venv's pythonw.exe is a launcher that spawns the real interpreter, so kill the whole tree
  if (engineProc) spawn('taskkill', ['/pid', String(engineProc.pid), '/T', '/F'], { windowsHide: true });
});
app.on('window-all-closed', () => { /* stay in tray */ });
