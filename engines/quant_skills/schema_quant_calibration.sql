-- ============================================================================
-- RatePath Quant Skills — Strictly Additive Calibration Ledger (OPTIONAL)
-- ============================================================================
-- This migration is 100% additive: it NEVER alters or drops any column on
-- `public.market_memory` or any existing RatePath table.
--
-- Even BEFORE this optional SQL is applied in Supabase, `calibration.py` works
-- automatically via Upstash Redis (`ratepath:quant:calibration:ledger`) and
-- mirrors final graded lessons cleanly as `record_type = 'calibration_lesson'`
-- (evaluation_status = 'graded') without affecting `daily_drill.py` or
-- `evaluator.py`.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.quant_calibration_ledger (
    snapshot_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL CHECK (symbol IN ('XAUUSD', 'XAGUSD', 'EURUSD', 'BTCUSDT')),
    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
    entry_price NUMERIC(18, 6) NOT NULL,
    stop_loss NUMERIC(18, 6) NOT NULL,
    take_profit NUMERIC(18, 6) NOT NULL,
    net_rr NUMERIC(10, 4) NOT NULL,
    expected_value_r NUMERIC(10, 4) NOT NULL,
    conviction_score SMALLINT NOT NULL CHECK (conviction_score >= 0 AND conviction_score <= 100),
    market_regime TEXT NOT NULL,
    evaluated_at_utc BIGINT NOT NULL,
    expires_at_utc BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'GRADED')),
    outcome TEXT DEFAULT NULL CHECK (outcome IS NULL OR outcome IN ('HIT_TP', 'HIT_SL', 'EXPIRED')),
    realized_r NUMERIC(10, 4) DEFAULT NULL,
    accuracy_score NUMERIC(5, 2) DEFAULT NULL CHECK (
        accuracy_score IS NULL OR (accuracy_score >= 0.00 AND accuracy_score <= 100.00)
    ),
    exit_price NUMERIC(18, 6) DEFAULT NULL,
    graded_at_utc BIGINT DEFAULT NULL,
    notes TEXT DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_quant_calibration_status_expires
    ON public.quant_calibration_ledger (status, expires_at_utc);

CREATE INDEX IF NOT EXISTS idx_quant_calibration_symbol_eval
    ON public.quant_calibration_ledger (symbol, evaluated_at_utc DESC);

ALTER TABLE public.quant_calibration_ledger ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Allow public read of graded quant calibration" ON public.quant_calibration_ledger;
CREATE POLICY "Allow public read of graded quant calibration"
    ON public.quant_calibration_ledger
    FOR SELECT
    TO anon, authenticated
    USING (status = 'GRADED');

DROP POLICY IF EXISTS "Allow service_role full access to quant_calibration_ledger" ON public.quant_calibration_ledger;
CREATE POLICY "Allow service_role full access to quant_calibration_ledger"
    ON public.quant_calibration_ledger
    FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);
