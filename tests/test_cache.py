import os
import shutil
import sqlite3
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from biocframe import BiocFrame

from pybiocfilecache import BiocFileCache, CacheConfig

__author__ = "jkanche"
__copyright__ = "jkanche"
__license__ = "MIT"


def _mock_urlretrieve(monkeypatch, content: str = "web content"):
    def fake_urlretrieve(url, filename, *args, **kwargs):
        Path(filename).write_text(content)
        return (filename, None)

    monkeypatch.setattr(urllib.request, "urlretrieve", fake_urlretrieve)


def test_create_cache(tmp_path):
    cache_dir = tmp_path / "cache"
    bfc = BiocFileCache(cache_dir)
    assert cache_dir.exists()
    assert bfc.check_metadata_key("schema_version")
    bfc.purge()


def test_add_get_list_operations(tmp_path, monkeypatch):
    _mock_urlretrieve(monkeypatch, "stats content")
    cache_dir = tmp_path / "cache"
    bfc = BiocFileCache(cache_dir)

    bfc.add("test1", os.getcwd() + "/tests/data/test1.txt")
    rec1 = bfc.get("test1")
    assert rec1 is not None
    assert Path(rec1["rpath"]).parent == cache_dir

    bfc.add("test2", os.getcwd() + "/tests/data/test2.txt")
    rec2 = bfc.get("test2")
    assert rec2 is not None

    assert Path(rec1["rpath"]).read_text().strip() == "test1"
    assert Path(rec2["rpath"]).read_text().strip() == "test2"

    asis_src = tmp_path / "test3.txt"
    shutil.copy(os.getcwd() + "/tests/data/test2.txt", asis_src)
    bfc.add("test3_asis", asis_src, action="asis")
    rec3 = bfc.get("test3_asis")
    assert rec3 is not None
    assert rec3["rpath"] == str(asis_src)
    assert rec3["rtype"] == "local"
    assert Path(rec3["rpath"]).read_text().strip() == "test2"

    rtrip = bfc.list_resources()
    assert len(rtrip) == 3

    downurl = "https://bioconductor.org/packages/stats/bioc/BiocFileCache/BiocFileCache_2024_stats.tab?foo=bar"
    add_url = bfc.add(rname="download_link", fpath=downurl, rtype="web")
    assert add_url["rtype"] == "web"
    assert Path(add_url["rpath"]).parent == cache_dir
    assert Path(add_url["rpath"]).exists()

    row = bfc.get(rid=add_url["rid"])
    assert row["fpath"] == downurl
    assert Path(row["rpath"]).read_text() == "stats content"

    rtrip = bfc.list_resources()
    assert len(rtrip) == 4

    assert bfc.purge()
    assert not Path(rec1["rpath"]).exists()
    assert not Path(add_url["rpath"]).exists()


def test_remove_operations(tmp_path):
    cache_dir = tmp_path / "cache"
    bfc = BiocFileCache(cache_dir)

    bfc.add("test1", os.getcwd() + "/tests/data/test1.txt")
    rec1 = bfc.get("test1")
    assert rec1 is not None
    assert Path(rec1["rpath"]).exists()

    bfc.add("test2", os.getcwd() + "/tests/data/test2.txt")
    rec2 = bfc.get("test2")
    assert rec2 is not None
    assert Path(rec2["rpath"]).exists()

    bfc.remove("test1")
    assert bfc.get("test1") is None
    assert not Path(rec1["rpath"]).exists()

    bfc.remove(rid=rec2["rid"])
    assert bfc.get(rid=rec2["rid"]) is None
    assert not Path(rec2["rpath"]).exists()

    bfc.purge()


def test_meta_operations(tmp_path, monkeypatch):
    _mock_urlretrieve(monkeypatch)
    cache_dir = tmp_path / "cache"
    bfc = BiocFileCache(cache_dir)

    bfc.add("test1", os.getcwd() + "/tests/data/test1.txt")
    assert bfc.get("test1") is not None

    with pytest.raises(Exception):
        bfc.add_metadata("schema_version", "something")

    assert bfc.check_metadata_key("schema_version")
    bfc.add_metadata("language", "python")

    downurl = "https://bioconductor.org/packages/stats/bioc/BiocFileCache/BiocFileCache_2024_stats.tab"
    bfc.add(rname="download_link", fpath=downurl, rtype="web")

    rec = bfc.get_metadata("schema_version")
    assert rec["value"] == "0.99.4"

    rec = bfc.get_metadata("language")
    assert rec["value"] == "python"

    rtrip = bfc.list_resources()
    assert len(rtrip) == 2

    bfc.purge()


def test_cache_with_config(tmp_path):
    cache_dir = tmp_path / "cache"
    config = CacheConfig(
        cache_dir=cache_dir,
        cleanup_interval=timedelta(days=7),
    )

    bfc = BiocFileCache(config=config)
    assert bfc.check_metadata_key("schema_version")

    bfc.add("test1", os.getcwd() + "/tests/data/test1.txt")
    rec1 = bfc.get("test1")
    assert rec1 is not None

    assert len(bfc.list_resources()) == 1

    updated = bfc.update("test1", os.getcwd() + "/tests/data/test2.txt")
    assert Path(updated["rpath"]).read_text().strip() == "test2"
    assert Path(rec1["rpath"]).read_text().strip() == "test2"

    assert len(bfc.list_resources()) == 1

    bfc.cleanup()
    bfc.purge()


def test_unique_monotonic_rids_after_deletions(tmp_path):
    cache_dir = tmp_path / "cache"
    bfc = BiocFileCache(cache_dir)
    src = Path(os.getcwd()) / "tests/data/test1.txt"

    r1 = bfc.add("r1", src)
    r2 = bfc.add("r2", src)
    r3 = bfc.add("r3", src)
    assert [r1["rid"], r2["rid"], r3["rid"]] == ["BFC1", "BFC2", "BFC3"]

    # Remove middle entry and add a fourth: must not collide with BFC3
    bfc.remove("r2")
    r4 = bfc.add("r4", src)
    assert r4["rid"] == "BFC4"

    # Remove last entry and add a fifth: sqlite_autoincrement must prevent reuse of BFC4
    bfc.remove(rid="BFC4")
    r5 = bfc.add("r5", src)
    assert r5["rid"] == "BFC5"

    bfc.purge()


def test_get_wait_false_for_missing_file(tmp_path):
    cache_dir = tmp_path / "cache"
    bfc = BiocFileCache(cache_dir)

    rec = bfc.add("missing_test", os.getcwd() + "/tests/data/test1.txt")
    cached_file = Path(rec["rpath"])
    cached_file.unlink()
    assert not cached_file.exists()

    # wait=False returns immediately with the registered path so caller can repair it
    immediate = bfc.get("missing_test", wait=False)
    assert immediate is not None
    assert immediate["rpath"] == rec["rpath"]

    # Repair the missing file
    cached_file.write_text("repaired")
    repaired = bfc.get("missing_test")
    assert Path(repaired["rpath"]).read_text() == "repaired"

    # wait=True with short timeout raises TimeoutError with identifier
    cached_file.unlink()
    with pytest.raises(TimeoutError, match=rec["rid"]):
        bfc.get(rid=rec["rid"], wait=True, timeout=0.1)

    bfc.purge()


def test_search_exact_and_partial(tmp_path):
    cache_dir = tmp_path / "cache"
    bfc = BiocFileCache(cache_dir)

    bfc.add("alpha_sample", os.getcwd() + "/tests/data/test1.txt")
    bfc.add("beta_sample", os.getcwd() + "/tests/data/test2.txt")

    exact_res = bfc.search("alpha_sample", field="rname", exact=True)
    assert isinstance(exact_res, BiocFrame)
    assert len(exact_res) == 1
    assert exact_res.get_column("rname")[0] == "alpha_sample"

    partial_res = bfc.search("sample", field="rname", exact=False)
    assert len(partial_res) == 2

    rid_res = bfc.search("BFC2", field="rid", exact=True)
    assert len(rid_res) == 1
    assert rid_res.get_column("rname")[0] == "beta_sample"

    empty_res = bfc.search("nonexistent", field="rname", exact=True)
    assert len(empty_res) == 0

    with pytest.raises(ValueError, match="Invalid search field"):
        bfc.search("foo", field="not_a_column")

    bfc.purge()


def test_cleanup_removes_expired_without_interval(tmp_path):
    cache_dir = tmp_path / "cache"
    bfc = BiocFileCache(cache_dir)

    past = datetime.now(timezone.utc) - timedelta(hours=1)
    future = datetime.now(timezone.utc) + timedelta(hours=1)

    expired_rec = bfc.add("expired_item", os.getcwd() + "/tests/data/test1.txt", expires=past)
    valid_rec = bfc.add("valid_item", os.getcwd() + "/tests/data/test2.txt", expires=future)

    removed = bfc.cleanup()
    assert removed == 1
    assert not Path(expired_rec["rpath"]).exists()
    assert Path(valid_rec["rpath"]).exists()
    assert bfc.get("expired_item", wait=False) is None
    assert bfc.get("valid_item") is not None

    bfc.purge()


def test_verify_cache_and_validate_resource(tmp_path):
    cache_dir = tmp_path / "cache"
    bfc = BiocFileCache(cache_dir)

    r1 = bfc.add("ok", os.getcwd() + "/tests/data/test1.txt")
    r2 = bfc.add("corrupt", os.getcwd() + "/tests/data/test2.txt")

    assert bfc.verify_cache() == (2, 0)
    assert bfc.validate_resource(r1) is True

    Path(r2["rpath"]).write_text("tampered")
    assert bfc.verify_cache() == (1, 1)
    assert bfc.validate_resource(r2) is False

    bfc.purge()


def test_add_batch_atomicity(tmp_path):
    cache_dir = tmp_path / "cache"
    bfc = BiocFileCache(cache_dir)

    good_src = Path(os.getcwd()) / "tests/data/test1.txt"
    missing_src = tmp_path / "does_not_exist.txt"

    # Successful batch returns BiocFrame
    res = bfc.add_batch(
        [
            {"rname": "b1", "fpath": good_src},
            {"rname": "b2", "fpath": good_src},
        ]
    )
    assert isinstance(res, BiocFrame)
    assert len(res) == 2

    # Failing batch rolls back DB and deletes copied files
    with pytest.raises(Exception):
        bfc.add_batch(
            [
                {"rname": "b3", "fpath": good_src},
                {"rname": "b4", "fpath": missing_src},
            ]
        )

    assert bfc.get("b3", wait=False) is None
    assert len(bfc) == 2

    bfc.purge()


def test_legacy_db_migrates_to_autoincrement(tmp_path):
    cache_dir = tmp_path / "legacy_cache"
    cache_dir.mkdir()
    db_path = cache_dir / "BiocFileCache.sqlite"

    # Simulate a 0.7.0 database created without AUTOINCREMENT on resource.id
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO metadata (key, value) VALUES ('schema_version', '0.99.4')")
    conn.execute(
        """
        CREATE TABLE resource (
            id INTEGER NOT NULL,
            rid TEXT,
            rname TEXT,
            create_time DATETIME DEFAULT (CURRENT_TIMESTAMP),
            access_time DATETIME DEFAULT (CURRENT_TIMESTAMP),
            rpath TEXT,
            rtype TEXT,
            fpath TEXT,
            last_modified_time DATETIME,
            etag TEXT,
            expires DATETIME,
            PRIMARY KEY (id)
        )
        """
    )
    for idx in (1, 2, 3):
        fname = f"file_{idx}.txt"
        (cache_dir / fname).write_text(f"content {idx}")
        conn.execute(
            "INSERT INTO resource (id, rid, rname, rpath, rtype, fpath) VALUES (?, ?, ?, ?, 'relative', ?)",
            (idx, f"BFC{idx}", f"r{idx}", fname, fname),
        )
    conn.commit()
    conn.close()

    # Reopen with 0.8.0: deleting the highest ID (BFC3) must not reuse BFC3
    bfc = BiocFileCache(cache_dir)
    bfc.remove(rid="BFC3")
    r4 = bfc.add("r4", Path(os.getcwd()) / "tests/data/test1.txt")
    assert r4["rid"] == "BFC4"
    bfc.purge()


def test_get_read_only_and_missing_file_access_time(tmp_path):
    cache_dir = tmp_path / "cache"
    bfc = BiocFileCache(cache_dir)

    rec = bfc.add("item", os.getcwd() + "/tests/data/test1.txt")
    initial_access_time = rec["access_time"]

    # update_access_time=False performs a read-only lookup
    ro_rec = bfc.get("item", update_access_time=False)
    assert ro_rec["access_time"] == initial_access_time

    # wait=False on a missing file does not advance access_time
    Path(rec["rpath"]).unlink()
    missing_rec = bfc.get("item", wait=False)
    assert missing_rec is not None
    assert missing_rec["access_time"] == initial_access_time

    bfc.purge()
