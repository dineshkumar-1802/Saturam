Write-Host "Running CI Eval Gate before deploy..."
python challenges/13.2.eval_harness.py --limit 4 --trials 1 --min-pass-rate 0.50
if ($LASTEXITCODE -ne 0) {
    Write-Error "Deploy BLOCKED by eval gate!"
    exit 1
}
$srv = (Get-ChildItem challenges\15.*server*.py | Select-Object -First 1).FullName
Write-Host "Eval gate PASSED. Starting $srv..."
python $srv
