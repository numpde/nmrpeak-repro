"""Declare and authenticate the exact public NMRPeak weights object."""

from dataclasses import dataclass
from hashlib import md5
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import parse_qs, urlsplit

from make.bootstrap.acquisition.acquisition_tool.context import (
    open_regular_file,
    read_regular_file,
    resolve_context_path,
)

DECLARATION_PATH = Path('families/nmrpeak/weights.declaration.json')
ARCHIVE_PATH = Path('weights/weights.zip')
_SCHEMA_ID = 'nmrpeak-weights-acquisition-v1'
_DOI_PREFIX = '10.5281/zenodo.'
_MD5 = re.compile(r'[0-9a-f]{32}')


class WeightsAcquisitionRejected(ValueError):
    """The publisher identity or admitted local archive differs."""


@dataclass(frozen=True, slots=True)
class WeightsDeclaration:
    """The immutable facts published for the scientific source archive."""

    doi: str
    url: str
    file_name: str
    byte_length: int
    md5: str


def read_declaration(repository_root: Path) -> WeightsDeclaration:
    """Read one versioned Zenodo file identity from the tracked declaration."""

    path = repository_root / DECLARATION_PATH

    try:
        raw = read_regular_file(path)[0]
    except (OSError, ValueError) as declaration_failure:
        raise WeightsAcquisitionRejected(
            'Cannot read the NMRPeak weights declaration as a non-symlink regular file'
        ) from declaration_failure

    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise WeightsAcquisitionRejected("weights declaration is not valid UTF-8 JSON") from error

    if (
        (type(document) is not dict) or
        (
            set(document)
            != {
                "schema_id",
                "doi",
                "url",
                "file_name",
                "byte_length",
                "md5",
            }
        )
    ):
        raise WeightsAcquisitionRejected("weights declaration fields are not exact")

    if document["schema_id"] != _SCHEMA_ID:
        raise WeightsAcquisitionRejected("weights declaration schema is not supported")

    doi = document["doi"]
    url = document["url"]
    file_name = document["file_name"]
    byte_length = document["byte_length"]
    expected_md5 = document["md5"]

    if (type(doi) is not str) or not doi.startswith(_DOI_PREFIX):
        raise WeightsAcquisitionRejected("weights declaration DOI is invalid")

    record_id = doi.removeprefix(_DOI_PREFIX)

    if not record_id.isascii() or not record_id.isdecimal():
        raise WeightsAcquisitionRejected("weights declaration DOI is invalid")

    if (type(file_name) is not str) or (file_name != "weights.zip"):
        raise WeightsAcquisitionRejected("weights declaration file name is invalid")

    if (type(byte_length) is not int) or (type(byte_length) is bool) or (byte_length <= 0):
        raise WeightsAcquisitionRejected("weights declaration byte length is invalid")

    if (type(expected_md5) is not str) or (_MD5.fullmatch(expected_md5) is None):
        raise WeightsAcquisitionRejected("weights declaration MD5 is invalid")

    if type(url) is not str:
        raise WeightsAcquisitionRejected("weights declaration URL is invalid")

    parsed_url = urlsplit(url)

    if (
        (parsed_url.scheme != "https") or
        (parsed_url.hostname != "zenodo.org") or
        (parsed_url.path != f"/records/{record_id}/files/{file_name}") or
        (parse_qs(parsed_url.query, strict_parsing=True) != {"download": ["1"]}) or
        parsed_url.fragment or
        parsed_url.username or
        parsed_url.password or
        (parsed_url.port is not None)
    ):
        raise WeightsAcquisitionRejected("weights declaration URL does not name the declared Zenodo record file")

    return WeightsDeclaration(doi, url, file_name, byte_length, expected_md5)


def check_weights(repository_root: Path) -> None:
    """Prove the durable archive equals the declared Zenodo object."""
    declaration = read_declaration(repository_root)

    try:
        with open_regular_file(repository_root / ARCHIVE_PATH) as archive_stream:
            archive_size = os.fstat(archive_stream.fileno()).st_size
            archive_digest = md5(usedforsecurity=False)

            if archive_size == declaration.byte_length:
                while archive_chunk := archive_stream.read(8 * 1024 * 1024):
                    archive_digest.update(archive_chunk)
    except (OSError, ValueError) as archive_failure:
        raise WeightsAcquisitionRejected(
            'Cannot read NMRPeak weights as a non-symlink regular archive'
        ) from archive_failure

    if not (archive_size == declaration.byte_length):
        raise WeightsAcquisitionRejected(f'Cannot admit NMRPeak weights: archive has {archive_size} bytes; declared size is {declaration.byte_length}')

    if not (archive_digest.hexdigest() == declaration.md5):
        raise WeightsAcquisitionRejected('Cannot admit NMRPeak weights: MD5 differs from the checksum published by Zenodo')


def fetch_weights(repository_root: Path, artifact_pool: Path) -> None:
    """Pass the actual publisher facts directly to the single shared byte owner."""
    from make.bootstrap.acquisition.acquisition_tool.adapters.public_release import fetch_sized_artifact

    declaration = read_declaration(repository_root)

    fetch_sized_artifact(
        artifact_pool,
        url=declaration.url,
        name=declaration.file_name,
        size=declaration.byte_length,
        digest=declaration.md5,
        algorithm='md5',
    )


def main() -> None:
    """Expose scientific admission and the acquisition worker's fixed invocation."""

    match sys.argv[1:]:
        case ['check', repository_root]:
            check_weights(Path(repository_root))
        case ['fetch', repository_root, artifact_pool]:
            fetch_weights(Path(repository_root), Path(artifact_pool))
        case ['location', repository_root]:
            root = Path(repository_root)
            relative_directory = resolve_context_path(root, str(ARCHIVE_PATH.parent))

            print(root / relative_directory)
        case _:
            raise ValueError('Use weights check ROOT, fetch ROOT POOL, or location ROOT')


if __name__ == '__main__':
    main()
