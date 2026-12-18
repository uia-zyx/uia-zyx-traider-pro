#requires -Version 3.0
<#
.SYNOPSIS
    Выгружает весь исходный код API и UI Traider Pro в один текстовый файл.

.DESCRIPTION
    Обходит репозиторий (Python-бэкенд, Vue/TS-фронтенд, тесты, скрипты,
    документацию и конфигурацию), записывает каждый текстовый файл в один
    UTF-8-файл (без BOM) с разделителями «FILE: <путь>» и отдельно сообщает,
    что именно осталось за пределами выгрузки.

    Выгрузка проверяет сама себя: после записи число заголовков FILE: сверяется
    с числом собранных файлов, и при расхождении скрипт завершается с ошибкой.
    Каждый пропущенный файл попадает в отчёт с причиной, поэтому утверждение
    «весь код API и UI внутри» — это проверка, а не обещание.

    Не требует Docker, git и Python — только PowerShell.

.PARAMETER OutFile
    Путь к результату. По умолчанию project-code.txt в корне репозитория.

.PARAMETER Root
    Корень репозитория. По умолчанию — каталог, в котором лежит сам скрипт.

.PARAMETER NoContents
    Не печатать оглавление (полезно для очень больших деревьев).

.EXAMPLE
    .\dump-code.ps1

.EXAMPLE
    .\dump-code.ps1 -OutFile 'C:\Temp\traider-code.txt'
#>
[CmdletBinding()]
param(
    [string]$OutFile = 'project-code.txt',
    [string]$Root = '',
    [switch]$NoContents
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# ---------------------------------------------------------------------------
# Настройки обхода
# ---------------------------------------------------------------------------

#: Каталоги, которые не обходятся целиком: сгенерированное, служебное, данные.
$SkipDirs = @(
    '.git', '.idea', '.mypy_cache', '.pytest_cache', '.ruff_cache', '.ui-review',
    '.venv', '.vscode', '__pycache__', 'coverage', 'dist', 'htmlcov', 'node_modules',
    'var', 'bin', 'obj', 'target'
)

#: Расширения, которые считаются исходным кодом.
$IncludeExtensions = @(
    '.py', '.vue', '.ts', '.tsx', '.js', '.mjs', '.cjs', '.css', '.scss', '.sass',
    '.html', '.json', '.md', '.markdown', '.yml', '.yaml', '.toml', '.ini', '.cfg',
    '.sql', '.sh', '.ps1', '.psm1', '.bat', '.cmd', '.txt', '.env', '.example',
    '.dockerfile', '.graphql', '.proto', '.svg', '.patch', '.diff', '.xml', '.csv'
)

#: Файлы без расширения (или с расширением вне списка), которые всё равно нужны.
$IncludeNames = @(
    'Dockerfile', 'Makefile', 'LICENSE', 'NOTICE', '.gitignore', '.dockerignore',
    '.env.example', '.editorconfig', '.nvmrc', '.python-version'
)

#: Сгенерированное и служебное: в выгрузку не идёт, но попадает в отчёт.
$SkipNames = @(
    'package-lock.json', 'uv.lock', 'yarn.lock', 'pnpm-lock.yaml',
    'project-code.txt', 'dump-code.ps1'
)

#: Двоичные расширения — перечисляются в отчёте, но не читаются.
$BinaryExtensions = @(
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico', '.bmp', '.pdf',
    '.parquet', '.sqlite3', '.db', '.zip', '.gz', '.tar', '.whl', '.so', '.dll',
    '.exe', '.woff', '.woff2', '.ttf', '.otf', '.mp4', '.webm', '.lock', '.pem'
)

# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

function Resolve-RepoRoot {
    param([string]$Value)

    $candidate = $Value
    if ([string]::IsNullOrWhiteSpace($candidate)) {
        $candidate = $PSScriptRoot
    }
    if ([string]::IsNullOrWhiteSpace($candidate)) {
        $candidate = (Get-Location).ProviderPath
    }
    $full = [System.IO.Path]::GetFullPath($candidate)
    if (-not (Test-Path -LiteralPath $full -PathType Container)) {
        throw "Каталог репозитория не найден: $full"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $full 'packages') -PathType Container) -and
        -not (Test-Path -LiteralPath (Join-Path $full 'apps') -PathType Container)) {
        throw "Это не похоже на корень проекта: нет ни packages/, ни apps/ — $full"
    }
    if (-not $full.EndsWith([System.IO.Path]::DirectorySeparatorChar)) {
        $full += [System.IO.Path]::DirectorySeparatorChar
    }
    return $full
}

function Get-RelativePath {
    param([string]$BaseWithSeparator, [string]$FullName)

    if (-not $FullName.StartsWith($BaseWithSeparator, [System.StringComparison]::OrdinalIgnoreCase)) {
        return $FullName
    }
    return $FullName.Substring($BaseWithSeparator.Length).Replace('\', '/')
}

function Test-SpecialName {
    param([string]$Name)
    return ($IncludeNames -contains $Name) -or ($Name -like 'Dockerfile*') -or ($Name -like '*.Dockerfile')
}

function Read-SourceText {
    <#
        Читает файл как UTF-8 с автоопределением BOM, убирает BOM и приводит
        переводы строк к LF. Возвращает $null, если файл не является текстом.
    #>
    param([string]$Path)

    try {
        $reader = New-Object System.IO.StreamReader($Path, [System.Text.Encoding]::UTF8, $true)
        try {
            $text = $reader.ReadToEnd()
        }
        finally {
            $reader.Dispose()
        }
    }
    catch {
        return $null
    }
    if ($text.IndexOf([char]0) -ge 0) {
        return $null
    }
    if ($text.Length -gt 0 -and $text[0] -eq [char]0xFEFF) {
        $text = $text.Substring(1)
    }
    $text = $text.Replace("`r`n", "`n").Replace("`r", "`n")
    return $text
}

function Get-SkipReason {
    param([System.IO.FileInfo]$File)

    $name = $File.Name
    $ext = $File.Extension.ToLowerInvariant()
    if ($SkipNames -contains $name) { return 'сгенерированный или служебный файл' }
    if ($File.Length -eq 0) { return 'пустой файл-заглушка' }
    if ($BinaryExtensions -contains $ext) { return "двоичный или секретный ресурс ($ext)" }
    if (($IncludeExtensions -notcontains $ext) -and -not (Test-SpecialName $name)) {
        if ($ext -eq '') { return 'файл без расширения вне списка' }
        return "расширение вне списка ($ext)"
    }
    return 'не читается как текст'
}

function Get-GitCommit {
    param([string]$RootWithSeparator)

    try {
        $head = Join-Path $RootWithSeparator '.git/HEAD'
        if (-not (Test-Path -LiteralPath $head -PathType Leaf)) { return 'нет данных' }
        $text = ([System.IO.File]::ReadAllText($head)).Trim()
        if (-not $text.StartsWith('ref: ')) { return $text.Substring(0, [Math]::Min(12, $text.Length)) }
        $refPath = Join-Path $RootWithSeparator ('.git/' + $text.Substring(5).Trim())
        if (Test-Path -LiteralPath $refPath -PathType Leaf) {
            $sha = ([System.IO.File]::ReadAllText($refPath)).Trim()
            return $sha.Substring(0, [Math]::Min(12, $sha.Length))
        }
        $packed = Join-Path $RootWithSeparator '.git/packed-refs'
        if (Test-Path -LiteralPath $packed -PathType Leaf) {
            $target = $text.Substring(5).Trim()
            foreach ($line in [System.IO.File]::ReadAllLines($packed)) {
                if ($line.EndsWith($target)) { return $line.Split(' ')[0].Substring(0, 12) }
            }
        }
    }
    catch {
        return 'нет данных'
    }
    return 'нет данных'
}

function Format-Count {
    param([long]$Value)
    return $Value.ToString('N0', [System.Globalization.CultureInfo]::GetCultureInfo('ru-RU'))
}

# ---------------------------------------------------------------------------
# Сбор файлов
# ---------------------------------------------------------------------------

$root = Resolve-RepoRoot -Value $Root
$outPath = $OutFile
if (-not [System.IO.Path]::IsPathRooted($outPath)) {
    $outPath = Join-Path $root $outPath
}
$outPath = [System.IO.Path]::GetFullPath($outPath)

$included = New-Object System.Collections.ArrayList
$excluded = New-Object System.Collections.ArrayList
$excludedDirs = New-Object System.Collections.ArrayList

function Add-Tree {
    param([string]$Directory)

    $directoryInfo = New-Object System.IO.DirectoryInfo($Directory)

    foreach ($sub in ($directoryInfo.GetDirectories() | Sort-Object Name)) {
        if ($SkipDirs -contains $sub.Name) {
            [void]$excludedDirs.Add((Get-RelativePath $root $sub.FullName))
            continue
        }
        Add-Tree -Directory $sub.FullName
    }

    foreach ($file in ($directoryInfo.GetFiles() | Sort-Object Name)) {
        if ($file.FullName.Equals($outPath, [System.StringComparison]::OrdinalIgnoreCase)) {
            continue
        }
        $relative = Get-RelativePath $root $file.FullName
        $ext = $file.Extension.ToLowerInvariant()
        $allowed = ($IncludeExtensions -contains $ext) -or (Test-SpecialName $file.Name)

        if (-not $allowed -or ($SkipNames -contains $file.Name)) {
            $reason = Get-SkipReason -File $file
            [void]$excluded.Add([pscustomobject]@{ Path = $relative; Reason = $reason; Size = $file.Length })
            continue
        }

        $text = Read-SourceText -Path $file.FullName
        if ($null -eq $text) {
            [void]$excluded.Add([pscustomobject]@{
                Path = $relative; Reason = 'двоичное содержимое'; Size = $file.Length
            })
            continue
        }
        $lines = if ($text.Length -eq 0) { 0 } else { $text.Split("`n").Length }
        [void]$included.Add([pscustomobject]@{
            Path = $relative
            FullName = $file.FullName
            Text = $text
            Bytes = $file.Length
            Lines = $lines
        })
    }
}

Add-Tree -Directory $root

if ($included.Count -eq 0) {
    throw "Не найдено ни одного исходного файла в $root"
}

$included = @($included | Sort-Object Path)

# ---------------------------------------------------------------------------
# Отчёт о составе
# ---------------------------------------------------------------------------

function Get-AreaCount {
    param([string]$Prefix, [switch]$ExcludeTests)

    $count = 0
    foreach ($item in $included) {
        if (-not $item.Path.StartsWith($Prefix, [System.StringComparison]::OrdinalIgnoreCase)) { continue }
        if ($ExcludeTests -and $item.Path.StartsWith('packages/core/tests/', [System.StringComparison]::OrdinalIgnoreCase)) {
            continue
        }
        $count++
    }
    return $count
}

$areas = @(
    [pscustomobject]@{ Label = 'API (Python)';   Count = (Get-AreaCount 'packages/core/traider/' -ExcludeTests) },
    [pscustomobject]@{ Label = 'Тесты API';      Count = (Get-AreaCount 'packages/core/tests/') },
    [pscustomobject]@{ Label = 'UI (Vue/TS)';    Count = (Get-AreaCount 'apps/web/') },
    [pscustomobject]@{ Label = 'Скрипты';        Count = (Get-AreaCount 'scripts/') },
    [pscustomobject]@{ Label = 'Документация';   Count = (Get-AreaCount 'docs/') },
    [pscustomobject]@{ Label = 'Комплект аудита'; Count = (Get-AreaCount 'Traider_Pro_Agent_Kit/') }
)
$areaSum = 0
foreach ($area in $areas) { $areaSum += $area.Count }
$otherCount = $included.Count - $areaSum
if ($otherCount -lt 0) { $otherCount = 0 }

$totalBytes = 0
$totalLines = 0
foreach ($item in $included) {
    $totalBytes += $item.Text.Length
    $totalLines += $item.Lines
}

# ---------------------------------------------------------------------------
# Запись
# ---------------------------------------------------------------------------

$stamp = (Get-Date).ToUniversalTime().ToString('yyyy-MM-dd HH:mm:ss')
$commit = Get-GitCommit -RootWithSeparator $root
$separator = '=' * 80
$sb = New-Object System.Text.StringBuilder

[void]$sb.Append("Traider Pro — исходный код API и UI`n")
[void]$sb.Append("Сформировано: $stamp UTC`n")
[void]$sb.Append("Коммит: $commit`n")
[void]$sb.Append("Корень: $root`n")
[void]$sb.Append("Файлов: $($included.Count); строк: $(Format-Count $totalLines); символов: $(Format-Count $totalBytes)`n")
[void]$sb.Append("Кодировка: UTF-8 без BOM; переводы строк приведены к LF`n")
[void]$sb.Append("$separator`n`n")

[void]$sb.Append("СОСТАВ ВЫГРУЗКИ`n")
[void]$sb.Append("$separator`n`n")
[void]$sb.Append("| Раздел | Файлов |`n|---|---|`n")
foreach ($area in $areas) {
    [void]$sb.Append("| $($area.Label) | $($area.Count) |`n")
}
[void]$sb.Append("| Прочее (корень, конфигурация) | $otherCount |`n")
[void]$sb.Append("| **Всего** | **$($included.Count)** |`n`n")

if ($excludedDirs.Count -gt 0) {
    [void]$sb.Append("Не обходятся целиком: " + (($excludedDirs | Sort-Object) -join ', ') + "`n`n")
}

if ($excluded.Count -gt 0) {
    [void]$sb.Append("Исключённые файлы (полный список, с причиной):`n`n")
    foreach ($item in ($excluded | Sort-Object Path)) {
        [void]$sb.Append("- $($item.Path) — $($item.Reason)`n")
    }
    [void]$sb.Append("`n")
}
else {
    [void]$sb.Append("Исключённых файлов нет.`n`n")
}

if (-not $NoContents) {
    [void]$sb.Append("ОГЛАВЛЕНИЕ`n")
    [void]$sb.Append("$separator`n`n")
    [void]$sb.Append("| Файл | Строк | Байт |`n|---|---:|---:|`n")
    foreach ($item in $included) {
        [void]$sb.Append("| $($item.Path) | $($item.Lines) | $($item.Bytes) |`n")
    }
    [void]$sb.Append("`n")
}

[void]$sb.Append("$separator`n")
[void]$sb.Append("ИСХОДНЫЙ КОД`n")
[void]$sb.Append("$separator`n")

foreach ($item in $included) {
    [void]$sb.Append("`n$separator`n")
    [void]$sb.Append("FILE: $($item.Path)`n")
    [void]$sb.Append("$separator`n")
    [void]$sb.Append($item.Text)
    if (-not $item.Text.EndsWith("`n")) {
        [void]$sb.Append("`n")
    }
}

$encoding = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($outPath, $sb.ToString(), $encoding)

# ---------------------------------------------------------------------------
# Самопроверка
# ---------------------------------------------------------------------------

$written = [System.IO.File]::ReadAllText($outPath)
$headerCount = [regex]::Matches($written, '(?m)^FILE: ').Count
$size = (Get-Item -LiteralPath $outPath).Length

Write-Host ("Wrote {0} files ({1} lines, {2} chars) -> {3}" -f `
        $included.Count, (Format-Count $totalLines), (Format-Count $totalBytes), $outPath)
Write-Host ("Excluded: {0} files, {1} directories" -f $excluded.Count, $excludedDirs.Count)

if ($headerCount -ne $included.Count) {
    Write-Error ("Self-check failed: {0} FILE headers for {1} collected files" -f `
            $headerCount, $included.Count)
    exit 1
}

Write-Host ("Self-check ok: {0} FILE headers match {1} collected files, {2} bytes on disk" -f `
        $headerCount, $included.Count, $size)
exit 0
