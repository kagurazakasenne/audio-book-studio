# -*- coding: utf-8 -*-
"""词表模块（pronounce.py）自检：保存/去重、导出→导入往返、旧格式兼容、替换优先级。

不碰正式词表（STORE 指到临时目录），不需要显卡。跑法：python tools/check_pronounce.py
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
APP = ROOT if os.path.isfile(os.path.join(ROOT, 'server.py')) else os.path.join(ROOT, 'audiobook_tool')
sys.path.insert(0, APP)
os.chdir(APP)
import pronounce  # noqa: E402

tmpdir = tempfile.mkdtemp()
pronounce.STORE = os.path.join(tmpdir, 'polyphones.json')

ents = [
    {'word': '重庆', 'say': '虫庆', 'note': 'chóng，不是 zhòng'},
    {'word': '银行', 'say': '银航', 'enabled': False, 'note': 'hang2'},
    {'word': '地', 'say': '的', 'note': 'de'},
]
prots = [{'word': '地理', 'note': 'dì'}, {'word': '重庆', 'note': '重复的例外应被丢'}]
e2, p2, dropped, added = pronounce.save(ents, prots)
assert dropped == 1, dropped
assert added == len(pronounce.EXCEPTION_PRESETS['地']), (added, len(pronounce.EXCEPTION_PRESETS['地']))
assert not any(p['word'] == '重庆' for p in p2)

# 导出的文本能原样导回
txt = pronounce.export_text(e2, p2)
assert '-银行=银航\t# hang2' in txt, txt.splitlines()[:8]
back = pronounce.parse_all(txt)
assert back['entries'] == e2, (back['entries'], e2)
assert back['protect'] == p2, 'protect roundtrip mismatch'
assert pronounce.export_text(back['entries'], back['protect']) == txt

# 旧格式兼容：带备注 / 无 say 的规则写法 / {词:替换} 的 JSON
old = pronounce.parse_all('重庆=虫庆\n# 注释\n银行\t银航\n银行,银航')
assert old['entries'][0] == {'word': '重庆', 'say': '虫庆', 'enabled': True, 'note': ''}, old
assert len(pronounce.parse_all('{"重庆":"虫庆","银行":"银航"}')['entries']) == 2

# 替换：例外优先于规则，停用的规则不生效
t = pronounce.table(back['entries'])
p = pronounce.protect_set(back['protect'])
out, n = pronounce.apply('我去重庆的银行看地理。', t, p)
assert out == '我去虫庆的银行看地理。' and n == 1, (out, n)
assert pronounce.table_hash(t, p) == pronounce.table_hash(t, p)
assert pronounce.table_hash(t, p) != pronounce.table_hash({}, p)
print('OK', len(e2), '条规则', len(p2), '条例外；去重', dropped, '补例外', added)
