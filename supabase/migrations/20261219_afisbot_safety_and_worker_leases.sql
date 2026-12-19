-- AFISBot safety-state persistence, trade learning fields, and worker account leases.
-- Run this migration in the Supabase SQL editor before deploying the modified application.

ALTER TABLE public.afis_users
    ADD COLUMN IF NOT EXISTS gbpusd_sl_min_pips numeric,
    ADD COLUMN IF NOT EXISTS gbpusd_sl_max_pips numeric,
    ADD COLUMN IF NOT EXISTS xauusd_sl_min_usd numeric,
    ADD COLUMN IF NOT EXISTS xauusd_sl_max_usd numeric,
    ADD COLUMN IF NOT EXISTS fvg_cooldown_minutes integer,
    ADD COLUMN IF NOT EXISTS use_be boolean NOT NULL DEFAULT false;

ALTER TABLE public.afis_trades
    ADD COLUMN IF NOT EXISTS entry_time timestamptz,
    ADD COLUMN IF NOT EXISTS exit_time timestamptz,
    ADD COLUMN IF NOT EXISTS features jsonb,
    ADD COLUMN IF NOT EXISTS setup_model text,
    ADD COLUMN IF NOT EXISTS setup_event_id text,
    ADD COLUMN IF NOT EXISTS signal_time timestamptz,
    ADD COLUMN IF NOT EXISTS trigger_time timestamptz,
    ADD COLUMN IF NOT EXISTS sweep_time timestamptz,
    ADD COLUMN IF NOT EXISTS actual_rr numeric;

UPDATE public.afis_trades
SET entry_time = created_at
WHERE entry_time IS NULL;

CREATE INDEX IF NOT EXISTS idx_afis_trades_username_ticket
    ON public.afis_trades (username, ticket);

CREATE INDEX IF NOT EXISTS idx_afis_trades_entry_time
    ON public.afis_trades (entry_time);

CREATE TABLE IF NOT EXISTS public.afis_risk_state (
    username text PRIMARY KEY REFERENCES public.afis_users(username) ON DELETE CASCADE,
    state jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.afis_worker_account_leases (
    username text PRIMARY KEY REFERENCES public.afis_users(username) ON DELETE CASCADE,
    worker_id text NOT NULL,
    lease_expires_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_afis_worker_account_leases_expiry
    ON public.afis_worker_account_leases (lease_expires_at);
DROP FUNCTION IF EXISTS public.afis_fetch_worker_accounts(integer, integer);

CREATE OR REPLACE FUNCTION public.afis_fetch_worker_accounts(
    p_shard_index integer,
    p_total_shards integer
)
RETURNS TABLE (
    username text,
    is_owner boolean,
    license_active boolean,
    expires_at text,
    ctrader_access_token text,
    ctrader_refresh_token text,
    ctrader_client_id text,
    ctrader_client_secret text,
    ctrader_account_id text,
    ctrader_is_live boolean,
    ctrader_token_expires_at text,
    trade_pair text,
    risk_per_trade_pct numeric,
    min_rr numeric,
    max_daily_trades integer,
    max_open_trades integer,
    daily_loss_limit_pct numeric,
    gbpusd_sl_min_pips numeric,
    gbpusd_sl_max_pips numeric,
    xauusd_sl_min_usd numeric,
    xauusd_sl_max_usd numeric,
    fvg_cooldown_minutes integer,
    use_be boolean,
    bot_running boolean,
    telegram_chat_id text
)
LANGUAGE sql
SECURITY DEFINER
SET search_path = public
AS $$
    SELECT
        u.username::text,
        COALESCE(u.is_owner, false),
        COALESCE(u.license_active, false),
        u.expires_at::text,
        u.ctrader_access_token::text,
        u.ctrader_refresh_token::text,
        u.ctrader_client_id::text,
        u.ctrader_client_secret::text,
        u.ctrader_account_id::text,
        COALESCE(u.ctrader_is_live, false),
        u.ctrader_token_expires_at::text,
        u.trade_pair::text,
        u.risk_per_trade_pct,
        u.min_rr,
        u.max_daily_trades,
        u.max_open_trades,
        u.daily_loss_limit_pct,
        u.gbpusd_sl_min_pips,
        u.gbpusd_sl_max_pips,
        u.xauusd_sl_min_usd,
        u.xauusd_sl_max_usd,
        u.fvg_cooldown_minutes,
        COALESCE(u.use_be, false),
        COALESCE(u.bot_running, true),
        u.telegram_chat_id::text
    FROM public.afis_users AS u
    WHERE p_total_shards > 0
      AND p_shard_index >= 0
      AND p_shard_index < p_total_shards
      AND mod(
          (('x' || substr(md5(lower(u.username::text)), 1, 8))::bit(32)::bigint),
          p_total_shards
      ) = p_shard_index
      AND (
          COALESCE(u.is_owner, false)
          OR (
              COALESCE(u.license_active, false)
              AND (
                  NULLIF(u.expires_at::text, '') IS NULL
                  OR NULLIF(u.expires_at::text, '')::timestamptz > now()
              )
          )
      )
      AND u.ctrader_client_id IS NOT NULL
      AND u.ctrader_client_secret IS NOT NULL
      AND NULLIF(u.ctrader_account_id::text, '') IS NOT NULL
      AND (
          NULLIF(u.ctrader_access_token::text, '') IS NOT NULL
          OR NULLIF(u.ctrader_refresh_token::text, '') IS NOT NULL
      );
$$;

CREATE OR REPLACE FUNCTION public.afis_claim_worker_account(
    p_username text,
    p_worker_id text,
    p_lease_seconds integer DEFAULT 300
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_claimed boolean := false;
    v_seconds integer := greatest(90, least(COALESCE(p_lease_seconds, 300), 900));
BEGIN
    IF NULLIF(trim(p_username), '') IS NULL OR NULLIF(trim(p_worker_id), '') IS NULL THEN
        RETURN false;
    END IF;

    INSERT INTO public.afis_worker_account_leases AS leases
        (username, worker_id, lease_expires_at, updated_at)
    VALUES
        (trim(p_username), trim(p_worker_id), now() + make_interval(secs => v_seconds), now())
    ON CONFLICT (username) DO UPDATE
        SET worker_id = EXCLUDED.worker_id,
            lease_expires_at = EXCLUDED.lease_expires_at,
            updated_at = now()
        WHERE leases.worker_id = EXCLUDED.worker_id
           OR leases.lease_expires_at < now()
    RETURNING true INTO v_claimed;

    RETURN COALESCE(v_claimed, false);
END;
$$;

REVOKE ALL ON FUNCTION public.afis_fetch_worker_accounts(integer, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.afis_claim_worker_account(text, text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.afis_fetch_worker_accounts(integer, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.afis_claim_worker_account(text, text, integer) TO service_role;

ALTER TABLE public.afis_risk_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.afis_worker_account_leases ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.afis_risk_state FROM anon, authenticated;
REVOKE ALL ON public.afis_worker_account_leases FROM anon, authenticated;
GRANT ALL ON public.afis_risk_state TO service_role;
GRANT ALL ON public.afis_worker_account_leases TO service_role;
