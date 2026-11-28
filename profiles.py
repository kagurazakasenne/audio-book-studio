# -*- coding: utf-8 -*-
"""音色配置（预设）：一个"音色"= 一份完整配置。

为什么需要：换音色不只是换一段参考音频 —— 语速、推理精度、子码本采样这些
都会改变"听起来像谁/像不像旁白"。用同一个参考音频、不同的采样参数，
听感差别可能比换参考还大。所以配置里要一起存：

  · 克隆模式：参考音频（复制一份到 reference_audio/profiles/）+ 逐字文本
  · 预置模式：预置音色 id + 风格指令
  · 共用：speech_rate / infer_dtype / codec_fp32 / temperature / top_p /
          top_k / repetition_penalty / subtalker_temperature / subtalker_top_p

存储：`work/voice_profiles.json`。记录里只存参考音频的**文件名**，不存绝对路径，
整个文件夹搬走后配置依然可用。
参考音频**复制**进 `reference_audio/profiles/`，文件名以 `配置id__` 开头：
  · 每份配置只复用自己 id 开头的副本，不会把别的配置正在用的文件当成自己的；
  · 删除配置时只删自己 id 开头的文件，不会误删别的配置共用的副本。
"""
import json
import os
import re
import shutil
import threading
import time
import uuid

import config

STORE = os.path.join(config.WORK_ROOT, 'voice_profiles.json')
REF_DIR = os.path.join(os.path.dirname(os.path.abspath(config.DEFAULT_REF_AUDIO)),
                       'profiles')

# 这些设置会改变"音色/语速/精度"，随配置一起保存（键名 = /api/settings 的键）
VOICE_SETTING_KEYS = (
    'speech_rate', 'infer_dtype', 'codec_fp32',
    'temperature', 'top_p', 'top_k', 'repetition_penalty',
    'subtalker_temperature', 'subtalker_top_p',
)

MODE_LABEL = {'clone': '克隆', 'custom': '预置'}
_LOCK = threading.RLock()


def _safe(s, n=40):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', '_', str(s or '')).strip()
    return s[:n] or 'profile'


def _own_name(pid, name):
    return name.startswith(pid + '__')


def _resolve_ref(rec):
    """参考音频的绝对路径；文件不在了返回 ''。兼容旧版记录里的绝对路径。"""
    name = rec.get('ref_file') or ''
    if name:
        p = os.path.join(REF_DIR, os.path.basename(name))
        return p if os.path.isfile(p) else ''
    old = rec.get('ref_audio') or ''            # 旧版：存的是绝对路径
    if old and os.path.isfile(old):
        return old
    return ''


def _load():
    empty = {'version': 1, 'profiles': []}
    if not os.path.isfile(STORE):
        return empty
    try:
        with open(STORE, encoding='utf-8') as f:
            d = json.load(f)
        if not isinstance(d, dict) or not isinstance(d.get('profiles'), list):
            raise ValueError('bad format')
    except OSError:
        return empty
    except ValueError:
        # 文件损坏：挪到一边留底，绝不在它上面直接覆盖，避免把用户的配置全部丢掉
        try:
            os.replace(STORE, STORE + '.broken')
        except OSError:
            pass
        return empty
    d['profiles'] = [p for p in d['profiles'] if isinstance(p, dict) and p.get('id')]
    return d


def _save(d):
    os.makedirs(os.path.dirname(STORE), exist_ok=True)
    tmp = STORE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STORE)


_COPY_PREFIX = re.compile(r'^(vp_[0-9a-f]+)__')


def pretty_ref(name):
    """把参考音频的文件名变成给人看的名字。

    配置里的音频是内部副本（`vp_xxxxx__原文件名.wav`），直接显示会很难看：
    能对上配置就用配置的名字，对不上就去掉前缀和扩展名；程序自带的示例音频叫「示例声音」。
    """
    base = os.path.basename(str(name or ''))
    m = _COPY_PREFIX.match(base)
    if m:
        pid, stem = m.group(1), base[m.end():]
        with _LOCK:
            for p in _load()['profiles']:
                if p.get('id') == pid and p.get('name'):
                    return p['name']
    else:
        stem = os.path.splitext(base)[0]
    if not stem or base == os.path.basename(config.DEFAULT_REF_AUDIO):
        return '示例声音'
    return os.path.splitext(stem)[0]


def _public(p):
    """返回给前端的形态（补上可读字段，不暴露绝对路径）。"""
    q = {k: p[k] for k in ('id', 'name', 'mode', 'ref_text', 'speaker',
                           'instruct', 'settings', 'created', 'updated') if k in p}
    ref = _resolve_ref(p)
    q['mode_label'] = MODE_LABEL.get(p.get('mode'), p.get('mode'))
    q['ref_audio_name'] = os.path.basename(p.get('ref_file') or ref or '')
    q['ref_audio_label'] = pretty_ref(q['ref_audio_name'])
    q['ref_audio_exists'] = bool(ref)
    return q


def list_profiles():
    with _LOCK:
        return [_public(p) for p in sorted(_load()['profiles'], key=lambda x: x.get('name', ''))]


def get(pid):
    with _LOCK:
        for p in _load()['profiles']:
            if p.get('id') == pid:
                return _public(p)
    return None


def ref_path(pid):
    """某配置当前可用的参考音频绝对路径（没有返回 ''）。"""
    with _LOCK:
        for p in _load()['profiles']:
            if p.get('id') == pid:
                return _resolve_ref(p)
    return ''


def _copy_ref(pid, src):
    """把参考音频复制成该配置专属的文件，返回文件名。

    src 已经是本配置自己的副本时直接复用；复制失败抛 OSError，由调用方报错
    （不能悄悄退回原路径：上传目录里的同名文件会被下一次上传覆盖，音色会串）。
    """
    if not src or not os.path.isfile(src):
        raise OSError('参考音频不存在，请重新选择')
    real_src = os.path.abspath(src)
    base = os.path.basename(real_src)
    if os.path.dirname(real_src) == os.path.abspath(REF_DIR) and _own_name(pid, base):
        return base
    os.makedirs(REF_DIR, exist_ok=True)
    stem = _safe(os.path.splitext(base)[0], 24)
    ext = os.path.splitext(base)[1].lower() or '.wav'
    name = f'{pid}__{stem}{ext}'
    shutil.copy2(real_src, os.path.join(REF_DIR, name))
    return name


def save(payload, settings=None):
    """新建或更新一份配置，返回给前端的记录。payload 带 id 表示更新。"""
    with _LOCK:
        d = _load()
        pid = (payload.get('id') or '').strip()
        rec = next((p for p in d['profiles'] if p.get('id') == pid), None)
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        if rec is None:
            pid = 'vp_' + uuid.uuid4().hex[:8]
            rec = {'id': pid, 'created': now}
            d['profiles'].append(rec)

        mode = 'custom' if str(payload.get('mode') or '').lower() in (
            'custom', 'custom_voice', 'preset') else 'clone'
        ref = (payload.get('ref_audio') or '').strip()
        name = (payload.get('name') or '').strip()
        if not name:
            if mode == 'custom':
                name = (payload.get('speaker') or '预置音色').strip() or '预置音色'
            elif ref:
                name = os.path.splitext(os.path.basename(ref))[0] or '克隆音色'
            else:
                name = '未命名音色'

        # 旧版记录里的绝对路径：文件还在 profiles 目录里就改成只存文件名
        old = rec.get('ref_audio') or ''
        if old and not rec.get('ref_file'):
            rec['ref_file'] = os.path.basename(old)
            del rec['ref_audio']

        if mode == 'custom':
            rec.update(ref_file='', ref_text='', speaker=(payload.get('speaker') or '').strip(),
                       instruct=(payload.get('instruct') or '').strip())
        else:
            keep_file = rec.get('ref_file') if _resolve_ref(rec) else ''
            new_file = _copy_ref(pid, ref) if ref else keep_file
            rec.update(ref_file=new_file,
                       ref_text=(payload.get('ref_text') or '').strip(), speaker='', instruct='')

        rec.update({
            'name': name[:60],
            'mode': mode,
            'updated': now,
            'settings': {k: settings[k] for k in VOICE_SETTING_KEYS if k in settings}
            if settings else rec.get('settings', {}),
        })
        _save(d)
        return _public(rec)


def delete(pid):
    with _LOCK:
        d = _load()
        keep, removed = [], None
        for p in d['profiles']:
            if p.get('id') == pid:
                removed = p
            else:
                keep.append(p)
        if removed is None:
            return False
        d['profiles'] = keep
        _save(d)
        # 只删本配置专属（id__ 开头）的副本，不碰用户上传的原件和别的配置的文件
        name = removed.get('ref_file') or os.path.basename(removed.get('ref_audio') or '')
        if name and _own_name(pid, name):
            try:
                os.remove(os.path.join(REF_DIR, name))
            except OSError:
                pass
    return True
