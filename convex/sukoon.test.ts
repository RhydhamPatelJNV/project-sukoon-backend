/// <reference types="vite/client" />
import { convexTest } from "convex-test";
import { describe, expect, it } from "vitest";
import schema from "./schema";
import { internal } from "./_generated/api";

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
});
