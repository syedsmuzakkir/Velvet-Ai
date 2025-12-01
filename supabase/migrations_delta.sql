-- DELTA MIGRATION: Apply only missing parts
-- This file contains conditional migrations that check for existence first
-- Safe to run multiple times

-- =====================================================
-- BASEJUMP: Account Management (if not exists)
-- =====================================================

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='basejump' AND table_name='accounts') THEN
        CREATE TABLE basejump.accounts (
            id uuid unique NOT NULL DEFAULT extensions.uuid_generate_v4(),
            primary_owner_user_id uuid references auth.users not null default auth.uid(),
            name text,
            slug text unique,
            personal_account boolean default false not null,
            updated_at timestamp with time zone,
            created_at timestamp with time zone,
            created_by uuid references auth.users,
            updated_by uuid references auth.users,
            private_metadata jsonb default '{}'::jsonb,
            public_metadata jsonb default '{}'::jsonb,
            PRIMARY KEY (id)
        );
        
        ALTER TABLE basejump.accounts ADD CONSTRAINT basejump_accounts_slug_null_if_personal_account_true CHECK (
            (personal_account = true AND slug is null) OR (personal_account = false AND slug is not null)
        );
        
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE basejump.accounts TO authenticated, service_role;
        ALTER TABLE basejump.accounts ENABLE ROW LEVEL SECURITY;
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='basejump' AND table_name='account_user') THEN
        CREATE TABLE basejump.account_user (
            user_id uuid references auth.users on delete cascade not null,
            account_id uuid references basejump.accounts on delete cascade not null,
            account_role basejump.account_role not null,
            constraint account_user_pkey primary key (user_id, account_id)
        );
        
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE basejump.account_user TO authenticated, service_role;
        ALTER TABLE basejump.account_user ENABLE ROW LEVEL SECURITY;
    END IF;
END $$;

-- =====================================================
-- PUBLIC: Accounts Functions (if not exists)
-- =====================================================

CREATE OR REPLACE FUNCTION public.get_accounts()
    RETURNS json
    LANGUAGE sql
AS $$
SELECT COALESCE(json_agg(
    json_build_object(
        'account_id', wu.account_id,
        'account_role', wu.account_role,
        'is_primary_owner', a.primary_owner_user_id = auth.uid(),
        'name', a.name,
        'slug', a.slug,
        'personal_account', a.personal_account,
        'created_at', a.created_at,
        'updated_at', a.updated_at
    )
), '[]'::json)
FROM basejump.account_user wu
JOIN basejump.accounts a ON a.id = wu.account_id
WHERE wu.user_id = auth.uid();
$$;

GRANT EXECUTE ON FUNCTION public.get_accounts() TO authenticated;

CREATE OR REPLACE FUNCTION public.get_account(account_id uuid)
    RETURNS json
    LANGUAGE plpgsql
AS $$
BEGIN
    RETURN (SELECT json_build_object(
        'account_id', a.id,
        'name', a.name,
        'slug', a.slug,
        'personal_account', a.personal_account,
        'created_at', a.created_at,
        'updated_at', a.updated_at
    )
    FROM basejump.accounts a
    WHERE a.id = get_account.account_id);
END;
$$;

GRANT EXECUTE ON FUNCTION public.get_account(uuid) TO authenticated, service_role;

-- =====================================================
-- PROJECTS & THREADS (Agentpress Schema)
-- =====================================================

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='projects') THEN
        CREATE TABLE projects (
            project_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            name TEXT NOT NULL,
            description TEXT,
            account_id UUID NOT NULL REFERENCES basejump.accounts(id) ON DELETE CASCADE,
            sandbox JSONB DEFAULT '{}'::jsonb,
            is_public BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT TIMEZONE('utc'::text, NOW()) NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT TIMEZONE('utc'::text, NOW()) NOT NULL
        );
        
        CREATE INDEX idx_projects_account_id ON projects(account_id);
        ALTER TABLE projects ENABLE ROW LEVEL SECURITY;
        
        CREATE POLICY project_select_policy ON projects FOR SELECT USING (
            is_public = TRUE OR basejump.has_role_on_account(account_id) = true
        );
        
        CREATE POLICY project_insert_policy ON projects FOR INSERT WITH CHECK (
            basejump.has_role_on_account(account_id) = true
        );
        
        GRANT ALL PRIVILEGES ON TABLE projects TO authenticated, service_role;
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='threads') THEN
        CREATE TABLE threads (
            thread_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            account_id UUID REFERENCES basejump.accounts(id) ON DELETE CASCADE,
            project_id UUID REFERENCES projects(project_id) ON DELETE CASCADE,
            is_public BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT TIMEZONE('utc'::text, NOW()) NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT TIMEZONE('utc'::text, NOW()) NOT NULL
        );
        
        CREATE INDEX idx_threads_account_id ON threads(account_id);
        CREATE INDEX idx_threads_project_id ON threads(project_id);
        ALTER TABLE threads ENABLE ROW LEVEL SECURITY;
        
        CREATE POLICY thread_select_policy ON threads FOR SELECT USING (
            is_public IS TRUE OR basejump.has_role_on_account(account_id) = true
        );
        
        GRANT SELECT ON TABLE threads TO authenticated, anon, service_role;
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='messages') THEN
        CREATE TABLE messages (
            message_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            thread_id UUID NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
            type TEXT NOT NULL,
            is_llm_message BOOLEAN NOT NULL DEFAULT TRUE,
            content JSONB NOT NULL,
            metadata JSONB DEFAULT '{}'::jsonb,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT TIMEZONE('utc'::text, NOW()) NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT TIMEZONE('utc'::text, NOW()) NOT NULL
        );
        
        CREATE INDEX idx_messages_thread_id ON messages(thread_id);
        ALTER TABLE messages ENABLE ROW LEVEL SECURITY;
        
        GRANT SELECT ON TABLE messages TO authenticated, anon, service_role;
    END IF;
END $$;

-- =====================================================
-- AGENTS
-- =====================================================

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='agents') THEN
        CREATE TABLE agents (
            agent_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            account_id UUID NOT NULL REFERENCES basejump.accounts(id) ON DELETE CASCADE,
            name VARCHAR(255) NOT NULL,
            description TEXT,
            system_prompt TEXT NOT NULL,
            configured_mcps JSONB DEFAULT '[]'::jsonb,
            agentpress_tools JSONB DEFAULT '{}'::jsonb,
            is_default BOOLEAN DEFAULT false,
            avatar VARCHAR(10),
            avatar_color VARCHAR(7),
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );
        
        CREATE INDEX idx_agents_account_id ON agents(account_id);
        ALTER TABLE agents ENABLE ROW LEVEL SECURITY;
        
        CREATE POLICY agents_select_own ON agents FOR SELECT USING (
            basejump.has_role_on_account(account_id)
        );
        
        CREATE POLICY agents_insert_own ON agents FOR INSERT WITH CHECK (
            basejump.has_role_on_account(account_id, 'owner')
        );
        
        GRANT ALL PRIVILEGES ON TABLE agents TO authenticated, service_role;
    END IF;
END $$;

-- =====================================================
-- STORAGE BUCKETS
-- =====================================================

INSERT INTO storage.buckets (id, name, public)
VALUES 
    ('ui_grounding', 'ui_grounding', false),
    ('ui_grounding_trajs', 'ui_grounding_trajs', false),
    ('recordings', 'recordings', false)
ON CONFLICT (id) DO NOTHING;

-- =====================================================
-- KEY RLS POLICIES (if not exists)
-- =====================================================

DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_policies 
        WHERE tablename='accounts' AND policyname='Accounts are viewable by members'
    ) THEN
        CREATE POLICY "Accounts are viewable by members" ON basejump.accounts
            FOR SELECT TO authenticated
            USING (basejump.has_role_on_account(id) = true);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_policies 
        WHERE tablename='account_user' AND policyname='users can view their own account_users'
    ) THEN
        CREATE POLICY "users can view their own account_users" ON basejump.account_user
            FOR SELECT TO authenticated
            USING (user_id = auth.uid());
    END IF;
END $$;

-- =====================================================
-- TRIGGERS (with IF NOT EXISTS)
-- =====================================================

DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.triggers 
        WHERE trigger_name='on_auth_user_created'
    ) THEN
        CREATE TRIGGER on_auth_user_created
            AFTER INSERT ON auth.users
            FOR EACH ROW
            EXECUTE PROCEDURE basejump.run_new_user_setup();
    END IF;
END $$;

-- =====================================================
-- Grant final permissions
-- =====================================================

GRANT USAGE ON SCHEMA basejump TO authenticated;
GRANT USAGE ON SCHEMA basejump TO service_role;

SELECT 'Migration completed successfully!' as status;
