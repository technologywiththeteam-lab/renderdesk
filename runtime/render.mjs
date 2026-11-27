// Colab variant: env-driven Chrome + ANGLE backend, prints the real GPU string.
// usage: CHROME=/usr/bin/google-chrome ANGLE=gl-egl node render_colab.mjs --frames 0,60,120 --spp 4 [--w 720 --h 1280]
import puppeteer from 'puppeteer-core';
import fs from 'node:fs';

const A = process.argv.slice(2);
const opt = (n, d) => { const i = A.indexOf('--' + n); return i >= 0 ? +A[i + 1] : d; };
const W = opt('w', 720), H = opt('h', 1280), SPP = opt('spp', 4), FPS = opt('fps', 24);
const LISTi = A.indexOf('--frames');
const FRAMES = LISTi >= 0 ? A[LISTi + 1].split(',').map(Number) : [0, 60, 120];
const CHROME = process.env.CHROME || '/usr/bin/google-chrome';
const ANGLE = process.env.ANGLE || '';
const OUTDIR = process.env.OUTDIR || '/content/reel/frames';
fs.mkdirSync(OUTDIR, { recursive: true });

const args = ['--no-sandbox', '--disable-dev-shm-usage', '--enable-gpu', '--ignore-gpu-blocklist',
  '--enable-webgl', '--disable-gpu-watchdog', '--disable-renderer-backgrounding',
  '--disable-background-timer-throttling', `--window-size=${W},${H}`, '--force-device-scale-factor=1'];
if (ANGLE) args.push(`--use-angle=${ANGLE}`);
if (process.env.HIPERF === '1') args.push('--force-high-performance-gpu');
if (ANGLE === 'swiftshader') args.push('--enable-unsafe-swiftshader');

const browser = await puppeteer.launch({
  executablePath: CHROME, headless: true, args,
  defaultViewport: { width: W, height: H, deviceScaleFactor: 1 },
  protocolTimeout: 600000,
});
const page = await browser.newPage();
page.on('console', m => { const t = m.text(); if (!/vite|favicon|DevTools/.test(t)) console.log('[page]', t.slice(0, 300)); });
page.on('pageerror', e => console.log('[pageerror]', String(e).slice(0, 500)));
await page.goto(`http://localhost:5216/?w=${W}&h=${H}`, { waitUntil: 'load', timeout: 60000 });
await page.waitForFunction('window.__ready === true', { timeout: 180000 });
if (process.env.DBG_POS) {
  const p = JSON.parse(process.env.DBG_POS), l = JSON.parse(process.env.DBG_LOOK);
  await page.evaluate((p, l) => { window.__camOverride = { pos: p, look: l }; }, p, l);
  console.log('[debug] cam override', p, l);
}
const info = await page.evaluate('window.__info');
console.log('[render] GPU:', info.gpu, '| tris:', info.tris, '| size:', info.w + 'x' + info.h, '| angle:', ANGLE || 'default');

const times = [];
for (const f of FRAMES) {
  const t0 = Date.now();
  const b64 = await page.evaluate((T, spp) => window.__renderFrame(T, spp), f / FPS, SPP);
  fs.writeFileSync(`${OUTDIR}/f_${String(f).padStart(4, '0')}.rgba`, Buffer.from(b64, 'base64'));
  const ms = Date.now() - t0;
  times.push(ms);
  console.log(`[frame] ${f} ${ms}ms`);
}
console.log('[render] avg ms/frame:', Math.round(times.reduce((a, b) => a + b, 0) / times.length));
await browser.close();
process.exit(0);
