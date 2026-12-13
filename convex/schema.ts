import { defineSchema, defineTable } from "convex/server";
import { v } from "convex/values";

export default defineSchema({
  schema_migrations: defineTable({
    version: v.number(),
    applied_at_utc: v.string(),
  }).index("by_version", ["version"]),

  event_ledger: defineTable({
    sequence_id: v.number(),
    event_id: v.string(),
    event_type: v.string(),
    schema_version: v.number(),
    occurred_at_utc: v.string(),
    recorded_at_utc: v.string(),
    correlation_id: v.string(),
    source: v.string(),
    environment: v.string(),
    payload_json: v.string(),
    payload_hash: v.string(),
  })
    .index("by_event_id", ["event_id"])
    .index("by_sequence_id", ["sequence_id"])
    .index("by_event_type", ["event_type"])
    .index("by_environment", ["environment"])
    .index("by_environment_type", ["environment", "event_type"]),

  event_outbox: defineTable({
    event_id: v.string(),
    event_type: v.string(),
    destination: v.string(),
    status: v.string(),
    created_at_utc: v.string(),
    dispatched_at_utc: v.optional(v.string()),
    retry_count: v.number(),
  })
    .index("by_event_id", ["event_id"])
    .index("by_status", ["status"]),

  event_counter: defineTable({
    counter_key: v.string(),
    next_sequence_id: v.number(),
    total_event_count: v.number(),
  }).index("by_counter_key", ["counter_key"]),

  order_intents: defineTable({
    intent_id: v.string(),
    client_order_id: v.string(),
    idempotency_key: v.string(),
    broker_order_id: v.optional(v.string()),
    strategy_id: v.string(),
    symbol: v.string(),
    action: v.string(),
    quantity: v.string(),
    filled_quantity: v.string(),
    filled_avg_price: v.string(),
    order_type: v.string(),
    limit_price: v.optional(v.string()),
    environment: v.string(),
    lifecycle_state: v.string(),
    payload_json: v.string(),
    created_at_utc: v.string(),
    updated_at_utc: v.string(),
  })
    .index("by_intent_id", ["intent_id"])
    .index("by_client_order_id", ["client_order_id"])
    .index("by_idempotency_key", ["idempotency_key"])
    .index("by_broker_order_id", ["broker_order_id"]),

  fill_events: defineTable({
    fill_uid: v.string(),
    order_id: v.string(),
    symbol: v.string(),
    action: v.string(),
    delta_qty: v.string(),
    incremental_price: v.optional(v.string()),
    cumulative_qty: v.optional(v.string()),
    cumulative_avg_price: v.optional(v.string()),
    fee: v.optional(v.string()),
    processed_at_utc: v.optional(v.string()),
    account_sequence: v.optional(v.number()),
    // Legacy fields preserved for backwards-compatible reading of pre-migration rows
    fill_price: v.optional(v.string()),
    commission: v.optional(v.string()),
    timestamp_utc: v.optional(v.string()),
    payload_json: v.string(),
  })
    .index("by_fill_uid", ["fill_uid"])
    .index("by_order_id", ["order_id"])
    .index("by_account_sequence", ["account_sequence"]),

  portfolio_state: defineTable({
    account_key: v.string(),
    initial_cash: v.string(),
    cash: v.string(),
    start_of_day_equity: v.string(),
    peak_equity: v.string(),
    realized_pnl: v.string(),
    total_fees: v.string(),
    last_reconciled_utc: v.optional(v.string()),
    updated_at_utc: v.string(),
    state_revision: v.optional(v.number()),
    recovery_state: v.optional(v.string()),
    recovery_started_at_utc: v.optional(v.string()),
    last_verified_revision: v.optional(v.number()),
    last_verified_at_utc: v.optional(v.string()),
    recovery_blocked_reason: v.optional(v.string()),
    last_daily_reset_date_et: v.optional(v.string()),
  }).index("by_account_key", ["account_key"]),

  broker_orphan_reconciliations: defineTable({
    reconciliation_id: v.string(),
    broker_order_id: v.string(),
    client_order_id: v.optional(v.string()),
    symbol: v.string(),
    side: v.string(),
    requested_qty: v.string(),
    filled_qty: v.string(),
    filled_avg_price: v.optional(v.string()),
    broker_status: v.string(),
    account_id: v.string(),
    source_response_hash: v.string(),
    resolution_status: v.string(),
    operator: v.string(),
    reconciled_at_utc: v.string(),
  })
    .index("by_reconciliation_id", ["reconciliation_id"])
    .index("by_broker_order_id", ["broker_order_id"]),

  daily_reset_audit: defineTable({
    reset_id: v.string(),
    trading_date_et: v.string(),
    derived_equity: v.string(),
    old_start_of_day_equity: v.string(),
    new_start_of_day_equity: v.string(),
    old_peak_equity: v.string(),
    new_peak_equity: v.string(),
    state_revision: v.number(),
    operator: v.string(),
    reset_at_utc: v.string(),
  })
    .index("by_trading_date_et", ["trading_date_et"])
    .index("by_reset_id", ["reset_id"]),

  fifo_lots: defineTable({
    lot_id: v.string(),
    symbol: v.string(),
    remaining_qty: v.string(),
    unit_cost: v.string(),
    acquired_at_utc: v.string(),
    order_id: v.string(),
  })
    .index("by_lot_id", ["lot_id"])
    .index("by_symbol", ["symbol"]),

  processed_fills: defineTable({
    fill_uid: v.string(),
    processed_at_utc: v.string(),
  }).index("by_fill_uid", ["fill_uid"]),

  idempotency_keys: defineTable({
    idempotency_key: v.string(),
    order_id: v.string(),
    created_at_utc: v.string(),
  }).index("by_idempotency_key", ["idempotency_key"]),

  system_control_state: defineTable({
    control_key: v.string(),
    is_paused: v.boolean(),
    pause_reason: v.string(),
    safe_mode: v.boolean(),
    safe_mode_reason: v.string(),
    environment: v.string(),
    updated_at_utc: v.string(),
    updated_by: v.string(),
  }).index("by_control_key", ["control_key"]),

  kill_switch_incidents: defineTable({
    incident_id: v.string(),
    event: v.string(),
    reason: v.string(),
    triggered_by: v.string(),
    status: v.string(),
    timestamp_utc: v.string(),
  }).index("by_incident_id", ["incident_id"]),

  strategy_lifecycle_state: defineTable({
    strategy_id: v.string(),
    lifecycle: v.string(),
    payload_json: v.string(),
    updated_at_utc: v.string(),
  }).index("by_strategy_id", ["strategy_id"]),

  strategy_deployments: defineTable({
    deployment_id: v.string(),
    strategy_id: v.string(),
    strategy_version: v.string(),
    parameter_hash: v.string(),
    qualification_id: v.string(),
    qualification_attempt_id: v.optional(v.string()),
    experiment_id: v.string(),
    code_version: v.string(),
    state: v.string(),
    deployed_by: v.string(),
    deployed_at_utc: v.string(),
    deactivated_at_utc: v.optional(v.string()),
    deactivation_reason: v.optional(v.string()),
    payload_json: v.string(),
  })
    .index("by_deployment_id", ["deployment_id"])
    .index("by_strategy_state", ["strategy_id", "state"])
    .index("by_state", ["state"]),

  qualification_records: defineTable({
    qualification_id: v.string(),
    attempt_id: v.optional(v.string()),
    strategy_id: v.string(),
    strategy_version: v.string(),
    parameter_hash: v.string(),
    experiment_id: v.string(),
    backtest_config_hash: v.string(),
    code_version: v.string(),
    decision: v.string(),
    payload_json: v.string(),
    evaluated_at_utc: v.string(),
  })
    .index("by_qualification_id", ["qualification_id"])
    .index("by_attempt_id", ["attempt_id"])
    .index("by_strategy_id", ["strategy_id"])
    .index("by_identity", ["strategy_id", "strategy_version", "parameter_hash", "code_version"]),

  dataset_manifests: defineTable({
    manifest_id: v.string(),
    strategy_id: v.string(),
    timeframe: v.string(),
    source_feed: v.string(),
    adjustment: v.string(),
    data_hash: v.string(),
    benchmark_hash: v.string(),
    payload_json: v.string(),
    created_at_utc: v.string(),
  }).index("by_manifest_id", ["manifest_id"]),

  dataset_snapshots: defineTable({
    snapshot_id: v.string(),
    manifest_id: v.string(),
    symbol: v.string(),
    timeframe: v.string(),
    source_feed: v.string(),
    adjustment_basis: v.string(),
    data_hash: v.string(),
    bars_json: v.string(),
    retrieved_at_utc: v.string(),
    created_at_utc: v.string(),
  })
    .index("by_snapshot_id", ["snapshot_id"])
    .index("by_manifest_id", ["manifest_id"]),

  consumed_holdouts: defineTable({
    holdout_key: v.string(),
    strategy_id: v.string(),
    strategy_version: v.string(),
    parameter_hash: v.string(),
    consumed_at_utc: v.string(),
    dataset_manifest_id: v.optional(v.string()),
    start_epoch_ms: v.optional(v.number()),
    end_epoch_ms: v.optional(v.number()),
    embargo_ms: v.optional(v.number()),
    reservation_id: v.optional(v.string()),
    state: v.optional(v.string()),
    reserved_at_utc: v.optional(v.string()),
    finalized_at_utc: v.optional(v.string()),
    qualification_id: v.optional(v.string()),
  })
    .index("by_holdout_key", ["holdout_key"])
    .index("by_strategy_start", ["strategy_id", "start_epoch_ms"]),

  holdout_active_locks: defineTable({
    holdout_key: v.string(),
    reservation_id: v.string(),
    strategy_id: v.string(),
    strategy_version: v.string(),
    parameter_hash: v.string(),
    dataset_manifest_id: v.string(),
    start_epoch_ms: v.number(),
    end_epoch_ms: v.number(),
    embargo_ms: v.number(),
    state: v.string(), // "RESERVED" | "CONSUMED"
    qualification_id: v.optional(v.string()),
    attempt_id: v.optional(v.string()),
    updated_at_utc: v.string(),
  })
    .index("by_holdout_key", ["holdout_key"])
    .index("by_strategy_start", ["strategy_id", "start_epoch_ms"]),

  evaluation_attempts: defineTable({
    attempt_id: v.string(),
    experiment_id: v.string(),
    strategy_id: v.string(),
    strategy_version: v.string(),
    outcome: v.string(),
    payload_json: v.string(),
    created_at_utc: v.string(),
  }).index("by_attempt_id", ["attempt_id"]),

  strategy_reviews: defineTable({
    review_id: v.string(),
    strategy_id: v.string(),
    strategy_version: v.string(),
    specialist_id: v.string(),
    role: v.string(),
    verdict: v.string(),
    confidence: v.number(),
    model_runtime_id: v.optional(v.string()),
    model_id: v.optional(v.string()),
    request_id: v.optional(v.string()),
    payload_json: v.string(),
    created_at_utc: v.string(),
  })
    .index("by_review_id", ["review_id"])
    .index("by_strategy_id", ["strategy_id"]),

  experiment_registry: defineTable({
    experiment_id: v.string(),
    strategy_id: v.string(),
    strategy_version: v.optional(v.string()),
    strategy_family: v.string(),
    parameters_json: v.string(),
    parameter_hash: v.optional(v.string()),
    universe_json: v.optional(v.string()),
    timeframe: v.optional(v.string()),
    eval_config_hash: v.optional(v.string()),
    data_window: v.optional(v.string()),
    data_hash: v.optional(v.string()),
    fill_model_version: v.optional(v.string()),
    code_revision: v.optional(v.string()),
    evaluation_status: v.optional(v.string()), // "TESTED" | "PROPOSED"
    sample_count: v.optional(v.number()),
    sharpe_ratio: v.number(),
    deflated_sharpe_json: v.optional(v.string()),
    max_drawdown: v.number(),
    outcome: v.optional(v.string()),
    selected: v.number(),
    created_at_utc: v.string(),
    evaluated_at_utc: v.optional(v.string()),
  })
    .index("by_experiment_id", ["experiment_id"])
    .index("by_strategy_id", ["strategy_id"])
    .index("by_strategy_family", ["strategy_family"])
    .index("by_strategy_status", ["strategy_id", "evaluation_status"])
    .index("by_family_status", ["strategy_family", "evaluation_status"])
    .index("by_eval_identity", ["strategy_id", "eval_config_hash", "data_hash", "evaluation_status"]),

  telegram_outbox: defineTable({
    alert_key: v.string(),
    severity: v.string(),
    title: v.string(),
    body: v.string(),
    status: v.string(),
    attempts: v.number(),
    next_attempt_epoch: v.number(),
    last_attempt_at: v.optional(v.string()),
    last_error: v.optional(v.string()),
    created_at: v.string(),
    delivered_at: v.optional(v.string()),
  })
    .index("by_alert_key", ["alert_key"])
    .index("by_status", ["status"]),

  integrity_checks: defineTable({
    check_id: v.string(),
    intact: v.boolean(),
    details_json: v.string(),
    verified_at_utc: v.string(),
  }).index("by_check_id", ["check_id"]),

  session_revocations: defineTable({
    jti: v.string(),
    revoked_at_epoch: v.number(),
    expires_at_epoch: v.number(),
  })
    .index("by_jti", ["jti"])
    .index("by_expires_at", ["expires_at_epoch"]),

  login_throttle: defineTable({
    client_key: v.string(),
    failed_attempts: v.number(),
    first_failed_epoch: v.number(),
    locked_until_epoch: v.number(),
    updated_at_epoch: v.number(),
  }).index("by_client_key", ["client_key"]),

  trading_calendar_sessions: defineTable({
    date_et: v.string(),
    is_open: v.boolean(),
    open_et: v.optional(v.string()),
    close_et: v.optional(v.string()),
    source: v.string(),
    verified_at_utc: v.string(),
  }).index("by_date_et", ["date_et"]),

  orphan_reconciliation_state: defineTable({
    state_key: v.string(),
    revision: v.number(),
    updated_at_utc: v.string(),
  }).index("by_state_key", ["state_key"]),

  autonomous_monitor_state: defineTable({
    monitor_key: v.string(),
    state: v.string(), // "PAUSED" | "RUNNING"
    revision: v.number(),
    updated_at_utc: v.string(),
    operator: v.string(),
    reason: v.string(),
  }).index("by_monitor_key", ["monitor_key"]),

  autonomous_monitor_events: defineTable({
    event_id: v.string(),
    from_state: v.string(),
    to_state: v.string(),
    revision: v.number(),
    operator: v.string(),
    reason: v.string(),
    occurred_at_utc: v.string(),
  })
    .index("by_event_id", ["event_id"])
    .index("by_occurred_at_utc", ["occurred_at_utc"]),

  scan_cycle_diagnostics: defineTable({
    cycle_id: v.string(),
    build_sha: v.string(),
    started_at_utc: v.string(),
    ended_at_utc: v.string(),
    monitor_state: v.string(),
    market_phase: v.string(),
    execution_ready: v.boolean(),
    verified_paper_deployments_count: v.number(),
    symbols_considered: v.array(v.string()),
    outcome_counts_json: v.string(),
    outcomes_json: v.string(),
  })
    .index("by_cycle_id", ["cycle_id"])
    .index("by_ended_at_utc", ["ended_at_utc"]),
});
