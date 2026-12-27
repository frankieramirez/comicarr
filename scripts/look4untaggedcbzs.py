import zipfile
from pathlib import Path

with open("notags.txt", "a") as untagged, open("badzip.txt", "a") as invalid:
    for path in Path.cwd().rglob("*.cbz"):
        try:
            with zipfile.ZipFile(path) as archive:
                if not any("ComicInfo.xml" in name for name in archive.namelist()):
                    message = f"Filename {path} is not metatagged"
                    print(message)
                    print(message, file=untagged)
        except zipfile.BadZipFile:
            print(f"{path} is a bad zipfile!")
            print(f"{path} is a bad zipfile", file=invalid)
