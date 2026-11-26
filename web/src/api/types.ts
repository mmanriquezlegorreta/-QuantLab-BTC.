export type Credentials = { username: string; password: string }
export type ApiEnvelope<T> = { data?: T; error?: string; loading: boolean; updatedAt?: Date }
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
  timestamp: string; details?: Record<string, unknown>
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
