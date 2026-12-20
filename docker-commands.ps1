#!/usr/bin/env pwsh
# Сборка, сохранение/загрузка образа с диска и запуск через Docker Compose.
#
# Использование:
#   .\docker-commands.ps1 build
#   .\docker-commands.ps1 save
#   .\docker-commands.ps1 load
#   .\docker-commands.ps1 run
#   .\docker-commands.ps1 down
#
# Host-каталог ./data монтируется в контейнер как /data. На Linux/macOS перед
# первым run выполните ./init.sh (в Git Bash/WSL), на Docker Desktop Windows
# права обычно выставляются автоматически.
#
# Настройки (порт, ROOT_PATH, скорость /actual, имя образа и т.д.) берутся
# из .env (см. .env.example) или из переменных окружения:
#   $env:PORT = "9090"; .\docker-commands.ps1 run
#   .\docker-commands.ps1 save -Archive my-server.tar

[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$Command = "",

    [Parameter()]
    [string]$Archive = ""
)

$ErrorActionPreference = "Stop"

Set-Location -LiteralPath $PSScriptRoot

if ([string]::IsNullOrWhiteSpace($Archive)) {
    if (-not [string]::IsNullOrWhiteSpace($env:ARCHIVE)) {
        $Archive = $env:ARCHIVE
    } else {
        $Archive = "random-html-server.tar"
    }
}

function Show-Usage {
    $scriptName = Split-Path -Leaf $PSCommandPath
    Write-Host @"
Использование: $scriptName <команда> [-Archive <файл>]

Команды:
  build   Собрать образ через docker compose build
  save    Сохранить образ (имя берётся из compose.yaml) в файл $Archive
  load    Загрузить образ из файла $Archive
  run     Запустить сервис через docker compose up -d --no-build
  down    Остановить и удалить контейнеры через docker compose down

Параметры compose задаются в .env (см. .env.example) или переменными окружения.
Текущий файл архива: $Archive
"@
}

function Invoke-Docker {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$DockerArgs
    )

    & docker @DockerArgs
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}

switch ("$Command".ToLowerInvariant()) {
    "build" {
        Invoke-Docker @("compose", "build")
    }
    "save" {
        $lines = @(& docker compose config --images)
        if ($LASTEXITCODE -ne 0) {
            exit $LASTEXITCODE
        }

        $imageName = $lines | Select-Object -First 1
        if ([string]::IsNullOrWhiteSpace($imageName)) {
            Write-Host "Не удалось определить имя образа из compose.yaml" -ForegroundColor Red
            exit 1
        }
        $imageName = "$imageName".Trim()

        Invoke-Docker @("save", "-o", $Archive, $imageName)
        Write-Host "Образ сохранён: $Archive ($imageName)"
    }
    "load" {
        Invoke-Docker @("load", "-i", $Archive)
    }
    "run" {
        Invoke-Docker @("compose", "up", "-d", "--no-build")
    }
    "down" {
        Invoke-Docker @("compose", "down")
    }
    default {
        Show-Usage
        exit 1
    }
}
