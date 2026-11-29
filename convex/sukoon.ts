import { mutation, query } from "./_generated/server";
import { v } from "convex/values";

export const ping = query({
  args: {},
  handler: async (ctx) => {
    const migrations = await ctx.db.query("schema_migrations").collect();
    const maxVersion = migrations.reduce((acc, m) => Math.max(acc, m.version), 0);
    return { ok: true, schema_version: maxVersion, migration_count: migrations.length };
  },
});

export const ensureSchemaVersion = mutation({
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

export const appendEvent = mutation({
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
    const latest = await ctx.db
      .query("event_ledger")
      .withIndex("by_sequence_id")
      .order("desc")
      .first();
    const nextSeq = latest ? latest.sequence_id + 1 : 1;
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
    return { duplicate: false, sequence_id: nextSeq };
  },
});

export const queryEvents = query({
  args: {
    event_type: v.optional(v.string()),
    environment: v.optional(v.string()),
    limit: v.number(),
    offset: v.number(),
  },
  handler: async (ctx, args) => {
    let rows = await ctx.db
      .query("event_ledger")
      .withIndex("by_sequence_id")
      .order("asc")
      .collect();
    if (args.event_type) {
      rows = rows.filter((r) => r.event_type === args.event_type);
    }
    if (args.environment) {
      const envU = args.environment.toUpperCase();
      rows = rows.filter((r) => r.environment === envU);
    }
    return rows.slice(args.offset, args.offset + args.limit);
  },
});

export const getSystemControlState = query({
  args: {},
  handler: async (ctx) => {
    return await ctx.db
      .query("system_control_state")
      .withIndex("by_control_key", (q) => q.eq("control_key", "primary"))
      .first();
  },
});

export const saveSystemControlState = mutation({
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

export const recordKillSwitchIncident = mutation({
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

export const listKillSwitchIncidents = query({
  args: { limit: v.number() },
  handler: async (ctx, args) => {
    const rows = await ctx.db.query("kill_switch_incidents").order("desc").take(args.limit);
    return rows;
  },
});

export const upsertOrderIntent = mutation({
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
    return { ok: true };
  },
});

export const applyFillTransactionally = mutation({
  args: {
    fill_uid: v.string(),
    order_id: v.string(),
    symbol: v.string(),
    action: v.string(),
    delta_qty: v.string(),
    fill_price: v.string(),
    commission: v.string(),
    timestamp_utc: v.string(),
    fill_payload_json: v.string(),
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
    lots_for_symbol: v.array(
      v.object({
        lot_id: v.string(),
        symbol: v.string(),
        remaining_qty: v.string(),
        unit_cost: v.string(),
        acquired_at_utc: v.string(),
        order_id: v.string(),
      })
    ),
  },
  handler: async (ctx, args) => {
    const already = await ctx.db
      .query("processed_fills")
      .withIndex("by_fill_uid", (q) => q.eq("fill_uid", args.fill_uid))
      .first();
    if (already) {
      return { duplicate: true };
    }
    await ctx.db.insert("processed_fills", {
      fill_uid: args.fill_uid,
      processed_at_utc: args.timestamp_utc,
    });
    await ctx.db.insert("fill_events", {
      fill_uid: args.fill_uid,
      order_id: args.order_id,
      symbol: args.symbol,
      action: args.action,
      delta_qty: args.delta_qty,
      fill_price: args.fill_price,
      commission: args.commission,
      timestamp_utc: args.timestamp_utc,
      payload_json: args.fill_payload_json,
    });
    const existingLots = await ctx.db
      .query("fifo_lots")
      .withIndex("by_symbol", (q) => q.eq("symbol", args.symbol))
      .collect();
    for (const l of existingLots) {
      await ctx.db.delete(l._id);
    }
    for (const l of args.lots_for_symbol) {
      await ctx.db.insert("fifo_lots", l);
    }
    const ps = await ctx.db
      .query("portfolio_state")
      .withIndex("by_account_key", (q) => q.eq("account_key", "primary"))
      .first();
    if (ps) {
      await ctx.db.patch(ps._id, args.portfolio);
    } else {
      await ctx.db.insert("portfolio_state", { account_key: "primary", ...args.portfolio });
    }
    return { duplicate: false };
  },
});

export const getPortfolioSnapshot = query({
  args: {},
  handler: async (ctx) => {
    const portfolio = await ctx.db
      .query("portfolio_state")
      .withIndex("by_account_key", (q) => q.eq("account_key", "primary"))
      .first();
    const lots = await ctx.db.query("fifo_lots").collect();
    const orders = await ctx.db.query("order_intents").collect();
    const fills = await ctx.db.query("fill_events").collect();
    const processed = await ctx.db.query("processed_fills").collect();
    const idempotency = await ctx.db.query("idempotency_keys").collect();
    return { portfolio, lots, orders, fills, processed, idempotency };
  },
});

export const savePortfolioState = mutation({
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
      await ctx.db.patch(ps._id, args);
    } else {
      await ctx.db.insert("portfolio_state", { account_key: "primary", ...args });
    }
    return { ok: true };
  },
});
