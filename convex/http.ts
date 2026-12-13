import { httpRouter } from "convex/server";
import { httpAction } from "./_generated/server";
import { internal } from "./_generated/api";

const MAX_BODY_BYTES = 1024 * 1024; // 1 MiB
const MIN_SECRET_LENGTH = 32;

async function readBoundedBodyText(
  request: Request,
  maxBytes: number
): Promise<{ ok: true; text: string } | { ok: false; status: number; error: string }> {
  const contentLenRaw = request.headers.get("content-length");
  let declaredLen: number | null = null;
  if (contentLenRaw !== null) {
    const trimmed = contentLenRaw.trim();
    if (!/^\d+$/.test(trimmed)) {
      return { ok: false, status: 400, error: "Malformed Content-Length header." };
    }
    declaredLen = Number(trimmed);
    if (!Number.isSafeInteger(declaredLen) || declaredLen < 0) {
      return { ok: false, status: 400, error: "Invalid Content-Length header." };
    }
    if (declaredLen > maxBytes) {
      return { ok: false, status: 413, error: "Request payload too large." };
    }
  }

  if (!request.body) {
    return { ok: false, status: 400, error: "Missing request body." };
  }

  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let totalBytes = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (value) {
        totalBytes += value.byteLength;
        if (totalBytes > maxBytes) {
          await reader.cancel("Payload exceeds maximum byte limit");
          return { ok: false, status: 413, error: "Request payload too large." };
        }
        chunks.push(value);
      }
    }
  } finally {
    reader.releaseLock();
  }

  if (declaredLen !== null && totalBytes !== declaredLen) {
    return { ok: false, status: 400, error: "Content-Length mismatch." };
  }

  const combined = new Uint8Array(totalBytes);
  let offset = 0;
  for (const chunk of chunks) {
    combined.set(chunk, offset);
    offset += chunk.byteLength;
  }

  try {
    const decoder = new TextDecoder("utf-8", { fatal: true });
    return { ok: true, text: decoder.decode(combined) };
  } catch {
    return { ok: false, status: 400, error: "Invalid UTF-8 request body." };
  }
}

function constantTimeEqual(a: string, b: string): boolean {
  if (a.length !== b.length || a.length === 0) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

function jsonResponse(body: Record<string, unknown>, status: number, requestId: string): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json",
      "X-Request-Id": requestId,
      "Cache-Control": "no-store",
    },
  });
}

const rpcHandler = httpAction(async (ctx, request) => {
  const requestId = `req_${crypto.randomUUID().slice(0, 12)}`;

  if (request.method !== "POST") {
    return jsonResponse({ status: "error", errorMessage: "Method not allowed." }, 405, requestId);
  }

  const contentType = (request.headers.get("content-type") || "").toLowerCase();
  if (!contentType.includes("application/json")) {
    return jsonResponse({ status: "error", errorMessage: "Unsupported content type." }, 415, requestId);
  }

  const configuredSecret = (process.env.SUKOON_CONVEX_GATEWAY_SECRET || "").trim();
  if (configuredSecret.length < MIN_SECRET_LENGTH) {
    return jsonResponse({ status: "error", errorMessage: "Gateway authentication not configured." }, 503, requestId);
  }

  const authHeader = request.headers.get("authorization") || "";
  if (!authHeader.startsWith("Bearer ")) {
    return jsonResponse({ status: "error", errorMessage: "Unauthorized." }, 401, requestId);
  }
  const provided = authHeader.slice(7).trim();
  if (!constantTimeEqual(provided, configuredSecret)) {
    return jsonResponse({ status: "error", errorMessage: "Unauthorized." }, 401, requestId);
  }

  const bodyResult = await readBoundedBodyText(request, MAX_BODY_BYTES);
  if (!bodyResult.ok) {
    return jsonResponse({ status: "error", errorMessage: bodyResult.error }, bodyResult.status, requestId);
  }
  const rawText = bodyResult.text;

  let parsed: { op?: unknown; args?: unknown };
  try {
    parsed = JSON.parse(rawText);
  } catch {
    return jsonResponse({ status: "error", errorMessage: "Invalid JSON payload." }, 400, requestId);
  }

  if (!parsed || typeof parsed !== "object" || typeof parsed.op !== "string") {
    return jsonResponse({ status: "error", errorMessage: "Invalid RPC envelope." }, 400, requestId);
  }

  const op = parsed.op;
  const args = (parsed.args ?? {}) as Record<string, any>;
  if (typeof args !== "object" || Array.isArray(args) || args === null) {
    return jsonResponse({ status: "error", errorMessage: "Invalid RPC arguments." }, 400, requestId);
  }

  try {
    let value: unknown;
    switch (op) {
      // Core / Ledger / Control / Portfolio (internal.sukoon.*)
      case "sukoon:ping":
        value = await ctx.runQuery(internal.sukoon.ping, {});
        break;
      case "sukoon:ensureSchemaVersion":
        value = await ctx.runMutation(internal.sukoon.ensureSchemaVersion, args as any);
        break;
      case "sukoon:appendEvent":
        value = await ctx.runMutation(internal.sukoon.appendEvent, args as any);
        break;
      case "sukoon:queryEventsPage":
        value = await ctx.runQuery(internal.sukoon.queryEventsPage, args as any);
        break;
      case "sukoon:countEvents":
        value = await ctx.runQuery(internal.sukoon.countEvents, {});
        break;
      case "sukoon:queryFillsPage":
        value = await ctx.runQuery(internal.sukoon.queryFillsPage, args as any);
        break;
      case "sukoon:queryOrdersPage":
        value = await ctx.runQuery(internal.sukoon.queryOrdersPage, args as any);
        break;
      case "sukoon:queryLotsPage":
        value = await ctx.runQuery(internal.sukoon.queryLotsPage, args as any);
        break;
      case "sukoon:queryProcessedFillsPage":
        value = await ctx.runQuery(internal.sukoon.queryProcessedFillsPage, args as any);
        break;
      case "sukoon:queryIdempotencyPage":
        value = await ctx.runQuery(internal.sukoon.queryIdempotencyPage, args as any);
        break;
      case "sukoon:getAccountRevision":
        value = await ctx.runQuery(internal.sukoon.getAccountRevision, {});
        break;
      case "sukoon:setRecoveryState":
        value = await ctx.runMutation(internal.sukoon.setRecoveryState, args as any);
        break;
      case "sukoon:getSystemControlState":
        value = await ctx.runQuery(internal.sukoon.getSystemControlState, {});
        break;
      case "sukoon:saveSystemControlState":
        value = await ctx.runMutation(internal.sukoon.saveSystemControlState, args as any);
        break;
      case "sukoon:recordKillSwitchIncident":
        value = await ctx.runMutation(internal.sukoon.recordKillSwitchIncident, args as any);
        break;
      case "sukoon:listKillSwitchIncidents":
        value = await ctx.runQuery(internal.sukoon.listKillSwitchIncidents, args as any);
        break;
      case "sukoon:upsertOrderIntent":
        value = await ctx.runMutation(internal.sukoon.upsertOrderIntent, args as any);
        break;
      case "sukoon:applyFillTransactionally":
        value = await ctx.runMutation(internal.sukoon.applyFillTransactionally, args as any);
        break;
      case "sukoon:getPortfolioSnapshot":
        value = await ctx.runQuery(internal.sukoon.getPortfolioSnapshot, {});
        break;
      case "sukoon:savePortfolioState":
        value = await ctx.runMutation(internal.sukoon.savePortfolioState, args as any);
        break;
      case "sukoon:resetDailyEquityBaseline":
        value = await ctx.runMutation(internal.sukoon.resetDailyEquityBaseline, args as any);
        break;
      case "sukoon:updatePeakEquityFromMarkToMarket":
        value = await ctx.runMutation(internal.sukoon.updatePeakEquityFromMarkToMarket, args as any);
        break;
      case "sukoon:recordBrokerOrphanReconciliation":
        value = await ctx.runMutation(internal.sukoon.recordBrokerOrphanReconciliation, args as any);
        break;
      case "sukoon:listBrokerOrphanReconciliations":
        value = await ctx.runQuery(internal.sukoon.listBrokerOrphanReconciliations, args as any);
        break;
      case "sukoon:listBrokerOrphanReconciliationsPage":
        value = await ctx.runQuery(internal.sukoon.listBrokerOrphanReconciliationsPage, args as any);
        break;
      case "sukoon:getOrphanReconciliationRevision":
        value = await ctx.runQuery(internal.sukoon.getOrphanReconciliationRevision, {});
        break;
      case "sukoon:syncTradingCalendarSessions":
        value = await ctx.runMutation(internal.sukoon.syncTradingCalendarSessions, args as any);
        break;
      case "sukoon:revokeSession":
        value = await ctx.runMutation(internal.sukoon.revokeSession, args as any);
        break;
      case "sukoon:isSessionRevoked":
        value = await ctx.runQuery(internal.sukoon.isSessionRevoked, args as any);
        break;
      case "sukoon:checkLoginThrottle":
        value = await ctx.runQuery(internal.sukoon.checkLoginThrottle, args as any);
        break;
      case "sukoon:recordLoginFailure":
        value = await ctx.runMutation(internal.sukoon.recordLoginFailure, args as any);
        break;
      case "sukoon:resetLoginThrottle":
        value = await ctx.runMutation(internal.sukoon.resetLoginThrottle, args as any);
        break;
      case "sukoon:getAutonomousMonitorState":
        value = await ctx.runQuery(internal.sukoon.getAutonomousMonitorState, {});
        break;
      case "sukoon:setAutonomousMonitorState":
        value = await ctx.runMutation(internal.sukoon.setAutonomousMonitorState, args as any);
        break;
      case "sukoon:listAutonomousMonitorEvents":
        value = await ctx.runQuery(internal.sukoon.listAutonomousMonitorEvents, args as any);
        break;
      case "sukoon:recordScanCycleDiagnostic":
        value = await ctx.runMutation(internal.sukoon.recordScanCycleDiagnostic, args as any);
        break;
      case "sukoon:listScanCycleDiagnostics":
        value = await ctx.runQuery(internal.sukoon.listScanCycleDiagnostics, args as any);
        break;

      // Governance / Strategy / Qualification / Integrity (internal.governance.*)
      case "governance:upsertStrategyLifecycle":
        value = await ctx.runMutation(internal.governance.upsertStrategyLifecycle, args as any);
        break;
      case "governance:listStrategyLifecycles":
        value = await ctx.runQuery(internal.governance.listStrategyLifecycles, {});
        break;
      case "governance:saveQualificationAndConsumeHoldout":
        value = await ctx.runMutation(internal.governance.saveQualificationAndConsumeHoldout, args as any);
        break;
      case "governance:reserveHoldout":
        value = await ctx.runMutation(internal.governance.reserveHoldout, args as any);
        break;
      case "governance:finalizeHoldout":
        value = await ctx.runMutation(internal.governance.finalizeHoldout, args as any);
        break;
      case "governance:getActiveDeployments":
        value = await ctx.runQuery(internal.governance.getActiveDeployments, {});
        break;
      case "governance:queryActiveDeploymentsPage":
        value = await ctx.runQuery(internal.governance.queryActiveDeploymentsPage, args as any);
        break;
      case "governance:deployStrategyToPaper":
        value = await ctx.runMutation(internal.governance.deployStrategyToPaper, args as any);
        break;
      case "governance:deactivateDeployments":
        value = await ctx.runMutation(internal.governance.deactivateDeployments, args as any);
        break;
      case "governance:saveDatasetManifest":
        value = await ctx.runMutation(internal.governance.saveDatasetManifest, args as any);
        break;
      case "governance:saveDatasetSnapshot":
        value = await ctx.runMutation(internal.governance.saveDatasetSnapshot, args as any);
        break;
      case "governance:getDatasetSnapshotsForManifest":
        value = await ctx.runQuery(internal.governance.getDatasetSnapshotsForManifest, args as any);
        break;
      case "governance:recordIntegrityCheck":
        value = await ctx.runMutation(internal.governance.recordIntegrityCheck, args as any);
        break;
      case "governance:saveStrategyReviews":
        value = await ctx.runMutation(internal.governance.saveStrategyReviews, args as any);
        break;
      case "governance:listStrategyReviewsByStrategy":
        value = await ctx.runQuery(internal.governance.listStrategyReviewsByStrategy, args as any);
        break;
      case "governance:getQualificationForDeploy":
        value = await ctx.runQuery(internal.governance.getQualificationForDeploy, args as any);
        break;
      case "governance:getQualificationAndLifecycle":
        value = await ctx.runQuery(internal.governance.getQualificationAndLifecycle, args as any);
        break;
      case "governance:recordExperimentTrial":
        value = await ctx.runMutation(internal.governance.recordExperimentTrial, args as any);
        break;
      case "governance:countExperimentTrials":
        value = await ctx.runQuery(internal.governance.countExperimentTrials, args as any);
        break;
      case "governance:queryExperimentCandidatesPage":
        value = await ctx.runQuery(internal.governance.queryExperimentCandidatesPage, args as any);
        break;

      default:
        return jsonResponse({ status: "error", errorMessage: "Unsupported operation." }, 400, requestId);
    }

    return jsonResponse({ status: "success", value }, 200, requestId);
  } catch (err: any) {
    console.error(JSON.stringify({ requestId, op, errorType: err?.name ? String(err.name) : "RpcError" }));
    return jsonResponse({ status: "error", errorMessage: "RPC operation failed." }, 400, requestId);
  }
});

const http = httpRouter();
http.route({
  path: "/api/sukoon/rpc",
  method: "POST",
  handler: rpcHandler,
});

export default http;
