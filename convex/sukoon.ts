import { internalMutation, internalQuery } from "./_generated/server";
import { v } from "convex/values";

const FIXED_SCALE = 1_000_000_000_000n; // 1e12 fixed-point precision for exact FIFO arithmetic
const MAX_FIFO_UPDATES_PER_FILL = 50;

function parseFixed12(raw: string): bigint {
  const s = raw.trim();
  if (!/^-?\d+(\.\d+)?$/.test(s)) {
    throw new Error(`Invalid decimal string: ${raw}`);
  }
  const neg = s.startsWith("-");
  const unsigned = neg ? s.slice(1) : s;
  const [intPart, fracPart = ""] = unsigned.split(".");
  if (fracPart.length > 12) {
    const extra = fracPart.slice(12);
    if (!/^0*$/.test(extra)) {
      throw new Error(`Decimal precision exceeds 12 places: ${raw}`);
    }
  }
  const paddedFrac = fracPart.slice(0, 12).padEnd(12, "0");
  const val = BigInt(intPart) * FIXED_SCALE + BigInt(paddedFrac);
  return neg ? -val : val;
}

function formatFixed12(val: bigint): string {
  const neg = val < 0n;
  const abs = neg ? -val : val;
  const intPart = abs / FIXED_SCALE;
  const fracPart = (abs % FIXED_SCALE).toString().padStart(12, "0").replace(/0+$/, "");
  const body = fracPart.length > 0 ? `${intPart}.${fracPart}` : `${intPart}`;
  return neg && abs !== 0n ? `-${body}` : body;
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
      await ctx.db.patch(existing._id, {
        broker_order_id: args.broker_order_id,
        filled_quantity: args.filled_quantity,
        filled_avg_price: args.filled_avg_price,
        lifecycle_state: args.lifecycle_state,
        payload_json: args.payload_json,
        updated_at_utc: args.updated_at_utc,
      });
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
      .withIndex("by_account_key", (q) => q.eq("account_key", "primary"))
      .first();
    const currentRevision = ps?.state_revision ?? 0;

    const already = await ctx.db
      .query("processed_fills")
      .withIndex("by_fill_uid", (q) => q.eq("fill_uid", args.fill_uid))
      .first();
    if (already) {
      const existingFill = await ctx.db
        .query("fill_events")
        .withIndex("by_fill_uid", (q) => q.eq("fill_uid", args.fill_uid))
        .first();
      if (
        existingFill &&
        (existingFill.order_id !== args.order_id ||
          existingFill.symbol !== args.symbol ||
          existingFill.action !== args.action ||
          existingFill.delta_qty !== args.delta_qty ||
          existingFill.incremental_price !== args.incremental_price)
      ) {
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
    if (deltaFixed <= 0n) {
      throw new Error(`Invalid delta_qty: ${args.delta_qty}`);
    }

    if (actionUpper === "BUY") {
      if (fifoUpdates.length !== 0 || fifoInserts.length !== 1) {
        throw new Error("BUY fill must provide exactly 1 fifo_insert and 0 fifo_updates");
      }
      const ins = fifoInserts[0];
      if (ins.symbol !== args.symbol || parseFixed12(ins.remaining_qty) !== deltaFixed) {
        throw new Error("BUY fifo_insert symbol or remaining_qty mismatch");
      }
      await ctx.db.insert("fifo_lots", ins);
    } else if (actionUpper === "SELL") {
      if (fifoInserts.length !== 0) {
        throw new Error("SELL fill cannot include fifo_inserts");
      }
      let totalConsumed = 0n;
      for (const upd of fifoUpdates) {
        const lot = await ctx.db
          .query("fifo_lots")
          .withIndex("by_lot_id", (q) => q.eq("lot_id", upd.lot_id))
          .first();
        if (!lot) {
          throw new Error(`FIFO_LOT_MISSING: lot_id=${upd.lot_id}`);
        }
        if (lot.symbol !== args.symbol) {
          throw new Error(`FIFO_SYMBOL_MISMATCH: lot_id=${upd.lot_id} symbol=${lot.symbol}`);
        }
        const lotRemaining = parseFixed12(lot.remaining_qty);
        const expectedRemaining = parseFixed12(upd.expected_remaining_qty);
        if (lotRemaining !== expectedRemaining) {
          return { duplicate: false, conflict: true, current_revision: currentRevision };
        }
        const consumed = parseFixed12(upd.consumed_qty);
        if (consumed <= 0n || consumed > lotRemaining) {
          throw new Error(`FIFO_INVALID_CONSUMPTION: lot_id=${upd.lot_id}`);
        }
        totalConsumed += consumed;
        const newRemaining = lotRemaining - consumed;
        if (newRemaining === 0n) {
          await ctx.db.delete(lot._id);
        } else {
          await ctx.db.patch(lot._id, { remaining_qty: formatFixed12(newRemaining) });
        }
      }
      if (totalConsumed !== deltaFixed) {
        throw new Error(
          `FIFO_CONSUMPTION_MISMATCH: consumed=${formatFixed12(totalConsumed)} delta_qty=${args.delta_qty}`
        );
      }
    } else {
      throw new Error(`Unsupported fill action: ${args.action}`);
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

    if (args.order_intent) {
      const oi = await ctx.db
        .query("order_intents")
        .withIndex("by_client_order_id", (q) => q.eq("client_order_id", args.order_intent!.client_order_id))
        .first();
      if (oi) {
        await ctx.db.patch(oi._id, {
          broker_order_id: args.order_intent.broker_order_id,
          filled_quantity: args.order_intent.filled_quantity,
          filled_avg_price: args.order_intent.filled_avg_price,
          lifecycle_state: args.order_intent.lifecycle_state,
          payload_json: args.order_intent.payload_json,
          updated_at_utc: args.order_intent.updated_at_utc,
        });
      }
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
      .withIndex("by_account_key", (q) => q.eq("account_key", "primary"))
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
      .withIndex("by_account_key", (q) => q.eq("account_key", "primary"))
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
      .withIndex("by_account_key", (q) => q.eq("account_key", "primary"))
      .first();
    const lots = await ctx.db.query("fifo_lots").take(1000);
    const orders = await ctx.db.query("order_intents").take(1000);
    const fills = await ctx.db.query("fill_events").order("asc").take(1000);
    const processed = await ctx.db.query("processed_fills").take(1000);
    const idempotency = await ctx.db.query("idempotency_keys").take(1000);
    return { portfolio, lots, orders, fills, processed, idempotency };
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
      .withIndex("by_account_key", (q) => q.eq("account_key", "primary"))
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
