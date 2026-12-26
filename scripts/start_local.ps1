# FinSight-Agent One-Click Local Launcher (Windows PowerShell)
param(
    [switch]$RebuildData,
    [switch]$RunEval
)

$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

if ($RebuildData -or -not (Test-Path "data\finsight.db")) {
    Write-Host "[1/3] Fetching real CNINFO PDFs & AkShare financial data..." -ForegroundColor Cyan
    python scripts/fetch_real_data.py
}

if ($RebuildData -or -not (Test-Path "data\chroma_db\v2_chunks.json")) {
    Write-Host "[2/3] Parsing PDFs with pdfplumber and building ChromaDB + BM25 index..." -ForegroundColor Cyan
    python -c "from app.rag.retriever import FinancialRAGRetriever; print(FinancialRAGRetriever().build_indexes(force_rebuild=True))"
}

if ($RunEval) {
    Write-Host "[Eval] Running 60-question 3-round benchmark..." -ForegroundColor Yellow
    python -m eval.run_eval
}

Write-Host "[3/3] Starting FastAPI + Obsidian Minimal Workbench at http://127.0.0.1:8000 ..." -ForegroundColor Green
uvicorn app.api.main:app --host 127.0.0.1 --port 8000 --reload
