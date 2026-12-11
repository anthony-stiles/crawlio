import pytest

AWAITING_F2B_RECONCILE_REPLAY = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "F2b: reconcile apply registers through PartitionRepair without inspecting "
        "the objects, and does not replay listed objects through the fenced ingest "
        "flow with origin=reconcile"
    ),
)

AWAITING_W4_OBJECT_REMOVED = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "A missing S3 object (404 NoSuchKey/NoSuchVersion) still maps to "
        "ObjectGenerationChanged instead of ObjectRemoved"
    ),
)
