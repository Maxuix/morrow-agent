/** Production bundle smoke for current-file themes and the restore confirmation flow. */
import { spawn } from 'node:child_process';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { setTimeout as wait } from 'node:timers/promises';

const directory = process.argv[2];
const results = [];
let stage = 'startup';
function check(name, passed, detail = '') {
  results.push({name, passed: Boolean(passed), detail});
  console.log((passed ? 'PASS ' : 'FAIL ') + name + (detail ? ' — ' + detail : ''));
  if (!passed) process.exitCode = 1;
}
async function until(probe, name) {
  for (let attempt = 0; attempt < 120; attempt++) {
    const value = await probe();
    if (value) return value;
    await wait(250);
  }
  throw new Error('Timed out waiting for ' + name);
}
const chromePath = process.env.MORROW_CHROME ?? '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const profile = await mkdtemp(join(directory, 'chrome-'));
let chrome, websocket, browserVersion;
let sequence = 0;
const requests = new Map();
const cdp = (method, params = {}) => {
  const id = ++sequence;
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => {
      requests.delete(id);
      reject(new Error('CDP timeout: ' + method));
    }, 10_000);
    requests.set(id, response => {
      clearTimeout(timeout);
      if (response.error) reject(new Error(response.error.message));
      else resolve(response);
    });
    websocket.send(JSON.stringify({id, method, params}));
  });
};

async function start(url) {
  chrome = spawn(chromePath, [
    '--headless=new', '--no-first-run', '--no-default-browser-check',
    '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank',
  ], {stdio: 'ignore'});
  let failure;
  chrome.on('error', error => {failure = error});
  const port = await until(async () => {
    if (failure) throw failure;
    try {
      return (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0];
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
      return null;
    }
  }, 'Chrome debugging port');
  const root = 'http://127.0.0.1:' + port;
  browserVersion = (await (await fetch(root + '/json/version')).json()).Browser;
  const target = (await (await fetch(root + '/json/list')).json()).find(item => item.type === 'page');
  websocket = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    websocket.addEventListener('open', resolve, {once: true});
    websocket.addEventListener('error', reject, {once: true});
  });
  websocket.addEventListener('message', event => {
    const response = JSON.parse(event.data);
    const finish = requests.get(response.id);
    if (finish) {
      requests.delete(response.id);
      finish(response);
    }
  });
  await cdp('Page.enable');
  await cdp('Emulation.setDeviceMetricsOverride', {width: 1280, height: 720, deviceScaleFactor: 1, mobile: false});
  await cdp('Page.navigate', {url});
}

async function evaluate(expression) {
  const response = await cdp('Runtime.evaluate', {expression, returnByValue: true, awaitPromise: true});
  if (response.result.exceptionDetails) throw new Error(JSON.stringify(response.result.exceptionDetails));
  return response.result.result.value;
}
const body = () => evaluate('document.body.innerText');
const click = (selector) => until(() => evaluate('(() => {' +
  'const button = document.querySelector(' + JSON.stringify(selector) + ');' +
  'if (!button?.getClientRects().length || button.matches(":disabled")) return false; button.click(); return true;' +
'})()'), selector);
const clickText = (label, {root} = {}) => until(() => evaluate('(() => {' +
  'const root = ' + (root ? 'document.querySelector(' + JSON.stringify(root) + ')' : 'document') + ';' +
  'const matches = [...(root?.querySelectorAll("button") ?? [])].filter(button => button.getClientRects().length && !button.disabled && button.textContent.trim() === ' + JSON.stringify(label) + ');' +
  'if (matches.length > 1) throw new Error("Ambiguous button: " + ' + JSON.stringify(label) + ');' +
  'matches[0]?.click(); return matches.length === 1;' +
'})()'), label);
const openMore = (root) => until(() => evaluate('(() => {' +
  'const panel = document.querySelector(' + JSON.stringify(root) + ');' +
  'const matches = [...(panel?.querySelectorAll("summary") ?? [])].filter(el => el.getClientRects().length && el.textContent.trim() === "更多操作");' +
  'if (matches.length > 1) throw new Error("Ambiguous summary: 更多操作");' +
  'if (!matches[0]) return false;' +
  'if (!matches[0].closest("details")?.open) matches[0].click();' +
  'return Boolean(matches[0].closest("details")?.open);' +
'})()'), '更多操作');
const changes = '[data-inspector-kind="changes"]';
const file = '[data-inspector-kind="file"]';
const within = {root: changes};
const readyDiff = (name = 'a.py') => until(() => evaluate(
  '(() => {' +
  'const panel = document.querySelector(' + JSON.stringify(changes) + ');' +
  'return Boolean(panel && panel.innerText.includes(' + JSON.stringify(name) + ') && panel.querySelector(".cm-editor, pre, code"));' +
  '})()',
), 'auto-expanded diff for ' + name);
const readyChanges = (name = 'a.py') => until(() => evaluate(
  '!!document.querySelector(' + JSON.stringify(changes + ' input[aria-label^="选择 ' + name + '"]') + ')',
), 'change list checkbox for ' + name);
const text = (label) => until(async () => (await body()).includes(label), label);

let failureStage = null;
try {
  stage = 'fixture-ready';
  const facts = await until(async () => {
    try {
      const data = JSON.parse(await readFile(join(directory, 'facts.json'), 'utf8'));
      return (await fetch(data.url)).ok && data;
    } catch {
      return null;
    }
  }, 'Core fixture');
  stage = 'launch-browser';
  await start(facts.url);
  await until(() => evaluate('!!document.querySelector("textarea[aria-label=消息输入]")'), 'session composer');

  if (facts.multi) {
    stage = 'multi-open-changes';
    await clickText('查看 2 个文件的改动');
    await readyChanges('a.py');
    await readyChanges('b.py');
    await click(changes + ' input[aria-label^="选择 a.py"]');
    stage = 'multi-preview';
    await clickText('预览撤销', {root: changes + ' [aria-label="批量操作栏"]'});
    await text('确认恢复 1 个文件');
    check('multi-file explicit selection previews only a.py', await evaluate(
      'document.activeElement?.textContent === "将恢复 a.py 的内容" && document.activeElement.getBoundingClientRect().top < innerHeight',
    ));
    stage = 'multi-confirm';
    await clickText('确认恢复 1 个文件', within);
    await text('恢复完成');
    const aText = await readFile(facts.files['a.py'], 'utf8');
    const bText = await readFile(facts.files['b.py'], 'utf8');
    check('multi-file confirm restores a.py and leaves b.py untouched', aText.includes('"user"') && bText.includes('"agent"'));
  } else {
    stage = 'single-open-changes';
    await clickText('查看 1 个文件的改动');
    await readyDiff('a.py');
    stage = 'open-current-file';
    await openMore(changes);
    await clickText('打开当前文件', within);
    await until(
      () => evaluate('document.querySelector(' + JSON.stringify(file + ' .cm-content') + ')?.innerText.includes("agent")'),
      'read-only Python source',
    );

    for (const theme of ['light', 'dark']) {
      stage = 'theme-' + theme;
      const colors = await evaluate('(() => {' +
        'document.documentElement.dataset.theme = ' + JSON.stringify(theme) + ';' +
        'const editor = document.querySelector(".cm-editor");' +
        'const style = selector => getComputedStyle(editor.querySelector(selector));' +
        'const luma = value => value.match(/[\\d.]+/g).slice(0, 3).map(Number)' +
        '.map(channel => channel / 255).map(channel => channel <= .04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4)' +
        '.reduce((sum, value, i) => sum + value * [.2126, .7152, .0722][i], 0);' +
        'const contrast = (a, b) => (Math.max(luma(a), luma(b)) + .05) / (Math.min(luma(a), luma(b)) + .05);' +
        'const body = style(".cm-content"), gutter = style(".cm-gutters"), token = style(".cm-line span");' +
        'return { body: contrast(body.color, body.backgroundColor), gutter: contrast(gutter.color, gutter.backgroundColor),' +
        'dark: luma(body.backgroundColor) < .2, syntax: body.color !== token.color };' +
      '})()');
      check(theme + ' file body, gutter and syntax', colors.body >= 4.5 && colors.gutter >= 4.5 &&
        colors.dark === (theme === 'dark') && colors.syntax, JSON.stringify(colors));

      await evaluate('(() => {' +
        'const content = document.querySelector(".cm-content");' +
        'content.focus();' +
        'const keys = navigator.platform.includes("Mac") ? {metaKey:true} : {ctrlKey:true};' +
        'for (const key of ["a", "f"]) content.dispatchEvent(new KeyboardEvent("keydown",{key,...keys,bubbles:true,cancelable:true}));' +
      '})()');
      const search = await until(() => evaluate('!!document.querySelector(".cm-search input[name=search]")'), 'source search panel');
      check(theme + ' source search opens', search);
      await evaluate('(() => {' +
        'const input = document.querySelector(".cm-search input[name=search]");' +
        'input.value = "agent"; input.dispatchEvent(new Event("input", {bubbles:true}));' +
      '})()');
      await until(() => evaluate('!!document.querySelector(".cm-searchMatch")'), 'search highlight');
      check(theme + ' search and selection use visible theme colors', await evaluate('(() => {' +
        'const match = getComputedStyle(document.querySelector(".cm-searchMatch"));' +
        'const content = document.querySelector(".cm-content");' +
        'const selection = document.querySelector(".cm-selectionBackground");' +
        'const color = selection ? getComputedStyle(selection).backgroundColor : getComputedStyle(content,"::selection").backgroundColor;' +
        'const visible = value => !["transparent","rgba(0, 0, 0, 0)"].includes(value);' +
        'return visible(match.backgroundColor) && visible(color) && match.backgroundColor !== color;' +
      '})()'));
      const screenshot = await cdp('Page.captureScreenshot', {format: 'png'});
      await writeFile(join(directory, theme + '-source.png'), Buffer.from(screenshot.result.data, 'base64'));
      await evaluate('document.querySelector(".cm-search button[name=close]")?.click()');
    }

    stage = 'single-preview';
    await click('[role="tab"][aria-label="代码变更"]');
    await clickText('预览撤销', within);
    await text('确认恢复 1 个文件');
    check('preview scrolls to and focuses its heading', await evaluate(
      'document.activeElement?.textContent === "将恢复 a.py 的内容" && document.activeElement.getBoundingClientRect().top < innerHeight',
    ));
    stage = 'discard-preview';
    await click('button[aria-label="关闭代码变更"]');
    check('closing without confirm keeps modified bytes on disk', (await readFile(facts.file, 'utf8')).includes('"agent"'));
    await clickText('查看 1 个文件的改动');
    await readyDiff('a.py');
    check('unsubmitted preview is discarded on reopen', !(await body()).includes('确认恢复 1 个文件'));

    stage = 'confirm-restore';
    await clickText('预览撤销', within);
    await text('确认恢复 1 个文件');
    await clickText('确认恢复 1 个文件', within);
    await text('恢复完成');
    check('explicit confirmation writes the saved bytes', (await readFile(facts.file, 'utf8')).includes('"user"'));
    stage = 'reopen-receipt';
    await click('button[aria-label="关闭代码变更"]');
    await clickText('查看 1 个文件的改动');
    await text('恢复完成');
    check('submitted result is recovered with its task scope', (await body()).includes('操作归属：任务'));
  }
} catch (err) {
  failureStage = stage;
  check('stage-' + stage, false, err instanceof Error ? err.message.slice(0, 240) : 'unexpected error');
} finally {
  websocket?.close();
  chrome?.kill('SIGTERM');
  await rm(profile, { recursive: true, force: true }).catch(() => {});
  await writeFile(join(directory, 'results.json'), JSON.stringify({browserVersion, failureStage, results}, null, 2) + '\n');
}
