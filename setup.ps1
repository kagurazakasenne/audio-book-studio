# =============================================================================
#  有声书生成工具 —— 一键安装脚本（在新电脑上运行）
#
#  **权重不在仓库里**（几 GB，GitHub 放不下），脚本会从 ModelScope 下载：
#      模型                 用途                            大小
#      Qwen3-TTS-12Hz-1.7B-Base         克隆音色（本 fork 默认）    约 4.3 GB
#      Qwen3-TTS-12Hz-1.7B-CustomVoice  9 个预置音色（可选）        约 4.3 GB
#      Qwen3-TTS-12Hz-0.6B-Base         原版默认，显存小的机器用    约 2.3 GB
#      campplus.onnx（CAM++ 声纹）       质检门，27 MB，缺失会降级
#
#  做六件事：
#    1) 用 Python 3.12 建一个独立 venv（<包根>\envs\audiobook）
#    2) 装依赖（含 CUDA 版 torch）
#    3) 安装自带的 qwen_tts 源码
#    4) 下载 ffmpeg / ffprobe（约 200MB；PATH 里已有就跳过）
#    5) 下载模型权重（用 -Model 选，默认 1.7B-Base；权重已在本地就跳过）
#    6) 自检并报告
#
#  用法（在 PowerShell 里，于本文件所在目录）：
#      powershell -ExecutionPolicy Bypass -File .\setup.ps1                    # 1.7B-Base
#      powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Model 0.6b        # 6GB 显卡建议
#      powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Model 1.7b-cv     # 另加预置音色
#      powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Model none        # 权重自己放
#      powershell -ExecutionPolicy Bypass -File .\setup.ps1 -NoFfmpeg          # 不下 ffmpeg
#      powershell -ExecutionPolicy Bypass -File .\setup.ps1 -SelfTest          # 装完顺便验证出声
# =============================================================================
param(
    [string]$PythonExe = '',        # 指定 Python 3.12 解释器；默认自动找 py -3.12 / python
    [ValidateSet('1.7b', '1.7b-cv', '0.6b', 'none')]
    [string]$Model = '1.7b',        # 下哪个权重：1.7b / 1.7b-cv（预置音色）/ 0.6b / none
    [switch]$SkipModel,             # 等同 -Model none
    [switch]$NoFfmpeg,              # 跳过 ffmpeg 下载（PATH 里已有，或想自己放）
    [switch]$SelfTest,              # 额外做一次模型加载自检（约 30 秒）
    [string]$PipIndex = 'https://pypi.tuna.tsinghua.edu.cn/simple',   # 国内镜像，慢可换
    [string]$TorchIndex = 'https://download.pytorch.org/whl/cu126',
    [string]$ModelSource = 'modelscope',  # modelscope | huggingface
    [string]$Proxy = ''             # 例：http://127.0.0.1:7890（下 GitHub 慢时用）
)

$ErrorActionPreference = 'Stop'
# 兼容两种布局：
#   ① 仓库布局  —— 本脚本与 server.py 同级（仓库根就是 audiobook_tool/）
#                  → 模型/venv 放在仓库内 <root>/models、<root>/envs
#   ② 发行包布局 —— 本脚本在 <包根>/audiobook_tool/ 里
#                  → 模型/venv 放在 <包根>/models、<包根>/envs
$Here = $PSScriptRoot
if (Test-Path (Join-Path $Here 'server.py')) { $Pkg = $Here }
else { $Pkg = Split-Path -Parent $Here }
$Venv = Join-Path $Pkg 'envs\audiobook'
$Py   = Join-Path $Venv 'Scripts\python.exe'
$Models = Join-Path $Pkg 'models'

function Step($n, $t) { Write-Host "`n=== [$n] $t ===" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "  OK   $m" -ForegroundColor Green }
function Warn($m) { Write-Host "  WARN $m" -ForegroundColor Yellow }

Step '1/6' '检查 Python'
if (-not $PythonExe) {
    # 优先 py -3.12，其次 python
    $cand = @()
    try { $v = & py -3.12 -c "import sys;print(sys.version.split()[0])" 2>$null; if ($v) { $PythonExe = 'py'; $pyArgs = @('-3.12') } } catch {}
    if (-not $PythonExe) {
        $c = Get-Command python -ErrorAction SilentlyContinue
        if ($c) { $PythonExe = $c.Source; $pyArgs = @() }
    }
} else { $pyArgs = @() }
if (-not $PythonExe) { throw '找不到 Python。请安装 Python 3.12 并加入 PATH，或用 -PythonExe 指定完整路径。' }
if ($PythonExe -eq 'py') { & py -3.12 -c "import sys;print('  Python', sys.version.split()[0], '->', sys.executable)" }
else { & $PythonExe -c "import sys;print('  Python', sys.version.split()[0], '->', sys.executable)" }
Ok "解释器: $PythonExe $($pyArgs -join ' ')"

Step '2/6' '创建 venv（若已存在则复用）'
if (-not (Test-Path $Py)) {
    & $PythonExe @pyArgs -m venv $Venv
    if (-not (Test-Path $Py)) { throw "venv 创建失败: $Venv" }
    Ok "已创建 $Venv"
} else { Ok "已存在，复用 $Venv" }

Step '3/6' '安装依赖'
& $Py -m pip install -q --upgrade pip -i $PipIndex
Write-Host '  - CUDA 版 torch（约 2.5GB，最慢的一步）...'
& $Py -m pip install -q torch==2.13.0 torchaudio==2.11.0 --index-url $TorchIndex
if ($LASTEXITCODE -ne 0) { throw 'torch 安装失败。常见原因：显卡驱动太旧（需要 CUDA 12.x 驱动），或网络到 download.pytorch.org 不通；可加 -TorchIndex 换镜像后重跑。' }
Write-Host '  - 其余依赖...'
& $Py -m pip install -q -r (Join-Path $Pkg 'requirements.txt') -i $PipIndex
if ($LASTEXITCODE -ne 0) { throw 'requirements.txt 安装失败。看上面 pip 的报错；网络问题可加 -PipIndex 换源。' }
Write-Host '  - qwen_tts 源码（本包自带 vendor/Qwen3-TTS）...'
& $Py -m pip install -q -e (Join-Path $Pkg 'vendor\Qwen3-TTS')
if ($LASTEXITCODE -ne 0) { throw 'qwen_tts 安装失败。确认 vendor\Qwen3-TTS 目录完整（git clone 时别用 --depth 1 之外的裁剪参数）。' }
Ok '依赖安装完成'

Step '4/6' '准备 ffmpeg / ffprobe'
# 音视频处理（语速伸缩、章节拼接、loudnorm 两遍法）全部依赖 ffmpeg，
# 原版要求用户自己准备；这里改成自动下载，缺了会直接构建不出可用版本。
$Bin    = Join-Path $Pkg 'bin'
$Ffmpeg = Join-Path $Bin 'ffmpeg.exe'
$Ffprobe= Join-Path $Bin 'ffprobe.exe'
if ($NoFfmpeg) {
    Warn '已按 -NoFfmpeg 跳过：请确保 PATH 里有 ffmpeg/ffprobe，或放到 bin\ 下'
}
elseif ((Test-Path $Ffmpeg) -and (Test-Path $Ffprobe)) {
    Ok "已存在: $Bin"
}
elseif (Get-Command ffmpeg -ErrorAction SilentlyContinue) {
    Ok "PATH 里已有 ffmpeg（$((Get-Command ffmpeg).Source)），不再下载"
}
else {
    New-Item -ItemType Directory -Force $Bin | Out-Null
    $zip = Join-Path $env:TEMP 'audiobook_ffmpeg.zip'
    $urls = @(
        'https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip',
        'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'
    )
    $ProgressPreference = 'SilentlyContinue'   # PS 5.1 下不关进度条会慢十倍
    $got = $false
    foreach ($u in $urls) {
        try {
            Write-Host "  下载 $u"
            Write-Host '    （约 200MB；国内网络可能几分钟到十几分钟，慢就加 -Proxy）'
            $iwr = @{ Uri = $u; OutFile = $zip; UseBasicParsing = $true; TimeoutSec = 900 }
            if ($Proxy) { $iwr['Proxy'] = $Proxy }
            Invoke-WebRequest @iwr
            $got = $true; break
        } catch { Warn "  失败：$($_.Exception.Message)" }
    }
    if ($got) {
        $tmp = Join-Path $env:TEMP ('ffmpeg_x_' + [guid]::NewGuid().ToString('N'))
        try {
            # 用 Expand-Archive（PS 5.1 自带），不依赖 Add-Type 加载 zip 程序集
            Expand-Archive -Path $zip -DestinationPath $tmp -Force
            foreach ($n in 'ffmpeg.exe', 'ffprobe.exe') {
                $hit = Get-ChildItem $tmp -Recurse -Filter $n -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($hit) { Copy-Item $hit.FullName (Join-Path $Bin $n) -Force }
            }
        } catch { Warn "  解压失败：$($_.Exception.Message)" }
        Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
        Remove-Item $zip -Force -ErrorAction SilentlyContinue
        if ((Test-Path $Ffmpeg) -and (Test-Path $Ffprobe)) { Ok "已就绪: $Bin" }
        else { Warn "只拿到部分文件，请手工把 ffmpeg.exe / ffprobe.exe 放到 $Bin" }
    } else {
        Warn "没能自动下载。手工准备：下 win64 版 ffmpeg，把 ffmpeg.exe / ffprobe.exe 放进 $Bin（或装到 PATH）"
    }
}

Step '5/6' '准备模型（权重不在仓库里，需要下载）'
if ($SkipModel -or $Model -eq 'none') {
    Warn '已跳过模型下载：请自己把权重放到 models\ 下（见 docs/模型下载.md），再重跑本脚本做自检'
} else {
    $want = @()
    # 本 fork 默认 1.7B-Base（克隆音色）；-Model 1.7b-cv 再加预置音色模型；显存小就用 0.6b
    if ($Model -in @('1.7b', '1.7b-cv')) { $want += @{ id = 'Qwen/Qwen3-TTS-12Hz-1.7B-Base'; dir = 'Qwen3-TTS-12Hz-1.7B-Base' } }
    if ($Model -eq '1.7b-cv') { $want += @{ id = 'Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice'; dir = 'Qwen3-TTS-12Hz-1.7B-CustomVoice' } }
    if ($Model -eq '0.6b') { $want += @{ id = 'Qwen/Qwen3-TTS-12Hz-0.6B-Base'; dir = 'Qwen3-TTS-12Hz-0.6B-Base' } }

    foreach ($w in $want) {
        $dst = Join-Path $Models $w.dir
        if (Test-Path (Join-Path $dst 'model.safetensors')) { Ok "已存在，跳过: $dst"; continue }
        Write-Host "  下载 $($w.id) → $dst（首次要几分钟）..."
        $snip = @"
import os
from modelscope import snapshot_download
dst = r'$dst'
os.makedirs(os.path.dirname(dst), exist_ok=True)
snapshot_download('$($w.id)', local_dir=dst)
print('done')
"@
        if ($ModelSource -eq 'huggingface') {
            $snip = $snip.Replace('from modelscope import snapshot_download', 'from huggingface_hub import snapshot_download')
        }
        & $Py -c $snip
        if (Test-Path (Join-Path $dst 'model.safetensors')) { Ok "模型就绪: $dst" }
        else { Warn "下载似乎没完成，重跑本脚本，或手工放到 $dst" }
    }

    # CAM++ 声纹（27MB，质检门用）。缺了不影响出声，只是质检降级为"只查时长"。
    $camp = Join-Path $Models 'campplus.onnx'
    if (Test-Path $camp) { Ok "已存在: $camp" }
    else {
        Write-Host '  下载 campplus.onnx（CAM++ 声纹，27MB）...'
        & $Py -c @"
import os, shutil
from modelscope import snapshot_download
tmp = os.path.join(r'$Models', '_campplus_tmp')
p = snapshot_download('iic/CosyVoice2-0.5B', allow_patterns=['campplus.onnx'], local_dir=tmp)
shutil.copy2(os.path.join(p, 'campplus.onnx'), r'$camp')
shutil.rmtree(tmp, ignore_errors=True)
print('done')
"@
        if (Test-Path $camp) { Ok "就绪: $camp" }
        else { Warn '没下到 campplus.onnx：可从 ModelScope 的 iic/CosyVoice2-0.5B 里取 campplus.onnx 放到 models\（缺失只影响质检门）' }
    }
}

Step '6/6' '自检'
$check = Join-Path $Pkg 'selfcheck.py'
if (-not (Test-Path $check)) { $check = Join-Path $Pkg 'audiobook_tool\selfcheck.py' }
if (Test-Path $check) {
    & $Py $check
    if ($LASTEXITCODE -ne 0) { Warn '自检有未通过项，请按上面 MISS / !! 逐条排查' }
    else { Ok '自检全部通过' }
} else { Warn '未找到 selfcheck.py，跳过' }

if ($SelfTest) {
    Write-Host "`n=== 附加自检：加载模型并合成一句话（约 30 秒） ==="
    $st = Join-Path $Pkg 'selftest_model.py'
    if (-not (Test-Path $st)) { $st = Join-Path $Pkg 'audiobook_tool\selftest_model.py' }
    if (Test-Path $st) {
        & $Py $st
        if (Test-Path (Join-Path $Pkg '_selftest.wav')) { Ok '模型自检通过（可播放 _selftest.wav 听一下）' }
    } else { Warn '未找到 selftest_model.py，跳过' }
}

Write-Host "`n安装流程结束。启动界面：" -ForegroundColor Cyan
if ($Pkg -eq $Here) {
    Write-Host "    python server.py"
    Write-Host "  或双击: $Here\start_ui.bat"
} else {
    Write-Host "    powershell -ExecutionPolicy Bypass -File `"$Pkg\audiobook_tool\start_ui.ps1`""
    Write-Host "  或双击: $Pkg\audiobook_tool\start_ui.bat"
}
Write-Host "  界面地址: http://127.0.0.1:7860`n"
