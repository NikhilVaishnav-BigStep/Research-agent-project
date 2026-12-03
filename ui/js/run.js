// What a run means for the page: its outcome and its progress.
//
// Only sections that passed verification ("verified", with claims) count as written: a
// section verify left "drafted" is unchecked and is never shown. A run the API reports
// as "completed" is only "ready" when it has no error (e.g. INTEGRITY_FAILED) and at
// least one verified section; with no error and nothing verified it is "empty".

// Where the bar sits once the outline is approved, before any section is verified.
const STARTED = 0.1;

/** Sections that passed verification and have claims, in report order. */
export function verifiedSections(run) {
  if (!run.report) return [];
  return run.report.sections.filter((s) => s.status === "verified" && s.claims.length > 0);
}

/** [verified sections, sections planned in the outline]. */
export function sectionsDone(run) {
  const total = run.outline ? run.outline.sections.length : 0;
  return [Math.min(verifiedSections(run).length, total), total];
}

/** "awaiting_approval" | "running" | "ready" | "empty" | "failed". */
export function outcome(run) {
  if (run.status === "awaiting_approval" || run.status === "running") return run.status;
  if (run.status === "failed" || run.error) return "failed";
  return verifiedSections(run).length ? "ready" : "empty";
}

/** { value: 0-1, label } for the progress bar. */
export function progress(run) {
  const [done, total] = sectionsDone(run);
  const state = outcome(run);
  if (state === "awaiting_approval") {
    return { value: 0, label: "Outline ready: review it and approve to start the research." };
  }
  if (state === "ready") return { value: 1, label: `Done: ${done} of ${total} sections verified.` };
  if (state === "empty") {
    return { value: 1, label: `Finished, but none of the ${total} sections passed verification.` };
  }
  const share = total ? STARTED + ((1 - STARTED) * done) / total : STARTED;
  if (state === "failed") {
    const reason = run.error ? run.error.message : "unknown error";
    return { value: share, label: `Failed after ${done} of ${total} sections: ${reason}` };
  }
  return {
    value: share,
    label: `Researching: ${done} of ${total} sections verified (searching, reading, writing, verifying).`,
  };
}

/** Status of each outline section while the run works: "planned" | "drafted" | "verified". */
export function sectionStatuses(run) {
  const byId = new Map((run.report ? run.report.sections : []).map((s) => [s.id, s]));
  return (run.outline ? run.outline.sections : []).map((planned) => {
    const section = byId.get(planned.id);
    const verified = section && section.status === "verified" && section.claims.length > 0;
    return { id: planned.id, title: planned.title, status: verified ? "verified" : section ? section.status : "planned" };
  });
}
