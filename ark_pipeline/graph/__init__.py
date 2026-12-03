"""Stage graph: content-identified outputs, records, manifests and build diffs.

Implements docs/pipeline/redesign_identity_partitions.md. Import the submodules
directly; this package deliberately re-exports nothing so a stage's import
closure stays as small as the modules it names.
"""
