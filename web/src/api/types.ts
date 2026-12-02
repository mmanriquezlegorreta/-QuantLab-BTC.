export type Credentials = { username: string; password: string }
export type ApiEnvelope<T> = { data?: T; error?: string; loading: boolean; updatedAt?: Date; attemptedAt?: Date }
export type MarketAsset = {
  symbol: string; price: number | null; timestamp?: string; received_at?: string;
  updates_per_second?: number; status?: string; connected?: boolean; quote_fresh?: boolean;
  quote_status?: string; last_error?: string | null;
  data_quality_status?: 'FRESH' | 'LOW_ACTIVITY' | 'STALE' | 'DISCONNECTED';
  data_quality_reason?: string; transport_connected?: boolean;
  subscription_status?: string; subscription_ack_at_utc?: string | null;
  subscription_ack_id?: number | null; subscription_error?: string | null;
  session_id?: string | null; last_update_age_seconds?: number | null;
  last_interval_seconds?: number | null; average_interval_seconds?: number | null;
  median_interval_seconds?: number | null; p95_interval_seconds?: number | null;
  p99_interval_seconds?: number | null; max_interval_seconds?: number | null;
  frame_count_window?: number; market_activity_confirmed?: boolean
}
export type Account = {
  account_id?: string;
  initial_capital: number; cash: number; invested: number; market_value: number;
  total_value: number; realized_pnl: number; unrealized_pnl: number;
  stale_or_unpriced_positions?: string[]
}
export type Position = {
  symbol: string; quantity: number; cost_basis: number; mark_price: number | null;
  mark_status?: string; status?: string
}
export type Signal = {
  id: number; symbol: string; signal: 'BUY' | 'SELL' | 'HOLD'; model?: string;
  timestamp: string; details?: Record<string, unknown>;
  risk_decision?: { decision: 'AUTHORIZED' | 'REJECTED'; reason: string } | null
}
export type SignalPage = {
  count: number; total: number; limit: number; offset: number; has_more: boolean; signals: Signal[]
}
export type TechnicalIndicatorSnapshot = {
  signal_id?: number; symbol: string; interval: string; price?: number | null; candle_timestamp?: string | null;
  signal_timestamp?: string | null; strategy?: string | null; signal?: 'BUY' | 'SELL' | 'HOLD';
  reason?: string | null; indicators: Record<string, number | null>
}
export type IndicatorHistoryCandle = {
  timestamp: string; candle_close_timestamp?: string | null;
  open: number; high: number; low: number; close: number; volume: number;
  closed: boolean; source: string; indicators: Record<string, number | null>
}
export type IndicatorHistory = {
  symbol: string; interval?: string | null; available_intervals: string[];
  candles: IndicatorHistoryCandle[]; source?: string
}
export type RiskDecision = {
  risk_decision_id: number; signal_id: number; symbol: string; original_signal: string;
  decision: 'AUTHORIZED' | 'REJECTED'; reason: string; values: Record<string, unknown>;
  reserved_cash: number; reserved_quantity: number; expires_at?: string
}
export type ApiOperation = {
  id: number; symbol: string; side: string; quantity: number; executed_price: number;
  commission: number; slippage_rate: number; pnl: number | null; timestamp: string;
  metadata_json?: string; metadata?: Record<string, unknown>
}
export type PaperExecution = {
  id: number; symbol: string; side: string; status: string; reason: string;
  quantity: number; executed_price: number | null; commission: number; slippage_rate: number;
  created_at: string; values?: Record<string, unknown>
}
export type AiAnalysis = {
  id: number; task: string; status: string; model: string; created_at: string;
  result: { summary?: string; observations?: string[]; missing_data?: string[]; limitations?: string[]; evidence?: string[]; error?: string }
}
export type AlpacaAssetEligibility = {
  mexc_symbol: string; alpaca_symbol: string; eligible: boolean; reason: string;
  fractionable: boolean | null; min_order_size?: number | null;
  min_trade_increment?: number | null; price_increment?: number | null
}
export type AlpacaExecutionStatus = {
  provider: 'alpaca_paper'; state: string; running: boolean;
  enabled_by_configuration: boolean; risk_authorization_enabled?: boolean; automatic_start_on_restart: false;
  ledger?: string; orders?: number; pending?: number; fills?: number; fees?: number;
  last_error?: string | null; last_reconcile_at?: string | null
}
export type AlpacaExecutionOrder = {
  id: number; signal_id: number; symbol: string; side: 'BUY' | 'SELL' | 'HOLD';
  decision: 'AUTHORIZED' | 'REJECTED'; reason: string; status: string;
  quantity: number; notional: number; client_order_id?: string | null;
  broker_order_id?: string | null; broker_status?: string | null;
  filled_quantity: number; filled_average_price?: number | null;
  created_at: string; updated_at: string; values?: Record<string, unknown>
}
export type AlpacaPortfolio = {
  account: {
    provider: 'alpaca_paper'; environment: 'PAPER'; status?: string; crypto_status?: string;
    currency?: string; cash: number | null; equity: number | null; portfolio_value: number | null;
    buying_power: number | null; account_blocked?: boolean; trading_blocked?: boolean; as_of_utc?: string
  };
  assets: { count: number; eligible_count: number; crypto_status?: string; assets: AlpacaAssetEligibility[] };
  positions: { count: number; items: Array<Record<string, any>> };
  orders: { count: number; items: Array<Record<string, any>> };
  fills: { count: number; items: Array<Record<string, any>> };
  fees: { count: number; items: Array<Record<string, any>>; truncated: boolean };
  risk_context: {
    usable_for_risk: boolean; reason: string; risk_capital_limit: number; risk_equity: number;
    risk_available_cash: number; buying_power_ignored: boolean; portfolio_exposure: number;
    unrealized_pnl: number; realized_pnl: number | null; realized_pnl_complete: boolean;
    fills_observed: number; open_position_count: number; as_of_utc?: string;
    quote_balances?: { USD?: number | null; USDT?: number | null };
    quote_balance_source?: string; usdt_usd_rate?: number | null;
    market_quotes_error?: string | null; market_quote_count?: number
  };
  ledger_source: 'alpaca_paper_api'; local_paper_ledger_separate: true
}
