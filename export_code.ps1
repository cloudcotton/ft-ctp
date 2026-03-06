$output = "all_code.txt"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

Clear-Content $output -ErrorAction SilentlyContinue

Get-ChildItem -Path "$root\backend" -Filter "*.py" -Recurse | Sort-Object FullName | ForEach-Object {
    $rel = $_.FullName.Substring($root.Length + 1)
    Add-Content $output "# ============================================================"
    Add-Content $output "# FILE: $rel"
    Add-Content $output "# ============================================================"
    Get-Content $_.FullName | Add-Content $output
    Add-Content $output ""
}

$count = (Select-String -Path $output -Pattern "^# FILE:").Count
Write-Host "Done: $output ($count files)"
