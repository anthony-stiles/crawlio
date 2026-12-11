import json
from copy import replace
from dataclasses import FrozenInstanceError, fields
from datetime import timedelta
from itertools import combinations

import pytest
from crawlio.config.contracts import ContractBuilder
from crawlio.config.document import CrawlioConfig
from crawlio.config.errors import ConfigError
from crawlio.config.loader import ConfigLoader
from crawlio.config.registry import (
    ContractRegistry,
    ExcludedObject,
    HiddenObject,
    LocatedObject,
    MisplacedObject,
    ObjectResolution,
    RegistryError,
    ResolutionKind,
    UntrackedObject,
)
from crawlio.domain.contract import TableContract, TableMode
from crawlio.domain.evolution import EvolutionPolicy, EvolutionPreset
from crawlio.domain.file_format import (
    CsvFormat,
    InspectionLimits,
    JsonFormat,
    ParquetFormat,
)
from crawlio.domain.layout import (
    LayoutMismatch,
    ObjectClassification,
    PartitionKey,
    PartitionLayout,
    PartitionPath,
    S3Location,
)
from crawlio.domain.schema import Column, Schema
from hypothesis import given
from hypothesis import strategies as st

BUCKET = "example-lake"
DEPLOYMENT = "example-dev"
DATABASE = "example_lake"
INVENTORY_PREFIX = "lake/inventory/"
INVENTORY_DIRECTORY = "arrivalYear=2026/arrivalMonth=10/"
INVENTORY_RELATIVE = INVENTORY_DIRECTORY + "part-0.parquet"
INVENTORY_KEY = INVENTORY_PREFIX + INVENTORY_RELATIVE
CUSTOMERS_RELATIVE = "dt=2026-01-01/part-0.json"
CUSTOMERS_KEY = "lake/customers/" + CUSTOMERS_RELATIVE
INVENTORY_LAYOUT = PartitionLayout(
    (
        PartitionKey("arrivalyear", "arrivalYear={value}", r"\d{4}"),
        PartitionKey("arrivalmonth", "arrivalMonth={value}", r"\d{2}"),
    )
)
CUSTOMERS_LAYOUT = PartitionLayout((PartitionKey("dt", "dt={value}"),))
NO_PARTITIONS = PartitionLayout(())


def schema(*columns: tuple[str, str]) -> Schema:
    return Schema(tuple(Column.of(name, type_text) for name, type_text in columns))


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


def layout_error(contract: TableContract, relative: str) -> str:
    with pytest.raises(LayoutMismatch) as raised:
        contract.layout.parse(relative)

    return str(raised.value)


def kind_of(resolution: ObjectResolution) -> ResolutionKind:
    match resolution:
        case UntrackedObject():
            return ResolutionKind.UNTRACKED
        case ExcludedObject():
            return ResolutionKind.EXCLUDED
        case HiddenObject():
            return ResolutionKind.HIDDEN
        case MisplacedObject():
            return ResolutionKind.LAYOUT_VIOLATION
        case LocatedObject():
            return ResolutionKind.LOCATED


BASE_CONTRACT = TableContract(
    deployment=DEPLOYMENT,
    database=DATABASE,
    name="inventory",
    location=S3Location(BUCKET, INVENTORY_PREFIX),
    layout=INVENTORY_LAYOUT,
    file_format=ParquetFormat(),
    baseline=None,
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
    "exclude": ("**/*.tmp",),
}


def inventory_contract(**changes: object) -> TableContract:
    return replace(BASE_CONTRACT, **changes)


def rates_contract(**changes: object) -> TableContract:
    return replace(BASE_CONTRACT, **{**RATES_FIELDS, **changes})


def customers_contract(**changes: object) -> TableContract:
    return replace(BASE_CONTRACT, **{**CUSTOMERS_FIELDS, **changes})


INVENTORY = inventory_contract()
RATES = rates_contract()
CUSTOMERS = customers_contract()
REGISTRY = ContractRegistry([INVENTORY, RATES, CUSTOMERS])
LOCATED_INVENTORY = LocatedObject(
    contract=INVENTORY,
    relative=INVENTORY_RELATIVE,
    partition=PartitionPath(("2026", "10"), INVENTORY_DIRECTORY, "part-0.parquet"),
)


class TestResolutionKind:
    def test_names_the_five_ways_an_object_can_resolve(self) -> None:
        assert [kind.value for kind in ResolutionKind] == [
            "untracked",
            "excluded",
            "hidden",
            "layout_violation",
            "located",
        ]

    def test_is_parsed_from_its_serialised_value(self) -> None:
        assert ResolutionKind("layout_violation") is ResolutionKind.LAYOUT_VIOLATION


class TestResolutionVariants:
    @pytest.mark.parametrize(
        ("variant", "kind"),
        [
            (UntrackedObject, ResolutionKind.UNTRACKED),
            (ExcludedObject, ResolutionKind.EXCLUDED),
            (HiddenObject, ResolutionKind.HIDDEN),
            (MisplacedObject, ResolutionKind.LAYOUT_VIOLATION),
            (LocatedObject, ResolutionKind.LOCATED),
        ],
    )
    def test_each_variant_is_tagged_with_its_kind(
        self, variant: type[ObjectResolution], kind: ResolutionKind
    ) -> None:
        assert variant.kind is kind
        assert "kind" not in [field.name for field in fields(variant)]

    @pytest.mark.parametrize(
        ("variant", "field_names"),
        [
            (UntrackedObject, []),
            (ExcludedObject, ["contract", "relative"]),
            (HiddenObject, ["contract", "relative", "classification"]),
            (MisplacedObject, ["contract", "relative", "reason"]),
            (LocatedObject, ["contract", "relative", "partition"]),
        ],
    )
    def test_each_variant_carries_only_its_own_data(
        self, variant: type[ObjectResolution], field_names: list[str]
    ) -> None:
        assert [field.name for field in fields(variant)] == field_names

    def test_instances_expose_the_kind_of_their_variant(self) -> None:
        assert UntrackedObject().kind is ResolutionKind.UNTRACKED
        assert LOCATED_INVENTORY.kind is ResolutionKind.LOCATED

    @pytest.mark.parametrize(
        ("resolution", "field_name"),
        [
            pytest.param(
                ExcludedObject(contract=CUSTOMERS, relative="a.tmp"),
                "relative",
                id="excluded",
            ),
            pytest.param(
                HiddenObject(
                    contract=INVENTORY,
                    relative="_SUCCESS",
                    classification=ObjectClassification.HIDDEN,
                ),
                "classification",
                id="hidden",
            ),
            pytest.param(
                MisplacedObject(contract=INVENTORY, relative="stray", reason="why"),
                "reason",
                id="misplaced",
            ),
            pytest.param(LOCATED_INVENTORY, "partition", id="located"),
        ],
    )
    def test_resolutions_cannot_be_modified(
        self, resolution: ObjectResolution, field_name: str
    ) -> None:
        with pytest.raises(FrozenInstanceError):
            assign(resolution, field_name, None)

    def test_resolutions_with_the_same_values_are_equal(self) -> None:
        assert UntrackedObject() == UntrackedObject()
        assert ExcludedObject(contract=CUSTOMERS, relative="a.tmp") == ExcludedObject(
            contract=CUSTOMERS, relative="a.tmp"
        )
        assert ExcludedObject(contract=CUSTOMERS, relative="a.tmp") != ExcludedObject(
            contract=CUSTOMERS, relative="b.tmp"
        )


class TestContractRegistryConstruction:
    def test_exposes_the_contracts_in_the_given_order(self) -> None:
        registry = ContractRegistry([CUSTOMERS, INVENTORY, RATES])

        assert registry.contracts == (CUSTOMERS, INVENTORY, RATES)

    def test_accepts_any_iterable_of_contracts(self) -> None:
        registry = ContractRegistry(contract for contract in (RATES, CUSTOMERS))

        assert registry.contracts == (RATES, CUSTOMERS)

    def test_an_empty_registry_tracks_nothing(self) -> None:
        registry = ContractRegistry([])

        assert registry.contracts == ()
        assert registry.contract(DATABASE, "inventory") is None
        assert registry.resolve(BUCKET, INVENTORY_KEY) == UntrackedObject()

    def test_registry_error_is_a_value_error(self) -> None:
        assert issubclass(RegistryError, ValueError)

    def test_rejects_two_contracts_with_the_same_qualified_name(self) -> None:
        duplicate = inventory_contract(
            location=S3Location(BUCKET, "lake/inventory_copy/")
        )

        with pytest.raises(RegistryError, match=r"example_lake\.inventory"):
            ContractRegistry([INVENTORY, duplicate])

    def test_accepts_the_same_table_name_in_different_databases(self) -> None:
        shadow = inventory_contract(
            database="example_shadow",
            location=S3Location(BUCKET, "lake/inventory_shadow/"),
        )

        registry = ContractRegistry([INVENTORY, shadow])

        assert registry.contracts == (INVENTORY, shadow)

    @pytest.mark.parametrize(
        "other_prefix",
        [
            pytest.param("lake/inventory/", id="equal"),
            pytest.param("lake/inventory/archive/", id="nested"),
            pytest.param("lake/", id="parent"),
            pytest.param("", id="bucket-root"),
        ],
    )
    def test_rejects_overlapping_locations_in_either_order(
        self, other_prefix: str
    ) -> None:
        other = rates_contract(location=S3Location(BUCKET, other_prefix))

        with pytest.raises(RegistryError, match="overlap"):
            ContractRegistry([INVENTORY, other])
        with pytest.raises(RegistryError, match="overlap"):
            ContractRegistry([other, INVENTORY])

    @pytest.mark.parametrize(
        "other_prefix",
        ["lake/inventory2/", "lake/inv/", "lake/inventory-archive/", "other/"],
    )
    def test_accepts_sibling_locations_in_the_same_bucket(
        self, other_prefix: str
    ) -> None:
        other = rates_contract(location=S3Location(BUCKET, other_prefix))

        registry = ContractRegistry([INVENTORY, other])

        assert registry.contracts == (INVENTORY, other)

    def test_accepts_the_same_prefix_in_different_buckets(self) -> None:
        mirror = rates_contract(location=S3Location("example-mirror", INVENTORY_PREFIX))

        registry = ContractRegistry([INVENTORY, mirror])

        assert registry.contracts == (INVENTORY, mirror)


class TestContractLookup:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [("inventory", INVENTORY), ("rates", RATES), ("customers", CUSTOMERS)],
    )
    def test_finds_a_contract_by_database_and_name(
        self, name: str, expected: TableContract
    ) -> None:
        assert REGISTRY.contract(DATABASE, name) == expected

    @pytest.mark.parametrize(
        ("database", "name"),
        [
            (DATABASE, "unknown"),
            ("other_database", "inventory"),
            (DATABASE, ""),
            ("", "inventory"),
        ],
    )
    def test_returns_nothing_for_an_unknown_table(
        self, database: str, name: str
    ) -> None:
        assert REGISTRY.contract(database, name) is None

    def test_tells_apart_tables_with_the_same_name_in_two_databases(self) -> None:
        shadow = inventory_contract(
            database="example_shadow",
            location=S3Location(BUCKET, "lake/inventory_shadow/"),
        )
        registry = ContractRegistry([INVENTORY, shadow])

        assert registry.contract(DATABASE, "inventory") == INVENTORY
        assert registry.contract("example_shadow", "inventory") == shadow


class TestResolveUntracked:
    @pytest.mark.parametrize(
        ("bucket", "key"),
        [
            pytest.param(BUCKET, "other/part-0.parquet", id="outside-every-prefix"),
            pytest.param(BUCKET, "lake/part-0.parquet", id="parent-of-a-prefix"),
            pytest.param(BUCKET, "inventory/part-0.parquet", id="prefix-not-at-root"),
            pytest.param(
                BUCKET,
                "lake/inventory2/arrivalYear=2026/arrivalMonth=10/part-0.parquet",
                id="sibling-prefix",
            ),
            pytest.param(BUCKET, "lake/inventory", id="prefix-without-slash"),
            pytest.param(
                BUCKET, "lake/inventory_$folder$", id="folder-marker-of-prefix"
            ),
            pytest.param("other-lake", INVENTORY_KEY, id="other-bucket"),
            pytest.param("example-lake-2", INVENTORY_KEY, id="bucket-with-same-start"),
            pytest.param("example-lak", INVENTORY_KEY, id="bucket-with-shorter-name"),
        ],
    )
    def test_objects_no_contract_covers_are_untracked(
        self, bucket: str, key: str
    ) -> None:
        assert REGISTRY.resolve(bucket, key) == UntrackedObject()


class TestResolveExcluded:
    @pytest.mark.parametrize(
        "relative",
        [
            pytest.param("part-0.json.tmp", id="root"),
            pytest.param("dt=2026-01-01/part-0.json.tmp", id="partition"),
            pytest.param("dt=2026-01-01/stage/part-0.json.tmp", id="nested"),
        ],
    )
    def test_objects_matching_an_exclude_glob_are_excluded(self, relative: str) -> None:
        resolution = REGISTRY.resolve(BUCKET, "lake/customers/" + relative)

        assert resolution == ExcludedObject(contract=CUSTOMERS, relative=relative)

    @pytest.mark.parametrize(
        "relative",
        [
            pytest.param("dt=2026-01-01/_SUCCESS.tmp", id="hidden-file"),
            pytest.param("_stage/part-0.json.tmp", id="hidden-directory"),
            pytest.param("dt=2026-01-01/.part-0.json.tmp", id="dot-file"),
        ],
    )
    def test_exclusion_is_decided_before_hidden_classification(
        self, relative: str
    ) -> None:
        resolution = REGISTRY.resolve(BUCKET, "lake/customers/" + relative)

        assert resolution == ExcludedObject(contract=CUSTOMERS, relative=relative)

    def test_exclusion_is_decided_before_the_layout_is_checked(self) -> None:
        resolution = REGISTRY.resolve(
            BUCKET, "lake/customers/stray/deep/part-0.json.tmp"
        )

        assert resolution.kind is ResolutionKind.EXCLUDED

    def test_exclusion_is_decided_before_directory_markers(self) -> None:
        contract = customers_contract(exclude=("tmp/**",))
        registry = ContractRegistry([contract])

        resolution = registry.resolve(BUCKET, "lake/customers/tmp/")

        assert resolution == ExcludedObject(contract=contract, relative="tmp/")

    def test_objects_missing_every_exclude_glob_are_not_excluded(self) -> None:
        resolution = REGISTRY.resolve(BUCKET, CUSTOMERS_KEY)

        assert resolution.kind is ResolutionKind.LOCATED

    def test_exclude_globs_apply_only_to_their_own_contract(self) -> None:
        resolution = REGISTRY.resolve(
            BUCKET, "lake/inventory/arrivalYear=2026/arrivalMonth=10/part-0.tmp"
        )

        assert resolution.kind is ResolutionKind.LOCATED


class TestResolveHidden:
    @pytest.mark.parametrize(
        ("relative", "classification"),
        [
            pytest.param(
                INVENTORY_DIRECTORY + "_SUCCESS",
                ObjectClassification.HIDDEN,
                id="underscore-file",
            ),
            pytest.param(
                INVENTORY_DIRECTORY + ".part-0.parquet.crc",
                ObjectClassification.HIDDEN,
                id="dot-file",
            ),
            pytest.param(
                INVENTORY_DIRECTORY + "_temporary/0/part-0.parquet",
                ObjectClassification.HIDDEN,
                id="hidden-directory",
            ),
            pytest.param(
                "arrivalYear=2026_$folder$",
                ObjectClassification.HIDDEN,
                id="folder-marker",
            ),
            pytest.param(
                "_SUCCESS", ObjectClassification.HIDDEN, id="hidden-before-layout"
            ),
            pytest.param(
                INVENTORY_DIRECTORY,
                ObjectClassification.DIRECTORY_MARKER,
                id="partition-directory",
            ),
            pytest.param(
                "arrivalYear=2026/",
                ObjectClassification.DIRECTORY_MARKER,
                id="partial-partition-directory",
            ),
            pytest.param(
                "stray/",
                ObjectClassification.DIRECTORY_MARKER,
                id="directory-marker-before-layout",
            ),
            pytest.param("", ObjectClassification.DIRECTORY_MARKER, id="location-key"),
        ],
    )
    def test_hidden_objects_and_directory_markers_are_not_data(
        self, relative: str, classification: ObjectClassification
    ) -> None:
        resolution = REGISTRY.resolve(BUCKET, INVENTORY_PREFIX + relative)

        assert resolution == HiddenObject(
            contract=INVENTORY, relative=relative, classification=classification
        )

    def test_the_location_key_of_a_table_without_partitions_is_a_directory_marker(
        self,
    ) -> None:
        resolution = REGISTRY.resolve(BUCKET, "lake/rates/")

        assert resolution == HiddenObject(
            contract=RATES,
            relative="",
            classification=ObjectClassification.DIRECTORY_MARKER,
        )

    def test_hidden_files_of_a_table_without_partitions_are_hidden(self) -> None:
        resolution = REGISTRY.resolve(BUCKET, "lake/rates/_SUCCESS")

        assert resolution == HiddenObject(
            contract=RATES,
            relative="_SUCCESS",
            classification=ObjectClassification.HIDDEN,
        )


class TestResolveMisplaced:
    @pytest.mark.parametrize(
        "relative",
        [
            pytest.param("stray.parquet", id="no-partition-directories"),
            pytest.param("arrivalYear=2026/part-0.parquet", id="too-shallow"),
            pytest.param(INVENTORY_DIRECTORY + "extra/part-0.parquet", id="too-deep"),
            pytest.param(
                "arrivalYear=26/arrivalMonth=10/part-0.parquet",
                id="value-breaks-pattern",
            ),
            pytest.param(
                "arrivalYear=2026/arrivalMonth=1x/part-0.parquet",
                id="second-value-breaks-pattern",
            ),
            pytest.param("year=2026/month=10/part-0.parquet", id="wrong-key-names"),
            pytest.param(
                "arrivalMonth=10/arrivalYear=2026/part-0.parquet", id="wrong-order"
            ),
        ],
    )
    def test_data_objects_off_the_layout_are_layout_violations(
        self, relative: str
    ) -> None:
        resolution = REGISTRY.resolve(BUCKET, INVENTORY_PREFIX + relative)

        assert resolution == MisplacedObject(
            contract=INVENTORY,
            relative=relative,
            reason=layout_error(INVENTORY, relative),
        )

    def test_the_reason_is_the_message_of_the_layout_mismatch(self) -> None:
        resolution = REGISTRY.resolve(BUCKET, INVENTORY_PREFIX + "stray.parquet")

        assert isinstance(resolution, MisplacedObject)
        assert resolution.reason
        assert resolution.reason == layout_error(INVENTORY, "stray.parquet")

    def test_a_table_without_partitions_rejects_files_in_subdirectories(self) -> None:
        relative = "2026/rates.csv"

        resolution = REGISTRY.resolve(BUCKET, "lake/rates/" + relative)

        assert resolution == MisplacedObject(
            contract=RATES, relative=relative, reason=layout_error(RATES, relative)
        )

    def test_a_table_rejects_directories_that_miss_the_partition_key_name(
        self,
    ) -> None:
        relative = "2026-01-01/part-0.json"

        resolution = REGISTRY.resolve(BUCKET, "lake/customers/" + relative)

        assert resolution == MisplacedObject(
            contract=CUSTOMERS,
            relative=relative,
            reason=layout_error(CUSTOMERS, relative),
        )


class TestResolveLocated:
    def test_data_objects_on_the_layout_carry_their_partition(self) -> None:
        resolution = REGISTRY.resolve(BUCKET, INVENTORY_KEY)

        assert resolution == LOCATED_INVENTORY

    def test_the_partition_values_follow_the_layout_key_names(self) -> None:
        resolution = REGISTRY.resolve(BUCKET, INVENTORY_KEY)

        assert isinstance(resolution, LocatedObject)
        assert resolution.partition.as_dict(INVENTORY.layout) == {
            "arrivalyear": "2026",
            "arrivalmonth": "10",
        }

    def test_a_table_without_partitions_locates_files_at_its_root(self) -> None:
        resolution = REGISTRY.resolve(BUCKET, "lake/rates/rates.csv")

        assert resolution == LocatedObject(
            contract=RATES,
            relative="rates.csv",
            partition=PartitionPath((), "", "rates.csv"),
        )

    def test_values_keep_the_text_of_their_directory(self) -> None:
        resolution = REGISTRY.resolve(BUCKET, CUSTOMERS_KEY)

        assert resolution == LocatedObject(
            contract=CUSTOMERS,
            relative=CUSTOMERS_RELATIVE,
            partition=PartitionPath(("2026-01-01",), "dt=2026-01-01/", "part-0.json"),
        )

    @pytest.mark.parametrize(
        "file_name", ["part-0.snappy.parquet", "part_0.parquet", "data.json.gz"]
    )
    def test_any_visible_file_name_is_located(self, file_name: str) -> None:
        resolution = REGISTRY.resolve(
            BUCKET, "lake/customers/dt=2026-01-01/" + file_name
        )

        assert isinstance(resolution, LocatedObject)
        assert resolution.partition.file_name == file_name

    def test_a_default_partition_directory_is_located_like_any_other_value(
        self,
    ) -> None:
        resolution = REGISTRY.resolve(
            BUCKET, "lake/customers/dt=__HIVE_DEFAULT_PARTITION__/part-0.json"
        )

        assert isinstance(resolution, LocatedObject)
        assert resolution.partition.values == ("__HIVE_DEFAULT_PARTITION__",)


class TestResolveContractSelection:
    @pytest.mark.parametrize(
        ("key", "expected"),
        [
            (INVENTORY_KEY, INVENTORY),
            ("lake/rates/rates.csv", RATES),
            (CUSTOMERS_KEY, CUSTOMERS),
        ],
    )
    def test_routes_a_key_to_the_contract_owning_its_prefix(
        self, key: str, expected: TableContract
    ) -> None:
        resolution = REGISTRY.resolve(BUCKET, key)

        assert isinstance(resolution, LocatedObject)
        assert resolution.contract == expected

    def test_a_prefix_only_owns_whole_directories(self) -> None:
        short = rates_contract(name="short", location=S3Location(BUCKET, "lake/inv/"))
        registry = ContractRegistry([short, INVENTORY])

        inventory_resolution = registry.resolve(BUCKET, INVENTORY_KEY)
        short_resolution = registry.resolve(BUCKET, "lake/inv/rates.csv")

        assert inventory_resolution == LOCATED_INVENTORY
        assert isinstance(short_resolution, LocatedObject)
        assert short_resolution.contract == short

    def test_the_order_of_the_contracts_does_not_change_the_routing(self) -> None:
        registry = ContractRegistry([CUSTOMERS, RATES, INVENTORY])

        assert registry.resolve(BUCKET, INVENTORY_KEY) == LOCATED_INVENTORY

    def test_the_same_prefix_in_two_buckets_belongs_to_two_contracts(self) -> None:
        mirror = inventory_contract(
            name="inventory_mirror",
            location=S3Location("example-mirror", INVENTORY_PREFIX),
        )
        registry = ContractRegistry([INVENTORY, mirror])

        resolution = registry.resolve("example-mirror", INVENTORY_KEY)

        assert resolution == replace(LOCATED_INVENTORY, contract=mirror)
        assert registry.resolve(BUCKET, INVENTORY_KEY) == LOCATED_INVENTORY

    def test_a_contract_without_a_prefix_owns_its_whole_bucket(self) -> None:
        root = rates_contract(location=S3Location("example-root", ""))
        registry = ContractRegistry([INVENTORY, root])

        located = registry.resolve("example-root", "rates.csv")
        hidden = registry.resolve("example-root", "_SUCCESS")

        assert located == LocatedObject(
            contract=root,
            relative="rates.csv",
            partition=PartitionPath((), "", "rates.csv"),
        )
        assert hidden == HiddenObject(
            contract=root,
            relative="_SUCCESS",
            classification=ObjectClassification.HIDDEN,
        )


class TestResolutionTagging:
    @pytest.mark.parametrize(
        ("key", "expected_kind"),
        [
            pytest.param(
                "other/part-0.parquet", ResolutionKind.UNTRACKED, id="untracked"
            ),
            pytest.param(
                "lake/customers/dt=2026-01-01/part-0.json.tmp",
                ResolutionKind.EXCLUDED,
                id="excluded",
            ),
            pytest.param(
                INVENTORY_PREFIX + INVENTORY_DIRECTORY + "_SUCCESS",
                ResolutionKind.HIDDEN,
                id="hidden",
            ),
            pytest.param(
                INVENTORY_PREFIX, ResolutionKind.HIDDEN, id="directory-marker"
            ),
            pytest.param(
                INVENTORY_PREFIX + "stray.parquet",
                ResolutionKind.LAYOUT_VIOLATION,
                id="layout-violation",
            ),
            pytest.param(INVENTORY_KEY, ResolutionKind.LOCATED, id="located"),
        ],
    )
    def test_each_resolution_is_tagged_with_the_kind_of_its_variant(
        self, key: str, expected_kind: ResolutionKind
    ) -> None:
        resolution = REGISTRY.resolve(BUCKET, key)

        assert resolution.kind is expected_kind
        assert kind_of(resolution) is expected_kind


two_digit_numbers = st.integers(min_value=0, max_value=99).map(
    lambda number: f"{number:02d}"
)
four_digit_numbers = st.integers(min_value=0, max_value=9999).map(
    lambda number: f"{number:04d}"
)
file_names = st.from_regex(r"[a-z0-9]{1,12}\.(parquet|gz)", fullmatch=True)
directory_names = st.from_regex(r"[a-z0-9=_-]{1,8}", fullmatch=True)
customer_dates = st.text(alphabet=st.characters(exclude_characters="/"), min_size=1)


class TestResolveProperties:
    @given(year=four_digit_numbers, month=two_digit_numbers, file_name=file_names)
    def test_rendered_partition_values_resolve_to_a_located_object(
        self, year: str, month: str, file_name: str
    ) -> None:
        values = (year, month)
        directory = INVENTORY.layout.render(values)
        key = INVENTORY.location.key_for(directory + file_name)

        resolution = REGISTRY.resolve(BUCKET, key)

        assert isinstance(resolution, LocatedObject)
        assert resolution.contract == INVENTORY
        assert resolution.partition.values == values
        assert resolution.partition.file_name == file_name
        assert resolution.relative == directory + file_name

    @given(date=customer_dates, file_name=file_names)
    def test_any_rendered_text_value_resolves_to_a_located_object(
        self, date: str, file_name: str
    ) -> None:
        directory = CUSTOMERS.layout.render((date,))
        key = CUSTOMERS.location.key_for(directory + file_name)

        resolution = REGISTRY.resolve(BUCKET, key)

        assert isinstance(resolution, LocatedObject)
        assert resolution.contract == CUSTOMERS
        assert resolution.partition.values == (date,)
        assert resolution.partition.directory == directory
        assert resolution.partition.file_name == file_name

    @given(
        prefix=st.sampled_from([INVENTORY_PREFIX, "lake/rates/", "lake/customers/"]),
        suffix=st.text(),
    )
    def test_every_key_below_a_location_is_tracked_by_its_relative_path(
        self, prefix: str, suffix: str
    ) -> None:
        resolution = REGISTRY.resolve(BUCKET, prefix + suffix)

        assert not isinstance(resolution, UntrackedObject)
        assert resolution.relative == suffix
        assert resolution.kind is kind_of(resolution)

    @given(
        bucket=st.text(min_size=1).filter(lambda name: name != BUCKET), key=st.text()
    )
    def test_every_key_of_an_unknown_bucket_is_untracked(
        self, bucket: str, key: str
    ) -> None:
        assert REGISTRY.resolve(bucket, key) == UntrackedObject()

    @given(key=st.text().filter(lambda text: not text.startswith("lake/")))
    def test_every_key_outside_the_locations_is_untracked(self, key: str) -> None:
        assert REGISTRY.resolve(BUCKET, key) == UntrackedObject()

    @given(
        prefix=st.sampled_from([INVENTORY_PREFIX, "lake/rates/"]),
        directory=st.text(),
    )
    def test_every_key_ending_in_a_slash_is_a_directory_marker(
        self, prefix: str, directory: str
    ) -> None:
        resolution = REGISTRY.resolve(BUCKET, prefix + directory + "/")

        assert isinstance(resolution, HiddenObject)
        assert resolution.classification is ObjectClassification.DIRECTORY_MARKER
        assert resolution.relative == directory + "/"

    @given(
        directories=st.lists(directory_names, max_size=3),
        hidden_name=st.sampled_from(
            ["_SUCCESS", ".part-0.crc", "_temporary", ".stage"]
        ),
    )
    def test_hidden_names_win_over_the_layout_at_any_depth(
        self, directories: list[str], hidden_name: str
    ) -> None:
        relative = "/".join([*directories, hidden_name])

        resolution = REGISTRY.resolve(BUCKET, INVENTORY_PREFIX + relative)

        assert resolution == HiddenObject(
            contract=INVENTORY,
            relative=relative,
            classification=ObjectClassification.HIDDEN,
        )


class TestContractRegistryInput:
    def test_a_generator_is_fully_consumed_into_the_registry(self) -> None:
        registry = ContractRegistry(
            contract for contract in (INVENTORY, RATES, CUSTOMERS)
        )

        assert registry.contracts == (INVENTORY, RATES, CUSTOMERS)
        assert registry.contract(DATABASE, "rates") == RATES
        assert registry.resolve(BUCKET, INVENTORY_KEY) == LOCATED_INVENTORY

    def test_overlaps_are_rejected_in_a_generator(self) -> None:
        nested = rates_contract(location=S3Location(BUCKET, "lake/inventory/archive/"))

        with pytest.raises(RegistryError, match="overlap"):
            ContractRegistry(contract for contract in (INVENTORY, nested))

    def test_duplicates_are_rejected_in_a_generator(self) -> None:
        copy = inventory_contract(location=S3Location(BUCKET, "lake/inventory_copy/"))

        with pytest.raises(RegistryError, match=r"example_lake\.inventory"):
            ContractRegistry(contract for contract in (INVENTORY, copy))

    def test_later_changes_to_the_source_list_do_not_reach_the_registry(self) -> None:
        source = [INVENTORY]
        registry = ContractRegistry(source)

        source.append(RATES)

        assert registry.contracts == (INVENTORY,)
        assert registry.contract(DATABASE, "rates") is None
        assert registry.resolve(BUCKET, "lake/rates/rates.csv") == UntrackedObject()


class TestContractRegistryRejections:
    def test_rejects_the_same_contract_listed_twice(self) -> None:
        with pytest.raises(RegistryError):
            ContractRegistry([INVENTORY, INVENTORY])

    def test_rejects_the_same_qualified_name_in_another_bucket(self) -> None:
        elsewhere = inventory_contract(
            location=S3Location("example-mirror", INVENTORY_PREFIX)
        )

        with pytest.raises(RegistryError, match=r"example_lake\.inventory"):
            ContractRegistry([INVENTORY, elsewhere])

    def test_rejects_overlaps_between_contracts_that_are_not_neighbours(self) -> None:
        nested = customers_contract(location=S3Location(BUCKET, "lake/rates/archive/"))

        with pytest.raises(RegistryError, match="overlap"):
            ContractRegistry([RATES, INVENTORY, nested])

    def test_the_overlap_error_names_both_tables(self) -> None:
        nested = customers_contract(
            location=S3Location(BUCKET, "lake/inventory/archive/")
        )

        with pytest.raises(RegistryError) as raised:
            ContractRegistry([INVENTORY, nested])

        assert "example_lake.inventory" in str(raised.value)
        assert "example_lake.customers" in str(raised.value)

    def test_a_prefix_without_a_trailing_slash_is_a_whole_directory(self) -> None:
        same_directory = rates_contract(location=S3Location(BUCKET, "lake/inventory"))
        sibling_directory = rates_contract(location=S3Location(BUCKET, "lake/inv"))

        with pytest.raises(RegistryError, match="overlap"):
            ContractRegistry([INVENTORY, same_directory])
        registry = ContractRegistry([INVENTORY, sibling_directory])

        assert registry.contracts == (INVENTORY, sibling_directory)

    def test_accepts_a_nested_prefix_when_the_buckets_differ(self) -> None:
        parent_in_mirror = rates_contract(
            location=S3Location("example-mirror", "lake/")
        )

        registry = ContractRegistry([INVENTORY, parent_in_mirror])

        assert registry.contracts == (INVENTORY, parent_in_mirror)


class TestResolveSpelling:
    @pytest.mark.parametrize(
        ("bucket", "key"),
        [
            pytest.param("Example-Lake", INVENTORY_KEY, id="bucket-capitalised"),
            pytest.param("EXAMPLE-LAKE", INVENTORY_KEY, id="bucket-upper-case"),
            pytest.param("example-lake ", INVENTORY_KEY, id="bucket-with-a-space"),
            pytest.param("", INVENTORY_KEY, id="empty-bucket"),
            pytest.param(BUCKET, "Lake/inventory/" + INVENTORY_RELATIVE, id="parent"),
            pytest.param(BUCKET, "lake/Inventory/" + INVENTORY_RELATIVE, id="table"),
            pytest.param(BUCKET, "LAKE/INVENTORY/" + INVENTORY_RELATIVE, id="upper"),
            pytest.param(BUCKET, "/" + INVENTORY_KEY, id="leading-slash"),
            pytest.param(BUCKET, " " + INVENTORY_KEY, id="leading-space"),
            pytest.param(
                BUCKET, "lake//inventory/" + INVENTORY_RELATIVE, id="empty-segment"
            ),
            pytest.param(BUCKET, "", id="empty-key"),
        ],
    )
    def test_only_the_exact_spelling_of_bucket_and_prefix_is_tracked(
        self, bucket: str, key: str
    ) -> None:
        assert REGISTRY.resolve(bucket, key) == UntrackedObject()

    @pytest.mark.parametrize(
        "key", ["lake/rates", "lake/customers", "lake/customers_$folder$"]
    )
    def test_a_location_without_its_trailing_slash_is_untracked(self, key: str) -> None:
        assert REGISTRY.resolve(BUCKET, key) == UntrackedObject()


class TestResolveUnusualKeys:
    @pytest.mark.parametrize(
        "file_name",
        [
            "pärt 0.parquet",
            "データ.parquet",
            "part 0 (copy).parquet",
            "part[0]*?.parquet",
            "100%.parquet",
            "a+b=c.parquet",
            "part-0.parquet ",
            "part\n0.parquet",
        ],
    )
    def test_file_names_are_located_verbatim(self, file_name: str) -> None:
        resolution = REGISTRY.resolve(
            BUCKET, INVENTORY_PREFIX + INVENTORY_DIRECTORY + file_name
        )

        assert resolution == LocatedObject(
            contract=INVENTORY,
            relative=INVENTORY_DIRECTORY + file_name,
            partition=PartitionPath(("2026", "10"), INVENTORY_DIRECTORY, file_name),
        )

    @pytest.mark.parametrize(
        "value", ["2026 01 01", "日本語", "a%20b", "a+b", " padded ", "ü"]
    )
    def test_partition_values_are_located_verbatim(self, value: str) -> None:
        directory = f"dt={value}/"

        resolution = REGISTRY.resolve(
            BUCKET, "lake/customers/" + directory + "part-0.json"
        )

        assert resolution == LocatedObject(
            contract=CUSTOMERS,
            relative=directory + "part-0.json",
            partition=PartitionPath((value,), directory, "part-0.json"),
        )

    @pytest.mark.parametrize(
        "relative",
        [
            pytest.param(
                "arrivalYear=2026//arrivalMonth=10/part-0.parquet", id="between"
            ),
            pytest.param(
                "arrivalYear=2026/arrivalMonth=10//part-0.parquet", id="before-file"
            ),
            pytest.param(
                "/arrivalYear=2026/arrivalMonth=10/part-0.parquet", id="leading"
            ),
        ],
    )
    def test_empty_path_segments_are_layout_violations(self, relative: str) -> None:
        resolution = REGISTRY.resolve(BUCKET, INVENTORY_PREFIX + relative)

        assert resolution == MisplacedObject(
            contract=INVENTORY,
            relative=relative,
            reason=layout_error(INVENTORY, relative),
        )

    def test_a_key_ending_in_an_empty_segment_is_a_directory_marker(self) -> None:
        relative = "arrivalYear=2026//"

        resolution = REGISTRY.resolve(BUCKET, INVENTORY_PREFIX + relative)

        assert resolution == HiddenObject(
            contract=INVENTORY,
            relative=relative,
            classification=ObjectClassification.DIRECTORY_MARKER,
        )

    def test_a_partition_directory_without_a_value_is_a_layout_violation(self) -> None:
        relative = "dt=/part-0.json"

        resolution = REGISTRY.resolve(BUCKET, "lake/customers/" + relative)

        assert resolution == MisplacedObject(
            contract=CUSTOMERS,
            relative=relative,
            reason=layout_error(CUSTOMERS, relative),
        )


class TestResolveMisplacedReasons:
    @pytest.mark.parametrize(
        ("relative", "key_name", "segment"),
        [
            pytest.param(
                "arrivalYear=26/arrivalMonth=10/part-0.parquet",
                "arrivalyear",
                "arrivalYear=26",
                id="short-year",
            ),
            pytest.param(
                "arrivalYear=2026/arrivalMonth=1x/part-0.parquet",
                "arrivalmonth",
                "arrivalMonth=1x",
                id="malformed-month",
            ),
            pytest.param(
                "arrivalYear=/arrivalMonth=10/part-0.parquet",
                "arrivalyear",
                "arrivalYear=",
                id="empty-year",
            ),
            pytest.param(
                "year=2026/arrivalMonth=10/part-0.parquet",
                "arrivalyear",
                "year=2026",
                id="misspelt-key",
            ),
        ],
    )
    def test_the_reason_names_the_key_and_the_segment_that_do_not_fit(
        self, relative: str, key_name: str, segment: str
    ) -> None:
        resolution = REGISTRY.resolve(BUCKET, INVENTORY_PREFIX + relative)

        assert isinstance(resolution, MisplacedObject)
        assert key_name in resolution.reason
        assert segment in resolution.reason

    @pytest.mark.parametrize(
        "relative",
        [
            "stray.parquet",
            "arrivalYear=2026/part-0.parquet",
            INVENTORY_DIRECTORY + "extra/part-0.parquet",
        ],
    )
    def test_the_reason_for_a_wrong_depth_names_the_object(self, relative: str) -> None:
        resolution = REGISTRY.resolve(BUCKET, INVENTORY_PREFIX + relative)

        assert isinstance(resolution, MisplacedObject)
        assert relative in resolution.reason

    def test_files_directly_under_the_root_of_a_partitioned_table_are_misplaced(
        self,
    ) -> None:
        resolution = REGISTRY.resolve(BUCKET, "lake/customers/part-0.json")

        assert resolution == MisplacedObject(
            contract=CUSTOMERS,
            relative="part-0.json",
            reason=layout_error(CUSTOMERS, "part-0.json"),
        )


class TestResolveExcludedEdgeCases:
    @pytest.mark.parametrize(
        "relative",
        [
            pytest.param("", id="location-itself"),
            pytest.param("_SUCCESS", id="hidden-file"),
            pytest.param("dt=2026-01-01/", id="directory-marker"),
            pytest.param("dt=2026-01-01/part-0.json", id="data-file"),
            pytest.param("stray/deep/part-0.json", id="off-layout"),
        ],
    )
    def test_a_catch_all_glob_excludes_everything_below_the_location(
        self, relative: str
    ) -> None:
        contract = customers_contract(exclude=("**",))
        registry = ContractRegistry([contract])

        resolution = registry.resolve(BUCKET, contract.location.key_for(relative))

        assert resolution == ExcludedObject(contract=contract, relative=relative)

    def test_exclude_globs_match_the_path_relative_to_the_location(self) -> None:
        by_absolute_path = ContractRegistry(
            [customers_contract(exclude=("lake/customers/**", "customers/**"))]
        )
        by_relative_path = ContractRegistry(
            [customers_contract(exclude=("dt=*/*.json",))]
        )

        assert (
            by_absolute_path.resolve(BUCKET, CUSTOMERS_KEY).kind
            is ResolutionKind.LOCATED
        )
        assert (
            by_relative_path.resolve(BUCKET, CUSTOMERS_KEY).kind
            is ResolutionKind.EXCLUDED
        )

    def test_each_exclude_glob_of_a_contract_applies(self) -> None:
        contract = customers_contract(exclude=("*.tmp", "dt=*/*.crc", "_stage/**"))
        registry = ContractRegistry([contract])

        resolutions = [
            registry.resolve(BUCKET, "lake/customers/" + relative)
            for relative in ("a.tmp", "dt=1/a.crc", "_stage/a/b")
        ]

        assert [resolution.kind for resolution in resolutions] == [
            ResolutionKind.EXCLUDED
        ] * 3


ROOT_BUCKET = "example-root"
ROOT_CUSTOMERS = customers_contract(
    name="root_customers", location=S3Location(ROOT_BUCKET, "")
)
ROOT_REGISTRY = ContractRegistry([INVENTORY, ROOT_CUSTOMERS])


class TestResolveBucketRootLocation:
    @pytest.mark.parametrize(
        ("key", "expected_kind"),
        [
            pytest.param(CUSTOMERS_RELATIVE, ResolutionKind.LOCATED, id="located"),
            pytest.param("part-0.json", ResolutionKind.LAYOUT_VIOLATION, id="at-root"),
            pytest.param(INVENTORY_KEY, ResolutionKind.LAYOUT_VIOLATION, id="deep"),
            pytest.param("_SUCCESS", ResolutionKind.HIDDEN, id="hidden"),
            pytest.param("dt=2026-01-01/", ResolutionKind.HIDDEN, id="directory"),
            pytest.param(
                "dt=1/part-0.json.tmp", ResolutionKind.EXCLUDED, id="excluded"
            ),
        ],
    )
    def test_every_key_of_the_bucket_resolves_against_that_contract(
        self, key: str, expected_kind: ResolutionKind
    ) -> None:
        resolution = ROOT_REGISTRY.resolve(ROOT_BUCKET, key)

        assert not isinstance(resolution, UntrackedObject)
        assert resolution.kind is expected_kind
        assert resolution.contract == ROOT_CUSTOMERS
        assert resolution.relative == key

    def test_does_not_claim_the_keys_of_other_buckets(self) -> None:
        assert ROOT_REGISTRY.resolve(BUCKET, INVENTORY_KEY) == LOCATED_INVENTORY
        assert ROOT_REGISTRY.resolve("example-other", CUSTOMERS_RELATIVE) == (
            UntrackedObject()
        )
        assert ROOT_REGISTRY.resolve("example-roots", CUSTOMERS_RELATIVE) == (
            UntrackedObject()
        )

    @given(key=st.text())
    def test_every_possible_key_of_the_bucket_is_tracked_by_its_whole_path(
        self, key: str
    ) -> None:
        resolution = ROOT_REGISTRY.resolve(ROOT_BUCKET, key)

        assert not isinstance(resolution, UntrackedObject)
        assert resolution.contract == ROOT_CUSTOMERS
        assert resolution.relative == key


RESOLUTION_VARIANTS: list[ObjectResolution] = [
    UntrackedObject(),
    ExcludedObject(contract=CUSTOMERS, relative="stray"),
    HiddenObject(
        contract=CUSTOMERS, relative="stray", classification=ObjectClassification.HIDDEN
    ),
    MisplacedObject(contract=CUSTOMERS, relative="stray", reason="stray"),
    LocatedObject(
        contract=CUSTOMERS, relative="stray", partition=PartitionPath((), "", "stray")
    ),
]


class TestResolutionValueSemantics:
    @pytest.mark.parametrize(
        ("first", "second"), list(combinations(RESOLUTION_VARIANTS, 2))
    )
    def test_different_variants_are_never_equal(
        self, first: ObjectResolution, second: ObjectResolution
    ) -> None:
        assert first != second

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            pytest.param(
                ExcludedObject(contract=CUSTOMERS, relative="a.tmp"),
                ExcludedObject(
                    contract=customers_contract(name="other"), relative="a.tmp"
                ),
                id="excluded-contract",
            ),
            pytest.param(
                HiddenObject(
                    contract=CUSTOMERS,
                    relative="dir/",
                    classification=ObjectClassification.HIDDEN,
                ),
                HiddenObject(
                    contract=CUSTOMERS,
                    relative="dir/",
                    classification=ObjectClassification.DIRECTORY_MARKER,
                ),
                id="hidden-classification",
            ),
            pytest.param(
                MisplacedObject(contract=CUSTOMERS, relative="a", reason="first"),
                MisplacedObject(contract=CUSTOMERS, relative="a", reason="second"),
                id="misplaced-reason",
            ),
            pytest.param(
                LocatedObject(
                    contract=CUSTOMERS,
                    relative="dt=1/a.json",
                    partition=PartitionPath(("1",), "dt=1/", "a.json"),
                ),
                LocatedObject(
                    contract=CUSTOMERS,
                    relative="dt=2/a.json",
                    partition=PartitionPath(("2",), "dt=2/", "a.json"),
                ),
                id="located-partition",
            ),
        ],
    )
    def test_variants_differing_in_one_field_are_not_equal(
        self, first: ObjectResolution, second: ObjectResolution
    ) -> None:
        assert first != second

    @pytest.mark.parametrize(
        "key",
        [
            pytest.param("other/part-0.parquet", id="untracked"),
            pytest.param(CUSTOMERS_KEY + ".tmp", id="excluded"),
            pytest.param(INVENTORY_PREFIX + "_SUCCESS", id="hidden"),
            pytest.param(INVENTORY_PREFIX + "stray.parquet", id="misplaced"),
            pytest.param(INVENTORY_KEY, id="located"),
        ],
    )
    def test_resolving_the_same_object_twice_gives_equal_hashable_results(
        self, key: str
    ) -> None:
        first = REGISTRY.resolve(BUCKET, key)
        second = REGISTRY.resolve(BUCKET, key)

        assert first == second
        assert hash(first) == hash(second)
        assert len({first, second}) == 1

    def test_results_for_different_untracked_keys_are_interchangeable(self) -> None:
        resolutions = {
            REGISTRY.resolve(BUCKET, key)
            for key in (INVENTORY_KEY, INVENTORY_KEY, "other/a", "other/b")
        }

        assert resolutions == {LOCATED_INVENTORY, UntrackedObject()}


ACTIVE_TABLE_LOCATIONS = [
    "s3://example-lake/",
    "s3://example-lake/lake/",
    "s3://example-lake/lake/a/",
    "s3://example-lake/lake/a/b/",
    "s3://example-lake/lake/ab/",
    "s3://example-lake/lake/b/",
    "s3://example-mirror/",
    "s3://example-mirror/lake/a/",
]
ACTIVE_TABLES = st.fixed_dictionaries(
    {
        "name": st.sampled_from(["a", "b"]),
        "location": st.sampled_from(ACTIVE_TABLE_LOCATIONS),
        "format": st.just({"type": "parquet"}),
    },
    optional={"database": st.just("other_lake")},
)


def document_of(tables: list[dict[str, object]]) -> dict[str, object]:
    return {
        "version": 1,
        "deployment": DEPLOYMENT,
        "defaults": {"database": DATABASE},
        "tables": tables,
    }


def loader_accepts(content: dict[str, object]) -> bool:
    try:
        ConfigLoader().parse(json.dumps(content))
    except ConfigError:
        return False

    return True


def registry_accepts(content: dict[str, object]) -> bool:
    contracts = ContractBuilder().build(CrawlioConfig.model_validate(content))
    try:
        ContractRegistry(contracts)
    except RegistryError:
        return False

    return True


class TestRegistryAgreesWithTheLoader:
    @given(tables=st.lists(ACTIVE_TABLES, min_size=1, max_size=4))
    def test_accepts_exactly_the_table_sets_the_loader_accepts(
        self, tables: list[dict[str, object]]
    ) -> None:
        content = document_of(tables)

        assert registry_accepts(content) == loader_accepts(content)
