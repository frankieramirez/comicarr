import os
import zipfile
from pathlib import Path
from zipfile import BadZipFile

results = Path().cwd().glob("**/*.cbz")
file1 = open("notags.txt", "a")
file2 = open("badzip.txt", "a")


for target_zip in results:
    tagged = 0
    try:
        with zipfile.ZipFile(target_zip) as zip_file:
            for member in zip_file.namelist():
                if "ComicInfo.xml" in member:
                    tagged = 1
            if tagged == 0:
                print("Filename %s is not metatagged" % target_zip)
                stuff = f"Filename {target_zip} is not metatagged" + os.linesep
                file1.write(stuff)
    except BadZipFile:
        print("%s is a bad zipfile!" % target_zip)
        badstuff = f"{target_zip} is a bad zipfile" + os.linesep
        file2.write(badstuff)

file1.close()
file2.close()
