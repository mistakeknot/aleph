import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";

const commitSha = /^[0-9a-f]{40}$/u;
const linkLabels = new Set(["plugin-move", "upstream-api"]);
const beadStatuses = new Set(["open", "in_progress", "blocked", "deferred", "closed"]);

function git(...args) {
  return execFileSync("git", ["--no-replace-objects", ...args], {
    encoding: "utf8",
    maxBuffer: 128 * 1024 * 1024,
    stdio: ["ignore", "pipe", "pipe"],
  });
}

function requireCommit(sha, name) {
  if (!commitSha.test(sha ?? "")) throw new Error(`${name} must be a full commit SHA`);
  try {
    if (git("cat-file", "-t", sha).trim() === "commit") return;
  } catch {
    throw new Error(`${name} commit is unavailable: ${sha}`);
  }
  throw new Error(`${name} does not identify a commit: ${sha}`);
}

function countHunks(upstream, revision) {
  const diff = git(
    "diff", "--text", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
    "--diff-algorithm=myers", "--no-indent-heuristic", "--unified=0", "--inter-hunk-context=0",
    upstream, revision, "--",
  );
  return (diff.match(/^@@ -[0-9]+(?:,[0-9]+)? \+[0-9]+(?:,[0-9]+)? @@/gmu) ?? []).length;
}

function hasLinkedBead(prNumber, evidencePath, base, head) {
  if (!evidencePath) return false;
  const pullRequest = `https://github.com/mistakeknot/aleph/pull/${prNumber}`;
  const evidence = JSON.parse(readFileSync(evidencePath, "utf8"));
  if (evidence?.base !== base || evidence.head !== head || evidence.pullRequest !== pullRequest ||
    !Array.isArray(evidence.beads)) {
    console.error("Fork hunk budget: bead evidence does not match this PR, base and head");
    return false;
  }
  return evidence.beads.some(
    (bead) => typeof bead?.id === "string" &&
      /^[a-z][a-z0-9]*-[a-z0-9]+(?:\.[0-9]+)*$/u.test(bead.id) &&
      beadStatuses.has(bead.status) &&
      bead.external_ref === pullRequest &&
      Array.isArray(bead.labels) && bead.labels.some((label) => linkLabels.has(label)),
  );
}

function check(args) {
  const [base, head, prNumber, evidencePath] = args;
  if (args.length !== 2 && (args.length !== 4 || !/^[1-9][0-9]*$/u.test(prNumber))) {
    throw new Error("Usage: check-fork-hunk-budget.mjs BASE HEAD [PR_NUMBER TRUSTED_BEAD_EVIDENCE]");
  }
  requireCommit(base, "base");
  requireCommit(head, "candidate");
  const mergeBase = git("merge-base", "--all", base, head).trim();
  if (!commitSha.test(mergeBase)) throw new Error("PR must have a unique merge base");

  const marker = git("show", `${mergeBase}:UPSTREAM_BASE`);
  const pins = [...marker.matchAll(/^commit: ([0-9a-f]{40})$/gmu)];
  if (!/^upstream: get-bb\/bb$/mu.test(marker) || pins.length !== 1) {
    throw new Error("Merge-base UPSTREAM_BASE must identify one get-bb/bb commit");
  }
  const upstream = pins[0][1];
  requireCommit(upstream, "upstream");
  const before = countHunks(upstream, mergeBase);
  const after = countHunks(upstream, head);
  const delta = after - before;
  console.log(`Fork hunk budget: upstream=${upstream} base=${before} candidate=${after} delta=${delta}`);
  if (delta <= 0 || hasLinkedBead(prNumber, evidencePath, base, head)) return 0;
  console.error("Fork hunk budget: growth requires a linked plugin-move or upstream-api bead");
  return 1;
}

try {
  process.exitCode = check(process.argv.slice(2));
} catch (error) {
  console.error(`Fork hunk budget: ${error.message}`);
  process.exitCode = 2;
}
