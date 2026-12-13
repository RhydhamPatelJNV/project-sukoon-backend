import { internalMutation, internalQuery } from "./_generated/server";
import { v } from "convex/values";

const FIXED_SCALE = 1_000_000_000_000n; // 1e12 fixed-point precision for exact FIFO arithmetic
const MAX_FIFO_UPDATES_PER_FILL = 50;
const TERMINAL_ORDER_STATES = new Set(["FILLED", "CANCELED", "REJECTED", "EXPIRED"]);
const ALLOWED_ORDER_TRANSITIONS: Record<string, Set<string>> = {
  CREATED: new Set(["CREATED", "VALIDATED", "REJECTED", "CANCELED"]),
  VALIDATED: new Set(["VALIDATED", "GUARDIAN_APPROVED", "REJECTED", "CANCELED"]),
  GUARDIAN_APPROVED: new Set(["GUARDIAN_APPROVED", "SUBMITTED", "REJECTED", "CANCELED"]),
  SUBMITTED: new Set(["SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "FILLED", "REJECTED", "CANCELED", "EXPIRED", "UNKNOWN_REQUIRES_RECONCILIATION"]),
  ACKNOWLEDGED: new Set(["ACKNOWLEDGED", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "UNKNOWN_REQUIRES_RECONCILIATION"]),
  PARTIALLY_FILLED: new Set(["PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "UNKNOWN_REQUIRES_RECONCILIATION"]),
  UNKNOWN_REQUIRES_RECONCILIATION: new Set(["UNKNOWN_REQUIRES_RECONCILIATION", "ACKNOWLEDGED", "PARTIALLY_FILLED", "FILLED", "CANCELED", "REJECTED", "EXPIRED"]),
  FILLED: new Set(["FILLED"]),
  CANCELED: new Set(["CANCELED"]),
  REJECTED: new Set(["REJECTED"]),
  EXPIRED: new Set(["EXPIRED"]),
};

export function parseFixed12(raw: string): bigint {
  if (typeof raw !== "string") {
    throw new Error("Invalid decimal input: must be string");
  }
  const s = raw.trim();
  if (s.length === 0 || s !== raw) {
    throw new Error(`Invalid decimal string (empty or whitespace): '${raw}'`);
  }
  if (!/^-?\d+(\.\d+)?$/.test(s)) {
    throw new Error(`Invalid decimal string: '${raw}'`);
  }
  const neg = s.startsWith("-");
  const unsigned = neg ? s.slice(1) : s;
  const [intPart, fracPart = ""] = unsigned.split(".");
  if (fracPart.length > 12) {
    const extra = fracPart.slice(12);
    if (!/^0*$/.test(extra)) {
      throw new Error(`Decimal precision exceeds 12 places: '${raw}'`);
    }
  }
  const paddedFrac = fracPart.slice(0, 12).padEnd(12, "0");
  const val = BigInt(intPart) * FIXED_SCALE + BigInt(paddedFrac);
  return neg ? -val : val;
}

export function formatFixed12(val: bigint): string {
  const neg = val < 0n;
  const abs = neg ? -val : val;
  const intPart = abs / FIXED_SCALE;
  const fracPart = (abs % FIXED_SCALE).toString().padStart(12, "0").replace(/0+$/, "");
  const body = fracPart.length > 0 ? `${intPart}.${fracPart}` : `${intPart}`;
  return neg && abs !== 0n ? `-${body}` : body;
}

const CURRENCY_ROUND4_UNIT = 100_000_000n; // 0.0001 in 1e12 scale

export function round4Fixed12(val: bigint): bigint {
  const neg = val < 0n;
  const abs = neg ? -val : val;
  const half = CURRENCY_ROUND4_UNIT / 2n;
  const rounded = ((abs + half) / CURRENCY_ROUND4_UNIT) * CURRENCY_ROUND4_UNIT;
  return neg && rounded !== 0n ? -rounded : rounded;
}

export function mulFixed12Round12(a: bigint, b: bigint): bigint {
  const prod = a * b; // 1e24 scale
  const neg = prod < 0n;
  const abs = neg ? -prod : prod;
  const half = FIXED_SCALE / 2n;
  const scaled = (abs + half) / FIXED_SCALE;
  return neg && scaled !== 0n ? -scaled : scaled;
}

function validateOrderLifecycleTransition(
  currentState: string,
  nextState: string,
  currentFilledQty: string,
  nextFilledQty: string
): void {
  const allowed = ALLOWED_ORDER_TRANSITIONS[currentState];
  if (!allowed || !allowed.has(nextState)) {
    throw new Error(`INVALID_ORDER_TRANSITION: ${currentState} -> ${nextState}`);
  }
  if (TERMINAL_ORDER_STATES.has(currentState) && currentState !== nextState) {
    throw new Error(`TERMINAL_ORDER_IMMUTABLE: ${currentState} -> ${nextState}`);
  }
  if (parseFixed12(nextFilledQty) < parseFixed12(currentFilledQty)) {
    throw new Error(`FILL_QUANTITY_REGRESSION: ${nextFilledQty} < ${currentFilledQty}`);
  }
}

async function bumpAccountRevision(ctx: any, updatedAtUtc?: string): Promise<number> {
  const ps = await ctx.db
    .query("portfolio_state")
    .withIndex("by_account_key", (q: any) => q.eq("account_key", "primary"))
    .first();
  const nowUtc = updatedAtUtc || new Date().toISOString();
  if (ps) {
    const nextRev = (ps.state_revision ?? 0) + 1;
    await ctx.db.patch(ps._id, { state_revision: nextRev, updated_at_utc: nowUtc });
    return nextRev;
  }
  await ctx.db.insert("portfolio_state", {
    account_key: "primary",
    initial_cash: "0",
    cash: "0",
    start_of_day_equity: "0",
    peak_equity: "0",
    realized_pnl: "0",
    total_fees: "0",
    state_revision: 1,
    updated_at_utc: nowUtc,
  });
  return 1;
}

export const ping = internalQuery({
  args: {},
  handler: async (ctx) => {
    const migrations = await ctx.db.query("schema_migrations").take(50);
    const maxVersion = migrations.reduce((acc, m) => Math.max(acc, m.version), 0);
    return { ok: true, schema_version: maxVersion, migration_count: migrations.length };
  },
});

export const ensureSchemaVersion = internalMutation({
  args: { version: v.number(), applied_at_utc: v.string() },
  handler: async (ctx, args) => {
    const existing = await ctx.db
      .query("schema_migrations")
      .withIndex("by_version", (q) => q.eq("version", args.version))
      .first();
    if (!existing) {
      await ctx.db.insert("schema_migrations", {
        version: args.version,
        applied_at_utc: args.applied_at_utc,
      });
    }
    return { version: args.version, applied: true };
  },
});

export const appendEvent = internalMutation({
  args: {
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
    outbox_destination: v.optional(v.string()),
  },
  handler: async (ctx, args) => {
    const existing = await ctx.db
      .query("event_ledger")
      .withIndex("by_event_id", (q) => q.eq("event_id", args.event_id))
      .first();
    if (existing) {
      return { duplicate: true, sequence_id: existing.sequence_id };
    }
    let counter = await ctx.db
      .query("event_counter")
      .withIndex("by_counter_key", (q) => q.eq("counter_key", "primary"))
      .first();
    let nextSeq: number;
    if (!counter) {
      const latest = await ctx.db
        .query("event_ledger")
        .withIndex("by_sequence_id")
        .order("desc")
        .first();
      const baseSeq = latest ? latest.sequence_id : 0;
      nextSeq = baseSeq + 1;
      await ctx.db.insert("event_counter", {
        counter_key: "primary",
        next_sequence_id: nextSeq + 1,
        total_event_count: nextSeq,
      });
    } else {
      nextSeq = counter.next_sequence_id;
      await ctx.db.patch(counter._id, {
        next_sequence_id: nextSeq + 1,
        total_event_count: counter.total_event_count + 1,
      });
    }
    await ctx.db.insert("event_ledger", {
      sequence_id: nextSeq,
      event_id: args.event_id,
      event_type: args.event_type,
      schema_version: args.schema_version,
      occurred_at_utc: args.occurred_at_utc,
      recorded_at_utc: args.recorded_at_utc,
      correlation_id: args.correlation_id,
      source: args.source,
      environment: args.environment,
      payload_json: args.payload_json,
      payload_hash: args.payload_hash,
    });
    if (args.outbox_destination) {
      await ctx.db.insert("event_outbox", {
        event_id: args.event_id,
        event_type: args.event_type,
        destination: args.outbox_destination,
        status: "PENDING",
        created_at_utc: args.recorded_at_utc,
        retry_count: 0,
      });
    }
    await bumpAccountRevision(ctx, args.recorded_at_utc);
    return { duplicate: false, sequence_id: nextSeq };
  },
});

export const countEvents = internalQuery({
  args: {},
  handler: async (ctx) => {
    const counter = await ctx.db
      .query("event_counter")
      .withIndex("by_counter_key", (q) => q.eq("counter_key", "primary"))
      .first();
    if (counter) {
      return { count: counter.total_event_count };
    }
    const latest = await ctx.db
      .query("event_ledger")
      .withIndex("by_sequence_id")
      .order("desc")
      .first();
    return { count: latest ? latest.sequence_id : 0 };
  },
});

export const queryEventsPage = internalQuery({
  args: {
    event_type: v.optional(v.string()),
    environment: v.optional(v.string()),
    limit: v.number(),
    cursor: v.optional(v.union(v.string(), v.null())),
    after_sequence_id: v.optional(v.number()),
  },
  handler: async (ctx, args) => {
    if (args.limit <= 0 || args.limit > 200) {
      throw new Error("Invalid pagination bounds: 1 <= limit <= 200 required.");
    }
    const safeLimit = Math.min(Math.max(1, args.limit), 200);
    let page;
    if (args.environment && args.event_type) {
      const envU = args.environment.toUpperCase();
      page = await ctx.db
        .query("event_ledger")
        .withIndex("by_environment_type", (q) =>
          q.eq("environment", envU).eq("event_type", args.event_type!)
        )
        .order("asc")
        .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    } else if (args.event_type) {
      page = await ctx.db
        .query("event_ledger")
        .withIndex("by_event_type", (q) => q.eq("event_type", args.event_type!))
        .order("asc")
        .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    } else if (args.environment) {
      const envU = args.environment.toUpperCase();
      page = await ctx.db
        .query("event_ledger")
        .withIndex("by_environment", (q) => q.eq("environment", envU))
        .order("asc")
        .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    } else if (args.after_sequence_id !== undefined && args.after_sequence_id > 0 && !args.cursor) {
      page = await ctx.db
        .query("event_ledger")
        .withIndex("by_sequence_id", (q) => q.gt("sequence_id", args.after_sequence_id!))
        .order("asc")
        .paginate({ numItems: safeLimit, cursor: null });
    } else {
      page = await ctx.db
        .query("event_ledger")
        .withIndex("by_sequence_id")
        .order("asc")
        .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    }
    return {
      items: page.page,
      continue_cursor: page.continueCursor,
      is_done: page.isDone,
    };
  },
});

export const getSystemControlState = internalQuery({
  args: {},
  handler: async (ctx) => {
    return await ctx.db
      .query("system_control_state")
      .withIndex("by_control_key", (q) => q.eq("control_key", "primary"))
      .first();
  },
});

export const saveSystemControlState = internalMutation({
  args: {
    is_paused: v.boolean(),
    pause_reason: v.string(),
    safe_mode: v.boolean(),
    safe_mode_reason: v.string(),
    environment: v.string(),
    updated_at_utc: v.string(),
    updated_by: v.string(),
  },
  handler: async (ctx, args) => {
    const existing = await ctx.db
      .query("system_control_state")
      .withIndex("by_control_key", (q) => q.eq("control_key", "primary"))
      .first();
    const doc = { control_key: "primary", ...args };
    if (existing) {
      await ctx.db.patch(existing._id, doc);
    } else {
      await ctx.db.insert("system_control_state", doc);
    }
    return { ok: true };
  },
});
export const recordKillSwitchIncident = internalMutation({
  args: {
    incident_id: v.string(),
    event: v.string(),
    reason: v.string(),
    triggered_by: v.string(),
    status: v.string(),
    timestamp_utc: v.string(),
  },
  handler: async (ctx, args) => {
    const existing = await ctx.db
      .query("kill_switch_incidents")
      .withIndex("by_incident_id", (q) => q.eq("incident_id", args.incident_id))
      .first();
    if (!existing) {
      await ctx.db.insert("kill_switch_incidents", args);
    }
    return { ok: true };
  },
});

export const listKillSwitchIncidents = internalQuery({
  args: { limit: v.number() },
  handler: async (ctx, args) => {
    const safeLimit = Math.min(Math.max(1, args.limit), 200);
    return await ctx.db
      .query("kill_switch_incidents")
      .order("desc")
      .take(safeLimit);
  },
});

export const upsertOrderIntent = internalMutation({
  args: {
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
  },
  handler: async (ctx, args) => {
    const existing = await ctx.db
      .query("order_intents")
      .withIndex("by_idempotency_key", (q) => q.eq("idempotency_key", args.idempotency_key))
      .first();
    if (existing) {
      let exPayload: Record<string, any> = {};
      let newPayload: Record<string, any> = {};
      try {
        exPayload = JSON.parse(existing.payload_json || "{}");
        newPayload = JSON.parse(args.payload_json || "{}");
      } catch {
        throw new Error("ORDER_INTENT_INVALID_PAYLOAD_JSON");
      }
      const immutableMismatch =
        existing.client_order_id !== args.client_order_id ||
        existing.environment !== args.environment ||
        existing.strategy_id !== args.strategy_id ||
        existing.symbol !== args.symbol ||
        existing.action !== args.action ||
        parseFixed12(existing.quantity) !== parseFixed12(args.quantity) ||
        existing.order_type !== args.order_type ||
        (existing.limit_price ?? "") !== (args.limit_price ?? "") ||
        String(exPayload.strategy_version ?? "") !== String(newPayload.strategy_version ?? "") ||
        String(exPayload.time_in_force ?? "") !== String(newPayload.time_in_force ?? "") ||
        Boolean(exPayload.extended_hours ?? false) !== Boolean(newPayload.extended_hours ?? false);
      if (immutableMismatch) {
        throw new Error(
          `ORDER_IDEMPOTENCY_CONFLICT: idempotency_key=${args.idempotency_key} reused for different order identity`
        );
      }
      if (
        existing.broker_order_id &&
        args.broker_order_id &&
        existing.broker_order_id !== args.broker_order_id &&
        existing.broker_order_id !== existing.intent_id
      ) {
        throw new Error(
          `ORDER_BROKER_ID_CONFLICT: cannot reassign broker_order_id from ${existing.broker_order_id} to ${args.broker_order_id}`
        );
      }
      validateOrderLifecycleTransition(
        existing.lifecycle_state,
        args.lifecycle_state,
        existing.filled_quantity,
        args.filled_quantity
      );
      const nextBrokerId = args.broker_order_id || existing.broker_order_id;
      await ctx.db.patch(existing._id, {
        broker_order_id: nextBrokerId,
        filled_quantity: args.filled_quantity,
        filled_avg_price: args.filled_avg_price,
        lifecycle_state: args.lifecycle_state,
        payload_json: args.payload_json,
        updated_at_utc: args.updated_at_utc,
      });
      if (nextBrokerId) {
        const idem = await ctx.db
          .query("idempotency_keys")
          .withIndex("by_idempotency_key", (q) => q.eq("idempotency_key", args.idempotency_key))
          .first();
        if (idem && idem.order_id !== nextBrokerId) {
          await ctx.db.patch(idem._id, { order_id: nextBrokerId });
        }
      }
    } else {
      await ctx.db.insert("order_intents", args);
      const idem = await ctx.db
        .query("idempotency_keys")
        .withIndex("by_idempotency_key", (q) => q.eq("idempotency_key", args.idempotency_key))
        .first();
      if (!idem) {
        await ctx.db.insert("idempotency_keys", {
          idempotency_key: args.idempotency_key,
          order_id: args.broker_order_id || args.intent_id,
          created_at_utc: args.created_at_utc,
        });
      }
    }
    const rev = await bumpAccountRevision(ctx, args.updated_at_utc);
    return { ok: true, state_revision: rev };
  },
});

export const applyFillTransactionally = internalMutation({
  args: {
    fill_uid: v.string(),
    order_id: v.string(),
    symbol: v.string(),
    action: v.string(),
    delta_qty: v.string(),
    incremental_price: v.string(),
    cumulative_qty: v.string(),
    cumulative_avg_price: v.string(),
    fee: v.string(),
    processed_at_utc: v.string(),
    fill_payload_json: v.string(),
    expected_state_revision: v.optional(v.number()),
    order_intent: v.optional(
      v.object({
        client_order_id: v.string(),
        broker_order_id: v.optional(v.string()),
        filled_quantity: v.string(),
        filled_avg_price: v.string(),
        lifecycle_state: v.string(),
        payload_json: v.string(),
        updated_at_utc: v.string(),
      })
    ),
    portfolio: v.object({
      initial_cash: v.string(),
      cash: v.string(),
      start_of_day_equity: v.string(),
      peak_equity: v.string(),
      realized_pnl: v.string(),
      total_fees: v.string(),
      last_reconciled_utc: v.optional(v.string()),
      updated_at_utc: v.string(),
    }),
    fifo_inserts: v.optional(
      v.array(
        v.object({
          lot_id: v.string(),
          symbol: v.string(),
          remaining_qty: v.string(),
          unit_cost: v.string(),
          acquired_at_utc: v.string(),
          order_id: v.string(),
        })
      )
    ),
    fifo_updates: v.optional(
      v.array(
        v.object({
          lot_id: v.string(),
          consumed_qty: v.string(),
          expected_remaining_qty: v.string(),
        })
      )
    ),
  },
  handler: async (ctx, args) => {
    const ps = await ctx.db
      .query("portfolio_state")
      .withIndex("by_account_key", (q: any) => q.eq("account_key", "primary"))
      .first();
    const currentRevision = ps?.state_revision ?? 0;

    // ── Phase A: Read-only validation (ZERO writes allowed in Phase A) ──────────
    const already = await ctx.db
      .query("processed_fills")
      .withIndex("by_fill_uid", (q) => q.eq("fill_uid", args.fill_uid))
      .first();
    if (already) {
      const existingFill = await ctx.db
        .query("fill_events")
        .withIndex("by_fill_uid", (q) => q.eq("fill_uid", args.fill_uid))
        .first();
      const economicMismatch =
        !existingFill ||
        existingFill.order_id !== args.order_id ||
        existingFill.symbol !== args.symbol ||
        existingFill.action !== args.action ||
        existingFill.delta_qty !== args.delta_qty ||
        existingFill.incremental_price !== args.incremental_price ||
        (existingFill.cumulative_qty ?? "") !== args.cumulative_qty ||
        (existingFill.cumulative_avg_price ?? "") !== args.cumulative_avg_price ||
        (existingFill.fee ?? "") !== args.fee ||
        (existingFill.processed_at_utc ?? "") !== args.processed_at_utc ||
        (existingFill.payload_json ?? "") !== args.fill_payload_json;
      if (economicMismatch) {
        throw new Error(`IDEMPOTENCY_PAYLOAD_CONFLICT: fill_uid=${args.fill_uid} payload mismatch`);
      }
      return { duplicate: true, conflict: false, current_revision: currentRevision };
    }

    if (args.expected_state_revision !== undefined && args.expected_state_revision !== currentRevision) {
      return { duplicate: false, conflict: true, current_revision: currentRevision };
    }

    const fifoInserts = args.fifo_inserts ?? [];
    const fifoUpdates = args.fifo_updates ?? [];
    if (fifoUpdates.length > MAX_FIFO_UPDATES_PER_FILL) {
      throw new Error(
        `FIFO_COMPLEXITY_LIMIT: ${fifoUpdates.length} lot updates exceeds maximum ${MAX_FIFO_UPDATES_PER_FILL}`
      );
    }

    const actionUpper = args.action.toUpperCase();
    const deltaFixed = parseFixed12(args.delta_qty);
    const incPriceFixed = parseFixed12(args.incremental_price);
    const feeFixed = parseFixed12(args.fee);
    const cashFixed = parseFixed12(args.portfolio.cash);
    const initCashFixed = parseFixed12(args.portfolio.initial_cash);
    parseFixed12(args.portfolio.start_of_day_equity);
    parseFixed12(args.portfolio.peak_equity);
    const realizedFixed = parseFixed12(args.portfolio.realized_pnl);
    const totalFeesFixed = parseFixed12(args.portfolio.total_fees);
    if (deltaFixed <= 0n || incPriceFixed <= 0n || feeFixed < 0n || cashFixed < 0n || initCashFixed <= 0n || totalFeesFixed < 0n) {
      throw new Error("INVALID_FILL_OR_PORTFOLIO_AMOUNTS");
    }

    // Authoritative pre-fill Convex state (never trust caller-supplied totals blindly).
    // If portfolio_state is an uninitialized placeholder created by upsertOrderIntent (all zeros),
    // treat initial_cash/cash as initializing from initCashFixed.
    const psUninitialized =
      !ps ||
      (parseFixed12(ps.initial_cash) === 0n &&
        parseFixed12(ps.cash) === 0n &&
        parseFixed12(ps.total_fees) === 0n &&
        parseFixed12(ps.realized_pnl) === 0n);
    const initCashBefore = psUninitialized ? initCashFixed : parseFixed12(ps!.initial_cash);
    const cashBefore = psUninitialized ? initCashFixed : parseFixed12(ps!.cash);
    const feesBefore = psUninitialized ? 0n : parseFixed12(ps!.total_fees);
    const realizedBefore = psUninitialized ? 0n : parseFixed12(ps!.realized_pnl);
    const sodBefore = psUninitialized ? initCashFixed : parseFixed12(ps!.start_of_day_equity);
    const peakBefore = psUninitialized ? initCashFixed : parseFixed12(ps!.peak_equity);
    const callerSod = parseFixed12(args.portfolio.start_of_day_equity);
    const callerPeak = parseFixed12(args.portfolio.peak_equity);
    if (callerSod <= 0n || callerPeak <= 0n) {
      throw new Error("INVALID_FILL_OR_PORTFOLIO_AMOUNTS");
    }
    if (callerSod !== sodBefore) {
      throw new Error(
        `RISK_REFERENCE_EQUITY_TAMPERED: start_of_day_equity=${args.portfolio.start_of_day_equity} != authoritative=${formatFixed12(sodBefore)}`
      );
    }
    if (callerPeak !== peakBefore) {
      throw new Error(
        `RISK_REFERENCE_EQUITY_TAMPERED: peak_equity=${args.portfolio.peak_equity} != authoritative=${formatFixed12(peakBefore)}`
      );
    }
    if (initCashFixed !== initCashBefore) {
      throw new Error(
        `ACCOUNTING_INVARIANT_MISMATCH: initial_cash=${args.portfolio.initial_cash} != authoritative=${formatFixed12(initCashBefore)}`
      );
    }

    if (!args.order_intent) {
      throw new Error("ORDER_INTENT_REQUIRED: broker fill must bind to a persisted order intent");
    }
    const cumQtyFixed = parseFixed12(args.cumulative_qty);
    if (parseFixed12(args.order_intent.filled_quantity) !== cumQtyFixed) {
      throw new Error("ORDER_INTENT_FILLED_QTY_MISMATCH");
    }
    const existingOrderIntent = await ctx.db
      .query("order_intents")
      .withIndex("by_client_order_id", (q) => q.eq("client_order_id", args.order_intent!.client_order_id))
      .first();
    if (!existingOrderIntent) {
      throw new Error(`ORDER_INTENT_MISSING: client_order_id=${args.order_intent.client_order_id}`);
    }
    if (existingOrderIntent.symbol !== args.symbol) {
      throw new Error(
        `ORDER_INTENT_SYMBOL_MISMATCH: intent=${existingOrderIntent.symbol} fill=${args.symbol}`
      );
    }
    if (existingOrderIntent.action.toUpperCase() !== actionUpper) {
      throw new Error(
        `ORDER_INTENT_SIDE_MISMATCH: intent=${existingOrderIntent.action} fill=${args.action}`
      );
    }
    if (
      (existingOrderIntent.broker_order_id &&
        args.order_id !== existingOrderIntent.broker_order_id &&
        args.order_id !== existingOrderIntent.intent_id) ||
      (args.order_intent.broker_order_id &&
        existingOrderIntent.broker_order_id &&
        args.order_intent.broker_order_id !== existingOrderIntent.broker_order_id)
    ) {
      throw new Error(
        `ORDER_INTENT_ORDER_ID_MISMATCH: fill_order_id=${args.order_id} intent_broker_order_id=${existingOrderIntent.broker_order_id}`
      );
    }
    const orderedQtyFixed = parseFixed12(existingOrderIntent.quantity);
    const prevFilledFixed = parseFixed12(existingOrderIntent.filled_quantity);
    if (cumQtyFixed <= prevFilledFixed) {
      throw new Error(
        `ORDER_INTENT_CUMULATIVE_REGRESSION: cumulative_qty=${args.cumulative_qty} <= persisted_filled_quantity=${existingOrderIntent.filled_quantity}`
      );
    }
    if (cumQtyFixed > orderedQtyFixed) {
      throw new Error(
        `ORDER_INTENT_OVERFILL: cumulative_qty=${args.cumulative_qty} > ordered_qty=${existingOrderIntent.quantity}`
      );
    }
    const expectedDelta = cumQtyFixed - prevFilledFixed;
    if (deltaFixed !== expectedDelta) {
      throw new Error(
        `ORDER_INTENT_DELTA_MISMATCH: delta_qty=${args.delta_qty} != expected_delta=${formatFixed12(expectedDelta)}`
      );
    }
    // Validate cumulative-average-price notional against authoritative prior state:
    // Q_after * avg_after ≈ Q_before * avg_before + delta_qty * incremental_price
    // Tolerance: 0.0001 * Q_after (4-decimal-place broker price rounding precision).
    const avgBeforeFixed = parseFixed12(existingOrderIntent.filled_avg_price);
    const avgAfterFixed = parseFixed12(args.cumulative_avg_price);
    if (avgAfterFixed <= 0n) {
      throw new Error("INVALID_FILL_OR_PORTFOLIO_AMOUNTS");
    }
    const notionalLhs = cumQtyFixed * avgAfterFixed;
    const notionalRhs = prevFilledFixed * avgBeforeFixed + deltaFixed * incPriceFixed;
    const notionalDiff = notionalLhs >= notionalRhs ? notionalLhs - notionalRhs : notionalRhs - notionalLhs;
    const notionalTol = cumQtyFixed * CURRENCY_ROUND4_UNIT + FIXED_SCALE;
    if (notionalDiff > notionalTol) {
      throw new Error(
        `ORDER_INTENT_AVG_PRICE_NOTIONAL_MISMATCH: diff=${notionalDiff.toString()} > tol=${notionalTol.toString()}`
      );
    }
    validateOrderLifecycleTransition(
      existingOrderIntent.lifecycle_state,
      args.order_intent.lifecycle_state,
      existingOrderIntent.filled_quantity,
      args.order_intent.filled_quantity
    );

    const grossNotional = mulFixed12Round12(deltaFixed, incPriceFixed);
    const expectedFeesAfter = round4Fixed12(feesBefore + feeFixed);
    let expectedCashAfter = 0n;
    let expectedRealizedAfter = realizedBefore;

    type PlannedLotOp = { docId: any; newRemaining: bigint };
    const plannedLotOps: PlannedLotOp[] = [];

    if (actionUpper === "BUY") {
      if (fifoUpdates.length !== 0 || fifoInserts.length !== 1) {
        throw new Error("BUY fill must provide exactly 1 fifo_insert and 0 fifo_updates");
      }
      const ins = fifoInserts[0];
      if (
        ins.symbol !== args.symbol ||
        parseFixed12(ins.remaining_qty) !== deltaFixed ||
        parseFixed12(ins.unit_cost) !== incPriceFixed
      ) {
        throw new Error("BUY fifo_insert symbol, remaining_qty, or unit_cost invalid");
      }
      const existingLot = await ctx.db
        .query("fifo_lots")
        .withIndex("by_lot_id", (q) => q.eq("lot_id", ins.lot_id))
        .first();
      if (existingLot) {
        throw new Error(`FIFO_DUPLICATE_LOT_ID: lot_id=${ins.lot_id}`);
      }
      expectedCashAfter = round4Fixed12(cashBefore - grossNotional - feeFixed);
      expectedRealizedAfter = round4Fixed12(realizedBefore);
    } else if (actionUpper === "SELL") {
      if (fifoInserts.length !== 0) {
        throw new Error("SELL fill cannot include fifo_inserts");
      }
      const symbolLots: any[] = [];
      let lotCursor: string | null = null;
      while (true) {
        const lotPage: any = await ctx.db
          .query("fifo_lots")
          .withIndex("by_symbol", (q) => q.eq("symbol", args.symbol))
          .order("asc")
          .paginate({ numItems: 200, cursor: lotCursor });
        symbolLots.push(...lotPage.page);
        if (lotPage.isDone) break;
        lotCursor = lotPage.continueCursor;
      }
      const canonicalLots = [...symbolLots].sort((a, b) => {
        if (a.acquired_at_utc < b.acquired_at_utc) return -1;
        if (a.acquired_at_utc > b.acquired_at_utc) return 1;
        return a.lot_id < b.lot_id ? -1 : a.lot_id > b.lot_id ? 1 : 0;
      });
      if (fifoUpdates.length > canonicalLots.length) {
        throw new Error("FIFO_ORDER_VIOLATION: more lot updates than open lots");
      }
      const seenLotIds = new Set<string>();
      let totalConsumed = 0n;
      let realizedDelta = 0n; // Gross realized FIFO spread; total_fees tracked separately and subtracted once in net P&L reporting
      for (let i = 0; i < fifoUpdates.length; i++) {
        const upd = fifoUpdates[i];
        const expectedCanonicalLot = canonicalLots[i];
        if (seenLotIds.has(upd.lot_id)) {
          throw new Error(`FIFO_DUPLICATE_LOT_ID: lot_id=${upd.lot_id}`);
        }
        seenLotIds.add(upd.lot_id);
        if (upd.lot_id !== expectedCanonicalLot.lot_id) {
          throw new Error(
            `FIFO_ORDER_VIOLATION: expected oldest lot_id=${expectedCanonicalLot.lot_id}, got=${upd.lot_id}`
          );
        }
        const lot = expectedCanonicalLot;
        const lotRemaining = parseFixed12(lot.remaining_qty);
        const expectedRemaining = parseFixed12(upd.expected_remaining_qty);
        if (lotRemaining !== expectedRemaining) {
          return { duplicate: false, conflict: true, current_revision: currentRevision };
        }
        const consumed = parseFixed12(upd.consumed_qty);
        if (consumed <= 0n || consumed > lotRemaining) {
          throw new Error(`FIFO_INVALID_CONSUMPTION: lot_id=${upd.lot_id}`);
        }
        const newRemaining = lotRemaining - consumed;
        if (i < fifoUpdates.length - 1 && newRemaining !== 0n) {
          throw new Error(
            `FIFO_ORDER_VIOLATION: lot_id=${upd.lot_id} must be fully consumed before newer lots`
          );
        }
        const unitCostFixed = parseFixed12(lot.unit_cost);
        realizedDelta += mulFixed12Round12(consumed, incPriceFixed - unitCostFixed);
        totalConsumed += consumed;
        plannedLotOps.push({ docId: lot._id, newRemaining });
      }
      if (totalConsumed !== deltaFixed) {
        throw new Error(
          `FIFO_CONSUMPTION_MISMATCH: consumed=${formatFixed12(totalConsumed)} delta_qty=${args.delta_qty}`
        );
      }
      expectedCashAfter = round4Fixed12(cashBefore + grossNotional - feeFixed);
      expectedRealizedAfter = round4Fixed12(realizedBefore + realizedDelta);
    } else {
      throw new Error(`Unsupported fill action: ${args.action}`);
    }

    if (expectedCashAfter < 0n) {
      throw new Error(`ACCOUNTING_INVARIANT_MISMATCH: negative resulting cash ${formatFixed12(expectedCashAfter)}`);
    }
    if (
      round4Fixed12(cashFixed) !== expectedCashAfter ||
      round4Fixed12(totalFeesFixed) !== expectedFeesAfter ||
      round4Fixed12(realizedFixed) !== expectedRealizedAfter
    ) {
      throw new Error(
        `ACCOUNTING_INVARIANT_MISMATCH: caller=(cash=${args.portfolio.cash},fees=${args.portfolio.total_fees},pnl=${args.portfolio.realized_pnl}) != authoritative=(cash=${formatFixed12(expectedCashAfter)},fees=${formatFixed12(expectedFeesAfter)},pnl=${formatFixed12(expectedRealizedAfter)})`
      );
    }

    // ── Phase B: Atomic writes (all Phase A checks passed) ───────────────────
    if (actionUpper === "BUY") {
      await ctx.db.insert("fifo_lots", fifoInserts[0]);
    } else {
      for (const op of plannedLotOps) {
        if (op.newRemaining === 0n) {
          await ctx.db.delete(op.docId);
        } else {
          await ctx.db.patch(op.docId, { remaining_qty: formatFixed12(op.newRemaining) });
        }
      }
    }

    const nextRevision = currentRevision + 1;
    await ctx.db.insert("processed_fills", {
      fill_uid: args.fill_uid,
      processed_at_utc: args.processed_at_utc,
    });
    await ctx.db.insert("fill_events", {
      fill_uid: args.fill_uid,
      order_id: args.order_id,
      symbol: args.symbol,
      action: args.action,
      delta_qty: args.delta_qty,
      incremental_price: args.incremental_price,
      cumulative_qty: args.cumulative_qty,
      cumulative_avg_price: args.cumulative_avg_price,
      fee: args.fee,
      processed_at_utc: args.processed_at_utc,
      account_sequence: nextRevision,
      fill_price: args.incremental_price,
      commission: args.fee,
      timestamp_utc: args.processed_at_utc,
      payload_json: args.fill_payload_json,
    });

    if (args.order_intent && existingOrderIntent) {
      await ctx.db.patch(existingOrderIntent._id, {
        broker_order_id: args.order_intent.broker_order_id,
        filled_quantity: args.order_intent.filled_quantity,
        filled_avg_price: args.order_intent.filled_avg_price,
        lifecycle_state: args.order_intent.lifecycle_state,
        payload_json: args.order_intent.payload_json,
        updated_at_utc: args.order_intent.updated_at_utc,
      });
    }

    if (ps) {
      await ctx.db.patch(ps._id, { ...args.portfolio, state_revision: nextRevision });
    } else {
      await ctx.db.insert("portfolio_state", {
        account_key: "primary",
        ...args.portfolio,
        state_revision: nextRevision,
      });
    }
    return {
      duplicate: false,
      conflict: false,
      state_revision: nextRevision,
      account_sequence: nextRevision,
    };
  },
});

export const queryFillsPage = internalQuery({
  args: {
    cursor: v.optional(v.union(v.string(), v.null())),
    limit: v.number(),
  },
  handler: async (ctx, args) => {
    const safeLimit = Math.min(Math.max(1, args.limit), 200);
    const page = await ctx.db
      .query("fill_events")
      .order("asc")
      .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    return {
      items: page.page,
      continue_cursor: page.continueCursor,
      is_done: page.isDone,
    };
  },
});

export const queryOrdersPage = internalQuery({
  args: {
    cursor: v.optional(v.union(v.string(), v.null())),
    limit: v.number(),
  },
  handler: async (ctx, args) => {
    const safeLimit = Math.min(Math.max(1, args.limit), 200);
    const page = await ctx.db
      .query("order_intents")
      .order("asc")
      .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    return {
      items: page.page,
      continue_cursor: page.continueCursor,
      is_done: page.isDone,
    };
  },
});

export const queryLotsPage = internalQuery({
  args: {
    cursor: v.optional(v.union(v.string(), v.null())),
    limit: v.number(),
  },
  handler: async (ctx, args) => {
    const safeLimit = Math.min(Math.max(1, args.limit), 200);
    const page = await ctx.db
      .query("fifo_lots")
      .order("asc")
      .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    return {
      items: page.page,
      continue_cursor: page.continueCursor,
      is_done: page.isDone,
    };
  },
});

export const queryProcessedFillsPage = internalQuery({
  args: {
    cursor: v.optional(v.union(v.string(), v.null())),
    limit: v.number(),
  },
  handler: async (ctx, args) => {
    const safeLimit = Math.min(Math.max(1, args.limit), 200);
    const page = await ctx.db
      .query("processed_fills")
      .order("asc")
      .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    return {
      items: page.page,
      continue_cursor: page.continueCursor,
      is_done: page.isDone,
    };
  },
});

export const queryIdempotencyPage = internalQuery({
  args: {
    cursor: v.optional(v.union(v.string(), v.null())),
    limit: v.number(),
  },
  handler: async (ctx, args) => {
    const safeLimit = Math.min(Math.max(1, args.limit), 200);
    const page = await ctx.db
      .query("idempotency_keys")
      .order("asc")
      .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    return {
      items: page.page,
      continue_cursor: page.continueCursor,
      is_done: page.isDone,
    };
  },
});

export const getAccountRevision = internalQuery({
  args: {},
  handler: async (ctx) => {
    const ps = await ctx.db
      .query("portfolio_state")
      .withIndex("by_account_key", (q: any) => q.eq("account_key", "primary"))
      .first();
    return {
      state_revision: ps?.state_revision ?? 0,
      recovery_state: ps?.recovery_state ?? null,
      last_verified_revision: ps?.last_verified_revision ?? null,
      last_verified_at_utc: ps?.last_verified_at_utc ?? null,
      recovery_blocked_reason: ps?.recovery_blocked_reason ?? null,
    };
  },
});

export const setRecoveryState = internalMutation({
  args: {
    recovery_state: v.string(),
    recovery_started_at_utc: v.optional(v.string()),
    last_verified_revision: v.optional(v.number()),
    last_verified_at_utc: v.optional(v.string()),
    recovery_blocked_reason: v.optional(v.string()),
    updated_at_utc: v.string(),
  },
  handler: async (ctx, args) => {
    const ps = await ctx.db
      .query("portfolio_state")
      .withIndex("by_account_key", (q: any) => q.eq("account_key", "primary"))
      .first();
    if (ps) {
      await ctx.db.patch(ps._id, {
        recovery_state: args.recovery_state,
        recovery_started_at_utc: args.recovery_started_at_utc ?? ps.recovery_started_at_utc,
        last_verified_revision: args.last_verified_revision ?? ps.last_verified_revision,
        last_verified_at_utc: args.last_verified_at_utc ?? ps.last_verified_at_utc,
        recovery_blocked_reason: args.recovery_blocked_reason,
        updated_at_utc: args.updated_at_utc,
      });
    } else {
      await ctx.db.insert("portfolio_state", {
        account_key: "primary",
        initial_cash: "0",
        cash: "0",
        start_of_day_equity: "0",
        peak_equity: "0",
        realized_pnl: "0",
        total_fees: "0",
        state_revision: 0,
        recovery_state: args.recovery_state,
        recovery_started_at_utc: args.recovery_started_at_utc,
        last_verified_revision: args.last_verified_revision,
        last_verified_at_utc: args.last_verified_at_utc,
        recovery_blocked_reason: args.recovery_blocked_reason,
        updated_at_utc: args.updated_at_utc,
      });
    }
    return { ok: true };
  },
});

export const getPortfolioSnapshot = internalQuery({
  args: {},
  handler: async (ctx) => {
    const portfolio = await ctx.db
      .query("portfolio_state")
      .withIndex("by_account_key", (q: any) => q.eq("account_key", "primary"))
      .first();
    return { portfolio };
  },
});

const TRUSTED_MARK_FEEDS_CONVEX = new Set([
  "iex",
  "sip",
  "alpaca_iex",
  "alpaca_sip",
  "finnhub",
  "finnhub_last_only",
]);
const TRUSTED_MARK_ADAPTERS_CONVEX = new Set([
  "alpaca_market_data",
  "finnhub_quote_api",
]);

function validateMarkSource(m: { symbol: string; feed: string; source_adapter: string }): void {
  const feed = (m.feed ?? "").trim().toLowerCase();
  if (!feed || !TRUSTED_MARK_FEEDS_CONVEX.has(feed)) {
    throw new Error(`UNTRUSTED_MARK_FEED: symbol=${m.symbol} feed=${m.feed}`);
  }
  const adapter = (m.source_adapter ?? "").trim().toLowerCase();
  if (!adapter || !TRUSTED_MARK_ADAPTERS_CONVEX.has(adapter)) {
    throw new Error(`UNTRUSTED_MARK_SOURCE_ADAPTER: symbol=${m.symbol} source_adapter=${m.source_adapter}`);
  }
}

export const updatePeakEquityFromMarkToMarket = internalMutation({
  args: {
    marks: v.array(
      v.object({
        symbol: v.string(),
        price: v.string(),
        quoted_at_utc: v.string(),
        feed: v.string(),
        source_adapter: v.string(),
      })
    ),
    evaluated_at_utc: v.string(),
    max_mark_age_seconds: v.optional(v.number()),
  },
  handler: async (ctx, args) => {
    const evalMs = Date.parse(args.evaluated_at_utc);
    if (!Number.isFinite(evalMs)) {
      throw new Error(`INVALID_MARK_TIMESTAMP: evaluated_at_utc=${args.evaluated_at_utc}`);
    }
    const requestedAge = args.max_mark_age_seconds ?? 300;
    if (!Number.isFinite(requestedAge) || requestedAge <= 0 || requestedAge > 300) {
      throw new Error(`INVALID_MAX_MARK_AGE_SECONDS: ${requestedAge} (must be in (0, 300])`);
    }
    const maxAgeMs = requestedAge * 1000;

    const ps = await ctx.db
      .query("portfolio_state")
      .withIndex("by_account_key", (q: any) => q.eq("account_key", "primary"))
      .first();
    if (!ps) {
      throw new Error("PORTFOLIO_STATE_MISSING_FOR_MTM");
    }

    const markMap = new Map<string, bigint>();
    for (const m of args.marks) {
      const sym = m.symbol.trim().toUpperCase();
      if (!sym) {
        throw new Error("INVALID_MARK_SYMBOL");
      }
      if (markMap.has(sym)) {
        throw new Error(`DUPLICATE_MARK_SYMBOL: ${sym}`);
      }
      validateMarkSource({ symbol: sym, feed: m.feed, source_adapter: m.source_adapter });
      const quotedMs = Date.parse(m.quoted_at_utc);
      if (!Number.isFinite(quotedMs) || evalMs - quotedMs > maxAgeMs || quotedMs - evalMs > 5_000) {
        throw new Error(`STALE_OR_FUTURE_MARK: symbol=${sym} quoted_at_utc=${m.quoted_at_utc}`);
      }
      const pxFixed = parseFixed12(m.price);
      if (pxFixed <= 0n) {
        throw new Error(`INVALID_MARK_PRICE: symbol=${sym} price=${m.price}`);
      }
      markMap.set(sym, pxFixed);
    }

    const qtyBySymbol = new Map<string, bigint>();
    let lotCursor: string | null = null;
    while (true) {
      const lotPage: any = await ctx.db
        .query("fifo_lots")
        .order("asc")
        .paginate({ numItems: 200, cursor: lotCursor });
      for (const lot of lotPage.page) {
        const rem = parseFixed12(lot.remaining_qty);
        if (rem > 0n) {
          const sym = String(lot.symbol).toUpperCase();
          qtyBySymbol.set(sym, (qtyBySymbol.get(sym) ?? 0n) + rem);
        }
      }
      if (lotPage.isDone) break;
      lotCursor = lotPage.continueCursor;
    }

    let posValue = 0n;
    for (const [sym, qty] of qtyBySymbol.entries()) {
      const px = markMap.get(sym);
      if (px === undefined) {
        throw new Error(`MISSING_FRESH_MARK: symbol=${sym}`);
      }
      posValue += mulFixed12Round12(qty, px);
    }

    const cashFixed = parseFixed12(ps.cash);
    const derivedEquity = round4Fixed12(cashFixed + posValue);
    const oldPeak = parseFixed12(ps.peak_equity);
    const newPeak = derivedEquity > oldPeak ? derivedEquity : oldPeak;
    const nextRev = (ps.state_revision ?? 0) + 1;

    await ctx.db.patch(ps._id, {
      peak_equity: formatFixed12(newPeak),
      updated_at_utc: args.evaluated_at_utc,
      state_revision: nextRev,
    });
    return {
      ok: true,
      derived_equity: formatFixed12(derivedEquity),
      old_peak_equity: formatFixed12(oldPeak),
      peak_equity: formatFixed12(newPeak),
      state_revision: nextRev,
    };
  },
});

export const recordBrokerOrphanReconciliation = internalMutation({
  args: {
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
  },
  handler: async (ctx, args) => {
    const ALLOWED_ZERO_FILL_TERMINAL = new Set(["CANCELED", "CANCELLED", "EXPIRED", "REJECTED"]);
    const statusUpper = args.broker_status.trim().toUpperCase();
    const sideUpper = args.side.trim().toUpperCase();
    if (sideUpper !== "BUY" && sideUpper !== "SELL") {
      throw new Error(`INVALID_ORPHAN_SIDE: ${args.side}`);
    }
    if (!args.symbol.trim() || !args.account_id.trim() || !args.operator.trim()) {
      throw new Error("INVALID_ORPHAN_REQUIRED_FIELDS");
    }
    if (!Number.isFinite(Date.parse(args.reconciled_at_utc))) {
      throw new Error(`INVALID_ORPHAN_TIMESTAMP: ${args.reconciled_at_utc}`);
    }
    const reqQtyFixed = parseFixed12(args.requested_qty);
    const filledQtyFixed = parseFixed12(args.filled_qty);
    if (reqQtyFixed <= 0n || filledQtyFixed < 0n || filledQtyFixed > reqQtyFixed) {
      throw new Error("INVALID_ORPHAN_QUANTITIES");
    }
    if (args.filled_avg_price !== undefined) {
      const avgFixed = parseFixed12(args.filled_avg_price);
      if (avgFixed <= 0n) {
        throw new Error("INVALID_ORPHAN_FILL_PRICE");
      }
    }
    if (args.resolution_status === "TERMINAL_ZERO_FILL_RESOLVED") {
      if (!ALLOWED_ZERO_FILL_TERMINAL.has(statusUpper) || filledQtyFixed !== 0n || args.filled_avg_price !== undefined) {
        throw new Error(
          `INVALID_ORPHAN_RESOLUTION_STATE: TERMINAL_ZERO_FILL_RESOLVED requires terminal zero-fill status, got status=${args.broker_status} filled_qty=${args.filled_qty}`
        );
      }
    }

    const existing = await ctx.db
      .query("broker_orphan_reconciliations")
      .withIndex("by_reconciliation_id", (q) => q.eq("reconciliation_id", args.reconciliation_id))
      .first();
    if (existing) {
      const same =
        existing.broker_order_id === args.broker_order_id &&
        (existing.client_order_id ?? undefined) === (args.client_order_id ?? undefined) &&
        existing.symbol === args.symbol &&
        existing.side === args.side &&
        existing.requested_qty === args.requested_qty &&
        existing.filled_qty === args.filled_qty &&
        (existing.filled_avg_price ?? undefined) === (args.filled_avg_price ?? undefined) &&
        existing.broker_status === args.broker_status &&
        existing.account_id === args.account_id &&
        existing.source_response_hash === args.source_response_hash &&
        existing.resolution_status === args.resolution_status &&
        existing.operator === args.operator;
      if (!same) {
        throw new Error(`ORPHAN_RECONCILIATION_ID_CONFLICT: ${args.reconciliation_id}`);
      }
      return {
        ok: true,
        idempotent_retry: true,
        reconciliation_id: args.reconciliation_id,
        reconciled_at_utc: existing.reconciled_at_utc,
      };
    }
    await ctx.db.insert("broker_orphan_reconciliations", args);
    const revRow = await ctx.db
      .query("orphan_reconciliation_state")
      .withIndex("by_state_key", (q) => q.eq("state_key", "primary"))
      .first();
    const nextOrphanRev = (revRow?.revision ?? 0) + 1;
    if (revRow) {
      await ctx.db.patch(revRow._id, { revision: nextOrphanRev, updated_at_utc: args.reconciled_at_utc });
    } else {
      await ctx.db.insert("orphan_reconciliation_state", {
        state_key: "primary",
        revision: nextOrphanRev,
        updated_at_utc: args.reconciled_at_utc,
      });
    }
    return {
      ok: true,
      idempotent_retry: false,
      reconciliation_id: args.reconciliation_id,
      reconciled_at_utc: args.reconciled_at_utc,
      orphan_revision: nextOrphanRev,
    };
  },
});

export const getOrphanReconciliationRevision = internalQuery({
  args: {},
  handler: async (ctx) => {
    const revRow = await ctx.db
      .query("orphan_reconciliation_state")
      .withIndex("by_state_key", (q) => q.eq("state_key", "primary"))
      .first();
    return {
      revision: revRow?.revision ?? 0,
      updated_at_utc: revRow?.updated_at_utc ?? null,
    };
  },
});

export const listBrokerOrphanReconciliations = internalQuery({
  args: { broker_order_id: v.optional(v.string()) },
  handler: async (ctx, args) => {
    if (args.broker_order_id) {
      return await ctx.db
        .query("broker_orphan_reconciliations")
        .withIndex("by_broker_order_id", (q) => q.eq("broker_order_id", args.broker_order_id!))
        .take(50);
    }
    return await ctx.db.query("broker_orphan_reconciliations").order("desc").take(100);
  },
});

export const listBrokerOrphanReconciliationsPage = internalQuery({
  args: {
    cursor: v.optional(v.union(v.string(), v.null())),
    num_items: v.optional(v.number()),
    broker_order_id: v.optional(v.string()),
  },
  handler: async (ctx, args) => {
    const requested = args.num_items ?? 100;
    const numItems = Math.max(1, Math.min(200, Math.trunc(requested)));
    const q = args.broker_order_id
      ? ctx.db
          .query("broker_orphan_reconciliations")
          .withIndex("by_broker_order_id", (qb) => qb.eq("broker_order_id", args.broker_order_id!))
          .order("asc")
      : ctx.db.query("broker_orphan_reconciliations").order("asc");
    const page = await q.paginate({ numItems, cursor: args.cursor ?? null });
    return {
      items: page.page,
      is_done: page.isDone,
      continue_cursor: page.isDone ? null : page.continueCursor,
    };
  },
});

function isValidIsoCalendarDate(dateStr: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(dateStr)) return false;
  const [y, m, d] = dateStr.split("-").map(Number);
  if (m < 1 || m > 12 || d < 1 || d > 31) return false;
  const dt = new Date(Date.UTC(y, m - 1, d));
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d;
}

function parseHhMmMinutes(tStr: string | undefined): number | null {
  if (typeof tStr !== "string" || !/^\d{2}:\d{2}$/.test(tStr)) return null;
  const [hh, mm] = tStr.split(":").map(Number);
  if (hh < 0 || hh > 23 || mm < 0 || mm > 59) return null;
  return hh * 60 + mm;
}

export const syncTradingCalendarSessions = internalMutation({
  args: {
    sessions: v.array(
      v.object({
        date_et: v.string(),
        is_open: v.boolean(),
        open_et: v.optional(v.string()),
        close_et: v.optional(v.string()),
        source: v.string(),
        verified_at_utc: v.string(),
      })
    ),
  },
  handler: async (ctx, args) => {
    const allowedSources = new Set(["alpaca_v2_calendar"]);
    let upserted = 0;
    for (const s of args.sessions) {
      if (!isValidIsoCalendarDate(s.date_et)) {
        throw new Error(`INVALID_CALENDAR_DATE_ET: ${s.date_et}`);
      }
      if (!allowedSources.has(s.source)) {
        throw new Error(`UNTRUSTED_CALENDAR_SOURCE: ${s.source}`);
      }
      if (s.is_open) {
        const openMin = parseHhMmMinutes(s.open_et);
        const closeMin = parseHhMmMinutes(s.close_et);
        if (openMin === null || closeMin === null || openMin >= closeMin) {
          throw new Error(`INVALID_CALENDAR_SESSION_TIMES: date=${s.date_et} open=${s.open_et} close=${s.close_et}`);
        }
      } else if (s.open_et !== undefined || s.close_et !== undefined) {
        throw new Error(`CONTRADICTORY_CLOSED_SESSION_TIMES: date=${s.date_et}`);
      }
      const vMs = Date.parse(s.verified_at_utc);
      if (!Number.isFinite(vMs)) {
        throw new Error(`INVALID_CALENDAR_VERIFIED_AT: ${s.verified_at_utc}`);
      }
      const existing = await ctx.db
        .query("trading_calendar_sessions")
        .withIndex("by_date_et", (q) => q.eq("date_et", s.date_et))
        .first();
      const doc = {
        date_et: s.date_et,
        is_open: s.is_open,
        open_et: s.open_et,
        close_et: s.close_et,
        source: s.source,
        verified_at_utc: s.verified_at_utc,
      };
      if (existing) {
        await ctx.db.patch(existing._id, doc);
      } else {
        await ctx.db.insert("trading_calendar_sessions", doc);
      }
      upserted += 1;
    }
    return { ok: true, upserted };
  },
});

function getNewYorkDateAndMinutes(utcMs: number): { dateEt: string; weekday: string; minutesEt: number } {
  const d = new Date(utcMs);
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    weekday: "short",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).formatToParts(d);
  const byType: Record<string, string> = {};
  for (const p of parts) byType[p.type] = p.value;
  const hour = Number(byType.hour === "24" ? "0" : byType.hour);
  const minute = Number(byType.minute);
  return {
    dateEt: `${byType.year}-${byType.month}-${byType.day}`,
    weekday: byType.weekday,
    minutesEt: hour * 60 + minute,
  };
}

export async function executeResetDailyEquityBaseline(
  ctx: any,
  args: {
    marks: Array<{ symbol: string; price: string; quoted_at_utc: string; feed: string; source_adapter: string }>;
    max_mark_age_seconds?: number;
    operator: string;
  },
  resetMs: number
) {
    const resetUtc = new Date(resetMs).toISOString();
    const { dateEt, weekday, minutesEt } = getNewYorkDateAndMinutes(resetMs);
    if (weekday === "Sat" || weekday === "Sun") {
      throw new Error(`DAILY_RESET_NON_TRADING_DAY: ${dateEt} (${weekday})`);
    }
    const calSession = await ctx.db
      .query("trading_calendar_sessions")
      .withIndex("by_date_et", (q: any) => q.eq("date_et", dateEt))
      .first();
    if (!calSession) {
      throw new Error(`DAILY_RESET_CALENDAR_UNAVAILABLE: missing session status for ${dateEt}`);
    }
    if (calSession.source !== "alpaca_v2_calendar") {
      throw new Error(`DAILY_RESET_CALENDAR_UNTRUSTED_SOURCE: ${calSession.source}`);
    }
    const calVerifiedMs = Date.parse(calSession.verified_at_utc ?? "");
    if (
      !Number.isFinite(calVerifiedMs) ||
      resetMs - calVerifiedMs > 300_000 ||
      calVerifiedMs - resetMs > 5_000
    ) {
      throw new Error(`DAILY_RESET_CALENDAR_STALE: ${dateEt}`);
    }
    if (calSession.is_open !== true) {
      throw new Error(`DAILY_RESET_NON_TRADING_DAY: ${dateEt} (${weekday}, source=${calSession.source})`);
    }
    const calOpenMin = parseHhMmMinutes(calSession.open_et);
    const calCloseMin = parseHhMmMinutes(calSession.close_et);
    if (calOpenMin === null || calCloseMin === null || calOpenMin >= calCloseMin) {
      throw new Error(`DAILY_RESET_CALENDAR_MALFORMED_TIMES: open=${calSession.open_et} close=${calSession.close_et}`);
    }
    // Strictly pre-open window only: 09:25:00 to 09:29:59 America/New_York (565..569 inclusive; 09:30:00 is 570 -> rejected)
    if (minutesEt < 565 || minutesEt > 569) {
      throw new Error(
        `DAILY_RESET_OUTSIDE_SESSION_WINDOW: et_minutes=${minutesEt} (allowed 565..569 for 09:25:00-09:29:59 ET)`
      );
    }

    const requestedAge = args.max_mark_age_seconds ?? 300;
    if (!Number.isFinite(requestedAge) || requestedAge <= 0 || requestedAge > 300) {
      throw new Error(`INVALID_MAX_MARK_AGE_SECONDS: ${requestedAge}`);
    }
    const maxAgeMs = requestedAge * 1000;

    const ps = await ctx.db
      .query("portfolio_state")
      .withIndex("by_account_key", (q: any) => q.eq("account_key", "primary"))
      .first();
    if (!ps) {
      throw new Error("PORTFOLIO_STATE_MISSING_FOR_DAILY_RESET");
    }
    if (ps.last_daily_reset_date_et && dateEt <= ps.last_daily_reset_date_et) {
      throw new Error(
        `DAILY_RESET_ALREADY_APPLIED_OR_BACKWARD: requested=${dateEt} last=${ps.last_daily_reset_date_et}`
      );
    }

    // Reject if any fill or order intent already exists for today's ET trading date (full pagination)
    let fillCursor: string | null = null;
    while (true) {
      const fillPage: any = await ctx.db.query("fill_events").order("asc").paginate({ numItems: 200, cursor: fillCursor });
      for (const f of fillPage.page) {
        const fTs = Date.parse(f.processed_at_utc ?? f.timestamp_utc ?? "");
        if (Number.isFinite(fTs) && getNewYorkDateAndMinutes(fTs).dateEt === dateEt) {
          throw new Error(`DAILY_RESET_REJECTED_ACTIVITY_EXISTS_TODAY: fill_uid=${f.fill_uid} date=${dateEt}`);
        }
      }
      if (fillPage.isDone) break;
      fillCursor = fillPage.continueCursor;
    }
    let ordCursor: string | null = null;
    while (true) {
      const ordPage: any = await ctx.db.query("order_intents").order("asc").paginate({ numItems: 200, cursor: ordCursor });
      for (const o of ordPage.page) {
        const oTs = Date.parse(o.created_at_utc);
        if (Number.isFinite(oTs) && getNewYorkDateAndMinutes(oTs).dateEt === dateEt) {
          throw new Error(`DAILY_RESET_REJECTED_ACTIVITY_EXISTS_TODAY: order=${o.intent_id} date=${dateEt}`);
        }
      }
      if (ordPage.isDone) break;
      ordCursor = ordPage.continueCursor;
    }

    const markMap = new Map<string, bigint>();
    for (const m of args.marks) {
      const sym = m.symbol.trim().toUpperCase();
      if (!sym) throw new Error("INVALID_MARK_SYMBOL");
      if (markMap.has(sym)) throw new Error(`DUPLICATE_MARK_SYMBOL: ${sym}`);
      validateMarkSource({ symbol: sym, feed: m.feed, source_adapter: m.source_adapter });
      const quotedMs = Date.parse(m.quoted_at_utc);
      if (!Number.isFinite(quotedMs) || resetMs - quotedMs > maxAgeMs || quotedMs - resetMs > 5_000) {
        throw new Error(`STALE_OR_FUTURE_MARK: symbol=${sym} quoted_at_utc=${m.quoted_at_utc}`);
      }
      const pxFixed = parseFixed12(m.price);
      if (pxFixed <= 0n) throw new Error(`INVALID_MARK_PRICE: symbol=${sym} price=${m.price}`);
      markMap.set(sym, pxFixed);
    }

    const qtyBySymbol = new Map<string, bigint>();
    let lotCursor: string | null = null;
    while (true) {
      const lotPage: any = await ctx.db
        .query("fifo_lots")
        .order("asc")
        .paginate({ numItems: 200, cursor: lotCursor });
      for (const lot of lotPage.page) {
        const rem = parseFixed12(lot.remaining_qty);
        if (rem > 0n) {
          const sym = String(lot.symbol).toUpperCase();
          qtyBySymbol.set(sym, (qtyBySymbol.get(sym) ?? 0n) + rem);
        }
      }
      if (lotPage.isDone) break;
      lotCursor = lotPage.continueCursor;
    }

    let posValue = 0n;
    for (const [sym, qty] of qtyBySymbol.entries()) {
      const px = markMap.get(sym);
      if (px === undefined) {
        throw new Error(`MISSING_FRESH_MARK: symbol=${sym}`);
      }
      posValue += mulFixed12Round12(qty, px);
    }

    const eqFixed = round4Fixed12(parseFixed12(ps.cash) + posValue);
    if (eqFixed <= 0n) {
      throw new Error(`INVALID_DERIVED_EQUITY_FOR_DAILY_RESET: ${formatFixed12(eqFixed)}`);
    }
    const prevPeak = parseFixed12(ps.peak_equity);
    const nextPeak = eqFixed > prevPeak ? eqFixed : prevPeak;
    const nextRev = (ps.state_revision ?? 0) + 1;
    await ctx.db.patch(ps._id, {
      start_of_day_equity: formatFixed12(eqFixed),
      peak_equity: formatFixed12(nextPeak),
      last_daily_reset_date_et: dateEt,
      updated_at_utc: resetUtc,
      state_revision: nextRev,
    });
    await ctx.db.insert("daily_reset_audit", {
      reset_id: `reset-${dateEt}-r${nextRev}`,
      trading_date_et: dateEt,
      derived_equity: formatFixed12(eqFixed),
      old_start_of_day_equity: ps.start_of_day_equity,
      new_start_of_day_equity: formatFixed12(eqFixed),
      old_peak_equity: ps.peak_equity,
      new_peak_equity: formatFixed12(nextPeak),
      state_revision: nextRev,
      operator: args.operator,
      reset_at_utc: resetUtc,
    });
    return {
      ok: true,
      trading_date_et: dateEt,
      start_of_day_equity: formatFixed12(eqFixed),
      peak_equity: formatFixed12(nextPeak),
      state_revision: nextRev,
      reset_at_utc: resetUtc,
    };
}

export const resetDailyEquityBaseline = internalMutation({
  args: {
    marks: v.array(
      v.object({
        symbol: v.string(),
        price: v.string(),
        quoted_at_utc: v.string(),
        feed: v.string(),
        source_adapter: v.string(),
      })
    ),
    max_mark_age_seconds: v.optional(v.number()),
    operator: v.string(),
  },
  handler: async (ctx, args) => {
    return await executeResetDailyEquityBaseline(ctx, args, Date.now());
  },
});

export const savePortfolioState = internalMutation({
  args: {
    initial_cash: v.string(),
    cash: v.string(),
    start_of_day_equity: v.string(),
    peak_equity: v.string(),
    realized_pnl: v.string(),
    total_fees: v.string(),
    last_reconciled_utc: v.optional(v.string()),
    updated_at_utc: v.string(),
  },
  handler: async (ctx, args) => {
    const ps = await ctx.db
      .query("portfolio_state")
      .withIndex("by_account_key", (q: any) => q.eq("account_key", "primary"))
      .first();
    if (ps) {
      const nextRev = (ps.state_revision ?? 0) + 1;
      await ctx.db.patch(ps._id, { ...args, state_revision: nextRev });
      return { ok: true, state_revision: nextRev };
    }
    await ctx.db.insert("portfolio_state", { account_key: "primary", ...args, state_revision: 1 });
    return { ok: true, state_revision: 1 };
  },
});

export const revokeSession = internalMutation({
  args: {
    jti: v.string(),
    revoked_at_epoch: v.number(),
    expires_at_epoch: v.number(),
  },
  handler: async (ctx, args) => {
    const existing = await ctx.db
      .query("session_revocations")
      .withIndex("by_jti", (q) => q.eq("jti", args.jti))
      .first();
    if (!existing) {
      await ctx.db.insert("session_revocations", args);
    }
    // Opportunistic bounded cleanup of expired revocations
    const expired = await ctx.db
      .query("session_revocations")
      .withIndex("by_expires_at", (q) => q.lt("expires_at_epoch", args.revoked_at_epoch))
      .take(25);
    for (const row of expired) {
      await ctx.db.delete(row._id);
    }
    return { ok: true };
  },
});

export const isSessionRevoked = internalQuery({
  args: { jti: v.string() },
  handler: async (ctx, args) => {
    const row = await ctx.db
      .query("session_revocations")
      .withIndex("by_jti", (q) => q.eq("jti", args.jti))
      .first();
    return { revoked: Boolean(row) };
  },
});

export const checkLoginThrottle = internalQuery({
  args: { client_key: v.string(), now_epoch: v.number() },
  handler: async (ctx, args) => {
    const row = await ctx.db
      .query("login_throttle")
      .withIndex("by_client_key", (q) => q.eq("client_key", args.client_key))
      .first();
    if (!row) {
      return { blocked: false, retry_after_seconds: 0, failed_attempts: 0 };
    }
    if (row.locked_until_epoch > args.now_epoch) {
      return {
        blocked: true,
        retry_after_seconds: Math.ceil(row.locked_until_epoch - args.now_epoch),
        failed_attempts: row.failed_attempts,
      };
    }
    return { blocked: false, retry_after_seconds: 0, failed_attempts: row.failed_attempts };
  },
});

export const recordLoginFailure = internalMutation({
  args: {
    client_key: v.string(),
    now_epoch: v.number(),
    max_attempts: v.number(),
    window_seconds: v.number(),
    cooldown_seconds: v.number(),
  },
  handler: async (ctx, args) => {
    const row = await ctx.db
      .query("login_throttle")
      .withIndex("by_client_key", (q) => q.eq("client_key", args.client_key))
      .first();
    if (!row || args.now_epoch - row.first_failed_epoch > args.window_seconds) {
      const doc = {
        client_key: args.client_key,
        failed_attempts: 1,
        first_failed_epoch: args.now_epoch,
        locked_until_epoch: 0,
        updated_at_epoch: args.now_epoch,
      };
      if (row) {
        await ctx.db.patch(row._id, doc);
      } else {
        await ctx.db.insert("login_throttle", doc);
      }
      return { blocked: false, failed_attempts: 1, retry_after_seconds: 0 };
    }
    const nextAttempts = row.failed_attempts + 1;
    const lockedUntil = nextAttempts >= args.max_attempts ? args.now_epoch + args.cooldown_seconds : 0;
    await ctx.db.patch(row._id, {
      failed_attempts: nextAttempts,
      locked_until_epoch: lockedUntil,
      updated_at_epoch: args.now_epoch,
    });
    return {
      blocked: lockedUntil > args.now_epoch,
      failed_attempts: nextAttempts,
      retry_after_seconds: lockedUntil > args.now_epoch ? args.cooldown_seconds : 0,
    };
  },
});

export const resetLoginThrottle = internalMutation({
  args: { client_key: v.string() },
  handler: async (ctx, args) => {
    const row = await ctx.db
      .query("login_throttle")
      .withIndex("by_client_key", (q) => q.eq("client_key", args.client_key))
      .first();
    if (row) {
      await ctx.db.delete(row._id);
    }
    return { ok: true };
  },
});

export const getAutonomousMonitorState = internalQuery({
  args: {},
  handler: async (ctx) => {
    return await ctx.db
      .query("autonomous_monitor_state")
      .withIndex("by_monitor_key", (q) => q.eq("monitor_key", "primary"))
      .first();
  },
});

export const setAutonomousMonitorState = internalMutation({
  args: {
    target_state: v.string(),
    operator: v.string(),
    reason: v.string(),
    updated_at_utc: v.string(),
    expected_revision: v.optional(v.number()),
  },
  handler: async (ctx, args) => {
    const target = args.target_state.trim().toUpperCase();
    if (target !== "PAUSED" && target !== "RUNNING") {
      throw new Error(`INVALID_MONITOR_STATE: ${args.target_state}`);
    }
    if (!args.operator.trim() || !args.reason.trim()) {
      throw new Error("INVALID_MONITOR_AUDIT_METADATA");
    }
    if (!Number.isFinite(Date.parse(args.updated_at_utc))) {
      throw new Error(`INVALID_MONITOR_TIMESTAMP: ${args.updated_at_utc}`);
    }
    const existing = await ctx.db
      .query("autonomous_monitor_state")
      .withIndex("by_monitor_key", (q) => q.eq("monitor_key", "primary"))
      .first();
    const fromState = existing?.state ?? "PAUSED";
    const curRev = existing?.revision ?? 0;
    if (args.expected_revision !== undefined && args.expected_revision !== curRev) {
      throw new Error(`MONITOR_REVISION_CONFLICT: expected=${args.expected_revision} actual=${curRev}`);
    }
    if (existing && existing.state === target) {
      return { ok: true, idempotent: true, ...existing };
    }
    const nextRev = curRev + 1;
    const doc = {
      monitor_key: "primary",
      state: target,
      revision: nextRev,
      updated_at_utc: args.updated_at_utc,
      operator: args.operator.trim(),
      reason: args.reason.trim(),
    };
    if (existing) {
      await ctx.db.patch(existing._id, doc);
    } else {
      await ctx.db.insert("autonomous_monitor_state", doc);
    }
    await ctx.db.insert("autonomous_monitor_events", {
      event_id: `mon-${nextRev}-${args.updated_at_utc}`,
      from_state: fromState,
      to_state: target,
      revision: nextRev,
      operator: args.operator.trim(),
      reason: args.reason.trim(),
      occurred_at_utc: args.updated_at_utc,
    });
    return { ok: true, ...doc };
  },
});

export const listAutonomousMonitorEvents = internalQuery({
  args: { limit: v.optional(v.number()) },
  handler: async (ctx, args) => {
    const cap = Math.max(1, Math.min(100, Math.trunc(args.limit ?? 50)));
    return await ctx.db.query("autonomous_monitor_events").order("desc").take(cap);
  },
});

export const recordScanCycleDiagnostic = internalMutation({
  args: {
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
    keep_recent: v.optional(v.number()),
  },
  handler: async (ctx, args) => {
    if (!args.cycle_id.trim()) {
      throw new Error("INVALID_SCAN_CYCLE_ID");
    }
    if (!Number.isFinite(Date.parse(args.started_at_utc)) || !Number.isFinite(Date.parse(args.ended_at_utc))) {
      throw new Error("INVALID_SCAN_DIAGNOSTIC_TIMESTAMP");
    }
    if (args.outcomes_json.length > 65536 || args.outcome_counts_json.length > 8192) {
      throw new Error("SCAN_DIAGNOSTIC_PAYLOAD_TOO_LARGE");
    }
    try {
      const parsedCounts = JSON.parse(args.outcome_counts_json);
      const parsedOutcomes = JSON.parse(args.outcomes_json);
      if (!parsedCounts || typeof parsedCounts !== "object" || Array.isArray(parsedCounts) || !Array.isArray(parsedOutcomes)) {
        throw new Error("bad_shape");
      }
    } catch {
      throw new Error("INVALID_SCAN_DIAGNOSTIC_JSON");
    }
    const existing = await ctx.db
      .query("scan_cycle_diagnostics")
      .withIndex("by_cycle_id", (q) => q.eq("cycle_id", args.cycle_id))
      .first();
    if (existing) {
      return { ok: true, duplicate: true, cycle_id: args.cycle_id };
    }
    await ctx.db.insert("scan_cycle_diagnostics", {
      cycle_id: args.cycle_id,
      build_sha: args.build_sha,
      started_at_utc: args.started_at_utc,
      ended_at_utc: args.ended_at_utc,
      monitor_state: args.monitor_state,
      market_phase: args.market_phase,
      execution_ready: args.execution_ready,
      verified_paper_deployments_count: args.verified_paper_deployments_count,
      symbols_considered: args.symbols_considered,
      outcome_counts_json: args.outcome_counts_json,
      outcomes_json: args.outcomes_json,
    });
    // Bounded retention cleanup: retain newest keep_recent (default 200), prune up to 20 oldest beyond that
    const keepRecent = Math.max(1, Math.min(500, Math.trunc(args.keep_recent ?? 200)));
    const oldestBatch = await ctx.db
      .query("scan_cycle_diagnostics")
      .withIndex("by_ended_at_utc")
      .order("desc")
      .take(keepRecent + 21);
    let pruned = 0;
    if (oldestBatch.length > keepRecent) {
      for (const oldDoc of oldestBatch.slice(keepRecent)) {
        await ctx.db.delete(oldDoc._id);
        pruned += 1;
      }
    }
    return { ok: true, duplicate: false, cycle_id: args.cycle_id, pruned };
  },
});

export const listScanCycleDiagnostics = internalQuery({
  args: { limit: v.optional(v.number()) },
  handler: async (ctx, args) => {
    const cap = Math.max(1, Math.min(50, Math.trunc(args.limit ?? 20)));
    return await ctx.db.query("scan_cycle_diagnostics").order("desc").take(cap);
  },
});
