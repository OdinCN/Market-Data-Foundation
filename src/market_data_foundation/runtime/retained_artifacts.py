"""Resolve retained evidence by explicit origin, destination and content identity."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


class ArtifactMismatch(ValueError):
    """An expected member is missing, changed, outside the root or unbound."""


def _absolute(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ArtifactMismatch("artifact_path_not_absolute_or_contains_parent")
    return path


def _relative(value):
    path = Path(value)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        raise ArtifactMismatch("artifact_path_not_relative_to_root")
    return path


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class RetainedArtifacts:
    def __init__(self, root, *, previous_root=None, members=None):
        self.root = _absolute(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ArtifactMismatch("artifact_root_not_directory")
        self.previous = _absolute(previous_root) if previous_root else None
        self.members = dict(members or {})
        for key, value in self.members.items():
            if _relative(key).as_posix() != key or not (
                isinstance(value, str)
                and len(value) == 64
                and all(c in "0123456789abcdef" for c in value)
            ):
                raise ArtifactMismatch("invalid_artifact_manifest_member")

    @classmethod
    def from_env(cls):
        root = os.environ.get("MDF_ARTIFACT_ROOT")
        manifest = os.environ.get("MDF_ARTIFACT_MANIFEST")
        pin = os.environ.get("MDF_ARTIFACT_MANIFEST_SHA256")
        if not (root or manifest or pin):
            return None
        if not root or bool(manifest) != bool(pin):
            raise ArtifactMismatch("incomplete_artifact_binding")
        if not manifest:
            return cls(root)
        data = _absolute(manifest).read_bytes()
        if hashlib.sha256(data).hexdigest() != pin:
            raise ArtifactMismatch("artifact_manifest_digest_mismatch")
        spec = json.loads(data)
        if set(spec) != {"version", "previous_root", "members"} or spec["version"] != 1:
            raise ArtifactMismatch("invalid_artifact_manifest")
        return cls(root, previous_root=spec["previous_root"], members=spec["members"])

    def file(self, value, *, sha256=None):
        recorded = Path(value)
        if recorded.is_absolute():
            recorded = _absolute(recorded)
            if recorded.is_relative_to(self.root):
                rel = recorded.relative_to(self.root)
            elif self.previous is not None and recorded.is_relative_to(self.previous):
                rel = recorded.relative_to(self.previous)
                if rel.as_posix() not in self.members:
                    raise ArtifactMismatch("unmapped_old_artifact")
            else:
                raise ArtifactMismatch("artifact_reference_outside_binding")
        else:
            rel = _relative(recorded)
        rel = _relative(rel)
        target = (self.root / rel).resolve(strict=True)
        if not target.is_relative_to(self.root) or not target.is_file():
            raise ArtifactMismatch("artifact_escaped_root_or_not_file")
        expected = self.members.get(rel.as_posix())
        if expected and sha256 and expected != sha256:
            raise ArtifactMismatch("artifact_receipt_manifest_disagree")
        if (pin := expected or sha256) is not None and _digest(target) != pin:
            raise ArtifactMismatch("artifact_member_digest_mismatch")
        return target


def retained_file(reference, *, sha256=None):
    """When a new root is bound, never try the retired absolute path."""
    bound = RetainedArtifacts.from_env()
    if bound is not None:
        return bound.file(reference, sha256=sha256)
    old = _absolute(reference).resolve(strict=True)
    if "artifacts" not in old.parts or not old.is_file():
        raise ArtifactMismatch("qualified_artifacts_binding_required")
    if sha256 and _digest(old) != sha256:
        raise ArtifactMismatch("artifact_member_digest_mismatch")
    return old


def retained_stage(path, *, resuming=False):
    """A known pending receipt never silently becomes permission to recollect."""
    bound = RetainedArtifacts.from_env()
    path = Path(path)
    if bound is None:
        return path if path.is_file() else None
    if path.is_absolute() and path.is_relative_to(bound.root):
        rel = path.relative_to(bound.root)
        if (
            path.is_file()
            or rel.as_posix() in bound.members
            or (resuming and bound.previous is not None)
        ):
            return bound.file(path)
        return None
    return bound.file(path)
