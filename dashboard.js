// Live dashboard: the 3D viewer plus a panel showing what the agent is doing and thinking.
// Plain Node http + Server-Sent Events, no extra dependencies. Open http://localhost:DASHBOARD_PORT.
const http = require('http');

const MAX_HISTORY = 300;

function createDashboard(port, { viewerPort, title }) {
  const history = [];
  const clients = new Set();
  let status = { text: 'Starting...', since: Date.now() };

  function send(res, ev) {
    res.write(`data: ${JSON.stringify(ev)}\n\n`);
  }

  function push(type, data) {
    const ev = { type, time: Date.now(), ...data };
    if (type === 'status') status = { text: data.text, since: ev.time };
    history.push(ev);
    if (history.length > MAX_HISTORY) history.shift();
    for (const res of clients) send(res, ev);
  }

  const server = http.createServer((req, res) => {
    if (req.url === '/events') {
      res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache', Connection: 'keep-alive' });
      for (const ev of history) send(res, ev);
      send(res, { type: 'status', time: status.since, text: status.text, replay: true });
      clients.add(res);
      req.on('close', () => clients.delete(res));
      return;
    }
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end(page(viewerPort, title));
  });
  server.on('error', (err) => console.error(`[dashboard] Could not start: ${err.message}`));
  server.listen(port);

  return { push, close: () => server.close() };
}

function page(viewerPort, title) {
  const viewer = viewerPort > 0
    ? `<iframe src="http://localhost:${viewerPort}" title="Bot view"></iframe>`
    : '<div class="noview">Viewer disabled (VIEWER_PORT=0)</div>';
  return `<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent dashboard</title>
<style>
  :root { --bg:#111418; --panel:#181c22; --line:#2a3039; --text:#e6e9ee; --dim:#8b95a3;
          --think:#b9a7ff; --act:#7cc4ff; --ok:#7ee0a1; --err:#ff8a80; --ev:#ffcc66; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:14px/1.45 system-ui, sans-serif;
         display:grid; grid-template-columns: minmax(0,3fr) minmax(320px,2fr); height:100vh; }
  @media (max-width: 900px) { body { grid-template-columns: 1fr; grid-template-rows: 50vh 50vh; } }
  iframe, .noview { width:100%; height:100%; border:0; background:#000; }
  .noview { display:grid; place-items:center; color:var(--dim); }
  aside { display:flex; flex-direction:column; min-height:0; border-left:1px solid var(--line); background:var(--panel); }
  header { padding:12px 16px; border-bottom:1px solid var(--line); }
  header h1 { margin:0 0 6px; font-size:15px; font-weight:600; }
  #status { font-size:16px; font-weight:600; }
  #status .t { color:var(--dim); font-weight:400; margin-left:6px; font-variant-numeric:tabular-nums; }
  #status.thinking { color:var(--think); } #status.acting { color:var(--act); }
  #status.stuck .t { color:var(--err); }
  #feed { overflow-y:auto; padding:8px 16px 24px; flex:1; }
  .ev { padding:6px 0; border-bottom:1px solid var(--line); white-space:pre-wrap; word-break:break-word; }
  .ev .h { font-size:12px; color:var(--dim); }
  .thought { color:var(--think); font-style:italic; }
  .action { color:var(--act); } .result { color:var(--ok); } .error { color:var(--err); }
  .event { color:var(--ev); font-weight:600; } .progress { color:var(--dim); }
  .summary { color:var(--text); background:#20262e; padding:8px; border-radius:6px; margin-top:6px; }
  label { font-size:12px; color:var(--dim); }
</style></head>
<body>
${viewer}
<aside>
  <header>
    <h1>${title}</h1>
    <div id="status">Connecting...</div>
    <label><input type="checkbox" id="follow" checked> auto-scroll</label>
  </header>
  <div id="feed"></div>
</aside>
<script>
  const feed = document.getElementById('feed');
  const statusEl = document.getElementById('status');
  const follow = document.getElementById('follow');
  let status = { text: '', since: Date.now() };
  const fmtTime = (t) => new Date(t).toLocaleTimeString();
  function renderStatus() {
    const s = Math.round((Date.now() - status.since) / 1000);
    statusEl.className = /thinking/i.test(status.text) ? 'thinking' : /running/i.test(status.text) ? 'acting' : '';
    if (s > 90 && statusEl.className) statusEl.classList.add('stuck');
    statusEl.innerHTML = '';
    statusEl.append(status.text);
    const t = document.createElement('span'); t.className = 't'; t.textContent = s + 's';
    statusEl.append(t);
  }
  setInterval(renderStatus, 1000);
  const labels = { thought: 'thinking', action: 'action', result: 'result', error: 'error', event: 'EVENT', progress: 'progress', summary: 'run summary', info: 'info' };
  function add(ev) {
    if (ev.type === 'status') { status = { text: ev.text, since: ev.time }; renderStatus(); return; }
    const div = document.createElement('div');
    div.className = 'ev ' + ev.type;
    const h = document.createElement('div'); h.className = 'h';
    h.textContent = fmtTime(ev.time) + (ev.step ? '  step ' + ev.step : '') + '  ' + (labels[ev.type] || ev.type);
    const body = document.createElement('div');
    body.className = ev.type === 'summary' ? 'summary' : '';
    body.textContent = ev.text;
    div.append(h, body);
    feed.append(div);
    if (follow.checked) feed.scrollTop = feed.scrollHeight;
  }
  function connect() {
    feed.innerHTML = '';
    const es = new EventSource('/events');
    es.onmessage = (m) => add(JSON.parse(m.data));
    es.onerror = () => { status = { text: 'Disconnected (run finished?)', since: Date.now() }; renderStatus(); };
  }
  connect();
</script>
</body></html>`;
}

module.exports = { createDashboard };
