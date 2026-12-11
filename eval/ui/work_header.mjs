// Browser regression for the work header's vertical alignment and back action.
// Use an isolated application: node eval/ui/work_header.mjs --base <url> --out <scratch>
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { mkdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
const require = createRequire(import.meta.url);
const puppeteer = require(process.env.ZALE_UI_PUPPETEER || 'puppeteer-core');
const argument = name => process.argv[process.argv.indexOf(`--${name}`) + 1];
assert(process.argv.includes('--base') && process.argv.includes('--out'), '--base and --out are required');
const base = argument('base'), out = argument('out');
await mkdir(out, { recursive: true });
const browser = await puppeteer.launch({
  executablePath: process.env.ZALE_UI_CHROME || 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  headless: true, args: ['--no-first-run', '--disable-gpu'],
});
const results = [];
try {
  const page = await browser.newPage();
  for (const width of [1100, 1440, 390]) {
    await page.setViewport({ width, height: 760 });
    await page.goto(`${base}/#/work`, { waitUntil: 'networkidle0' });
    await page.waitForSelector('#workView .vhead > .v-back', { visible: true });
    const measurement = await page.evaluate(() => {
      const header = document.querySelector('#workView .vhead');
      const button = header.querySelector('.v-back');
      const title = header.querySelector('h1');
      const center = element => {
        const rect = element.getBoundingClientRect();
        return rect.top + rect.height / 2;
      };
      return {
        title: title.textContent, titleCenter: center(title),
        buttonCenter: center(button), textCenter: center(button.querySelector('span')),
        iconCenter: center(button.querySelector('svg')),
      };
    });
    await page.screenshot({ path: path.join(out, `header-${width}.png`) });
    results.push({ width, ...measurement });
    await writeFile(path.join(out, 'alignment.json'), JSON.stringify(results, null, 2));
    assert.equal(measurement.title, '工作项');
    for (const name of ['buttonCenter', 'textCenter', 'iconCenter']) {
      assert(Math.abs(measurement[name] - measurement.titleCenter) <= 1,
        `${width}px: ${name} differs from title by ${measurement[name] - measurement.titleCenter}px`);
    }
    await page.click('#workView .vhead > .v-back');
    await page.waitForFunction(() => document.body.dataset.view !== 'work');
  }
  console.log(JSON.stringify({ passed: true, results }));
} finally {
  await browser.close();
}
