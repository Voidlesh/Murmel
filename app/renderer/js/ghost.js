// Renders the live dictation text next to the text cursor and reports its size, so main.js can fit the window to it.
const MAX_CHARS = 400; // long dictations show their end, the start is already behind the cursor in spirit
const LINE_HEIGHT = 1.3; // matches ghost.css

const ghost = document.getElementById('ghost');
const textEl = document.getElementById('ghost-text');
const tailEl = document.getElementById('ghost-tail');

function clip(text, tail) {
  const total = text.length + tail.length;
  if (total <= MAX_CHARS) return [text, tail];
  const drop = total - MAX_CHARS;
  if (drop >= text.length) return ['', `…${tail.slice(drop - text.length)}`];
  return [`…${text.slice(drop)}`, tail];
}

window.murmel.onGhostText((msg) => {
  if (!msg) return;
  const [text, tail] = clip(msg.text || '', msg.tail || '');
  textEl.textContent = text;
  tailEl.textContent = text && tail ? ` ${tail}` : tail;
  ghost.style.fontSize = `${msg.fontSize}px`;
  ghost.style.maxWidth = `${msg.maxWidth}px`;
  requestAnimationFrame(() => {
    const box = ghost.getBoundingClientRect();
    window.murmel.ghostSize({
      width: Math.ceil(box.width) + 2, height: Math.ceil(box.height) + 2, lineHeight: msg.fontSize * LINE_HEIGHT,
    });
  });
});
