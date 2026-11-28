# -*- coding: utf-8 -*-
"""对运行中的服务做接口回归：页面、首屏数据、试听（Range）、路径安全、同源校验、词表往返。

除了在 output 下建一个临时目录（测完即删）和把设置原值回写一遍之外，不改任何数据。

跑法（服务要先启动）：
    python tools/check_api.py                 # 默认 http://127.0.0.1:7899
    python tools/check_api.py http://127.0.0.1:7860
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get('AUDIOBOOK_TEST_URL', 'http://127.0.0.1:7899')).rstrip('/')
ok = fail = 0


def req(path, method='GET', body=None, headers=None, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    h = {'Content-Type': 'application/json'}
    h.update(headers or {})
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            payload = resp.read()
            return resp.status, dict(resp.headers), (payload if raw else _j(payload))
    except urllib.error.HTTPError as e:
        payload = e.read()
        return e.code, dict(e.headers), (payload if raw else _j(payload))


def _j(b):
    try:
        return json.loads(b.decode('utf-8'))
    except ValueError:
        return b[:200]


def check(name, cond, detail=''):
    global ok, fail
    if cond:
        ok += 1
        print(f'  ok   {name}')
    else:
        fail += 1
        print(f'  FAIL {name}  {detail}')


for _ in range(60):
    try:
        urllib.request.urlopen(BASE + '/api/status', timeout=2).read()
        break
    except Exception:
        time.sleep(1)
else:
    sys.exit('服务没有启动：' + BASE)

# ── 页面与首屏
s, h, html = req('/', raw=True)
check('GET / 200', s == 200)
check('首页引用带版本号的 app.js', b'app.js?v=' in html, html[:120])
check('首页 no-store', 'no-store' in h.get('cache-control', ''))
s, h, b = req('/api/bootstrap')
check('GET /api/bootstrap', s == 200 and all(k in b for k in ('books', 'settings', 'profiles', 'voices', 'job', 'files')))
out = b['output_dir']
settings = b['settings']
check('settings 有 groups/meta/gpu', all(k in settings for k in ('groups', 'meta', 'gpu', 'values', 'defaults')))
check('每项 meta 都有 label/help/impact', all(
    {'label', 'help', 'impact', 'group'} <= set(m) for m in settings['meta'].values()))
print('   groups:', [g['name'] for g in settings['groups']], '· gpu:', settings['gpu']['note'])

# ── 书库与试听
s, _, bb = req('/api/books')
check('GET /api/books', s == 200 and isinstance(bb.get('books'), list))
books = bb['books']
if books:
    b0 = books[0]
    check('book 行有 dirname/voice_label/asm_stale', all(k in b0 for k in ('dirname', 'voice_label', 'asm_stale', 'full_mp3')))
    s, _, ba = req('/api/book-audios?dir=' + urllib.parse.quote(b0['dirname']))
    check('GET /api/book-audios 200', s == 200, ba)
    if s == 200 and ba['items']:
        rel = ba['items'][0]['rel']
        print('   试听列表:', len(ba['items']), '项，首项', ba['items'][0]['label'], f"{ba['items'][0]['size'] / 1048576:.1f}MB")
        s, h, data = req('/api/audio?path=' + urllib.parse.quote(rel), headers={'Range': 'bytes=0-1023'}, raw=True)
        check('Range 请求返回 206', s == 206, (s, h.get('content-range')))
        check('Content-Range 正确', (h.get('content-range') or '').startswith('bytes 0-1023/'), h.get('content-range'))
        check('Content-Length=1024', h.get('content-length') == '1024', h.get('content-length'))
        s, h, data = req('/api/audio?path=' + urllib.parse.quote(rel), raw=True)
        check('无 Range 返回 200 且 Accept-Ranges', s == 200 and h.get('accept-ranges') == 'bytes', h.get('accept-ranges'))
        check('inline 而不是附件下载', 'inline' in h.get('content-disposition', ''), h.get('content-disposition'))
    else:
        print('   （书库里第一本书还没有音频，跳过 Range 测试）')
    print('   书库:', [(x['dirname'], x['status'], f"{x['done']}/{x['total']}") for x in books][:6])

# ── 路径安全
s, _, _ = req('/api/audio?path=' + urllib.parse.quote('../config.py'))
check('audio 不能越出 output', s in (403, 404), s)
if books:
    s, _, _ = req('/api/audio?path=' + urllib.parse.quote(books[0]['dirname'] + '/task_state.json'))
    check('audio 只允许音频扩展名', s == 404, s)
s, _, _ = req('/api/book-audios?dir=..')
check('book-audios 不能指向书库根/上级', s in (400, 403), s)
s, _, _ = req('/api/parse?file=../server.py')
check('parse 不能读 input 之外的文件', s in (403, 404), s)
s, _, _ = req('/api/ref-audio?path=' + urllib.parse.quote(os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'win.ini')))
check('ref-audio 只允许 reference_audio 目录', s == 404, s)

# ── 同源校验
origin = urllib.parse.urlparse(BASE)
s, _, _ = req('/api/settings', headers={'Origin': 'http://evil.example:1'})
check('跨源 Origin 读接口被拒', s == 403, s)
s, _, _ = req('/api/stop', 'POST', {}, headers={'Origin': 'http://evil.example'})
check('跨源 POST 被拒', s == 403, s)
s, _, b = req('/api/stop', 'POST', {}, headers={'Origin': BASE})
check('同源 POST 放行', s == 200 and b.get('ok'), (s, b))
s, _, _ = req('/api/settings', headers={'Host': 'evil.example:' + str(origin.port or 80)})
check('非本机 Host 被拒（防 DNS 重绑定）', s == 403, s)
s, _, _ = req('/api/settings', headers={'Host': 'localhost:' + str(origin.port or 80)})
check('localhost Host 放行', s == 200, s)
s, _, _ = req('/static/app.js', raw=True)
check('静态资源仍可读', s == 200)

# ── 删除校验（用临时目录，不碰真实的书）
tmp = os.path.join(out, '_zz_selftest_delete')
os.makedirs(tmp, exist_ok=True)
with open(os.path.join(tmp, 'x.txt'), 'w') as f:
    f.write('x')
s, _, _ = req('/api/delete-book', 'POST', {'dir': tmp, 'dirname': 'wrong-name'})
check('目录名不一致拒绝删除', s == 400, s)
check('拒绝后目录仍在', os.path.isdir(tmp))
s, _, _ = req('/api/delete-book', 'POST', {'dir': out})
check('不能删书库根', s in (400, 403), s)
s, _, b = req('/api/delete-book', 'POST', {'dir': '_zz_selftest_delete', 'dirname': '_zz_selftest_delete'})
if s == 500 and 'WinError 5' in str(b):
    # 程序放在受系统保护的目录（如系统程序目录）时，系统会拒绝删除，与代码无关
    print('   SKIP 目录名一致可删（当前目录受系统保护，无法删除；属环境问题）')
elif s == 200 and not os.path.exists(tmp):
    check('目录名一致可删', True)
else:
    check('目录名一致可删', False, (s, b))

# ── 多音字：导出 → 导入 往返
s, h, txt = req('/api/polyphone/export', raw=True)
check('导出 TXT', s == 200 and txt.startswith('# 多音字词表'.encode()), txt[:60])
check('导出带 attachment 文件名', 'attachment' in h.get('content-disposition', ''))
if s == 200:
    _, _, back = req('/api/polyphone/import', 'POST', {'text': txt.decode('utf-8')})
    _, _, cur = req('/api/polyphone')
    check('导出的文本能原样解析回来', back.get('count') == len(cur['entries']) + len(cur['protect']),
          (back.get('count'), len(cur['entries']) + len(cur['protect'])))
    print('   词表: 规则', len(cur['entries']), '例外', len(cur['protect']))
s, _, js = req('/api/polyphone/export?fmt=json')
check('导出 JSON', s == 200 and 'entries' in js and 'protect' in js)
s, _, t = req('/api/polyphone/test', 'POST', {'text': '重庆的银行在地图上。'})
check('试替换', t.get('ok') and 'result' in t, t)

# ── 音色配置 / 设置（原值回写，不改变任何参数）
s, _, p = req('/api/profiles')
check('GET /api/profiles', s == 200 and 'profiles' in p)
check('音色配置不含绝对路径', s == 200 and all('ref_audio' not in x for x in p['profiles']))
print('   音色配置:', [(x['name'], x['mode_label'], x['ref_audio_exists']) for x in p['profiles']])
s, _, b = req('/api/settings', 'POST', settings['values'])
check('POST /api/settings 原值回写', s == 200 and b.get('ok'), (s, b))
s, _, _ = req('/api/settings', 'POST', {'temperature': 99})
check('越界参数被拒', s == 400, s)
s, _, _ = req('/api/settings', 'POST', {'infer_dtype': 'int8'})
check('非法下拉值被拒', s == 400, s)

# ── 试听（只测校验与静态部分；真合成需要显卡，手动点界面验证）
s, _, _ = req('/api/preview', 'POST', {'text': ''})
check('试听：空句子被拒', s == 400, s)
s, _, _ = req('/api/preview', 'POST', {'text': '字' * 200})
check('试听：超过 150 字被拒', s == 400, s)
s, _, _ = req('/api/preview/audio?name=' + urllib.parse.quote('../server.py'))
check('试听音频不能越界', s == 404, s)

# ── 已删除的接口不应再存在
for gone in ('/api/open-output', '/api/files', '/api/voices', '/api/ref-report', '/api/polyphone/scan', '/files'):
    s, _, _ = req(gone)
    check(f'{gone} 已删除', s == 404, s)

print(f'\n通过 {ok} · 失败 {fail}')
sys.exit(1 if fail else 0)
