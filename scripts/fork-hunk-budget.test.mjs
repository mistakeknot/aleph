import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const script = fileURLToPath(new URL("./check-fork-hunk-budget.mjs", import.meta.url));
const recipe = fileURLToPath(new URL("./ci-release-check.sh", import.meta.url));
const pullRequest = "https://github.com/mistakeknot/aleph/pull/42";

function fixture(t) {
  const root = mkdtempSync(join(tmpdir(), "fork-hunk-budget-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const git = (...args) =>
    execFileSync("git", args, { cwd: root, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }).trim();
  const write = (name, text) => writeFileSync(join(root, name), text);
  const commit = (message) => {
    git("add", ".");
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", message);
    return git("rev-parse", "HEAD");
  };

  git("init", "-q");
  write("source", "one\ntwo\nthree\nfour\nfive\n");
  const upstream = commit("Upstream");
  write("UPSTREAM_BASE", `upstream: get-bb/bb\ncommit: ${upstream}\n`);
  write("source", "one\nfork\nthree\nfour\nfive\n");
  const base = commit("Fork");
  const env = { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", GIT_CONFIG_NOSYSTEM: "1" };

  const run = (target, head, evidence) => {
    const args = [script, target, head];
    if (evidence) {
      const file = join(root, "evidence.json");
      writeFileSync(file, JSON.stringify(evidence));
      args.push("42", file);
    }
    const result = spawnSync(process.execPath, args, { cwd: root, env, encoding: "utf8" });
    assert.ifError(result.error);
    return result;
  };
  return { root, base, upstream, git, write, commit, run };
}

function linkEvidence(base, head, label = "plugin-move") {
  return {
    base,
    head,
    pullRequest,
    beads: [{ id: "sample-a1", labels: [label], external_ref: pullRequest, status: "open" }],
  };
}

test("permits a reduction without bead evidence", (t) => {
  const { base, write, commit, run } = fixture(t);
  write("source", "one\ntwo\nthree\nfour\nfive\n");
  const result = run(base, commit("Remove fork hunk"));
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /base=2 candidate=1 delta=-1/u);
});

test("counts separated hunks against the merge base and blocks unlinked growth", (t) => {
  const { base, git, write, commit, run } = fixture(t);
  write("target-only", "unrelated target change\n");
  const target = commit("Advance target");
  git("switch", "--detach", base);
  write("source", "one\nfork\nthree\nfour\nnew fork hunk\n");
  const result = run(target, commit("Add separated hunk"));
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stdout, /base=2 candidate=3 delta=1/u);
  assert.match(result.stderr, /linked plugin-move or upstream-api bead/u);
});

for (const label of ["plugin-move", "upstream-api"]) {
  test(`permits growth with a ${label} bead linked to the exact PR`, (t) => {
    const { base, write, commit, run } = fixture(t);
    write("added", "new fork hunk\n");
    const head = commit("Add linked hunk");
    const result = run(base, head, linkEvidence(base, head, label));
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /base=2 candidate=3 delta=1/u);
  });
}

test("rejects stale, unrelated and ineligible tracker links", (t) => {
  const { base, write, commit, run } = fixture(t);
  write("added", "new fork hunk\n");
  const head = commit("Add hunk");
  const eligible = linkEvidence(base, head);
  for (const evidence of [
    { ...eligible, head: base },
    { ...eligible, pullRequest: pullRequest.replace("/42", "/43") },
    { ...eligible, beads: [{ ...eligible.beads[0], external_ref: pullRequest.replace("/42", "/43") }] },
    linkEvidence(base, head, "unrelated"),
  ]) {
    const result = run(base, head, evidence);
    assert.equal(result.status, 1, result.stderr);
    assert.match(result.stderr, /bead evidence|linked plugin-move or upstream-api bead/u);
  }
});

test("uses one upstream pin even when the candidate rewrites the marker", (t) => {
  const { base, upstream, write, commit, run } = fixture(t);
  write("UPSTREAM_BASE", `upstream: get-bb/bb\ncommit: ${base}\n`);
  write("added", "new fork hunk\n");
  const result = run(base, commit("Change pin and add hunk"));
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stdout, new RegExp(`upstream=${upstream} base=2 candidate=3 delta=1`, "u"));
});

test("still accounts for source hunks when attributes disable the text diff", (t) => {
  const { base, write, commit, run } = fixture(t);
  write(".gitattributes", "source -diff\n");
  write("source", "one\nfork\nthree\nfour\nnew fork hunk\n");
  const result = run(base, commit("Change diff attributes"));
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stdout, /base=2 candidate=4 delta=2/u);
});

test("fails closed when the upstream object is unavailable", (t) => {
  const { write, commit, run } = fixture(t);
  write("UPSTREAM_BASE", `upstream: get-bb/bb\ncommit: ${"e".repeat(40)}\n`);
  const head = commit("Unresolvable reference");
  const result = run(head, head);
  assert.equal(result.status, 2, result.stderr);
  assert.match(result.stderr, /upstream commit is unavailable/u);
});

function runRecipe(root, base, head, merge) {
  const result = spawnSync("bash", [recipe], {
    cwd: root,
    env: {
      ...process.env,
      CODEX_POOL_AUTH_TOKEN: "",
      ANTHROPIC_AUTH_TOKEN: "",
      CI: "true",
      CI_EVENT: "pull_request",
      CI_BASE_SHA: base,
      CI_HEAD_SHA: head,
      CI_SOURCE_SHA: merge,
      CI_MERGE_SHA: merge,
      CI_RECIPE_SHA: head,
    },
    encoding: "utf8",
  });
  assert.ifError(result.error);
  return result;
}

function recipeFixture(t) {
  const repo = fixture(t);
  mkdirSync(join(repo.root, "scripts"));
  repo.write("scripts/check-fork-hunk-budget.mjs", readFileSync(script));
  return { ...repo, head: repo.commit("Candidate with an available budget checker") };
}

test("the release recipe refuses a PR triple whose merge did not include the measured head", (t) => {
  const { root, base, head } = recipeFixture(t);
  const result = runRecipe(root, base, head, head);
  assert.equal(result.status, 2, result.stderr);
  assert.match(result.stderr, /PR merge parents do not match/u);
});

test("the release recipe blocks unlinked growth at a correctly bound PR merge", (t) => {
  const { root, base, head, git } = recipeFixture(t);
  const merge = git(
    "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
    "commit-tree", `${head}^{tree}`, "-p", base, "-p", head, "-m", "PR merge",
  );
  git("switch", "--detach", merge);
  const result = runRecipe(root, base, head, merge);
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /growth requires a linked plugin-move or upstream-api bead/u);
});
