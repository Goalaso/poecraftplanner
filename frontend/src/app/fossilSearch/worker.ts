// Web Worker that runs the fossil combination search off the main
// thread. The search is genuinely heavy (thousands of combinations, each
// needing an exact probability computation) — measured ~4-6s for a real
// four-job plan — so running it inline would lock the UI for seconds.
//
// Progress and cancellation aren't polish here, they're the point: this
// is the pattern Craft of Exile uses ("Combination 561 of 2516" with a
// Cancel button), and it's what makes a multi-second search feel like
// work happening rather than a hang.

import { searchBestCombo } from "./search";
import type { FossilClientData, FossilJob, FossilJobResult } from "./types";

export type WorkerRequest =
  | { type: "run"; jobs: FossilJob[]; data: FossilClientData }
  | { type: "cancel" };

export type WorkerResponse =
  | { type: "progress"; jobIndex: number; jobCount: number; done: number; total: number }
  | { type: "done"; results: FossilJobResult[] }
  | { type: "cancelled" }
  | { type: "error"; message: string };

let cancelled = false;

self.onmessage = (ev: MessageEvent<WorkerRequest>) => {
  const msg = ev.data;

  if (msg.type === "cancel") {
    // Only meaningful between jobs / at progress checkpoints: the search
    // itself polls this via shouldCancel.
    cancelled = true;
    return;
  }

  if (msg.type !== "run") return;
  cancelled = false;

  try {
    const results: FossilJobResult[] = [];
    for (let i = 0; i < msg.jobs.length; i++) {
      const job = msg.jobs[i];
      const result = searchBestCombo(
        job,
        msg.data,
        (p) => {
          const out: WorkerResponse = {
            type: "progress",
            jobIndex: i,
            jobCount: msg.jobs.length,
            done: p.done,
            total: p.total,
          };
          self.postMessage(out);
        },
        () => cancelled,
      );
      if (cancelled) {
        self.postMessage({ type: "cancelled" } satisfies WorkerResponse);
        return;
      }
      // `result: null` is a real answer ("searched, found nothing"), and
      // the server distinguishes it from a job never reported — so every
      // job gets an entry either way.
      results.push({ job_id: job.job_id, input_hash: job.input_hash, result });
    }
    self.postMessage({ type: "done", results } satisfies WorkerResponse);
  } catch (e) {
    self.postMessage({
      type: "error",
      message: e instanceof Error ? e.message : String(e),
    } satisfies WorkerResponse);
  }
};
