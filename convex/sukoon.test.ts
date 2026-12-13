/// <reference types="vite/client" />
import { convexTest } from "convex-test";
import { describe, expect, it, vi } from "vitest";
import schema from "./schema";
import { internal } from "./_generated/api";
import { parseFixed12, formatFixed12, executeResetDailyEquityBaseline } from "./sukoon";

const modules = import.meta.glob("./**/*.ts");

describe("Convex Sukoon core & governance invariants", () => {
  it("paginates event_ledger with .paginate() and tracks event_counter accurately", async () => {
    const t = convexTest(schema, modules);
    for (let i = 1; i <= 5; i++) {
      const res = await t.mutation(internal.sukoon.appendEvent, {
        event_id: `ev-${i}`,
        event_type: i % 2 === 0 ? "ORDER_FILLED" : "SYSTEM_BOOT",
        schema_version: 1,
        occurred_at_utc: "2026-01-01T00:00:00Z",
        recorded_at_utc: "2026-01-01T00:00:00Z",
        correlation_id: "corr-1",
        source: "test",
        environment: "PAPER",
        payload_json: JSON.stringify({ idx: i }),
        payload_hash: `hash-${i}`,
      });
      expect(res).toEqual({ duplicate: false, sequence_id: i });
    }

    const cnt = await t.query(internal.sukoon.countEvents, {});
    expect(cnt.count).toBe(5);

    const collected: any[] = [];
    let cursor: string | null = null;
    while (true) {
      const page: any = await t.query(internal.sukoon.queryEventsPage, {
        limit: 2,
        cursor,
      });
      collected.push(...page.items);
      if (page.is_done) break;
      cursor = page.continue_cursor;
    }
    expect(collected.map((e) => e.event_id)).toEqual([
      "ev-1",
      "ev-2",
      "ev-3",
      "ev-4",
      "ev-5",
    ]);
  });

  it("enforces optimistic state_revision, incremental FIFO updates, and idempotency in applyFillTransactionally", async () => {
    const t = convexTest(schema, modules);
    await t.mutation(internal.sukoon.upsertOrderIntent, {
      intent_id: "ord-1",
      client_order_id: "coid-ord-1",
      idempotency_key: "idem-ord-1",
      broker_order_id: "ord-1",
      strategy_id: "S1",
      symbol: "AAPL",
      action: "BUY",
      quantity: "10",
      filled_quantity: "0",
      filled_avg_price: "0",
      order_type: "LIMIT",
      limit_price: "100",
      environment: "PAPER",
      lifecycle_state: "SUBMITTED",
      payload_json: "{}",
      created_at_utc: "2026-01-01T00:00:00Z",
      updated_at_utc: "2026-01-01T00:00:00Z",
    });
    await t.mutation(internal.sukoon.upsertOrderIntent, {
      intent_id: "ord-2",
      client_order_id: "coid-ord-2",
      idempotency_key: "idem-ord-2",
      broker_order_id: "ord-2",
      strategy_id: "S1",
      symbol: "AAPL",
      action: "SELL",
      quantity: "4",
      filled_quantity: "0",
      filled_avg_price: "0",
      order_type: "LIMIT",
      limit_price: "110",
      environment: "PAPER",
      lifecycle_state: "SUBMITTED",
      payload_json: "{}",
      created_at_utc: "2026-01-02T00:00:00Z",
      updated_at_utc: "2026-01-02T00:00:00Z",
    });

    const buyIntentPayload = {
      client_order_id: "coid-ord-1",
      broker_order_id: "ord-1",
      filled_quantity: "10",
      filled_avg_price: "100",
      lifecycle_state: "FILLED",
      payload_json: "{}",
      updated_at_utc: "2026-01-01T00:00:00Z",
    };

    const conflictRes = await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "fill-conflict",
      order_id: "ord-1",
      symbol: "AAPL",
      action: "BUY",
      delta_qty: "10",
      incremental_price: "100",
      cumulative_qty: "10",
      cumulative_avg_price: "100",
      fee: "0",
      processed_at_utc: "2026-01-01T00:00:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 99,
      order_intent: buyIntentPayload,
      portfolio: {
        initial_cash: "10000",
        cash: "9000",
        start_of_day_equity: "10000",
        peak_equity: "10000",
        realized_pnl: "0",
        total_fees: "0",
        updated_at_utc: "2026-01-01T00:00:00Z",
      },
      fifo_inserts: [
        {
          lot_id: "lot-1",
          symbol: "AAPL",
          remaining_qty: "10",
          unit_cost: "100",
          acquired_at_utc: "2026-01-01T00:00:00Z",
          order_id: "ord-1",
        },
      ],
      fifo_updates: [],
    });
    expect(conflictRes).toEqual({ duplicate: false, conflict: true, current_revision: 2 });

    const buyRes = await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "fill-buy-1",
      order_id: "ord-1",
      symbol: "AAPL",
      action: "BUY",
      delta_qty: "10",
      incremental_price: "100",
      cumulative_qty: "10",
      cumulative_avg_price: "100",
      fee: "0",
      processed_at_utc: "2026-01-01T00:00:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 2,
      order_intent: buyIntentPayload,
      portfolio: {
        initial_cash: "10000",
        cash: "9000",
        start_of_day_equity: "10000",
        peak_equity: "10000",
        realized_pnl: "0",
        total_fees: "0",
        updated_at_utc: "2026-01-01T00:00:00Z",
      },
      fifo_inserts: [
        {
          lot_id: "lot-1",
          symbol: "AAPL",
          remaining_qty: "10",
          unit_cost: "100",
          acquired_at_utc: "2026-01-01T00:00:00Z",
          order_id: "ord-1",
        },
      ],
      fifo_updates: [],
    });
    expect(buyRes.state_revision).toBe(3);
    expect(buyRes.account_sequence).toBe(3);

    const sellRes = await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "fill-sell-1",
      order_id: "ord-2",
      symbol: "AAPL",
      action: "SELL",
      delta_qty: "4",
      incremental_price: "110",
      cumulative_qty: "4",
      cumulative_avg_price: "110",
      fee: "0",
      processed_at_utc: "2026-01-02T00:00:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 3,
      order_intent: {
        client_order_id: "coid-ord-2",
        broker_order_id: "ord-2",
        filled_quantity: "4",
        filled_avg_price: "110",
        lifecycle_state: "FILLED",
        payload_json: "{}",
        updated_at_utc: "2026-01-02T00:00:00Z",
      },
      portfolio: {
        initial_cash: "10000",
        cash: "9440",
        start_of_day_equity: "10000",
        peak_equity: "10000",
        realized_pnl: "40",
        total_fees: "0",
        updated_at_utc: "2026-01-02T00:00:00Z",
      },
      fifo_inserts: [],
      fifo_updates: [
        {
          lot_id: "lot-1",
          consumed_qty: "4",
          expected_remaining_qty: "10",
        },
      ],
    });
    expect(sellRes.state_revision).toBe(4);

    const lotsPage = await t.query(internal.sukoon.queryLotsPage, { limit: 10, cursor: null });
    expect(lotsPage.items).toHaveLength(1);
    expect(lotsPage.items[0].remaining_qty).toBe("6");
  });

  it("blocks overlapping holdout reservations with embargo and supports finalizeHoldout", async () => {
    const t = convexTest(schema, modules);
    const r1 = await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "S1:2025-01-01:2025-02-01",
      reservation_id: "res-1",
      strategy_id: "S1",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      dataset_manifest_id: "m1",
      start_epoch_ms: 1_735_689_600_000,
      end_epoch_ms: 1_738_368_000_000,
      embargo_ms: 86_400_000,
      reserved_at_utc: "2026-01-01T00:00:00Z",
    });
    expect(r1.reserved).toBe(true);

    // Overlapping inside embargo fails
    const rOverlap = await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "S1:2025-02-01T12:00:00Z:2025-03-01",
      reservation_id: "res-2",
      strategy_id: "S1",
      strategy_version: "1.1",
      parameter_hash: "ph2",
      dataset_manifest_id: "m2",
      start_epoch_ms: 1_738_411_200_000,
      end_epoch_ms: 1_740_787_200_000,
      embargo_ms: 86_400_000,
      reserved_at_utc: "2026-01-01T00:00:00Z",
    });
    expect(rOverlap.conflict).toBe(true);

    await t.mutation(internal.governance.finalizeHoldout, {
      holdout_key: "S1:2025-01-01:2025-02-01",
      reservation_id: "res-1",
      state: "CONSUMED",
      qualification_id: "qual-1",
      finalized_at_utc: "2026-01-01T00:01:00Z",
    });
  });

  it("atomically consumes reserved holdout in saveQualificationAndConsumeHoldout with idempotent retry and fail-closed conflicts", async () => {
    const t = convexTest(schema, modules);
    // 1. Unreserved holdout fails closed
    const unreserved = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-unres",
      strategy_id: "S_ATOM",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      experiment_id: "exp1",
      backtest_config_hash: "bh1",
      code_version: "sha1",
      dataset_manifest_id: "dm-1",
      start_epoch_ms: 1_735_689_600_000,
      end_epoch_ms: 1_738_368_000_000,
      decision: "PASS",
      payload_json: "{}",
      evaluated_at_utc: "2026-01-01T00:00:00Z",
      attempt_id: "att-1",
      holdout_key: "S_ATOM:2025-01-01:2025-02-01",
      reservation_id: "res-missing",
    });
    expect(unreserved.holdout_conflict).toBe(true);
    expect(unreserved.reason).toBe("HOLDOUT_NOT_RESERVED");

    // 2. Reserve holdout
    const res = await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "S_ATOM:2025-01-01:2025-02-01",
      reservation_id: "res-atom-1",
      strategy_id: "S_ATOM",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      dataset_manifest_id: "m1",
      start_epoch_ms: 1_735_689_600_000,
      end_epoch_ms: 1_738_368_000_000,
      embargo_ms: 86_400_000,
      reserved_at_utc: "2026-01-01T00:00:00Z",
    });
    expect(res.reserved).toBe(true);

    const atomPayload = JSON.stringify({
      qualification_id: "q-ok-1",
      attempt_id: "att-ok",
      strategy_id: "S_ATOM",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      backtest_config_hash: "bh1",
      code_version: "sha1",
      dataset_manifest_id: "m1",
    });

    // 3. Wrong reservation_id rejected
    const wrongRes = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-wrong",
      strategy_id: "S_ATOM",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      experiment_id: "exp1",
      backtest_config_hash: "bh1",
      code_version: "sha1",
      dataset_manifest_id: "m1",
      start_epoch_ms: 1_735_689_600_000,
      end_epoch_ms: 1_738_368_000_000,
      decision: "PASS",
      payload_json: atomPayload,
      evaluated_at_utc: "2026-01-01T00:01:00Z",
      attempt_id: "att-wrong",
      holdout_key: "S_ATOM:2025-01-01:2025-02-01",
      reservation_id: "res-other",
    });
    expect(wrongRes.holdout_conflict).toBe(true);
    expect(wrongRes.reason).toBe("HOLDOUT_RESERVATION_MISMATCH");

    // 4. Matching reservation transitions RESERVED -> CONSUMED atomically
    const okRes = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-ok-1",
      strategy_id: "S_ATOM",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      experiment_id: "exp1",
      backtest_config_hash: "bh1",
      code_version: "sha1",
      dataset_manifest_id: "m1",
      start_epoch_ms: 1_735_689_600_000,
      end_epoch_ms: 1_738_368_000_000,
      decision: "PASS",
      payload_json: atomPayload,
      evaluated_at_utc: "2026-01-01T00:02:00Z",
      attempt_id: "att-ok",
      holdout_key: "S_ATOM:2025-01-01:2025-02-01",
      reservation_id: "res-atom-1",
    });
    expect(okRes.holdout_conflict).toBe(false);
    expect(okRes.idempotent_retry).toBe(false);

    // 5. Same-reservation retry with identical attempt_id & payload is idempotent
    const retryRes = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-ok-1",
      strategy_id: "S_ATOM",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      experiment_id: "exp1",
      backtest_config_hash: "bh1",
      code_version: "sha1",
      dataset_manifest_id: "m1",
      start_epoch_ms: 1_735_689_600_000,
      end_epoch_ms: 1_738_368_000_000,
      decision: "PASS",
      payload_json: atomPayload,
      evaluated_at_utc: "2026-01-01T00:02:00Z",
      attempt_id: "att-ok",
      holdout_key: "S_ATOM:2025-01-01:2025-02-01",
      reservation_id: "res-atom-1",
    });
    expect(retryRes.holdout_conflict).toBe(false);
    expect(retryRes.idempotent_retry).toBe(true);

    // 5b. Altered-payload retry from same reservation fails closed
    const alteredRetry = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-ok-1",
      strategy_id: "S_ATOM",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      experiment_id: "exp1",
      backtest_config_hash: "bh1",
      code_version: "sha1",
      dataset_manifest_id: "m1",
      start_epoch_ms: 1_735_689_600_000,
      end_epoch_ms: 1_738_368_000_000,
      decision: "PASS",
      payload_json: "{\"tampered\":true}",
      evaluated_at_utc: "2026-01-01T00:02:00Z",
      attempt_id: "att-ok",
      holdout_key: "S_ATOM:2025-01-01:2025-02-01",
      reservation_id: "res-atom-1",
    });
    expect(alteredRetry.holdout_conflict).toBe(true);
    expect(alteredRetry.reason).toBe("HOLDOUT_RETRY_PAYLOAD_MISMATCH");

    // 5c. CONSUMED is terminal: finalizeHoldout cannot transition out of CONSUMED
    await expect(
      t.mutation(internal.governance.finalizeHoldout, {
        holdout_key: "S_ATOM:2025-01-01:2025-02-01",
        reservation_id: "res-atom-1",
        state: "ABORTED",
        finalized_at_utc: "2026-01-01T00:03:00Z",
      })
    ).rejects.toThrow(/HOLDOUT_INVALID_TRANSITION/);

    // 5d. Idempotent reserveHoldout retry + ABORTED reuse patches existing row without duplicates
    const rAbr1 = await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "S_ABR:2025-01-01:2025-02-01",
      reservation_id: "res-abr-1",
      strategy_id: "S_ABR",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      dataset_manifest_id: "m1",
      start_epoch_ms: 1_735_689_600_000,
      end_epoch_ms: 1_738_368_000_000,
      embargo_ms: 86_400_000,
      reserved_at_utc: "2026-01-01T00:00:00Z",
    });
    expect(rAbr1.reserved).toBe(true);

    const rAbrRetry = await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "S_ABR:2025-01-01:2025-02-01",
      reservation_id: "res-abr-1",
      strategy_id: "S_ABR",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      dataset_manifest_id: "m1",
      start_epoch_ms: 1_735_689_600_000,
      end_epoch_ms: 1_738_368_000_000,
      embargo_ms: 86_400_000,
      reserved_at_utc: "2026-01-01T00:00:00Z",
    });
    expect(rAbrRetry.reserved).toBe(true);
    expect(rAbrRetry.idempotent_retry).toBe(true);

    await expect(
      t.mutation(internal.governance.finalizeHoldout, {
        holdout_key: "S_ABR:2025-01-01:2025-02-01",
        reservation_id: "res-abr-1",
        state: "INVALID_STATE",
        finalized_at_utc: "2026-01-01T00:01:00Z",
      })
    ).rejects.toThrow(/INVALID_FINALIZE_STATE/);

    await t.mutation(internal.governance.finalizeHoldout, {
      holdout_key: "S_ABR:2025-01-01:2025-02-01",
      reservation_id: "res-abr-1",
      state: "ABORTED",
      finalized_at_utc: "2026-01-01T00:01:00Z",
    });

    const rAbr2 = await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "S_ABR:2025-01-01:2025-02-01",
      reservation_id: "res-abr-2",
      strategy_id: "S_ABR",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      dataset_manifest_id: "m1",
      start_epoch_ms: 1_735_689_600_000,
      end_epoch_ms: 1_738_368_000_000,
      embargo_ms: 86_400_000,
      reserved_at_utc: "2026-01-01T00:02:00Z",
    });
    expect(rAbr2.reserved).toBe(true);

    // 6. getPortfolioSnapshot returns only primary portfolio row
    const snap: any = await t.query(internal.sukoon.getPortfolioSnapshot, {});
    expect(Object.keys(snap)).toEqual(["portfolio"]);
  });

  it("enforces gateway auth, streaming body limits, and allowlist in http.ts", async () => {
    const t = convexTest(schema, modules);
    process.env.SUKOON_CONVEX_GATEWAY_SECRET = "0123456789abcdef0123456789abcdef";

    const unauth = await t.fetch("/api/sukoon/rpc", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ op: "sukoon:ping", args: {} }),
    });
    expect(unauth.status).toBe(401);

    const legacy = await t.fetch("/api/sukoon/rpc", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${process.env.SUKOON_CONVEX_GATEWAY_SECRET}`,
      },
      body: JSON.stringify({ op: "sukoon:queryEvents", args: {} }),
    });
    expect(legacy.status).toBe(400);

    const tooBig = await t.fetch("/api/sukoon/rpc", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${process.env.SUKOON_CONVEX_GATEWAY_SECRET}`,
      },
      body: "x".repeat(1024 * 1024 + 64),
    });
    expect(tooBig.status).toBe(413);
  });

  it("enforces two-phase SELL FIFO atomicity, fixed12 grammar, duplicate fill fields, and order idempotency", async () => {
    // 1. parseFixed12 / formatFixed12 round-trips & invalid inputs
    expect(formatFixed12(parseFixed12("100.5000"))).toBe("100.5");
    expect(formatFixed12(parseFixed12("0"))).toBe("0");
    expect(formatFixed12(parseFixed12("-12.345678901234000"))).toBe("-12.345678901234");
    for (const bad of ["", " 10", "1e5", "NaN", "Infinity", "1.2.3", "0.0000000000001"]) {
      expect(() => parseFixed12(bad)).toThrow();
    }

    const t = convexTest(schema, modules);
    // Seed 2 AAPL BUY lots (lot-a: 5, lot-b: 5) and order intents
    for (const [uid, lid, seq, expectedCash] of [
      ["f-b1", "lot-a", 1, "9500"],
      ["f-b2", "lot-b", 3, "9000"],
    ] as const) {
      await t.mutation(internal.sukoon.upsertOrderIntent, {
        intent_id: `ord-${lid}`,
        client_order_id: `coid-${lid}`,
        idempotency_key: `idem-${lid}`,
        broker_order_id: `ord-${lid}`,
        strategy_id: "S1",
        symbol: "AAPL",
        action: "BUY",
        quantity: "5",
        filled_quantity: "0",
        filled_avg_price: "0",
        order_type: "LIMIT",
        limit_price: "100",
        environment: "PAPER",
        lifecycle_state: "SUBMITTED",
        payload_json: "{}",
        created_at_utc: "2026-01-01T00:00:00Z",
        updated_at_utc: "2026-01-01T00:00:00Z",
      });
      await t.mutation(internal.sukoon.applyFillTransactionally, {
        fill_uid: uid,
        order_id: `ord-${lid}`,
        symbol: "AAPL",
        action: "BUY",
        delta_qty: "5",
        incremental_price: "100",
        cumulative_qty: "5",
        cumulative_avg_price: "100",
        fee: "0",
        processed_at_utc: "2026-01-01T00:00:00Z",
        fill_payload_json: JSON.stringify({ uid }),
        expected_state_revision: seq,
        order_intent: {
          client_order_id: `coid-${lid}`,
          broker_order_id: `ord-${lid}`,
          filled_quantity: "5",
          filled_avg_price: "100",
          lifecycle_state: "FILLED",
          payload_json: "{}",
          updated_at_utc: "2026-01-01T00:00:00Z",
        },
        portfolio: {
          initial_cash: "10000",
          cash: expectedCash,
          start_of_day_equity: "10000",
          peak_equity: "10000",
          realized_pnl: "0",
          total_fees: "0",
          updated_at_utc: "2026-01-01T00:00:00Z",
        },
        fifo_inserts: [
          {
            lot_id: lid,
            symbol: "AAPL",
            remaining_qty: "5",
            unit_cost: "100",
            acquired_at_utc: "2026-01-01T00:00:00Z",
            order_id: `ord-${lid}`,
          },
        ],
        fifo_updates: [],
      });
    }

    await t.mutation(internal.sukoon.upsertOrderIntent, {
      intent_id: "ord-sell",
      client_order_id: "coid-ord-sell",
      idempotency_key: "idem-ord-sell",
      broker_order_id: "ord-sell",
      strategy_id: "S1",
      symbol: "AAPL",
      action: "SELL",
      quantity: "8",
      filled_quantity: "0",
      filled_avg_price: "0",
      order_type: "LIMIT",
      limit_price: "110",
      environment: "PAPER",
      lifecycle_state: "SUBMITTED",
      payload_json: "{}",
      created_at_utc: "2026-01-02T00:00:00Z",
      updated_at_utc: "2026-01-02T00:00:00Z",
    });

    // 2. Two-phase SELL FIFO: lot-a matches expected_remaining_qty=5, lot-b has WRONG expected_remaining_qty=99.
    // Must return conflict=true WITHOUT mutating lot-a!
    const sellConflict = await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "f-s-conflict",
      order_id: "ord-sell",
      symbol: "AAPL",
      action: "SELL",
      delta_qty: "8",
      incremental_price: "110",
      cumulative_qty: "8",
      cumulative_avg_price: "110",
      fee: "0",
      processed_at_utc: "2026-01-02T00:00:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 5,
      order_intent: {
        client_order_id: "coid-ord-sell",
        broker_order_id: "ord-sell",
        filled_quantity: "8",
        filled_avg_price: "110",
        lifecycle_state: "FILLED",
        payload_json: "{}",
        updated_at_utc: "2026-01-02T00:00:00Z",
      },
      portfolio: {
        initial_cash: "10000",
        cash: "9880",
        start_of_day_equity: "10000",
        peak_equity: "10000",
        realized_pnl: "80",
        total_fees: "0",
        updated_at_utc: "2026-01-02T00:00:00Z",
      },
      fifo_inserts: [],
      fifo_updates: [
        { lot_id: "lot-a", consumed_qty: "5", expected_remaining_qty: "5" },
        { lot_id: "lot-b", consumed_qty: "3", expected_remaining_qty: "99" },
      ],
    });
    expect(sellConflict).toEqual({ duplicate: false, conflict: true, current_revision: 5 });

    // Verify lot-a is untouched (still remaining_qty === "5")!
    const lotsAfter = await t.query(internal.sukoon.queryLotsPage, { limit: 10, cursor: null });
    const lotA = lotsAfter.items.find((l: any) => l.lot_id === "lot-a");
    expect(lotA).toBeDefined();
    expect(lotA!.remaining_qty).toBe("5");

    // 3. Duplicate fill with mutated fee throws IDEMPOTENCY_PAYLOAD_CONFLICT
    await expect(
      t.mutation(internal.sukoon.applyFillTransactionally, {
        fill_uid: "f-b1",
        order_id: "ord-lot-a",
        symbol: "AAPL",
        action: "BUY",
        delta_qty: "5",
        incremental_price: "100",
        cumulative_qty: "5",
        cumulative_avg_price: "100",
        fee: "1.25",
        processed_at_utc: "2026-01-01T00:00:00Z",
        fill_payload_json: JSON.stringify({ uid: "f-b1" }),
        portfolio: {
          initial_cash: "10000",
          cash: "9000",
          start_of_day_equity: "10000",
          peak_equity: "10000",
          realized_pnl: "0",
          total_fees: "0",
          updated_at_utc: "2026-01-01T00:00:00Z",
        },
        fifo_inserts: [],
        fifo_updates: [],
      })
    ).rejects.toThrow(/IDEMPOTENCY_PAYLOAD_CONFLICT/);

    // 4. upsertOrderIntent rejects changed immutable identity and backward terminal transition
    await t.mutation(internal.sukoon.upsertOrderIntent, {
      intent_id: "int-1",
      client_order_id: "coid-1",
      idempotency_key: "idem-1",
      broker_order_id: "brk-1",
      strategy_id: "S1",
      symbol: "AAPL",
      action: "BUY",
      quantity: "10",
      filled_quantity: "10",
      filled_avg_price: "100",
      order_type: "LIMIT",
      limit_price: "101",
      environment: "PAPER",
      lifecycle_state: "FILLED",
      payload_json: JSON.stringify({ strategy_version: "1.0", time_in_force: "DAY" }),
      created_at_utc: "2026-01-01T00:00:00Z",
      updated_at_utc: "2026-01-01T00:00:00Z",
    });

    await expect(
      t.mutation(internal.sukoon.upsertOrderIntent, {
        intent_id: "int-1",
        client_order_id: "coid-1",
        idempotency_key: "idem-1",
        broker_order_id: "brk-1",
        strategy_id: "S1",
        symbol: "MSFT",
        action: "BUY",
        quantity: "10",
        filled_quantity: "10",
        filled_avg_price: "100",
        order_type: "LIMIT",
        limit_price: "101",
        environment: "PAPER",
        lifecycle_state: "FILLED",
        payload_json: JSON.stringify({ strategy_version: "1.0", time_in_force: "DAY" }),
        created_at_utc: "2026-01-01T00:00:00Z",
        updated_at_utc: "2026-01-01T00:01:00Z",
      })
    ).rejects.toThrow(/ORDER_IDEMPOTENCY_CONFLICT/);

    await expect(
      t.mutation(internal.sukoon.upsertOrderIntent, {
        intent_id: "int-1",
        client_order_id: "coid-1",
        idempotency_key: "idem-1",
        broker_order_id: "brk-1",
        strategy_id: "S1",
        symbol: "AAPL",
        action: "BUY",
        quantity: "10",
        filled_quantity: "10",
        filled_avg_price: "100",
        order_type: "LIMIT",
        limit_price: "101",
        environment: "PAPER",
        lifecycle_state: "SUBMITTED",
        payload_json: JSON.stringify({ strategy_version: "1.0", time_in_force: "DAY" }),
        created_at_utc: "2026-01-01T00:00:00Z",
        updated_at_utc: "2026-01-01T00:01:00Z",
      })
    ).rejects.toThrow(/INVALID_ORDER_TRANSITION/);
  });

  it("records and paginates Convex experiment_registry while separating proposals from tested trials", async () => {
    const t = convexTest(schema, modules);
    // Record a PROPOSED record (sample_count=0)
    await t.mutation(internal.governance.recordExperimentTrial, {
      experiment_id: "exp-prop-1",
      strategy_id: "S_REG",
      strategy_version: "1.0",
      strategy_family: "MOMENTUM",
      parameters_json: JSON.stringify({ params: { fast: 5 } }),
      parameter_hash: "ph-p",
      universe_json: JSON.stringify(["SPY"]),
      timeframe: "1Day",
      eval_config_hash: "cfg-1",
      data_window: "train_val",
      data_hash: "dh-1",
      fill_model_version: "fill_cost_v3",
      code_revision: "sha-1",
      evaluation_status: "PROPOSED",
      sample_count: 0,
      sharpe_ratio: 0,
      deflated_sharpe_json: "{}",
      max_drawdown: 0,
      outcome: "PROPOSED",
      selected: 0,
      created_at_utc: "2026-01-01T00:00:00Z",
      evaluated_at_utc: "2026-01-01T00:00:00Z",
    });

    // Record 3 TESTED trials
    for (let i = 1; i <= 3; i++) {
      await t.mutation(internal.governance.recordExperimentTrial, {
        experiment_id: `exp-test-${i}`,
        strategy_id: "S_REG",
        strategy_version: "1.0",
        strategy_family: "MOMENTUM",
        parameters_json: JSON.stringify({ params: { fast: i } }),
        parameter_hash: `ph-${i}`,
        universe_json: JSON.stringify(["SPY"]),
        timeframe: "1Day",
        eval_config_hash: "cfg-1",
        data_window: "train_val",
        data_hash: "dh-1",
        fill_model_version: "fill_cost_v3",
        code_revision: "sha-1",
        evaluation_status: "TESTED",
        sample_count: 100,
        sharpe_ratio: 1.5,
        deflated_sharpe_json: "{}",
        max_drawdown: 0.05,
        outcome: "REJECTED",
        selected: 0,
        created_at_utc: "2026-01-01T00:00:00Z",
        evaluated_at_utc: "2026-01-01T00:00:00Z",
      });
    }

    // Conflicting retry with same experiment_id throws EXPERIMENT_ID_CONFLICT
    await expect(
      t.mutation(internal.governance.recordExperimentTrial, {
        experiment_id: "exp-test-1",
        strategy_id: "S_REG",
        strategy_version: "1.0",
        strategy_family: "MOMENTUM",
        parameters_json: JSON.stringify({ params: { fast: 999 } }),
        parameter_hash: "ph-1",
        universe_json: JSON.stringify(["SPY"]),
        timeframe: "1Day",
        eval_config_hash: "cfg-1",
        data_window: "train_val",
        data_hash: "dh-1",
        fill_model_version: "fill_cost_v3",
        code_revision: "sha-1",
        evaluation_status: "TESTED",
        sample_count: 100,
        sharpe_ratio: 1.5,
        deflated_sharpe_json: "{}",
        max_drawdown: 0.05,
        outcome: "REJECTED",
        selected: 0,
        created_at_utc: "2026-01-01T00:00:00Z",
        evaluated_at_utc: "2026-01-01T00:00:00Z",
      })
    ).rejects.toThrow(/EXPERIMENT_ID_CONFLICT/);

    const cnt = await t.query(internal.governance.countExperimentTrials, {
      strategy_family: "MOMENTUM",
      evaluation_status: "TESTED",
    });
    expect(cnt.count).toBe(3);

    const candPage = await t.query(internal.governance.queryExperimentCandidatesPage, {
      strategy_id: "S_REG",
      evaluation_status: "TESTED",
      eval_config_hash: "cfg-1",
      data_hash: "dh-1",
      limit: 2,
      cursor: null,
    });
    expect(candPage.items).toHaveLength(2);
    expect(candPage.is_done).toBe(false);
  });

  it("applyFillTransactionally enforces authoritative cash/fee/realized accounting with zero partial writes", async () => {
    const t = convexTest(schema, modules);
    await t.mutation(internal.sukoon.upsertOrderIntent, {
      intent_id: "ord-acc-b1",
      client_order_id: "coid-acc-b1",
      idempotency_key: "idem-acc-b1",
      broker_order_id: "ord-acc-b1",
      strategy_id: "S1",
      symbol: "AAPL",
      action: "BUY",
      quantity: "5",
      filled_quantity: "0",
      filled_avg_price: "0",
      order_type: "LIMIT",
      limit_price: "100",
      environment: "PAPER",
      lifecycle_state: "SUBMITTED",
      payload_json: "{}",
      created_at_utc: "2026-01-01T00:00:00Z",
      updated_at_utc: "2026-01-01T00:00:00Z",
    });

    // Valid initial BUY fill: 10000 - (5 * 100) - 1.50 = 9498.50
    await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "acc-b1",
      order_id: "ord-acc-b1",
      symbol: "AAPL",
      action: "BUY",
      delta_qty: "5",
      incremental_price: "100",
      cumulative_qty: "5",
      cumulative_avg_price: "100",
      fee: "1.5",
      processed_at_utc: "2026-01-01T00:00:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 1,
      order_intent: {
        client_order_id: "coid-acc-b1",
        broker_order_id: "ord-acc-b1",
        filled_quantity: "5",
        filled_avg_price: "100",
        lifecycle_state: "FILLED",
        payload_json: "{}",
        updated_at_utc: "2026-01-01T00:00:00Z",
      },
      portfolio: {
        initial_cash: "10000",
        cash: "9498.5",
        start_of_day_equity: "10000",
        peak_equity: "10000",
        realized_pnl: "0",
        total_fees: "1.5",
        updated_at_utc: "2026-01-01T00:00:00Z",
      },
      fifo_inserts: [
        {
          lot_id: "acc-lot-1",
          symbol: "AAPL",
          remaining_qty: "5",
          unit_cost: "100",
          acquired_at_utc: "2026-01-01T00:00:00Z",
          order_id: "ord-acc-b1",
        },
      ],
      fifo_updates: [],
    });

    // Tampered SELL realized_pnl (should be 5*(110-100)-0.5 = 49.5, not 100) must throw ACCOUNTING_INVARIANT_MISMATCH
    await t.mutation(internal.sukoon.upsertOrderIntent, {
      intent_id: "ord-acc-s1",
      client_order_id: "coid-acc-s1",
      idempotency_key: "idem-acc-s1",
      broker_order_id: "ord-acc-s1",
      strategy_id: "S1",
      symbol: "AAPL",
      action: "SELL",
      quantity: "5",
      filled_quantity: "0",
      filled_avg_price: "0",
      order_type: "LIMIT",
      limit_price: "110",
      environment: "PAPER",
      lifecycle_state: "SUBMITTED",
      payload_json: "{}",
      created_at_utc: "2026-01-02T00:00:00Z",
      updated_at_utc: "2026-01-02T00:00:00Z",
    });
    await expect(
      t.mutation(internal.sukoon.applyFillTransactionally, {
        fill_uid: "acc-s1-bad",
        order_id: "ord-acc-s1",
        symbol: "AAPL",
        action: "SELL",
        delta_qty: "5",
        incremental_price: "110",
        cumulative_qty: "5",
        cumulative_avg_price: "110",
        fee: "0.5",
        processed_at_utc: "2026-01-02T00:00:00Z",
        fill_payload_json: "{}",
        expected_state_revision: 3,
        order_intent: {
          client_order_id: "coid-acc-s1",
          broker_order_id: "ord-acc-s1",
          filled_quantity: "5",
          filled_avg_price: "110",
          lifecycle_state: "FILLED",
          payload_json: "{}",
          updated_at_utc: "2026-01-02T00:00:00Z",
        },
        portfolio: {
          initial_cash: "10000",
          cash: "10048",
          start_of_day_equity: "10000",
          peak_equity: "10000",
          realized_pnl: "100",
          total_fees: "2",
          updated_at_utc: "2026-01-02T00:00:00Z",
        },
        fifo_inserts: [],
        fifo_updates: [{ lot_id: "acc-lot-1", consumed_qty: "5", expected_remaining_qty: "5" }],
      })
    ).rejects.toThrow(/ACCOUNTING_INVARIANT_MISMATCH/);

    // Verify zero partial writes occurred (lot still has remaining_qty=5 and cash unchanged)
    const lotsAfter = await t.query(internal.sukoon.queryLotsPage, { limit: 10, cursor: null });
    expect(lotsAfter.items[0].remaining_qty).toBe("5");
  });

  it("qualification latest-attempt gating, pagination >200, and holdout_active_locks tuple binding", async () => {
    const t = convexTest(schema, modules);

    // 1. Insert >55 ABORTED holdout attempts on same strategy to verify active lock table is not masked by aborted history
    for (let i = 0; i < 56; i++) {
      const hk = `hk-abort-${i}`;
      await t.mutation(internal.governance.reserveHoldout, {
        holdout_key: hk,
        strategy_id: "S_GOV",
        strategy_version: "1.0",
        parameter_hash: "ph-gov",
        dataset_manifest_id: "dm-gov",
        start_epoch_ms: 1000 + i * 10,
        end_epoch_ms: 1005 + i * 10,
        embargo_ms: 1,
        reservation_id: `res-abort-${i}`,
        reserved_at_utc: "2026-01-01T00:00:00Z",
      });
      await t.mutation(internal.governance.finalizeHoldout, {
        holdout_key: hk,
        reservation_id: `res-abort-${i}`,
        state: "ABORTED",
        finalized_at_utc: "2026-01-01T00:01:00Z",
      });
    }

    // 2. Reserve active holdout at [2000, 3000] and verify overlapping reservation fails closed
    await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "hk-live-1",
      strategy_id: "S_GOV",
      strategy_version: "1.0",
      parameter_hash: "ph-gov",
      dataset_manifest_id: "dm-gov",
      start_epoch_ms: 2000,
      end_epoch_ms: 3000,
      embargo_ms: 100,
      reservation_id: "res-live-1",
      reserved_at_utc: "2026-01-02T00:00:00Z",
    });

    const overlapRes = await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "hk-overlap",
      strategy_id: "S_GOV",
      strategy_version: "1.0",
      parameter_hash: "ph-gov-2",
      dataset_manifest_id: "dm-gov",
      start_epoch_ms: 2500,
      end_epoch_ms: 3500,
      embargo_ms: 100,
      reservation_id: "res-overlap",
      reserved_at_utc: "2026-01-02T00:01:00Z",
    });
    expect(overlapRes.reserved).toBe(false);
    expect(overlapRes.conflict).toBe(true);
    expect(overlapRes.reason).toMatch(/HOLDOUT_WINDOW_OVERLAP/);

    // 3. Mismatched parameter_hash in saveQualificationAndConsumeHoldout fails closed
    const badQualRes = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "qual-bad-1",
      attempt_id: "att-bad-1",
      experiment_id: "exp-gov-1",
      strategy_id: "S_GOV",
      strategy_version: "1.0",
      parameter_hash: "ph-wrong",
      code_version: "code-1",
      backtest_config_hash: "cfg-1",
      dataset_manifest_id: "dm-gov",
      start_epoch_ms: 2000,
      end_epoch_ms: 3000,
      decision: "PASS",
      evaluated_at_utc: "2026-01-02T00:02:00Z",
      payload_json: JSON.stringify({
        qualification_id: "qual-bad-1",
        strategy_id: "S_GOV",
        strategy_version: "1.0",
        parameter_hash: "ph-wrong",
        code_version: "code-1",
        backtest_config_hash: "cfg-1",
        decision: "PASS",
      }),
      holdout_key: "hk-live-1",
      reservation_id: "res-live-1",
    });
    expect(badQualRes.ok).toBe(false);
    expect(badQualRes.holdout_conflict).toBe(true);
    expect(badQualRes.reason).toBe("HOLDOUT_IDENTITY_MISMATCH");

    // 4. Matching tuple consumes holdout and records PASS qualification
    const passQualRes = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "qual-pass-1",
      attempt_id: "att-pass-1",
      experiment_id: "exp-gov-1",
      strategy_id: "S_GOV",
      strategy_version: "1.0",
      parameter_hash: "ph-gov",
      code_version: "code-1",
      backtest_config_hash: "cfg-1",
      dataset_manifest_id: "dm-gov",
      start_epoch_ms: 2000,
      end_epoch_ms: 3000,
      decision: "PASS",
      evaluated_at_utc: "2026-01-02T00:03:00Z",
      payload_json: JSON.stringify({
        qualification_id: "qual-pass-1",
        attempt_id: "att-pass-1",
        strategy_id: "S_GOV",
        strategy_version: "1.0",
        parameter_hash: "ph-gov",
        code_version: "code-1",
        backtest_config_hash: "cfg-1",
        dataset_manifest_id: "dm-gov",
        decision: "PASS",
      }),
      holdout_key: "hk-live-1",
      reservation_id: "res-live-1",
    });
    expect(passQualRes.ok).toBe(true);

    // 5. Newer FAIL on the same identity invalidates the earlier PASS during deployStrategyToPaper
    await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "hk-live-2",
      strategy_id: "S_GOV",
      strategy_version: "1.0",
      parameter_hash: "ph-gov",
      dataset_manifest_id: "dm-gov",
      start_epoch_ms: 5000,
      end_epoch_ms: 6000,
      embargo_ms: 100,
      reservation_id: "res-live-2",
      reserved_at_utc: "2026-01-03T00:00:00Z",
    });
    await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "qual-fail-2",
      attempt_id: "att-fail-2",
      experiment_id: "exp-gov-1",
      strategy_id: "S_GOV",
      strategy_version: "1.0",
      parameter_hash: "ph-gov",
      code_version: "code-1",
      backtest_config_hash: "cfg-1",
      dataset_manifest_id: "dm-gov",
      start_epoch_ms: 5000,
      end_epoch_ms: 6000,
      decision: "FAIL",
      evaluated_at_utc: "2026-01-03T00:01:00Z",
      payload_json: JSON.stringify({
        qualification_id: "qual-fail-2",
        attempt_id: "att-fail-2",
        strategy_id: "S_GOV",
        strategy_version: "1.0",
        parameter_hash: "ph-gov",
        code_version: "code-1",
        backtest_config_hash: "cfg-1",
        dataset_manifest_id: "dm-gov",
        decision: "FAIL",
      }),
      holdout_key: "hk-live-2",
      reservation_id: "res-live-2",
    });

    await expect(
      t.mutation(internal.governance.deployStrategyToPaper, {
        deployment_id: "dep-gov-1",
        strategy_id: "S_GOV",
        strategy_version: "1.0",
        parameter_hash: "ph-gov",
        experiment_id: "exp-gov-1",
        code_version: "code-1",
        backtest_config_hash: "cfg-1",
        operator: "pytest",
        now_utc: "2026-01-03T00:02:00Z",
      })
    ).rejects.toThrow(/deployment rejected/);
  });

  it("requires complete holdout identity fields, rejects missing/mismatched/invalid window, and keeps lock unconsumed", async () => {
    const t = convexTest(schema, modules);
    await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "hk-strict-1",
      strategy_id: "S_STR",
      strategy_version: "1.0",
      parameter_hash: "ph-str",
      dataset_manifest_id: "dm-str",
      start_epoch_ms: 10_000,
      end_epoch_ms: 20_000,
      embargo_ms: 500,
      reservation_id: "res-str-1",
      reserved_at_utc: "2026-01-01T00:00:00Z",
    });

    const validPayload = (qid: string, attId: string) =>
      JSON.stringify({
        qualification_id: qid,
        attempt_id: attId,
        strategy_id: "S_STR",
        strategy_version: "1.0",
        parameter_hash: "ph-str",
        backtest_config_hash: "cfg-str",
        code_version: "code-str",
        dataset_manifest_id: "dm-str",
      });

    // Missing reservation_id, dataset_manifest_id, window, or invalid window must fail & keep lock RESERVED
    const badCases: Array<[string, Record<string, any>, string]> = [
      ["q-miss-res", { reservation_id: undefined, dataset_manifest_id: "dm-str", start_epoch_ms: 10_000, end_epoch_ms: 20_000 }, "HOLDOUT_RESERVATION_ID_REQUIRED"],
      ["q-miss-dm", { reservation_id: "res-str-1", dataset_manifest_id: undefined, start_epoch_ms: 10_000, end_epoch_ms: 20_000 }, "HOLDOUT_DATASET_MANIFEST_REQUIRED"],
      ["q-miss-win", { reservation_id: "res-str-1", dataset_manifest_id: "dm-str", start_epoch_ms: undefined, end_epoch_ms: undefined }, "HOLDOUT_WINDOW_REQUIRED"],
      ["q-bad-win", { reservation_id: "res-str-1", dataset_manifest_id: "dm-str", start_epoch_ms: 20_000, end_epoch_ms: 10_000 }, "HOLDOUT_INVALID_WINDOW"],
      ["q-bad-dm", { reservation_id: "res-str-1", dataset_manifest_id: "dm-wrong", start_epoch_ms: 10_000, end_epoch_ms: 20_000 }, "HOLDOUT_IDENTITY_MISMATCH"],
      ["q-bad-start", { reservation_id: "res-str-1", dataset_manifest_id: "dm-str", start_epoch_ms: 10_001, end_epoch_ms: 20_000 }, "HOLDOUT_IDENTITY_MISMATCH"],
      ["q-bad-end", { reservation_id: "res-str-1", dataset_manifest_id: "dm-str", start_epoch_ms: 10_000, end_epoch_ms: 20_001 }, "HOLDOUT_IDENTITY_MISMATCH"],
    ];

    for (let i = 0; i < badCases.length; i++) {
      const [qid, overrides, expectedReason] = badCases[i];
      const res = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
        qualification_id: qid,
        attempt_id: `att-str-${i}`,
        strategy_id: "S_STR",
        strategy_version: "1.0",
        parameter_hash: "ph-str",
        experiment_id: "exp-str",
        backtest_config_hash: "cfg-str",
        code_version: "code-str",
        decision: "PASS",
        payload_json: validPayload(qid, `att-str-${i}`),
        evaluated_at_utc: `2026-01-01T00:0${i + 1}:00Z`,
        holdout_key: "hk-strict-1",
        ...overrides,
      });
      expect(res.holdout_conflict).toBe(true);
      expect(res.reason).toBe(expectedReason);
      expect(res.qualification_persisted).toBe(true);
    }

    // Payload missing dataset_manifest_id also fails
    const missPayloadRes = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-miss-payload-dm",
      attempt_id: "att-str-payload",
      strategy_id: "S_STR",
      strategy_version: "1.0",
      parameter_hash: "ph-str",
      experiment_id: "exp-str",
      backtest_config_hash: "cfg-str",
      code_version: "code-str",
      dataset_manifest_id: "dm-str",
      start_epoch_ms: 10_000,
      end_epoch_ms: 20_000,
      decision: "PASS",
      payload_json: JSON.stringify({ qualification_id: "q-miss-payload-dm", strategy_id: "S_STR" }),
      evaluated_at_utc: "2026-01-01T00:09:00Z",
      holdout_key: "hk-strict-1",
      reservation_id: "res-str-1",
    });
    expect(missPayloadRes.holdout_conflict).toBe(true);
    expect(missPayloadRes.reason).toBe("HOLDOUT_PAYLOAD_IDENTITY_MISMATCH");

    // Payload missing attempt_id or mismatched attempt_id must fail atomically & leave lock RESERVED
    const missAttemptPayloadRes = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-miss-payload-att",
      attempt_id: "att-str-miss-att",
      strategy_id: "S_STR",
      strategy_version: "1.0",
      parameter_hash: "ph-str",
      experiment_id: "exp-str",
      backtest_config_hash: "cfg-str",
      code_version: "code-str",
      dataset_manifest_id: "dm-str",
      start_epoch_ms: 10_000,
      end_epoch_ms: 20_000,
      decision: "PASS",
      payload_json: JSON.stringify({
        qualification_id: "q-miss-payload-att",
        strategy_id: "S_STR",
        strategy_version: "1.0",
        parameter_hash: "ph-str",
        backtest_config_hash: "cfg-str",
        code_version: "code-str",
        dataset_manifest_id: "dm-str",
      }),
      evaluated_at_utc: "2026-01-01T00:09:30Z",
      holdout_key: "hk-strict-1",
      reservation_id: "res-str-1",
    });
    expect(missAttemptPayloadRes.holdout_conflict).toBe(true);
    expect(missAttemptPayloadRes.reason).toBe("HOLDOUT_PAYLOAD_IDENTITY_MISMATCH");

    const mismatchAttemptPayloadRes = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-bad-payload-att",
      attempt_id: "att-str-bad-att",
      strategy_id: "S_STR",
      strategy_version: "1.0",
      parameter_hash: "ph-str",
      experiment_id: "exp-str",
      backtest_config_hash: "cfg-str",
      code_version: "code-str",
      dataset_manifest_id: "dm-str",
      start_epoch_ms: 10_000,
      end_epoch_ms: 20_000,
      decision: "PASS",
      payload_json: validPayload("q-bad-payload-att", "att-other"),
      evaluated_at_utc: "2026-01-01T00:09:45Z",
      holdout_key: "hk-strict-1",
      reservation_id: "res-str-1",
    });
    expect(mismatchAttemptPayloadRes.holdout_conflict).toBe(true);
    expect(mismatchAttemptPayloadRes.reason).toBe("HOLDOUT_PAYLOAD_IDENTITY_MISMATCH");

    // Lock is STILL RESERVED, so valid matching qualification succeeds
    const okRes = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-str-ok",
      attempt_id: "att-str-ok",
      strategy_id: "S_STR",
      strategy_version: "1.0",
      parameter_hash: "ph-str",
      experiment_id: "exp-str",
      backtest_config_hash: "cfg-str",
      code_version: "code-str",
      dataset_manifest_id: "dm-str",
      start_epoch_ms: 10_000,
      end_epoch_ms: 20_000,
      decision: "PASS",
      payload_json: validPayload("q-str-ok", "att-str-ok"),
      evaluated_at_utc: "2026-01-01T00:10:00Z",
      holdout_key: "hk-strict-1",
      reservation_id: "res-str-1",
    });
    expect(okRes.ok).toBe(true);
    expect(okRes.holdout_conflict).toBe(false);
  });

  it("paginates >501 legacy consumed_holdouts rows and blocks reuse of old consumed key or interval", async () => {
    const t = convexTest(schema, modules);
    // Insert 505 legacy CONSUMED rows directly into consumed_holdouts (without holdout_active_locks)
    await t.run(async (ctx) => {
      await ctx.db.insert("consumed_holdouts", {
        holdout_key: "hk-legacy-old",
        reservation_id: "res-legacy-old",
        strategy_id: "S_LEG",
        strategy_version: "1.0",
        parameter_hash: "ph-leg",
        dataset_manifest_id: "dm-leg",
        start_epoch_ms: 100_000,
        end_epoch_ms: 105_000,
        embargo_ms: 100,
        state: "CONSUMED",
        consumed_at_utc: "2025-01-01T00:00:00Z",
      });
      for (let i = 0; i < 505; i++) {
        await ctx.db.insert("consumed_holdouts", {
          holdout_key: `hk-legacy-pad-${i}`,
          reservation_id: `res-legacy-pad-${i}`,
          strategy_id: "S_LEG",
          strategy_version: "1.0",
          parameter_hash: "ph-leg",
          dataset_manifest_id: "dm-leg",
          start_epoch_ms: 200_000 + i * 100,
          end_epoch_ms: 200_050 + i * 100,
          embargo_ms: 10,
          state: "CONSUMED",
          consumed_at_utc: "2025-01-02T00:00:00Z",
        });
      }
    });

    // Exact key reuse of the oldest row (>501 rows back) must be rejected
    const keyReuse = await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "hk-legacy-old",
      strategy_id: "S_LEG",
      strategy_version: "1.0",
      parameter_hash: "ph-leg",
      dataset_manifest_id: "dm-leg",
      start_epoch_ms: 900_000,
      end_epoch_ms: 905_000,
      embargo_ms: 100,
      reservation_id: "res-leg-new-1",
      reserved_at_utc: "2026-01-01T00:00:00Z",
    });
    expect(keyReuse.reserved).toBe(false);
    expect(keyReuse.conflict).toBe(true);

    // Overlapping interval against the oldest row (>501 rows back) must be rejected
    const overlapReuse = await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "hk-legacy-overlap-new",
      strategy_id: "S_LEG",
      strategy_version: "1.0",
      parameter_hash: "ph-leg",
      dataset_manifest_id: "dm-leg",
      start_epoch_ms: 102_000,
      end_epoch_ms: 107_000,
      embargo_ms: 100,
      reservation_id: "res-leg-new-2",
      reserved_at_utc: "2026-01-01T00:00:00Z",
    });
    expect(overlapReuse.reserved).toBe(false);
    expect(overlapReuse.conflict).toBe(true);
    expect(overlapReuse.reason).toMatch(/HOLDOUT_WINDOW_OVERLAP/);
  });

  it("persists holdout-conflict FAIL after PASS so deployment fails, and rejects conflicting ID reuse", async () => {
    const t = convexTest(schema, modules);
    await t.mutation(internal.governance.reserveHoldout, {
      holdout_key: "hk-seq-1",
      strategy_id: "S_SEQ",
      strategy_version: "1.0",
      parameter_hash: "ph-seq",
      dataset_manifest_id: "dm-seq",
      start_epoch_ms: 1000,
      end_epoch_ms: 2000,
      embargo_ms: 10,
      reservation_id: "res-seq-1",
      reserved_at_utc: "2026-01-01T00:00:00Z",
    });

    const p1 = JSON.stringify({
      qualification_id: "q-seq-pass",
      attempt_id: "att-seq-1",
      strategy_id: "S_SEQ",
      strategy_version: "1.0",
      parameter_hash: "ph-seq",
      backtest_config_hash: "cfg-seq",
      code_version: "code-seq",
      dataset_manifest_id: "dm-seq",
    });
    const res1 = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-seq-pass",
      attempt_id: "att-seq-1",
      strategy_id: "S_SEQ",
      strategy_version: "1.0",
      parameter_hash: "ph-seq",
      experiment_id: "exp-seq",
      backtest_config_hash: "cfg-seq",
      code_version: "code-seq",
      dataset_manifest_id: "dm-seq",
      start_epoch_ms: 1000,
      end_epoch_ms: 2000,
      decision: "PASS",
      payload_json: p1,
      evaluated_at_utc: "2026-01-01T00:01:00Z",
      holdout_key: "hk-seq-1",
      reservation_id: "res-seq-1",
    });
    expect(res1.ok).toBe(true);

    // Second attempt hits holdout conflict (already consumed): must persist FAIL attempt!
    const p2 = JSON.stringify({
      qualification_id: "q-seq-conflict",
      attempt_id: "att-seq-2",
      strategy_id: "S_SEQ",
      strategy_version: "1.0",
      parameter_hash: "ph-seq",
      backtest_config_hash: "cfg-seq",
      code_version: "code-seq",
      dataset_manifest_id: "dm-seq",
    });
    const res2 = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-seq-conflict",
      attempt_id: "att-seq-2",
      strategy_id: "S_SEQ",
      strategy_version: "1.0",
      parameter_hash: "ph-seq",
      experiment_id: "exp-seq",
      backtest_config_hash: "cfg-seq",
      code_version: "code-seq",
      dataset_manifest_id: "dm-seq",
      start_epoch_ms: 1000,
      end_epoch_ms: 2000,
      decision: "PASS",
      payload_json: p2,
      evaluated_at_utc: "2026-01-02T00:01:00Z",
      holdout_key: "hk-seq-1",
      reservation_id: "res-seq-1",
    });
    expect(res2.holdout_conflict).toBe(true);
    expect(res2.qualification_persisted).toBe(true);
    expect(res2.recorded_decision).toBe("FAIL");

    // Reusing att-seq-1 with a new qualification_id is rejected
    const dupAtt = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-seq-new-id",
      attempt_id: "att-seq-1",
      strategy_id: "S_SEQ",
      strategy_version: "1.0",
      parameter_hash: "ph-seq",
      experiment_id: "exp-seq",
      backtest_config_hash: "cfg-seq",
      code_version: "code-seq",
      decision: "PASS",
      payload_json: p1,
      evaluated_at_utc: "2026-01-02T00:02:00Z",
    });
    expect(dupAtt.reason).toBe("ATTEMPT_ID_CONFLICT");

    // Deployment must fail because the latest attempt for this identity is the holdout-conflict FAIL
    await expect(
      t.mutation(internal.governance.deployStrategyToPaper, {
        deployment_id: "dep-seq-1",
        strategy_id: "S_SEQ",
        strategy_version: "1.0",
        parameter_hash: "ph-seq",
        experiment_id: "exp-seq",
        code_version: "code-seq",
        backtest_config_hash: "cfg-seq",
        operator: "pytest",
        now_utc: "2026-01-02T00:03:00Z",
      })
    ).rejects.toThrow(/deployment rejected/);
  });

  it("enforces canonical FIFO ordering, unique lot_id, and strict order-intent binding in applyFillTransactionally", async () => {
    const t = convexTest(schema, modules);
    const seedIntent = async (id: string, action: "BUY" | "SELL", qty: string, symbol = "AAPL") => {
      await t.mutation(internal.sukoon.upsertOrderIntent, {
        intent_id: id,
        client_order_id: `coid-${id}`,
        idempotency_key: `idem-${id}`,
        broker_order_id: id,
        strategy_id: "S1",
        symbol,
        action,
        quantity: qty,
        filled_quantity: "0",
        filled_avg_price: "0",
        order_type: "LIMIT",
        limit_price: "100",
        environment: "PAPER",
        lifecycle_state: "SUBMITTED",
        payload_json: "{}",
        created_at_utc: "2026-01-01T00:00:00Z",
        updated_at_utc: "2026-01-01T00:00:00Z",
      });
    };
    const mkIntentArg = (id: string, _action: "BUY" | "SELL", qty: string, filledQty: string, _symbol = "AAPL") => ({
      client_order_id: `coid-${id}`,
      broker_order_id: id,
      filled_quantity: filledQty,
      filled_avg_price: "100",
      lifecycle_state: filledQty === qty ? "FILLED" : "PARTIALLY_FILLED",
      payload_json: "{}",
      updated_at_utc: "2026-01-01T00:00:00Z",
    });

    await seedIntent("o-b1", "BUY", "5");
    await seedIntent("o-b2", "BUY", "5");
    await seedIntent("o-s1", "SELL", "7");

    // BUY lot-1 (older) and lot-2 (newer)
    await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "f-1",
      order_id: "o-b1",
      symbol: "AAPL",
      action: "BUY",
      delta_qty: "5",
      incremental_price: "100",
      cumulative_qty: "5",
      cumulative_avg_price: "100",
      fee: "0",
      processed_at_utc: "2026-01-01T00:00:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 3,
      order_intent: mkIntentArg("o-b1", "BUY", "5", "5"),
      portfolio: { initial_cash: "10000", cash: "9500", start_of_day_equity: "10000", peak_equity: "10000", realized_pnl: "0", total_fees: "0", updated_at_utc: "2026-01-01T00:00:00Z" },
      fifo_inserts: [{ lot_id: "lot-1", symbol: "AAPL", remaining_qty: "5", unit_cost: "100", acquired_at_utc: "2026-01-01T00:00:00Z", order_id: "o-b1" }],
      fifo_updates: [],
    });

    // Duplicate lot_id on new BUY fill must fail atomically
    await expect(
      t.mutation(internal.sukoon.applyFillTransactionally, {
        fill_uid: "f-dup-lot",
        order_id: "o-b2",
        symbol: "AAPL",
        action: "BUY",
        delta_qty: "5",
        incremental_price: "100",
        cumulative_qty: "5",
        cumulative_avg_price: "100",
        fee: "0",
        processed_at_utc: "2026-01-02T00:00:00Z",
        fill_payload_json: "{}",
        expected_state_revision: 4,
        order_intent: mkIntentArg("o-b2", "BUY", "5", "5"),
        portfolio: { initial_cash: "10000", cash: "9000", start_of_day_equity: "10000", peak_equity: "10000", realized_pnl: "0", total_fees: "0", updated_at_utc: "2026-01-02T00:00:00Z" },
        fifo_inserts: [{ lot_id: "lot-1", symbol: "AAPL", remaining_qty: "5", unit_cost: "100", acquired_at_utc: "2026-01-02T00:00:00Z", order_id: "o-b2" }],
        fifo_updates: [],
      })
    ).rejects.toThrow(/FIFO_DUPLICATE_LOT_ID/);

    // Valid lot-2 BUY
    await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "f-2",
      order_id: "o-b2",
      symbol: "AAPL",
      action: "BUY",
      delta_qty: "5",
      incremental_price: "100",
      cumulative_qty: "5",
      cumulative_avg_price: "100",
      fee: "0",
      processed_at_utc: "2026-01-02T00:00:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 4,
      order_intent: mkIntentArg("o-b2", "BUY", "5", "5"),
      portfolio: { initial_cash: "10000", cash: "9000", start_of_day_equity: "10000", peak_equity: "10000", realized_pnl: "0", total_fees: "0", updated_at_utc: "2026-01-02T00:00:00Z" },
      fifo_inserts: [{ lot_id: "lot-2", symbol: "AAPL", remaining_qty: "5", unit_cost: "100", acquired_at_utc: "2026-01-02T00:00:00Z", order_id: "o-b2" }],
      fifo_updates: [],
    });

    // Selecting newer lot-2 before older lot-1 must fail with FIFO_ORDER_VIOLATION
    await expect(
      t.mutation(internal.sukoon.applyFillTransactionally, {
        fill_uid: "f-bad-fifo",
        order_id: "o-s1",
        symbol: "AAPL",
        action: "SELL",
        delta_qty: "7",
        incremental_price: "110",
        cumulative_qty: "7",
        cumulative_avg_price: "110",
        fee: "0",
        processed_at_utc: "2026-01-03T00:00:00Z",
        fill_payload_json: "{}",
        expected_state_revision: 5,
        order_intent: mkIntentArg("o-s1", "SELL", "7", "7"),
        portfolio: { initial_cash: "10000", cash: "9770", start_of_day_equity: "10000", peak_equity: "10000", realized_pnl: "70", total_fees: "0", updated_at_utc: "2026-01-03T00:00:00Z" },
        fifo_inserts: [],
        fifo_updates: [
          { lot_id: "lot-2", consumed_qty: "5", expected_remaining_qty: "5" },
          { lot_id: "lot-1", consumed_qty: "2", expected_remaining_qty: "5" },
        ],
      })
    ).rejects.toThrow(/FIFO_ORDER_VIOLATION/);

    // Missing intent, mismatched order_id, symbol, side, and overfill must all fail with zero writes
    await expect(
      t.mutation(internal.sukoon.applyFillTransactionally, {
        fill_uid: "f-miss-oi",
        order_id: "o-s1",
        symbol: "AAPL",
        action: "SELL",
        delta_qty: "7",
        incremental_price: "110",
        cumulative_qty: "7",
        cumulative_avg_price: "110",
        fee: "0",
        processed_at_utc: "2026-01-03T00:00:00Z",
        fill_payload_json: "{}",
        expected_state_revision: 5,
        order_intent: mkIntentArg("o-nonexistent", "SELL", "7", "7"),
        portfolio: { initial_cash: "10000", cash: "9770", start_of_day_equity: "10000", peak_equity: "10000", realized_pnl: "70", total_fees: "0", updated_at_utc: "2026-01-03T00:00:00Z" },
        fifo_inserts: [],
        fifo_updates: [
          { lot_id: "lot-1", consumed_qty: "5", expected_remaining_qty: "5" },
          { lot_id: "lot-2", consumed_qty: "2", expected_remaining_qty: "5" },
        ],
      })
    ).rejects.toThrow(/ORDER_INTENT_MISSING/);

    await expect(
      t.mutation(internal.sukoon.applyFillTransactionally, {
        fill_uid: "f-bad-oid",
        order_id: "o-wrong-broker-id",
        symbol: "AAPL",
        action: "SELL",
        delta_qty: "7",
        incremental_price: "110",
        cumulative_qty: "7",
        cumulative_avg_price: "110",
        fee: "0",
        processed_at_utc: "2026-01-03T00:00:00Z",
        fill_payload_json: "{}",
        expected_state_revision: 5,
        order_intent: mkIntentArg("o-s1", "SELL", "7", "7"),
        portfolio: { initial_cash: "10000", cash: "9770", start_of_day_equity: "10000", peak_equity: "10000", realized_pnl: "70", total_fees: "0", updated_at_utc: "2026-01-03T00:00:00Z" },
        fifo_inserts: [],
        fifo_updates: [
          { lot_id: "lot-1", consumed_qty: "5", expected_remaining_qty: "5" },
          { lot_id: "lot-2", consumed_qty: "2", expected_remaining_qty: "5" },
        ],
      })
    ).rejects.toThrow(/ORDER_INTENT_ORDER_ID_MISMATCH/);

    await expect(
      t.mutation(internal.sukoon.applyFillTransactionally, {
        fill_uid: "f-bad-sym",
        order_id: "o-s1",
        symbol: "MSFT",
        action: "SELL",
        delta_qty: "5",
        incremental_price: "110",
        cumulative_qty: "5",
        cumulative_avg_price: "110",
        fee: "0",
        processed_at_utc: "2026-01-03T00:00:00Z",
        fill_payload_json: "{}",
        expected_state_revision: 5,
        order_intent: mkIntentArg("o-s1", "SELL", "7", "5"),
        portfolio: { initial_cash: "10000", cash: "9550", start_of_day_equity: "10000", peak_equity: "10000", realized_pnl: "0", total_fees: "0", updated_at_utc: "2026-01-03T00:00:00Z" },
        fifo_inserts: [],
        fifo_updates: [],
      })
    ).rejects.toThrow(/ORDER_INTENT_SYMBOL_MISMATCH/);

    await expect(
      t.mutation(internal.sukoon.applyFillTransactionally, {
        fill_uid: "f-bad-side",
        order_id: "o-s1",
        symbol: "AAPL",
        action: "BUY",
        delta_qty: "5",
        incremental_price: "100",
        cumulative_qty: "5",
        cumulative_avg_price: "100",
        fee: "0",
        processed_at_utc: "2026-01-03T00:00:00Z",
        fill_payload_json: "{}",
        expected_state_revision: 5,
        order_intent: mkIntentArg("o-s1", "SELL", "7", "5"),
        portfolio: { initial_cash: "10000", cash: "8500", start_of_day_equity: "10000", peak_equity: "10000", realized_pnl: "0", total_fees: "0", updated_at_utc: "2026-01-03T00:00:00Z" },
        fifo_inserts: [{ lot_id: "lot-side-bad", symbol: "AAPL", remaining_qty: "5", unit_cost: "100", acquired_at_utc: "2026-01-03T00:00:00Z", order_id: "o-s1" }],
        fifo_updates: [],
      })
    ).rejects.toThrow(/ORDER_INTENT_SIDE_MISMATCH/);

    await expect(
      t.mutation(internal.sukoon.applyFillTransactionally, {
        fill_uid: "f-overfill",
        order_id: "o-s1",
        symbol: "AAPL",
        action: "SELL",
        delta_qty: "8",
        incremental_price: "110",
        cumulative_qty: "8",
        cumulative_avg_price: "110",
        fee: "0",
        processed_at_utc: "2026-01-03T00:00:00Z",
        fill_payload_json: "{}",
        expected_state_revision: 5,
        order_intent: mkIntentArg("o-s1", "SELL", "7", "8"),
        portfolio: { initial_cash: "10000", cash: "9880", start_of_day_equity: "10000", peak_equity: "10000", realized_pnl: "80", total_fees: "0", updated_at_utc: "2026-01-03T00:00:00Z" },
        fifo_inserts: [],
        fifo_updates: [
          { lot_id: "lot-1", consumed_qty: "5", expected_remaining_qty: "5" },
          { lot_id: "lot-2", consumed_qty: "3", expected_remaining_qty: "5" },
        ],
      })
    ).rejects.toThrow(/ORDER_INTENT_OVERFILL/);

    // Canonical multi-lot SELL (5 from lot-1, 2 from lot-2) succeeds, and duplicate retry is idempotent
    const sellOk = await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "f-s1-ok",
      order_id: "o-s1",
      symbol: "AAPL",
      action: "SELL",
      delta_qty: "7",
      incremental_price: "110",
      cumulative_qty: "7",
      cumulative_avg_price: "110",
      fee: "0",
      processed_at_utc: "2026-01-03T00:00:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 5,
      order_intent: mkIntentArg("o-s1", "SELL", "7", "7"),
      portfolio: { initial_cash: "10000", cash: "9770", start_of_day_equity: "10000", peak_equity: "10000", realized_pnl: "70", total_fees: "0", updated_at_utc: "2026-01-03T00:00:00Z" },
      fifo_inserts: [],
      fifo_updates: [
        { lot_id: "lot-1", consumed_qty: "5", expected_remaining_qty: "5" },
        { lot_id: "lot-2", consumed_qty: "2", expected_remaining_qty: "5" },
      ],
    });
    expect(sellOk.state_revision).toBe(6);

    const sellDup = await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "f-s1-ok",
      order_id: "o-s1",
      symbol: "AAPL",
      action: "SELL",
      delta_qty: "7",
      incremental_price: "110",
      cumulative_qty: "7",
      cumulative_avg_price: "110",
      fee: "0",
      processed_at_utc: "2026-01-03T00:00:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 6,
      order_intent: mkIntentArg("o-s1", "SELL", "7", "7"),
      portfolio: { initial_cash: "10000", cash: "9770", start_of_day_equity: "10000", peak_equity: "10000", realized_pnl: "70", total_fees: "0", updated_at_utc: "2026-01-03T00:00:00Z" },
      fifo_inserts: [],
      fifo_updates: [],
    });
    expect(sellDup.duplicate).toBe(true);

    const lotsRemaining = await t.query(internal.sukoon.queryLotsPage, { limit: 10, cursor: null });
    expect(lotsRemaining.items).toHaveLength(1);
    expect(lotsRemaining.items[0].lot_id).toBe("lot-2");
    expect(lotsRemaining.items[0].remaining_qty).toBe("3");
  });

  it("binds fill deltas, weighted-average notional, risk-reference equity, and gross realized P&L + fee convention", async () => {
    const t = convexTest(schema, modules);
    await t.mutation(internal.sukoon.upsertOrderIntent, {
      intent_id: "o-part",
      client_order_id: "coid-o-part",
      idempotency_key: "idem-o-part",
      broker_order_id: "o-part",
      strategy_id: "S1",
      symbol: "AAPL",
      action: "BUY",
      quantity: "5",
      filled_quantity: "0",
      filled_avg_price: "0",
      order_type: "LIMIT",
      limit_price: "105",
      environment: "PAPER",
      lifecycle_state: "SUBMITTED",
      payload_json: "{}",
      created_at_utc: "2026-01-01T00:00:00Z",
      updated_at_utc: "2026-01-01T00:00:00Z",
    });
    await t.mutation(internal.sukoon.upsertOrderIntent, {
      intent_id: "o-sell-part",
      client_order_id: "coid-o-sell-part",
      idempotency_key: "idem-o-sell-part",
      broker_order_id: "o-sell-part",
      strategy_id: "S1",
      symbol: "AAPL",
      action: "SELL",
      quantity: "5",
      filled_quantity: "0",
      filled_avg_price: "0",
      order_type: "LIMIT",
      limit_price: "110",
      environment: "PAPER",
      lifecycle_state: "SUBMITTED",
      payload_json: "{}",
      created_at_utc: "2026-01-02T00:00:00Z",
      updated_at_utc: "2026-01-02T00:00:00Z",
    });

    // 1. Initial partial BUY: 2 shares @ 100 with entry fee 1.25 => cash = 10000 - 200 - 1.25 = 9798.75
    await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "fp-1",
      order_id: "o-part",
      symbol: "AAPL",
      action: "BUY",
      delta_qty: "2",
      incremental_price: "100",
      cumulative_qty: "2",
      cumulative_avg_price: "100",
      fee: "1.25",
      processed_at_utc: "2026-01-01T00:00:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 2,
      order_intent: {
        client_order_id: "coid-o-part",
        broker_order_id: "o-part",
        filled_quantity: "2",
        filled_avg_price: "100",
        lifecycle_state: "PARTIALLY_FILLED",
        payload_json: "{}",
        updated_at_utc: "2026-01-01T00:01:00Z",
      },
      portfolio: {
        initial_cash: "10000",
        cash: "9798.75",
        start_of_day_equity: "10000",
        peak_equity: "10000",
        realized_pnl: "0",
        total_fees: "1.25",
        updated_at_utc: "2026-01-01T00:01:00Z",
      },
      fifo_inserts: [
        { lot_id: "lot-p1", symbol: "AAPL", remaining_qty: "2", unit_cost: "100", acquired_at_utc: "2026-01-01T00:01:00Z", order_id: "o-part" },
      ],
      fifo_updates: [],
    });

    // 2. Under-counted delta (cum=5, expected_delta=3, supplied delta=2), over-counted delta (supplied=4),
    // cumulative regression (cum=1), and weighted-average mismatch (avg=120 instead of (2*100+3*105)/5=103) all fail atomically
    for (const [fuid, dQty, cQty, cAvg, errRe] of [
      ["fp-under", "2", "5", "103", /ORDER_INTENT_DELTA_MISMATCH/],
      ["fp-over", "4", "5", "103", /ORDER_INTENT_DELTA_MISMATCH/],
      ["fp-regr", "1", "1", "100", /ORDER_INTENT_CUMULATIVE_REGRESSION/],
      ["fp-wavg", "3", "5", "120", /ORDER_INTENT_AVG_PRICE_NOTIONAL_MISMATCH/],
    ] as const) {
      await expect(
        t.mutation(internal.sukoon.applyFillTransactionally, {
          fill_uid: fuid,
          order_id: "o-part",
          symbol: "AAPL",
          action: "BUY",
          delta_qty: dQty,
          incremental_price: "105",
          cumulative_qty: cQty,
          cumulative_avg_price: cAvg,
          fee: "0",
          processed_at_utc: "2026-01-01T00:02:00Z",
          fill_payload_json: "{}",
          expected_state_revision: 3,
          order_intent: {
            client_order_id: "coid-o-part",
            broker_order_id: "o-part",
            filled_quantity: cQty,
            filled_avg_price: cAvg,
            lifecycle_state: cQty === "5" ? "FILLED" : "PARTIALLY_FILLED",
            payload_json: "{}",
            updated_at_utc: "2026-01-01T00:02:00Z",
          },
          portfolio: {
            initial_cash: "10000",
            cash: String(9798.75 - Number(dQty) * 105),
            start_of_day_equity: "10000",
            peak_equity: "10000",
            realized_pnl: "0",
            total_fees: "1.25",
            updated_at_utc: "2026-01-01T00:02:00Z",
          },
          fifo_inserts: [
            { lot_id: `lot-${fuid}`, symbol: "AAPL", remaining_qty: dQty, unit_cost: "105", acquired_at_utc: "2026-01-01T00:02:00Z", order_id: "o-part" },
          ],
          fifo_updates: [],
        })
      ).rejects.toThrow(errRe);
    }

    // 3. Tampering start_of_day_equity or raising/lowering peak_equity on fill fails closed
    for (const [fuid, sod, peak] of [
      ["fp-tamper-sod", "9000", "10000"],
      ["fp-tamper-peak", "10000", "9500"],
      ["fp-tamper-raise-peak", "10000", "12000"],
    ] as const) {
      await expect(
        t.mutation(internal.sukoon.applyFillTransactionally, {
          fill_uid: fuid,
          order_id: "o-part",
          symbol: "AAPL",
          action: "BUY",
          delta_qty: "3",
          incremental_price: "105",
          cumulative_qty: "5",
          cumulative_avg_price: "103",
          fee: "0",
          processed_at_utc: "2026-01-01T00:02:00Z",
          fill_payload_json: "{}",
          expected_state_revision: 3,
          order_intent: {
            client_order_id: "coid-o-part",
            broker_order_id: "o-part",
            filled_quantity: "5",
            filled_avg_price: "103",
            lifecycle_state: "FILLED",
            payload_json: "{}",
            updated_at_utc: "2026-01-01T00:02:00Z",
          },
          portfolio: {
            initial_cash: "10000",
            cash: "9483.75",
            start_of_day_equity: sod,
            peak_equity: peak,
            realized_pnl: "0",
            total_fees: "1.25",
            updated_at_utc: "2026-01-01T00:02:00Z",
          },
          fifo_inserts: [
            { lot_id: `lot-${fuid}`, symbol: "AAPL", remaining_qty: "3", unit_cost: "105", acquired_at_utc: "2026-01-01T00:02:00Z", order_id: "o-part" },
          ],
          fifo_updates: [],
        })
      ).rejects.toThrow(/RISK_REFERENCE_EQUITY_TAMPERED/);
    }

    // 4. Valid completion BUY: 3 shares @ 105 (avg=103), entry fee 0.75 => cash = 9483, total_fees = 2.00
    await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "fp-2",
      order_id: "o-part",
      symbol: "AAPL",
      action: "BUY",
      delta_qty: "3",
      incremental_price: "105",
      cumulative_qty: "5",
      cumulative_avg_price: "103",
      fee: "0.75",
      processed_at_utc: "2026-01-01T00:02:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 3,
      order_intent: {
        client_order_id: "coid-o-part",
        broker_order_id: "o-part",
        filled_quantity: "5",
        filled_avg_price: "103",
        lifecycle_state: "FILLED",
        payload_json: "{}",
        updated_at_utc: "2026-01-01T00:02:00Z",
      },
      portfolio: {
        initial_cash: "10000",
        cash: "9483",
        start_of_day_equity: "10000",
        peak_equity: "10000",
        realized_pnl: "0",
        total_fees: "2",
        updated_at_utc: "2026-01-01T00:02:00Z",
      },
      fifo_inserts: [
        { lot_id: "lot-p2", symbol: "AAPL", remaining_qty: "3", unit_cost: "105", acquired_at_utc: "2026-01-01T00:02:00Z", order_id: "o-part" },
      ],
      fifo_updates: [],
    });

    // 5. Partial SELL: 3 shares @ 110 with exit fee 1.00 (2 from lot-p1@100 => +20, 1 from lot-p2@105 => +5, gross=+25)
    // cash = 9483 + 330 - 1 = 9812; total_fees = 3; gross realized_pnl = 25
    await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "fp-s1",
      order_id: "o-sell-part",
      symbol: "AAPL",
      action: "SELL",
      delta_qty: "3",
      incremental_price: "110",
      cumulative_qty: "3",
      cumulative_avg_price: "110",
      fee: "1",
      processed_at_utc: "2026-01-02T00:00:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 4,
      order_intent: {
        client_order_id: "coid-o-sell-part",
        broker_order_id: "o-sell-part",
        filled_quantity: "3",
        filled_avg_price: "110",
        lifecycle_state: "PARTIALLY_FILLED",
        payload_json: "{}",
        updated_at_utc: "2026-01-02T00:00:00Z",
      },
      portfolio: {
        initial_cash: "10000",
        cash: "9812",
        start_of_day_equity: "10000",
        peak_equity: "10000",
        realized_pnl: "25",
        total_fees: "3",
        updated_at_utc: "2026-01-02T00:00:00Z",
      },
      fifo_inserts: [],
      fifo_updates: [
        { lot_id: "lot-p1", consumed_qty: "2", expected_remaining_qty: "2" },
        { lot_id: "lot-p2", consumed_qty: "1", expected_remaining_qty: "3" },
      ],
    });

    // 6. Final SELL: 2 shares @ 112 with exit fee 0.50 (2 from lot-p2@105 => +14, gross=25+14=39)
    // cash = 9812 + 224 - 0.50 = 10035.50; total_fees = 3.50; gross realized_pnl = 39; net = 39 - 3.50 = 35.50
    await t.mutation(internal.sukoon.applyFillTransactionally, {
      fill_uid: "fp-s2",
      order_id: "o-sell-part",
      symbol: "AAPL",
      action: "SELL",
      delta_qty: "2",
      incremental_price: "112",
      cumulative_qty: "5",
      cumulative_avg_price: "110.8",
      fee: "0.5",
      processed_at_utc: "2026-01-02T00:01:00Z",
      fill_payload_json: "{}",
      expected_state_revision: 5,
      order_intent: {
        client_order_id: "coid-o-sell-part",
        broker_order_id: "o-sell-part",
        filled_quantity: "5",
        filled_avg_price: "110.8",
        lifecycle_state: "FILLED",
        payload_json: "{}",
        updated_at_utc: "2026-01-02T00:01:00Z",
      },
      portfolio: {
        initial_cash: "10000",
        cash: "10035.5",
        start_of_day_equity: "10000",
        peak_equity: "10000",
        realized_pnl: "39",
        total_fees: "3.5",
        updated_at_utc: "2026-01-02T00:01:00Z",
      },
      fifo_inserts: [],
      fifo_updates: [{ lot_id: "lot-p2", consumed_qty: "2", expected_remaining_qty: "2" }],
    });

    // 6b. Separate MTM mutation derives peak_equity from authoritative cash + open positions + fresh marks
    const mtmRes = await t.mutation(internal.sukoon.updatePeakEquityFromMarkToMarket, {
      marks: [{ symbol: "AAPL", price: "112", quoted_at_utc: "2026-01-02T00:01:30Z", feed: "iex", source_adapter: "alpaca_market_data" }],
      evaluated_at_utc: "2026-01-02T00:02:00Z",
      max_mark_age_seconds: 300,
    });
    expect(mtmRes.derived_equity).toBe("10035.5");
    expect(mtmRes.peak_equity).toBe("10035.5");

    // Forged feed / untrusted source_adapter, stale mark, >300s max age, and duplicate symbol rejected
    await expect(
      t.mutation(internal.sukoon.updatePeakEquityFromMarkToMarket, {
        marks: [{ symbol: "AAPL", price: "120", quoted_at_utc: "2026-01-02T00:01:30Z", feed: "forged_feed", source_adapter: "alpaca_market_data" }],
        evaluated_at_utc: "2026-01-02T00:02:00Z",
        max_mark_age_seconds: 300,
      })
    ).rejects.toThrow(/UNTRUSTED_MARK_FEED/);
    await expect(
      t.mutation(internal.sukoon.updatePeakEquityFromMarkToMarket, {
        marks: [{ symbol: "AAPL", price: "120", quoted_at_utc: "2026-01-02T00:01:30Z", feed: "iex", source_adapter: "ui_request_body" }],
        evaluated_at_utc: "2026-01-02T00:02:00Z",
        max_mark_age_seconds: 300,
      })
    ).rejects.toThrow(/UNTRUSTED_MARK_SOURCE_ADAPTER/);
    await expect(
      t.mutation(internal.sukoon.updatePeakEquityFromMarkToMarket, {
        marks: [{ symbol: "AAPL", price: "120", quoted_at_utc: "2026-01-01T00:00:00Z", feed: "iex", source_adapter: "alpaca_market_data" }],
        evaluated_at_utc: "2026-01-02T00:02:00Z",
        max_mark_age_seconds: 300,
      })
    ).rejects.toThrow(/STALE_OR_FUTURE_MARK/);
    await expect(
      t.mutation(internal.sukoon.updatePeakEquityFromMarkToMarket, {
        marks: [{ symbol: "AAPL", price: "120", quoted_at_utc: "2026-01-02T00:01:00Z", feed: "iex", source_adapter: "alpaca_market_data" }],
        evaluated_at_utc: "2026-01-02T00:02:00Z",
        max_mark_age_seconds: 301,
      })
    ).rejects.toThrow(/INVALID_MAX_MARK_AGE_SECONDS/);
    await expect(
      t.mutation(internal.sukoon.updatePeakEquityFromMarkToMarket, {
        marks: [
          { symbol: "AAPL", price: "112", quoted_at_utc: "2026-01-02T00:01:30Z", feed: "iex", source_adapter: "alpaca_market_data" },
          { symbol: "aapl", price: "113", quoted_at_utc: "2026-01-02T00:01:30Z", feed: "iex", source_adapter: "alpaca_market_data" },
        ],
        evaluated_at_utc: "2026-01-02T00:02:00Z",
        max_mark_age_seconds: 300,
      })
    ).rejects.toThrow(/DUPLICATE_MARK_SYMBOL/);

    // 7. Authoritative daily reset: server-verified calendar sessions, strictly pre-open 09:25:00-09:29:59 ET, DST, audit
    // Missing calendar entry fails closed
    await expect(
      t.run((ctx) =>
        executeResetDailyEquityBaseline(ctx, { marks: [], operator: "cron" }, Date.parse("2026-01-05T14:29:00Z"))
      )
    ).rejects.toThrow(/DAILY_RESET_CALENDAR_UNAVAILABLE/);

    // Reject untrusted local calendar source, invalid date, and invalid session times
    await expect(
      t.mutation(internal.sukoon.syncTradingCalendarSessions, {
        sessions: [{ date_et: "2026-01-05", is_open: true, open_et: "09:30", close_et: "16:00", source: "us_market_calendar_authoritative", verified_at_utc: "2026-01-05T14:28:00Z" }],
      })
    ).rejects.toThrow(/UNTRUSTED_CALENDAR_SOURCE/);
    await expect(
      t.mutation(internal.sukoon.syncTradingCalendarSessions, {
        sessions: [{ date_et: "2026-02-30", is_open: true, open_et: "09:30", close_et: "16:00", source: "alpaca_v2_calendar", verified_at_utc: "2026-02-28T14:28:00Z" }],
      })
    ).rejects.toThrow(/INVALID_CALENDAR_DATE_ET/);
    await expect(
      t.mutation(internal.sukoon.syncTradingCalendarSessions, {
        sessions: [{ date_et: "2026-01-05", is_open: true, open_et: "16:00", close_et: "09:30", source: "alpaca_v2_calendar", verified_at_utc: "2026-01-05T14:28:00Z" }],
      })
    ).rejects.toThrow(/INVALID_CALENDAR_SESSION_TIMES/);

    // Sync authoritative calendar sessions (within 300s freshness of resetMs, including early close 09:30-13:00)
    await t.mutation(internal.sukoon.syncTradingCalendarSessions, {
      sessions: [
        { date_et: "2026-01-01", is_open: false, source: "alpaca_v2_calendar", verified_at_utc: "2026-01-01T14:27:00Z" },
        { date_et: "2026-01-02", is_open: false, source: "alpaca_v2_calendar", verified_at_utc: "2026-01-02T14:27:00Z" }, // exceptional closure
        { date_et: "2026-01-05", is_open: true, open_et: "09:30", close_et: "16:00", source: "alpaca_v2_calendar", verified_at_utc: "2026-01-05T14:28:00Z" },
        { date_et: "2026-01-06", is_open: true, open_et: "09:30", close_et: "16:00", source: "alpaca_v2_calendar", verified_at_utc: "2026-01-06T14:20:00Z" }, // stale (>300s)
        { date_et: "2026-03-09", is_open: true, open_et: "09:30", close_et: "13:00", source: "alpaca_v2_calendar", verified_at_utc: "2026-03-09T13:28:00Z" }, // early close
      ],
    });

    // Weekend (Saturday 2026-01-03 09:28 EST), holiday (2026-01-01), and exceptional closure (2026-01-02) rejected
    await expect(
      t.run((ctx) =>
        executeResetDailyEquityBaseline(ctx, { marks: [], operator: "cron" }, Date.parse("2026-01-03T14:28:00Z"))
      )
    ).rejects.toThrow(/DAILY_RESET_NON_TRADING_DAY/);
    await expect(
      t.run((ctx) =>
        executeResetDailyEquityBaseline(ctx, { marks: [], operator: "cron" }, Date.parse("2026-01-01T14:28:00Z"))
      )
    ).rejects.toThrow(/DAILY_RESET_NON_TRADING_DAY/);
    await expect(
      t.run((ctx) =>
        executeResetDailyEquityBaseline(ctx, { marks: [], operator: "cron" }, Date.parse("2026-01-02T14:28:00Z"))
      )
    ).rejects.toThrow(/DAILY_RESET_NON_TRADING_DAY/);

    // Stale calendar verification rejected
    await expect(
      t.run((ctx) =>
        executeResetDailyEquityBaseline(ctx, { marks: [], operator: "cron" }, Date.parse("2026-01-06T14:28:00Z"))
      )
    ).rejects.toThrow(/DAILY_RESET_CALENDAR_STALE/);

    // Outside pre-open window: 09:24:59 EST and 09:30:00 EST (post-open) and 12:00 EST rejected even with fresh calendar
    for (const iso of ["2026-01-05T14:24:59Z", "2026-01-05T14:30:00Z", "2026-01-05T17:00:00Z"]) {
      await t.mutation(internal.sukoon.syncTradingCalendarSessions, {
        sessions: [{ date_et: "2026-01-05", is_open: true, open_et: "09:30", close_et: "16:00", source: "alpaca_v2_calendar", verified_at_utc: iso }],
      });
      await expect(
        t.run((ctx) => executeResetDailyEquityBaseline(ctx, { marks: [], operator: "cron" }, Date.parse(iso)))
      ).rejects.toThrow(/DAILY_RESET_OUTSIDE_SESSION_WINDOW/);
    }
    await t.mutation(internal.sukoon.syncTradingCalendarSessions, {
      sessions: [{ date_et: "2026-01-05", is_open: true, open_et: "09:30", close_et: "16:00", source: "alpaca_v2_calendar", verified_at_utc: "2026-01-05T14:28:00Z" }],
    });

    // Valid pre-open boundary (Monday 2026-01-05 09:29:59 EST = 14:29:59 UTC) succeeds & records audit
    const rst = await t.run((ctx) =>
      executeResetDailyEquityBaseline(ctx, { marks: [], operator: "cron" }, Date.parse("2026-01-05T14:29:59Z"))
    );
    expect(rst.trading_date_et).toBe("2026-01-05");
    expect(rst.start_of_day_equity).toBe("10035.5");
    expect(rst.peak_equity).toBe("10035.5");

    // Duplicate same-day reset rejected
    await expect(
      t.run((ctx) =>
        executeResetDailyEquityBaseline(ctx, { marks: [], operator: "cron" }, Date.parse("2026-01-05T14:29:59Z"))
      )
    ).rejects.toThrow(/DAILY_RESET_ALREADY_APPLIED_OR_BACKWARD/);

    // DST spring-forward pre-open boundary (Monday 2026-03-09 09:29:59 EDT = 13:29:59 UTC) succeeds
    const rstDst = await t.run((ctx) =>
      executeResetDailyEquityBaseline(ctx, { marks: [], operator: "cron" }, Date.parse("2026-03-09T13:29:59Z"))
    );
    expect(rstDst.trading_date_et).toBe("2026-03-09");
    expect(rstDst.start_of_day_equity).toBe("10035.5");

    // Verify append-only daily_reset_audit rows were written
    const auditCount = await t.run(async (ctx) => (await ctx.db.query("daily_reset_audit").collect()).length);
    expect(auditCount).toBe(2);

    // 8. Durable broker orphan reconciliation invariants & idempotent retry preserving reconciled_at_utc
    await expect(
      t.mutation(internal.sukoon.recordBrokerOrphanReconciliation, {
        reconciliation_id: "orphan-bad-1",
        broker_order_id: "ord-bad-1",
        symbol: "AAPL",
        side: "BUY",
        requested_qty: "1",
        filled_qty: "1",
        filled_avg_price: "190",
        broker_status: "CANCELED",
        account_id: "paper-acct-1",
        source_response_hash: "h1",
        resolution_status: "TERMINAL_ZERO_FILL_RESOLVED",
        operator: "AUTHENTICATED_OPERATOR",
        reconciled_at_utc: "2026-01-03T15:05:00Z",
      })
    ).rejects.toThrow(/INVALID_ORPHAN_RESOLUTION_STATE/);

    const orp1 = await t.mutation(internal.sukoon.recordBrokerOrphanReconciliation, {
      reconciliation_id: "orphan-test-1",
      broker_order_id: "c275680c-b70a-4077-bf06-92cad3164d65",
      client_order_id: "suk-5c7127f50e65869b75fee5d0",
      symbol: "AAPL",
      side: "BUY",
      requested_qty: "1",
      filled_qty: "0",
      broker_status: "CANCELED",
      account_id: "paper-acct-1",
      source_response_hash: "abc123",
      resolution_status: "TERMINAL_ZERO_FILL_RESOLVED",
      operator: "AUTHENTICATED_OPERATOR",
      reconciled_at_utc: "2026-01-03T15:05:00Z",
    });
    expect(orp1.idempotent_retry).toBe(false);
    // Retry with later wall-clock reconciled_at_utc succeeds idempotently and preserves original timestamp
    const orpRetry = await t.mutation(internal.sukoon.recordBrokerOrphanReconciliation, {
      reconciliation_id: "orphan-test-1",
      broker_order_id: "c275680c-b70a-4077-bf06-92cad3164d65",
      client_order_id: "suk-5c7127f50e65869b75fee5d0",
      symbol: "AAPL",
      side: "BUY",
      requested_qty: "1",
      filled_qty: "0",
      broker_status: "CANCELED",
      account_id: "paper-acct-1",
      source_response_hash: "abc123",
      resolution_status: "TERMINAL_ZERO_FILL_RESOLVED",
      operator: "AUTHENTICATED_OPERATOR",
      reconciled_at_utc: "2026-01-03T15:10:00Z",
    });
    expect(orpRetry.idempotent_retry).toBe(true);
    expect(orpRetry.reconciled_at_utc).toBe("2026-01-03T15:05:00Z");
    await expect(
      t.mutation(internal.sukoon.recordBrokerOrphanReconciliation, {
        reconciliation_id: "orphan-test-1",
        broker_order_id: "c275680c-b70a-4077-bf06-92cad3164d65",
        client_order_id: "suk-5c7127f50e65869b75fee5d0",
        symbol: "AAPL",
        side: "BUY",
        requested_qty: "1",
        filled_qty: "0",
        broker_status: "CANCELED",
        account_id: "paper-acct-1",
        source_response_hash: "abc123",
        resolution_status: "TERMINAL_ZERO_FILL_RESOLVED",
        operator: "OTHER_OPERATOR",
        reconciled_at_utc: "2026-01-03T15:05:00Z",
      })
    ).rejects.toThrow(/ORPHAN_RECONCILIATION_ID_CONFLICT/);
    const orpList = await t.query(internal.sukoon.listBrokerOrphanReconciliations, {
      broker_order_id: "c275680c-b70a-4077-bf06-92cad3164d65",
    });
    expect(orpList).toHaveLength(1);

    // 9. Paginated orphan list covers >100 rows cleanly
    for (let i = 0; i < 110; i++) {
      await t.mutation(internal.sukoon.recordBrokerOrphanReconciliation, {
        reconciliation_id: `orphan-bulk-${i}`,
        broker_order_id: `ord-bulk-${i}`,
        symbol: "AAPL",
        side: "BUY",
        requested_qty: "1",
        filled_qty: "0",
        broker_status: i === 105 ? "NEW" : "CANCELED",
        account_id: "paper-acct-1",
        source_response_hash: `h-${i}`,
        resolution_status: i === 105 ? "ACTIVE_OPEN_BLOCKED" : "TERMINAL_ZERO_FILL_RESOLVED",
        operator: "AUTHENTICATED_OPERATOR",
        reconciled_at_utc: `2026-01-04T00:${String(Math.floor(i / 60)).padStart(2, "0")}:${String(i % 60).padStart(2, "0")}Z`,
      });
    }
    const allItems: any[] = [];
    let pCursor: string | null = null;
    while (true) {
      const p: any = await t.query(internal.sukoon.listBrokerOrphanReconciliationsPage, {
        cursor: pCursor,
        num_items: 50,
      });
      allItems.push(...p.items);
      if (p.is_done) break;
      pCursor = p.continue_cursor;
    }
    expect(allItems.length).toBe(111);
    expect(allItems.some((r) => r.broker_order_id === "ord-bulk-105" && r.resolution_status === "ACTIVE_OPEN_BLOCKED")).toBe(true);
    const revState = await t.query(internal.sukoon.getOrphanReconciliationRevision, {});
    expect(revState.revision).toBe(111);

    // 10. Durable autonomous monitor state, revision conflict, append-only events, and scan diagnostics
    expect(await t.query(internal.sukoon.getAutonomousMonitorState, {})).toBeNull();
    const monRun = await t.mutation(internal.sukoon.setAutonomousMonitorState, {
      target_state: "RUNNING",
      operator: "op-1",
      reason: "Operator resumed research/paper monitor",
      updated_at_utc: "2026-01-05T14:25:00Z",
    });
    expect(monRun.state).toBe("RUNNING");
    expect(monRun.revision).toBe(1);
    await expect(
      t.mutation(internal.sukoon.setAutonomousMonitorState, {
        target_state: "PAUSED",
        operator: "op-1",
        reason: "Stale rev",
        updated_at_utc: "2026-01-05T14:26:00Z",
        expected_revision: 0,
      })
    ).rejects.toThrow(/MONITOR_REVISION_CONFLICT/);
    const monPaused = await t.mutation(internal.sukoon.setAutonomousMonitorState, {
      target_state: "PAUSED",
      operator: "op-1",
      reason: "Operator paused monitor",
      updated_at_utc: "2026-01-05T14:26:00Z",
      expected_revision: 1,
    });
    expect(monPaused.state).toBe("PAUSED");
    expect(monPaused.revision).toBe(2);
    // Idempotent PAUSED -> PAUSED does not bump revision or append duplicate event
    const monPausedIdem = await t.mutation(internal.sukoon.setAutonomousMonitorState, {
      target_state: "PAUSED",
      operator: "op-1",
      reason: "Duplicate pause",
      updated_at_utc: "2026-01-05T14:26:30Z",
    });
    expect(monPausedIdem.revision).toBe(2);
    const monEvents = await t.query(internal.sukoon.listAutonomousMonitorEvents, { limit: 10 });
    expect(monEvents).toHaveLength(2);

    // Bounded retention cleanup: keep_recent=2 keeps newest 2 and prunes older 1
    for (const [cid, ended] of [
      ["scan-test-1", "2026-01-05T14:30:01Z"],
      ["scan-test-2", "2026-01-05T14:31:01Z"],
      ["scan-test-3", "2026-01-05T14:32:01Z"],
    ]) {
      await t.mutation(internal.sukoon.recordScanCycleDiagnostic, {
        cycle_id: cid,
        build_sha: "9d3face",
        started_at_utc: ended,
        ended_at_utc: ended,
        monitor_state: "RUNNING",
        market_phase: "REGULAR_MARKET_OPEN",
        execution_ready: false,
        verified_paper_deployments_count: 0,
        symbols_considered: ["AAPL", "SPY"],
        outcome_counts_json: JSON.stringify({ NO_VERIFIED_PAPER_DEPLOYMENT: 1 }),
        outcomes_json: JSON.stringify([{ reason_code: "NO_VERIFIED_PAPER_DEPLOYMENT" }]),
        keep_recent: 2,
      });
    }
    const diagDup = await t.mutation(internal.sukoon.recordScanCycleDiagnostic, {
      cycle_id: "scan-test-3",
      build_sha: "9d3face",
      started_at_utc: "2026-01-05T14:32:01Z",
      ended_at_utc: "2026-01-05T14:32:01Z",
      monitor_state: "RUNNING",
      market_phase: "REGULAR_MARKET_OPEN",
      execution_ready: false,
      verified_paper_deployments_count: 0,
      symbols_considered: ["AAPL", "SPY"],
      outcome_counts_json: JSON.stringify({ NO_VERIFIED_PAPER_DEPLOYMENT: 1 }),
      outcomes_json: JSON.stringify([{ reason_code: "NO_VERIFIED_PAPER_DEPLOYMENT" }]),
      keep_recent: 2,
    });
    expect(diagDup.duplicate).toBe(true);
    const diagList = await t.query(internal.sukoon.listScanCycleDiagnostics, { limit: 5 });
    expect(diagList).toHaveLength(2);
    expect(diagList.map((d: any) => d.cycle_id)).toEqual(["scan-test-3", "scan-test-2"]);
  });
});
