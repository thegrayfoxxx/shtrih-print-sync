"""List the native components actually embedded in the portable executable."""

import argparse
import json
from hashlib import file_digest, sha256
from importlib import import_module
from pathlib import Path


def version_info(data: bytes) -> dict[str, str]:
    # pefile is a Windows dependency of PyInstaller, not of the application.
    pefile = import_module("pefile")
    fields = {b"CompanyName": "company", b"FileVersion": "version"}
    result = {}
    with pefile.PE(data=data, fast_load=True) as image:
        image.parse_data_directories(
            directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]]
        )
        for group in getattr(image, "FileInfo", ()):
            for entry in group:
                for table in getattr(entry, "StringTable", ()):
                    for key, label in fields.items():
                        if value := table.entries.get(key):
                            result[label] = value.decode("utf-8", errors="replace")
    return result


def inventory(archive, inspect=version_info):
    files = []
    for member in sorted(archive.toc):
        if not member.lower().endswith((".dll", ".pyd", ".exe")):
            continue
        data = archive.extract(member)
        files.append(
            {
                "path": member.replace("\\", "/"),
                "sha256": sha256(data).hexdigest(),
                "size": len(data),
                **inspect(data),
            }
        )
    if not files:
        raise ValueError("No native components found in the portable archive")
    return files


def check_system_runtime(components) -> None:
    unexpected = []
    for row in components:
        name = row["path"].split("/")[-1].lower()
        if name.endswith(".dll") and (
            "microsoft" in row.get("company", "").lower()
            or name.startswith(
                ("api-ms-win-", "ucrtbase", "msvcp", "vcruntime", "concrt")
            )
        ):
            unexpected.append(row["path"])
    if unexpected:
        raise ValueError(f"Microsoft DLLs in system runtime build: {unexpected}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exe", type=Path)
    parser.add_argument("--system-runtime", action="store_true")
    args = parser.parse_args()
    reader = import_module("PyInstaller.archive.readers").CArchiveReader
    with args.exe.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    components = inventory(reader(str(args.exe)))
    if args.system_runtime:
        check_system_runtime(components)
    print(json.dumps({"exe_sha256": digest, "components": components}, indent=2))


if __name__ == "__main__":
    main()
