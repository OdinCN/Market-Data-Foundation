"""Typed BLS fields derived from each retained revision's own evidence."""

from market_data_foundation.historical.bls_timeseries_profile import (
    EMPLOYMENT_PROFILE,
    JOLTS_PROFILE,
    PPI_PROFILE,
)

_NET_PERIODS = (1, 3, 6, 12)
_DECIMAL_PATTERN = r"^[+-]?[0-9]{1,40}([.][0-9]{1,30})?$"


def revision_fields(profile):
    """Return the selected provider fields as column type and SQL expression."""
    fields = {}
    if profile in (EMPLOYMENT_PROFILE, JOLTS_PROFILE):
        for period in _NET_PERIODS:
            value = f"(provider_extra #>> '{{net_changes,{period}}}')"
            fields[f"bls_net_{period}m"] = (
                "numeric",
                f"CASE WHEN {value} ~ '{_DECIMAL_PATTERN}' THEN {value}::numeric END",
            )
    if profile in (PPI_PROFILE, JOLTS_PROFILE):
        for name, code in (("preliminary", "P"), ("revised", "R")):
            path = (
                'strict $[*] ? (@.code.type() == "string" && '
                f'@.code like_regex "^{code}$" flag "i")'
            )
            fields[f"provider_{name}"] = (
                "boolean",
                "CASE WHEN pg_catalog.jsonb_path_exists(footnotes, "
                f"'{path}', '{{}}'::jsonb, TRUE) THEN TRUE END",
            )
    return fields


def revision_field_columns(profile):
    return tuple(
        f"{name} {kind} GENERATED ALWAYS AS ({expression}) STORED"
        for name, (kind, expression) in revision_fields(profile).items()
    )


def migration_sql():
    """Print additive DDL for the existing canonical BLS revision tables."""
    statements = []
    for profile in (PPI_PROFILE, EMPLOYMENT_PROFILE, JOLTS_PROFILE):
        columns = ",\n    ".join(
            f"ADD COLUMN IF NOT EXISTS {column}"
            for column in revision_field_columns(profile)
        )
        statements.append(f"ALTER TABLE {profile.schema}.revisions\n    {columns};")
    return "\n\n".join(statements) + "\n"


if __name__ == "__main__":
    print(migration_sql(), end="")
