# Resident Windows.Media.Ocr JSON-lines sidecar (Windows PowerShell 5.1 only).
# Loads WinRT OCR once and answers requests over stdin/stdout until "quit" or EOF.
# Requests:
#   {"id":1,"op":"ping"}
#   {"id":2,"op":"ocr","path":"C:\\...\\frame.png"}
#   {"id":3,"op":"quit"}
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
[Console]::InputEncoding = [Text.Encoding]::UTF8
$OutputEncoding = [Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]

$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-Op($op, [Type]$type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
    $task.Wait(-1) | Out-Null
    return $task.Result
}

function Write-Json($obj) {
    $json = ConvertTo-Json -InputObject $obj -Compress -Depth 6
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()
}

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
$lang = if ($engine) { [string]$engine.RecognizerLanguage.LanguageTag } else { '' }

Write-Json @{ ev = 'ready'; ok = [bool]$engine; lang = $lang }

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    $line = $line.Trim()
    if (-not $line) { continue }

    $req = $null
    $id = 0
    try {
        $req = ConvertFrom-Json -InputObject $line
        if ($null -ne $req.id) { $id = [int]$req.id }
        $op = [string]$req.op

        if ($op -eq 'quit') {
            Write-Json @{ id = $id; ok = $true }
            break
        }
        if ($op -eq 'ping') {
            Write-Json @{ id = $id; ok = [bool]$engine; lang = $lang }
            continue
        }
        if ($op -eq 'ocr') {
            if (-not $engine) {
                Write-Json @{ id = $id; ok = $false; error = 'no_ocr_language' }
                continue
            }
            $imgPath = [string]$req.path
            if (-not $imgPath -or -not (Test-Path -LiteralPath $imgPath)) {
                Write-Json @{ id = $id; ok = $false; error = 'file_not_found' }
                continue
            }
            $stream = $null
            try {
                $file = Await-Op ([Windows.Storage.StorageFile]::GetFileFromPathAsync($imgPath)) ([Windows.Storage.StorageFile])
                $stream = Await-Op ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
                $decoder = Await-Op ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
                $bitmap = Await-Op ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
                $ocrResult = Await-Op ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

                $lines = New-Object System.Collections.ArrayList
                foreach ($ln in $ocrResult.Lines) {
                    $words = New-Object System.Collections.ArrayList
                    foreach ($w in $ln.Words) {
                        $r = $w.BoundingRect
                        $null = $words.Add(@([string]$w.Text, [math]::Round([double]$r.X, 1), [math]::Round([double]$r.Y, 1), [math]::Round([double]$r.Width, 1), [math]::Round([double]$r.Height, 1)))
                    }
                    if ($words.Count -gt 0) {
                        $null = $lines.Add($words)
                    }
                }
                Write-Json @{ id = $id; ok = $true; w = [int]$bitmap.PixelWidth; h = [int]$bitmap.PixelHeight; lines = $lines }
            } finally {
                if ($null -ne $stream) { $stream.Dispose() }
            }
            continue
        }
        Write-Json @{ id = $id; ok = $false; error = 'unknown_op' }
    } catch {
        Write-Json @{ id = $id; ok = $false; error = [string]$_.Exception.Message }
    }
}
