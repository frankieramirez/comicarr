#  Copyright (C) 2012–2024 Mylar3 contributors
#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#  Originally based on Mylar3 (https://github.com/mylar3/mylar3).
# -*- coding: utf-8 -*-
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Comicarr is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

import base64
import os
import re
import zipfile
from io import BytesIO
from operator import itemgetter

import rarfile
import requests

from comicarr.app.common.solid_rar import read_member
from comicarr.app.core import logger, runtime

try:
    from PIL import Image, ImageFile

    ImageFile.LOAD_TRUNCATED_IMAGES = True
    PIL_Found = True
except Exception:
    logger.warn("[WARNING] PIL is not available - it's used to resize images for notifications, and other things.")
    logger.warn("[WARNING] Using fallback method of URL / no image - install PIL with pip: pip install PIL")
    PIL_Found = False


def open_archive(location):
    if location.endswith(".cbz"):
        return zipfile.ZipFile(location), "is_dir"
    else:
        try:
            return rarfile.RarFile(location), "isdir"
        except (rarfile.BadRarFile, rarfile.NotRarFile) as e:
            logger.warn("[WARNING] %s: %s" % (location, e))
            try:
                logger.info("Trying to see if this is a zip renamed as a rar: %s" % (location))
                return zipfile.ZipFile(location), "is_dir"
            except Exception as e:
                logger.warn("[EXCEPTION] %s" % e)
        except Exception as e:
            logger.warn("[EXCEPTION]: %s" % e)


def isimage(filename):
    return os.path.splitext(filename)[1][1:].lower() in ["jpg", "jpeg", "png", "webp"]


def comic_pages(archive):
    return sorted([name for name in archive.namelist() if isimage(name)])


def page_count(archive):
    return len(comic_pages(archive))


def scale_image(img, iformat, new_width, algorithm=Image.LANCZOS, skip_detail=False):
    scale = new_width / float(img.size[0])
    new_height = int(scale * img.size[1])
    drafted = None
    if skip_detail and img.mode in ("RGB", "L"):
        # The JPEG decoder then makes a smaller picture, for a quarter of the memory. It must stay 1.5 times as
        # wide as the result, or thin lines look softer.
        drafted = img.draft(None, (new_width * 3 // 2, new_height * 3 // 2))
    if img.mode in ("RGBA", "P"):
        im = img.convert("RGB")
        img = im.resize((new_width, new_height), algorithm)
        logger.info("converted to webp...")
    else:
        img = img.resize((new_width, new_height), algorithm, box=drafted and drafted[1])

    with BytesIO() as output:
        img.save(output, format=iformat)
        return output.getvalue()


def read_cover(location):
    """Read the cover page of *location* now; the function returned makes the picture from memory."""
    page = extract_image(location, single=True, resize=False)["page"]

    def picture():
        try:
            return str(base64.b64encode(scale_image(Image.open(BytesIO(page)), "JPEG", 600)), "utf-8")
        except Exception as e:
            logger.warn("[WARNING] Unable to resize existing image: %s" % e)
            raise

    return picture


def extract_image(location, single=False, imquality=None, comicname=None, resize=True):
    if PIL_Found is False:
        return
    cover = "notfound"
    pic_extensions = (".jpg", ".jpeg", ".png", ".webp", ".gif")
    os.path.getmtime(location)
    low_infile = 999999999999999999
    local_filename = os.path.join(runtime.current().config.CACHE_DIR, "temp_notif")
    cb_filename = None
    cb_filenames = []
    metadata = None
    if single is True:
        location_in, dir_opt = open_archive(location)
        try:
            newlencnt = 0
            newlen = 0
            newlist = []
            for infile in location_in.infolist():
                basename = os.path.basename(infile.filename)
                if infile.filename == "ComicInfo.xml":
                    logger.fdebug("Extracting ComicInfo.xml to display.")
                    metadata = read_member(location_in, location, infile)
                filename, extension = os.path.splitext(basename)
                tmp_infile = re.sub("[^0-9]", "", filename).strip()
                lenfile = len(infile.filename)
                if any(
                    [
                        tmp_infile == "",
                        not getattr(infile, dir_opt),
                        "zzz" in filename.lower(),
                        "logo" in filename.lower(),
                    ]
                ) or (
                    (comicname is not None)
                    and all([comicname.lower().startswith("z"), filename.lower().startswith("z")])
                ):
                    continue
                if all([infile.filename.lower().endswith(pic_extensions), int(tmp_infile) < int(low_infile)]):
                    if lenfile >= newlen:
                        newlen = lenfile
                        newlencnt += 1
                    newlist.append({"length": lenfile, "filename": infile.filename, "tmp_infile": tmp_infile})

                    if newlencnt > 0 and lenfile >= newlen:
                        low_infile = tmp_infile
                        low_infile_name = infile.filename

            if cover != "found" and any([len(cb_filenames) > 0, low_infile != 9999999999999]):
                logger.fdebug(
                    "Invalid naming sequence for jpgs discovered. Attempting to find the lowest sequence and will use as cover (it might not work). Currently : %s"
                    % (low_infile_name)
                )
                if not any([low_infile.endswith("0"), low_infile.endswith("1")]):
                    from collections import Counter

                    cnt = Counter([t["length"] for t in newlist])
                    tmpst = 999999999
                    cntkey = max(cnt.items(), key=itemgetter(1))[0]
                    for x in newlist:
                        if x["length"] == cntkey and int(x["tmp_infile"]) < tmpst:
                            tmpst = int(x["tmp_infile"])
                            cb_filename = x["filename"]
                            logger.fdebug("SETTING cb_filename set to : %s" % cb_filename)
                else:
                    cb_filename = low_infile_name
                    cover = "found"

        except Exception as e:
            logger.error(
                "[ERROR] Unable to properly retrieve the cover. It's probably best to re-tag this file : %s" % e
            )
            return

        logger.fdebug("cb_filename set to : %s" % cb_filename)

        if extension is not None:
            ComicImage = local_filename + extension
            try:
                insidefile = location_in.getinfo(cb_filename)
                page = read_member(location_in, location, insidefile)
                if not resize:
                    return {"page": page}
                img = Image.open(BytesIO(page))
                imdata = scale_image(img, "JPEG", 600)
                try:
                    ComicImage = str(base64.b64encode(imdata), "utf-8")
                    RawImage = imdata
                except Exception:
                    ComicImage = str(base64.b64encode(imdata + "==="), "utf-8")
                    RawImage = imdata + "==="

            except Exception as e:
                logger.warn("[WARNING] Unable to resize existing image: %s" % e)
        else:
            ComicImage = local_filename
    return {"ComicImage": ComicImage, "metadata": metadata, "rawImage": RawImage}


def retrieve_image(url):
    try:
        r = requests.get(
            url,
            params=None,
            verify=runtime.current().config.CV_VERIFY,
            headers=runtime.current().cv_headers,
            timeout=30,
        )
    except Exception as e:
        logger.warn("[ERROR: %s] Unable to download image from CV URL link: %s" % (e, url))
        ComicImage = None
    else:
        statuscode = str(r.status_code)

        if statuscode != "200":
            logger.warn("Unable to download image from CV URL link: %s [Status Code returned: %s]" % (url, statuscode))
            ComicImage = None
        else:
            data = r.content
            img = Image.open(BytesIO(data))
            imdata = scale_image(img, "JPEG", 600)
            ComicImage = str(base64.b64encode(imdata), "utf-8")

    return ComicImage
