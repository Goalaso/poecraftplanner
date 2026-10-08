// Drives the client side of the two-phase fossil flow: take the jobs the
// server handed back in phase 1, run them in a Worker, and post the
// answers to phase 2 for the server to reassemble into the real ranking.
//
// The server does all the pipeline reasoning either way — this only ever
// answers "given exactly this pool and these targets, which fossil combo
// is cheapest".

import type { FossilClientData, FossilJob, FossilJobResult } from "./types";
import type { WorkerResponse } from "./worker";

export interface FossilProgress {
  /** 1-based, for display: "job 2 of 4". */
  jobIndex: number;
  jobCount: number;
  done: number;
  total: number;
}

export interface FossilSearchHandle {
  /** Resolves with the per-job results, or `null` if cancelled. */
  promise: Promise<FossilJobResult[] | null>;
  cancel: () => void;
}

/**
 * Runs every job in a Worker. Returns a handle so the caller can cancel —
 * these searches take seconds, and an uncancellable multi-second wait is
 * exactly the UX this whole client-side move exists to avoid.
 */
export function runFossilJobs(
  jobs: FossilJob[],
  data: FossilClientData,
  onProgress: (p: FossilProgress) => void,
): FossilSearchHandle {
  const worker = new Worker(new URL("./worker.ts", import.meta.url), { type: "module" });

  let cancel = () => {
    worker.terminate();
  };

  const promise = new Promise<FossilJobResult[] | null>((resolve, reject) => {
    let settled = false;
    cancel = () => {
      if (settled) return;
      settled = true;
      worker.postMessage({ type: "cancel" });
      worker.terminate();
      resolve(null);
    };

    worker.onmessage = (ev: MessageEvent<WorkerResponse>) => {
      const msg = ev.data;
      if (msg.type === "progress") {
        onProgress({
          jobIndex: msg.jobIndex + 1,
          jobCount: msg.jobCount,
          done: msg.done,
          total: msg.total,
        });
      } else if (msg.type === "done") {
        settled = true;
        worker.terminate();
        resolve(msg.results);
      } else if (msg.type === "cancelled") {
        settled = true;
        worker.terminate();
        resolve(null);
      } else if (msg.type === "error") {
        settled = true;
        worker.terminate();
        reject(new Error(msg.message));
      }
    };
    worker.onerror = (e) => {
      if (settled) return;
      settled = true;
      worker.terminate();
      reject(new Error(e.message || "Fossil search worker failed"));
    };

    worker.postMessage({ type: "run", jobs, data });
  });

  return { promise, cancel: () => cancel() };
}
