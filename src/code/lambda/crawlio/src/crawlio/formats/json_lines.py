import json
from collections.abc import Iterable, Iterator

from crawlio.domain.file_format import InspectionLimits, JsonFormat
from crawlio.domain.schema import Schema
from crawlio.formats.inspection import InspectionError, InspectionResult
from crawlio.formats.json_inference import JsonObject, JsonSchemaInferrer
from crawlio.formats.text_sample import (
    RegionScan,
    TextRegion,
    TextSample,
    TextSampler,
)
from crawlio.ports.byte_source import ByteSource

LINE_FEED = b"\n"
MAX_NESTING_DEPTH = 100


def parse_integer(literal: str) -> int | float:
    try:
        return int(literal)
    except ValueError:
        return float(literal)


type Container = JsonObject | list[object]


def child_containers(node: Container) -> list[Container]:
    children: Iterable[object] = node.values() if isinstance(node, JsonObject) else node

    return [child for child in children if isinstance(child, JsonObject | list)]


def is_nested_too_deeply(document: JsonObject) -> bool:
    level: list[Container] = [document]
    for _ in range(MAX_NESTING_DEPTH):
        level = [child for node in level for child in child_containers(node)]
        if not level:
            return False

    return True


def nesting_error(location: str) -> InspectionError:
    return InspectionError(
        f"{location} is nested deeper than {MAX_NESTING_DEPTH} levels"
    )


class JsonLineReader:
    def documents(self, region: TextRegion) -> Iterator[JsonObject]:
        for line_number, line in enumerate(region.decode().split("\n"), start=1):
            if line.strip():
                yield self._parse(f"{region.key} line {line_number}", line)

    @classmethod
    def _parse(cls, location: str, line: str) -> JsonObject:
        document = cls._decode(location, line)
        if not isinstance(document, JsonObject):
            raise InspectionError(f"{location} is not a JSON object")
        if is_nested_too_deeply(document):
            raise nesting_error(location)

        return document

    @staticmethod
    def _decode(location: str, line: str) -> object:
        try:
            return json.loads(
                line, parse_int=parse_integer, object_pairs_hook=JsonObject
            )
        except ValueError as error:
            raise InspectionError(f"{location} is not valid JSON: {error}") from error
        except RecursionError as error:
            raise nesting_error(location) from error


class JsonLinesInspector:
    def __init__(self, file_format: JsonFormat, limits: InspectionLimits) -> None:
        self._head_bytes = limits.text_head_bytes
        self._sampler = TextSampler(file_format.compression, limits)
        self._reader = JsonLineReader()
        self._inferrer = JsonSchemaInferrer()

    def inspect(self, source: ByteSource) -> InspectionResult:
        sample = self._sampler.sample(source)
        schema = self._observed_schema(sample)
        record_count = sample.record_count(self._scan)
        if not schema.columns:
            return InspectionResult.empty(record_count)

        return InspectionResult(schema, record_count)

    def _observed_schema(self, sample: TextSample) -> Schema:
        window = self._whole_lines(sample.window)
        documents = list(self._reader.documents(window))
        if documents:
            return self._inferrer.infer(window.key, documents)
        if self._holds_no_records(sample):
            return Schema(())
        raise InspectionError(
            f"{window.key} has no complete record within "
            f"{self._head_bytes} text head bytes"
        )

    def _holds_no_records(self, sample: TextSample) -> bool:
        whole_text = sample.stream if sample.is_stream_complete else sample.window

        return not whole_text.is_cut and self._scan(whole_text).record_count == 0

    def _scan(self, region: TextRegion) -> RegionScan:
        whole_lines = self._whole_lines(region)
        record_count = sum(1 for _ in self._reader.documents(whole_lines))

        return RegionScan(
            header_bytes=0,
            record_count=record_count,
            record_bytes=len(whole_lines.data),
        )

    @staticmethod
    def _whole_lines(region: TextRegion) -> TextRegion:
        if not region.is_cut:
            return region
        end = region.data.rfind(LINE_FEED) + 1

        return TextRegion(region.key, region.data[:end], is_cut=False)
