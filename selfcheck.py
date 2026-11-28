# -*- coding: utf-8 -*-
"""
安装自检：确认路径、依赖、CUDA 都能用。setup.ps1 会调用它。
退出码 0 = 全部通过；非 0 = 有未通过项（逐条打印 MISS/!! 提示）。
"""
import os
import sys

PKG = os.path.dirname(os.path.abspath(__file__))
# 两种布局都支持：仓库布局（代码就在本目录）与发行包布局（代码在 audiobook_tool\）
for p in (os.path.join(PKG, 'audiobook_tool'), PKG):
    sys.path.insert(0, p)

bad = 0

try:
    import config
except Exception as e:                                   # noqa: BLE001
    print(f'  MISS 无法导入 config: {e}')
    sys.exit(1)

print('  --- 路径解析 ---')
# 分三类，别把「本来就该自己下」的东西算成包坏了：
#   必需   : 缺了就是发行包不完整
#   MODEL_DIR        : TTS 权重 4.3 GB，不进 GitHub，要双击「下载模型.bat」
#   DEFAULT_REF_AUDIO: 示例参考音频，有版权不随包分发，用户上传自己的音色即可
REQUIRED_PATHS = ('CAMPPLUS_ONNX', 'FFMPEG', 'FFPROBE')
OPTIONAL_PATHS = {
    'MODEL_DIR': '需要下载：双击「下载模型.bat」（默认 1.7B，约 4.3 GB）',
    'DEFAULT_REF_AUDIO': '示例音频，可选；上传一段 5~10 秒自己的人声即可',
}
model_ready = True
for k in REQUIRED_PATHS + tuple(OPTIONAL_PATHS):
    v = getattr(config, k, '')
    ok = bool(v) and os.path.exists(v)
    if k in OPTIONAL_PATHS:
        print(f"  {'OK  ' if ok else 'TODO'} {k:<18} {v if v else '（未设置）'}")
        if not ok:
            print(f'       {OPTIONAL_PATHS[k]}')
            if k == 'MODEL_DIR':
                model_ready = False
        continue
    bad += 0 if ok else 1
    print(f"  {'OK  ' if ok else 'MISS'} {k:<18} {v}")
print(f'  （包根 PACKAGE_ROOT = {config.PACKAGE_ROOT}）')

print('  --- 运行环境 ---')
try:
    import torch
    cuda = torch.cuda.is_available()
    extra = f'  {torch.cuda.get_device_name(0)}' if cuda else ''
    print(f"  {'OK  ' if cuda else '!!  '} torch {torch.__version__}  cuda={cuda}{extra}")
    if not cuda:
        bad += 1
        print('       需要 NVIDIA 显卡 + 对应驱动；CPU 也能跑但会非常慢')
except Exception as e:                                   # noqa: BLE001
    bad += 1
    print(f'  MISS torch: {e}')

for m in ('torchaudio', 'transformers', 'librosa', 'soundfile',
          'onnxruntime', 'qwen_tts', 'modelscope',
          'fastapi', 'uvicorn', 'pypinyin', 'jieba'):     # Web 服务 + 多音字建议
    # 注：gradio 已弃用（旧界面归档为 _legacy_gradio.py），2026-10-14 由打包 Bot 移出本清单
    try:
        mod = __import__(m)
        ver = getattr(mod, '__version__', '')
        print(f'  OK   import {m} {ver}')
    except Exception as e:                               # noqa: BLE001
        bad += 1
        print(f'  MISS import {m}: {e}')

print('  --- 程序模块 ---')
for m in ('engine', 'profiles', 'pronounce', 'refprep', 'postproc', 'rewrite'):
    try:
        __import__(m)
        print(f'  OK   import {m}')
    except Exception as e:                               # noqa: BLE001
        bad += 1
        print(f'  MISS import {m}: {e}')

print('  --- 关键依赖版本约束 ---')
try:
    import transformers
    want = '4.57.3'
    ok = transformers.__version__ == want
    print(f"  {'OK  ' if ok else 'WARN'} transformers={transformers.__version__} (应为 {want}，"
          f"qwen_tts 0.1.1 强依赖)")
    if not ok:
        print('       装错版本会导致 qwen_tts 调用失败')
except Exception:                                        # noqa: BLE001
    pass

if bad:
    print(f'\n自检结果: {bad} 项未通过（见上面 MISS / !! / WARN）')
else:
    print('\n自检结果: 包本身完整，依赖与 CUDA 都正常')
    if not model_ready:
        print('  还差一步：双击「下载模型.bat」下载 TTS 权重（约 4.3 GB），下完就能生成。')
sys.exit(1 if bad else 0)
