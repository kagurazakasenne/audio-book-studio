// 前端静态检查（不需要启动服务，装了 Node 就能跑）：
//   1) app.js 语法；2) JS 用到的 id 在 index.html 里都有；
//   3) 没有已删除接口/旧按钮的残留；4) JS 调用的 /api/ 接口服务端都有路由。
// 跑法：node tools/check_frontend.js
const fs = require('fs');
const path = require('path');
const flat = fs.existsSync(path.join(__dirname, '..', 'server.py'));
const APP = flat ? path.join(__dirname, '..') : path.join(__dirname, '..', 'audiobook_tool');
const js = fs.readFileSync(path.join(APP, 'static', 'app.js'), 'utf8');
const html = fs.readFileSync(path.join(APP, 'static', 'index.html'), 'utf8');
const css = fs.readFileSync(path.join(APP, 'static', 'app.css'), 'utf8');
const srv = fs.readFileSync(path.join(APP, 'server.py'), 'utf8');
let bad = 0;

try { new Function(js); console.log('ok   app.js 语法正确'); }
catch (e) { console.log('FAIL app.js 语法:', e.message); bad++; }

// JS 里的 id 必须在 HTML 里存在（JS 自己用模板字符串生成的除外）
const htmlIds = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]));
for (const m of js.matchAll(/\bid="([A-Za-z][\w-]*)"/g)) htmlIds.add(m[1]);
const used = new Set([...js.matchAll(/['"`]#([A-Za-z][\w-]*)['"`]/g)].map(m => m[1]));
const missing = [...used].filter(id => !htmlIds.has(id) && !/^(set|rng)-/.test(id));
console.log(missing.length ? `FAIL JS 用到但 HTML 没有的 id: ${missing.join(', ')}` : `ok   JS 引用的 ${used.size} 个 id 在 HTML 里都存在`);
if (missing.length) bad++;

for (const s of ['/api/open-output', '/api/files', '/api/voices', '/api/ref-report', 'open-output', '浏览器浏览', '打开输出目录', 'sim_min']) {
  if (js.includes(s) || html.includes(s)) { console.log('FAIL 残留:', s); bad++; }
}
console.log('ok   没有已删除接口/旧按钮的残留');

const routes = new Set([...srv.matchAll(/@app\.(?:get|post)\('([^']+)'/g)].map(m => m[1]));
const calls = new Set([...js.matchAll(/['"`](\/api\/[a-z-]+)(?:\?|['"`])/g)].map(m => m[1]));
const orphan = [...calls].filter(c => !routes.has(c));
console.log(orphan.length ? `FAIL 前端调用了不存在的接口: ${orphan.join(', ')}` : `ok   前端调用的 ${calls.size} 个接口服务端都有`);
if (orphan.length) bad++;

// HTML 里带链接的按钮/链接，要么是 # 锚点，要么是存在的路由
for (const m of html.matchAll(/href="(\/[^"#]+)"/g)) {
  const href = m[1].split('?')[0];
  if (href.startsWith('/static/')) continue;
  if (!routes.has(href) && href !== '/') { console.log('FAIL HTML 链接指向不存在的路径:', href); bad++; }
}
// CSS/JS 的版本号要一致（改了文件记得一起改，用户浏览器才会刷新）
const v = re => (html.match(re) || [])[1];
if (v(/app\.css\?v=(\w+)/) !== v(/app\.js\?v=(\w+)/)) { console.log('FAIL app.css 与 app.js 的 ?v= 不一致'); bad++; }

const cssClasses = new Set([...css.matchAll(/\.([a-zA-Z][\w-]*)/g)].map(m => m[1]));
const usedClasses = new Set();
for (const src of [html, js]) {
  for (const m of src.matchAll(/class="([^"]+)"/g)) m[1].split(/\s+/).forEach(c => c && !c.includes('$') && usedClasses.add(c));
  for (const m of src.matchAll(/class="([^"]*\$\{[^"]*)"/g)) m[1].replace(/\$\{[^}]*\}/g, ' ').split(/\s+/).forEach(c => c && usedClasses.add(c));
  for (const m of src.matchAll(/classList\.(?:add|toggle|remove)\('([^']+)'/g)) usedClasses.add(m[1]);
}
const noCss = [...usedClasses].filter(c => !cssClasses.has(c));
console.log(`  （提示）用到但没有样式规则的 class: ${noCss.join(', ') || '无'}`);
console.log(bad ? `FAIL ×${bad}` : 'ALL OK');
process.exit(bad ? 1 : 0);
