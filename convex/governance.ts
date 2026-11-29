import { mutation, query } from "./_generated/server";
import { v } from "convex/values";

export const upsertStrategyLifecycle = mutation({
  args: {
    strategy_id: v.string(),
    lifecycle: v.string(),
    payload_json: v.string(),
    updated_at_utc: v.string(),
  },
  handler: async (ctx, args) => {
    const existing = await ctx.db
      .query("strategy_lifecycle_state")
      .withIndex("by_strategy_id", (q) => q.eq("strategy_id", args.strategy_id))
      .first();
    if (existing) {
      await ctx.db.patch(existing._id, args);
    } else {
      await ctx.db.insert("strategy_lifecycle_state", args);
    }
    return { ok: true };
  },
});

export const listStrategyLifecycles = query({
  args: {},
  handler: async (ctx) => {
    return await ctx.db.query("strategy_lifecycle_state").collect();
  },
});

export const saveQualificationAndConsumeHoldout = mutation({
  args: {
    qualification_id: v.string(),
    strategy_id: v.string(),
    strategy_version: v.string(),
    parameter_hash: v.string(),
    experiment_id: v.string(),
    backtest_config_hash: v.string(),
    code_version: v.string(),
    decision: v.string(),
    payload_json: v.string(),
    evaluated_at_utc: v.string(),
    attempt_id: v.string(),
    holdout_key: v.optional(v.string()),
  },
  handler: async (ctx, args) => {
    let holdoutConflict = false;
    if (args.holdout_key) {
      const ch = await ctx.db
        .query("consumed_holdouts")
        .withIndex("by_holdout_key", (q) => q.eq("holdout_key", args.holdout_key!))
        .first();
      if (ch) {
        holdoutConflict = true;
      } else {
        await ctx.db.insert("consumed_holdouts", {
          holdout_key: args.holdout_key,
          strategy_id: args.strategy_id,
          strategy_version: args.strategy_version,
          parameter_hash: args.parameter_hash,
          consumed_at_utc: args.evaluated_at_utc,
        });
      }
    }
    const qRow = await ctx.db
      .query("qualification_records")
      .withIndex("by_qualification_id", (q) => q.eq("qualification_id", args.qualification_id))
      .first();
    const qualDoc = {
      qualification_id: args.qualification_id,
      strategy_id: args.strategy_id,
      strategy_version: args.strategy_version,
      parameter_hash: args.parameter_hash,
      experiment_id: args.experiment_id,
      backtest_config_hash: args.backtest_config_hash,
      code_version: args.code_version,
      decision: holdoutConflict ? "FAIL" : args.decision,
      payload_json: args.payload_json,
      evaluated_at_utc: args.evaluated_at_utc,
    };
    if (qRow) {
      await ctx.db.patch(qRow._id, qualDoc);
    } else {
      await ctx.db.insert("qualification_records", qualDoc);
    }
    await ctx.db.insert("evaluation_attempts", {
      attempt_id: args.attempt_id,
      experiment_id: args.experiment_id,
      strategy_id: args.strategy_id,
      strategy_version: args.strategy_version,
      outcome: holdoutConflict ? "FAIL" : args.decision,
      payload_json: args.payload_json,
      created_at_utc: args.evaluated_at_utc,
    });
    return { ok: true, holdout_conflict: holdoutConflict };
  },
});

export const getActiveDeployments = query({
  args: {},
  handler: async (ctx) => {
    return await ctx.db
      .query("strategy_deployments")
      .withIndex("by_state", (q) => q.eq("state", "PAPER_ACTIVE"))
      .collect();
  },
});

export const deployStrategyToPaper = mutation({
  args: {
    deployment_id: v.string(),
    strategy_id: v.string(),
    strategy_version: v.string(),
    parameter_hash: v.string(),
    experiment_id: v.string(),
    code_version: v.string(),
    operator: v.string(),
    now_utc: v.string(),
  },
  handler: async (ctx, args) => {
    const quals = await ctx.db
      .query("qualification_records")
      .withIndex("by_strategy_id", (q) => q.eq("strategy_id", args.strategy_id))
      .collect();
    const latestQual = quals
      .filter((q) => q.decision === "PASS")
      .sort((a, b) => b.evaluated_at_utc.localeCompare(a.evaluated_at_utc))[0];
    if (!latestQual) {
      throw new Error(`No passing qualification record for ${args.strategy_id}`);
    }
    if (
      latestQual.strategy_version !== args.strategy_version ||
      latestQual.parameter_hash !== args.parameter_hash ||
      latestQual.experiment_id !== args.experiment_id ||
      latestQual.code_version !== args.code_version
    ) {
      throw new Error("Deployment verification failed against qualification_records");
    }

    const active = await ctx.db
      .query("strategy_deployments")
      .withIndex("by_strategy_state", (q) =>
        q.eq("strategy_id", args.strategy_id).eq("state", "PAPER_ACTIVE")
      )
      .collect();
    for (const dep of active) {
      await ctx.db.patch(dep._id, {
        state: "REPLACED",
        deactivated_at_utc: args.now_utc,
        deactivation_reason: "Superseded by new verified deployment",
      });
    }

    const stratRow = await ctx.db
      .query("strategy_lifecycle_state")
      .withIndex("by_strategy_id", (q) => q.eq("strategy_id", args.strategy_id))
      .first();
    const payloadJson = stratRow ? stratRow.payload_json : "{}";

    await ctx.db.insert("strategy_deployments", {
      deployment_id: args.deployment_id,
      strategy_id: args.strategy_id,
      strategy_version: args.strategy_version,
      parameter_hash: args.parameter_hash,
      qualification_id: latestQual.qualification_id,
      experiment_id: args.experiment_id,
      code_version: args.code_version,
      state: "PAPER_ACTIVE",
      deployed_by: args.operator,
      deployed_at_utc: args.now_utc,
      payload_json: payloadJson,
    });
    return {
      deployment_id: args.deployment_id,
      qualification_id: latestQual.qualification_id,
      state: "PAPER_ACTIVE",
    };
  },
});

export const deactivateDeployments = mutation({
  args: {
    reason: v.string(),
    new_state: v.string(),
    strategy_id: v.optional(v.string()),
    now_utc: v.string(),
  },
  handler: async (ctx, args) => {
    const active = await ctx.db
      .query("strategy_deployments")
      .withIndex("by_state", (q) => q.eq("state", "PAPER_ACTIVE"))
      .collect();
    let count = 0;
    for (const dep of active) {
      if (!args.strategy_id || dep.strategy_id === args.strategy_id) {
        await ctx.db.patch(dep._id, {
          state: args.new_state,
          deactivated_at_utc: args.now_utc,
          deactivation_reason: args.reason,
        });
        count += 1;
      }
    }
    return { deactivated: count };
  },
});

export const saveDatasetManifest = mutation({
  args: {
    manifest_id: v.string(),
    strategy_id: v.string(),
    timeframe: v.string(),
    source_feed: v.string(),
    adjustment: v.string(),
    data_hash: v.string(),
    benchmark_hash: v.string(),
    payload_json: v.string(),
    created_at_utc: v.string(),
  },
  handler: async (ctx, args) => {
    const existing = await ctx.db
      .query("dataset_manifests")
      .withIndex("by_manifest_id", (q) => q.eq("manifest_id", args.manifest_id))
      .first();
    if (!existing) {
      await ctx.db.insert("dataset_manifests", args);
    }
    return { ok: true };
  },
});

export const saveDatasetSnapshot = mutation({
  args: {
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
  },
  handler: async (ctx, args) => {
    const existing = await ctx.db
      .query("dataset_snapshots")
      .withIndex("by_snapshot_id", (q) => q.eq("snapshot_id", args.snapshot_id))
      .first();
    if (!existing) {
      await ctx.db.insert("dataset_snapshots", args);
    }
    return { ok: true };
  },
});

export const getDatasetSnapshotsForManifest = query({
  args: { manifest_id: v.string() },
  handler: async (ctx, args) => {
    return await ctx.db
      .query("dataset_snapshots")
      .withIndex("by_manifest_id", (q) => q.eq("manifest_id", args.manifest_id))
      .collect();
  },
});

export const recordIntegrityCheck = mutation({
  args: {
    check_id: v.string(),
    intact: v.boolean(),
    details_json: v.string(),
    verified_at_utc: v.string(),
  },
  handler: async (ctx, args) => {
    await ctx.db.insert("integrity_checks", args);
    return { ok: true };
  },
});

export const verifyIntegritySnapshot = query({
  args: {},
  handler: async (ctx) => {
    const events = await ctx.db.query("event_ledger").collect();
    const activeDeps = await ctx.db
      .query("strategy_deployments")
      .withIndex("by_state", (q) => q.eq("state", "PAPER_ACTIVE"))
      .collect();
    const fills = await ctx.db.query("fill_events").collect();
    const orders = await ctx.db.query("order_intents").collect();
    const portfolio = await ctx.db
      .query("portfolio_state")
      .withIndex("by_account_key", (q) => q.eq("account_key", "primary"))
      .first();
    return { events, activeDeps, fills, orders, portfolio };
  },
});

// Save one or more strategy specialist reviews (append-only).
export const saveStrategyReviews = mutation({
  args: {
    reviews: v.array(
      v.object({
        review_id: v.string(),
        strategy_id: v.string(),
        specialist_id: v.string(),
        verdict: v.string(),
        confidence: v.number(),
        payload_json: v.string(),
        created_at_utc: v.string(),
      })
    ),
  },
  handler: async (ctx, args) => {
    for (const rv of args.reviews) {
      const existing = await ctx.db
        .query("strategy_reviews")
        .withIndex("by_review_id", (q) => q.eq("review_id", rv.review_id))
        .first();
      if (!existing) {
        await ctx.db.insert("strategy_reviews", rv);
      }
    }
    return { ok: true, saved: args.reviews.length };
  },
});

// Fetch the latest PASS qualification for a strategy/version/param_hash triple (for deploy verification).
export const getQualificationForDeploy = query({
  args: {
    strategy_id: v.string(),
    strategy_version: v.string(),
    parameter_hash: v.string(),
  },
  handler: async (ctx, args) => {
    const rows = await ctx.db
      .query("qualification_records")
      .withIndex("by_strategy_id", (q) => q.eq("strategy_id", args.strategy_id))
      .collect();
    const passing = rows
      .filter(
        (r) =>
          r.decision === "PASS" &&
          r.strategy_version === args.strategy_version &&
          r.parameter_hash === args.parameter_hash
      )
      .sort((a, b) => b.evaluated_at_utc.localeCompare(a.evaluated_at_utc));
    return passing[0] ?? null;
  },
});

export const getQualificationAndLifecycle = query({
  args: {
    qualification_id: v.string(),
    strategy_id: v.string(),
  },
  handler: async (ctx, args) => {
    const qual = await ctx.db
      .query("qualification_records")
      .withIndex("by_qualification_id", (q) => q.eq("qualification_id", args.qualification_id))
      .first();
    const lifecycle = await ctx.db
      .query("strategy_lifecycle_state")
      .withIndex("by_strategy_id", (q) => q.eq("strategy_id", args.strategy_id))
      .first();
    return { qual: qual ?? null, lifecycle: lifecycle ?? null };
  },
});
