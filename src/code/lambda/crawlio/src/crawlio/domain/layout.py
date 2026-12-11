from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from crawlio.domain.portable_pattern import PortablePatternGrammar

VALUE_PLACEHOLDER = "{value}"
PATTERN_COMPILATION_ERRORS = (re.error, OverflowError, RecursionError, ValueError)
S3_SCHEME = "s3://"
HIDDEN_PREFIXES = ("_", ".")
FOLDER_MARKER_SUFFIX = "_$folder$"
MIN_BUCKET_NAME_LENGTH = 3
MAX_BUCKET_NAME_LENGTH = 63
BUCKET_NAME_CHARACTERS = re.compile(r"[a-z0-9][a-z0-9.-]*[a-z0-9]")
IPV4_SHAPED_BUCKET_NAME = re.compile(r"[0-9]{1,3}(\.[0-9]{1,3}){3}")
ADJACENT_DOTS = ".."
DOT_NEXT_TO_HYPHEN_PAIRS = (".-", "-.")
RESERVED_BUCKET_PREFIXES = ("xn--", "sthree-", "amzn-s3-demo-")
RESERVED_BUCKET_SUFFIXES = ("-s3alias", "--ol-s3", ".mrap", "--x-s3", "--table-s3")


class LayoutMismatch(ValueError):
    pass


class PartitionKeyError(ValueError):
    pass


class S3LocationError(ValueError):
    pass


class BucketNameError(S3LocationError):
    pass


def is_valid_bucket_name(bucket: str) -> bool:
    return (
        MIN_BUCKET_NAME_LENGTH <= len(bucket) <= MAX_BUCKET_NAME_LENGTH
        and BUCKET_NAME_CHARACTERS.fullmatch(bucket) is not None
        and ADJACENT_DOTS not in bucket
        and not any(pair in bucket for pair in DOT_NEXT_TO_HYPHEN_PAIRS)
        and IPV4_SHAPED_BUCKET_NAME.fullmatch(bucket) is None
        and not bucket.startswith(RESERVED_BUCKET_PREFIXES)
        and not bucket.endswith(RESERVED_BUCKET_SUFFIXES)
    )


@dataclass(frozen=True, slots=True)
class S3Location:
    bucket: str
    prefix: str

    def __post_init__(self) -> None:
        if not self.bucket:
            raise S3LocationError("bucket must not be empty")
        if not is_valid_bucket_name(self.bucket):
            raise BucketNameError(f"invalid S3 bucket name: {self.bucket!r}")
        if self.prefix and not self.prefix.endswith("/"):
            object.__setattr__(self, "prefix", self.prefix + "/")

    @classmethod
    def parse(cls, uri: str) -> S3Location:
        bucket, _, prefix = uri.removeprefix(S3_SCHEME).partition("/")
        if not uri.startswith(S3_SCHEME) or not bucket:
            raise S3LocationError(f"not an s3 uri: {uri!r}")

        return cls(bucket, prefix)

    @property
    def uri(self) -> str:
        return f"s3://{self.bucket}/{self.prefix}"

    def contains(self, bucket: str, key: str) -> bool:
        return bucket == self.bucket and key.startswith(self.prefix)

    def relative(self, key: str) -> str:
        return key[len(self.prefix) :]

    def key_for(self, relative: str) -> str:
        return self.prefix + relative


class ObjectClassification(StrEnum):
    DATA = "data"
    HIDDEN = "hidden"
    DIRECTORY_MARKER = "directory_marker"

    @classmethod
    def of(cls, relative: str) -> ObjectClassification:
        if not relative or relative.endswith("/"):
            return cls.DIRECTORY_MARKER
        if relative.endswith(FOLDER_MARKER_SUFFIX):
            return cls.HIDDEN
        if any(segment.startswith(HIDDEN_PREFIXES) for segment in relative.split("/")):
            return cls.HIDDEN

        return cls.DATA


@dataclass(frozen=True, slots=True)
class PartitionKey:
    name: str
    segment: str
    pattern: str | None = None
    segment_matcher: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.segment.count(VALUE_PLACEHOLDER) != 1:
            raise PartitionKeyError(
                f"segment template for {self.name!r} must contain {VALUE_PLACEHOLDER} exactly once"
            )
        if "/" in self.segment:
            raise PartitionKeyError(
                f"segment template for {self.name!r} must not span several path segments"
            )
        object.__setattr__(self, "segment_matcher", self.compile_segment_matcher())

    @classmethod
    def hive(
        cls, name: str, path_name: str | None = None, pattern: str | None = None
    ) -> PartitionKey:
        return cls(name.lower(), f"{path_name or name}={VALUE_PLACEHOLDER}", pattern)

    def compile_segment_matcher(self) -> re.Pattern[str]:
        before, after = self.segment.split(VALUE_PLACEHOLDER)
        value = self.pattern or r"[^/]+"
        try:
            if self.pattern is not None:
                PortablePatternGrammar().check(self.pattern)
            re.compile(value, re.ASCII)
            return re.compile(
                f"{re.escape(before)}(?P<value>{value}){re.escape(after)}",
                re.ASCII,
            )
        except PATTERN_COMPILATION_ERRORS as error:
            raise PartitionKeyError(
                f"pattern {self.pattern!r} for {self.name!r} is invalid: {error}"
            ) from error

    def value_in(self, segment: str) -> str | None:
        match = self.segment_matcher.fullmatch(segment)
        if match is None or not match.group("value"):
            return None

        return match.group("value")

    def render(self, value: str) -> str:
        return self.segment.replace(VALUE_PLACEHOLDER, value)


@dataclass(frozen=True, slots=True)
class PartitionPath:
    values: tuple[str, ...]
    directory: str
    file_name: str

    def as_dict(self, layout: PartitionLayout) -> dict[str, str]:
        return dict(zip(layout.names, self.values, strict=True))


@dataclass(frozen=True, slots=True)
class PartitionLayout:
    keys: tuple[PartitionKey, ...]

    def __post_init__(self) -> None:
        lowered_names = [key.name.lower() for key in self.keys]
        duplicates = sorted(
            {name for name in lowered_names if lowered_names.count(name) > 1}
        )
        if duplicates:
            raise PartitionKeyError(
                f"duplicate partition keys ignoring case: {duplicates}"
            )

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(key.name for key in self.keys)

    def parse(self, relative: str) -> PartitionPath:
        *directory_segments, file_name = relative.split("/")
        if len(directory_segments) != len(self.keys):
            raise LayoutMismatch(
                f"expected {len(self.keys)} partition segments in {relative!r}"
            )
        if not file_name:
            raise LayoutMismatch(f"no file name in {relative!r}")
        values = tuple(
            self.parse_segment(key, segment)
            for key, segment in zip(self.keys, directory_segments, strict=True)
        )
        directory = "".join(segment + "/" for segment in directory_segments)

        return PartitionPath(values, directory, file_name)

    @staticmethod
    def parse_segment(key: PartitionKey, segment: str) -> str:
        value = key.value_in(segment)
        if value is None:
            raise LayoutMismatch(
                f"segment {segment!r} does not match {key.segment!r} for {key.name!r}"
            )

        return value

    def render(self, values: tuple[str, ...]) -> str:
        if len(values) != len(self.keys):
            raise LayoutMismatch(
                f"expected {len(self.keys)} partition values but got {len(values)}"
            )

        return "".join(
            self.render_segment(key, value) + "/"
            for key, value in zip(self.keys, values, strict=True)
        )

    @staticmethod
    def render_segment(key: PartitionKey, value: str) -> str:
        segment = key.render(value)
        if "/" in value or key.value_in(segment) != value:
            raise LayoutMismatch(
                f"value {value!r} does not fit {key.segment!r} for {key.name!r}"
            )

        return segment
