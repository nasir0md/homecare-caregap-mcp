# HomeCare Caregap MCP (Step 2)

FastMCP server supporting Step 2 of the TopGun HomeCare demo. The server consumes the synthetic OMOP-like dataset and returns:

- `care_gap_matrix` (Step 2a): registry of open gaps with closure channel and quality impact.
- `intervention_planner` (Step 2b): therapy response assessment and prioritized actions.
- `visit_checklist` (Step 2c): RN visit checklist, documentation prompts, and patient talking points.

## Environment Setup

```bash
conda create -n homecare-mcp python=3.11 -y
conda activate homecare-mcp
pip install -r requirements.txt
```

## Build DuckDB Dataset

```bash
python -c "from db import ensure_database; ensure_database(force_rebuild=True)"
```

Outputs `data/homecare.duckdb` with helper views shared across the tools.

## Run Locally

```bash
uvicorn server:app --reload --port 8020
```

Then connect MCP Inspector (HTTP `http://127.0.0.1:8020/mcp`) and exercise the tools.

## Example Tool Calls

```bash
# Care gap registry for top 4 patients
mcp run server.py:mcp --call care_gap_matrix --data '{"limit": 4}'

# Intervention planner for specific patients
mcp run server.py:mcp --call intervention_planner --data '{"patient_ids": ["PAT-00042", "PAT-00058"]}'

# Visit checklist for a single patient
mcp run server.py:mcp --call visit_checklist --data '{"patient_id": "PAT-00042"}'
```

## Smoke Test

Run `python smoke_test.py` to ensure the Step 2 tools return non-empty results.

## Deployment Notes

- Build command: `pip install -r requirements.txt && python -c "from db import ensure_database; ensure_database()"`
- Expose the MCP endpoint at `/mcp` via `vercel.json`.
- Configure `MCP_ALLOWED_HOSTS` / `MCP_ALLOWED_ORIGINS` along with future CMS/HDI/Research API keys.

