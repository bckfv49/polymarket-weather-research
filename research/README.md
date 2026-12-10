# Исследование погодных трейдеров Polymarket

[Подробный разбор стратегий, сделок и результатов](../outputs/АНАЛИЗ_ЧУЖИХ_БОТОВ.md) основан на публичных данных Polymarket. Материалы отражают снимок на 4 декабря 2026 года.

| Профиль | Записи активности |
|---|---:|
| WeatherClown | 1 863 |
| 241532532432 | 181 314 |
| 0x65f7…8b98 | 18 536 |
| Всего | 201 713 |

В архивах сохранены исходные страницы API, объединённые выгрузки активности и позиций, результаты проверки полноты, статистика, история PnL и примеры сделок. В [индексе архивов](archives/manifest.json) указаны размеры и SHA-256. Имена профилей внутри архивов соответствуют именам подпапок отчёта.

Из корня проекта в PowerShell:

```powershell
New-Item -ItemType Directory -Force outputs/wallet_research | Out-Null
Get-ChildItem research/archives -Filter '*.tar.gz' | ForEach-Object {
    tar -xzf $_.FullName -C outputs/wallet_research
    if ($LASTEXITCODE -ne 0) { throw "Ошибка распаковки $($_.Name)" }
}
python research/analyze_wallets.py
python research/write_wallet_report.py
```

Для воспроизведения используйте именно архивы. Скрипты `research_wallets.py`, `finish_wallet_history.py` и `wallet_extra_checks.py` обращаются к публичному API и могут получить более свежий снимок. Рабочие выгрузки в `outputs/wallet_research/` исключены из Git, чтобы в истории репозитория не было дубликатов архивов.
