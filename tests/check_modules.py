# -*- coding: utf-8 -*-
"""各模块自检（不需要显卡、不需要模型）：

- 六个模块都能 import；
- rewrite：词首的「地/得」不再被当成助词；
- refprep._repair：只截短超过 0.20s 的停顿，短停顿原样保留；
- engine：拼接参数签名 assembly_sig / assembly_stale 的兼容行为。

跑法：python tools/check_modules.py
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
APP = ROOT if os.path.isfile(os.path.join(ROOT, 'server.py')) else os.path.join(ROOT, 'audiobook_tool')
sys.path.insert(0, APP)
os.chdir(APP)
import numpy as np  # noqa: E402

for m in ('config', 'pronounce', 'profiles', 'refprep', 'postproc', 'rewrite', 'engine'):
    __import__(m)
print('import OK')

# ---- rewrite：词首的「地」不再被判成助词
import rewrite  # noqa: E402
assert rewrite._classify('地理', 'n', '地') == 'exc'
assert rewrite._classify('地方', 'n', '地') == 'exc'
assert rewrite._classify('慢慢地', 'uv', '地') == 'pos'
assert rewrite._classify('土地', 'n', '地') == 'exc'
assert rewrite._classify('得到', 'v', '得') == 'exc'
assert rewrite._classify('跑得', 'ud', '得') == 'pos'
assert rewrite._classify('跑得快', 'v', '得') == 'skip'   # 多字词中间的「得」保持原行为：不动
t0 = time.time()
items = rewrite.analyze('我很喜欢地理课，老师慢慢地讲，学生觉得有趣。我们去了银行和重庆，还在地图上找了地方。')
print('rewrite.analyze:', len(items), 'items', f'{time.time() - t0:.1f}s')
for it in items[:8]:
    print('  ', it['kind'], it['word'], '→', it['suggest'], '|', it['reason'])
assert not any(it['kind'] == 'pos' and it['word'][0] == '地' for it in items), '地首词误判仍在'

# ---- engine：拼接参数变了才需要重拼；旧版只记 speech_rate 的书退回只比语速
import engine  # noqa: E402
import config  # noqa: E402
sig = engine.assembly_sig()
assert sig == engine.assembly_sig(), '设置没变，签名不应变'
kept = (config.SPEECH_RATE, config.SEG_SILENCE_SEC)
try:
    config.SEG_SILENCE_SEC = (config.SEG_SILENCE_SEC or 0) + 0.1
    assert engine.assembly_sig() != sig, '静音变了签名必须变'
finally:
    config.SPEECH_RATE, config.SEG_SILENCE_SEC = kept
assert not engine.assembly_stale({'status': 'done', 'config': {'asm_sig': sig}})
assert engine.assembly_stale({'status': 'done', 'config': {'asm_sig': 'deadbeef'}})
assert not engine.assembly_stale({'status': 'done', 'config': {}}), '没记语速的旧书无从比较，不强行重拼'
old_rate = (config.SPEECH_RATE or 1.0) + 0.1
assert engine.assembly_stale({'status': 'done', 'config': {'speech_rate': old_rate}}), '旧版书语速不同应重拼'
assert not engine.assembly_stale({'status': 'done', 'config': {'speech_rate': config.SPEECH_RATE}})

# ---- refprep._repair：只截短超过 0.20s 的停顿，短停顿原样保留
import refprep  # noqa: E402
SR = refprep.SR
rng = np.random.default_rng(0)


def burst(sec):
    return (rng.standard_normal(int(sec * SR)) * 0.5).astype(np.float32)


def gap(sec):
    return np.zeros(int(sec * SR), np.float32)


w = np.concatenate([gap(0.5), burst(0.8), gap(0.10), burst(0.8), gap(0.30),
                    burst(0.8), gap(0.60), burst(0.8), gap(0.5)])
out = refprep._repair(w, SR)
cut = (len(w) - len(out)) / SR
print(f'_repair: {len(w) / SR:.2f}s → {len(out) / SR:.2f}s，截掉 {cut:.2f}s')
assert 1.15 < cut < 1.60, cut            # 首尾空白≈0.87s + 停顿 (0.30-0.20)+(0.60-0.20)=0.50s
assert len(out) <= refprep.MAX_OUT_SEC * SR

# 太短的停顿不应被拉长：三段紧挨着（无停顿）的语音，处理后不应变长
w2 = np.concatenate([gap(0.3), burst(1.5), gap(0.03), burst(1.5), gap(0.3)])
out2 = refprep._repair(w2, SR)
print(f'_repair 短停顿: {len(w2) / SR:.2f}s → {len(out2) / SR:.2f}s')
assert len(out2) <= len(w2)

r = refprep.analyze(w, SR, '一二三四五六七八九十')
print('analyze:', {k: r[k] for k in ('total_sec', 'speech_sec', 'long_pauses', 'max_gap')})
print('judge:', len(refprep.judge(r)), '条提示')
print('ALL OK')
