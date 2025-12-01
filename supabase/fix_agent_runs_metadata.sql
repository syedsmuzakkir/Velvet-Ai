-- Safe, idempotent SQL to ensure agent_runs has a metadata JSONB column and a GIN index
-- Run this in your Supabase SQL editor or via psql connected to your DATABASE_URL

BEGIN;

-- Add metadata column to agent_runs if missing
ALTER TABLE public.agent_runs
  ADD COLUMN IF NOT EXISTS metadata JSONB DEFAULT '{}'::jsonb;

-- Create a GIN index for efficient metadata queries
CREATE INDEX IF NOT EXISTS idx_agent_runs_metadata ON public.agent_runs USING GIN (metadata);

-- Document the column
COMMENT ON COLUMN public.agent_runs.metadata IS
  'Streaming and configuration parameters for this agent run (model_name, enable_thinking, reasoning_effort, enable_context_manager, etc.)';

COMMIT;
