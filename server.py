# -*- coding: utf-8 -*-
r"""
有声书生成工具 - Web 后端（FastAPI）

跑法:
    python server.py                                    # http://127.0.0.1:7860
    python server.py --port 8080
    python server.py --host 0.0.0.0

前端是 static/ 下的自写页面（无框架）。这里只做三件事：
  1) 生成任务（一次只跑一个，可停止、可续跑）；
  2) 书库 / 音色配置 / 多音字词表 / 设置的读写；
  3) 生成结果的试听（Range 请求，可拖动进度条）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
import os
import shutil
import sys
import threading
import time
import traceback
from functools import lru_cache
from urllib.parse import quote, urlparse

WORKING = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, WORKING)

from fastapi import FastAPI, File, HTTPException, UploadFile               # noqa: E402
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response  # noqa: E402
from fastapi.staticfiles import StaticFiles                              # noqa: E402

import config                                                     # noqa: E402
import ebook                                                      # noqa: E402
import engine                                                     # noqa: E402
import profiles                                                   # noqa: E402
import pronounce                                                  # noqa: E402
import rewrite                                                    # noqa: E402

STATIC_DIR = os.path.join(WORKING, 'static')
BOOK_EXT = ('.epub', '.mobi', '.azw3', '.azw', '.txt')
AUDIO_EXT = ('.mp3', '.wav', '.flac', '.m4a', '.ogg', '.opus')
REF_ROOT = os.path.dirname(os.path.abspath(config.DEFAULT_REF_AUDIO))
LOOPBACK = ('127.0.0.1', '::1', 'localhost')


# ══════════════════════════════════════════════════════════════════
#  路径安全：所有"按参数取文件"的接口都必须经过这里
# ══════════════════════════════════════════════════════════════════
def _inside(path, root):
    """path（解析符号链接后）是否落在 root 里面。"""
    try:
        real = os.path.normcase(os.path.realpath(path))
        base = os.path.normcase(os.path.realpath(root))
        return os.path.commonpath([real, base]) == base
    except (ValueError, OSError):            # 跨盘等没有公共前缀
        return False


def _under_root(p, root, what):
    """把参数解析成 root 内的绝对路径；不在 root 内直接 403，缺参数 400。"""
    p = (p or '').strip()
    if not p:
        raise HTTPException(400, f'缺少参数：{what}')
    cand = os.path.abspath(p if os.path.isabs(p) else os.path.join(root, p))
    if not _inside(cand, root) or os.path.normcase(cand) == os.path.normcase(os.path.realpath(root)):
        raise HTTPException(403, f'{what}不在允许的目录内')
    return cand


def _output_path(p):
    """书库（output 目录）内的路径：可以传绝对路径，也可以只传书目录名。"""
    return _under_root(p, config.OUTPUT_BASE, '路径')


def _input_path(name):
    return _under_root(os.path.basename((name or '').strip()), config.INPUT_DIR, '文件')


# ══════════════════════════════════════════════════════════════════
#  任务管理（一次只跑一个）
# ══════════════════════════════════════════════════════════════════
class Job:
    def __init__(self):
        self.thread: threading.Thread | None = None
        self.stop = threading.Event()
        self._log: list[str] = []
        self._lock = threading.Lock()
        self.seq = 0
        self.state = 'idle'          # idle | running | done | error | stopped
        self.message = ''
        self.book = ''
        self.book_dir = ''           # 当前/最近一次任务对应的书目录（试听用）
        self.chapter = 0
        self.chapter_total = 0
        self.seg_done = 0
        self.seg_total = 0
        self.audio_sec = 0.0
        self.started_at = 0.0

    def log(self, s):
        with self._lock:
            for line in str(s).splitlines() or ['']:
                self._log.append(line)
                self.seq += 1

    def tail(self, since=0):
        with self._lock:
            return self._log[max(0, since):], self.seq

    def running(self):
        return bool(self.thread and self.thread.is_alive())

    def snapshot(self, since=0):
        log, seq = self.tail(since)
        return {
            'state': self.state,
            'message': self.message,
            'book': self.book,
            'book_dir': self.book_dir,
            'chapter': self.chapter,
            'chapter_total': self.chapter_total,
            'seg_done': self.seg_done,
            'seg_total': self.seg_total,
            'audio_sec': self.audio_sec,
            'running': self.running(),
            'elapsed': (time.time() - self.started_at) if self.started_at else 0.0,
            'seq': seq,
            'log': log,
        }

    def start(self, target, args):
        if self.running():
            raise HTTPException(409, '已有任务在运行，请先停止')
        self.stop = threading.Event()
        with self._lock:
            self._log = []
        self.seq = 0
        self.state = 'running'
        self.message = ''
        self.book = ''
        self.book_dir = ''
        self.chapter = self.chapter_total = 0
        self.seg_done = self.seg_total = 0
        self.audio_sec = 0.0
        self.started_at = time.time()
        self.thread = threading.Thread(target=target, args=args, daemon=True)
        self.thread.start()


JOB = Job()
_PREVIEW_LOCK = threading.Lock()      # 试听一次只跑一句，避免连点把显存打满


# ══════════════════════════════════════════════════════════════════
#  可持久化的生成参数（「设置」页）
#  · 只允许在空闲时修改：任务跑到一半换参数会让段缓存错位
#  · impact 说明改了这项会发生什么：
#      regen  需重新生成：旧段作废（进了段缓存指纹）
#      remux  快速重拼：只用缓存段重新拼接，不重新合成
#      new    仅新内容：已生成的段不变，只影响之后生成的段
#      speed  只影响速度：不改变声音
# ══════════════════════════════════════════════════════════════════
SETTINGS_PATH = os.path.join(config.WORK_ROOT, 'ui_settings.json')

_SETTING_TO_CONFIG = {
    'max_chars': 'MAX_CHARS_PER_SEG',
    'temperature': 'TEMPERATURE',
    'top_p': 'TOP_P',
    'top_k': 'TOP_K',
    'repetition_penalty': 'REPETITION_PENALTY',
    'subtalker_temperature': 'SUBTALKER_TEMPERATURE',
    'subtalker_top_p': 'SUBTALKER_TOP_P',
    'seg_silence': 'SEG_SILENCE_SEC',
    'speech_rate': 'SPEECH_RATE',
    'batch_size': 'BATCH_SIZE',
    'best_of': 'BEST_OF',
    'max_new_tokens': 'MAX_NEW_TOKENS',
    'non_streaming': 'NON_STREAMING',
    'loudness': 'LOUDNESS_NORM',
    'mp3_quality': 'MP3_QUALITY',
    'archive_flac': 'ARCHIVE_FLAC',
    'ref_prep': 'REF_PREP_ENABLED',
    'gate': 'GATE_ENABLED',
    'tail_guard': 'TAIL_GUARD_ENABLED',
    'infer_dtype': 'INFER_DTYPE',
    'codec_fp32': 'CODEC_FP32',
}

SETTINGS_RANGES = {
    'max_chars': (50, 200, int),
    'temperature': (0.1, 1.5, float),
    'top_p': (0.1, 1.0, float),
    'top_k': (1, 100, int),
    'repetition_penalty': (1.0, 1.5, float),
    'subtalker_temperature': (0.05, 1.5, float),
    'subtalker_top_p': (0.1, 1.0, float),
    'seg_silence': (0.0, 1.5, float),
    'speech_rate': (0.70, 1.30, float),
    'batch_size': (1, 16, int),
    'best_of': (1, 4, int),
    'max_new_tokens': (512, 8192, int),
    'non_streaming': (None, None, bool),
    'loudness': (None, None, bool),
    'archive_flac': (None, None, bool),
    'ref_prep': (None, None, bool),
    'gate': (None, None, bool),
    'tail_guard': (None, None, bool),
}

# 下拉框型参数（值必须来自固定集合）
SETTINGS_CHOICES = {
    'infer_dtype': ['bf16', 'fp16', 'fp32'],
    'codec_fp32': ['auto', 'on', 'off'],
    'mp3_quality': ['0', '1', '2', '3', '4', '5', '6', '7', '8', '9'],
}

# 分组顺序 = 设置页的显示顺序
SETTING_GROUPS = [
    ('常用', '多数人只需要看这一组'),
    ('分段', '一段文字怎么切、每段最多多长'),
    ('音色稳定度', '调这些能让声音更稳、更干净'),
    ('质检与后处理', '生成之后的检查和加工'),
    ('高级', '速度、精度；不确定就保持默认'),
]

# 键 → (名称, 分组, 影响, 说明[, 步长])
SETTINGS_META = {
    'max_chars': ('每段最多字数', '常用', 'regen',
                  '只有超长段落才会被切开。130 适合大多数书；调小更稳，但接缝会变多。'),
    'seg_silence': ('段间静音', '常用', 'remux',
                    '段落之间留多长的空白（秒）。0.45 比较自然，调小更紧凑，调大更从容。', 0.05),
    'speech_rate': ('语速', '常用', 'remux',
                    '1.0 不变，0.9 慢 10%，1.1 快 10%。', 0.05),
    'loudness': ('统一音量', '常用', 'regen',
                 '把各段、各章的音量拉到一致。建议一直开着，关掉会忽大忽小。'),
    'mp3_quality': ('MP3 音质', '常用', 'remux',
                    '0 最好、文件最大；2 省空间，基本听不出差别。'),
    'max_new_tokens': ('单段最长时长', '分段', 'regen',
                       '单段最多能生成多少音频，2048 约 2.7 分钟。一般不用改。'),
    'temperature': ('变化幅度', '音色稳定度', 'regen',
                    '越高越有起伏，也越容易跑调。0.6–0.8 最稳。', 0.05),
    'subtalker_temperature': ('音色细节', '音色稳定度', 'regen',
                              '对音质影响最大的一项。调低声音更干净，调高会有沙粒感。', 0.05),
    'subtalker_top_p': ('音色稳定阈值', '音色稳定度', 'regen',
                        '越小越稳。0.9 即可。', 0.01),
    'top_p': ('采样范围', '音色稳定度', 'regen',
              '越小越保守。0.9–0.97。', 0.01),
    'top_k': ('候选数量', '音色稳定度', 'regen',
              '每一步只在最可能的前几个里选。太小语调会变单调。'),
    'repetition_penalty': ('防复读', '音色稳定度', 'regen',
                           '1.05 即可；调高会让语调变僵硬。', 0.01),
    'gate': ('逐段质检', '质检与后处理', 'new',
             '检查每一段有没有跑调、换人、电音，不合格就自动重生成。关掉更快，但坏段会漏过去。'),
    'tail_guard': ('段尾检查', '质检与后处理', 'new',
                   '检查每段最后一个字有没有被吞掉，有就重生成。'),
    'ref_prep': ('修整参考音频', '质检与后处理', 'regen',
                 '自动把参考音频的音量拉满、去掉首尾空白、截短长停顿。'),
    'archive_flac': ('额外存 FLAC', '质检与后处理', 'remux',
                     '每章多存一份无损音轨，体积约是 MP3 的 5 倍。'),
    'batch_size': ('并行段数', '高级', 'speed',
                   '一次同时生成几段。越大越快、越占显存。12GB 显存建议 4。'),
    'best_of': ('每段候选数', '高级', 'new',
                '每段生成几个版本、自动挑最好的。2 明显更稳，耗时约翻倍。'),
    'infer_dtype': ('计算精度', '高级', 'regen',
                    'bf16 最快也最准。fp32 不会更好，还更占显存。'),
    'codec_fp32': ('解码精度', '高级', 'regen',
                   'auto 即可；显存充足时用 fp32 略干净一点。'),
    'non_streaming': ('整段合成', '高级', 'regen',
                      '一次性合成整段。保持开启；关闭只在排查问题时用。'),
}


def _current_settings():
    """把当前 config 拍平成 /api/settings 的 values。"""
    out = {}
    for k, attr in _SETTING_TO_CONFIG.items():
        v = getattr(config, attr)
        if k == 'codec_fp32':                       # 三态：auto/on/off
            out[k] = v if isinstance(v, str) and v else ('on' if v else 'off')
        elif isinstance(v, (bool, str)):
            out[k] = v
        elif isinstance(v, int):
            out[k] = int(v)
        else:
            out[k] = float(v)
    return out


# 进程启动那一刻拍下来的就是「默认值」，供界面「恢复默认」用
BOOT_DEFAULTS = _current_settings()


def _coerce_settings(payload):
    """校验并转换前端提交的参数；越界/非法直接 400。"""
    out = {}
    for key, (lo, hi, typ) in SETTINGS_RANGES.items():
        if key not in payload:
            continue
        raw = payload[key]
        if typ is bool:
            out[key] = (raw.strip().lower() in ('1', 'true', 'yes', 'on')
                        if isinstance(raw, str) else bool(raw))
            continue
        if isinstance(raw, bool):
            raise HTTPException(400, f'{key} 不是有效数字')
        try:
            f = float(raw)
        except (TypeError, ValueError):
            raise HTTPException(400, f'{key} 不是有效数字')
        if typ is int:
            if abs(f - round(f)) > 1e-9:
                raise HTTPException(400, f'{key} 必须是整数')
            v = int(round(f))
        else:
            v = f
        if not (lo <= v <= hi):
            raise HTTPException(400, f'{key} 需在 {lo}–{hi} 之间')
        out[key] = v
    for key, choices in SETTINGS_CHOICES.items():
        if key in payload:
            v = str(payload[key]).strip().lower()
            if v not in choices:
                raise HTTPException(400, f'{key} 取值必须是 {"/".join(choices)}')
            out[key] = v
    return out


def _apply_settings(values):
    """把界面参数写进 config。"""
    for key, value in values.items():
        setattr(config, _SETTING_TO_CONFIG[key], value)


def _save_settings():
    os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
    tmp = SETTINGS_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(_current_settings(), f, ensure_ascii=False, indent=1)
    os.replace(tmp, SETTINGS_PATH)


def _load_saved_settings():
    if not os.path.isfile(SETTINGS_PATH):
        return {}
    try:
        with open(SETTINGS_PATH, encoding='utf-8') as f:
            return _coerce_settings(json.load(f))
    except Exception:                                          # noqa: BLE001
        print('!! 已保存的设置读不出来，先按默认值启动', flush=True)
        return {}


@lru_cache(maxsize=1)
def _gpu_profile():
    """检测显存，给出批处理建议（结果不变，只测一次）。"""
    info = {'available': False, 'name': '', 'vram_gb': None,
            'suggested_batch': 4, 'note': '没有检测到显卡，并行段数建议 2–4'}
    try:
        import torch
        if torch.cuda.is_available():
            p = torch.cuda.get_device_properties(0)
            vram = p.total_memory / (1024 ** 3)
            suggested = 4 if vram < 12 else 8
            info.update(available=True, name=p.name, vram_gb=round(vram, 1),
                        suggested_batch=suggested,
                        note=f'{p.name} · {vram:.1f} GB 显存，并行段数建议 {suggested}')
    except Exception:                                          # noqa: BLE001
        pass
    return info


def _settings_payload():
    """设置页需要的全部信息：当前值、默认值、范围、选项、分组与说明。"""
    meta = {}
    for key, spec in SETTINGS_META.items():
        label, group, impact, help_text = spec[:4]
        # 步长：元数据里给了就用；否则数值型给 0.1，整数/开关不给
        step = spec[4] if len(spec) > 4 else (
            0.1 if SETTINGS_RANGES.get(key, (0, 0, None))[2] is float else None)
        meta[key] = {'label': label, 'group': group, 'impact': impact,
                     'step': step, 'help': help_text}
    return {
        'values': _current_settings(),
        'defaults': dict(BOOT_DEFAULTS),
        'ranges': {k: [lo, hi] for k, (lo, hi, _t) in SETTINGS_RANGES.items()},
        'choices': dict(SETTINGS_CHOICES),
        'types': {k: ('bool' if t is bool else 'number')
                  for k, (_lo, _hi, t) in SETTINGS_RANGES.items()},
        'groups': [{'name': n, 'hint': h} for n, h in SETTING_GROUPS],
        'meta': meta,
        'gpu': _gpu_profile(),
        'running': JOB.running(),
    }


# 启动时恢复上次保存的参数（文件坏了就忽略，回到默认值）
_saved = _load_saved_settings()
if _saved:
    _apply_settings(_saved)


# ══════════════════════════════════════════════════════════════════
#  音色（克隆 / 预置）
# ══════════════════════════════════════════════════════════════════
def _speaker_list():
    """可用预置音色：以模型 config 里的 spk_id 为准，展示名用 config.CUSTOM_SPEAKER_INFO。"""
    labels = {s['id']: s['label'] for s in getattr(config, 'CUSTOM_SPEAKER_INFO', [])}
    ids = []
    p = getattr(config, 'MODEL_DIR_CV', None)
    if p and os.path.isdir(p):
        cfg = config._model_cfg(p)
        ids = list(cfg.get('talker_config', {}).get('spk_id', {}).keys())
    if not ids:
        ids = list(labels)
    return [{'id': i, 'label': labels.get(i, i)} for i in ids]


def _voices_payload():
    """两种音色模式是否可用，以及预置音色列表。"""
    base = getattr(config, 'MODEL_DIR', None)
    cv = getattr(config, 'MODEL_DIR_CV', None)
    return {
        'mode': 'custom' if getattr(config, 'VOICE_MODE', 'clone') == 'custom' else 'clone',
        'speaker': getattr(config, 'CUSTOM_SPEAKER', 'serena'),
        'instruct': getattr(config, 'CUSTOM_INSTRUCT', ''),
        'speakers': _speaker_list(),
        'clone_available': bool(base and os.path.isdir(base)),
        'custom_available': bool(cv and os.path.isdir(cv)),
    }


def _voice_settings_snapshot():
    """从当前设置里取"影响音色"的那几项（保存音色配置时一并存下）。"""
    cur = _current_settings()
    return {k: cur[k] for k in profiles.VOICE_SETTING_KEYS if k in cur}


def _profiles_payload():
    return {
        'profiles': profiles.list_profiles(),
        'settings_values': _voice_settings_snapshot(),
        'running': JOB.running(),
    }


def _idle(msg):
    if JOB.running():
        raise HTTPException(409, f'生成中不能{msg}，请先停止任务')


def _ref_path_ok(p):
    return bool(p) and os.path.isfile(p) and _inside(p, REF_ROOT)


def _check_not_running():
    if JOB.running():
        raise HTTPException(409, '生成中不能修改参数，请先停止任务')


# ══════════════════════════════════════════════════════════════════
#  生成流程
# ══════════════════════════════════════════════════════════════════
def _progress(ci, done, total, audio):
    JOB.chapter = ci
    JOB.seg_done, JOB.seg_total, JOB.audio_sec = done, total, audio


def _run(book_dir, chapters, name, ref_audio, ref_text, collection='', voice=None):
    JOB.state = 'running'
    JOB.message = ''
    JOB.book_dir = book_dir
    JOB.chapter_total = len(chapters)
    try:
        full_mp3, _st = engine.synthesize_book(
            book_dir, chapters, ref_audio=ref_audio, ref_text=ref_text,
            stop_event=JOB.stop, progress_cb=_progress,
            collection=collection, book_title=name, voice=voice)
    except Exception as e:                                     # noqa: BLE001
        JOB.log(f'❌ 生成出错: {e}')
        JOB.log(traceback.format_exc())
        JOB.state = 'error'
        JOB.message = str(e)
        return
    if full_mp3 and os.path.exists(full_mp3):
        JOB.log(f'✅ 完成！整本音频: {full_mp3}')
        JOB.state = 'done'
        JOB.message = '全部章节已完成'
    else:
        JOB.log(f'⏸ 已暂停（进度已保存，可以在书库里继续）')
        JOB.state = 'stopped'
        JOB.message = '已停止，可继续'


def _bg_new_book(book_src, book_name, ref_audio, ref_text, volume_filter='', voice=None):
    try:
        collection, books = ebook.parse_books(book_src)
        user_name = (book_name or '').strip()
        if user_name:
            collection = user_name
        n_all = len(books)            # 原始分册数（过滤前）
        wanted = [v.strip() for v in (volume_filter or '').split('|') if v.strip()]
        if wanted:
            books = [b for b in books if b['title'] in wanted]
        if not books:
            JOB.log('❌ 没有匹配的分册（请重新解析并勾选）')
            JOB.state, JOB.message = 'error', '没有匹配的分册'
            return
        JOB.log(f'《{collection}》待生成 {len(books)} 册：{[b["title"] for b in books]}')
        for bi, book in enumerate(books, 1):
            if JOB.stop.is_set():
                JOB.log('⏹ 已停止，后面的分册没有开始')
                JOB.state, JOB.message = 'stopped', '已停止'
                return
            title, chs = book['title'], book['chapters']
            if user_name and n_all == 1:
                title = user_name          # 只生成一册时，书名就是分册名（决定文件名）
            root = os.path.join(config.OUTPUT_BASE, engine.safe_name(title))
            exist = engine.load_state(root) if os.path.isdir(root) else None
            if exist and exist.get('status') == 'done':
                JOB.log(f'⏭ 《{title}》已经生成过（{len(exist["chapters"])} 章），这次跳过。'
                        f'想重新生成，请先在书库里删除它')
                continue
            os.makedirs(root, exist_ok=True)
            ext = os.path.splitext(book_src)[1]
            shutil.copy2(book_src, os.path.join(root, f'source{ext}'))
            total = sum(len(c['text']) for c in chs)
            JOB.book = title
            JOB.log(f'[{bi}/{len(books)}] 开始《{title}》 {len(chs)} 章 / {total:,} 字')
            _run(root, chs, title, ref_audio, ref_text, collection=collection, voice=voice)
            if JOB.state in ('error', 'stopped'):
                return
        if JOB.state == 'running':
            JOB.state, JOB.message = 'done', '全部完成'
    except Exception as e:                                     # noqa: BLE001
        JOB.log(f'❌ 出错: {e}')
        JOB.log(traceback.format_exc())
        JOB.state, JOB.message = 'error', str(e)


def _bg_resume(book_dir):
    try:
        chapters = engine.load_chapters(book_dir)
        st = engine.load_state(book_dir)
        if not chapters or not st:
            JOB.log('❌ 这本书没有可继续的进度（可能还没有正常生成过）')
            JOB.state, JOB.message = 'error', '没有进度'
            return
        name = st.get('book', os.path.basename(book_dir))
        cfg = st.get('config', {})
        ref_audio = cfg.get('ref_audio') or config.DEFAULT_REF_AUDIO
        ref_text = cfg.get('ref_text') or config.DEFAULT_REF_TEXT
        voice = cfg.get('voice') or None
        done = sum(1 for c in st['chapters'] if c.get('done'))
        JOB.book = name
        vs = f"（预置音色 {voice.get('speaker')}）" if voice and voice.get('mode') == 'custom' else ''
        JOB.log(f'继续《{name}》：已完成 {done}/{len(chapters)} 章，沿用原来的音色{vs}')
        _run(book_dir, chapters, name,
             ref_audio if _ref_path_ok(ref_audio) else None, ref_text, voice=voice)
    except Exception as e:                                     # noqa: BLE001
        JOB.log(f'❌ 出错: {e}')
        JOB.log(traceback.format_exc())
        JOB.state, JOB.message = 'error', str(e)


# ══════════════════════════════════════════════════════════════════
#  数据查询
# ══════════════════════════════════════════════════════════════════
def list_input_files():
    if not os.path.isdir(config.INPUT_DIR):
        return []
    return [f for f in sorted(os.listdir(config.INPUT_DIR)) if f.lower().endswith(BOOK_EXT)]


def book_rows():
    """书库列表。每本书一行，附带界面要显示的摘要。"""
    rows = []
    if not os.path.isdir(config.OUTPUT_BASE):
        return rows
    for d in sorted(os.listdir(config.OUTPUT_BASE)):
        bdir = os.path.join(config.OUTPUT_BASE, d)
        if not os.path.isdir(bdir):
            continue
        st = engine.load_state(bdir)
        if not st:
            continue
        chs = st.get('chapters', [])
        done = sum(1 for c in chs if c.get('done'))
        total = len(chs) or 1
        cfg = st.get('config', {})
        v = cfg.get('voice') or {}
        if v.get('mode') == 'custom':
            voice_label = f"预置 · {v.get('speaker') or ''}".strip(' ·')
        elif cfg.get('ref_audio'):
            voice_label = profiles.pretty_ref(cfg['ref_audio'])
        else:
            voice_label = '克隆'
        full = st.get('full_mp3') or ''
        rows.append({
            'dirname': d,
            'dir': bdir,
            'name': st.get('book', d),
            'collection': st.get('collection', ''),
            'status': st.get('status', ''),
            'done': done, 'total': total,
            'ratio': round(done / total, 4),
            'chars': sum(c.get('chars', 0) for c in chs),
            'created': st.get('created', ''),
            'voice_label': voice_label,
            # 已完成、但语速/静音/音质等拼接设置后来改过 → 提示"重新拼接"
            'asm_stale': bool(st.get('status') == 'done' and engine.assembly_stale(st)),
            'full_mp3': os.path.basename(full) if full else '',
            'full_mp3_exists': bool(full and os.path.isfile(os.path.join(bdir, full))),
        })
    return rows


# ══════════════════════════════════════════════════════════════════
#  API
# ══════════════════════════════════════════════════════════════════
app = FastAPI(title='有声书生成工具', docs_url=None, redoc_url=None)


@app.middleware('http')
async def _guard_and_nocache(request, call_next):
    """两件事：

    1) 同源校验。本地服务没有登录，任何网页都能向 127.0.0.1 发请求（跨站请求伪造），
       恶意网页还能把自己的域名解析到 127.0.0.1 来读返回内容（DNS 重绑定）。
       所以：只监听本机时，Host 必须是本机地址；带 Origin 的请求，Origin 必须和 Host 一致。
    2) 首页与静态资源一律不缓存：HTML 和 app.js 必须同版本，否则会出现"新页面 + 旧脚本"。
    """
    path, method = request.url.path, request.method.upper()
    if path.startswith('/api/') or method not in ('GET', 'HEAD', 'OPTIONS'):
        host = (request.headers.get('host') or '').strip().lower()
        srv = request.scope.get('server') or (None, None)
        ok = True
        if srv[0] in LOOPBACK:                 # 只监听本机 → Host 只能是本机地址
            port = srv[1]
            allowed = ({f'{h}:{port}' for h in ('127.0.0.1', 'localhost', '[::1]')}
                       | {'127.0.0.1', 'localhost', '[::1]'})
            ok = host in allowed
        origin = request.headers.get('origin')
        if ok and origin and urlparse(origin).netloc.lower() != host:
            ok = False
        if not ok:
            return Response('forbidden: origin mismatch', status_code=403,
                            media_type='text/plain')
    resp = await call_next(request)
    if path == '/' or path.startswith('/static/'):
        resp.headers['Cache-Control'] = 'no-store, max-age=0'
        # Starlette 的 MutableHeaders 没有 .pop()，用 del + 捕获 KeyError
        for h in ('etag', 'last-modified'):
            try:
                del resp.headers[h]
            except KeyError:
                pass
    return resp


@app.get('/', response_class=HTMLResponse)
def index():
    p = os.path.join(STATIC_DIR, 'index.html')
    if not os.path.exists(p):
        return HTMLResponse('<h1>缺少 static/index.html</h1>', status_code=500)
    with open(p, encoding='utf-8') as f:
        html = f.read()
    # 给静态资源加版本号（取 app.js / app.css 两个文件 mtime 的最大值）：
    # 即使某个中间层缓存了 index.html，引用地址变了也会强制拉新文件。
    try:
        ver = int(max(os.path.getmtime(os.path.join(STATIC_DIR, 'app.js')),
                      os.path.getmtime(os.path.join(STATIC_DIR, 'app.css'))))
    except OSError:
        ver = 0
    if ver:
        html = html.replace('/static/app.js', f'/static/app.js?v={ver}')
        html = html.replace('/static/app.css', f'/static/app.css?v={ver}')
    return HTMLResponse(html)


@app.get('/api/bootstrap')
def bootstrap():
    """首屏一次性拿到：书库、输入文件、任务状态、设置、音色信息。"""
    return {
        'output_dir': config.OUTPUT_BASE,
        'files': list_input_files(),
        'books': book_rows(),
        'job': JOB.snapshot(0),
        'settings': _settings_payload(),
        'voices': _voices_payload(),
        'profiles': _profiles_payload(),
        'default_ref_text': config.DEFAULT_REF_TEXT or '',
        'default_ref_audio': os.path.basename(config.DEFAULT_REF_AUDIO)
        if os.path.isfile(config.DEFAULT_REF_AUDIO) else '',
        'default_ref_audio_exists': _ref_path_ok(config.DEFAULT_REF_AUDIO),
    }


# ── 书库 ──────────────────────────────────────────────────────────
@app.get('/api/books')
def api_books():
    return {'books': book_rows()}


@app.get('/api/book-audios')
def api_book_audios(dir: str = ''):
    """某本书已生成的音频：整本 + 各章（按章节顺序）。dir 可传书目录名或绝对路径。"""
    bdir = _output_path(dir)
    st = engine.load_state(bdir)
    if not os.path.isdir(bdir) or not st:
        raise HTTPException(404, '书目不存在')
    name = st.get('book', os.path.basename(bdir))

    def item(kind, label, fname, extra=None):
        p = os.path.join(bdir, fname)
        try:
            size = os.path.getsize(p)
        except OSError:
            return None
        rel = os.path.relpath(p, config.OUTPUT_BASE).replace('\\', '/')
        return {'kind': kind, 'label': label, 'file': fname, 'rel': rel, 'size': size,
                **(extra or {})}

    items = []
    full = st.get('full_mp3') or ''
    if full:
        it = item('full', f'《{name}》整本', full)
        if it:
            items.append(it)
    for c in sorted(st.get('chapters', []), key=lambda c: c.get('index', 0)):
        if c.get('done') and c.get('mp3'):
            n = c.get('index', 0)
            it = item('chapter', f'{n:02d} {c.get("title") or ""}'.strip(), c['mp3'],
                     {'index': n, 'title': c.get('title', '')})
            if it:
                items.append(it)
    return {
        'ok': True, 'dir': bdir, 'dirname': os.path.basename(bdir), 'name': name,
        'items': items,
        'asm_stale': bool(st.get('status') == 'done' and engine.assembly_stale(st)),
    }


@app.get('/api/audio')
def api_audio(path: str = ''):
    """试听：书库内的音频文件，支持拖动进度条（HTTP Range）。path 传相对书库的路径。"""
    p = _output_path(path)
    if not p.lower().endswith(AUDIO_EXT) or not os.path.isfile(p):
        raise HTTPException(404, '音频不存在')
    return FileResponse(p, media_type=mimetypes.guess_type(p)[0] or 'audio/mpeg',
                        filename=os.path.basename(p), content_disposition_type='inline')


@app.post('/api/preview')
def api_preview(payload: dict):
    """试听：用当前音色 + 当前设置合一句，返回可播放的地址。

    这是「调完参数先听一下」用的，不写进书库、不影响已有音频。
    同一句话 + 同样的参数会直接复用上次的成品（cached=True），点几次都是秒回。
    """
    payload = payload or {}
    text = (payload.get('text') or '').strip()
    if not text:
        raise HTTPException(400, '先输入一句要试听的话')
    if len(text) > 150:
        raise HTTPException(400, '试听最多 150 字，先截短一点')
    if JOB.running():
        raise HTTPException(409, '正在生成整本书，先停下来再试听（显存不够同时跑）')

    vp = _voices_payload()
    mode = 'custom' if str(payload.get('voice_mode') or '').lower() in (
        'custom', 'custom_voice', 'preset') else 'clone'
    speaker = str(payload.get('speaker') or vp['speaker']).lower()
    instruct = (payload.get('instruct') or '').strip()
    voice = {'mode': mode, 'speaker': speaker, 'instruct': instruct}

    ref_audio = (payload.get('ref_audio') or '').strip()
    ref_text = (payload.get('ref_text') or '').strip()
    if mode == 'custom':
        if not vp['custom_available']:
            raise HTTPException(400, '只有克隆音色可用：没找到预置音色模型')
        if speaker not in [s['id'] for s in vp['speakers']]:
            raise HTTPException(400, f'未知的预置音色: {speaker}')
    else:
        pid = (payload.get('profile') or '').strip()
        rec = profiles.get(pid) if pid else None
        if rec:
            ref_audio = ref_audio or profiles.ref_path(pid)
            ref_text = ref_text or rec.get('ref_text') or ''
        ref_audio = ref_audio or config.DEFAULT_REF_AUDIO
        if not _ref_path_ok(ref_audio):
            raise HTTPException(400, '克隆音色需要先上传一段参考音频')

    if not _PREVIEW_LOCK.acquire(blocking=False):
        raise HTTPException(409, '上一句还在合成，稍等一下再点')
    try:
        info = engine.synth_preview(text, ref_audio=ref_audio, ref_text=ref_text, voice=voice)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:                                        # noqa: BLE001
        print(traceback.format_exc(), flush=True)
        raise HTTPException(500, f'试听合成失败：{e}')
    finally:
        _PREVIEW_LOCK.release()

    name = os.path.basename(info['mp3'])
    print(f'>> 试听{"（复用）" if info["cached"] else ""}: {info["text"][:24]}…', flush=True)
    return {'ok': True, 'cached': info['cached'], 'text': info['text'],
            'url': f'/api/preview/audio?name={quote(name)}'}


@app.get('/api/preview/audio')
def api_preview_audio(name: str = ''):
    """试听合成出来的那一小段（支持 Range，能拖进度）。"""
    p = os.path.join(engine.PREVIEW_DIR, os.path.basename(name or ''))
    if not os.path.isfile(p) or not p.lower().endswith('.mp3'):
        raise HTTPException(404, '试听文件不存在')
    return FileResponse(p, media_type='audio/mpeg',
                        filename=os.path.basename(p), content_disposition_type='inline')


@app.post('/api/resume')
def api_resume(payload: dict):
    bdir = _output_path((payload or {}).get('dir') or '')
    if not os.path.isdir(bdir):
        raise HTTPException(404, '书目目录不存在')
    JOB.start(_bg_resume, (bdir,))
    return {'ok': True, 'dir': bdir}


@app.post('/api/delete-book')
def api_delete_book(payload: dict):
    """删除书库里的一本书（整个目录，不可恢复）。

    安全约束：生成中不允许删；只能删书库的直接子目录；前端传回的目录名必须一致。
    """
    _idle('删除书目')
    payload = payload or {}
    absd = _output_path(payload.get('dir') or '')
    expect = (payload.get('dirname') or '').strip()
    root = os.path.realpath(config.OUTPUT_BASE)
    if os.path.dirname(os.path.realpath(absd)) != root:
        raise HTTPException(403, '只能删除书库里的书目录')
    if expect and os.path.basename(absd) != expect:
        raise HTTPException(400, '目录名不一致，已拒绝删除')
    if not os.path.isdir(absd):
        raise HTTPException(404, '书目目录不存在')
    # 正在被别的程序占用（资源管理器打开着/杀毒软件在扫描）时 rmtree 会失败，给明确提示
    try:
        shutil.rmtree(absd)
    except OSError as e:
        raise HTTPException(500, f'删除失败（可能文件正被占用）：{e}')
    print(f'>> 已删除书目: {absd}', flush=True)
    return {'ok': True}


@app.post('/api/stop')
def api_stop():
    if JOB.running():
        JOB.stop.set()
        return {'ok': True, 'message': '正在停止，当前这一段做完就停（进度已保存）'}
    return {'ok': True, 'message': '当前没有运行中的任务'}


@app.get('/api/status')
def api_status(since: int = 0):
    return JOB.snapshot(since)


# ── 电子书：解析 / 上传 / 开始生成 ──────────────────────────────────
def _input_file(name):
    p = _input_path(name)
    if not os.path.isfile(p):
        raise HTTPException(404, f'文件不存在: {os.path.basename(name or "")}')
    return p


@app.get('/api/parse')
def api_parse(file: str):
    path = _input_file(file)
    try:
        collection, books = ebook.parse_books(path)
    except Exception as e:                                     # noqa: BLE001
        raise HTTPException(400, f'解析失败: {e}')
    out = []
    for b in books:
        out.append({
            'title': b['title'],
            'chapters': len(b['chapters']),
            'chars': sum(len(c['text']) for c in b['chapters']),
            'preview': [{'index': c['index'], 'title': c['title'],
                         'chars': len(c['text'])} for c in b['chapters'][:30]],
        })
    return {'collection': collection, 'file': os.path.basename(path),
            'single': len(books) == 1, 'books': out}


@app.post('/api/upload')
async def api_upload(file: UploadFile = File(...)):
    base = os.path.basename(file.filename or 'upload.epub')
    if not base.lower().endswith(BOOK_EXT):
        raise HTTPException(400, f'不支持的格式（{", ".join(BOOK_EXT)}）')
    os.makedirs(config.INPUT_DIR, exist_ok=True)
    with open(os.path.join(config.INPUT_DIR, base), 'wb') as f:
        shutil.copyfileobj(file.file, f)
    return {'ok': True, 'file': base, 'files': list_input_files()}


@app.post('/api/upload-ref')
async def api_upload_ref(file: UploadFile = File(...)):
    """参考音频：存到 reference_audio/_uploaded/，并当场做一次体检。"""
    import refprep
    base = os.path.basename(file.filename or 'ref.wav')
    d = os.path.join(REF_ROOT, '_uploaded')
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, base)
    with open(dst, 'wb') as f:
        shutil.copyfileobj(file.file, f)
    report, warnings = {}, []
    try:
        report = refprep.analyze(refprep.load24(dst), refprep.SR, '')
        warnings = refprep.judge(report)
    except Exception as e:                                     # noqa: BLE001
        warnings = [f'参考音频体检失败（{e}），仍可直接使用']
    return {'ok': True, 'path': dst, 'name': base, 'report': report, 'warnings': warnings}


@app.get('/api/ref-audio')
def api_ref_audio(path: str = ''):
    """试听参考音频：path 必须在 reference_audio 目录内；不带则用默认参考音频。"""
    if path:
        cand = os.path.realpath(path)
        if _ref_path_ok(cand):
            return FileResponse(cand, media_type=mimetypes.guess_type(cand)[0] or 'audio/wav',
                                content_disposition_type='inline')
        raise HTTPException(404, '参考音频不存在')
    default = os.path.abspath(config.DEFAULT_REF_AUDIO)
    if os.path.isfile(default):
        return FileResponse(default, media_type=mimetypes.guess_type(default)[0] or 'audio/wav',
                            content_disposition_type='inline')
    raise HTTPException(404, '参考音频不存在（可先上传一段）')


@app.post('/api/generate')
async def api_generate(payload: dict):
    payload = payload or {}
    path = _input_file((payload.get('file') or '').strip())
    vols = payload.get('volumes') or []
    vp = _voices_payload()

    # 音色模式：clone（参考音频克隆）/ custom（预置音色）
    mode = str(payload.get('voice_mode') or vp['mode']).lower()
    mode = 'custom' if mode in ('custom', 'custom_voice', 'preset') else 'clone'
    speaker = str(payload.get('speaker') or vp['speaker']).lower()
    instruct = (payload.get('instruct') or '').strip()
    if mode == 'custom':
        if not vp['custom_available']:
            raise HTTPException(400, '没有找到预置音色模型：请把 '
                                     'Qwen3-TTS-12Hz-1.7B-CustomVoice 放进 models 目录')
        if speaker not in [s['id'] for s in vp['speakers']]:
            raise HTTPException(400, f'未知的预置音色: {speaker}')
    voice = {'mode': mode, 'speaker': speaker, 'instruct': instruct}

    # 克隆模式的参考音频只认 reference_audio 目录里的文件。
    # 优先级：本次上传的 → 选中的音色配置里存的 → 程序自带的默认音频。
    ref_audio = (payload.get('ref_audio') or '').strip()
    ref_text = (payload.get('ref_text') or '').strip()
    pid = (payload.get('profile') or '').strip()
    if mode == 'clone':
        rec = profiles.get(pid) if pid else None
        if rec:
            ref_audio = ref_audio or profiles.ref_path(pid)
            ref_text = ref_text or rec.get('ref_text') or ''
        ref_audio = ref_audio or config.DEFAULT_REF_AUDIO
        if not _ref_path_ok(ref_audio):
            raise HTTPException(400, '请先上传一段参考音频（5~10 秒最稳）')
        ref_audio = os.path.realpath(ref_audio)
    else:
        ref_audio = ''

    # 开始前先做能看懂的前置校验，否则只会看到 soundfile 的英文报错
    if mode == 'clone':
        try:
            engine.resolve_reference(ref_audio, ref_text)
        except RuntimeError as e:
            raise HTTPException(400, str(e))

    JOB.start(_bg_new_book, (path, payload.get('book_name') or '',
                             ref_audio, ref_text, '|'.join(vols), voice))
    return {'ok': True, 'voice': voice}


# ── 音色配置 ──────────────────────────────────────────────────────
@app.get('/api/profiles')
def api_profiles():
    return _profiles_payload()


@app.post('/api/profiles/save')
def api_profile_save(payload: dict):
    _idle('修改音色配置')
    payload = payload or {}
    name = (payload.get('name') or '').strip()
    mode = 'custom' if str(payload.get('mode') or '').lower() in (
        'custom', 'custom_voice', 'preset') else 'clone'
    ref = (payload.get('ref_audio') or '').strip()
    if mode == 'clone':
        # 没另外上传过：就把程序自带的示例音频存进这份配置
        ref = ref or config.DEFAULT_REF_AUDIO
        if not _ref_path_ok(ref):
            raise HTTPException(400, '克隆音色需要先上传一段参考音频')
        if not (payload.get('ref_text') or '').strip():
            raise HTTPException(400, '克隆音色需要填写「参考音频对应的文字」')
    existing = {p['id'] for p in profiles.list_profiles()}
    pid = (payload.get('id') or '').strip()
    if pid and pid not in existing:
        pid = ''            # 传了个不存在的 id，当新建处理
    try:
        rec = profiles.save(
            {'id': pid, 'name': name, 'mode': mode, 'ref_audio': ref if mode == 'clone' else '',
             'ref_text': (payload.get('ref_text') or '') if mode == 'clone' else '',
             'speaker': payload.get('speaker') or '', 'instruct': payload.get('instruct') or ''},
            settings=_voice_settings_snapshot())
    except OSError as e:
        raise HTTPException(500, f'参考音频保存失败：{e}')
    print(f'>> 音色配置已保存: {rec["name"]}（{rec["mode_label"]}）', flush=True)
    return {'ok': True, 'profile': rec, 'profiles': profiles.list_profiles()}


@app.post('/api/profiles/delete')
def api_profile_delete(payload: dict):
    _idle('修改音色配置')
    pid = ((payload or {}).get('id') or '').strip()
    if not pid or not profiles.delete(pid):
        raise HTTPException(404, '配置不存在')
    return {'ok': True, 'profiles': profiles.list_profiles()}


@app.post('/api/profiles/apply')
def api_profile_apply(payload: dict):
    """应用一份音色配置：把它保存的语速/精度/采样参数写回全局设置。"""
    _idle('切换音色配置')
    rec = profiles.get(((payload or {}).get('id') or '').strip())
    if not rec:
        raise HTTPException(404, '配置不存在')
    vals = {k: v for k, v in (rec.get('settings') or {}).items() if k in _SETTING_TO_CONFIG}
    applied = _coerce_settings(vals) if vals else {}
    if applied:
        need_reload = any(applied[k] != _current_settings().get(k)
                          for k in ('infer_dtype', 'codec_fp32') if k in applied)
        _apply_settings(applied)
        _save_settings()
        if need_reload:
            engine.reset_model()
    warn = ''
    if rec.get('mode') == 'clone' and not rec.get('ref_audio_exists'):
        warn = '这份配置的参考音频文件不见了，请重新上传后再保存一次'
    return {'ok': True, 'profile': rec, 'applied': sorted(applied), 'warning': warn,
            'ref_path': profiles.ref_path(rec['id']) if rec.get('mode') == 'clone' else '',
            'settings': _settings_payload()}


# ── 多音字词表 ─────────────────────────────────────────────────────
def _poly_payload(entries=None, protect=None):
    data = pronounce.load_all()
    ents = data['entries'] if entries is None else entries
    prots = data['protect'] if protect is None else protect
    t = pronounce.table(ents)
    p = pronounce.protect_set(prots)
    return {
        'entries': ents,                      # 规则：词 → 同音写法
        'protect': prots,                     # 例外：命中后原样保留
        'examples': pronounce.EXAMPLE_ENTRIES,
        'presets': pronounce.EXCEPTION_PRESETS,
        'enabled': sum(1 for e in ents if e.get('enabled')),
        'protect_enabled': len(p),
        'running': JOB.running(),
    }


@app.get('/api/polyphone')
def api_polyphone():
    return _poly_payload()


@app.post('/api/polyphone')
def api_polyphone_save(payload: dict):
    _idle('修改多音字词表')
    payload = payload or {}
    ents, prots, dropped, added = pronounce.save(payload.get('entries') or [],
                                                 payload.get('protect'))
    print(f'>> 词表已保存: 规则 {len(ents)} 条 · 例外 {len(prots)} 条'
          + (f'（去掉 {dropped} 条与规则同名的例外，自动补 {added} 条例外）' if dropped or added else ''),
          flush=True)
    return {'ok': True, 'dropped': dropped, 'added': added, **_poly_payload(ents, prots)}


@app.post('/api/polyphone/test')
def api_polyphone_test(payload: dict):
    """试替换：返回一段文本替换后的样子。带上表里的内容（含未保存的修改）就是所见即所得。"""
    payload = payload or {}
    if payload.get('entries') is not None or payload.get('protect') is not None:
        ets = pronounce.normalize(payload.get('entries') or [])
        prs = pronounce.normalize_protect(payload.get('protect') or [])
        # 和保存时同一套兜底：有单字规则就补该字的预置例外，避免「地方」→「的方」
        prs, _ = pronounce.dedupe(ets, prs)
        prs, _ = pronounce._auto_presets(ets, prs)
        src = 'editing'
    else:
        ets, prs = None, None
        src = 'saved'
    t = pronounce.table(ets)
    p = pronounce.protect_set(prs)
    hits, protected = {}, {}
    out, n = pronounce.apply(payload.get('text') or '', t, p, hits, protected)
    return {'ok': True, 'result': out, 'count': n, 'source': src,
            'hits': sorted(hits.items(), key=lambda kv: -kv[1]),
            'protected': sorted(protected.items(), key=lambda kv: -kv[1])}


@app.post('/api/polyphone/import')
def api_polyphone_import(payload: dict):
    """解析导入内容（文本或 JSON），只返回解析结果，不落盘。"""
    payload = payload or {}
    got = pronounce.parse_all(payload.get('text') or '',
                             (payload.get('format') or 'auto').lower())
    return {'ok': True, 'entries': got['entries'], 'protect': got['protect'],
            'count': len(got['entries']) + len(got['protect'])}


@app.get('/api/polyphone/export')
def api_polyphone_export(fmt: str = 'txt'):
    """导出词表。文本格式可以改完直接导回。"""
    ext = 'json' if fmt == 'json' else 'txt'
    disp = "attachment; filename*=UTF-8''" + quote(f'多音字词表-{time.strftime("%Y%m%d")}.{ext}')
    if fmt == 'json':
        d = pronounce.load_all()
        return Response(json.dumps({'entries': d['entries'], 'protect': d['protect']},
                                   ensure_ascii=False, indent=1),
                        media_type='application/json; charset=utf-8',
                        headers={'Content-Disposition': disp})
    return PlainTextResponse(pronounce.export_text(), media_type='text/plain; charset=utf-8',
                             headers={'Content-Disposition': disp})


# ── 智能建议（pypinyin 定读音 + jieba 定词性） ─────────────────────
def _rewrite_text(payload):
    fn = (payload.get('file') or '').strip()
    path = _input_file(fn)
    _col, books = ebook.parse_books(path)
    text = '\n'.join(c['text'] for b in books for c in b['chapters'])
    return text, os.path.basename(path)


@app.post('/api/rewrite/scan')
def api_rewrite_scan(payload: dict):
    """扫描一本书，给出"哪些词可能读错、建议怎么改"。只产建议，不改任何东西。"""
    ok, msg = rewrite.available()
    if not ok:
        raise HTTPException(503, msg)
    _idle('扫描书稿')
    text, source = _rewrite_text(payload or {})
    if not text:
        return {'ok': True, 'source': source, 'items': [], 'chars': 0}
    t0 = time.time()
    items = rewrite.analyze(text, chars=(payload or {}).get('chars') or None)
    has = pronounce.table()
    prots = pronounce.protect_set()
    for it in items:
        it['exists'] = (it['word'] in prots if it['kind'] == 'exception'
                        else has.get(it['word']) == it['suggest'])
    print(f'>> 智能建议: {source} {len(text)} 字 → {len(items)} 条（{time.time() - t0:.1f}s）',
          flush=True)
    return {'ok': True, 'source': source, 'chars': len(text),
            'items': items, 'seconds': round(time.time() - t0, 1)}


@app.post('/api/rewrite/apply')
def api_rewrite_apply(payload: dict):
    """把勾选的建议写进词表：替换建议 → 规则，实词建议 → 例外。"""
    _idle('修改词表')
    data = pronounce.load_all()
    ents, prots = list(data['entries']), list(data['protect'])
    ekeys = {e['word'] for e in ents}
    pkeys = {p['word'] for p in prots}
    n_e = n_p = 0
    for it in (payload or {}).get('items') or []:
        w = (it.get('word') or '').strip()
        s = (it.get('suggest') or '').strip()
        if not w:
            continue
        if it.get('kind') == 'exception':
            if len(w) > 1 and w not in pkeys:
                prots.append({'word': w, 'note': '智能建议：实词', 'enabled': True})
                pkeys.add(w)
                n_p += 1
        elif s and s != w and w not in ekeys:
            note = '智能建议：助词' if it.get('kind') == 'pos' else '智能建议：固定搭配'
            ents.append({'word': w, 'say': s, 'note': note, 'enabled': True})
            ekeys.add(w)
            n_e += 1
    ents, prots, _dropped, _added = pronounce.save(ents, prots)
    print(f'>> 智能建议已应用: 新增规则 {n_e} 条 · 例外 {n_p} 条', flush=True)
    return {'ok': True, 'added_rules': n_e, 'added_exceptions': n_p,
            **_poly_payload(ents, prots)}


# ── 设置 ──────────────────────────────────────────────────────────
@app.get('/api/settings')
def api_get_settings():
    return _settings_payload()


@app.post('/api/settings')
def api_save_settings(payload: dict):
    _check_not_running()
    values = _coerce_settings(payload or {})
    if not values:
        raise HTTPException(400, '没有可保存的参数')
    # 精度是"加载模型时"决定的：改了必须卸载模型，下次生成按新值重载
    need_reload = any(values[k] != _current_settings().get(k)
                      for k in ('infer_dtype', 'codec_fp32') if k in values)
    _apply_settings(values)
    _save_settings()
    if need_reload:
        engine.reset_model()
    return {'ok': True, 'settings': _settings_payload()}


app.mount('/static', StaticFiles(directory=STATIC_DIR), name='static')


# ══════════════════════════════════════════════════════════════════
def main():
    ap = argparse.ArgumentParser(description='有声书生成工具 Web 服务')
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=7860)
    ap.add_argument('--no-browser', action='store_true',
                    help='（已默认不打开浏览器，保留此参数仅为兼容旧脚本）')
    ap.add_argument('--browser', action='store_true',
                    help='启动后自动用默认浏览器打开界面（默认不打开）')
    args = ap.parse_args()

    import uvicorn
    url = f'http://{args.host if args.host != "0.0.0.0" else "127.0.0.1"}:{args.port}'
    print(f'\n  有声书生成工具\n  界面: {url}   ← 在浏览器里手动打开这个地址\n'
          f'  输入: {config.INPUT_DIR}\n  输出: {config.OUTPUT_BASE}\n', flush=True)
    # 默认**不**自动开浏览器：服务常驻时被反复拉起窗口很烦，也方便远程/无桌面环境。
    if args.browser and not args.no_browser:
        threading.Timer(1.5, lambda: __import__('webbrowser').open(url)).start()
    server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level='warning'))

    async def serve():
        # 浏览器中途断开（关页面、取消试听）时，Windows 会刷一屏 ConnectionResetError；这是正常现象，不打印
        def quiet(loop, ctx):
            if isinstance(ctx.get('exception'), (ConnectionResetError, ConnectionAbortedError)):
                return
            loop.default_exception_handler(ctx)
        asyncio.get_running_loop().set_exception_handler(quiet)
        await server.serve()

    asyncio.run(serve())


if __name__ == '__main__':
    main()
