# Ledger

**Invoice, purchase order and delivery reconciliation, where AI proposes and deterministic rules decide.**

> **Status:** In development. Features below describe the planned scope.

## The problem

Operations and finance teams lose hours matching purchase orders against partial shipments, substituted items and duplicate invoices. Errors that slip through cost real money.

## Features

- **Batch upload** of PDF, CSV and image documents
- **Reconciliation queue** showing exact matches, ranked fuzzy candidates and conflict flags
- **One-click approval or rejection** with side-by-side comparison
- **Calibrated confidence scores** for suggested matches
- **Exact money arithmetic** using `Decimal`
- **Duplicate protection** and idempotent state changes
- **Append-only audit trail** for every decision

## Architecture

```mermaid
flowchart LR
    UI[React + TypeScript] --> API[FastAPI]
    API --> DB[(PostgreSQL + pgvector)]
    API -- creates jobs --> DB
    W[Python worker] -- polls jobs --> DB
    W --> X[Extraction and matching]
    X --> R[Decimal ledger rules]
    R --> DB
```

## Tech stack

| Layer | Tools |
|---|---|
| Frontend | React, TypeScript, Vite, Tailwind CSS, TanStack Query and Table |
| Backend | FastAPI, Pydantic v2, SQLAlchemy 2.0 (async), Alembic |
| Database | PostgreSQL, pgvector |
| Extraction | pdfplumber / PyMuPDF, PaddleOCR or Docling |
| Matching and ML | RapidFuzz, sentence-transformers, scikit-learn |
| Testing | pytest, synthetic dirty-data generator |

## Getting started

### Prerequisites

- Python and Node.js
- PostgreSQL (with pgvector for semantic matching)

### Backend (PowerShell)

```powershell
git clone https://github.com/Priyankshu-07/Ledger 
cd ledger\backend
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Create a database named `ledger`, then set the connection string in `.env`:

```
DATABASE_URL=postgresql+asyncpg://USER:PASSWORD@localhost:5432/ledger
```

```powershell
alembic upgrade head
uvicorn app.main:app --reload
```

In a second terminal, from `backend` with the environment activated:

```powershell
python -m worker
```

### Frontend

```powershell
cd ledger\frontend
npm install
npm run dev
```

## Project structure

```
ledger/
├── backend/
│   ├── app/          # API, models, extraction, matching, ledger rules
│   ├── worker/       # background job processor
│   ├── ml/           # training and evaluation
│   ├── alembic/      # database migrations
│   └── tests/
├── frontend/         # React review interface
├── scripts/          # dataset generator
└── data/             # local files (not committed)
```

## Evaluation

Results will be measured on synthetic data with injected duplicates, tax mismatches, price drift and partial shipments.

| Metric | Result |
|---|---|
| Precision | Not yet measured |
| Recall | Not yet measured |
| False auto-approval rate | Not yet measured |

## Roadmap

- [ ] Data model and ledger rules
- [ ] CSV ingestion and exact matching
- [ ] Review, approval and audit trail
- [ ] Background worker
- [ ] PDF, fuzzy matching, OCR and embeddings
- [ ] Confidence scoring and evaluation