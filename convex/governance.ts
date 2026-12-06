import { internalMutation, internalQuery } from "./_generated/server";
import { v } from "convex/values";

const HOLDOUT_HISTORY_LIMIT = 500;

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

export const reserveHoldout = internalMutation({
  args: {
    holdout_key: v.string(),
    reservation_id: v.string(),
    strategy_id: v.string(),
    strategy_version: v.string(),
    parameter_hash: v.string(),
    dataset_manifest_id: v.string(),
    start_epoch_ms: v.number(),
    end_epoch_ms: v.number(),
    embargo_ms: v.number(),
    reserved_at_utc: v.string(),
  },
  handler: async (ctx, args) => {
    if (args.end_epoch_ms <= args.start_epoch_ms) {
      throw new Error("Invalid holdout window: end_epoch_ms must be > start_epoch_ms");
    }
    if (args.embargo_ms < 0) {
      throw new Error("Invalid holdout embargo_ms: must be >= 0");
    }

    const existingLock = await ctx.db
      .query("holdout_active_locks")
      .withIndex("by_holdout_key", (q) => q.eq("holdout_key", args.holdout_key))
      .first();
    if (existingLock) {
      if (existingLock.state === "RESERVED" && existingLock.reservation_id === args.reservation_id) {
        return {
          reserved: true,
          conflict: false,
          reservation_id: args.reservation_id,
          idempotent_retry: true,
        };
      }
      return { reserved: false, conflict: true, reason: "HOLD_OUT_KEY_ALREADY_CONSUMED" };
    }

    // Paginate ALL active holdout locks for this strategy (no bounded .take() truncation)
    let lockCursor: string | null = null;
    while (true) {
      const lockPage: any = await ctx.db
        .query("holdout_active_locks")
        .withIndex("by_strategy_start", (q) => q.eq("strategy_id", args.strategy_id))
        .order("asc")
        .paginate({ numItems: 200, cursor: lockCursor });
      for (const row of lockPage.page) {
        const existingEmbargo = row.embargo_ms ?? 0;
        const overlaps =
          row.start_epoch_ms <= args.end_epoch_ms + args.embargo_ms &&
          args.start_epoch_ms <= row.end_epoch_ms + existingEmbargo;
        if (overlaps) {
          return {
            reserved: false,
            conflict: true,
            reason: `HOLDOUT_WINDOW_OVERLAP: overlaps existing holdout ${row.holdout_key}`,
          };
        }
      }
      if (lockPage.isDone) break;
      lockCursor = lockPage.continueCursor;
    }

    // Paginate ALL legacy/audit consumed_holdouts rows for this strategy (no bounded .take() truncation)
    const legacyRows: any[] = [];
    const abortedReservationIds = new Set<string>();
    let legacyCursor: string | null = null;
    while (true) {
      const legacyPage: any = await ctx.db
        .query("consumed_holdouts")
        .withIndex("by_strategy_start", (q) => q.eq("strategy_id", args.strategy_id))
        .order("asc")
        .paginate({ numItems: 200, cursor: legacyCursor });
      for (const row of legacyPage.page) {
        if (row.state === "ABORTED" && row.reservation_id) {
          abortedReservationIds.add(row.reservation_id);
        }
        legacyRows.push(row);
      }
      if (legacyPage.isDone) break;
      legacyCursor = legacyPage.continueCursor;
    }
    for (const row of legacyRows) {
      if (row.state === "ABORTED") continue;
      if (row.reservation_id && abortedReservationIds.has(row.reservation_id)) continue;
      if (row.holdout_key === args.holdout_key) {
        return { reserved: false, conflict: true, reason: "HOLD_OUT_KEY_ALREADY_CONSUMED" };
      }
      if (row.start_epoch_ms === undefined || row.end_epoch_ms === undefined) {
        return {
          reserved: false,
          conflict: true,
          reason: `LEGACY_HOLDOUT_INCOMPLETE_METADATA: holdout_key=${row.holdout_key}`,
        };
      }
      const existingEmbargo = row.embargo_ms ?? 0;
      const overlaps =
        row.start_epoch_ms <= args.end_epoch_ms + args.embargo_ms &&
        args.start_epoch_ms <= row.end_epoch_ms + existingEmbargo;
      if (overlaps) {
        return {
          reserved: false,
          conflict: true,
          reason: `HOLDOUT_WINDOW_OVERLAP: overlaps existing holdout ${row.holdout_key}`,
        };
      }
    }

    await ctx.db.insert("holdout_active_locks", {
      holdout_key: args.holdout_key,
      reservation_id: args.reservation_id,
      strategy_id: args.strategy_id,
      strategy_version: args.strategy_version,
      parameter_hash: args.parameter_hash,
      dataset_manifest_id: args.dataset_manifest_id,
      start_epoch_ms: args.start_epoch_ms,
      end_epoch_ms: args.end_epoch_ms,
      embargo_ms: args.embargo_ms,
      state: "RESERVED",
      updated_at_utc: args.reserved_at_utc,
    });

    // Append-only audit log: prior ABORTED rows remain untouched in audit history
    await ctx.db.insert("consumed_holdouts", {
      holdout_key: args.holdout_key,
      reservation_id: args.reservation_id,
      strategy_id: args.strategy_id,
      strategy_version: args.strategy_version,
      parameter_hash: args.parameter_hash,
      dataset_manifest_id: args.dataset_manifest_id,
      start_epoch_ms: args.start_epoch_ms,
      end_epoch_ms: args.end_epoch_ms,
      embargo_ms: args.embargo_ms,
      state: "RESERVED",
      reserved_at_utc: args.reserved_at_utc,
      consumed_at_utc: args.reserved_at_utc,
    });
    return { reserved: true, conflict: false, reservation_id: args.reservation_id, idempotent_retry: false };
  },
});

export const finalizeHoldout = internalMutation({
  args: {
    holdout_key: v.string(),
    reservation_id: v.string(),
    state: v.string(), // "CONSUMED" | "ABORTED"
    qualification_id: v.optional(v.string()),
    finalized_at_utc: v.string(),
  },
  handler: async (ctx, args) => {
    if (args.state !== "CONSUMED" && args.state !== "ABORTED") {
      throw new Error(`INVALID_FINALIZE_STATE: ${args.state}`);
    }
    const lock = await ctx.db
      .query("holdout_active_locks")
      .withIndex("by_holdout_key", (q) => q.eq("holdout_key", args.holdout_key))
      .first();
    if (!lock) {
      throw new Error(`HOLDOUT_INVALID_TRANSITION: no active lock for key ${args.holdout_key}`);
    }
    if (lock.reservation_id !== args.reservation_id) {
      throw new Error(`Holdout reservation_id mismatch for key ${args.holdout_key}`);
    }
    if (lock.state !== "RESERVED") {
      throw new Error(`HOLDOUT_INVALID_TRANSITION: cannot finalize from state ${lock.state}`);
    }
    if (args.state === "ABORTED") {
      await ctx.db.delete(lock._id);
    } else {
      await ctx.db.patch(lock._id, {
        state: "CONSUMED",
        qualification_id: args.qualification_id ?? lock.qualification_id,
        updated_at_utc: args.finalized_at_utc,
      });
    }
    // Append-only audit event (never rewrites prior rows)
    await ctx.db.insert("consumed_holdouts", {
      holdout_key: args.holdout_key,
      reservation_id: args.reservation_id,
      strategy_id: lock.strategy_id,
      strategy_version: lock.strategy_version,
      parameter_hash: lock.parameter_hash,
      dataset_manifest_id: lock.dataset_manifest_id,
      start_epoch_ms: lock.start_epoch_ms,
      end_epoch_ms: lock.end_epoch_ms,
      embargo_ms: lock.embargo_ms,
      state: args.state,
      qualification_id: args.qualification_id,
      reserved_at_utc: lock.updated_at_utc,
      finalized_at_utc: args.finalized_at_utc,
      consumed_at_utc: args.finalized_at_utc,
    });
    return { ok: true, state: args.state };
  },
});

export const upsertStrategyLifecycle = internalMutation({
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

export const listStrategyLifecycles = internalQuery({
  args: {},
  handler: async (ctx) => {
    return await ctx.db.query("strategy_lifecycle_state").take(200);
  },
});

export const saveQualificationAndConsumeHoldout = internalMutation({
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
    reservation_id: v.optional(v.string()),
    dataset_manifest_id: v.optional(v.string()),
    start_epoch_ms: v.optional(v.number()),
    end_epoch_ms: v.optional(v.number()),
  },
  handler: async (ctx, args) => {
    // Reject conflicting reuse of qualification_id or attempt_id; allow exact idempotent retries.
    const existingQual = await ctx.db
      .query("qualification_records")
      .withIndex("by_qualification_id", (q) => q.eq("qualification_id", args.qualification_id))
      .first();
    if (existingQual) {
      const sameIdentity =
        existingQual.attempt_id === args.attempt_id &&
        existingQual.strategy_id === args.strategy_id &&
        existingQual.strategy_version === args.strategy_version &&
        existingQual.parameter_hash === args.parameter_hash &&
        existingQual.experiment_id === args.experiment_id &&
        existingQual.backtest_config_hash === args.backtest_config_hash &&
        existingQual.code_version === args.code_version;
      if (!sameIdentity) {
        return {
          ok: false,
          holdout_conflict: true,
          conflict: true,
          reason: "QUALIFICATION_ID_CONFLICT",
        };
      }
      let existingConflictReason: string | null = null;
      try {
        const p = JSON.parse(existingQual.payload_json || "{}");
        if (typeof p.holdout_conflict_reason === "string" && p.holdout_conflict_reason) {
          existingConflictReason = p.holdout_conflict_reason;
        }
      } catch {
        existingConflictReason = null;
      }
      if (existingConflictReason && existingQual.decision === "FAIL") {
        return {
          ok: false,
          holdout_conflict: true,
          reason: existingConflictReason,
          idempotent_retry: true,
          qualification_persisted: true,
          recorded_decision: "FAIL",
        };
      }
      if (existingQual.decision !== args.decision || existingQual.payload_json !== args.payload_json) {
        return {
          ok: false,
          holdout_conflict: true,
          conflict: true,
          reason: "HOLDOUT_RETRY_PAYLOAD_MISMATCH",
        };
      }
      return {
        ok: true,
        holdout_conflict: false,
        idempotent_retry: true,
      };
    }

    if (!args.attempt_id || !args.attempt_id.trim()) {
      return {
        ok: false,
        holdout_conflict: true,
        conflict: true,
        reason: "QUALIFICATION_ATTEMPT_ID_REQUIRED",
      };
    }
    const existingAttempt = await ctx.db
      .query("qualification_records")
      .withIndex("by_attempt_id", (q) => q.eq("attempt_id", args.attempt_id))
      .first();
    if (existingAttempt) {
      return {
        ok: false,
        holdout_conflict: true,
        conflict: true,
        reason: "ATTEMPT_ID_CONFLICT",
      };
    }

    let holdoutConflictReason: string | null = null;
    let lockToConsume: any = null;

    if (args.holdout_key) {
      if (!args.reservation_id) {
        holdoutConflictReason = "HOLDOUT_RESERVATION_ID_REQUIRED";
      } else if (!args.dataset_manifest_id) {
        holdoutConflictReason = "HOLDOUT_DATASET_MANIFEST_REQUIRED";
      } else if (
        typeof args.start_epoch_ms !== "number" ||
        !Number.isFinite(args.start_epoch_ms) ||
        typeof args.end_epoch_ms !== "number" ||
        !Number.isFinite(args.end_epoch_ms)
      ) {
        holdoutConflictReason = "HOLDOUT_WINDOW_REQUIRED";
      } else if (args.end_epoch_ms <= args.start_epoch_ms) {
        holdoutConflictReason = "HOLDOUT_INVALID_WINDOW";
      } else {
        const lock = await ctx.db
          .query("holdout_active_locks")
          .withIndex("by_holdout_key", (q) => q.eq("holdout_key", args.holdout_key!))
          .first();
        if (!lock) {
          holdoutConflictReason = "HOLDOUT_NOT_RESERVED";
        } else if (lock.reservation_id !== args.reservation_id) {
          holdoutConflictReason = "HOLDOUT_RESERVATION_MISMATCH";
        } else if (
          lock.strategy_id !== args.strategy_id ||
          lock.strategy_version !== args.strategy_version ||
          lock.parameter_hash !== args.parameter_hash ||
          lock.dataset_manifest_id !== args.dataset_manifest_id ||
          lock.start_epoch_ms !== args.start_epoch_ms ||
          lock.end_epoch_ms !== args.end_epoch_ms
        ) {
          holdoutConflictReason = "HOLDOUT_IDENTITY_MISMATCH";
        } else if (lock.attempt_id !== undefined && lock.attempt_id !== args.attempt_id) {
          holdoutConflictReason = "HOLDOUT_ATTEMPT_MISMATCH";
        } else {
          // Require payload_json to contain all corresponding identity fields with exact equality
          let parsedPayload: Record<string, any> | null = null;
          try {
            parsedPayload = JSON.parse(args.payload_json || "{}");
          } catch {
            parsedPayload = null;
          }
          const payloadValid =
            parsedPayload !== null &&
            typeof parsedPayload === "object" &&
            !Array.isArray(parsedPayload) &&
            parsedPayload.strategy_id === args.strategy_id &&
            parsedPayload.strategy_version === args.strategy_version &&
            parsedPayload.parameter_hash === args.parameter_hash &&
            parsedPayload.qualification_id === args.qualification_id &&
            parsedPayload.backtest_config_hash === args.backtest_config_hash &&
            parsedPayload.code_version === args.code_version &&
            parsedPayload.dataset_manifest_id === args.dataset_manifest_id &&
            (parsedPayload.attempt_id === undefined || parsedPayload.attempt_id === args.attempt_id);
          if (!payloadValid) {
            holdoutConflictReason = "HOLDOUT_PAYLOAD_IDENTITY_MISMATCH";
          } else if (lock.state !== "RESERVED") {
            holdoutConflictReason =
              lock.state === "CONSUMED" ? "HOLDOUT_ALREADY_CONSUMED" : `HOLDOUT_INVALID_STATE:${lock.state}`;
          } else {
            lockToConsume = lock;
          }
        }
      }
    }

    if (holdoutConflictReason !== null) {
      // Persist the failed qualification attempt without touching or consuming the holdout lock!
      let failPayloadObj: Record<string, any> = {};
      try {
        const parsed = JSON.parse(args.payload_json || "{}");
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          failPayloadObj = parsed;
        }
      } catch {
        failPayloadObj = {};
      }
      const existingFailedGates = Array.isArray(failPayloadObj.failed_gates) ? [...failPayloadObj.failed_gates] : [];
      if (!existingFailedGates.includes(holdoutConflictReason)) {
        existingFailedGates.push(holdoutConflictReason);
      }
      failPayloadObj.qualified = false;
      failPayloadObj.decision = "FAIL";
      failPayloadObj.failed_gates = existingFailedGates;
      failPayloadObj.holdout_conflict_reason = holdoutConflictReason;
      const failPayloadJson = JSON.stringify(failPayloadObj);

      await ctx.db.insert("qualification_records", {
        qualification_id: args.qualification_id,
        attempt_id: args.attempt_id,
        strategy_id: args.strategy_id,
        strategy_version: args.strategy_version,
        parameter_hash: args.parameter_hash,
        experiment_id: args.experiment_id,
        backtest_config_hash: args.backtest_config_hash,
        code_version: args.code_version,
        decision: "FAIL",
        payload_json: failPayloadJson,
        evaluated_at_utc: args.evaluated_at_utc,
      });
      await ctx.db.insert("evaluation_attempts", {
        attempt_id: args.attempt_id,
        experiment_id: args.experiment_id,
        strategy_id: args.strategy_id,
        strategy_version: args.strategy_version,
        outcome: "FAIL",
        payload_json: failPayloadJson,
        created_at_utc: args.evaluated_at_utc,
      });
      return {
        ok: false,
        holdout_conflict: true,
        reason: holdoutConflictReason,
        qualification_persisted: true,
        recorded_decision: "FAIL",
      };
    }

    if (lockToConsume && args.holdout_key && args.reservation_id) {
      await ctx.db.patch(lockToConsume._id, {
        state: "CONSUMED",
        qualification_id: args.qualification_id,
        attempt_id: args.attempt_id,
        updated_at_utc: args.evaluated_at_utc,
      });
      // Append-only audit event
      await ctx.db.insert("consumed_holdouts", {
        holdout_key: args.holdout_key,
        reservation_id: args.reservation_id,
        strategy_id: lockToConsume.strategy_id,
        strategy_version: lockToConsume.strategy_version,
        parameter_hash: lockToConsume.parameter_hash,
        dataset_manifest_id: lockToConsume.dataset_manifest_id,
        start_epoch_ms: lockToConsume.start_epoch_ms,
        end_epoch_ms: lockToConsume.end_epoch_ms,
        embargo_ms: lockToConsume.embargo_ms,
        state: "CONSUMED",
        qualification_id: args.qualification_id,
        reserved_at_utc: lockToConsume.updated_at_utc,
        finalized_at_utc: args.evaluated_at_utc,
        consumed_at_utc: args.evaluated_at_utc,
      });
    }

    await ctx.db.insert("qualification_records", {
      qualification_id: args.qualification_id,
      attempt_id: args.attempt_id,
      strategy_id: args.strategy_id,
      strategy_version: args.strategy_version,
      parameter_hash: args.parameter_hash,
      experiment_id: args.experiment_id,
      backtest_config_hash: args.backtest_config_hash,
      code_version: args.code_version,
      decision: args.decision,
      payload_json: args.payload_json,
      evaluated_at_utc: args.evaluated_at_utc,
    });
    await ctx.db.insert("evaluation_attempts", {
      attempt_id: args.attempt_id,
      experiment_id: args.experiment_id,
      strategy_id: args.strategy_id,
      strategy_version: args.strategy_version,
      outcome: args.decision,
      payload_json: args.payload_json,
      created_at_utc: args.evaluated_at_utc,
    });
    return { ok: true, holdout_conflict: false, idempotent_retry: false };
  },
});

export const getActiveDeployments = internalQuery({
  args: {},
  handler: async (ctx) => {
    return await ctx.db
      .query("strategy_deployments")
      .withIndex("by_state", (q) => q.eq("state", "PAPER_ACTIVE"))
      .take(100);
  },
});

export const queryActiveDeploymentsPage = internalQuery({
  args: {
    cursor: v.optional(v.union(v.string(), v.null())),
    limit: v.number(),
  },
  handler: async (ctx, args) => {
    const safeLimit = Math.min(Math.max(1, args.limit), 200);
    const page = await ctx.db
      .query("strategy_deployments")
      .withIndex("by_state", (q) => q.eq("state", "PAPER_ACTIVE"))
      .order("asc")
      .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    return {
      items: page.page,
      continue_cursor: page.continueCursor,
      is_done: page.isDone,
    };
  },
});

async function findLatestQualificationForIdentity(
  ctx: any,
  identity: {
    strategy_id: string;
    strategy_version: string;
    parameter_hash: string;
    code_version?: string;
    backtest_config_hash?: string;
  }
): Promise<any | null> {
  let cursor: string | null = null;
  let latest: any = null;
  while (true) {
    let page: any;
    if (identity.code_version !== undefined) {
      page = await ctx.db
        .query("qualification_records")
        .withIndex("by_identity", (q: any) =>
          q
            .eq("strategy_id", identity.strategy_id)
            .eq("strategy_version", identity.strategy_version)
            .eq("parameter_hash", identity.parameter_hash)
            .eq("code_version", identity.code_version!)
        )
        .order("asc")
        .paginate({ numItems: 200, cursor });
    } else {
      page = await ctx.db
        .query("qualification_records")
        .withIndex("by_strategy_id", (q: any) => q.eq("strategy_id", identity.strategy_id))
        .order("asc")
        .paginate({ numItems: 200, cursor });
    }
    for (const r of page.page) {
      if (
        r.strategy_version !== identity.strategy_version ||
        r.parameter_hash !== identity.parameter_hash
      ) {
        continue;
      }
      if (identity.code_version !== undefined && r.code_version !== identity.code_version) {
        continue;
      }
      if (identity.backtest_config_hash !== undefined && r.backtest_config_hash !== identity.backtest_config_hash) {
        continue;
      }
      if (
        !latest ||
        r.evaluated_at_utc > latest.evaluated_at_utc ||
        (r.evaluated_at_utc === latest.evaluated_at_utc && (r._creationTime ?? 0) > (latest._creationTime ?? 0))
      ) {
        latest = r;
      }
    }
    if (page.isDone) break;
    cursor = page.continueCursor;
  }
  return latest;
}

export const deployStrategyToPaper = internalMutation({
  args: {
    deployment_id: v.string(),
    strategy_id: v.string(),
    strategy_version: v.string(),
    parameter_hash: v.string(),
    experiment_id: v.string(),
    code_version: v.string(),
    backtest_config_hash: v.optional(v.string()),
    operator: v.string(),
    now_utc: v.string(),
  },
  handler: async (ctx, args) => {
    const latestAttempt = await findLatestQualificationForIdentity(ctx, {
      strategy_id: args.strategy_id,
      strategy_version: args.strategy_version,
      parameter_hash: args.parameter_hash,
      code_version: args.code_version,
      backtest_config_hash: args.backtest_config_hash,
    });
    if (!latestAttempt) {
      throw new Error(`No qualification attempt for ${args.strategy_id}`);
    }
    if (latestAttempt.decision !== "PASS") {
      throw new Error(
        `Latest qualification attempt for ${args.strategy_id} is ${latestAttempt.decision} (attempt=${latestAttempt.attempt_id ?? latestAttempt.qualification_id}); deployment rejected`
      );
    }
    if (latestAttempt.experiment_id !== args.experiment_id) {
      throw new Error("Deployment verification failed against latest qualification_records experiment_id");
    }

    const active = await ctx.db
      .query("strategy_deployments")
      .withIndex("by_strategy_state", (q) =>
        q.eq("strategy_id", args.strategy_id).eq("state", "PAPER_ACTIVE")
      )
      .take(100);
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
      qualification_id: latestAttempt.qualification_id,
      qualification_attempt_id: latestAttempt.attempt_id,
      experiment_id: args.experiment_id,
      code_version: args.code_version,
      state: "PAPER_ACTIVE",
      deployed_by: args.operator,
      deployed_at_utc: args.now_utc,
      payload_json: payloadJson,
    });
    await bumpAccountRevision(ctx, args.now_utc);
    return {
      deployment_id: args.deployment_id,
      qualification_id: latestAttempt.qualification_id,
      qualification_attempt_id: latestAttempt.attempt_id,
      state: "PAPER_ACTIVE",
    };
  },
});

export const deactivateDeployments = internalMutation({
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
      .take(200);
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
    if (count > 0) {
      await bumpAccountRevision(ctx, args.now_utc);
    }
    return { deactivated: count };
  },
});

export const saveDatasetManifest = internalMutation({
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

export const saveDatasetSnapshot = internalMutation({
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

export const getDatasetSnapshotsForManifest = internalQuery({
  args: { manifest_id: v.string() },
  handler: async (ctx, args) => {
    return await ctx.db
      .query("dataset_snapshots")
      .withIndex("by_manifest_id", (q) => q.eq("manifest_id", args.manifest_id))
      .take(200);
  },
});

export const recordIntegrityCheck = internalMutation({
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

// Save one or more strategy specialist reviews (append-only, idempotent by review_id).
export const saveStrategyReviews = internalMutation({
  args: {
    reviews: v.array(
      v.object({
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
    ),
  },
  handler: async (ctx, args) => {
    let newlySaved = 0;
    for (const rv of args.reviews) {
      const existing = await ctx.db
        .query("strategy_reviews")
        .withIndex("by_review_id", (q) => q.eq("review_id", rv.review_id))
        .first();
      if (!existing) {
        await ctx.db.insert("strategy_reviews", rv);
        newlySaved += 1;
      }
    }
    return { ok: true, saved: newlySaved };
  },
});

export const listStrategyReviewsByStrategy = internalQuery({
  args: { strategy_id: v.string(), limit: v.optional(v.number()) },
  handler: async (ctx, args) => {
    const safeLimit = Math.min(Math.max(1, args.limit ?? 50), 200);
    return await ctx.db
      .query("strategy_reviews")
      .withIndex("by_strategy_id", (q) => q.eq("strategy_id", args.strategy_id))
      .order("desc")
      .take(safeLimit);
  },
});

export const recordExperimentTrial = internalMutation({
  args: {
    experiment_id: v.string(),
    strategy_id: v.string(),
    strategy_version: v.string(),
    strategy_family: v.string(),
    parameters_json: v.string(),
    parameter_hash: v.string(),
    universe_json: v.string(),
    timeframe: v.string(),
    eval_config_hash: v.string(),
    data_window: v.string(),
    data_hash: v.string(),
    fill_model_version: v.string(),
    code_revision: v.string(),
    evaluation_status: v.string(),
    sample_count: v.number(),
    sharpe_ratio: v.number(),
    deflated_sharpe_json: v.string(),
    max_drawdown: v.number(),
    outcome: v.string(),
    selected: v.number(),
    created_at_utc: v.string(),
    evaluated_at_utc: v.string(),
  },
  handler: async (ctx, args) => {
    if (args.evaluation_status !== "TESTED" && args.evaluation_status !== "PROPOSED") {
      throw new Error(`INVALID_EVALUATION_STATUS: ${args.evaluation_status}`);
    }
    if (args.evaluation_status === "TESTED" && args.sample_count <= 0) {
      throw new Error("INVALID_TESTED_TRIAL: TESTED trial requires sample_count > 0");
    }
    const existing = await ctx.db
      .query("experiment_registry")
      .withIndex("by_experiment_id", (q) => q.eq("experiment_id", args.experiment_id))
      .first();
    if (existing) {
      const sameIdentity =
        existing.strategy_id === args.strategy_id &&
        (existing.strategy_version ?? "") === args.strategy_version &&
        existing.strategy_family === args.strategy_family &&
        existing.parameters_json === args.parameters_json &&
        (existing.parameter_hash ?? "") === args.parameter_hash &&
        (existing.universe_json ?? "") === args.universe_json &&
        (existing.timeframe ?? "") === args.timeframe &&
        (existing.eval_config_hash ?? "") === args.eval_config_hash &&
        (existing.data_window ?? "") === args.data_window &&
        (existing.data_hash ?? "") === args.data_hash &&
        (existing.fill_model_version ?? "") === args.fill_model_version &&
        (existing.code_revision ?? "") === args.code_revision &&
        (existing.evaluation_status ?? "") === args.evaluation_status &&
        (existing.sample_count ?? 0) === args.sample_count &&
        existing.sharpe_ratio === args.sharpe_ratio &&
        existing.max_drawdown === args.max_drawdown &&
        (existing.outcome ?? "") === args.outcome &&
        existing.selected === args.selected;
      if (!sameIdentity) {
        throw new Error(
          `EXPERIMENT_ID_CONFLICT: experiment_id=${args.experiment_id} exists with different canonical payload`
        );
      }
      return { ok: true, idempotent_retry: true, experiment_id: args.experiment_id };
    }
    await ctx.db.insert("experiment_registry", args);
    return { ok: true, idempotent_retry: false, experiment_id: args.experiment_id };
  },
});

export const countExperimentTrials = internalQuery({
  args: {
    strategy_family: v.optional(v.string()),
    evaluation_status: v.optional(v.string()),
    cursor: v.optional(v.union(v.string(), v.null())),
    limit: v.optional(v.number()),
  },
  handler: async (ctx, args) => {
    const targetStatus = args.evaluation_status ?? "TESTED";
    const safeLimit = Math.min(Math.max(1, args.limit ?? 200), 200);
    let page;
    if (args.strategy_family) {
      page = await ctx.db
        .query("experiment_registry")
        .withIndex("by_family_status", (q) =>
          q.eq("strategy_family", args.strategy_family!).eq("evaluation_status", targetStatus)
        )
        .order("asc")
        .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    } else {
      page = await ctx.db
        .query("experiment_registry")
        .order("asc")
        .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    }
    const matchingCount = page.page.filter((r) => {
      const st = r.evaluation_status ?? ((r.sample_count ?? 0) > 0 ? "TESTED" : "PROPOSED");
      if (st !== targetStatus) return false;
      if (targetStatus === "TESTED" && (r.sample_count ?? 0) <= 0) return false;
      return true;
    }).length;
    return {
      count: matchingCount,
      continue_cursor: page.continueCursor,
      is_done: page.isDone,
    };
  },
});

export const queryExperimentCandidatesPage = internalQuery({
  args: {
    strategy_id: v.string(),
    evaluation_status: v.optional(v.string()),
    eval_config_hash: v.optional(v.string()),
    data_hash: v.optional(v.string()),
    cursor: v.optional(v.union(v.string(), v.null())),
    limit: v.number(),
  },
  handler: async (ctx, args) => {
    if (args.limit <= 0 || args.limit > 200) {
      throw new Error("Invalid pagination bounds: 1 <= limit <= 200 required.");
    }
    const safeLimit = Math.min(Math.max(1, args.limit), 200);
    const targetStatus = args.evaluation_status ?? "TESTED";
    let page;
    if (args.eval_config_hash && args.data_hash) {
      page = await ctx.db
        .query("experiment_registry")
        .withIndex("by_eval_identity", (q) =>
          q
            .eq("strategy_id", args.strategy_id)
            .eq("eval_config_hash", args.eval_config_hash!)
            .eq("data_hash", args.data_hash!)
            .eq("evaluation_status", targetStatus)
        )
        .order("asc")
        .paginate({ numItems: safeLimit, cursor: args.cursor ?? null });
    } else {
      page = await ctx.db
        .query("experiment_registry")
        .withIndex("by_strategy_status", (q) =>
          q.eq("strategy_id", args.strategy_id).eq("evaluation_status", targetStatus)
        )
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

// Fetch the latest qualification attempt for an exact identity, returning it ONLY if decision === "PASS".
export const getQualificationForDeploy = internalQuery({
  args: {
    strategy_id: v.string(),
    strategy_version: v.string(),
    parameter_hash: v.string(),
    code_version: v.optional(v.string()),
    backtest_config_hash: v.optional(v.string()),
  },
  handler: async (ctx, args) => {
    const latest = await findLatestQualificationForIdentity(ctx, {
      strategy_id: args.strategy_id,
      strategy_version: args.strategy_version,
      parameter_hash: args.parameter_hash,
      code_version: args.code_version,
      backtest_config_hash: args.backtest_config_hash,
    });
    if (!latest || latest.decision !== "PASS") {
      return null;
    }
    return latest;
  },
});

export const getQualificationAndLifecycle = internalQuery({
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
