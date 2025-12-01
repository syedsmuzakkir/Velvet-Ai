#!/usr/bin/env bash
# Helper script to apply the fix_agent_runs_metadata.sql to a Postgres database using psql.
# Usage: cd backend && ./scripts/apply_fix_sql.sh
# Requirements: psql in PATH and DATABASE_URL exported or available in ../.env

set -euo pipefail
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd "$SCRIPT_DIR/.." && pwd)
SQL_FILE="$REPO_ROOT/supabase/fix_agent_runs_metadata.sql"
ENV_FILE="$REPO_ROOT/.env"

# Load .env if present (exports variables)
if [ -f "$ENV_FILE" ]; then
  # export variables defined as KEY=VALUE lines
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

if [ -z "${DATABASE_URL:-}" ]; then
  echo "DATABASE_URL not set. Please set it in environment or ensure backend/.env exists with DATABASE_URL."
  exit 1
fi

if ! command -v psql >/dev/null 2>&1; then
  echo "psql not found in PATH. Install psql or run the SQL in the Supabase SQL editor instead."
  exit 1
fi

echo "Applying SQL in: $SQL_FILE"
psql "$DATABASE_URL" -f "$SQL_FILE"

echo "Done. Verify the column exists with:\n  SELECT column_name FROM information_schema.columns WHERE table_name='agent_runs';"
