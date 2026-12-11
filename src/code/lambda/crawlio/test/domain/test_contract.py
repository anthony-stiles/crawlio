from collections.abc import Callable
from copy import replace
from dataclasses import FrozenInstanceError, fields
from datetime import timedelta
from fnmatch import fnmatchcase

import pytest
from crawlio.domain.contract import (
    ContractError,
    IntegrityMode,
    TableContract,
    TableMode,
)
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionPolicy,
    EvolutionPreset,
    ResolutionMode,
    SchemaChange,
)
from crawlio.domain.file_format import (
    Compression,
    CsvFormat,
    InspectionLimits,
    JsonFormat,
    ParquetFormat,
)
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.layout import PartitionKey, PartitionLayout, S3Location
from crawlio.domain.schema import Column, Schema
from hypothesis import given
from hypothesis import strategies as st

BUCKET = "example-lake"
DEPLOYMENT = "example-dev"
DATABASE = "example_lake"
INVENTORY_PREFIX = "lake/inventory/"
INVENTORY_FILE = "lake/inventory/arrivalYear=2026/arrivalMonth=10/part-0.parquet"
INVENTORY_LAYOUT = PartitionLayout(
    (
        PartitionKey("arrivalyear", "arrivalYear={value}", r"\d{4}"),
        PartitionKey("arrivalmonth", "arrivalMonth={value}", r"\d{2}"),
    )
)
CUSTOMERS_LAYOUT = PartitionLayout((PartitionKey("dt", "dt={value}"),))
NO_PARTITIONS = PartitionLayout(())
path_segments = st.from_regex(r"[a-z0-9=_-]{1,8}", fullmatch=True)


def schema(*columns: tuple[str, str]) -> Schema:
    return Schema(tuple(Column.of(name, type_text) for name, type_text in columns))


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


def change_kinds(changes: tuple[SchemaChange, ...]) -> list[ChangeKind]:
    return [change.kind for change in changes]


BASE_CONTRACT = TableContract(
    deployment=DEPLOYMENT,
    database=DATABASE,
    name="inventory",
    location=S3Location(BUCKET, INVENTORY_PREFIX),
    layout=INVENTORY_LAYOUT,
    file_format=ParquetFormat(),
    baseline=schema(("item_id", "string"), ("quantity", "int")),
    evolution=EvolutionPolicy.from_preset(EvolutionPreset.MANUAL),
    mode=TableMode.ACTIVE,
    timezone="UTC",
    inspection=InspectionLimits(),
    removal_grace=timedelta(minutes=30),
    reconcile_lookback=timedelta(days=2),
    exclude=(),
    partition_index_name=None,
)
RATES_FIELDS: dict[str, object] = {
    "name": "rates",
    "location": S3Location(BUCKET, "lake/rates/"),
    "layout": NO_PARTITIONS,
    "file_format": CsvFormat(),
    "baseline": schema(("comp_cd", "string"), ("rate", "double")),
}
CUSTOMERS_FIELDS: dict[str, object] = {
    "name": "customers",
    "location": S3Location(BUCKET, "lake/customers/"),
    "layout": CUSTOMERS_LAYOUT,
    "file_format": JsonFormat(),
    "baseline": None,
    "exclude": ("**/*.tmp",),
}


def inventory_contract(**changes: object) -> TableContract:
    return replace(BASE_CONTRACT, **changes)


def rates_contract(**changes: object) -> TableContract:
    return replace(BASE_CONTRACT, **{**RATES_FIELDS, **changes})


def customers_contract(**changes: object) -> TableContract:
    return replace(BASE_CONTRACT, **{**CUSTOMERS_FIELDS, **changes})


class TestTableMode:
    def test_has_active_and_shadow_modes_with_serialised_values(self) -> None:
        assert [mode.value for mode in TableMode] == ["active", "shadow"]
        assert [str(mode) for mode in TableMode] == ["active", "shadow"]

    def test_is_parsed_from_its_serialised_value(self) -> None:
        assert TableMode("active") is TableMode.ACTIVE
        assert TableMode("shadow") is TableMode.SHADOW

    def test_rejects_unknown_modes(self) -> None:
        with pytest.raises(ValueError):
            TableMode("passive")


class TestIntegrityMode:
    def test_has_etag_and_sha256_modes_with_serialised_values(self) -> None:
        assert [mode.value for mode in IntegrityMode] == ["etag", "sha256"]
        assert [str(mode) for mode in IntegrityMode] == ["etag", "sha256"]

    def test_is_parsed_from_its_serialised_value(self) -> None:
        assert IntegrityMode("etag") is IntegrityMode.ETAG
        assert IntegrityMode("sha256") is IntegrityMode.SHA256

    @pytest.mark.parametrize("value", ["md5", "SHA256", "ETag", ""])
    def test_rejects_unknown_modes(self, value: str) -> None:
        with pytest.raises(ValueError):
            IntegrityMode(value)


class TestTableContractIntegrity:
    def test_is_etag_when_the_contract_is_built_without_it(self) -> None:
        assert BASE_CONTRACT.integrity is IntegrityMode.ETAG

    def test_keeps_the_mode_the_contract_was_built_with(self) -> None:
        contract = inventory_contract(integrity=IntegrityMode.SHA256)

        assert contract.integrity is IntegrityMode.SHA256


class TestTableContractConstruction:
    def test_exposes_the_values_it_was_built_from(self) -> None:
        contract = customers_contract(
            mode=TableMode.SHADOW,
            timezone="America/New_York",
            partition_index_name="customers_partition_index",
            removal_grace=timedelta(hours=1),
            reconcile_lookback=timedelta(days=3),
            inspection=InspectionLimits(text_head_bytes=1024),
            evolution=EvolutionPolicy.from_preset(EvolutionPreset.ADDITIVE),
        )

        assert contract.deployment == DEPLOYMENT
        assert contract.database == DATABASE
        assert contract.name == "customers"
        assert contract.location == S3Location(BUCKET, "lake/customers/")
        assert contract.layout == CUSTOMERS_LAYOUT
        assert contract.file_format == JsonFormat()
        assert contract.baseline is None
        assert contract.evolution == EvolutionPolicy.from_preset(
            EvolutionPreset.ADDITIVE
        )
        assert contract.mode is TableMode.SHADOW
        assert contract.timezone == "America/New_York"
        assert contract.inspection == InspectionLimits(text_head_bytes=1024)
        assert contract.removal_grace == timedelta(hours=1)
        assert contract.reconcile_lookback == timedelta(days=3)
        assert contract.exclude == ("**/*.tmp",)
        assert contract.partition_index_name == "customers_partition_index"

    def test_declares_its_fields_in_contract_order(self) -> None:
        declared = [field.name for field in fields(TableContract) if field.init]

        assert declared == [
            "deployment",
            "database",
            "name",
            "location",
            "layout",
            "file_format",
            "baseline",
            "evolution",
            "mode",
            "timezone",
            "inspection",
            "removal_grace",
            "reconcile_lookback",
            "exclude",
            "partition_index_name",
            "integrity",
        ]

    @pytest.mark.parametrize(
        ("contract", "qualified_name"),
        [
            (inventory_contract(), "example_lake.inventory"),
            (rates_contract(), "example_lake.rates"),
            (customers_contract(), "example_lake.customers"),
            (inventory_contract(database="example_shadow"), "example_shadow.inventory"),
        ],
    )
    def test_qualified_name_joins_database_and_table(
        self, contract: TableContract, qualified_name: str
    ) -> None:
        assert contract.qualified_name == qualified_name

    def test_accepts_every_file_format(self) -> None:
        formats = [
            inventory_contract(file_format=ParquetFormat()).file_format,
            rates_contract(file_format=CsvFormat(delimiter="|")).file_format,
            customers_contract(file_format=JsonFormat(Compression.GZIP)).file_format,
        ]

        assert formats == [
            ParquetFormat(),
            CsvFormat(delimiter="|"),
            JsonFormat(Compression.GZIP),
        ]

    def test_contracts_built_from_the_same_values_are_equal(self) -> None:
        assert customers_contract() == customers_contract()
        assert len({customers_contract(), customers_contract()}) == 1

    @pytest.mark.parametrize(
        "changes",
        [
            {"name": "other"},
            {"mode": TableMode.SHADOW},
            {"exclude": ("*.log",)},
            {"partition_index_name": "index"},
        ],
    )
    def test_contracts_with_different_values_are_not_equal(
        self, changes: dict[str, object]
    ) -> None:
        assert customers_contract(**changes) != customers_contract()


class TestTableContractImmutability:
    @pytest.mark.parametrize(
        ("field_name", "new_value"),
        [
            ("name", "other"),
            ("mode", TableMode.SHADOW),
            ("exclude", ()),
            ("removal_grace", timedelta(0)),
            ("baseline", None),
            ("integrity", IntegrityMode.SHA256),
        ],
    )
    def test_fields_cannot_be_reassigned(
        self, field_name: str, new_value: object
    ) -> None:
        contract = inventory_contract()
        original_value = getattr(contract, field_name)

        with pytest.raises(FrozenInstanceError):
            assign(contract, field_name, new_value)

        assert getattr(contract, field_name) == original_value

    def test_changed_copies_leave_the_original_untouched(self) -> None:
        original = inventory_contract()

        changed = replace(original, mode=TableMode.SHADOW)

        assert original.mode is TableMode.ACTIVE
        assert changed.mode is TableMode.SHADOW

    def test_changed_copies_are_validated_again(self) -> None:
        with pytest.raises(ContractError):
            replace(rates_contract(), baseline=None)


class TestTableContractInvariants:
    def test_contract_error_is_a_value_error(self) -> None:
        assert issubclass(ContractError, ValueError)

    @pytest.mark.parametrize("field_name", ["deployment", "database", "name"])
    def test_rejects_an_empty_identity_part(self, field_name: str) -> None:
        with pytest.raises(ContractError, match=field_name):
            inventory_contract(**{field_name: ""})

    @pytest.mark.parametrize(
        "file_format", [CsvFormat(), CsvFormat(delimiter="|", header_lines=0)]
    )
    def test_rejects_a_csv_contract_without_a_baseline(
        self, file_format: CsvFormat
    ) -> None:
        with pytest.raises(ContractError, match="baseline"):
            rates_contract(file_format=file_format, baseline=None)

    def test_accepts_a_csv_contract_with_a_baseline(self) -> None:
        contract = rates_contract()

        assert contract.baseline == schema(("comp_cd", "string"), ("rate", "double"))

    @pytest.mark.parametrize("build_contract", [inventory_contract, customers_contract])
    def test_accepts_parquet_and_json_contracts_without_a_baseline(
        self, build_contract: Callable[..., TableContract]
    ) -> None:
        contract = build_contract(baseline=None)

        assert contract.baseline is None

    @pytest.mark.parametrize(
        "column_name", ["arrivalyear", "arrivalYear", "ARRIVALMONTH"]
    )
    def test_rejects_baseline_columns_that_collide_with_partition_keys(
        self, column_name: str
    ) -> None:
        baseline = schema(("item_id", "string"), (column_name, "string"))

        with pytest.raises(ContractError, match=f"(?i){column_name}"):
            inventory_contract(baseline=baseline)

    def test_rejects_collisions_with_partition_keys_named_in_mixed_case(self) -> None:
        layout = PartitionLayout((PartitionKey("ArrivalYear", "arrivalYear={value}"),))

        with pytest.raises(ContractError, match=r"(?i)arrivalyear"):
            inventory_contract(
                layout=layout, baseline=schema(("arrivalyear", "string"))
            )

    @pytest.mark.parametrize(
        "column_name", ["year", "arrivalyears", "arrivalyear_text", "arrival_year"]
    )
    def test_accepts_baseline_columns_that_only_resemble_partition_keys(
        self, column_name: str
    ) -> None:
        baseline = schema(("item_id", "string"), (column_name, "string"))

        contract = inventory_contract(baseline=baseline)

        assert contract.baseline == baseline

    def test_accepts_a_csv_baseline_beside_partition_keys(self) -> None:
        contract = rates_contract(layout=CUSTOMERS_LAYOUT)

        assert contract.layout == CUSTOMERS_LAYOUT

    @pytest.mark.parametrize(
        "removal_grace", [timedelta(seconds=-1), timedelta(days=-1)]
    )
    def test_rejects_a_negative_removal_grace(self, removal_grace: timedelta) -> None:
        with pytest.raises(ContractError, match=r"removal.?grace"):
            inventory_contract(removal_grace=removal_grace)

    @pytest.mark.parametrize(
        "removal_grace", [timedelta(0), timedelta(seconds=1), timedelta(minutes=30)]
    )
    def test_accepts_a_removal_grace_of_zero_or_more(
        self, removal_grace: timedelta
    ) -> None:
        contract = inventory_contract(removal_grace=removal_grace)

        assert contract.removal_grace == removal_grace

    @pytest.mark.parametrize(
        "reconcile_lookback", [timedelta(0), timedelta(seconds=-1), timedelta(days=-2)]
    )
    def test_rejects_a_reconcile_lookback_that_is_not_positive(
        self, reconcile_lookback: timedelta
    ) -> None:
        with pytest.raises(ContractError, match=r"reconcile.?lookback"):
            inventory_contract(reconcile_lookback=reconcile_lookback)

    @pytest.mark.parametrize(
        "reconcile_lookback", [timedelta.resolution, timedelta(hours=1)]
    )
    def test_accepts_a_positive_reconcile_lookback(
        self, reconcile_lookback: timedelta
    ) -> None:
        contract = inventory_contract(reconcile_lookback=reconcile_lookback)

        assert contract.reconcile_lookback == reconcile_lookback


class TestTableContractComparator:
    @pytest.mark.parametrize(
        ("contract", "expected_mode", "is_lenient"),
        [
            pytest.param(
                inventory_contract(), ResolutionMode.BY_NAME, False, id="parquet"
            ),
            pytest.param(rates_contract(), ResolutionMode.BY_POSITION, False, id="csv"),
            pytest.param(customers_contract(), ResolutionMode.BY_NAME, True, id="json"),
            pytest.param(
                customers_contract(file_format=JsonFormat(Compression.GZIP)),
                ResolutionMode.BY_NAME,
                True,
                id="gzip json",
            ),
            pytest.param(
                rates_contract(file_format=CsvFormat(delimiter="|", header_lines=0)),
                ResolutionMode.BY_POSITION,
                False,
                id="headerless csv",
            ),
        ],
    )
    def test_resolves_columns_the_way_the_file_format_requires(
        self, contract: TableContract, expected_mode: ResolutionMode, is_lenient: bool
    ) -> None:
        comparator = contract.comparator()

        assert comparator.mode is expected_mode
        assert comparator.lenient_string is is_lenient

    def test_parquet_comparator_ignores_column_order_and_rejects_type_drift(
        self,
    ) -> None:
        catalog = schema(("id", "string"), ("price", "double"))
        observed = schema(("price", "double"), ("id", "int"))

        diff = inventory_contract().comparator().compare(catalog, observed)

        assert change_kinds(diff.changes) == [ChangeKind.TYPE_CONFLICT]
        assert diff.changes[0].path == "id"

    def test_json_comparator_ignores_column_order_and_reads_scalars_as_strings(
        self,
    ) -> None:
        catalog = schema(("id", "string"), ("price", "double"))
        observed = schema(("price", "double"), ("id", "int"))

        diff = customers_contract().comparator().compare(catalog, observed)

        assert diff.changes == ()

    def test_json_comparator_still_reports_added_columns(self) -> None:
        catalog = schema(("id", "string"))
        observed = schema(("id", "string"), ("score", "int"))

        diff = customers_contract().comparator().compare(catalog, observed)

        assert change_kinds(diff.changes) == [ChangeKind.COLUMN_ADDED]

    def test_csv_comparator_pins_columns_by_position(self) -> None:
        catalog = schema(("comp_cd", "string"), ("rate", "double"))
        observed = schema(("rate", "double"), ("comp_cd", "string"))

        diff = rates_contract().comparator().compare(catalog, observed)

        assert change_kinds(diff.changes) == [
            ChangeKind.POSITION_MISMATCH,
            ChangeKind.POSITION_MISMATCH,
        ]

    def test_csv_comparator_accepts_identical_columns(self) -> None:
        catalog = schema(("comp_cd", "string"), ("rate", "double"))

        diff = rates_contract().comparator().compare(catalog, catalog)

        assert diff.changes == ()

    def test_csv_comparator_reports_trailing_columns_by_position(self) -> None:
        catalog = schema(("comp_cd", "string"), ("rate", "double"))
        observed = schema(
            ("comp_cd", "string"), ("rate", "double"), ("effective", "string")
        )

        diff = rates_contract().comparator().compare(catalog, observed)

        assert change_kinds(diff.changes) == [ChangeKind.COLUMN_ADDED]
        assert diff.changes[0].path == "effective"


class TestTableContractExcludes:
    @pytest.mark.parametrize(
        ("patterns", "relative", "is_excluded"),
        [
            pytest.param(("**/*.tmp",), "a.tmp", True, id="recursive-root"),
            pytest.param(("**/*.tmp",), "dt=1/a.tmp", True, id="recursive-one-deep"),
            pytest.param(("**/*.tmp",), "x=1/b/a.tmp", True, id="recursive-nested"),
            pytest.param(("**/*.tmp",), ".a.tmp", True, id="recursive-hidden-root"),
            pytest.param(
                ("**/*.tmp",), "dt=1/.stage/.a.tmp", True, id="recursive-hidden-nested"
            ),
            pytest.param(("**/*.tmp",), "a.tmp.bak", False, id="recursive-suffix"),
            pytest.param(("**/*.tmp",), "a.parquet", False, id="recursive-other"),
            pytest.param(
                ("**/*.tmp",), "dt=1/a.tmp/b.parquet", False, id="recursive-directory"
            ),
            pytest.param(("*.tmp",), "a.tmp", True, id="flat-root"),
            pytest.param(("*.tmp",), ".a.tmp", True, id="flat-hidden-root"),
            pytest.param(("*.tmp",), "dt=1/a.tmp", False, id="flat-nested"),
            pytest.param(("*.tmp",), "a.parquet", False, id="flat-other"),
            pytest.param(("tmp/**",), "tmp/a", True, id="tree-child"),
            pytest.param(("tmp/**",), "tmp/x/y", True, id="tree-grandchild"),
            pytest.param(("tmp/**",), "other/tmp/a", False, id="tree-not-at-root"),
            pytest.param(("tmp/**",), "tmpx/a", False, id="tree-sibling-name"),
            pytest.param(("tmp/**",), "a.tmp", False, id="tree-file-named-tmp"),
            pytest.param(("dt=*/*.tmp",), "dt=1/a.tmp", True, id="star-in-directory"),
            pytest.param(
                ("dt=*/*.tmp",), "dt=1/x/a.tmp", False, id="star-stops-at-slash"
            ),
            pytest.param(("part-?.json",), "part-1.json", True, id="single-character"),
            pytest.param(("part-?.json",), "part-12.json", False, id="one-only"),
            pytest.param(("a+b.tmp",), "a+b.tmp", True, id="literal-plus"),
            pytest.param(("a+b.tmp",), "aab.tmp", False, id="plus-is-not-regex"),
            pytest.param(("a.tmp",), "x/a.tmp", False, id="literal-root-only"),
            pytest.param(("a.tmp",), "xa.tmp", False, id="literal-whole-name"),
            pytest.param(("*.tmp", "tmp/**"), "a.tmp", True, id="multiple-first"),
            pytest.param(
                ("*.tmp", "tmp/**"), "tmp/x/a.csv", True, id="multiple-second"
            ),
            pytest.param(("*.tmp", "tmp/**"), "dt=1/a.csv", False, id="multiple-none"),
            pytest.param(("*.tmp", "tmp/**"), "dt=1/a.tmp", False, id="multiple-flat"),
            pytest.param((), "a.tmp", False, id="no-globs-file"),
            pytest.param((), "tmp/a", False, id="no-globs-tree"),
            pytest.param((), "", False, id="no-globs-empty"),
        ],
    )
    def test_excludes_what_fully_matches_a_glob(
        self, patterns: tuple[str, ...], relative: str, is_excluded: bool
    ) -> None:
        contract = customers_contract(exclude=patterns)

        assert contract.excludes(relative) is is_excluded

    def test_follows_the_globs_of_a_contract_rebuilt_with_other_excludes(self) -> None:
        original = customers_contract(exclude=("**/*.tmp",))

        rebuilt = replace(original, exclude=("**/*.log",))

        assert rebuilt.excludes("dt=1/a.log")
        assert not rebuilt.excludes("dt=1/a.tmp")
        assert original.excludes("dt=1/a.tmp")
        assert not original.excludes("dt=1/a.log")

    @given(directories=st.lists(path_segments, max_size=4), stem=path_segments)
    def test_recursive_glob_excludes_matching_files_at_any_depth(
        self, directories: list[str], stem: str
    ) -> None:
        contract = customers_contract(exclude=("**/*.tmp",))
        relative = "/".join([*directories, f"{stem}.tmp"])

        assert contract.excludes(relative)
        assert not contract.excludes(relative + ".keep")

    @given(
        directories=st.lists(path_segments, min_size=1, max_size=4), stem=path_segments
    )
    def test_flat_glob_never_excludes_files_below_the_root(
        self, directories: list[str], stem: str
    ) -> None:
        contract = customers_contract(exclude=("*.tmp",))
        relative = "/".join([*directories, f"{stem}.tmp"])

        assert not contract.excludes(relative)


class TestTableContractContains:
    @pytest.mark.parametrize(
        ("bucket", "key", "is_contained"),
        [
            pytest.param(BUCKET, INVENTORY_FILE, True, id="data-file"),
            pytest.param(BUCKET, INVENTORY_PREFIX, True, id="location-itself"),
            pytest.param(BUCKET, "lake/inventory2/part-0.parquet", False, id="sibling"),
            pytest.param(BUCKET, "lake/inventory", False, id="prefix-without-slash"),
            pytest.param(BUCKET, "lake/", False, id="parent"),
            pytest.param("other-lake", INVENTORY_FILE, False, id="other-bucket"),
        ],
    )
    def test_contains_the_keys_below_its_location(
        self, bucket: str, key: str, is_contained: bool
    ) -> None:
        contract = inventory_contract()

        assert contract.contains(bucket, key) is is_contained

    def test_a_location_without_a_prefix_contains_every_key_of_its_bucket(self) -> None:
        contract = inventory_contract(location=S3Location(BUCKET, ""))

        assert contract.contains(BUCKET, INVENTORY_FILE)
        assert not contract.contains("other-lake", INVENTORY_FILE)


literal_patterns = st.text(alphabet=st.characters(exclude_characters="*?["), min_size=1)


class TestTableContractEquality:
    @pytest.mark.parametrize(
        ("field_name", "new_value"),
        [
            pytest.param("deployment", "example-prod", id="deployment"),
            pytest.param("database", "example_shadow", id="database"),
            pytest.param(
                "location", S3Location(BUCKET, "lake/customers_v2/"), id="location"
            ),
            pytest.param("layout", NO_PARTITIONS, id="layout"),
            pytest.param("file_format", JsonFormat(Compression.GZIP), id="file-format"),
            pytest.param("baseline", schema(("id", "string")), id="baseline"),
            pytest.param(
                "evolution",
                EvolutionPolicy.from_preset(EvolutionPreset.ADDITIVE),
                id="evolution",
            ),
            pytest.param("timezone", "America/New_York", id="timezone"),
            pytest.param(
                "inspection", InspectionLimits(text_head_bytes=1024), id="inspection"
            ),
            pytest.param("removal_grace", timedelta(hours=1), id="removal-grace"),
            pytest.param(
                "reconcile_lookback", timedelta(days=7), id="reconcile-lookback"
            ),
            pytest.param("exclude", (), id="exclude-removed"),
            pytest.param("exclude", ("**/*.tmp", "*.log"), id="exclude-added"),
            pytest.param("exclude", ("**/*.TMP",), id="exclude-respelled"),
            pytest.param("integrity", IntegrityMode.SHA256, id="integrity"),
        ],
    )
    def test_every_declared_field_takes_part_in_equality(
        self, field_name: str, new_value: object
    ) -> None:
        original = customers_contract()

        changed = replace(original, **{field_name: new_value})

        assert changed != original
        assert len({changed, original}) == 2

    def test_the_order_of_the_exclude_globs_makes_contracts_differ(self) -> None:
        tmp_first = customers_contract(exclude=("*.tmp", "*.log"))
        log_first = customers_contract(exclude=("*.log", "*.tmp"))

        assert tmp_first != log_first

    def test_equal_contracts_exclude_the_same_objects(self) -> None:
        first = customers_contract(exclude=("tmp/**", "*.tmp"))
        second = customers_contract(exclude=("tmp/**", "*.tmp"))

        assert first == second
        assert first.excludes("tmp/a") is second.excludes("tmp/a") is True
        assert first.excludes("a.tmp") is second.excludes("a.tmp") is True
        assert first.excludes("a.csv") is second.excludes("a.csv") is False

    def test_every_field_is_keyword_only(self) -> None:
        assert all(field.kw_only for field in fields(TableContract) if field.init)


class TestTableContractExcludeGlobSyntax:
    @pytest.mark.parametrize(
        ("pattern", "relative", "is_excluded"),
        [
            pytest.param("part-[ab].json", "part-a.json", True, id="class-member"),
            pytest.param("part-[ab].json", "part-c.json", False, id="class-outsider"),
            pytest.param("part-[ab].json", "part-ab.json", False, id="class-is-one"),
            pytest.param("part-[ab].json", "part-.json", False, id="class-needs-one"),
            pytest.param("part-[0-9].json", "part-5.json", True, id="range-member"),
            pytest.param("part-[0-9].json", "part-x.json", False, id="range-outsider"),
            pytest.param("part-[!ab].json", "part-c.json", True, id="negated-outsider"),
            pytest.param("part-[!ab].json", "part-a.json", False, id="negated-member"),
            pytest.param(
                "part-[!ab].json", "part-.json", False, id="negated-needs-one"
            ),
            pytest.param("a?b", "aXb", True, id="question-mark-one-character"),
            pytest.param("a?b", "ab", False, id="question-mark-needs-one"),
            pytest.param("a?b", "a/b", False, id="question-mark-stops-at-slash"),
            pytest.param("a?b", "aXYb", False, id="question-mark-only-one"),
            pytest.param("a**b", "axb", True, id="double-star-inside-a-name"),
            pytest.param("a**b", "a/b", False, id="double-star-inside-a-name-is-flat"),
            pytest.param("**", "a", True, id="everything-file"),
            pytest.param("**", "x=1/y/a.parquet", True, id="everything-nested"),
            pytest.param("**", ".hidden/_a", True, id="everything-hidden"),
            pytest.param("**", "tmp/", True, id="everything-directory-marker"),
            pytest.param("**", "", True, id="everything-location-itself"),
            pytest.param("a/**/b", "a/b", True, id="middle-recursion-none"),
            pytest.param("a/**/b", "a/x/b", True, id="middle-recursion-one"),
            pytest.param("a/**/b", "a/x/y/b", True, id="middle-recursion-many"),
            pytest.param("a/**/b", "ab", False, id="middle-recursion-needs-slash"),
            pytest.param("a/**/b", "a/xb", False, id="middle-recursion-whole-name"),
            pytest.param("a/**/b", "x/a/b", False, id="middle-recursion-anchored"),
            pytest.param("**/_SUCCESS", "_SUCCESS", True, id="leading-recursion-root"),
            pytest.param(
                "**/_SUCCESS", "dt=1/_SUCCESS", True, id="leading-recursion-nested"
            ),
            pytest.param(
                "**/_SUCCESS",
                "dt=1/x_SUCCESS",
                False,
                id="leading-recursion-whole-name",
            ),
            pytest.param("tmp/**", "tmp/", True, id="tree-directory-marker"),
            pytest.param("tmp/**", "tmp", False, id="tree-needs-the-slash"),
            pytest.param("tmp/", "tmp/", True, id="directory-marker-glob"),
            pytest.param("tmp/", "tmp/a", False, id="directory-marker-glob-not-tree"),
            pytest.param("**/*.tmp", "dt=1/", False, id="file-glob-not-directory"),
            pytest.param("**/*.tmp", "a//b.tmp", True, id="empty-segment-recursion"),
            pytest.param("a/*/b", "a//b", False, id="star-needs-a-name"),
            pytest.param("*", "a/b", False, id="star-stops-at-slash"),
            pytest.param("*", "", False, id="star-needs-a-name-at-root"),
            pytest.param("(x).csv", "(x).csv", True, id="literal-parentheses"),
            pytest.param("(x).csv", "x.csv", False, id="parentheses-are-not-a-group"),
            pytest.param("a|b.tmp", "a|b.tmp", True, id="literal-pipe"),
            pytest.param("a|b.tmp", "a.tmp", False, id="pipe-is-not-alternation"),
            pytest.param("a{2}.tmp", "a{2}.tmp", True, id="literal-braces"),
            pytest.param("a{2}.tmp", "aa.tmp", False, id="braces-are-not-a-repeat"),
            pytest.param("a.b", "aXb", False, id="dot-is-not-a-wildcard"),
            pytest.param("a$b", "a$b", True, id="literal-dollar"),
            pytest.param("^a", "^a", True, id="literal-caret"),
            pytest.param("*.TMP", "a.tmp", False, id="pattern-is-case-sensitive"),
            pytest.param("*.tmp", "A.TMP", False, id="name-is-case-sensitive"),
            pytest.param("*.tmp", "ünï cödé.tmp", True, id="unicode-and-spaces"),
            pytest.param("*.tmp", "my file.tmp", True, id="spaces"),
            pytest.param("my file.tmp", "my file.tmp", True, id="literal-spaces"),
            pytest.param("*.tmp", "a\nb.tmp", True, id="star-matches-a-newline"),
            pytest.param("a", "a\n", False, id="trailing-newline-is-not-ignored"),
            pytest.param("*", ".env", True, id="star-matches-a-dot-file"),
            pytest.param("*.tmp", "dt=1/.a.tmp", False, id="hidden-nested-stays-flat"),
            pytest.param("dt=*/*", "dt=1/.part-0.crc", True, id="star-in-hidden-name"),
            pytest.param("**/*.crc", "dt=1/.part-0.parquet.crc", True, id="crc-file"),
        ],
    )
    def test_follows_shell_glob_semantics(
        self, pattern: str, relative: str, is_excluded: bool
    ) -> None:
        contract = customers_contract(exclude=(pattern,))

        assert contract.excludes(relative) is is_excluded

    @given(pattern=literal_patterns)
    def test_a_pattern_without_wildcards_matches_only_itself(
        self, pattern: str
    ) -> None:
        contract = customers_contract(exclude=(pattern,))

        assert contract.excludes(pattern)
        assert not contract.excludes(pattern + "x")
        assert not contract.excludes("x" + pattern)
        assert not contract.excludes(pattern + "\n")


class TestTableContractContainsSpelling:
    @pytest.mark.parametrize(
        ("bucket", "key"),
        [
            pytest.param("Example-Lake", INVENTORY_FILE, id="bucket-capitalised"),
            pytest.param("EXAMPLE-LAKE", INVENTORY_FILE, id="bucket-upper-case"),
            pytest.param("", INVENTORY_FILE, id="empty-bucket"),
            pytest.param(BUCKET, "Lake/inventory/part-0.parquet", id="prefix-start"),
            pytest.param(BUCKET, "lake/Inventory/part-0.parquet", id="prefix-end"),
            pytest.param(BUCKET, "/" + INVENTORY_FILE, id="leading-slash"),
            pytest.param(BUCKET, "lake//inventory/part-0.parquet", id="empty-segment"),
            pytest.param(BUCKET, "", id="empty-key"),
        ],
    )
    def test_only_the_exact_spelling_of_bucket_and_prefix_is_contained(
        self, bucket: str, key: str
    ) -> None:
        contract = inventory_contract()

        assert not contract.contains(bucket, key)

    @pytest.mark.parametrize(
        "key_below_location",
        [
            "arrivalYear=2026//part-0.parquet",
            "ünï cödé/pärt 0.parquet",
            "a b/c d.parquet",
            "///",
        ],
    )
    def test_contains_keys_with_empty_segments_unicode_and_spaces(
        self, key_below_location: str
    ) -> None:
        contract = inventory_contract()

        assert contract.contains(BUCKET, INVENTORY_PREFIX + key_below_location)


class TestTableContractPartitionKeyCollisions:
    def test_rejects_a_csv_baseline_that_collides_with_a_partition_key(self) -> None:
        with pytest.raises(ContractError, match="dt"):
            rates_contract(layout=CUSTOMERS_LAYOUT, baseline=schema(("dt", "string")))

    def test_rejects_a_json_baseline_that_collides_with_a_partition_key(self) -> None:
        with pytest.raises(ContractError, match="dt"):
            customers_contract(baseline=schema(("id", "string"), ("DT", "string")))

    def test_names_every_colliding_column(self) -> None:
        baseline = schema(
            ("item_id", "string"), ("arrivalMonth", "int"), ("arrivalYear", "int")
        )

        with pytest.raises(ContractError) as raised:
            inventory_contract(baseline=baseline)

        assert "arrivalmonth" in str(raised.value)
        assert "arrivalyear" in str(raised.value)
        assert "item_id" not in str(raised.value)

    def test_collides_with_the_partition_key_name_not_its_directory_spelling(
        self,
    ) -> None:
        layout = PartitionLayout((PartitionKey("year", "arrivalYear={value}"),))

        accepted = inventory_contract(
            layout=layout, baseline=schema(("arrivalyear", "string"))
        )

        assert accepted.layout == layout
        with pytest.raises(ContractError, match="year"):
            inventory_contract(layout=layout, baseline=schema(("YEAR", "string")))

    def test_a_table_without_partition_keys_cannot_collide(self) -> None:
        baseline = schema(("dt", "string"), ("arrivalyear", "string"))

        contract = rates_contract(baseline=baseline)

        assert contract.baseline == baseline


class TestTableContractComparatorOutcomes:
    def test_csv_comparator_ignores_type_differences_by_position(self) -> None:
        catalog = schema(("comp_cd", "string"), ("rate", "double"))
        observed = schema(("comp_cd", "int"), ("rate", "string"))

        diff = rates_contract().comparator().compare(catalog, observed)

        assert diff.changes == ()

    def test_csv_comparator_reports_a_renamed_column_with_both_types(self) -> None:
        catalog = schema(("comp_cd", "string"), ("rate", "double"))
        observed = schema(("comp_cd", "string"), ("price", "string"))

        diff = rates_contract().comparator().compare(catalog, observed)

        assert diff.changes == (
            SchemaChange(
                ChangeKind.POSITION_MISMATCH,
                "rate",
                PrimitiveType("double"),
                PrimitiveType("string"),
            ),
        )

    def test_csv_comparator_reports_missing_trailing_columns(self) -> None:
        catalog = schema(("comp_cd", "string"), ("rate", "double"))
        observed = schema(("comp_cd", "string"))

        diff = rates_contract().comparator().compare(catalog, observed)

        assert change_kinds(diff.changes) == [ChangeKind.COLUMN_MISSING]
        assert diff.changes[0].path == "rate"

    def test_parquet_comparator_reports_added_and_missing_columns_by_name(
        self,
    ) -> None:
        catalog = schema(("item_id", "string"), ("quantity", "int"))
        observed = schema(("item_id", "string"), ("price", "double"))

        diff = inventory_contract().comparator().compare(catalog, observed)

        assert sorted(change_kinds(diff.changes)) == [
            ChangeKind.COLUMN_ADDED,
            ChangeKind.COLUMN_MISSING,
        ]
        assert {change.path for change in diff.changes} == {"price", "quantity"}

    @pytest.mark.parametrize(
        "build_contract",
        [inventory_contract, customers_contract],
        ids=["parquet", "json"],
    )
    def test_by_name_comparators_report_widened_types(
        self, build_contract: Callable[..., TableContract]
    ) -> None:
        catalog = schema(("quantity", "int"))
        observed = schema(("quantity", "bigint"))

        diff = build_contract().comparator().compare(catalog, observed)

        assert change_kinds(diff.changes) == [ChangeKind.TYPE_WIDENED]

    def test_json_comparator_is_lenient_only_for_string_columns(self) -> None:
        catalog = schema(("price", "double"))
        observed = schema(("price", "string"))

        diff = customers_contract().comparator().compare(catalog, observed)

        assert change_kinds(diff.changes) == [ChangeKind.TYPE_CONFLICT]


BLANK_IDENTITY_PARTS = [
    pytest.param(" ", id="space"),
    pytest.param("\t", id="tab"),
    pytest.param("\n", id="line-feed"),
    pytest.param("\r", id="carriage-return"),
    pytest.param("\f", id="form-feed"),
    pytest.param("\v", id="vertical-tab"),
    pytest.param(" \t\n\r\f\v", id="every-ascii-whitespace"),
    pytest.param("\v \t", id="mixed-ascii-whitespace"),
    pytest.param("\u00a0", id="no-break-space"),
    pytest.param("\u3000", id="ideographic-space"),
    pytest.param("\u2003", id="em-space"),
    pytest.param("\u0085", id="next-line"),
    pytest.param("\u2028", id="line-separator"),
    pytest.param("\x1c", id="file-separator"),
    pytest.param("\u00a0\u3000\u2003", id="several-unicode-whitespace"),
    pytest.param(" \u00a0\t\u3000\n", id="ascii-mixed-with-unicode-whitespace"),
]
IDENTITY_FIELDS = ["deployment", "database", "name"]
NON_BLANK_IDENTITY_PARTS = [
    pytest.param("\u200b", id="zero-width-space"),
    pytest.param("\ufeff", id="byte-order-mark"),
    pytest.param("\u00a0inventory\u3000", id="padded-with-unicode-whitespace"),
    pytest.param("example lake", id="inner-space"),
]
CLASS_GLOB_CASES = [
    pytest.param("a[!x]b", "a/b", False, id="negated-class-skips-separator"),
    pytest.param("a[!x]b", "acb", True, id="negated-class-matches-other-character"),
    pytest.param("a[!x]b", "axb", False, id="negated-class-skips-its-member"),
    pytest.param("a[!a-z]b", "a/b", False, id="negated-range-skips-separator"),
    pytest.param("a[!a-z]b", "a5b", True, id="negated-range-matches-outsider"),
    pytest.param("a[!a-z]b", "aqb", False, id="negated-range-skips-its-member"),
    pytest.param("a[!0-9]b", "a/b", False, id="negated-digits-skip-separator"),
    pytest.param("a[!0-9]b", "axb", True, id="negated-digits-match-letter"),
    pytest.param("a[!0-9]b", "a7b", False, id="negated-digits-skip-digit"),
    pytest.param("a[+-0]b", "a/b", False, id="range-spanning-separator-skips-it"),
    pytest.param("a[+-0]b", "a0b", True, id="range-spanning-separator-keeps-end"),
    pytest.param("a[+-0]b", "a+b", True, id="range-spanning-separator-keeps-start"),
    pytest.param("a[+-0]b", "a1b", False, id="range-spanning-separator-skips-more"),
    pytest.param("a[/]b", "a/b", False, id="class-of-only-the-separator"),
    pytest.param("a[!/]b", "a/b", False, id="negated-class-of-the-separator"),
    pytest.param("a[a/]b", "a/b", False, id="class-listing-the-separator"),
    pytest.param("dt=[!x]*", "dt=/a", False, id="class-before-star-skips-separator"),
    pytest.param("a[!x]", "a/", False, id="class-skips-trailing-separator"),
    pytest.param("a[!x]/b", "a//b", False, id="class-skips-separator-before-one"),
    pytest.param("a/[!x]b", "a//b", False, id="class-skips-separator-after-one"),
    pytest.param("**/[!x]", "a/b", True, id="class-after-recursive-prefix"),
    pytest.param("**/[!.]*", "a.parquet", True, id="visible-file-at-root"),
    pytest.param("**/[!.]*", "dt=1/part-0.csv", True, id="visible-file-in-partition"),
    pytest.param("**/[!.]*", "dt=1/x/y.csv", True, id="visible-file-nested"),
    pytest.param("**/[!.]*", ".crc", False, id="hidden-file-at-root"),
    pytest.param("**/[!.]*", "dt=1/.part-0.crc", False, id="hidden-file-in-partition"),
    pytest.param("**/[!.]*", ".stage/a.csv", True, id="visible-file-in-hidden-folder"),
    pytest.param("**/[!_]*", "dt=1/_SUCCESS", False, id="underscore-file"),
    pytest.param("**/[!_]*", "dt=1/data.csv", True, id="non-underscore-file"),
    pytest.param("dt=[0-9]*/[!.]*", "dt=1/part-0.csv", True, id="digit-partition"),
    pytest.param("dt=[0-9]*/[!.]*", "dt=x/part-0.csv", False, id="letter-partition"),
    pytest.param("dt=[0-9]*/[!.]*", "dt=1/.hidden", False, id="hidden-in-partition"),
    pytest.param("[!.]*.csv", "a.csv", True, id="visible-csv"),
    pytest.param("[!.]*.csv", ".a.csv", False, id="hidden-csv"),
    pytest.param("[!.]*.csv", "dt=1/a.csv", False, id="csv-below-the-root"),
    pytest.param("part-[0-9][0-9].json", "part-12.json", True, id="two-classes"),
    pytest.param("part-[0-9][0-9].json", "part-1x.json", False, id="second-class"),
]
LITERAL_TOKENS = ("a", "b", ".", "0")
WILDCARD_TOKENS = ("?", "*")
RECURSION_SPANS_EMPTY_SEGMENTS_CASES = [
    pytest.param("**/a", "/a", True, id="leading-spans-one-empty-segment"),
    pytest.param("**/a", "//a", True, id="leading-spans-two-empty-segments"),
    pytest.param("**/a", "x//a", True, id="leading-spans-a-name-then-an-empty-one"),
    pytest.param("**/a", "/x/a", True, id="leading-spans-an-empty-one-then-a-name"),
    pytest.param("**/*.tmp", "/b.tmp", True, id="leading-then-a-wildcard-name"),
    pytest.param("a/**/b", "a//b", True, id="middle-spans-one-empty-segment"),
    pytest.param("a/**/b", "a///b", True, id="middle-spans-two-empty-segments"),
    pytest.param("a/**/b", "a/x//y/b", True, id="middle-spans-names-and-empty-ones"),
    pytest.param("tmp/**", "tmp//", True, id="trailing-spans-empty-segments"),
    pytest.param("tmp/**", "tmp//x", True, id="trailing-spans-empty-then-a-name"),
    pytest.param("**/a", "a/", False, id="the-last-name-must-still-match"),
    pytest.param("**/a", "/", False, id="the-last-name-is-never-empty"),
    pytest.param("a/**/b", "a/", False, id="middle-recursion-still-needs-its-tail"),
    pytest.param("a/b", "a//b", False, id="a-literal-segment-is-not-recursive"),
    pytest.param("a/?/b", "a//b", False, id="question-mark-needs-a-character"),
]
LITERAL_BRACKET_AND_ESCAPE_CASES = [
    pytest.param("a[^x]b", "a^b", True, id="caret-is-a-class-member"),
    pytest.param("a[^x]b", "axb", True, id="caret-class-keeps-its-letter"),
    pytest.param("a[^x]b", "acb", False, id="caret-does-not-negate"),
    pytest.param("a[^x]b", "a/b", False, id="caret-class-never-matches-the-separator"),
    pytest.param("a\\*b", "a\\xb", True, id="backslash-is-literal-before-a-star"),
    pytest.param("a\\*b", "a*b", False, id="backslash-does-not-escape-a-star"),
    pytest.param("a\\?b", "a\\xb", True, id="backslash-is-literal-before-a-question"),
    pytest.param("a\\?b", "a?b", False, id="backslash-does-not-escape-a-question"),
    pytest.param("a[b", "a[b", True, id="unclosed-class-is-literal"),
    pytest.param("a[b", "ab", False, id="unclosed-class-is-not-a-class"),
    pytest.param("a[!]b", "a[!]b", True, id="class-without-members-is-literal"),
    pytest.param("a[!]b", "axb", False, id="class-without-members-is-not-negation"),
    pytest.param("a[!]b", "a!b", False, id="class-without-members-is-not-a-bang"),
    pytest.param("a[-a]b", "a-b", True, id="leading-hyphen-is-a-member"),
    pytest.param("a[-a]b", "aab", True, id="leading-hyphen-keeps-the-letter"),
    pytest.param("a[a-]b", "a-b", True, id="trailing-hyphen-is-a-member"),
    pytest.param("a[a-]b", "abb", False, id="trailing-hyphen-is-not-a-range"),
    pytest.param("a[c-a]b", "abb", False, id="reversed-range-matches-nothing-between"),
    pytest.param("a[*]b", "a*b", True, id="star-in-a-class-is-literal"),
    pytest.param("a[*]b", "axb", False, id="star-in-a-class-is-not-a-wildcard"),
    pytest.param("a[?]b", "a?b", True, id="question-in-a-class-is-literal"),
    pytest.param("a[?]b", "axb", False, id="question-in-a-class-is-not-a-wildcard"),
    pytest.param("a[.]b", "a.b", True, id="dot-in-a-class-is-literal"),
    pytest.param("a[.]b", "axb", False, id="dot-in-a-class-is-not-a-wildcard"),
    pytest.param("a?b", "a\U0001f600b", True, id="question-mark-matches-one-emoji"),
    pytest.param(
        "a?b", "a\U0001f600\U0001f600b", False, id="question-mark-is-one-emoji-only"
    ),
    pytest.param("a***b", "ab", True, id="star-run-inside-a-name-matches-nothing"),
    pytest.param("a***b", "axb", True, id="star-run-inside-a-name-matches-a-letter"),
    pytest.param("a***b", "a/b", False, id="star-run-inside-a-name-is-flat"),
]
STAR_RUNS = ("***", "****", "*****")
STAR_RUN_SEGMENT_CASES = [
    pytest.param("a/", "", "a/", False, id="trailing-segment-needs-a-name"),
    pytest.param("", "/a", "/a", False, id="leading-segment-needs-a-name"),
    pytest.param("a/", "/b", "a//b", False, id="middle-segment-needs-a-name"),
    pytest.param("a/", "", "a/x", True, id="trailing-segment-matches-a-name"),
    pytest.param("", "/a", "x/a", True, id="leading-segment-matches-a-name"),
    pytest.param("a/", "/b", "a/x/b", True, id="middle-segment-matches-a-name"),
    pytest.param("a/", "/b", "a/x/y/b", False, id="middle-segment-is-one-segment"),
]
spanned_segments = st.lists(st.text(alphabet="x=.-", max_size=3), max_size=4)
CLASS_TOKENS = ("[ab]", "[!a]", "[!.]", "[a-c]", "[0-9]", "[!0-9]", "[+-0]", "[!x]")
SEPARATOR_CLASS_TOKENS = ("[/]", "[!/]", "[a/]")
MEMBER_OF_CLASS = {
    "[ab]": "a",
    "[!a]": "b",
    "[!.]": "b",
    "[a-c]": "b",
    "[0-9]": "5",
    "[!0-9]": "x",
    "[+-0]": "0",
    "[!x]": "a",
    "[/]": "/",
    "[!/]": "x",
    "[a/]": "a",
}
PATH_TEXT_OF_TOKEN = {
    **{token: token for token in LITERAL_TOKENS},
    "?": "x",
    "*": "x",
    **MEMBER_OF_CLASS,
}
PATH_CHARACTERS = "ab.05+x/"
SEPARATOR = "/"
slash_free_glob_tokens = st.sampled_from(
    [*LITERAL_TOKENS, *WILDCARD_TOKENS, *CLASS_TOKENS, *SEPARATOR_CLASS_TOKENS]
)
segment_glob_tokens = st.sampled_from(
    [*LITERAL_TOKENS, *WILDCARD_TOKENS, *CLASS_TOKENS]
)
class_positions = st.tuples(
    st.lists(slash_free_glob_tokens, max_size=3),
    st.sampled_from([*CLASS_TOKENS, *SEPARATOR_CLASS_TOKENS]),
    st.lists(slash_free_glob_tokens, max_size=3),
).filter(lambda parts: "**" not in "".join([*parts[0], parts[1], *parts[2]]))
glob_segments = st.lists(
    st.lists(segment_glob_tokens, min_size=1, max_size=3).filter(
        lambda tokens: "**" not in "".join(tokens)
    ),
    min_size=1,
    max_size=3,
)


def matches_segment_by_segment(glob_pattern: str, path: str) -> bool:
    glob_parts = glob_pattern.split(SEPARATOR)
    path_parts = path.split(SEPARATOR)

    return len(glob_parts) == len(path_parts) and all(
        path_part and fnmatchcase(path_part, glob_part)
        for glob_part, path_part in zip(glob_parts, path_parts, strict=True)
    )


def path_piece_for(token: str) -> st.SearchStrategy[str]:
    if token in LITERAL_TOKENS:
        return st.just(token)
    if token == "*":
        return st.text(alphabet=PATH_CHARACTERS, max_size=2)

    return st.one_of(
        st.just(PATH_TEXT_OF_TOKEN[token]), st.sampled_from(PATH_CHARACTERS)
    )


class TestTableContractBlankIdentity:
    @pytest.mark.parametrize("blank", BLANK_IDENTITY_PARTS)
    @pytest.mark.parametrize("field_name", IDENTITY_FIELDS)
    def test_rejects_an_identity_part_made_only_of_whitespace(
        self, field_name: str, blank: str
    ) -> None:
        with pytest.raises(ContractError, match=field_name):
            inventory_contract(**{field_name: blank})

    @pytest.mark.parametrize("name", NON_BLANK_IDENTITY_PARTS)
    @pytest.mark.parametrize("field_name", IDENTITY_FIELDS)
    def test_accepts_an_identity_part_that_is_not_only_whitespace(
        self, field_name: str, name: str
    ) -> None:
        contract = inventory_contract(**{field_name: name})

        assert getattr(contract, field_name) == name


class TestTableContractExcludeCharacterClasses:
    @pytest.mark.parametrize(("pattern", "relative", "is_excluded"), CLASS_GLOB_CASES)
    def test_a_class_matches_within_a_segment_and_never_the_separator(
        self, pattern: str, relative: str, is_excluded: bool
    ) -> None:
        contract = customers_contract(exclude=(pattern,))

        assert contract.excludes(relative) is is_excluded

    @pytest.mark.parametrize("class_token", [*CLASS_TOKENS, *SEPARATOR_CLASS_TOKENS])
    def test_no_class_matches_the_separator_between_two_names(
        self, class_token: str
    ) -> None:
        contract = customers_contract(exclude=(f"a{class_token}b",))

        assert not contract.excludes("a/b")

    @given(class_positions)
    def test_a_glob_without_separators_never_matches_through_a_class(
        self, parts: tuple[list[str], str, list[str]]
    ) -> None:
        before, class_token, after = parts
        glob_pattern = "".join([*before, class_token, *after])
        path = "".join(
            [
                *(PATH_TEXT_OF_TOKEN[token] for token in before),
                SEPARATOR,
                *(PATH_TEXT_OF_TOKEN[token] for token in after),
            ]
        )
        contract = customers_contract(exclude=(glob_pattern,))

        assert not contract.excludes(path)

    @given(st.data())
    def test_a_glob_matches_exactly_when_every_segment_matches_its_segment(
        self, data: st.DataObject
    ) -> None:
        segments = data.draw(glob_segments)
        glob_pattern = SEPARATOR.join("".join(tokens) for tokens in segments)
        path = SEPARATOR.join(
            "".join(data.draw(path_piece_for(token)) for token in tokens)
            for tokens in segments
        )
        contract = customers_contract(exclude=(glob_pattern,))

        assert contract.excludes(path) is matches_segment_by_segment(glob_pattern, path)


class TestTableContractExcludeRecursionAcrossEmptySegments:
    @pytest.mark.parametrize(
        ("pattern", "relative", "is_excluded"), RECURSION_SPANS_EMPTY_SEGMENTS_CASES
    )
    def test_recursion_spans_any_number_of_segments_including_empty_ones(
        self, pattern: str, relative: str, is_excluded: bool
    ) -> None:
        contract = customers_contract(exclude=(pattern,))

        assert contract.excludes(relative) is is_excluded

    @given(spanned_segments)
    def test_leading_recursion_spans_whatever_precedes_the_name(
        self, spanned: list[str]
    ) -> None:
        contract = customers_contract(exclude=("**/a",))

        assert contract.excludes(SEPARATOR.join([*spanned, "a"]))

    @given(spanned_segments)
    def test_middle_recursion_spans_whatever_lies_between_its_neighbours(
        self, spanned: list[str]
    ) -> None:
        contract = customers_contract(exclude=("x/**/a",))

        assert contract.excludes(SEPARATOR.join(["x", *spanned, "a"]))


class TestTableContractExcludeLiteralBracketsAndEscapes:
    @pytest.mark.parametrize(
        ("pattern", "relative", "is_excluded"), LITERAL_BRACKET_AND_ESCAPE_CASES
    )
    def test_matches_brackets_backslashes_and_unusual_names_like_fnmatch_within_a_segment(
        self, pattern: str, relative: str, is_excluded: bool
    ) -> None:
        contract = customers_contract(exclude=(pattern,))

        assert contract.excludes(relative) is is_excluded


class TestTableContractExcludeStarRunSegments:
    @pytest.mark.parametrize("star_run", STAR_RUNS)
    @pytest.mark.parametrize(
        ("before", "after", "relative", "is_excluded"), STAR_RUN_SEGMENT_CASES
    )
    def test_a_run_of_stars_forming_a_whole_segment_needs_a_name_like_a_single_star(
        self, star_run: str, before: str, after: str, is_excluded: bool, relative: str
    ) -> None:
        single_star_contract = customers_contract(exclude=(f"{before}*{after}",))
        star_run_contract = customers_contract(exclude=(f"{before}{star_run}{after}",))

        assert single_star_contract.excludes(relative) is is_excluded
        assert star_run_contract.excludes(relative) is is_excluded
