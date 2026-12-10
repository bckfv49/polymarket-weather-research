param([switch]$NoOpen)
$ErrorActionPreference = 'Stop'
try {
    $projectRoot = Split-Path -Parent $PSScriptRoot
    $outDir = Join-Path $projectRoot 'outputs'
    $connectionPath = Join-Path $projectRoot 'server.local.json'
    if (!(Test-Path -LiteralPath $connectionPath)) { throw 'Создайте server.local.json по примеру server.example.json для своего сервера.' }
    $connection = Get-Content -LiteralPath $connectionPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $serverTarget = $connection.target
    $keyPath = Join-Path $projectRoot $connection.key
    $hostsPath = Join-Path $projectRoot $connection.knownHosts
    New-Item -ItemType Directory -Path $outDir -Force | Out-Null
    if (!(Test-Path -LiteralPath $keyPath)) { throw 'Не найден ключ доступа к серверу. Откройте файл из исходной папки проекта.' }
    $sshArgs = @('-i', $keyPath, '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', "UserKnownHostsFile=$hostsPath", '-o', 'ConnectTimeout=15')
    Write-Host 'Получаю свежие результаты трёх ботов с сервера...'
    $serviceState = & ssh @sshArgs $serverTarget 'systemctl show weatherbot weatherbot-early weatherbot-intraday -p Id -p ActiveState -p MainPID' 2>&1
    if ($LASTEXITCODE -ne 0) { throw "Не удалось подключиться к серверу: $serviceState" }
    foreach ($profile in @('main','early','intraday')) {
        $serverFolder = if ($profile -eq 'main') { 'weatherbot' } elseif ($profile -eq 'early') { 'weatherbot-early' } else { 'weatherbot-intraday' }
        $fileName = if ($profile -eq 'main') { 'SERVER_REPORT.md' } elseif ($profile -eq 'early') { 'EARLY_SERVER_REPORT.md' } else { 'INTRADAY_SERVER_REPORT.md' }
        $destination = Join-Path $outDir $fileName
        $temporary = "$destination.download"
        & scp @sshArgs "${serverTarget}:/opt/$serverFolder/outputs/REPORT.md" $temporary
        if ($LASTEXITCODE -ne 0) { throw "Не удалось скачать отчёт $profile. Старые файлы не считаются свежими." }
        Move-Item -LiteralPath $temporary -Destination $destination -Force
    }
    $mainText = Get-Content -LiteralPath (Join-Path $outDir 'SERVER_REPORT.md') -Raw -Encoding UTF8
    $earlyText = Get-Content -LiteralPath (Join-Path $outDir 'EARLY_SERVER_REPORT.md') -Raw -Encoding UTF8
    $intradayText = Get-Content -LiteralPath (Join-Path $outDir 'INTRADAY_SERVER_REPORT.md') -Raw -Encoding UTF8
    function Read-Field([string]$body, [string]$pattern) {
        $match = [regex]::Match($body, $pattern)
        if (!$match.Success) { throw 'Формат подробного отчёта изменился. Краткая сводка не создана, чтобы не показать неверные цифры.' }
        return $match.Groups[1].Value
    }
    function Money([string]$value) {
        $number = [double]::Parse($value, [Globalization.CultureInfo]::InvariantCulture)
        return '$' + $number.ToString('0.00', [Globalization.CultureInfo]::InvariantCulture)
    }
    function Short-Report([string]$title, [string]$unit, [string]$body) {
        $state = 'состояние неизвестно'
        foreach ($block in (($serviceState -join "`n") -split '\n\s*\n')) {
            if ($block -match ('(?m)^Id=' + [regex]::Escape($unit) + '\r?$')) {
                $rawState = Read-Field $block '(?m)^ActiveState=([^\r\n]+)'
                $state = if ($rawState -eq 'active') { 'работает' } else { 'не работает нормально (' + $rawState + ')' }
            }
        }
        $cash = Money (Read-Field $body 'Свободный баланс: \$([+-]?[0-9.]+)\.')
        $pnl = Money (Read-Field $body 'Реализованный результат после комиссии: \$([+-]?[0-9.]+)\.')
        $buys = Read-Field $body 'Покупок: (\d+)'
        $closed = Read-Field $body 'рассчитано: (\d+)'
        $opened = Read-Field $body 'позиций: (\d+)'
        $intraday = $unit -eq 'weatherbot-intraday.service'
        $sample = if (!$intraday) { Read-Field $body 'Последняя использованная выборка ошибок: (\d+/\d+) дней' } else { '' }
        $lastSuccess = Read-Field $body 'Последний полностью успешный сбор: ([^\r\n]+)'
        $dataState = 'успешного сбора ещё не было'
        if ($lastSuccess -ne 'ещё не было') {
            $last = [DateTimeOffset]::Parse($lastSuccess, [Globalization.CultureInfo]::InvariantCulture)
            $moscow = [TimeZoneInfo]::ConvertTimeBySystemTimeZoneId($last, 'Russian Standard Time')
            $dataState = $moscow.ToString('dd.MM HH:mm') + ' МСК'
            if (([DateTimeOffset]::UtcNow - $last).TotalMinutes -gt 20) { $dataState += ' — данные давно не обновлялись, нужна проверка' }
        }
        $note = if ($buys -eq '0') { 'Сделок пока нет. Нужны история для обучения и подходящая цена.' } else { 'Новые сделки появятся только при подходящих условиях.' }
        $history = "История на последнем решении: $sample подходящих дней."
        if (!$intraday -and $body -match 'Подтверждённых дней с заранее записанным прогнозом: (\d+)') {
            $history = "Накоплено подтверждённых дней: $($Matches[1]). В выборке последнего решения: $sample."
        }
        $comparison = @()
        if (!$intraday -and $body -match '(?m)^Сравнение 3 и 6 часов: ([^\r\n]+)') {
            $comparison += "Точность 3 ч и 6 ч: $($Matches[1])"
            $comparison += 'История для сравнения: ' + (Read-Field $body 'История в последнем параллельном прогнозе: ([^\r\n]+)')
        }
        if ($intraday) {
            $history = 'Без ожидания 14/30 дней. Проверяет сигналы каждые 15 минут; прибыльность пока не доказана.'
            $note = 'До $5 на вход и $10 суммарно на событие. Сделки только при подходящей цене и свежих данных.'
            if ($body -match 'исполнение v2') {
                $pending = Read-Field $body 'ожидают исполнения: (\d+)'
                $feedState = Read-Field $body 'Лента сделок: ([^\r\n]+)'
                $history = "Лимитных заявок и выходов в ожидании: $pending. Лента: $feedState"
                $note = 'Версия 2: лимитные покупки, частичные выходы и объединение YES/NO. Все деньги виртуальные.'
            }
        }
        $lines = @(
            $title,
            "Бот: $state. Последний успешный сбор: $dataState.",
            "Свободно: $cash | Результат закрытых сделок: $pnl",
            "Сделок: $buys | Завершено: $closed | Открыто: $opened",
            $history
        )
        return ($lines + $comparison + @($note)) -join "`r`n"
    }
    $summary = @(
        'РЕЗУЛЬТАТЫ ПОГОДНЫХ БОТОВ',
        ('Скачано: ' + (Get-Date -Format 'dd.MM.yyyy HH:mm:ss zzz')),
        'Только виртуальные деньги. Каждый режим имеет собственный депозит $1000 и лимит $10 на событие.',
        '', (Short-Report 'ОСНОВНОЙ — порог 30 дней' 'weatherbot.service' $mainText),
        '', (Short-Report 'ПРОБНЫЙ — порог 14 дней' 'weatherbot-early.service' $earlyText),
        '', (Short-Report 'ВНУТРИДНЕВНОЙ — три семейства прогнозов + наблюдения' 'weatherbot-intraday.service' $intradayText),
        '', 'Обновить: снова откройте SHOW_RESULTS.cmd. Компьютер можно выключать.',
        'Подробности: SERVER_REPORT.md, EARLY_SERVER_REPORT.md и INTRADAY_SERVER_REPORT.md в этой же папке.'
    ) -join "`r`n"
    $viewPath = Join-Path $outDir 'РЕЗУЛЬТАТЫ_БОТОВ.txt'
    [System.IO.File]::WriteAllText($viewPath, $summary, [System.Text.UTF8Encoding]::new($true))
    Write-Host "Готово: $viewPath"
    if (!$NoOpen) { Start-Process notepad.exe -ArgumentList ('"' + $viewPath + '"') }
} catch {
    Write-Host ('Ошибка: ' + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
