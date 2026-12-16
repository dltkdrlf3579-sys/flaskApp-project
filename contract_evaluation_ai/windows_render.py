"""Render saved files with the Windows worker account's installed document readers."""
import os
from pathlib import Path
import re
import subprocess

from .settings import positive_int


_EXCEL = r"""
$excel = $null
$book = $null
try {
    Add-Type 'using System; using System.Runtime.InteropServices; public static class WindowOwner { [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint id); }'
    $existing = @(Get-Process EXCEL -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id)
    $excel = New-Object -ComObject Excel.Application
    [uint32]$owner = 0
    [void][WindowOwner]::GetWindowThreadProcessId([IntPtr]$excel.Hwnd, [ref]$owner)
    if ($owner -and $owner -notin $existing) {
        $created = (Get-Process -Id $owner).StartTime.ToFileTimeUtc()
        [IO.File]::WriteAllText($env:EHS_RENDER_OWNER, "$owner,$created")
    }
    $excel.Visible = $false
    $excel.DisplayAlerts = $false
    $excel.EnableEvents = $false
    $excel.AskToUpdateLinks = $false
    $excel.AutomationSecurity = 3
    $stage = 'open'
    $book = $excel.Workbooks.Open($env:EHS_RENDER_SOURCE, 0, $true, [Type]::Missing, '', '')
    if ($book.FileFormat -notin @(51, 61)) { throw 'Unexpected workbook format' }
    $stage = 'export'
    try {
        $book.ExportAsFixedFormat(0, $env:EHS_RENDER_OUTPUT)
        if (-not [IO.File]::Exists($env:EHS_RENDER_OUTPUT) -or
            ([IO.FileInfo]::new($env:EHS_RENDER_OUTPUT)).Length -eq 0) {
            throw 'Empty export'
        }
    } catch {
        # A bad saved print area can prevent Excel from publishing the entire workbook.
        # Use a fresh target so a partial PDF from the failed export is never accepted.
        $stage = 'export-all'
        $retry = [IO.Path]::ChangeExtension($env:EHS_RENDER_OUTPUT, 'all.pdf')
        $book.ExportAsFixedFormat(0, $retry, 0, $false, $true)
        [IO.File]::Copy($retry, $env:EHS_RENDER_OUTPUT, $true)
    }
} finally {
    if ($null -ne $book) { $book.Close($false) }
    if ($null -ne $excel) { $excel.Quit() }
}
"""

_CLEAN_EXCEL = r"""
$pair = [IO.File]::ReadAllText($env:EHS_RENDER_OWNER).Split(',')
$owned = Get-Process -Id ([int]$pair[0]) -ErrorAction SilentlyContinue
if ($owned -and $owned.ProcessName -eq 'EXCEL' -and $owned.StartTime.ToFileTimeUtc() -eq [long]$pair[1]) {
    $owned.Kill()
}
"""

_PDF = r"""
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType=WindowsRuntime]
$null = [Windows.Data.Pdf.PdfPageRenderOptions, Windows.Data.Pdf, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapEncoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
$methods = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 }
$generic = $methods | Where-Object { $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
$action = $methods | Where-Object { $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction' } | Select-Object -First 1
function Result($op, $type) {
    $task = $generic.MakeGenericMethod($type).Invoke($null, @($op))
    $task.Wait()
    return $task.Result
}
$stage = 'open'
$file = Result ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:EHS_RENDER_SOURCE)) ([Windows.Storage.StorageFile])
$doc = Result ([Windows.Data.Pdf.PdfDocument]::LoadFromFileAsync($file)) ([Windows.Data.Pdf.PdfDocument])
if ($doc.PageCount -lt 1) { throw 'Empty PDF' }
for ($i = 0; $i -lt $doc.PageCount; $i++) {
    $stage = 'page-' + ($i + 1)
    $page = $doc.GetPage($i)
    $stream = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
    try {
        $opts = [Windows.Data.Pdf.PdfPageRenderOptions]::new()
        $scale = [Math]::Min(2, 3200 / [Math]::Max(1, [Math]::Max($page.Size.Width, $page.Size.Height)))
        $opts.DestinationWidth = [Math]::Max(1, [int]($page.Size.Width * $scale))
        $opts.BitmapEncoderId = [Windows.Graphics.Imaging.BitmapEncoder]::PngEncoderId
        $task = $action.Invoke($null, @($page.RenderToStreamAsync($stream, $opts)))
        $task.Wait()
        $stream.Seek(0)
        $inputStream = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($stream)
        $out = [IO.File]::Create([IO.Path]::Combine($env:EHS_RENDER_OUTPUT, "$stage.png"))
        try { $inputStream.CopyTo($out) } finally { $out.Dispose(); $inputStream.Dispose() }
    } finally { $page.Dispose() }
}
# Finish the isolated WinRT host after every output stream has been flushed.
[Environment]::Exit(0)
"""


def _run(script, reader, path, output, work, config):
    if os.name != "nt":
        raise RuntimeError(f"{reader} 변환에는 Windows 워커가 필요합니다.")
    owner = work / "excel-owner.txt"
    env = dict(os.environ, EHS_RENDER_SOURCE=str(path.resolve()), EHS_RENDER_OUTPUT=str(output),
               EHS_RENDER_OWNER=str(owner))
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = [str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"]
    options = dict(env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
    wrapper = ("$ErrorActionPreference='Stop'; $stage='start'; try {\n" + script +
               "\n} catch { [Console]::Error.WriteLine(\"$stage HRESULT=$($_.Exception.GetBaseException().HResult)\"); exit 1 }")
    seconds = positive_int(config, "CONTRACT_TEXT_EXTRACTOR", "office_convert_seconds", 120)
    try:
        result = subprocess.run(command + [wrapper], timeout=seconds, **options)
    except subprocess.TimeoutExpired as exc:
        if owner.is_file():
            try:
                subprocess.run(command + [_CLEAN_EXCEL], timeout=15, **options)
            except (OSError, subprocess.TimeoutExpired):
                pass
        raise RuntimeError(f"{reader} 열기 또는 내보내기 시간 초과 ({seconds}초)") from exc
    if result.returncode:
        detail = result.stderr.decode("ascii", errors="replace").strip()[:150]
        match = re.fullmatch(r"([\w-]+) HRESULT=(-?\d+)", detail)
        if match:
            stage, raw_code = match.groups()
            code = int(raw_code) & 0xffffffff
            label = {"start": "실행", "open": "저장본 열기", "export": "인쇄 PDF 내보내기",
                     "export-all": "PDF 내보내기 및 인쇄 영역 무시 재시도"}.get(stage, stage)
            if reader == "Microsoft Excel" and code == 0x80040154:
                raise RuntimeError("워커 계정에서 Microsoft Excel을 실행할 수 없습니다 (Excel COM 미등록).")
            raise RuntimeError(f"{reader} {label} 실패 (HRESULT 0x{code:08X})")
        raise RuntimeError(f"{reader} 변환 프로세스 종료 (코드 {result.returncode})")


def excel_to_pdf(path, work, config):
    output = work / "excel-export.pdf"
    _run(_EXCEL, "Microsoft Excel", path, output, work, config)
    if not output.is_file() or not output.stat().st_size:
        raise RuntimeError("Excel 인쇄 결과가 비어 있습니다.")
    return output


def pdf_to_pngs(path, work, config):
    folder = work / "windows-pdf"
    folder.mkdir()
    _run(_PDF, "Windows PDF", path, folder, work, config)
    pages = sorted(folder.glob("page-*.png"), key=lambda p: int(p.stem.split("-")[1]))
    if not pages:
        raise RuntimeError("Windows PDF에서 페이지 이미지를 얻지 못했습니다.")
    return pages
