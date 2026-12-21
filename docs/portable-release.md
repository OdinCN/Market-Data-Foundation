# Portable release (Debian 12, amd64)

The public wheel contains public MDF code. It is not the internal distribution: the latter also needs the locked Python 3.14.8 runtime, privately composed product wheel, offline runtime dependencies, entry scripts, database definitions, source-rebuilt web distribution, three independently pinned drivers and disabled unit templates. The internal distribution and its private source provenance must not be published. A public CI wheel smoke is not full internal acceptance.

## Staging and starting

Give the installer the externally recorded SHA-256, not a checksum inside the archive:

    python3 scripts/mdf_release_install.py PACKAGE.tar.gz --sha256 EXPECTED_DIGEST --releases /absolute/staging/releases

The installer never switches a current symlink, creates a system user, changes existing permissions, edits configuration or state, installs units/timers, connects to a database or starts anything. An existing release ID is rejected. Keep release, configuration and state separate. In a separately approved deployment these are /opt/mdf/releases, /etc/mdf and /var/lib/mdf, with service identity mdf. Do not use a checkout, editable package, source overlay or inherited Python / provider environment variables.

For a stopped-write smoke, choose an unused isolated loopback port, set the precise public origin and allowed peer network in CONFIG/network.json, and create distinct CONFIG and STATE roots:

    {"listen_ip":"127.0.0.1","listen_port":47133,"origin":"http://127.0.0.1:47133","peers":["127.0.0.1/32"]}

    /bin/sh RELEASE/bin/mdf-release serve --config-root CONFIG --state-root STATE

Listen address, public origin, allowed peers and capabilities are separate. The operator supplies the identity, not request or proxy headers. Missing configuration refuses startup. The default grants no write, worker, scheduler, upstream or database binding, and never attaches an existing database silently. Real snapshot reads require independently qualified readers and assets. An unavailable read is not an empty market dataset.

## Task state and activation

The generic mdf-worker@.service is a manually installed template, not a scheduler. There is no install target or timer. Its eligible roles are claims, consumption, cpi, employment, gdp, m3, pce, ppi, retail, jolts, financial, calendar and evening. Each maps to a fixed script. The service requires both CONFIG/capabilities/ROLE.json (role and argument list) and CONFIG/grants/ROLE.json explicitly activating that role and the SHA-256 of its exact capability file. An unchanged grant does not authorize an edited capability. Leave both absent for stopped-write installation. Entry registration alone never authorizes a worker, schedule or external source. Normal worker-specific checks remain in force. Paths in reviewed arguments must start with @state/, @config/ or @release/; arguments must not override the role. No secrets belong in the release.

Shared job records, IDs, schedules, cutoff windows, receipt trees and retained originals belong in STATE. Driver binaries belong in the immutable release at libexec/stock/driver, libexec/index/driver and libexec/board/driver. A mismatched driver is an error; do not use another profile as a fallback. Roles that share work must use the same qualified state root, not separate copies.

## Compatibility and rollback

Installation performs no DB creation, schema upgrade, migration or data repair. Qualify each schema, role, object identity, read binding, cutoff and receipt dependency in isolation. Before any future activation, secure and verify one compatible generation of persistent records, receipts and database state; retain the previous release and its matching configuration. Rollback requires authorization to stop all writers and timers, check for in-flight writes, restore compatible state and DB snapshots where needed, and reselect the old release/config. Never blindly downgrade or replay newer state under older code. If compatibility or a required nonempty state root is unknown, leave writes stopped.
