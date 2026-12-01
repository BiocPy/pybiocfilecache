import os
import shutil
import subprocess
from pathlib import Path

import pytest

from pybiocfilecache import BiocFileCache


def _r_has_biocfilecache() -> bool:
    if shutil.which("Rscript") is None:
        return False
    res = subprocess.run(
        ["Rscript", "-e", "quit(status = ifelse(requireNamespace('BiocFileCache', quietly = TRUE), 0, 1))"],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


pytestmark = pytest.mark.skipif(
    not _r_has_biocfilecache(),
    reason="Rscript with BiocFileCache package is required for R interop tests",
)


def _run_r(script: str) -> subprocess.CompletedProcess:
    res = subprocess.run(
        ["Rscript", "-e", script],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"Rscript failed (exit {res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
    return res


def test_python_then_r_roundtrip(tmp_path):
    cache_dir = tmp_path / "shared_cache"
    src1 = Path(os.getcwd()) / "tests/data/test1.txt"
    src2 = Path(os.getcwd()) / "tests/data/test2.txt"
    asis_src = tmp_path / "asis.txt"
    asis_src.write_text("asis_content\n")

    # 1. Python creates cache and adds/removes resources
    bfc = BiocFileCache(cache_dir)
    r1 = bfc.add("py_rel1", src1)
    r2 = bfc.add("py_rel2", src2)
    r3 = bfc.add("py_asis", asis_src, action="asis")
    assert [r1["rid"], r2["rid"], r3["rid"]] == ["BFC1", "BFC2", "BFC3"]

    bfc.remove("py_rel2")
    r4 = bfc.add("py_rel3", src2)
    assert r4["rid"] == "BFC4"
    bfc.close()

    # 2. R opens the Python-created cache, verifies entries, adds & removes
    r_src = tmp_path / "from_r.txt"
    r_src.write_text("from_r_content\n")

    _run_r(
        f"""
        library(BiocFileCache)
        bfc <- BiocFileCache("{cache_dir.as_posix()}", ask = FALSE)
        info <- bfcinfo(bfc)
        stopifnot(setequal(info$rid, c("BFC1", "BFC3", "BFC4")))
        stopifnot(trimws(readLines(bfcrpath(bfc, rids = "BFC1"), warn = FALSE)[1]) == "test1")
        stopifnot(trimws(readLines(bfcrpath(bfc, rids = "BFC3"), warn = FALSE)[1]) == "asis_content")
        stopifnot(trimws(readLines(bfcrpath(bfc, rids = "BFC4"), warn = FALSE)[1]) == "test2")

        new_path <- bfcadd(bfc, "r_rel1", fpath = "{r_src.as_posix()}", rtype = "relative", action = "copy")
        new_rid <- names(new_path)
        stopifnot(new_rid == "BFC5")
        bfcremove(bfc, "BFC1")
        """
    )

    # 3. Python reads R's changes and adds another resource
    bfc2 = BiocFileCache(cache_dir)
    assert bfc2.get(rid="BFC1", wait=False) is None
    r_added = bfc2.get(rid="BFC5")
    assert r_added is not None
    assert r_added["rname"] == "r_rel1"
    assert Path(r_added["rpath"]).read_text().strip() == "from_r_content"

    r6 = bfc2.add("py_after_r", src1)
    assert r6["rid"] == "BFC6"
    bfc2.close()

    # 4. R verifies Python's new entry
    _run_r(
        f"""
        library(BiocFileCache)
        bfc <- BiocFileCache("{cache_dir.as_posix()}", ask = FALSE)
        info <- bfcinfo(bfc)
        stopifnot("BFC6" %in% info$rid)
        stopifnot(!("BFC1" %in% info$rid))
        stopifnot(trimws(readLines(bfcrpath(bfc, rids = "BFC6"), warn = FALSE)[1]) == "test1")
        """
    )


def test_r_then_python_roundtrip(tmp_path):
    cache_dir = tmp_path / "r_first_cache"
    src1 = Path(os.getcwd()) / "tests/data/test1.txt"
    src2 = Path(os.getcwd()) / "tests/data/test2.txt"

    # 1. R initializes cache and populates entries with a deletion
    _run_r(
        f"""
        library(BiocFileCache)
        bfc <- BiocFileCache("{cache_dir.as_posix()}", ask = FALSE)
        bfcadd(bfc, "r1", fpath = "{src1.as_posix()}", rtype = "relative", action = "copy")
        bfcadd(bfc, "r2", fpath = "{src2.as_posix()}", rtype = "relative", action = "copy")
        bfcadd(bfc, "r3", fpath = "{src1.as_posix()}", rtype = "relative", action = "copy")
        bfcremove(bfc, "BFC2")
        bfcadd(bfc, "r4", fpath = "{src2.as_posix()}", rtype = "relative", action = "copy")
        """
    )

    # 2. Python reads, searches, updates, removes, and adds
    bfc = BiocFileCache(cache_dir)
    assert len(bfc) == 3
    assert len(bfc.search("r1", field="rname", exact=True)) == 1
    assert Path(bfc.get(rid="BFC1")["rpath"]).read_text().strip() == "test1"
    assert Path(bfc.get(rid="BFC4")["rpath"]).read_text().strip() == "test2"

    p1 = bfc.add("py_from_r_cache", src1)
    assert p1["rid"] == "BFC5"

    bfc.update(rid="BFC1", fpath=src2)
    bfc.remove(rid="BFC3")
    bfc.close()

    # 3. R verifies Python's updates and deletions
    _run_r(
        f"""
        library(BiocFileCache)
        bfc <- BiocFileCache("{cache_dir.as_posix()}", ask = FALSE)
        info <- bfcinfo(bfc)
        stopifnot(setequal(info$rid, c("BFC1", "BFC4", "BFC5")))
        stopifnot(trimws(readLines(bfcrpath(bfc, rids = "BFC1"), warn = FALSE)[1]) == "test2")
        stopifnot(trimws(readLines(bfcrpath(bfc, rids = "BFC5"), warn = FALSE)[1]) == "test1")
        """
    )
