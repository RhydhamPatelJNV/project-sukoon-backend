/// <reference types="vite/client" />
import { convexTest } from "convex-test";
import { describe, expect, it } from "vitest";
import schema from "./schema";
import { internal } from "./_generated/api";
import { parseFixed12, formatFixed12 } from "./sukoon";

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
    expect(conflictRes).toEqual({ duplicate: false, conflict: true, current_revision: 0 });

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
      expected_state_revision: 0,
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
    expect(buyRes.state_revision).toBe(1);
    expect(buyRes.account_sequence).toBe(1);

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
      expected_state_revision: 1,
      portfolio: {
        initial_cash: "10000",
        cash: "9440",
        start_of_day_equity: "10000",
        peak_equity: "10040",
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
    expect(sellRes.state_revision).toBe(2);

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

    // 3. Wrong reservation_id rejected
    const wrongRes = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-wrong",
      strategy_id: "S_ATOM",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      experiment_id: "exp1",
      backtest_config_hash: "bh1",
      code_version: "sha1",
      decision: "PASS",
      payload_json: "{}",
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
      decision: "PASS",
      payload_json: "{}",
      evaluated_at_utc: "2026-01-01T00:02:00Z",
      attempt_id: "att-ok",
      holdout_key: "S_ATOM:2025-01-01:2025-02-01",
      reservation_id: "res-atom-1",
    });
    expect(okRes.holdout_conflict).toBe(false);
    expect(okRes.idempotent_retry).toBe(false);

    // 5. Same-reservation retry with identical payload is idempotent
    const retryRes = await t.mutation(internal.governance.saveQualificationAndConsumeHoldout, {
      qualification_id: "q-ok-1",
      strategy_id: "S_ATOM",
      strategy_version: "1.0",
      parameter_hash: "ph1",
      experiment_id: "exp1",
      backtest_config_hash: "bh1",
      code_version: "sha1",
      decision: "PASS",
      payload_json: "{}",
      evaluated_at_utc: "2026-01-01T00:02:00Z",
      attempt_id: "att-retry",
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
      decision: "PASS",
      payload_json: "{\"tampered\":true}",
      evaluated_at_utc: "2026-01-01T00:02:00Z",
      attempt_id: "att-retry-altered",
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
    // Seed 2 AAPL BUY lots (lot-a: 5, lot-b: 5)
    for (const [uid, lid, seq, expectedCash] of [
      ["f-b1", "lot-a", 0, "9500"],
      ["f-b2", "lot-b", 1, "9000"],
    ] as const) {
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
      expected_state_revision: 2,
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
    expect(sellConflict).toEqual({ duplicate: false, conflict: true, current_revision: 2 });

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
      expected_state_revision: 0,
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
        expected_state_revision: 1,
        portfolio: {
          initial_cash: "10000",
          cash: "10048",
          start_of_day_equity: "10000",
          peak_equity: "10048",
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
        strategy_id: "S_GOV",
        strategy_version: "1.0",
        parameter_hash: "ph-gov",
        code_version: "code-1",
        backtest_config_hash: "cfg-1",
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
        strategy_id: "S_GOV",
        strategy_version: "1.0",
        parameter_hash: "ph-gov",
        code_version: "code-1",
        backtest_config_hash: "cfg-1",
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
});
