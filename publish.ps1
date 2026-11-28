# =============================================================================
#  一条命令完成「发布到自己的 GitHub」：校验 → 提交 → fork → 推送
#
#  用法（在仓库根目录）：
#      powershell -ExecutionPolicy Bypass -File .\publish.ps1
#      powershell -ExecutionPolicy Bypass -File .\publish.ps1 -User 你的GitHub用户名
#      powershell -ExecutionPolicy Bypass -File .\publish.ps1 -User xxx -HttpProxy 127.0.0.1:7890
#
#  它做四件事：
#    1) 隐私自检：扫一遍要提交的文件里有没有本机绝对路径、密钥、私人书目/音频名，命中就停；
#    2) 提交：工作区的改动打成一个 commit（作者信息缺失时现场问一次，只写进本仓库配置）；
#    3) fork：装了 GitHub CLI 且已登录就用 gh 自动 fork，否则打开 fork 页面让你点一下；
#    4) 推送：把本次提交推到 fork 仓库的 main，并打印对比链接。
#
#  它**不会**创建 Pull Request，也不会动上游仓库（除非你加 -PullRequest）。
# =============================================================================
param(
    [string]$User = '',              # 你的 GitHub 用户名
    [string]$ForkName = 'audiobook-tool-studio',   # fork 后的仓库名（可自定义；gh 支持 fork 时直接改名）
    [string]$Upstream = 'ste1lifex/audiobook-tool',
    [string]$Branch = 'main',        # 推到 fork 的哪个分支
    [string]$Message = '',           # 自定义 commit 信息
    [string]$HttpProxy = '',         # 例：127.0.0.1:7890
    [switch]$PullRequest,            # fork 推送后顺便用 gh 开 PR
    [switch]$DryRun,                 # 只做检查并显示会提交什么，不提交、不 fork、不推送
    [switch]$Force                   # 隐私自检有命中也不停（不建议）
)

$ErrorActionPreference = 'Stop'
function Step($n, $t) { Write-Host "`n=== [$n] $t ===" -ForegroundColor Cyan }
function Ok($m) { Write-Host "  OK   $m" -ForegroundColor Green }
function Warn($m) { Write-Host "  WARN $m" -ForegroundColor Yellow }
function Die($m) { Write-Host "  FAIL $m" -ForegroundColor Red; exit 1 }

$Root = $PSScriptRoot
Set-Location $Root
if (-not (Test-Path (Join-Path $Root 'server.py'))) { Die '请在仓库根目录（有 server.py 的那层）运行本脚本' }

# ── 0. git 可用性 ───────────────────────────────────────────────────────────
Step '0/5' '检查 git'
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Die '没找到 git，请先安装 https://git-scm.com/download/win' }
$gitArgs = @()
if ($HttpProxy) { $gitArgs = @('-c', "http.proxy=http://$HttpProxy") }
& git @gitArgs rev-parse --git-dir *> $null
if ($LASTEXITCODE -ne 0) {
    Die '当前目录不是 git 仓库。请先用 `git clone <你的 fork 或上游>` 建仓库，再把文件放进去。'
}
Ok ("git " + (& git --version))

# ── 1. 隐私自检 ─────────────────────────────────────────────────────────────
Step '1/5' '隐私自检（本机路径 / 密钥 / 私人素材名）'
& git add -A
# --diff-filter=ACMR：只看真正要提交的（新增/修改/复制/重命名），
# 排除本次的删除项——否则刚被删掉的敏感文件还会被当成「要提交」而误报
$files = & git diff --cached --name-only --diff-filter=ACMR
if (-not $files) { Warn '没有待提交的改动（可能已经提交过了）' }
$patterns = @(
    'C:\\Users\\',
    'C:/Users/',
    'AppData\\Local',
    'sk-[A-Za-z0-9]{16,}',
    'ghp_[A-Za-z0-9]{20,}',
    'AKIA[0-9A-Z]{16}',
    'BEGIN (RSA|OPENSSH) PRIVATE KEY'
)
# 文档里常把「C:\Program Files」当反例写（"别放这里"），对 .md/.txt 跳过这条；
# 代码/脚本里出现才算真路径泄漏。
$pathPattern = 'C:\\Program Files'
$hits = @()
foreach ($f in $files) {
    if (-not (Test-Path $f -PathType Leaf)) { continue }
    if ($f -eq 'publish.ps1') { continue }        # 本脚本里就写着这些模式串，别自己抓自己
    if ($f -match '\.(png|jpg|jpeg|gif|mp3|wav|flac|onnx|safetensors|zip|exe|pyc)$') { continue }
    $text = Get-Content -LiteralPath $f -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
    if (-not $text) { continue }
    foreach ($p in $patterns) {
        if ($text -match $p) { $hits += "$f  ←  $p" }
    }
    if ($f -notmatch '\.(md|txt)$' -and $text -match $pathPattern) { $hits += "$f  ←  $pathPattern" }
}
# 参考音频 / 成品音频 / 输入电子书不该被提交
$bad = $files | Where-Object { $_ -match '^(reference_audio|output|work|input)/' -and $_ -notmatch '\.(txt|md)$' }
if ($bad) { $hits += ($bad | ForEach-Object { "$_  ←  不该提交的素材" }) }

# 评测报告里的「具体书名」也是隐私：原版承诺逐文件清单不公开，但上游漏排除了
# consistency2_<书名>_*.json（文件名和 "book" 字段都带书名）。这里按「报告目录里出现中文文件名」拦。
$bookish = $files | Where-Object { $_ -match '^tts_eval/' -and $_ -match '[\u4e00-\u9fa5]' }
if ($bookish) { $hits += ($bookish | ForEach-Object { "$_  ←  文件名带中文，可能是书名（评测报告不该含具体书名）" }) }

# 硬性拦截：模型权重 / 音频 / 电子书 / 大文件一律不许进仓库
# （GitHub 单文件上限 100MB、单个仓库也放不下几 GB 权重；权重由 setup.ps1 下载）
$denyExt = '\.(safetensors|onnx|ckpt|pth|gguf|bin|mp3|wav|flac|m4b|mp4|epub|mobi|azw3|zip|7z|exe)$'
$big = @()
foreach ($f in $files) {
    if (-not (Test-Path $f -PathType Leaf)) { continue }
    $len = (Get-Item $f).Length
    if ($len -gt 5MB -or $f -match $denyExt) { $big += ("{0}  {1:N1} MB" -f $f, ($len / 1MB)) }
}
if ($big) {
    $big | ForEach-Object { Warn "不许入库: $_" }
    if (-not $Force) {
        Write-Host "`n  模型权重/音频/电子书请留在本地（权重用 setup.ps1 或 docs/模型下载.md 下载），" -ForegroundColor Red
        Write-Host "  确认无误可加 -Force 跳过这条检查。" -ForegroundColor Red
        exit 3
    }
}

if ($hits) {
    $hits | Select-Object -Unique | ForEach-Object { Warn $_ }
    if (-not $Force) {
        Write-Host "`n  上面这些命中要么是真的隐私，要么是误报。" -ForegroundColor Yellow
        Write-Host "  确认没问题可以加 -Force 继续；也可以先 git reset 把文件撤出暂存区。" -ForegroundColor Yellow
        exit 2
    }
} else { Ok '没有命中' }

if ($DryRun) {
    Write-Host "`n  待提交的文件（$($files.Count) 个）：" -ForegroundColor Cyan
    $files | ForEach-Object { Write-Host "    $_" }
    Ok '-DryRun：检查全部通过；没有提交、没有 fork、没有推送'
    exit 0
}

# ── 2. 身份与提交 ───────────────────────────────────────────────────────────
Step '2/5' '提交'
$name = & git config user.name
$email = & git config user.email
if (-not $name -or -not $email) {
    Warn '这个仓库还没配置作者信息（只写进本仓库，不影响全局）'
    if (-not $User) { $User = Read-Host '  你的 GitHub 用户名' }
    $name = Read-Host "  提交署名（回车用 $User）"
    if (-not $name) { $name = $User }
    & git config --local user.name $name
    & git config --local user.email "$User@users.noreply.github.com"
    Ok "已设置 user.name=$name  user.email=$User@users.noreply.github.com"
}
if ($files) {
    if (-not $Message) {
        $Message = "重做界面与工作流：四页签、试听一句话、书库试听、多音字词表；修复缓存指纹与拼接判断"
    }
    & git @gitArgs commit -q -m $Message
    if ($LASTEXITCODE -ne 0) { Die '提交失败（看上面的 git 输出）' }
    Ok "已提交：$(& git log --oneline -1)"
} else { Ok '无需提交' }

# ── 3. fork ─────────────────────────────────────────────────────────────────
Step '3/5' '准备 fork'
if (-not $User) {
    $originUrl = & git remote get-url origin 2>$null
    if ($originUrl -match 'github\.com[:/]([^/]+)/([^/.]+)') {
        $User = $Matches[1]
        if ($User -eq ($Upstream -split '/')[0]) { $User = '' } else { Ok "从 origin 推断用户名：$User" }
    }
}
$gh = Get-Command gh -ErrorAction SilentlyContinue
if ($gh -and (& gh auth status 2>&1 | Select-String -Quiet 'Logged in')) {
    if (-not $User) { $User = (& gh api user --jq .login) }
    # --fork-name：fork 的同时把仓库改成自己的名字（GitHub 允许重命名 fork，fork 关系不变）
    & gh repo fork $Upstream --fork-name $ForkName --remote=false 2>&1 |
        ForEach-Object { Write-Host "  $_" }
    Ok "已确保 fork 存在：$User/$ForkName"
} else {
    Write-Host '  没装 GitHub CLI（或没登录）。请在浏览器里点一下「Fork」：' -ForegroundColor Yellow
    Write-Host "     https://github.com/$Upstream/fork" -ForegroundColor Yellow
    Start-Process "https://github.com/$Upstream/fork"
    Write-Host "  Fork 出来会叫 audiobook-tool。想改名叫 $ForkName：" -ForegroundColor Yellow
    Write-Host "     仓库首页 → Settings → Repository name → 改成 $ForkName → Rename" -ForegroundColor Yellow
    Write-Host '     （改名不影响 fork 关系，旧地址 GitHub 会自动跳转）' -ForegroundColor DarkGray
    if (-not $User) { $User = Read-Host '  Fork 完成后，输入你的 GitHub 用户名' }
    if (-not $User) { Die '缺少用户名，无法继续' }
}
if (-not $User) { Die '缺少用户名，无法继续' }

# ── 4. 推送 ─────────────────────────────────────────────────────────────────
Step '4/5' '推送到 fork'
$url = "https://github.com/$User/$ForkName.git"
& git remote remove origin 2>$null
& git remote add origin $url
Ok "origin → $url"
& git @gitArgs push -u origin "HEAD:$Branch"
if ($LASTEXITCODE -ne 0) {
    Warn '推送失败。常见原因：没登录（会弹窗让你登录）、网络不通（试试 -HttpProxy 127.0.0.1:7890）'
    exit 1
}
Ok '推送完成'

# ── 5. 仓库 About 区 ────────────────────────────────────────────────────────
# 说明页 = README.md 的渲染结果（推送上去就有）；
# 介绍页顶部那块 About（简介 + 标签）**不来自仓库文件**，不单独设置就一直是空的。
# 简介用英文：避开 Windows 控制台代码页把中文参数传给 gh 时乱码。
Step '5/5' '设置仓库 About（简介与标签）'
$Desc = 'Turn ebooks into cloned-voice audiobooks fully offline (Qwen3-TTS + per-chunk QC). Redesigned UI with instant voice preview. Model weights are downloaded separately.'
$Topics = @('audiobook', 'tts', 'text-to-speech', 'qwen3-tts', 'voice-cloning',
            'windows', 'gpu', 'fastapi', 'epub', 'local-first')
$ghOk = $false
if ($gh) { $ghOk = & gh auth status 2>&1 | Select-String -Quiet 'Logged in' }
if ($ghOk) {
    & gh repo edit "$User/$ForkName" --description $Desc --add-topic ($Topics -join ',') 2>&1 |
        ForEach-Object { Write-Host "  $_" }
    if ($LASTEXITCODE -eq 0) { Ok '已设置 About：简介 + 10 个标签' }
    else { Warn 'About 设置失败（不影响代码），可照下面的内容在网页上手填' }
}
if (-not $ghOk -or $LASTEXITCODE -ne 0) {
    Write-Host '  手动填（仓库首页右上角齿轮 → About）：' -ForegroundColor Yellow
    Write-Host "    简介: $Desc"
    Write-Host "    标签: $($Topics -join ', ')"
}
Write-Host '  分享卡片（可选）：Settings → Social preview → 上传 docs/social-preview.png' -ForegroundColor DarkGray
Write-Host '  说明：About 简介/标签和分享卡片都**不在仓库文件里**，只能在这两处设置。' -ForegroundColor DarkGray

Write-Host "`n  你的仓库:  https://github.com/$User/$ForkName" -ForegroundColor Cyan
Write-Host "  和上游对比: https://github.com/$User/$ForkName/compare/$($Upstream -split '/')[0]:main...$Branch" -ForegroundColor Cyan
Write-Host "  发 Release: https://github.com/$User/$ForkName/releases/new（产物见 dist\）" -ForegroundColor DarkGray

if ($PullRequest) {
    if ($gh) { & gh pr create --repo $Upstream --head "$User`:$Branch" --title '界面与工作流重做 + 试听一句话' --body '见 README 的「相对原版改了什么」。' }
    else { Warn '没装 gh，无法自动开 PR；用上面的对比链接手点即可' }
}
