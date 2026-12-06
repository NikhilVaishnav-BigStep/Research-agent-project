// Client for the ResearchPilot API (api/main.py). The page is served by the same server,
// so every path is same-origin. Every failure is thrown as an ApiError whose message can
// be shown to the user as is.

export class ApiError extends Error {
  constructor(message, status = null, code = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

const UNREACHABLE =
  "Cannot reach the ResearchPilot server. Is it still running? Start it with `uv run uvicorn api.main:app`.";
const UNEXPECTED = "The server sent a response the page does not understand.";

/** ApiError from the API's error body `{"error": {"code", "message", "fields"}}` (api/errors.py). */
async function errorFrom(response) {
  let body = null;
  try {
    body = (await response.json()).error;
  } catch {
    body = null;
  }
  if (!body || typeof body.message !== "string") {
    return new ApiError(response.statusText || "The request failed.", response.status);
  }
  let message = body.message;
  if (Array.isArray(body.fields) && body.fields.length) {
    // 422: say which field is wrong.
    message += " " + body.fields.map((f) => `${f.loc.join(".")}: ${f.message}`).join("; ");
  }
  return new ApiError(message, response.status, body.code || null);
}

async function request(method, path, body) {
  const options = { method, headers: { Accept: "application/json" } };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new ApiError(UNREACHABLE);
  }
  if (!response.ok) throw await errorFrom(response);
  try {
    return await response.json();
  } catch {
    throw new ApiError(UNEXPECTED, response.status);
  }
}

/** Thread IDs can be typed in by the user, so keep them to one path segment. */
const seg = (threadId) => encodeURIComponent(String(threadId).trim());

export const api = {
  /** Plan a report on `topic`; the run then waits for outline approval. */
  start: (topic) => request("POST", "/research", { topic }),

  /** Status, outline and report of a run. */
  getRun: (threadId) => request("GET", `/research/${seg(threadId)}`),

  /** Approve the planned outline; the run continues in the background. */
  approve: (threadId) => request("POST", `/research/${seg(threadId)}/outline`, { decision: "approve" }),

  /** Continue the run with an edited outline. */
  editOutline: (threadId, sections) =>
    request("POST", `/research/${seg(threadId)}/outline`, { decision: "edit", sections }),

  /** The verified report as display data: paragraphs with numbered citations, and references. */
  getReportView: (threadId) => request("GET", `/research/${seg(threadId)}/view`),

  /** Where the Markdown download of the verified report lives. */
  reportDownloadUrl: (threadId) => `/research/${seg(threadId)}/report.md`,

  /** Ask for a change to a completed report; resolves once the affected sections are redone. */
  feedback: (threadId, instruction, sectionId) => {
    const body = { instruction };
    if (sectionId) body.section_id = sectionId;
    return request("POST", `/research/${seg(threadId)}/feedback`, body);
  },

  /** Analyse the completed run's report (replacing an earlier analysis); waits until done. */
  analyse: (threadId) => request("POST", `/analysis/${seg(threadId)}`),

  /** The run's stored analysis, or null if it hasn't been analysed yet. */
  getAnalysis: async (threadId) => {
    try {
      return await request("GET", `/analysis/${seg(threadId)}`);
    } catch (error) {
      if (error instanceof ApiError && error.code === "NOT_ANALYSED") return null;
      throw error;
    }
  },

  /** Evaluation results found in eval/results/ (the runner writes them; nothing is run here). */
  getEvaluation: () => request("GET", "/evaluation"),

  /** Put the completed run's verified report into the knowledge base. */
  ingest: (threadId) => request("POST", `/kb/${seg(threadId)}/ingest`),

  /** Ask about the run's ingested report; pass the returned `session_id` with follow-ups. */
  chat: (threadId, question, sessionId) => {
    const body = { question };
    if (sessionId) body.session_id = sessionId;
    return request("POST", `/chat/${seg(threadId)}`, body);
  },
};
