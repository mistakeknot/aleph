S1 provides configuration staging and activation. Python 3.11 or later is required;
there are no third party Python dependencies. These commands run from this directory:

    python3 -m unittest discover -s tests -v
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
