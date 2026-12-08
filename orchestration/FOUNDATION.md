S1 provides configuration staging and activation. Python 3.11 or later is required;
there are no third party Python dependencies. These commands run from this directory:

    python3 -B -m unittest discover -s tests -v
    bin/orch render --config /absolute/operator.toml
    bin/orch apply GENERATION --config /absolute/operator.toml
    bin/orch snapshot --json --config /absolute/operator.toml
    bin/orch-config-check --config /absolute/operator.toml --consumers /absolute/consumers.toml

The generation store is beside the configured operator.toml. Snapshot output contains the full operator configuration (treat it as private) as
bytes, never store paths. Discard unregisters a staged generation; gc subsequently removes
it if it is neither active nor previous. Rendering and gc share the publication lock.
Apply releases that lock after publication and directory sync, before any reload.
Consumer status compares reported hashes with the currently active generation.

The installer links operator.toml only, never its containing directory.

Each generation freezes its normalized schema and defaults alongside the rendered
document. validation.json binds the source, normalized document, schema and defaults
by digest. Readers validate structure against that frozen schema and check source,
platform and runtime uid, without re-normalizing or re-statting resolver directories.
Changing a later release's schema or defaults cannot invalidate an old generation.

consumers.toml is an array named consumers, whose entries have name, enabled, reload
and report. Reload and report are argument arrays executed without a shell. Report
prints the loaded source hash. An empty registry is intentional until the real
consumer integrations supply their reload and report adapters. It proves no live
consumer has reloaded. A failed reload never undoes publication.

Design choices for fresh defaults: one executor and one host slot minimize load;
unknown quota allows zero; no priorities, reservations or stewards are granted;
keep_list contains only the wildcard, so all decisions stay with the operator.
The synthetic example explicitly overrides the capacity defaults to exercise the
contract. Identity, titles, home project and host names must be supplied. Base waits
resolvers are enabled; extra resolver directories are empty. Empty optional paths
disable features. State subdirectories derive from the state root. The operator's
password-database home controls expansion; HOME never selects an identity.

Render matches the short, case-folded socket.gethostname() against hosts[].name
through the platform adapter. Exactly one entry must match. Its optional unix_user
replaces the top-level login; its optional paths table maps dotted config paths to
host-specific values. A missing or ambiguous match refuses. Path overrides are
applied before the selected login's password-database home expands tilde paths.
Inactive host declarations stay as metadata; only selected runtime paths expand.
Command discovery records absolute locations or null for bb, gh, git and bd.
A missing command is refused by the consumer that requires it, not by render.

Only orch_config reads TOML. The two JSON schemas reject unknown keys. Shared loader
cases in tests/fixtures are also intended for future language bindings. Runtime
Render checks cross-field rules and resolver directory ownership and permissions.
Stored readers check frozen structure and digests, platform and runtime identity.

The scanner takes an explicit private patterns TSV and optional instance TOML. It
ships neither private pattern values nor operator configuration. Reports contain
pattern IDs and locations only. Range scanning resolves immutable endpoints and
checks each outgoing commit message and full candidate blobs, including intermediate
trees. In a migration repository export.manifest restricts blobs to ready candidates;
without that private manifest every added or changed blob is scanned in full.
Retained history is excluded. Text mode scans exact outgoing title and body bytes.
Receipts bind mode, endpoints or text digest, and private pattern/instance digest.
Receipt verification is a local evidence check, not cryptographic authorization.
S9 must enforce receipt presence before publication. Synthetic scanner tests cannot
establish that the private operator scan ran.

The manifest and disposition inventory are private migration metadata outside the
export directory. A pending entry names the slice that will neutralize its source;
it is never packaged. Every S1 export file must be ready and scanned before a push.
The actual consumers, service managers and real adoption/access tests belong to
later slices. Running this suite on Linux makes no claim about macOS qualification.

Public source, tests and documentation carry no deployment value. Tests draw every
capacity, ladder, schedule and identifier value from tests/synthetic.py, whose values
are invented and deliberately differ from any real deployment; fixtures must agree
with it (SyntheticFixtureTests). The suite must pass under an empty HOME and under a
real one. Deployment values belong in the operator's operator.toml only.

Before every push, the operator runs tools/deny-scan with a private patterns TSV
supplied at run time. The file is never committed and never stored inside the work
tree. Run it twice from this directory:

    tools/deny-scan --patterns /private/deny.tsv
    tools/deny-scan --patterns /private/deny.tsv --range origin/main..HEAD

The first scans tracked and untracked, non-ignored files; the second scans each
outgoing commit message and every added or changed blob. --instance adds the rules
pack-leak-scan derives from an operator TOML. A line may exempt named rules with
hygiene:allow(rule-id[,rule-id]) followed by a reason of three or more letters or
digits; a bare marker exempts nothing. Add a marker only for a value that is not deployment
data, such as an environment variable name. Output names rules and locations only.
Exit status is 0 when clean, 1 when there is a hit, and 2 when the patterns,
instance or git input is unusable. A push follows only a clean result.

Executor rules that a deployment needs are operator configuration, absent by
default: executors.weekly_rules (reserved account prefixes on reserved weekdays, and
a share of each weekly window kept until a weekly deadline, in a named timezone,
optionally suspended until a timestamp), executors.wip (an in-progress bead cap per
coordinator, actor prefixes that identify a coordinator's beads, optional trial
days) and executors.neon.route_id (required when Neon is enabled). bd runs in
tracker.hub_dir. Environment overrides: EXECUTOR_HEADROOM_STATE (state directory),
EXECUTOR_HEADROOM_GOVERNOR and EXECUTOR_HEADROOM_FORECAST (default governor.json and
forecast.json in the state directory), EXECUTOR_HEADROOM_NEON_QUOTA_LOG (default
neon/quota.jsonl under the XDG state directory), EXECUTOR_HEADROOM_BD_DIR (bd
working directory) and EXECUTOR_HEADROOM_WEEKLY_RULES=off (disables the weekly
rules without editing the configuration).
