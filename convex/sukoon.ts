import { internalMutation, internalQuery } from "./_generated/server";
import { v } from "convex/values";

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

export const countEvents = internalQuery({
  args: {},
  handler: async (ctx) => {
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
    after_sequence_id: v.optional(v.number()),
  },
  handler: async (ctx, args) => {
    if (args.limit <= 0 || args.limit > 200) {
      throw new Error("Invalid pagination bounds: 1 <= limit <= 200 required.");
    }
    const cursorSeq = args.after_sequence_id ?? 0;
    if (cursorSeq < 0) {
      throw new Error("Invalid cursor: after_sequence_id must be >= 0.");
    }
    const fetchBatch = Math.min(args.limit + 1, 201);
    const rows = await ctx.db
      .query("event_ledger")
      .withIndex("by_sequence_id", (q) => q.gt("sequence_id", cursorSeq))
      .order("asc")
      .take(fetchBatch);

    const hasMore = rows.length > args.limit;
    const pageRows = hasMore ? rows.slice(0, args.limit) : rows;
    const filtered = pageRows.filter((r) => {
      if (args.event_type && r.event_type !== args.event_type) return false;
      if (args.environment && r.environment !== args.environment.toUpperCase()) return false;
      return true;
    });
    const nextCursor = pageRows.length > 0 ? pageRows[pageRows.length - 1].sequence_id : cursorSeq;
    return { items: filtered, next_cursor: nextCursor, has_more: hasMore };
  },
});

export const queryEvents = internalQuery({
  args: {
    event_type: v.optional(v.string()),
    environment: v.optional(v.string()),
    limit: v.number(),
    offset: v.number(),
  },
  handler: async (ctx, args) => {
    if (args.offset < 0 || args.limit <= 0 || args.limit > 200) {
      throw new Error("Invalid pagination bounds: offset >= 0 and 1 <= limit <= 200 required.");
    }
    const fetchLimit = Math.min(args.offset + args.limit, 1000);
    let rows;
    if (args.environment && args.event_type) {
      const envU = args.environment.toUpperCase();
      rows = await ctx.db
        .query("event_ledger")
        .withIndex("by_environment_type", (q) => q.eq("environment", envU).eq("event_type", args.event_type!))
        .order("asc")
        .take(fetchLimit);
    } else if (args.event_type) {
      rows = await ctx.db
        .query("event_ledger")
        .withIndex("by_event_type", (q) => q.eq("event_type", args.event_type!))
        .order("asc")
        .take(fetchLimit);
    } else if (args.environment) {
      const envU = args.environment.toUpperCase();
      rows = await ctx.db
        .query("event_ledger")
        .withIndex("by_environment", (q) => q.eq("environment", envU))
        .order("asc")
        .take(fetchLimit);
    } else {
      rows = await ctx.db
        .query("event_ledger")
        .withIndex("by_sequence_id")
        .order("asc")
        .take(fetchLimit);
    }
    return rows.slice(args.offset, args.offset + args.limit);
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
    return { ok: true };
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
      // Keep legacy fields populated symmetrically for any older reader
      fill_price: args.incremental_price,
      commission: args.fee,
      timestamp_utc: args.processed_at_utc,
      payload_json: args.fill_payload_json,
    });

    // Atomically update order_intents within the same Convex mutation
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

    // Delete ALL existing lots for symbol without 500-row truncation
    while (true) {
      const batch = await ctx.db
        .query("fifo_lots")
        .withIndex("by_symbol", (q) => q.eq("symbol", args.symbol))
        .take(200);
      if (batch.length === 0) break;
      for (const l of batch) {
        await ctx.db.delete(l._id);
      }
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
      await ctx.db.patch(ps._id, args);
    } else {
      await ctx.db.insert("portfolio_state", { account_key: "primary", ...args });
    }
    return { ok: true };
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
