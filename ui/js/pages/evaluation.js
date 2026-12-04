// Evaluation page: what the evaluation measures and how to run it. Results are written
// to CSV files by the eval runner (eval/run.py); there is no API for them yet, so this
// page shows no numbers.

import { add, h } from "../dom.js";
import { alertBox, card, pageHead } from "../ui.js";

const METRICS = [
  ["Citation validity", "Report", "Cited URLs exist and support the claim (HTTP check + LLM judge)."],
  ["Groundedness", "Report", "Share of claims backed by their cited passages; hallucination rate = 1 − score."],
  ["Coverage", "Report", "Share of the topic's expected aspects the report covers (LLM judge)."],
  ["Source diversity", "Report", "Spread of cited domains; flags one site supplying over 40%."],
  ["Structure & readability", "Report", "Clarity, organisation and flow, 1–5 (LLM judge)."],
  ["Faithfulness, relevancy, context precision / recall", "Chatbot", "RAGAS scores on each topic's chat questions."],
  ["Refusal accuracy", "Chatbot", "Says “I don't know” to unanswerable questions, and only to those."],
  ["Latency, tokens, cost, calls", "System", "Read from LangSmith traces, per run."],
];

export function renderEvaluation(root) {
  add(root, 
    pageHead(
      "Step 5",
      "Evaluation",
      "The system is scored on a fixed set of test topics, and two versions are compared: with and without the verify step.",
    ),
    alertBox(
      "info",
      "Evaluation runs from the command line and writes its results to CSV files in ",
      h("code", {}, "eval/results/"),
      ". Results are not shown on this page yet.",
    ),
    card(
      { title: "What is measured", iconName: "evaluation" },
      h(
        "div",
        { class: "table-wrap" },
        h(
          "table",
          { class: "table" },
          h("thead", {}, h("tr", {}, h("th", {}, "Metric"), h("th", {}, "Scope"), h("th", {}, "How"))),
          h(
            "tbody",
            {},
            METRICS.map(([metric, scope, how]) =>
              h(
                "tr",
                {},
                h("td", {}, h("strong", {}, metric)),
                h("td", {}, h("span", { class: `chip chip-small scope-${scope.toLowerCase()}` }, scope)),
                h("td", { class: "muted" }, how),
              ),
            ),
          ),
        ),
      ),
    ),
    card(
      { title: "Run it", iconName: "steps" },
      h("p", { class: "muted" }, "One command runs every test topic through one version and appends a row per topic:"),
      h(
        "pre",
        { class: "code-block" },
        h(
          "code",
          {},
          "uv sync --group eval                                # once: RAGAS, for the chatbot metrics\n" +
            "uv run python -m eval.run                           # with-verify    -> eval/results/with-verify.csv\n" +
            "uv run python -m eval.run --version without-verify  # without-verify -> eval/results/without-verify.csv",
        ),
      ),
      h(
        "p",
        { class: "faint" },
        "It spends LLM quota: a full research run plus the judge calls for every topic. " +
          "See the README's Evaluation section for the columns and the version comparison.",
      ),
    ),
  );
}
