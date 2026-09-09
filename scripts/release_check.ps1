$ErrorActionPreference = "Stop"

python manage.py makemigrations --check --dry-run
python manage.py check
if ($env:DJANGO_DEBUG -eq "false") {
    python manage.py check --deploy
} else {
    Write-Host "Production security check skipped because DJANGO_DEBUG is not false." -ForegroundColor Yellow
}
python manage.py audit_analysis_quality
python manage.py test -v 1

Write-Host "Release checks passed." -ForegroundColor Green
