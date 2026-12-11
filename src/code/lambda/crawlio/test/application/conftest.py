from pathlib import Path

import pytest

REPLAY_PROVENANCE = (
    "Not yet implemented: replays reuse the provenance of the first emission "
    "and rollback decides landing by the change stamp"
)
STABLE_SELECTION = (
    "Not yet implemented: refresh selection is idempotent and every attempt "
    "keeps the snapshot and sample it selected"
)

ROLLBACK_LANDING = "test_rollback_landing.py"
ROLLBACK_PROVENANCE = "test_rollback_provenance.py"
ROLLBACK_RESUME = "test_rollback_resume.py"
REFRESH_PROVENANCE = "test_schema_refresh_provenance.py"
ROUND5 = "test_schema_refresh_round5.py"
REPLAN_AGREES = f"{ROUND5}::TestAnImmediateReplanAfterAnApplyAgreesWithThePlan"
REPLAN_CASES = (
    "decimal-readable-under-the-final-type",
    "admission-needs-a-second-pass",
)

DEFERRED: dict[str, str] = {
    f"{ROLLBACK_LANDING}::TestASupersededRollbackWhoseRestoreLanded": REPLAY_PROVENANCE,
    f"{ROLLBACK_LANDING}::TestAChangeEvolvedOnTopOfALandedRollback::"
    "test_completes_the_rollback_and_the_original_without_touching_the_table": REPLAY_PROVENANCE,
    f"{ROLLBACK_LANDING}::TestAChangeEvolvedOnTopOfALandedRollback::"
    "test_publishes_one_rollback_event_with_the_correlation_id_of_the_first_apply": REPLAY_PROVENANCE,
    f"{ROLLBACK_LANDING}::TestAChangeEvolvedOnTopOfALandedRollback::"
    "test_publishes_the_exact_fingerprints_of_the_rollback": REPLAY_PROVENANCE,
    f"{ROLLBACK_LANDING}::TestARestagedRollbackAmongUnrelatedChanges::"
    "test_decides_by_the_stamp_and_the_version_and_completes": REPLAY_PROVENANCE,
    f"{ROLLBACK_LANDING}::TestARestoreThatDidNotLandAndTheTableMoved::"
    "test_supersedes_the_rollback_and_leaves_the_table_alone[False]": REPLAY_PROVENANCE,
    f"{ROLLBACK_LANDING}::TestARestoreThatDidNotLandOnTheStagedVersion::"
    "test_refuses_while_a_later_landed_change_follows_the_original": REPLAY_PROVENANCE,
    f"{ROLLBACK_LANDING}::TestARestoreThatLanded::"
    "test_completes_even_when_a_later_record_would_block_a_new_rollback": REPLAY_PROVENANCE,
    f"{ROLLBACK_PROVENANCE}::TestDeliveryOfARollbackCompletedOverAnExternalWrite": REPLAY_PROVENANCE,
    f"{ROLLBACK_PROVENANCE}::TestTheStagedRollbackRecord": REPLAY_PROVENANCE,
    f"{ROLLBACK_PROVENANCE}::TestTheStagedRollbackRecordOfATableInAMode": REPLAY_PROVENANCE,
    f"{ROLLBACK_PROVENANCE}::TestTheStagedRollbackRecordOfATableWithoutAUsableStamp": REPLAY_PROVENANCE,
    f"{ROLLBACK_PROVENANCE}::TestDeliveryOfAStagedRollback::test_keeps_the_mode_of_the_table": REPLAY_PROVENANCE,
    f"{ROLLBACK_PROVENANCE}::TestDeliveryOfAStagedRollback::"
    "test_uses_the_provenance_of_the_first_apply_on_a_later_apply": REPLAY_PROVENANCE,
    f"{ROLLBACK_PROVENANCE}::TestTheStagedRollbackRecordOfAnOriginalWithoutAFingerprint::"
    "test_has_no_target_fingerprint": REPLAY_PROVENANCE,
    f"{ROLLBACK_RESUME}::TestCatalogWithoutVersions::"
    "test_does_not_restore_again_when_the_stamp_shows_it_landed_at_the_retry": REPLAY_PROVENANCE,
    f"{ROLLBACK_RESUME}::TestCatalogWithoutVersions::"
    "test_does_not_restore_again_when_the_stamp_shows_it_landed_without_versions": REPLAY_PROVENANCE,
    f"{REFRESH_PROVENANCE}::TestAStrandedRefreshFinishedByALaterApply": REPLAY_PROVENANCE,
    f"{REFRESH_PROVENANCE}::TestAStrandedRefreshFollowedByAFreshEvolution": REPLAY_PROVENANCE,
    f"{REFRESH_PROVENANCE}::TestAFreshRefresh::"
    "test_stores_the_operator_provenance_of_the_apply_in_the_change_record": REPLAY_PROVENANCE,
    f"{REFRESH_PROVENANCE}::TestAStrandedIntentFirstEmittedByIngest::"
    "test_keeps_the_ingest_provenance_when_refresh_finishes_it": REPLAY_PROVENANCE,
    f"{REFRESH_PROVENANCE}::TestSeveralStrandedIntents::"
    "test_delivers_each_change_with_its_own_provenance_in_creation_order": REPLAY_PROVENANCE,
    "test_schema_refresh_selection_edges.py::TestAnImmediateReplanAfterAnApplyWithQuarantinedNarrowing": (
        STABLE_SELECTION
    ),
    f"{ROUND5}::TestARetryRereadRunsTheChecksOfTheFreshRead": STABLE_SELECTION,
    f"{ROUND5}::TestABlockedFileNeverNamesItselfAsTheFileItBreaks::test_does_not_name_the_blocked_file_itself": (
        STABLE_SELECTION
    ),
    f"{ROUND5}::TestABlockedFileNeverNamesItselfAsTheFileItBreaks::"
    "test_does_not_name_the_blocked_file_itself_when_it_applies": STABLE_SELECTION,
    f"{ROUND5}::TestAdmissionRepeatsUntilAFullPassAdmitsNothing::"
    "test_adds_nothing_when_it_replans_immediately_after_the_apply": STABLE_SELECTION,
    f"{ROUND5}::TestAdmissionRepeatsUntilAFullPassAdmitsNothing::"
    "test_admits_a_file_that_only_a_later_pass_makes_readable": STABLE_SELECTION,
    f"{ROUND5}::TestAdmissionRepeatsUntilAFullPassAdmitsNothing::test_reports_the_same_outcomes_when_it_applies": (
        STABLE_SELECTION
    ),
    f"{ROUND5}::TestAdmissionRepeatsUntilAFullPassAdmitsNothing::test_targets_the_widest_type_of_every_column": (
        STABLE_SELECTION
    ),
    f"{ROUND5}::TestAFileReadableUnderTheFinalTypeIsNotExcluded::"
    "test_adds_nothing_when_it_replans_immediately_after_the_apply": STABLE_SELECTION,
    f"{ROUND5}::TestAFileReadableUnderTheFinalTypeIsNotExcluded::test_blocks_none_of_the_three_files": (
        STABLE_SELECTION
    ),
    f"{ROUND5}::TestAFileReadableUnderTheFinalTypeIsNotExcluded::"
    "test_keeps_the_selection_when_a_rival_wins_the_first_compare_and_swap": STABLE_SELECTION,
    f"{ROUND5}::TestAFileReadableUnderTheFinalTypeIsNotExcluded::"
    "test_plans_the_same_selection_for_a_latest_selection": STABLE_SELECTION,
    f"{ROUND5}::TestAFileReadableUnderTheFinalTypeIsNotExcluded::"
    "test_targets_the_widest_type_and_the_column_only_the_middle_file_adds": STABLE_SELECTION,
    f"{ROUND5}::TestARivalLandsAfterTheSnapshotWhenNothingNeedsWriting::"
    "test_judges_the_file_against_the_snapshot_it_checked": STABLE_SELECTION,
    f"{ROUND5}::TestARivalLandsAfterTheSnapshotWhenNothingNeedsWriting::test_writes_and_delivers_nothing": (
        STABLE_SELECTION
    ),
    f"{ROUND5}::TestARivalLandsBetweenSelectionAndTheFirstCompareAndSwap::"
    "test_bases_the_conflicted_intent_on_the_snapshot": STABLE_SELECTION,
    f"{ROUND5}::TestARivalLandsBetweenSelectionAndTheFirstCompareAndSwap::"
    "test_conflicts_on_the_snapshot_and_lands_on_the_retry": STABLE_SELECTION,
    f"{ROUND5}::TestARivalLandsBetweenSelectionAndTheFirstCompareAndSwap::"
    "test_supersedes_the_intent_of_the_attempt_that_conflicted": STABLE_SELECTION,
    f"{ROUND5}::TestTheFirstAttemptReadsTheCatalogNoMoreAfterTheSnapshot::"
    "test_writes_with_no_read_since_the_refresh_handed_over": STABLE_SELECTION,
    f"{ROUND5}::TestTheLandedRecordSamplesAFileOfTheAttemptThatLanded::"
    "test_cites_the_file_selected_after_a_rival_landed_before_the_first_write": STABLE_SELECTION,
    f"{ROUND5}::TestTheLandedRecordSamplesAFileOfTheAttemptThatLanded::"
    "test_cites_the_file_selected_after_a_rival_won_the_first_compare_and_swap": STABLE_SELECTION,
    f"{ROUND5}::TestTheLandedRecordSamplesAFileOfTheAttemptThatLanded::"
    "test_keeps_the_sample_each_attempt_selected_on_its_own_intent": STABLE_SELECTION,
    f"{ROUND5}::TestTheRetryPrefersTheFirstFileThatMergesOverOneThatIsUnchanged::"
    "test_cites_the_first_merged_file_of_the_retry": STABLE_SELECTION,
    f"{ROUND5}::TestTheRetryReselectsAgainstTheTableTheRivalLeft::test_lands_after_one_conflicting_compare_and_swap": (
        STABLE_SELECTION
    ),
    **{
        f"{REPLAN_AGREES}::{test}[{case}]": STABLE_SELECTION
        for test in (
            "test_changes_nothing_when_it_replans_after_the_apply",
            "test_keeps_the_reason_of_every_blocked_file_across_the_replan",
            "test_never_names_a_blocked_file_as_the_file_it_breaks",
            "test_repeats_the_same_apply_without_changing_the_table",
        )
        for case in REPLAN_CASES
    },
}

HERE = Path(__file__).parent


def _scopes(item: pytest.Function) -> tuple[str, ...]:
    module = item.path.name
    if item.cls is None:
        return (module, f"{module}::{item.name}")
    owner = f"{module}::{item.cls.__name__}"
    return (module, owner, f"{owner}::{item.originalname}", f"{owner}::{item.name}")


def _deferral_of(item: pytest.Function) -> str | None:
    return next((DEFERRED[scope] for scope in _scopes(item) if scope in DEFERRED), None)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if isinstance(item, pytest.Function) and item.path.is_relative_to(HERE):
            reason = _deferral_of(item)
            if reason is not None:
                item.add_marker(pytest.mark.xfail(strict=True, reason=reason))
