import { useCallback, useEffect, useState } from "react";
import BuilderWorkspace from "./BuilderWorkspace";
import {
  applyMissionReplan,
  getMissionReplanAdvisory,
  proposeMissionReplan,
} from "../../services/api";


const API_BASE = "http://127.0.0.1:8000/api";

const EMPTY_WORKER = {
  status: "Idle",
  mission_id: null,
  current_task_id: null,
  total_tasks: 0,
  completed_tasks: 0,
  last_message: "Autonomous Worker is idle.",
  last_error: "",
  started_at: null,
  updated_at: null,
  thread_alive: false,
  stop_requested: false,
};


function taskStatusColor(status) {
  if (status === "Completed") {
    return "#4de3a5";
  }

  if (status === "Running") {
    return "#55a7ff";
  }

  if (status === "Error") {
    return "#ff7b7b";
  }

  if (status === "Interrupted") {
    return "#ff9f6e";
  }

  return "#aab8c8";
}


function workerStatusColor(status) {
  if (status === "Completed") {
    return "#4de3a5";
  }

  if (status === "Running" || status === "Starting") {
    return "#55a7ff";
  }

  if (status === "Pausing" || status === "Paused") {
    return "#ffd166";
  }

  if (status === "Error") {
    return "#ff7b7b";
  }

  return "#aab8c8";
}


function missionToneStyle(tone) {
  const tones = {
    pending: {
      color: "#aab8c8",
      background: "rgba(170, 184, 200, 0.10)",
      border: "1px solid rgba(170, 184, 200, 0.30)",
    },

    running: {
      color: "#55a7ff",
      background: "rgba(85, 167, 255, 0.10)",
      border: "1px solid rgba(85, 167, 255, 0.35)",
    },

    blocked: {
      color: "#ffd166",
      background: "rgba(255, 209, 102, 0.10)",
      border: "1px solid rgba(255, 209, 102, 0.35)",
    },

    interrupted: {
      color: "#ff9f6e",
      background: "rgba(255, 159, 110, 0.10)",
      border: "1px solid rgba(255, 159, 110, 0.35)",
    },

    "report-error": {
      color: "#ff9f6e",
      background: "rgba(255, 159, 110, 0.10)",
      border: "1px solid rgba(255, 159, 110, 0.35)",
    },

    completed: {
      color: "#4de3a5",
      background: "rgba(77, 227, 165, 0.10)",
      border: "1px solid rgba(77, 227, 165, 0.35)",
    },

    error: {
      color: "#ff7b7b",
      background: "rgba(255, 123, 123, 0.10)",
      border: "1px solid rgba(255, 123, 123, 0.35)",
    },

    unknown: {
      color: "#aab8c8",
      background: "rgba(170, 184, 200, 0.08)",
      border: "1px solid rgba(170, 184, 200, 0.22)",
    },
  };

  return tones[tone] || tones.unknown;
}


function recoveryTone(state) {
  const tones = {
    worker_owned: {
      label: "WORKER OWNED",
      color: "#55a7ff",
      background: "rgba(85, 167, 255, 0.10)",
      border: "1px solid rgba(85, 167, 255, 0.35)",
    },

    evidence_blocked: {
      label: "EVIDENCE BLOCKED",
      color: "#ffd166",
      background: "rgba(255, 209, 102, 0.10)",
      border: "1px solid rgba(255, 209, 102, 0.35)",
    },

    approval_required: {
      label: "APPROVAL REQUIRED",
      color: "#ffd166",
      background: "rgba(255, 209, 102, 0.10)",
      border: "1px solid rgba(255, 209, 102, 0.35)",
    },

    replan_required: {
      label: "REPLAN REQUIRED",
      color: "#ff9f6e",
      background: "rgba(255, 159, 110, 0.10)",
      border: "1px solid rgba(255, 159, 110, 0.35)",
    },

    interrupted: {
      label: "INTERRUPTED",
      color: "#ff9f6e",
      background: "rgba(255, 159, 110, 0.10)",
      border: "1px solid rgba(255, 159, 110, 0.35)",
    },

    orphaned_running: {
      label: "ORPHANED RUNNING",
      color: "#ff7b7b",
      background: "rgba(255, 123, 123, 0.10)",
      border: "1px solid rgba(255, 123, 123, 0.35)",
    },

    ready: {
      label: "READY",
      color: "#4de3a5",
      background: "rgba(77, 227, 165, 0.10)",
      border: "1px solid rgba(77, 227, 165, 0.35)",
    },

    completed: {
      label: "COMPLETE",
      color: "#4de3a5",
      background: "rgba(77, 227, 165, 0.08)",
      border: "1px solid rgba(77, 227, 165, 0.25)",
    },

    idle: {
      label: "IDLE",
      color: "#aab8c8",
      background: "rgba(170, 184, 200, 0.08)",
      border: "1px solid rgba(170, 184, 200, 0.22)",
    },
  };

  return (
    tones[state] || {
      label: String(state || "UNKNOWN")
        .replaceAll("_", " ")
        .toUpperCase(),
      color: "#aab8c8",
      background: "rgba(170, 184, 200, 0.08)",
      border: "1px solid rgba(170, 184, 200, 0.22)",
    }
  );
}


function missionPolicy(status) {
  const policies = {
    Pending: {
      canRun: true,
      canViewReport: false,
      canRetryReport: false,
      terminal: false,
      tone: "pending",
    },

    Running: {
      canRun: false,
      canViewReport: false,
      canRetryReport: false,
      terminal: false,
      tone: "running",
    },

    Blocked: {
      canRun: false,
      canViewReport: false,
      canRetryReport: false,
      terminal: false,
      tone: "blocked",
    },

    Interrupted: {
      canRun: false,
      canViewReport: false,
      canRetryReport: false,
      terminal: false,
      tone: "interrupted",
    },

    "Report Error": {
      canRun: false,
      canViewReport: false,
      canRetryReport: true,
      terminal: false,
      tone: "report-error",
    },

    Completed: {
      canRun: true,
      canViewReport: true,
      canRetryReport: false,
      terminal: true,
      tone: "completed",
    },

    Error: {
      canRun: true,
      canViewReport: false,
      canRetryReport: false,
      terminal: true,
      tone: "error",
    },
  };

  return (
    policies[status] || {
      canRun: false,
      canViewReport: false,
      canRetryReport: false,
      terminal: false,
      tone: "unknown",
    }
  );
}


function parseJsonEvidenceBlock(
  result,
  marker,
  nextMarkers = [],
) {
  if (
    typeof result !== "string" ||
    !result.includes(marker)
  ) {
    return null;
  }

  const start = result.indexOf(marker);

  if (start < 0) {
    return null;
  }

  const jsonStart = start + marker.length;

  let jsonEnd = result.length;

  for (const nextMarker of nextMarkers) {
    const candidate = result.indexOf(
      nextMarker,
      jsonStart,
    );

    if (
      candidate >= 0 &&
      candidate < jsonEnd
    ) {
      jsonEnd = candidate;
    }
  }

  const raw = result
    .slice(jsonStart, jsonEnd)
    .trim();

  if (!raw) {
    return null;
  }

  try {
    const parsed = JSON.parse(raw);

    if (
      parsed &&
      typeof parsed === "object"
    ) {
      return parsed;
    }
  } catch {
    return null;
  }

  return null;
}


function RepairConfidenceBadge({
  confidence,
}) {
  if (!confidence) {
    return null;
  }

  const score = Number(
    confidence.score,
  );

  const level = String(
    confidence.level || "",
  ).toUpperCase();

  const safeScore = Number.isFinite(score)
    ? score
    : "?";

  const color =
    level === "HIGH"
      ? "#4de3a5"
      : level === "MEDIUM"
        ? "#ffd166"
        : "#ff9c9c";

  return (
    <span
      title={[
        ...(Array.isArray(confidence.reasons)
          ? confidence.reasons
          : []),
        ...(Array.isArray(confidence.deductions)
          ? confidence.deductions
          : []),
      ].join("\n")}
      style={{
        padding: "2px 7px",
        borderRadius: "999px",
        fontSize: "11px",
        fontWeight: 700,
        color,
        background: `${color}18`,
        border: `1px solid ${color}33`,
      }}
    >
      REPAIR CONFIDENCE:{" "}
      {level || "UNKNOWN"}{" "}
      {safeScore}
    </span>
  );
}


function RepairConfidenceDetails({
  confidence,
}) {
  if (!confidence) {
    return null;
  }

  const reasons = Array.isArray(
    confidence.reasons,
  )
    ? confidence.reasons
    : [];

  const deductions = Array.isArray(
    confidence.deductions,
  )
    ? confidence.deductions
    : [];

  const tracebackTargets = Array.isArray(
    confidence.traceback_targets,
  )
    ? confidence.traceback_targets
    : [];

  const changedFiles = Array.isArray(
    confidence.changed_files,
  )
    ? confidence.changed_files
    : [];

  return (
    <details
      style={{
        marginTop: "8px",
        padding: "8px",
        borderRadius: "5px",
        border:
          "1px solid rgba(120, 150, 185, 0.22)",
        background:
          "rgba(7, 15, 27, 0.45)",
      }}
    >
      <summary
        style={{
          cursor: "pointer",
          fontWeight: 700,
          opacity: 0.9,
        }}
      >
        Repair Confidence Details
      </summary>

      <div
        style={{
          marginTop: "9px",
          display: "grid",
          gap: "7px",
          fontSize: "12px",
          lineHeight: 1.45,
        }}
      >
        <div>
          <strong>Score:</strong>{" "}
          {confidence.level || "Unknown"}{" "}
          {confidence.score ?? "?"}
        </div>

        <div>
          <strong>Primary target:</strong>{" "}
          <code>
            {confidence.primary_target ||
              "None"}
          </code>
        </div>

        <div>
          <strong>
            Primary target repaired:
          </strong>{" "}
          {confidence.primary_target_repaired
            ? "Yes"
            : "No"}
        </div>

        <div>
          <strong>Changed files:</strong>{" "}
          {changedFiles.length
            ? changedFiles.join(", ")
            : "None"}
        </div>

        <div>
          <strong>Traceback targets:</strong>{" "}
          {tracebackTargets.length
            ? tracebackTargets.join(" → ")
            : "None"}
        </div>

        {reasons.length > 0 && (
          <div>
            <strong>Reasons:</strong>
            <ul
              style={{
                margin:
                  "5px 0 0 18px",
                padding: 0,
              }}
            >
              {reasons.map(
                (reason, index) => (
                  <li
                    key={`reason-${index}`}
                  >
                    {reason}
                  </li>
                ),
              )}
            </ul>
          </div>
        )}

        {deductions.length > 0 && (
          <div>
            <strong>Deductions:</strong>
            <ul
              style={{
                margin:
                  "5px 0 0 18px",
                padding: 0,
              }}
            >
              {deductions.map(
                (deduction, index) => (
                  <li
                    key={`deduction-${index}`}
                  >
                    {deduction}
                  </li>
                ),
              )}
            </ul>
          </div>
        )}
      </div>
    </details>
  );
}


function RepairHistoryPanel({
  missionId,
}) {
  const [history, setHistory] = useState([]);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState("");
  const [open, setOpen] = useState(false);

  const loadHistory = useCallback(async () => {
    setLoading(true);
    setError("");

    try {
      const response = await fetch(
        `${API_BASE}/missions/${missionId}/repair-history`,
      );

      if (!response.ok) {
        const body = await response.text();

        throw new Error(
          body ||
            `Repair history request failed: ${response.status}`,
        );
      }

      const data = await response.json();

      setHistory(
        Array.isArray(data.repair_history)
          ? data.repair_history
          : [],
      );

      setLoaded(true);
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : "Unable to load repair history.",
      );
    } finally {
      setLoading(false);
    }
  }, [missionId]);

  const toggleHistory = async () => {
    const nextOpen = !open;

    setOpen(nextOpen);

    if (nextOpen && !loaded && !loading) {
      await loadHistory();
    }
  };

  return (
    <div
      style={{
        marginBottom: "14px",
        padding: "12px",
        background: "rgba(20, 15, 8, 0.88)",
        border: "1px solid rgba(214, 163, 61, 0.55)",
        borderRadius: "7px",
      }}
    >
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          flexWrap: "wrap",
          gap: "10px",
        }}
      >
        <div>
          <strong
            style={{
              color: "#f0bd59",
              fontSize: "12px",
              textTransform: "uppercase",
              letterSpacing: "0.8px",
            }}
          >
            Builder Repair History
          </strong>

          <div
            style={{
              marginTop: "3px",
              color: "#a99d87",
              fontSize: "11px",
            }}
          >
            {loaded
              ? `${history.length} repair attempt${
                  history.length === 1 ? "" : "s"
                } recorded`
              : "Durable Builder repair history"}
          </div>
        </div>

        <div
          style={{
            display: "flex",
            gap: "7px",
            flexWrap: "wrap",
          }}
        >
          {open && (
            <button
              type="button"
              disabled={loading}
              onClick={loadHistory}
              style={{
                padding: "6px 10px",
                background: "#344052",
                color: "#dce8f4",
                border: "none",
                borderRadius: "4px",
                cursor: loading ? "wait" : "pointer",
                opacity: loading ? 0.6 : 1,
              }}
            >
              {loading ? "Loading..." : "Refresh"}
            </button>
          )}

          <button
            type="button"
            onClick={toggleHistory}
            style={{
              padding: "6px 11px",
              background: open
                ? "#6f5220"
                : "#a7741c",
              color: "white",
              border: "none",
              borderRadius: "4px",
              cursor: "pointer",
            }}
          >
            {open ? "Hide History" : "View History"}
          </button>
        </div>
      </div>

      {open && error && (
        <div
          style={{
            marginTop: "10px",
            padding: "9px",
            color: "#ff8c8c",
            background: "rgba(90, 20, 20, 0.28)",
            borderRadius: "5px",
            fontSize: "12px",
          }}
        >
          {error}
        </div>
      )}

      {open && loading && !loaded && (
        <div
          style={{
            marginTop: "11px",
            color: "#c8bda8",
            fontSize: "12px",
          }}
        >
          Loading Builder repair history...
        </div>
      )}

      {open &&
        loaded &&
        !loading &&
        history.length === 0 && (
          <div
            style={{
              marginTop: "11px",
              color: "#9f927d",
              fontSize: "12px",
            }}
          >
            No Builder repair attempts have been recorded
            for this mission.
          </div>
        )}

      {open && history.length > 0 && (
        <div
          style={{
            marginTop: "12px",
            display: "grid",
            gap: "9px",
          }}
        >
          {history.map((repair, index) => {
            const confidence =
              repair.confidence || {};

            const changedFiles = Array.isArray(
              repair.changed_files,
            )
              ? repair.changed_files
              : [];

            const tracebackTargets = Array.isArray(
              repair.traceback_targets,
            )
              ? repair.traceback_targets
              : [];

            const rollbackEvidence =
              repair.rollback_evidence &&
              typeof repair.rollback_evidence === "object"
                ? repair.rollback_evidence
                : {};

            const failedRolledBack =
              repair.outcome === "failed_rolled_back";

            const failedRollbackIncomplete =
              repair.outcome ===
              "failed_rollback_incomplete";

            const rollbackRestored =
              rollbackEvidence.restored === true;

            const rollbackErrors = Array.isArray(
              rollbackEvidence.errors,
            )
              ? rollbackEvidence.errors
              : [];

            const outcomeLabel = failedRollbackIncomplete
              ? "Failed · Rollback Incomplete"
              : failedRolledBack
                ? "Failed · Rolled Back"
                : repair.verified
                  ? "Verified Repair"
                  : "Repair Attempt";

            const outcomeColor = failedRollbackIncomplete
              ? "#ff6b6b"
              : failedRolledBack
                ? "#ffb454"
                : repair.verified
                  ? "#4de3a5"
                  : "#ffd166";

            return (
              <div
                key={repair.id}
                style={{
                  padding: "11px",
                  background: "rgba(8, 13, 20, 0.88)",
                  border:
                    "1px solid rgba(214, 163, 61, 0.28)",
                  borderRadius: "6px",
                }}
              >
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "center",
                    flexWrap: "wrap",
                    gap: "8px",
                  }}
                >
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      gap: "8px",
                      flexWrap: "wrap",
                    }}
                  >
                    <strong
                      style={{
                        color: "#f1d08b",
                        fontSize: "12px",
                      }}
                    >
                      Repair #{index + 1}
                    </strong>

                    <span
                      style={{
                        padding: "3px 7px",
                        borderRadius: "999px",
                        background: failedRollbackIncomplete
                          ? "rgba(110, 20, 20, 0.46)"
                          : failedRolledBack
                            ? "rgba(120, 62, 20, 0.42)"
                            : repair.verified
                              ? "rgba(20, 100, 70, 0.35)"
                              : "rgba(110, 85, 20, 0.35)",
                        border: `1px solid ${outcomeColor}`,
                        color: outcomeColor,
                        fontSize: "10px",
                        fontWeight: "700",
                        textTransform: "uppercase",
                        letterSpacing: "0.4px",
                      }}
                    >
                      {outcomeLabel}
                    </span>
                  </div>

                  <span
                    style={{
                      color:
                        repair.confidence_level === "High"
                          ? "#4de3a5"
                          : repair.confidence_level === "Medium"
                            ? "#ffd166"
                            : "#ff8c8c",
                      fontSize: "11px",
                      fontWeight: "700",
                    }}
                  >
                    {repair.confidence_level || "Unknown"}{" "}
                    {repair.confidence_score ?? 0}%
                  </span>
                </div>

                {repair.summary && (
                  <div
                    style={{
                      marginTop: "8px",
                      color: "#dce8f4",
                      fontSize: "12px",
                      lineHeight: 1.45,
                    }}
                  >
                    {repair.summary}
                  </div>
                )}

                <div
                  style={{
                    marginTop: "9px",
                    display: "grid",
                    gap: "5px",
                    color: "#aebccc",
                    fontSize: "11px",
                  }}
                >
                  <div>
                    <strong>Task:</strong>{" "}
                    {repair.task_position}
                  </div>

                  <div>
                    <strong>Entrypoint:</strong>{" "}
                    {repair.entrypoint || "Unknown"}
                  </div>

                  <div>
                    <strong>Primary target:</strong>{" "}
                    {repair.primary_target || "Unknown"}
                  </div>

                  <div>
                    <strong>Primary target repaired:</strong>{" "}
                    {repair.primary_target_repaired
                      ? "Yes"
                      : "No"}
                  </div>

                  <div>
                    <strong>Changed files:</strong>{" "}
                    {changedFiles.length > 0
                      ? changedFiles.join(", ")
                      : "None recorded"}
                  </div>

                  <div>
                    <strong>Traceback targets:</strong>{" "}
                    {tracebackTargets.length > 0
                      ? tracebackTargets.join(" → ")
                      : "None recorded"}
                  </div>

                  <div>
                    <strong>Verified:</strong>{" "}
                    {repair.verified ? "Yes" : "No"}
                  </div>

                  <div>
                    <strong>Outcome:</strong>{" "}
                    <span
                      style={{
                        color: outcomeColor,
                        fontWeight: "700",
                      }}
                    >
                      {outcomeLabel}
                    </span>
                  </div>

                  {(failedRolledBack ||
                    failedRollbackIncomplete) && (
                    <>
                      <div>
                        <strong>Rollback restored:</strong>{" "}
                        {rollbackRestored ? "Yes" : "No"}
                      </div>

                      <div>
                        <strong>Rollback files:</strong>{" "}
                        {Array.isArray(rollbackEvidence.files)
                          ? rollbackEvidence.files.length
                          : 0}
                      </div>

                      {failedRollbackIncomplete && (
                        <div>
                          <strong>Rollback errors:</strong>{" "}
                          {rollbackErrors.length}
                        </div>
                      )}
                    </>
                  )}

                  {repair.created_at && (
                    <div>
                      <strong>Recorded:</strong>{" "}
                      {repair.created_at}
                    </div>
                  )}
                </div>

                {failedRollbackIncomplete &&
                  rollbackErrors.length > 0 && (
                    <div
                      style={{
                        marginTop: "9px",
                        padding: "9px",
                        background:
                          "rgba(95, 18, 18, 0.32)",
                        border:
                          "1px solid rgba(255, 107, 107, 0.28)",
                        borderRadius: "5px",
                        color: "#ffb3b3",
                        fontSize: "11px",
                      }}
                    >
                      <strong>
                        Rollback failure details:
                      </strong>

                      <ul
                        style={{
                          margin: "5px 0 0",
                          paddingLeft: "18px",
                        }}
                      >
                        {rollbackErrors.map(
                          (
                            rollbackError,
                            errorIndex,
                          ) => (
                            <li
                              key={errorIndex}
                              style={{
                                marginBottom: "3px",
                              }}
                            >
                              {String(
                                rollbackError,
                              )}
                            </li>
                          ),
                        )}
                      </ul>
                    </div>
                  )}

                {Array.isArray(confidence.reasons) &&
                  confidence.reasons.length > 0 && (
                    <div
                      style={{
                        marginTop: "9px",
                        paddingTop: "8px",
                        borderTop:
                          "1px solid rgba(214, 163, 61, 0.18)",
                        color: "#bfcbd7",
                        fontSize: "11px",
                      }}
                    >
                      <strong>Confidence reasons:</strong>

                      <ul
                        style={{
                          margin: "5px 0 0",
                          paddingLeft: "18px",
                        }}
                      >
                        {confidence.reasons.map(
                          (reason, reasonIndex) => (
                            <li
                              key={reasonIndex}
                              style={{
                                marginBottom: "3px",
                              }}
                            >
                              {String(reason)}
                            </li>
                          ),
                        )}
                      </ul>
                    </div>
                  )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}


function parseWorkspaceExecutionResult(result) {
  if (
    typeof result !== "string" ||
    !result.includes("WORKSPACE EXECUTION:")
  ) {
    return null;
  }

  const artifactMatch = result.match(
    /^Artifact:\s*(.+)$/m,
  );

  const exitCodeMatch = result.match(
    /^Exit code:\s*(-?\d+)$/m,
  );

  const stdoutMatch = result.match(
    /^Stdout:\s*(.*)$/m,
  );

  const repairMatch = result.match(
    /AUTO REPAIR:\s*SUCCESS\s*\n([^\n]*)/,
  );

  const repairConfidence = parseJsonEvidenceBlock(
    result,
    "REPAIR CONFIDENCE:\n",
    [
      "\n\nVERIFIED EXECUTION EVIDENCE:",
    ],
  );

  return {
    verified: result.includes(
      "WORKSPACE EXECUTION: VERIFIED",
    ),
    artifact: artifactMatch
      ? artifactMatch[1].trim()
      : "",
    exitCode: exitCodeMatch
      ? Number(exitCodeMatch[1])
      : null,
    stdout: stdoutMatch
      ? stdoutMatch[1].trim()
      : "",
    repaired: Boolean(repairMatch),
    repairSummary: repairMatch
      ? repairMatch[1].trim()
      : "",
    repairConfidence,
    raw: result,
  };
}


function parseBuilderAutoExecutionResult(result) {
  if (
    typeof result !== "string" ||
    !result.includes("AUTO PROJECT EXECUTION:")
  ) {
    return null;
  }

  const verified = result.includes(
    "AUTO PROJECT EXECUTION: VERIFIED",
  );

  const deferred = result.includes(
    "AUTO PROJECT EXECUTION: DEFERRED",
  );

  const failed =
    !verified &&
    !deferred &&
    result.includes("AUTO PROJECT EXECUTION:");

  const entrypointMatch = result.match(
    /^Entrypoint:\s*(.*)$/m,
  );

  const exitCodeMatch = result.match(
    /^Exit code:\s*(-?\d+)$/m,
  );

  const stdoutMatch = result.match(
    /^Stdout:\s*(.*)$/m,
  );

  const reasonMatch = result.match(
    /^Reason:\s*(.*)$/m,
  );

  const repairMatch = result.match(
    /AUTO REPAIR:\s*SUCCESS\s*\n([^\n]*)/,
  );

  const repairConfidence = parseJsonEvidenceBlock(
    result,
    "AUTO REPAIR CONFIDENCE:\n",
    [
      "\n\nVERIFIED AUTO EXECUTION EVIDENCE:",
      "\nVERIFIED AUTO EXECUTION EVIDENCE:",
    ],
  );

  return {
    verified,
    deferred,
    failed,
    repaired: Boolean(repairMatch),
    repairSummary: repairMatch
      ? repairMatch[1].trim()
      : "",
    repairConfidence,
    entrypoint: entrypointMatch
      ? entrypointMatch[1].trim()
      : "",
    exitCode: exitCodeMatch
      ? Number(exitCodeMatch[1])
      : null,
    stdout: stdoutMatch
      ? stdoutMatch[1].trim()
      : "",
    reason: reasonMatch
      ? reasonMatch[1].trim()
      : "",
    raw: result,
  };
}


function BuilderAutoExecutionEvidence({ result }) {
  const execution = parseBuilderAutoExecutionResult(
    result,
  );

  if (!execution) {
    return null;
  }

  const statusColor = execution.verified
    ? "#4de3a5"
    : execution.deferred
      ? "#ffd166"
      : "#ff7b7b";

  const background = execution.verified
    ? "rgba(77, 227, 165, 0.08)"
    : execution.deferred
      ? "rgba(255, 209, 102, 0.08)"
      : "rgba(255, 123, 123, 0.08)";

  const border = execution.verified
    ? "1px solid rgba(77, 227, 165, 0.30)"
    : execution.deferred
      ? "1px solid rgba(255, 209, 102, 0.30)"
      : "1px solid rgba(255, 123, 123, 0.30)";

  const statusLabel = execution.verified
    ? "AUTO VERIFIED ✓"
    : execution.deferred
      ? "AUTO RUN DEFERRED"
      : "AUTO RUN FAILED";

  return (
    <div
      style={{
        marginTop: "10px",
        padding: "12px",
        borderRadius: "6px",
        background,
        border,
      }}
    >
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: "8px",
          flexWrap: "wrap",
          marginBottom: "9px",
        }}
      >
        <strong>Builder Agent</strong>

        <span
          style={{
            padding: "2px 7px",
            borderRadius: "999px",
            fontSize: "11px",
            fontWeight: 700,
            color: statusColor,
            background: `${statusColor}18`,
          }}
        >
          {statusLabel}
        </span>

        {execution.repaired && (
          <span
            style={{
              padding: "2px 7px",
              borderRadius: "999px",
              fontSize: "11px",
              fontWeight: 700,
              color: "#55a7ff",
              background:
                "rgba(85, 167, 255, 0.12)",
            }}
          >
            AUTO REPAIR ✓
          </span>
        )}

        <RepairConfidenceBadge
          confidence={
            execution.repairConfidence
          }
        />
      </div>

      {execution.entrypoint && (
        <div style={{ marginBottom: "5px" }}>
          <strong>Entrypoint:</strong>{" "}
          <code>{execution.entrypoint}</code>
        </div>
      )}

      {execution.exitCode !== null && (
        <div style={{ marginBottom: "5px" }}>
          <strong>Exit code:</strong>{" "}
          {execution.exitCode}
        </div>
      )}

      {execution.stdout && (
        <div style={{ marginBottom: "5px" }}>
          <strong>Output:</strong>{" "}
          <code>{execution.stdout}</code>
        </div>
      )}

      {execution.repaired && (
        <div
          style={{
            marginTop: "8px",
            padding: "8px",
            borderRadius: "4px",
            color: "#9cc7ff",
            background:
              "rgba(85, 167, 255, 0.07)",
          }}
        >
          <strong>Builder Repair:</strong>{" "}
          {execution.repairSummary ||
            "Entrypoint repaired and retested successfully."}
        </div>
      )}

      <RepairConfidenceDetails
        confidence={
          execution.repairConfidence
        }
      />

      {execution.reason && (
        <div
          style={{
            marginTop: "8px",
            padding: "8px",
            borderRadius: "4px",
            color: "#ffd166",
            background:
              "rgba(255, 209, 102, 0.07)",
          }}
        >
          <strong>Deferred:</strong>{" "}
          {execution.reason}
        </div>
      )}

      <details style={{ marginTop: "10px" }}>
        <summary
          style={{
            cursor: "pointer",
            opacity: 0.8,
          }}
        >
          Builder Auto-Run Evidence
        </summary>

        <pre
          style={{
            marginTop: "8px",
            padding: "10px",
            overflowX: "auto",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
            fontSize: "11px",
            lineHeight: 1.45,
            background: "rgba(0, 0, 0, 0.20)",
            borderRadius: "4px",
          }}
        >
          {execution.raw}
        </pre>
      </details>
    </div>
  );
}


function WorkspaceExecutionEvidence({ result }) {
  const execution = parseWorkspaceExecutionResult(result);

  if (!execution) {
    return null;
  }

  return (
    <div
      style={{
        marginTop: "10px",
        padding: "12px",
        borderRadius: "6px",
        background: execution.verified
          ? "rgba(77, 227, 165, 0.08)"
          : "rgba(255, 123, 123, 0.08)",
        border: execution.verified
          ? "1px solid rgba(77, 227, 165, 0.30)"
          : "1px solid rgba(255, 123, 123, 0.30)",
      }}
    >
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: "8px",
          flexWrap: "wrap",
          marginBottom: "9px",
        }}
      >
        <strong>Workspace Executor</strong>

        <span
          style={{
            padding: "2px 7px",
            borderRadius: "999px",
            fontSize: "11px",
            fontWeight: 700,
            color: execution.verified
              ? "#4de3a5"
              : "#ff7b7b",
            background: execution.verified
              ? "rgba(77, 227, 165, 0.12)"
              : "rgba(255, 123, 123, 0.12)",
          }}
        >
          {execution.verified
            ? "VERIFIED ✓"
            : "FAILED"}
        </span>

        {execution.repaired && (
          <span
            style={{
              padding: "2px 7px",
              borderRadius: "999px",
              fontSize: "11px",
              fontWeight: 700,
              color: "#55a7ff",
              background:
                "rgba(85, 167, 255, 0.12)",
            }}
          >
            AUTO REPAIR ✓
          </span>
        )}


        <RepairConfidenceBadge
          confidence={
            execution.repairConfidence
          }
        />
      </div>

      {execution.artifact && (
        <div style={{ marginBottom: "5px" }}>
          <strong>Artifact:</strong>{" "}
          <code>{execution.artifact}</code>
        </div>
      )}

      {execution.exitCode !== null && (
        <div style={{ marginBottom: "5px" }}>
          <strong>Exit code:</strong>{" "}
          {execution.exitCode}
        </div>
      )}

      {execution.stdout && (
        <div style={{ marginBottom: "5px" }}>
          <strong>Output:</strong>{" "}
          <code>{execution.stdout}</code>
        </div>
      )}

      {execution.repaired && (
        <div
          style={{
            marginTop: "8px",
            padding: "8px",
            borderRadius: "4px",
            background:
              "rgba(85, 167, 255, 0.07)",
          }}
        >
          <strong>Builder Repair:</strong>{" "}
          {execution.repairSummary ||
            "Artifact repaired and retested successfully."}
        </div>
      )}

      <RepairConfidenceDetails
        confidence={
          execution.repairConfidence
        }
      />

      <details style={{ marginTop: "10px" }}>
        <summary
          style={{
            cursor: "pointer",
            opacity: 0.8,
          }}
        >
          Execution Evidence
        </summary>

        <pre
          style={{
            marginTop: "8px",
            padding: "10px",
            overflowX: "auto",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
            fontSize: "11px",
            lineHeight: 1.45,
            background: "rgba(0, 0, 0, 0.20)",
            borderRadius: "4px",
          }}
        >
          {execution.raw}
        </pre>
      </details>
    </div>
  );
}


export default function MissionQueue() {
  const [missions, setMissions] = useState([]);
  const [missionSearch, setMissionSearch] = useState("");
  const [showMissionHistory, setShowMissionHistory] =
    useState(false);
  const [runningMissionId, setRunningMissionId] = useState(null);
  const [executingMissionId, setExecutingMissionId] =
    useState(null);
  const [workerActionMissionId, setWorkerActionMissionId] =
    useState(null);
  const [reporterActionMissionId, setReporterActionMissionId] =
    useState(null);
  const [approvalActionMissionId, setApprovalActionMissionId] =
    useState(null);

  const [openDetailsId, setOpenDetailsId] = useState(null);
  const [openPlanId, setOpenPlanId] = useState(null);
  const [openResearchId, setOpenResearchId] = useState(null);
  const [openTasksId, setOpenTasksId] = useState(null);
  const [openDeliverableId, setOpenDeliverableId] = useState(null);
  const [openWorkspaceId, setOpenWorkspaceId] = useState(null);

  const [missionDetails, setMissionDetails] = useState({});
  const [plans, setPlans] = useState({});
  const [approvalByMission, setApprovalByMission] = useState({});
  const [researchByMission, setResearchByMission] = useState({});
  const [tasksByMission, setTasksByMission] = useState({});
  const [deliverablesByMission, setDeliverablesByMission] =
    useState({});
  const [recoveryByMission, setRecoveryByMission] = useState({});

  const [replanByMission, setReplanByMission] = useState({});
  const [replanAdvisoryByMission, setReplanAdvisoryByMission] =
    useState({});
  const [replanActionMissionId, setReplanActionMissionId] =
    useState(null);

  const [errors, setErrors] = useState({});
  const [worker, setWorker] = useState(EMPTY_WORKER);


  const loadMissions = useCallback(async () => {
    try {
      const response = await fetch(`${API_BASE}/missions/`);
      const data = await response.json().catch(() => []);

      if (!response.ok) {
        throw new Error("Failed to load missions.");
      }

      setMissions(
        data.map((mission) => ({
          id: mission.id,
          name: mission.title,
          status: mission.status,
          agent: mission.agent,
          priority: mission.priority,
          progress: mission.progress ?? 0,
        })),
      );
    } catch (error) {
      console.error("Mission loading error:", error);
    }
  }, []);


  const loadMissionDetails = useCallback(async (missionId) => {
    const response = await fetch(
      `${API_BASE}/missions/${missionId}`,
    );

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      throw new Error(
        data.detail || "Failed to load mission details.",
      );
    }

    setMissionDetails((current) => ({
      ...current,
      [missionId]: data,
    }));

    return data;
  }, []);


  const loadDeliverable = useCallback(async (missionId) => {
    const response = await fetch(
      `${API_BASE}/missions/${missionId}/deliverable`,
    );

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      throw new Error(
        data.detail || "No final deliverable was found.",
      );
    }

    setDeliverablesByMission((current) => ({
      ...current,
      [missionId]: data,
    }));

    return data;
  }, []);


  const loadReplanAdvisory = useCallback(async (missionId) => {
    const data = await getMissionReplanAdvisory(missionId);
    const advisory = data.advisory || null;

    setReplanAdvisoryByMission((current) => ({
      ...current,
      [missionId]: advisory,
    }));

    return advisory;
  }, []);

  const loadTasks = useCallback(async (missionId) => {
    const response = await fetch(
      `${API_BASE}/missions/${missionId}/tasks`,
    );

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      throw new Error(
        data.detail || "Failed to load mission tasks.",
      );
    }

    const tasks = data.tasks || [];

    setTasksByMission((current) => ({
      ...current,
      [missionId]: tasks,
    }));

    try {
      await loadReplanAdvisory(missionId);
    } catch (error) {
      console.error(
        "Mission replan advisory loading error:",
        error,
      );
    }

    return tasks;
  }, [loadReplanAdvisory]);


  const loadPlan = useCallback(async (missionId) => {
    const response = await fetch(
      `${API_BASE}/missions/${missionId}/plan`,
    );

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      throw new Error(
        data.detail || "No saved plan was found.",
      );
    }

    setPlans((current) => ({
      ...current,
      [missionId]: data,
    }));

    return data;
  }, []);


  const loadApprovalStatus = useCallback(async (missionId) => {
    const response = await fetch(
      `${API_BASE}/missions/${missionId}/approval-status`,
    );

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      throw new Error(
        data.detail || "Failed to load plan approval status.",
      );
    }

    const approval = data.approval || {};

    setApprovalByMission((current) => ({
      ...current,
      [missionId]: approval,
    }));

    return approval;
  }, []);


  const loadResearch = useCallback(async (missionId) => {
    const response = await fetch(
      `${API_BASE}/missions/${missionId}/research`,
    );

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      throw new Error(
        data.detail ||
          "No saved research was found.",
      );
    }

    setResearchByMission((current) => ({
      ...current,
      [missionId]: data,
    }));

    return data;
  }, []);


  const loadRecoveryStatus = useCallback(
    async (missionId) => {
      const response = await fetch(
        `${API_BASE}/missions/${missionId}/recovery-status`,
      );

      const data = await response
        .json()
        .catch(() => ({}));

      if (!response.ok) {
        throw new Error(
          data.detail ||
            "Failed to load mission recovery status.",
        );
      }

      setRecoveryByMission((current) => ({
        ...current,
        [missionId]: data,
      }));

      return data;
    },
    [],
  );


  const loadWorkerStatus = useCallback(async (missionId) => {
    const response = await fetch(
      `${API_BASE}/missions/${missionId}/worker/status`,
    );

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      throw new Error(
        data.detail || "Failed to load worker status.",
      );
    }

    const nextWorker = data.worker || EMPTY_WORKER;
    setWorker(nextWorker);

    return nextWorker;
  }, []);


  useEffect(() => {
    loadMissions();

    const timer = setInterval(loadMissions, 5000);

    async function handleMissionChange(event) {
      await loadMissions();

      const missionId = Number(
        event?.detail?.missionId,
      );
      const panel = event?.detail?.panel;

      if (
        !Number.isInteger(missionId) ||
        missionId < 1 ||
        !panel
      ) {
        return;
      }

      setMissionSearch("");
      setShowMissionHistory(true);

      setErrors((current) => ({
        ...current,
        [missionId]: "",
      }));

      setOpenDetailsId(null);
      setOpenPlanId(null);
      setOpenResearchId(null);
      setOpenTasksId(null);
      setOpenDeliverableId(null);
      setOpenWorkspaceId(null);

      try {
        if (panel === "details") {
          await Promise.all([
            loadMissionDetails(missionId),
            loadTasks(missionId),
          ]);
          setOpenDetailsId(missionId);
        } else if (panel === "plan") {
          await loadPlan(missionId);
          setOpenPlanId(missionId);
        } else if (panel === "research") {
          await loadResearch(missionId);
          setOpenResearchId(missionId);
        } else if (panel === "tasks") {
          await loadTasks(missionId);
          setOpenTasksId(missionId);
        } else if (panel === "deliverable") {
          await loadDeliverable(missionId);
          setOpenDeliverableId(missionId);
        }

        window.setTimeout(() => {
          document
            .getElementById(`mission-${missionId}`)
            ?.scrollIntoView({
              behavior: "smooth",
              block: "start",
            });
        }, 100);
      } catch (error) {
        setErrors((current) => ({
          ...current,
          [missionId]:
            error?.message ||
            "Failed to open the requested panel.",
        }));
      }
    }

    window.addEventListener(
      "nuttz:missions-changed",
      handleMissionChange,
    );

    return () => {
      clearInterval(timer);

      window.removeEventListener(
        "nuttz:missions-changed",
        handleMissionChange,
      );
    };
  }, [
    loadDeliverable,
    loadMissionDetails,
    loadMissions,
    loadPlan,
    loadResearch,
    loadTasks,
  ]);


  const recoveryMissionIds = missions
    .filter((mission) =>
      [
        "Pending",
        "Running",
        "Blocked",
        "Interrupted",
        "Report Error",
      ].includes(mission.status),
    )
    .map((mission) => mission.id);

  const recoveryMissionKey =
    recoveryMissionIds.join(",");


  useEffect(() => {
    if (!recoveryMissionKey) {
      return undefined;
    }

    let cancelled = false;

    async function refreshRecoveryStatuses() {
      const missionIds = recoveryMissionKey
        .split(",")
        .filter(Boolean)
        .map(Number);

      await Promise.allSettled(
        missionIds.map(async (missionId) => {
          try {
            const data = await loadRecoveryStatus(
              missionId,
            );

            if (cancelled) {
              return;
            }

            return data;
          } catch (error) {
            console.error(
              `Recovery status error for mission ${missionId}:`,
              error,
            );
          }
        }),
      );
    }

    refreshRecoveryStatuses();

    const timer = setInterval(
      refreshRecoveryStatuses,
      5000,
    );

    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [
    recoveryMissionKey,
    loadRecoveryStatus,
  ]);


  const replanAdvisoryMissionKey = missions
    .filter((mission) => mission.status !== "Completed")
    .map((mission) => mission.id)
    .join(",");

  useEffect(() => {
    if (!replanAdvisoryMissionKey) {
      return undefined;
    }

    let cancelled = false;

    async function refreshReplanAdvisories() {
      const missionIds = replanAdvisoryMissionKey
        .split(",")
        .filter(Boolean)
        .map(Number);

      await Promise.allSettled(
        missionIds.map(async (missionId) => {
          if (cancelled) {
            return;
          }

          try {
            await loadReplanAdvisory(missionId);
          } catch (error) {
            console.error(
              `Replan advisory error for mission ${missionId}:`,
              error,
            );
          }
        }),
      );
    }

    refreshReplanAdvisories();

    const timer = setInterval(
      refreshReplanAdvisories,
      30000,
    );

    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [replanAdvisoryMissionKey, loadReplanAdvisory]);


  const statusProbeMissionId = missions[0]?.id;


  useEffect(() => {
    if (!statusProbeMissionId) {
      return undefined;
    }

    let cancelled = false;

    async function refreshWorker() {
      try {
        const nextWorker = await loadWorkerStatus(
          statusProbeMissionId,
        );

        if (cancelled) {
          return;
        }

        if (nextWorker.mission_id) {
          await Promise.all([
            loadMissions(),
            loadTasks(nextWorker.mission_id),
          ]);
        }
      } catch (error) {
        console.error("Worker status error:", error);
      }
    }

    refreshWorker();

    const timer = setInterval(refreshWorker, 3000);

    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [
    loadMissions,
    loadTasks,
    loadWorkerStatus,
    statusProbeMissionId,
  ]);


  async function runMission(missionId) {
    setRunningMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const response = await fetch(
        `${API_BASE}/missions/${missionId}/run`,
        {
          method: "POST",
        },
      );

      const data = await response.json().catch(() => ({}));

      if (!response.ok) {
        throw new Error(
          data.detail || "Planner Agent failed to start.",
        );
      }

      if (data.planner) {
        setPlans((current) => ({
          ...current,
          [missionId]: data.planner,
        }));
      }

      if (data.tasks) {
        setTasksByMission((current) => ({
          ...current,
          [missionId]: data.tasks,
        }));
      }

      setOpenPlanId(null);
      setOpenTasksId(missionId);
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));
    } finally {
      setRunningMissionId(null);
      await loadMissions();
    }
  }


  async function toggleDetails(missionId) {
    if (openDetailsId === missionId) {
      setOpenDetailsId(null);
      return;
    }

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    setOpenPlanId(null);
    setOpenResearchId(null);
    setOpenTasksId(null);
    setOpenDeliverableId(null);
    setOpenWorkspaceId(null);

    try {
      await Promise.all([
        loadMissionDetails(missionId),
        loadTasks(missionId),
      ]);

      setOpenDetailsId(missionId);
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));
    }
  }


  async function retryReporter(missionId) {
    setReporterActionMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const response = await fetch(
        `${API_BASE}/missions/${missionId}/deliverable`,
        {
          method: "POST",
        },
      );

      const data = await response.json().catch(() => ({}));

      if (!response.ok) {
        throw new Error(
          data.detail || "Reporter failed to create the deliverable.",
        );
      }

      const deliverable = data.deliverable;

      if (!deliverable) {
        throw new Error(
          "Reporter completed without returning a deliverable.",
        );
      }

      setDeliverablesByMission((current) => ({
        ...current,
        [missionId]: deliverable,
      }));

      setOpenDetailsId(null);
      setOpenPlanId(null);
      setOpenResearchId(null);
      setOpenTasksId(null);
      setOpenDeliverableId(missionId);

      await loadMissions();
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));

      await loadMissions();
    } finally {
      setReporterActionMissionId(null);
    }
  }


  async function regenerateReporter(missionId) {
    setReporterActionMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const response = await fetch(
        `${API_BASE}/missions/${missionId}/deliverable/regenerate`,
        {
          method: "POST",
        },
      );

      const data = await response.json().catch(() => ({}));

      if (!response.ok) {
        throw new Error(
          data.detail || "Reporter failed to regenerate the report.",
        );
      }

      const deliverable = data.deliverable;

      if (!deliverable) {
        throw new Error(
          "Reporter completed without returning a deliverable.",
        );
      }

      setDeliverablesByMission((current) => ({
        ...current,
        [missionId]: deliverable,
      }));

      setOpenDetailsId(null);
      setOpenPlanId(null);
      setOpenResearchId(null);
      setOpenTasksId(null);
      setOpenWorkspaceId(null);
      setOpenDeliverableId(missionId);

      await loadMissions();
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));
    } finally {
      setReporterActionMissionId(null);
    }
  }


  async function toggleDeliverable(missionId) {
    if (openDeliverableId === missionId) {
      setOpenDeliverableId(null);
      setOpenWorkspaceId(null);
      return;
    }

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    setOpenDetailsId(null);
    setOpenPlanId(null);
    setOpenResearchId(null);
    setOpenTasksId(null);

    if (deliverablesByMission[missionId]) {
      setOpenDeliverableId(missionId);
      return;
    }

    try {
      await loadDeliverable(missionId);
      setOpenDeliverableId(missionId);
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));
    }
  }


  async function approvePlan(missionId) {
    setApprovalActionMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const response = await fetch(
        `${API_BASE}/missions/${missionId}/approve`,
        {
          method: "POST",
        },
      );

      const data = await response.json().catch(() => ({}));

      if (!response.ok) {
        throw new Error(
          data.detail || "Failed to approve mission plan.",
        );
      }

      const approval = data.approval || {};

      setApprovalByMission((current) => ({
        ...current,
        [missionId]: approval,
      }));

      await loadTasks(missionId);
      await loadMissions();
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));
    } finally {
      setApprovalActionMissionId(null);
    }
  }


  async function togglePlan(missionId) {
    if (openPlanId === missionId) {
      setOpenPlanId(null);
      return;
    }

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    setOpenDetailsId(null);
    setOpenResearchId(null);
    setOpenTasksId(null);

    try {
      if (plans[missionId]) {
        await loadApprovalStatus(missionId);
        setOpenPlanId(missionId);
        return;
      }

      await Promise.all([
        loadPlan(missionId),
        loadApprovalStatus(missionId),
      ]);

      setOpenPlanId(missionId);
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));
    }
  }


  async function toggleResearch(missionId) {
    if (openResearchId === missionId) {
      setOpenResearchId(null);
      return;
    }

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    setOpenDetailsId(null);
    setOpenPlanId(null);
    setOpenTasksId(null);

    if (researchByMission[missionId]) {
      setOpenResearchId(missionId);
      return;
    }

    try {
      const response = await fetch(
        `${API_BASE}/missions/${missionId}/research`,
      );

      const data = await response.json().catch(() => ({}));

      if (!response.ok) {
        throw new Error(
          data.detail || "No saved research was found.",
        );
      }

      setResearchByMission((current) => ({
        ...current,
        [missionId]: data,
      }));

      setOpenResearchId(missionId);
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));
    }
  }


  async function toggleTasks(missionId) {
    if (openTasksId === missionId) {
      setOpenTasksId(null);
      return;
    }

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    setOpenDetailsId(null);
    setOpenPlanId(null);
    setOpenResearchId(null);

    try {
      await loadTasks(missionId);
      setOpenTasksId(missionId);
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));
    }
  }


  async function generateReplanProposal(
    missionId,
    {
      completedWork = "",
      triggeringEvidence = "",
      reason = "",
    } = {},
  ) {
    setReplanActionMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const data = await proposeMissionReplan(
        missionId,
        {
          completedWork,
          triggeringEvidence,
          reason,
        },
      );

      setReplanByMission((current) => ({
        ...current,
        [missionId]: {
          proposal: data.proposal || null,
          preview: data.preview || null,
          reason,
          triggeringEvidence,
        },
      }));

      return data;
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]:
          error?.message ||
          "Failed to generate mission replan proposal.",
      }));

      return null;
    } finally {
      setReplanActionMissionId(null);
    }
  }


  async function applyReplanProposal(missionId) {
    const replan = replanByMission[missionId];
    const proposal = replan?.proposal;
    const preview = replan?.preview;

    const replacementPlan = String(
      proposal?.replacement_plan ||
        preview?.replacement_plan ||
        "",
    ).trim();

    const stateFingerprint = String(
      preview?.state_fingerprint || "",
    ).trim();

    const proposalFingerprint = String(
      preview?.proposal_fingerprint || "",
    ).trim();

    if (
      !replacementPlan ||
      !stateFingerprint ||
      !proposalFingerprint
    ) {
      setErrors((current) => ({
        ...current,
        [missionId]:
          "Generate and review a valid replan proposal before applying it.",
      }));

      return null;
    }

    setReplanActionMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const data = await applyMissionReplan(
        missionId,
        {
          replacementPlan,
          stateFingerprint,
          proposalFingerprint,
          reason: replan?.reason || "",
          triggeringEvidence:
            replan?.triggeringEvidence || "",
        },
      );

      setTasksByMission((current) => ({
        ...current,
        [missionId]: data.tasks || [],
      }));

      // A successful replan always requires fresh approval.
      // Never retain approval from the previous executable plan.
      setApprovalByMission((current) => ({
        ...current,
        [missionId]: { approved: false },
      }));

      setReplanByMission((current) => {
        const next = { ...current };
        delete next[missionId];
        return next;
      });

      setOpenPlanId(missionId);
      setOpenTasksId(null);

      await Promise.all([
        loadMissions(),
        loadPlan(missionId),
        loadTasks(missionId),
        loadApprovalStatus(missionId),
      ]);

      return data;
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]:
          error?.message ||
          "Failed to apply mission replan.",
      }));

      return null;
    } finally {
      setReplanActionMissionId(null);
    }
  }


  async function executeNextTask(missionId) {
    setExecutingMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const response = await fetch(
        `${API_BASE}/missions/${missionId}/execute-next`,
        {
          method: "POST",
        },
      );

      const data = await response.json().catch(() => ({}));

      if (!response.ok) {
        throw new Error(
          data.detail || "Executor Agent failed.",
        );
      }

      setTasksByMission((current) => ({
        ...current,
        [missionId]: data.tasks || [],
      }));

      setOpenPlanId(null);
      setOpenTasksId(missionId);

      await loadMissions();
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));

      await loadTasks(missionId).catch(() => {});
      await loadMissions();
    } finally {
      setExecutingMissionId(null);
    }
  }


  async function retryErrorTask(missionId) {
    setWorkerActionMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const resetResponse = await fetch(
        `${API_BASE}/missions/${missionId}/tasks/reset-error`,
        {
          method: "POST",
        },
      );

      const resetData = await resetResponse
        .json()
        .catch(() => ({}));

      if (!resetResponse.ok) {
        throw new Error(
          resetData.detail || "Error task reset failed.",
        );
      }

      const workerResponse = await fetch(
        `${API_BASE}/missions/${missionId}/worker/start?delay_seconds=2`,
        {
          method: "POST",
        },
      );

      const workerData = await workerResponse
        .json()
        .catch(() => ({}));

      if (!workerResponse.ok) {
        throw new Error(
          workerData.detail ||
            "Task was reset, but the worker failed to resume.",
        );
      }

      setWorker(workerData.worker || EMPTY_WORKER);

      setTasksByMission((current) => ({
        ...current,
        [missionId]: resetData.tasks || [],
      }));

      setOpenDetailsId(null);
      setOpenPlanId(null);
      setOpenResearchId(null);
      setOpenDeliverableId(null);
      setOpenWorkspaceId(null);
      setOpenTasksId(missionId);

      await loadRecoveryStatus(missionId).catch(() => {});
      await loadMissions();
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));

      await loadTasks(missionId).catch(() => {});
      await loadRecoveryStatus(missionId).catch(() => {});
      await loadMissions();
    } finally {
      setWorkerActionMissionId(null);
    }
  }


  async function retryBlockedTask(missionId) {
    setWorkerActionMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const resetResponse = await fetch(
        `${API_BASE}/missions/${missionId}/tasks/reset-blocked`,
        {
          method: "POST",
        },
      );

      const resetData = await resetResponse
        .json()
        .catch(() => ({}));

      if (!resetResponse.ok) {
        throw new Error(
          resetData.detail || "Blocked task reset failed.",
        );
      }

      const workerResponse = await fetch(
        `${API_BASE}/missions/${missionId}/worker/start?delay_seconds=2`,
        {
          method: "POST",
        },
      );

      const workerData = await workerResponse
        .json()
        .catch(() => ({}));

      if (!workerResponse.ok) {
        throw new Error(
          workerData.detail ||
            "Task was reset, but the worker failed to resume.",
        );
      }

      setWorker(workerData.worker || EMPTY_WORKER);
      setTasksByMission((current) => ({
        ...current,
        [missionId]: resetData.tasks || [],
      }));

      setOpenDetailsId(null);
      setOpenPlanId(null);
      setOpenResearchId(null);
      setOpenDeliverableId(null);
      setOpenWorkspaceId(null);
      setOpenTasksId(missionId);

      await Promise.all([
        loadMissions(),
        loadTasks(missionId),
      ]);
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));

      await loadTasks(missionId).catch(() => {});
      await loadMissions();
    } finally {
      setWorkerActionMissionId(null);
    }
  }


  async function reclaimOrphanedTask(missionId) {
    setWorkerActionMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const response = await fetch(
        `${API_BASE}/missions/${missionId}/recovery/reclaim-orphan?delay_seconds=2`,
        {
          method: "POST",
        },
      );

      const data = await response
        .json()
        .catch(() => ({}));

      if (!response.ok) {
        throw new Error(
          data.detail ||
            "Orphaned mission recovery failed.",
        );
      }

      setWorker(data.worker || EMPTY_WORKER);

      setTasksByMission((current) => ({
        ...current,
        [missionId]: data.tasks || [],
      }));

      if (data.success) {
        setRecoveryByMission((current) => ({
          ...current,
          [missionId]: {
            ...(current[missionId] || {}),
            mission_id: missionId,
            mission_status: "Running",
            recovery: {
              state: "worker_owned",
              operator_action_required: false,
              can_resume: false,
              message:
                "Orphaned task reclaimed. Autonomous Worker recovery is starting.",
            },
            lease: data.lease || null,
            worker: data.worker || EMPTY_WORKER,
          },
        }));
      }

      setOpenDetailsId(null);
      setOpenPlanId(null);
      setOpenResearchId(null);
      setOpenDeliverableId(null);
      setOpenWorkspaceId(null);
      setOpenTasksId(missionId);

      await Promise.all([
        loadMissions(),
        loadTasks(missionId),
        loadRecoveryStatus(missionId),
      ]);

    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));

      await Promise.allSettled([
        loadMissions(),
        loadTasks(missionId),
        loadRecoveryStatus(missionId),
      ]);

    } finally {
      setWorkerActionMissionId(null);
    }
  }


  async function resumeInterruptedTask(missionId) {
    setWorkerActionMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const response = await fetch(
        `${API_BASE}/missions/${missionId}/recovery/resume?delay_seconds=2`,
        {
          method: "POST",
        },
      );

      const data = await response
        .json()
        .catch(() => ({}));

      if (!response.ok) {
        throw new Error(
          data.detail ||
            "Interrupted mission recovery failed.",
        );
      }

      setWorker(data.worker || EMPTY_WORKER);

      setTasksByMission((current) => ({
        ...current,
        [missionId]: data.tasks || [],
      }));

      if (data.success) {
        setRecoveryByMission((current) => ({
          ...current,
          [missionId]: {
            ...(current[missionId] || {}),
            mission_id: missionId,
            mission_status: "Running",
            recovery: {
              state: "worker_owned",
              operator_action_required: false,
              can_resume: false,
              message:
                "Autonomous Worker recovery is starting.",
            },
            lease: data.lease || null,
            worker: data.worker || EMPTY_WORKER,
          },
        }));
      }

      setOpenDetailsId(null);
      setOpenPlanId(null);
      setOpenResearchId(null);
      setOpenDeliverableId(null);
      setOpenWorkspaceId(null);
      setOpenTasksId(missionId);

      await Promise.all([
        loadMissions(),
        loadTasks(missionId),
        loadRecoveryStatus(missionId),
      ]);

    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));

      await Promise.allSettled([
        loadMissions(),
        loadTasks(missionId),
        loadRecoveryStatus(missionId),
      ]);

    } finally {
      setWorkerActionMissionId(null);
    }
  }


  function toggleWorkspace(missionId) {
    if (openWorkspaceId === missionId) {
      setOpenWorkspaceId(null);
      return;
    }

    setOpenDetailsId(null);
    setOpenPlanId(null);
    setOpenResearchId(null);
    setOpenTasksId(null);
    setOpenDeliverableId(null);
    setOpenWorkspaceId(missionId);
  }


  async function startAutonomousWorker(missionId) {
    setWorkerActionMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const response = await fetch(
        `${API_BASE}/missions/${missionId}/worker/start?delay_seconds=2`,
        {
          method: "POST",
        },
      );

      const data = await response.json().catch(() => ({}));

      if (!response.ok) {
        throw new Error(
          data.detail || "Autonomous Worker failed to start.",
        );
      }

      setWorker(data.worker || EMPTY_WORKER);
      setOpenPlanId(null);
      setOpenTasksId(missionId);

      await Promise.all([
        loadMissions(),
        loadTasks(missionId),
      ]);
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));
    } finally {
      setWorkerActionMissionId(null);
    }
  }


  async function pauseAutonomousWorker(missionId) {
    setWorkerActionMissionId(missionId);

    setErrors((current) => ({
      ...current,
      [missionId]: "",
    }));

    try {
      const response = await fetch(
        `${API_BASE}/missions/${missionId}/worker/pause`,
        {
          method: "POST",
        },
      );

      const data = await response.json().catch(() => ({}));

      if (!response.ok) {
        throw new Error(
          data.detail || "Autonomous Worker failed to pause.",
        );
      }

      setWorker(data.worker || EMPTY_WORKER);
      setOpenPlanId(null);
      setOpenTasksId(missionId);
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [missionId]: error.message,
      }));
    } finally {
      setWorkerActionMissionId(null);
    }
  }


  const normalizedMissionSearch =
    missionSearch.trim().toLowerCase();

  const sortedMissions = [...missions].sort(
    (left, right) => Number(right.id) - Number(left.id),
  );

  const searchedMissions = normalizedMissionSearch
    ? sortedMissions.filter((mission) => {
        const searchable = [
          mission.id,
          mission.name,
          mission.status,
          mission.agent,
          mission.priority,
        ]
          .filter((value) => value !== null && value !== undefined)
          .join(" ")
          .toLowerCase();

        return searchable.includes(
          normalizedMissionSearch,
        );
      })
    : sortedMissions;

  const DEFAULT_MISSION_LIMIT = 5;

  const filteredMissions =
    normalizedMissionSearch || showMissionHistory
      ? searchedMissions
      : searchedMissions.slice(0, DEFAULT_MISSION_LIMIT);

  const hiddenMissionCount =
    normalizedMissionSearch || showMissionHistory
      ? 0
      : Math.max(
          0,
          searchedMissions.length - filteredMissions.length,
        );


  return (
    <div>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          flexWrap: "wrap",
          gap: "10px",
          marginBottom: "14px",
          padding: "10px 12px",
          background: "rgba(15, 27, 44, 0.88)",
          border: "1px solid rgba(85, 167, 255, 0.22)",
          borderRadius: "7px",
        }}
      >
        <div
          style={{
            minWidth: "120px",
          }}
        >
          <div
            style={{
              color: "#8fa2b7",
              fontSize: "10px",
              letterSpacing: "0.8px",
              textTransform: "uppercase",
            }}
          >
            Mission Filter
          </div>

          <strong
            style={{
              display: "block",
              marginTop: "2px",
              color: "#e8f1fb",
              fontSize: "12px",
            }}
          >
            {filteredMissions.length} of {missions.length}
          </strong>
        </div>

        <input
          type="search"
          value={missionSearch}
          onChange={(event) =>
            setMissionSearch(event.target.value)
          }
          placeholder="Search ID, title, status, agent..."
          aria-label="Search missions"
          style={{
            flex: "1 1 260px",
            minWidth: "180px",
            padding: "9px 11px",
            color: "#eaf4ff",
            background: "#0a1524",
            border: "1px solid #38516f",
            borderRadius: "5px",
            outline: "none",
          }}
        />

        {hiddenMissionCount > 0 && !missionSearch && (
          <button
            type="button"
            onClick={() => setShowMissionHistory(true)}
            style={{
              padding: "8px 12px",
              color: "#dce8f4",
              background: "#17263a",
              border: "1px solid #38516f",
              borderRadius: "5px",
              cursor: "pointer",
            }}
          >
            Mission History ({hiddenMissionCount})
          </button>
        )}

        {showMissionHistory && !missionSearch && (
          <button
            type="button"
            onClick={() => setShowMissionHistory(false)}
            style={{
              padding: "8px 12px",
              color: "#dce8f4",
              background: "#253246",
              border: "1px solid #435773",
              borderRadius: "5px",
              cursor: "pointer",
            }}
          >
            Hide History
          </button>
        )}

        {missionSearch && (
          <button
            type="button"
            onClick={() => setMissionSearch("")}
            style={{
              padding: "8px 12px",
              color: "#dce8f4",
              background: "#253246",
              border: "1px solid #435773",
              borderRadius: "5px",
              cursor: "pointer",
            }}
          >
            Clear
          </button>
        )}
      </div>

      {missions.length === 0 && (
        <div
          style={{
            padding: "16px",
            opacity: 0.7,
          }}
        >
          No missions in the queue.
        </div>
      )}

      {missions.length > 0 &&
        filteredMissions.length === 0 && (
          <div
            style={{
              padding: "16px",
              marginBottom: "12px",
              color: "#aab8c8",
              background: "rgba(20, 31, 48, 0.72)",
              border:
                "1px solid rgba(170, 184, 200, 0.20)",
              borderRadius: "6px",
            }}
          >
            No missions match "{missionSearch}".
          </div>
        )}

      {filteredMissions.map((mission) => {
        const policy = missionPolicy(mission.status);
        const missionTone = missionToneStyle(policy.tone);

        const isPlanning = runningMissionId === mission.id;
        const isExecuting = executingMissionId === mission.id;
        const isWorkerAction =
          workerActionMissionId === mission.id;
        const isReporterAction =
          reporterActionMissionId === mission.id;

        const details = missionDetails[mission.id];
        const plan = plans[mission.id];
        const approval = approvalByMission[mission.id] || null;
        const isPlanApproved = approval?.approved === true;
        const isApprovalAction =
          approvalActionMissionId === mission.id;
        const research = researchByMission[mission.id];
        const researchReport = research?.report || {};
        const researchTechnologies = Array.isArray(
          researchReport.technologies,
        )
          ? researchReport.technologies
          : [];
        const researchSteps = Array.isArray(
          researchReport.steps,
        )
          ? researchReport.steps
          : [];
        const researchRisks = Array.isArray(
          researchReport.risks,
        )
          ? researchReport.risks
          : [];
        const tasks = tasksByMission[mission.id] || [];
        const deliverable = deliverablesByMission[mission.id];
        const recovery = recoveryByMission[mission.id];
        const recoveryState = recovery?.recovery?.state;
        const recoveryStyle = recoveryTone(recoveryState);

        const areDetailsOpen = openDetailsId === mission.id;
        const isPlanOpen = openPlanId === mission.id;
        const isResearchOpen =
          openResearchId === mission.id;
        const areTasksOpen = openTasksId === mission.id;
        const isDeliverableOpen =
          openDeliverableId === mission.id;
        const isWorkspaceOpen =
          openWorkspaceId === mission.id;

        const completedTasks = tasks.filter(
          (task) => task.status === "Completed",
        ).length;

        const allTasksComplete =
          tasks.length > 0 &&
          completedTasks === tasks.length;

        const isWorkerMission =
          worker.mission_id === mission.id;

        const workerRunning =
          isWorkerMission && worker.thread_alive;

        const anotherWorkerRunning =
          worker.thread_alive && !isWorkerMission;

        const replan = replanByMission[mission.id] || null;
        const isReplanAction =
          replanActionMissionId === mission.id;

        const replanAdvisory =
          replanAdvisoryByMission[mission.id] || null;

        const replanRequired =
          replanAdvisory?.recommended === true;

        const replanReason = replanRequired
          ? String(replanAdvisory.reason || "").trim()
          : "";

        const workerProgress =
          worker.total_tasks > 0
            ? Math.round(
                (worker.completed_tasks / worker.total_tasks) * 100,
              )
            : 0;

        return (
          <div
            key={mission.id}
            id={`mission-${mission.id}`}
            className="mission-item"
          >
            <div className="mission-header">
              <div
                style={{
                  display: "flex",
                  alignItems: "flex-start",
                  gap: "9px",
                  minWidth: 0,
                }}
              >
                <span
                  style={{
                    flexShrink: 0,
                    padding: "3px 7px",
                    borderRadius: "4px",
                    color: "#8fc2ff",
                    background:
                      "rgba(45, 140, 255, 0.12)",
                    border:
                      "1px solid rgba(45, 140, 255, 0.38)",
                    fontSize: "11px",
                    fontWeight: "800",
                    letterSpacing: "0.4px",
                  }}
                >
                  #{mission.id}
                </span>

                <strong>{mission.name}</strong>
              </div>

              <span>{mission.progress}%</span>
            </div>

            <div
              className="mission-status"
              style={{
                display: "inline-flex",
                alignItems: "center",
                marginTop: "6px",
                padding: "4px 9px",
                borderRadius: "999px",
                color: missionTone.color,
                background: missionTone.background,
                border: missionTone.border,
                fontSize: "11px",
                fontWeight: "700",
                letterSpacing: "0.4px",
              }}
            >
              {mission.status}
            </div>

            {recovery && recoveryState && (
              <div
                style={{
                  marginTop: "10px",
                  padding: "10px 12px",
                  borderRadius: "6px",
                  color: recoveryStyle.color,
                  background: recoveryStyle.background,
                  border: recoveryStyle.border,
                }}
              >
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: "10px",
                    flexWrap: "wrap",
                  }}
                >
                  <strong
                    style={{
                      fontSize: "11px",
                      letterSpacing: "0.5px",
                    }}
                  >
                    {recoveryStyle.label}
                  </strong>

                  {recovery.lease?.active && (
                    <span
                      style={{
                        fontSize: "11px",
                        opacity: 0.85,
                      }}
                    >
                      Lease active
                    </span>
                  )}
                </div>

                <div
                  style={{
                    marginTop: "5px",
                    fontSize: "12px",
                    lineHeight: 1.45,
                    color: "#d7e1ec",
                  }}
                >
                  {recovery.recovery?.message ||
                    "Recovery status available."}
                </div>

                {recovery.evidence?.required && (
                  <div
                    style={{
                      marginTop: "6px",
                      fontSize: "11px",
                      color: "#ffd166",
                    }}
                  >
                    Evidence required:{" "}
                    {recovery.evidence.requirement ||
                      "Verified execution evidence required."}
                  </div>
                )}

                {recovery.recovery
                  ?.operator_action_required && (
                  <div
                    style={{
                      marginTop: "6px",
                      fontSize: "11px",
                      color: "#ffcf9f",
                    }}
                  >
                    Operator action required
                    {recovery.recovery.can_resume
                      ? " · Resume available"
                      : ""}
                  </div>
                )}
              </div>
            )}

            <div
              style={{
                display: "flex",
                flexWrap: "wrap",
                gap: "8px",
                marginTop: "10px",
              }}
            >
              <button
                type="button"
                onClick={() => toggleDetails(mission.id)}
                style={{
                  padding: "7px 13px",
                  background: areDetailsOpen
                    ? "#355f9b"
                    : "#253246",
                  color: "white",
                  border: "1px solid #476f9f",
                  borderRadius: "4px",
                  cursor: "pointer",
                }}
              >
                {areDetailsOpen
                  ? "Hide Details"
                  : "Mission Details"}
              </button>

              <button
                type="button"
                disabled={
                  !policy.canRun ||
                  isPlanning ||
                  isExecuting ||
                  worker.thread_alive
                }
                onClick={() => runMission(mission.id)}
                style={{
                  padding: "7px 13px",
                  background: isPlanning
                    ? "#56606f"
                    : "#2d8cff",
                  color: "white",
                  border: "none",
                  borderRadius: "4px",
                  cursor:
                    isPlanning
                      ? "wait"
                      : policy.canRun
                        ? "pointer"
                        : "not-allowed",
                  opacity:
                    !policy.canRun ||
                    isPlanning ||
                    worker.thread_alive
                      ? 0.65
                      : 1,
                }}
              >
                {isPlanning ? "Planner working..." : "▶ Run"}
              </button>

              <button
                type="button"
                onClick={() => togglePlan(mission.id)}
                style={{
                  padding: "7px 13px",
                  background: isPlanOpen
                    ? "#17a673"
                    : "#253246",
                  color: "white",
                  border: "1px solid #3c506b",
                  borderRadius: "4px",
                  cursor: "pointer",
                }}
              >
                {isPlanOpen ? "Hide Plan" : "View Plan"}
              </button>

              <button
                type="button"
                onClick={() => toggleResearch(mission.id)}
                style={{
                  padding: "7px 13px",
                  background: isResearchOpen
                    ? "#0f9f8f"
                    : "#253246",
                  color: "white",
                  border: "1px solid #287f77",
                  borderRadius: "4px",
                  cursor: "pointer",
                }}
              >
                {isResearchOpen
                  ? "Hide Research"
                  : "View Research"}
              </button>

              <button
                type="button"
                onClick={() =>
                  toggleWorkspace(mission.id)
                }
                style={{
                  padding: "7px 13px",
                  background: isWorkspaceOpen
                    ? "#1b6f5b"
                    : "#253246",
                  color: "white",
                  border: "1px solid #3c506b",
                  borderRadius: "4px",
                  cursor: "pointer",
                }}
              >
                {isWorkspaceOpen
                  ? "Hide Workspace"
                  : "View Workspace"}
              </button>

              {policy.canViewReport && (
                <button
                  type="button"
                  onClick={() => toggleDeliverable(mission.id)}
                  style={{
                    padding: "7px 13px",
                    background: isDeliverableOpen
                      ? "#c58b24"
                      : "#253246",
                    color: "white",
                    border: "1px solid #9b762f",
                    borderRadius: "4px",
                    cursor: "pointer",
                  }}
                >
                  {isDeliverableOpen
                    ? "Hide Report"
                    : "View Report"}
                </button>
              )}

              {mission.status === "Completed" &&
                policy.canViewReport && (
                  <button
                    type="button"
                    disabled={
                      isReporterAction ||
                      worker.thread_alive ||
                      recovery?.lease?.active
                    }
                    onClick={() =>
                      regenerateReporter(mission.id)
                    }
                    style={{
                      padding: "7px 13px",
                      background: isReporterAction
                        ? "#66502d"
                        : "#8a5a16",
                      color: "white",
                      border: "1px solid #c58b24",
                      borderRadius: "4px",
                      cursor:
                        isReporterAction ||
                        worker.thread_alive ||
                        recovery?.lease?.active
                          ? "not-allowed"
                          : "pointer",
                      opacity:
                        isReporterAction ||
                        worker.thread_alive ||
                        recovery?.lease?.active
                          ? 0.65
                          : 1,
                    }}
                  >
                    {isReporterAction
                      ? "Regenerating..."
                      : "Regenerate Report"}
                  </button>
                )}

              {recoveryState === "error" && (
                <button
                  type="button"
                  disabled={
                    isWorkerAction ||
                    worker.thread_alive ||
                    recovery.lease?.active
                  }
                  onClick={() =>
                    retryErrorTask(mission.id)
                  }
                  style={{
                    padding: "7px 13px",
                    background: isWorkerAction
                      ? "#6b3d3d"
                      : "#b84f4f",
                    color: "white",
                    border: "1px solid #df6a6a",
                    borderRadius: "4px",
                    cursor:
                      isWorkerAction ||
                      worker.thread_alive ||
                      recovery.lease?.active
                        ? "not-allowed"
                        : "pointer",
                    opacity:
                      isWorkerAction ||
                      worker.thread_alive ||
                      recovery.lease?.active
                        ? 0.6
                        : 1,
                  }}
                >
                  {isWorkerAction
                    ? "Retrying task..."
                    : "↻ Retry Error Task"}
                </button>
              )}


              {mission.status === "Blocked" && (
                <button
                  type="button"
                  disabled={
                    isWorkerAction ||
                    worker.thread_alive
                  }
                  onClick={() =>
                    retryBlockedTask(mission.id)
                  }
                  style={{
                    padding: "7px 13px",
                    background: isWorkerAction
                      ? "#6b5326"
                      : "#d39220",
                    color: "white",
                    border: "1px solid #e3ad43",
                    borderRadius: "4px",
                    cursor: isWorkerAction
                      ? "wait"
                      : "pointer",
                    opacity:
                      isWorkerAction ||
                      worker.thread_alive
                        ? 0.6
                        : 1,
                  }}
                >
                  {isWorkerAction
                    ? "Retrying task..."
                    : "↻ Retry Blocked Task"}
                </button>
              )}


              {recoveryState === "orphaned_running" && (
                <button
                  type="button"
                  disabled={
                    isWorkerAction ||
                    worker.thread_alive ||
                    recovery.lease?.active
                  }
                  onClick={() =>
                    reclaimOrphanedTask(mission.id)
                  }
                  style={{
                    padding: "7px 13px",
                    background: isWorkerAction
                      ? "#6b3d3d"
                      : "#b84f4f",
                    color: "white",
                    border: "1px solid #df6a6a",
                    borderRadius: "4px",
                    cursor:
                      isWorkerAction ||
                      worker.thread_alive ||
                      recovery.lease?.active
                        ? "not-allowed"
                        : "pointer",
                    opacity:
                      isWorkerAction ||
                      worker.thread_alive ||
                      recovery.lease?.active
                        ? 0.6
                        : 1,
                  }}
                >
                  {isWorkerAction
                    ? "Reclaiming task..."
                    : "↻ Recover Orphaned Task"}
                </button>
              )}


              {mission.status === "Interrupted" && (
                <button
                  type="button"
                  disabled={
                    isWorkerAction ||
                    worker.thread_alive ||
                    recovery?.recovery?.can_resume !== true
                  }
                  onClick={() =>
                    resumeInterruptedTask(mission.id)
                  }
                  style={{
                    padding: "7px 13px",
                    background: isWorkerAction
                      ? "#6b4d35"
                      : "#b86632",
                    color: "white",
                    border: "1px solid #d88752",
                    borderRadius: "4px",
                    cursor: isWorkerAction
                      ? "wait"
                      : worker.thread_alive ||
                          recovery?.recovery?.can_resume !== true
                        ? "not-allowed"
                        : "pointer",
                    opacity:
                      isWorkerAction ||
                      worker.thread_alive ||
                      recovery?.recovery?.can_resume !== true
                        ? 0.6
                        : 1,
                  }}
                >
                  {isWorkerAction
                    ? "Resuming task..."
                    : recovery?.recovery?.can_resume !== true
                      ? "Recovery Unavailable"
                      : "↻ Resume Interrupted Task"}
                </button>
              )}

              {policy.canRetryReport && (
                <button
                  type="button"
                  disabled={
                    isReporterAction ||
                    worker.thread_alive
                  }
                  onClick={() => retryReporter(mission.id)}
                  style={{
                    padding: "7px 13px",
                    background: isReporterAction
                      ? "#6b5326"
                      : "#c58b24",
                    color: "white",
                    border: "1px solid #d9a441",
                    borderRadius: "4px",
                    cursor: isReporterAction
                      ? "wait"
                      : "pointer",
                    opacity:
                      isReporterAction ||
                      worker.thread_alive
                        ? 0.6
                        : 1,
                  }}
                >
                  {isReporterAction
                    ? "Reporter working..."
                    : "↻ Retry Report"}
                </button>
              )}

              <button
                type="button"
                onClick={() => toggleTasks(mission.id)}
                style={{
                  padding: "7px 13px",
                  background: areTasksOpen
                    ? "#8b5cf6"
                    : "#253246",
                  color: "white",
                  border: "1px solid #5f4a98",
                  borderRadius: "4px",
                  cursor: "pointer",
                }}
              >
                {areTasksOpen ? "Hide Tasks" : "View Tasks"}
              </button>
            </div>

            {errors[mission.id] && (
              <div
                style={{
                  marginTop: "10px",
                  padding: "9px",
                  color: "#ff8c8c",
                  background: "rgba(255, 70, 70, 0.1)",
                  border:
                    "1px solid rgba(255, 70, 70, 0.35)",
                  borderRadius: "5px",
                }}
              >
                {errors[mission.id]}
              </div>
            )}

            <div className="progress-bar">
              <div
                className="progress-fill"
                style={{
                  width: `${mission.progress}%`,
                }}
              />
            </div>

            {areDetailsOpen && details && (
              <div
                style={{
                  marginTop: "14px",
                  padding: "15px",
                  background:
                    "linear-gradient(180deg, rgba(11, 25, 45, 0.97), rgba(7, 16, 30, 0.97))",
                  border: "1px solid #476f9f",
                  borderRadius: "8px",
                }}
              >
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "flex-start",
                    flexWrap: "wrap",
                    gap: "12px",
                  }}
                >
                  <div>
                    <div
                      style={{
                        color: "#7eb6ff",
                        fontSize: "11px",
                        letterSpacing: "1.2px",
                        textTransform: "uppercase",
                      }}
                    >
                      Mission #{details.id}
                    </div>

                    <strong
                      style={{
                        display: "block",
                        marginTop: "4px",
                        color: "#eef6ff",
                        fontSize: "16px",
                      }}
                    >
                      {details.title}
                    </strong>
                  </div>

                  <span
                    style={{
                      padding: "5px 9px",
                      borderRadius: "999px",
                      background:
                        details.status === "Completed"
                          ? "rgba(77, 227, 165, 0.12)"
                          : details.status === "Error" ||
                          details.status === "Report Error"
                            ? "rgba(255, 123, 123, 0.12)"
                            : "rgba(85, 167, 255, 0.12)",
                      color:
                        details.status === "Completed"
                          ? "#4de3a5"
                          : details.status === "Error" ||
                          details.status === "Report Error"
                            ? "#ff7b7b"
                            : "#55a7ff",
                      fontSize: "12px",
                      fontWeight: "700",
                    }}
                  >
                    {details.status}
                  </span>
                </div>

                <div
                  style={{
                    display: "grid",
                    gridTemplateColumns:
                      "repeat(auto-fit, minmax(110px, 1fr))",
                    gap: "8px",
                    marginTop: "14px",
                  }}
                >
                  {[
                    ["Progress", `${details.progress ?? 0}%`],
                    ["Agent", details.agent || "Unassigned"],
                    ["Priority", details.priority || "Normal"],
                    ["Tasks", tasks.length],
                    ["Completed", completedTasks],
                  ].map(([label, value]) => (
                    <div
                      key={label}
                      style={{
                        padding: "9px",
                        background: "rgba(18, 37, 61, 0.8)",
                        border: "1px solid rgba(104, 145, 190, 0.22)",
                        borderRadius: "6px",
                      }}
                    >
                      <div
                        style={{
                          color: "#8399b0",
                          fontSize: "10px",
                          textTransform: "uppercase",
                          letterSpacing: "0.7px",
                        }}
                      >
                        {label}
                      </div>

                      <div
                        style={{
                          marginTop: "4px",
                          color: "#e6f0fa",
                          fontSize: "13px",
                          fontWeight: "700",
                        }}
                      >
                        {value}
                      </div>
                    </div>
                  ))}
                </div>

                <div
                  style={{
                    marginTop: "15px",
                    paddingTop: "13px",
                    borderTop:
                      "1px solid rgba(104, 145, 190, 0.22)",
                  }}
                >
                  <strong
                    style={{
                      color: "#9dc7ff",
                      fontSize: "12px",
                      textTransform: "uppercase",
                      letterSpacing: "0.9px",
                    }}
                  >
                    Task Execution
                  </strong>

                  {tasks.length === 0 ? (
                    <div
                      style={{
                        marginTop: "10px",
                        color: "#8fa2b7",
                        fontSize: "12px",
                      }}
                    >
                      No task chain has been created for this mission.
                    </div>
                  ) : (
                    <div style={{ marginTop: "9px" }}>
                      {tasks.map((task) => (
                        <div
                          key={`summary-${task.id}`}
                          style={{
                            display: "flex",
                            alignItems: "center",
                            gap: "9px",
                            padding: "7px 0",
                            borderBottom:
                              "1px solid rgba(104, 145, 190, 0.12)",
                          }}
                        >
                          <span
                            style={{
                              width: "19px",
                              color: taskStatusColor(task.status),
                              fontWeight: "700",
                              textAlign: "center",
                            }}
                          >
                            {task.status === "Completed"
                              ? "✓"
                              : task.status === "Running"
                                ? "▶"
                                : task.status === "Error"
                                  ? "!"
                                  : "○"}
                          </span>

                          <span
                            style={{
                              minWidth: "18px",
                              color: "#778da5",
                              fontSize: "11px",
                            }}
                          >
                            {task.position}
                          </span>

                          <span
                            style={{
                              flex: 1,
                              color: "#d8e5f2",
                              fontSize: "12px",
                            }}
                          >
                            {task.title}
                          </span>

                          <span
                            style={{
                              color: taskStatusColor(task.status),
                              fontSize: "10px",
                            }}
                          >
                            {task.status}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            )}

            {isWorkspaceOpen && (
              <BuilderWorkspace
                missionId={mission.id}
              />
            )}

            {isDeliverableOpen && deliverable && (
              <div
                style={{
                  marginTop: "14px",
                  padding: "16px",
                  background:
                    "linear-gradient(180deg, rgba(39, 30, 11, 0.96), rgba(22, 17, 8, 0.96))",
                  border: "1px solid #c58b24",
                  borderRadius: "8px",
                }}
              >
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "center",
                    flexWrap: "wrap",
                    gap: "10px",
                    marginBottom: "13px",
                  }}
                >
                  <strong
                    style={{
                      color: "#ffd477",
                      fontSize: "14px",
                    }}
                  >
                    Reporter Agent · Final Deliverable
                  </strong>

                  <span
                    style={{
                      color: "#c7b486",
                      fontSize: "12px",
                    }}
                  >
                    {deliverable.model} · {deliverable.status}
                  </span>
                </div>

                <div
                  style={{
                    color: "#f1ead9",
                    whiteSpace: "pre-wrap",
                    lineHeight: 1.65,
                    fontSize: "13px",
                  }}
                >
                  {deliverable.content}
                </div>

                {deliverable.updated_at && (
                  <div
                    style={{
                      marginTop: "14px",
                      paddingTop: "10px",
                      borderTop:
                        "1px solid rgba(197, 139, 36, 0.25)",
                      color: "#9f9275",
                      fontSize: "10px",
                    }}
                  >
                    Updated {deliverable.updated_at}
                  </div>
                )}
              </div>
            )}

            {isPlanOpen && plan && (
              <div
                style={{
                  marginTop: "14px",
                  padding: "14px",
                  background: "rgba(8, 20, 34, 0.92)",
                  border: "1px solid #17a673",
                  borderRadius: "7px",
                }}
              >
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    gap: "12px",
                    marginBottom: "10px",
                  }}
                >
                  <strong style={{ color: "#4de3a5" }}>
                    Planner Agent v1
                  </strong>

                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      flexWrap: "wrap",
                      justifyContent: "flex-end",
                      gap: "8px",
                    }}
                  >
                    <span
                      style={{
                        color: "#9fb4c9",
                        fontSize: "12px",
                      }}
                    >
                      {plan.model} · {plan.status}
                    </span>

                    <span
                      style={{
                        padding: "4px 8px",
                        borderRadius: "999px",
                        fontSize: "10px",
                        fontWeight: 700,
                        letterSpacing: "0.6px",
                        color: isPlanApproved
                          ? "#4de3a5"
                          : "#ffd166",
                        background: isPlanApproved
                          ? "rgba(77, 227, 165, 0.10)"
                          : "rgba(255, 209, 102, 0.10)",
                        border: isPlanApproved
                          ? "1px solid rgba(77, 227, 165, 0.35)"
                          : "1px solid rgba(255, 209, 102, 0.35)",
                      }}
                    >
                      {isPlanApproved
                        ? "APPROVED"
                        : "REVIEW REQUIRED"}
                    </span>
                  </div>
                </div>

                <div
                  style={{
                    color: "#dce8f4",
                    whiteSpace: "pre-wrap",
                    lineHeight: 1.55,
                    fontSize: "13px",
                  }}
                >
                  {plan.plan}
                </div>

                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    flexWrap: "wrap",
                    gap: "10px",
                    marginTop: "14px",
                    paddingTop: "12px",
                    borderTop:
                      "1px solid rgba(23, 166, 115, 0.25)",
                  }}
                >
                  <div
                    style={{
                      color: isPlanApproved
                        ? "#82dcb8"
                        : "#d6bd72",
                      fontSize: "11px",
                      lineHeight: 1.45,
                    }}
                  >
                    {isPlanApproved
                      ? "This exact executable task plan is approved."
                      : "Review this plan before autonomous execution."}
                  </div>

                  <button
                    type="button"
                    disabled={
                      isPlanApproved ||
                      isApprovalAction ||
                      worker.thread_alive ||
                      recovery?.lease?.active
                    }
                    onClick={() => approvePlan(mission.id)}
                    style={{
                      padding: "7px 13px",
                      color: "white",
                      background: isPlanApproved
                        ? "#245844"
                        : isApprovalAction
                          ? "#56606f"
                          : "#16875f",
                      border:
                        "1px solid rgba(77, 227, 165, 0.55)",
                      borderRadius: "4px",
                      cursor:
                        isPlanApproved ||
                        isApprovalAction ||
                        worker.thread_alive ||
                        recovery?.lease?.active
                          ? "not-allowed"
                          : "pointer",
                      opacity:
                        isPlanApproved ||
                        isApprovalAction ||
                        worker.thread_alive ||
                        recovery?.lease?.active
                          ? 0.65
                          : 1,
                    }}
                  >
                    {isPlanApproved
                      ? "✓ Plan Approved"
                      : isApprovalAction
                        ? "Approving..."
                        : "Approve Plan"}
                  </button>
                </div>
              </div>
            )}

            {isResearchOpen && research && (
              <div
                style={{
                  marginTop: "14px",
                  padding: "14px",
                  background: "rgba(5, 28, 31, 0.94)",
                  border: "1px solid #0f9f8f",
                  borderRadius: "7px",
                }}
              >
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    flexWrap: "wrap",
                    gap: "10px",
                    marginBottom: "12px",
                  }}
                >
                  <strong style={{ color: "#53e0cf" }}>
                    Researcher Agent v1
                  </strong>

                  <span
                    style={{
                      color: "#9fb4c9",
                      fontSize: "12px",
                    }}
                  >
                    {research.model}
                  </span>
                </div>

                <div
                  style={{
                    color: "#dce8f4",
                    whiteSpace: "pre-wrap",
                    lineHeight: 1.55,
                    marginBottom: "14px",
                  }}
                >
                  {researchReport.summary ||
                    "No research summary was returned."}
                </div>

                {[
                  ["Technologies", researchTechnologies],
                  ["Recommended Steps", researchSteps],
                  ["Risks", researchRisks],
                ].map(([label, items]) => (
                  items.length > 0 && (
                    <div
                      key={label}
                      style={{ marginTop: "12px" }}
                    >
                      <strong style={{ color: "#53e0cf" }}>
                        {label}
                      </strong>

                      <ol
                        style={{
                          marginTop: "7px",
                          paddingLeft: "22px",
                          color: "#cfe0e8",
                        }}
                      >
                        {items.map((item, index) => (
                          <li
                            key={`${label}-${index}`}
                            style={{ marginBottom: "5px" }}
                          >
                            {String(item)}
                          </li>
                        ))}
                      </ol>
                    </div>
                  )
                ))}
              </div>
            )}

            {replanRequired && (
              <div
                style={{
                  marginTop: "14px",
                  padding: "14px",
                  background: "rgba(59, 35, 8, 0.94)",
                  border: "1px solid #f0a23a",
                  borderRadius: "7px",
                }}
              >
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "flex-start",
                    flexWrap: "wrap",
                    gap: "12px",
                  }}
                >
                  <div style={{ flex: "1 1 360px" }}>
                    <strong
                      style={{
                        color: "#ffc76b",
                        letterSpacing: "0.4px",
                      }}
                    >
                      REPLAN REQUIRED
                    </strong>

                    <div
                      style={{
                        marginTop: "7px",
                        color: "#f4dfbd",
                        fontSize: "12px",
                        lineHeight: 1.55,
                      }}
                    >
                      Verified execution evidence indicates that the
                      remaining Pending plan should be reviewed before
                      autonomous execution continues.
                    </div>

                    {replanReason && (
                      <div
                        style={{
                          marginTop: "9px",
                          padding: "9px 10px",
                          background: "rgba(0, 0, 0, 0.18)",
                          borderRadius: "4px",
                          color: "#ffe3ad",
                          fontSize: "12px",
                          whiteSpace: "pre-wrap",
                        }}
                      >
                        <strong>Reason:</strong> {replanReason}
                      </div>
                    )}
                  </div>

                  <button
                    type="button"
                    disabled={
                      isReplanAction ||
                      worker.thread_alive ||
                      Boolean(replan?.proposal)
                    }
                    onClick={() =>
                      generateReplanProposal(
                        mission.id,
                        {
                          completedWork: tasks
                            .filter(
                              (task) =>
                                task.status === "Completed",
                            )
                            .map(
                              (task) =>
                                `${task.position}. ${task.title}`,
                            )
                            .join("\n"),
                          triggeringEvidence:
                            replanAdvisory?.triggering_evidence || "",
                          reason: replanReason,
                        },
                      )
                    }
                    style={{
                      padding: "8px 14px",
                      color: "white",
                      background: replan?.proposal
                        ? "#65522f"
                        : "#b56b16",
                      border:
                        "1px solid rgba(255, 199, 107, 0.65)",
                      borderRadius: "4px",
                      cursor:
                        isReplanAction ||
                        worker.thread_alive ||
                        replan?.proposal
                          ? "not-allowed"
                          : "pointer",
                      opacity:
                        isReplanAction ||
                        worker.thread_alive
                          ? 0.65
                          : 1,
                    }}
                  >
                    {isReplanAction
                      ? "Generating Proposal..."
                      : replan?.proposal
                        ? "Proposal Generated"
                        : "Generate Replan Proposal"}
                  </button>
                </div>
              </div>
            )}

            {replan?.proposal && replan?.preview && (
              <div
                style={{
                  marginTop: "14px",
                  padding: "14px",
                  background: "rgba(13, 31, 43, 0.96)",
                  border: "1px solid #4da3c7",
                  borderRadius: "7px",
                }}
              >
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "flex-start",
                    flexWrap: "wrap",
                    gap: "12px",
                    marginBottom: "14px",
                  }}
                >
                  <div>
                    <strong
                      style={{
                        color: "#7dd3fc",
                        letterSpacing: "0.4px",
                      }}
                    >
                      REPLAN PROPOSAL REVIEW
                    </strong>

                    <div
                      style={{
                        marginTop: "5px",
                        color: "#a9c7d8",
                        fontSize: "12px",
                      }}
                    >
                      Review the preserved work and replacement
                      Pending plan before applying any changes.
                    </div>
                  </div>

                  <span
                    style={{
                      padding: "4px 8px",
                      borderRadius: "999px",
                      color: "#ffd166",
                      background: "rgba(255, 209, 102, 0.10)",
                      border:
                        "1px solid rgba(255, 209, 102, 0.35)",
                      fontSize: "10px",
                      fontWeight: 700,
                      letterSpacing: "0.5px",
                    }}
                  >
                    NOT YET APPLIED
                  </span>
                </div>

                <div
                  style={{
                    marginBottom: "14px",
                  }}
                >
                  <strong
                    style={{
                      color: "#b9dff0",
                      fontSize: "12px",
                    }}
                  >
                    Proposed Replacement Plan
                  </strong>

                  <div
                    style={{
                      marginTop: "7px",
                      padding: "11px",
                      color: "#e1f1f8",
                      background: "rgba(0, 0, 0, 0.20)",
                      borderRadius: "5px",
                      whiteSpace: "pre-wrap",
                      fontSize: "12px",
                      lineHeight: 1.55,
                    }}
                  >
                    {replan.proposal.replacement_plan}
                  </div>
                </div>

                <div
                  style={{
                    display: "grid",
                    gridTemplateColumns:
                      "repeat(auto-fit, minmax(260px, 1fr))",
                    gap: "12px",
                  }}
                >
                  <div
                    style={{
                      padding: "11px",
                      background: "rgba(77, 227, 165, 0.06)",
                      border:
                        "1px solid rgba(77, 227, 165, 0.22)",
                      borderRadius: "5px",
                    }}
                  >
                    <strong
                      style={{
                        color: "#6fe0ae",
                        fontSize: "12px",
                      }}
                    >
                      Preserved Completed Work
                    </strong>

                    <div
                      style={{
                        marginTop: "8px",
                        color: "#cde9dd",
                        fontSize: "12px",
                      }}
                    >
                      {(
                        replan.preview.preserved_tasks || []
                      ).length === 0 ? (
                        <div>No preserved tasks.</div>
                      ) : (
                        <ol
                          style={{
                            margin: 0,
                            paddingLeft: "20px",
                          }}
                        >
                          {(
                            replan.preview.preserved_tasks || []
                          ).map((task) => (
                            <li
                              key={`preserved-${task.id}`}
                              style={{ marginBottom: "6px" }}
                            >
                              <strong>{task.title}</strong>
                              <div
                                style={{
                                  marginTop: "2px",
                                  color: "#9fc9b7",
                                }}
                              >
                                {task.instructions}
                              </div>
                            </li>
                          ))}
                        </ol>
                      )}
                    </div>
                  </div>

                  <div
                    style={{
                      padding: "11px",
                      background: "rgba(125, 211, 252, 0.06)",
                      border:
                        "1px solid rgba(125, 211, 252, 0.22)",
                      borderRadius: "5px",
                    }}
                  >
                    <strong
                      style={{
                        color: "#7dd3fc",
                        fontSize: "12px",
                      }}
                    >
                      Replacement Pending Tasks
                    </strong>

                    <div
                      style={{
                        marginTop: "8px",
                        color: "#d7edf7",
                        fontSize: "12px",
                      }}
                    >
                      {(
                        replan.preview
                          .replacement_pending_tasks || []
                      ).length === 0 ? (
                        <div>No replacement Pending tasks.</div>
                      ) : (
                        <ol
                          style={{
                            margin: 0,
                            paddingLeft: "20px",
                          }}
                        >
                          {(
                            replan.preview
                              .replacement_pending_tasks || []
                          ).map((task) => (
                            <li
                              key={`replacement-${task.position}`}
                              style={{ marginBottom: "6px" }}
                            >
                              <strong>{task.title}</strong>
                              <div
                                style={{
                                  marginTop: "2px",
                                  color: "#a8cddd",
                                }}
                              >
                                {task.instructions}
                              </div>
                            </li>
                          ))}
                        </ol>
                      )}
                    </div>
                  </div>
                </div>

                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "center",
                    flexWrap: "wrap",
                    gap: "10px",
                    marginTop: "14px",
                    paddingTop: "12px",
                    borderTop:
                      "1px solid rgba(77, 163, 199, 0.28)",
                  }}
                >
                  <div
                    style={{
                      color: "#9fc4d5",
                      fontSize: "11px",
                      lineHeight: 1.45,
                    }}
                  >
                    Applying this proposal preserves completed
                    history, replaces only pristine Pending work,
                    and requires fresh plan approval.
                  </div>

                  <button
                    type="button"
                    disabled={
                      isReplanAction ||
                      worker.thread_alive
                    }
                    onClick={() =>
                      applyReplanProposal(mission.id)
                    }
                    style={{
                      padding: "8px 14px",
                      color: "white",
                      background: isReplanAction
                        ? "#56606f"
                        : "#147ca3",
                      border:
                        "1px solid rgba(125, 211, 252, 0.60)",
                      borderRadius: "4px",
                      cursor:
                        isReplanAction ||
                        worker.thread_alive
                          ? "not-allowed"
                          : "pointer",
                      opacity:
                        isReplanAction ||
                        worker.thread_alive
                          ? 0.65
                          : 1,
                    }}
                  >
                    {isReplanAction
                      ? "Applying Replan..."
                      : "Apply Replan"}
                  </button>
                </div>
              </div>
            )}

            {areTasksOpen && (
              <div
                style={{
                  marginTop: "14px",
                  padding: "14px",
                  background: "rgba(14, 12, 31, 0.94)",
                  border: "1px solid #8b5cf6",
                  borderRadius: "7px",
                }}
              >
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "center",
                    flexWrap: "wrap",
                    gap: "10px",
                    marginBottom: "12px",
                  }}
                >
                  <div>
                    <strong style={{ color: "#b79cff" }}>
                      Executor Agent v1
                    </strong>

                    <div
                      style={{
                        color: "#aab8c8",
                        fontSize: "12px",
                        marginTop: "3px",
                      }}
                    >
                      {completedTasks}/{tasks.length} tasks completed
                    </div>
                  </div>

                  <div
                    style={{
                      display: "flex",
                      flexWrap: "wrap",
                      gap: "8px",
                    }}
                  >
                    {tasks.length > 0 && (
                      <button
                        type="button"
                        disabled={
                          isExecuting ||
                          allTasksComplete ||
                          worker.thread_alive
                        }
                        onClick={() =>
                          executeNextTask(mission.id)
                        }
                        style={{
                          padding: "8px 14px",
                          background: allTasksComplete
                            ? "#176c50"
                            : "#8b5cf6",
                          color: "white",
                          border: "none",
                          borderRadius: "4px",
                          cursor: isExecuting
                            ? "wait"
                            : "pointer",
                          opacity:
                            isExecuting ||
                            worker.thread_alive
                              ? 0.6
                              : 1,
                        }}
                      >
                        {isExecuting
                          ? "Executor working..."
                          : allTasksComplete
                            ? "All Tasks Complete"
                            : "Execute Next Task"}
                      </button>
                    )}

                    <button
                      type="button"
                      disabled={
                        isWorkerAction ||
                        worker.thread_alive ||
                        tasks.length === 0 ||
                        allTasksComplete
                      }
                      onClick={() =>
                        startAutonomousWorker(mission.id)
                      }
                      style={{
                        padding: "8px 14px",
                        background: allTasksComplete
                          ? "#176c50"
                          : "#2d8cff",
                        color: "white",
                        border: "none",
                        borderRadius: "4px",
                        cursor: isWorkerAction
                          ? "wait"
                          : "pointer",
                        opacity:
                          isWorkerAction ||
                          worker.thread_alive ||
                          tasks.length === 0 ||
                          allTasksComplete
                            ? 0.6
                            : 1,
                      }}
                    >
                      {isWorkerAction
                        ? "Starting..."
                        : workerRunning
                          ? "Auto Worker Running"
                          : "▶ Start Auto Worker"}
                    </button>

                    <button
                      type="button"
                      disabled={
                        isWorkerAction || !workerRunning
                      }
                      onClick={() =>
                        pauseAutonomousWorker(mission.id)
                      }
                      style={{
                        padding: "8px 14px",
                        background: "#d39220",
                        color: "white",
                        border: "none",
                        borderRadius: "4px",
                        cursor: isWorkerAction
                          ? "wait"
                          : "pointer",
                        opacity:
                          isWorkerAction || !workerRunning
                            ? 0.5
                            : 1,
                      }}
                    >
                      ⏸ Pause Worker
                    </button>
                  </div>
                </div>

                {anotherWorkerRunning && (
                  <div
                    style={{
                      marginBottom: "12px",
                      padding: "10px",
                      color: "#ffd166",
                      background: "rgba(255, 209, 102, 0.1)",
                      border:
                        "1px solid rgba(255, 209, 102, 0.4)",
                      borderRadius: "6px",
                    }}
                  >
                    Autonomous Worker is currently running mission{" "}
                    {worker.mission_id}.
                  </div>
                )}

                {isWorkerMission && (
                  <div
                    style={{
                      marginBottom: "12px",
                      padding: "12px",
                      background: "rgba(5, 19, 35, 0.92)",
                      border: `1px solid ${workerStatusColor(
                        worker.status,
                      )}`,
                      borderRadius: "7px",
                    }}
                  >
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        flexWrap: "wrap",
                        gap: "10px",
                      }}
                    >
                      <strong style={{ color: "#55a7ff" }}>
                        Autonomous Worker v1
                      </strong>

                      <span
                        style={{
                          color: workerStatusColor(worker.status),
                          fontSize: "12px",
                        }}
                      >
                        {worker.status}
                        {worker.thread_alive ? " · Active" : ""}
                      </span>
                    </div>

                    <div
                      style={{
                        marginTop: "8px",
                        color: "#cbd7e4",
                        fontSize: "12px",
                      }}
                    >
                      {worker.completed_tasks}/{worker.total_tasks}{" "}
                      tasks completed
                    </div>

                    <div
                      style={{
                        height: "7px",
                        marginTop: "7px",
                        background: "#28364a",
                        borderRadius: "999px",
                        overflow: "hidden",
                      }}
                    >
                      <div
                        style={{
                          width: `${workerProgress}%`,
                          height: "100%",
                          background:
                            "linear-gradient(90deg, #2d8cff, #4de3a5)",
                          transition: "width 0.4s ease",
                        }}
                      />
                    </div>

                    <div
                      style={{
                        marginTop: "9px",
                        color: "#dce8f4",
                        fontSize: "12px",
                      }}
                    >
                      {worker.last_message}
                    </div>

                    {worker.stop_requested && (
                      <div
                        style={{
                          marginTop: "7px",
                          color: "#ffd166",
                          fontSize: "12px",
                        }}
                      >
                        Pause requested. The active task will finish
                        before the worker stops.
                      </div>
                    )}

                    {worker.last_error && (
                      <div
                        style={{
                          marginTop: "7px",
                          color: "#ff7b7b",
                          fontSize: "12px",
                        }}
                      >
                        {worker.last_error}
                      </div>
                    )}
                  </div>
                )}

                <RepairHistoryPanel
                  missionId={mission.id}
                />

                {tasks.length === 0 && (
                  <div
                    style={{
                      color: "#aab8c8",
                      padding: "10px 0",
                    }}
                  >
                    No tasks are available. Run this mission to create
                    a plan and task list.
                  </div>
                )}

                {tasks.map((task) => (
                  <div
                    key={task.id}
                    style={{
                      marginTop: "9px",
                      padding: "11px",
                      background: "rgba(26, 27, 54, 0.9)",
                      border: `1px solid ${taskStatusColor(
                        task.status,
                      )}`,
                      borderRadius: "6px",
                    }}
                  >
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        gap: "10px",
                      }}
                    >
                      <strong style={{ color: "#f0ecff" }}>
                        {task.position}. {task.title}
                      </strong>

                      <span
                        style={{
                          color: taskStatusColor(task.status),
                          fontSize: "12px",
                        }}
                      >
                        {task.status}
                      </span>
                    </div>

                    <div
                      style={{
                        color: "#b9c3d0",
                        fontSize: "12px",
                        marginTop: "6px",
                        lineHeight: 1.45,
                      }}
                    >
                      {task.instructions}
                    </div>

                    {task.result && (
                      <>
                        {parseBuilderAutoExecutionResult(
                          task.result,
                        ) ? (
                          <BuilderAutoExecutionEvidence
                            result={task.result}
                          />
                        ) : parseWorkspaceExecutionResult(
                            task.result,
                          ) ? (
                          <WorkspaceExecutionEvidence
                            result={task.result}
                          />
                        ) : (
                          <div
                            style={{
                              marginTop: "9px",
                              padding: "9px",
                              color: "#dce8f4",
                              background:
                                "rgba(4, 10, 20, 0.7)",
                              borderRadius: "4px",
                              whiteSpace: "pre-wrap",
                              lineHeight: 1.5,
                              fontSize: "12px",
                            }}
                          >
                            {task.result}
                          </div>
                        )}
                      </>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
