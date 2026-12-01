import logging
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import sleep, time
from typing import Any, Literal

from biocframe import BiocFrame
from sqlalchemy import create_engine, func, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool

from .config import CacheConfig
from .const import SCHEMA_VERSION
from .models import Base, Metadata, Resource
from .utils import (
    calculate_file_hash,
    convert_to_columnar,
    copy_or_move,
    create_tmp_dir,
    download_web_file,
    generate_id,
    generate_uuid,
)

__author__ = "Jayaram Kancherla"
__copyright__ = "Jayaram Kancherla"
__license__ = "MIT"

logger = logging.getLogger(__name__)


def _now() -> datetime:
    """Return current UTC time as a naive datetime matching SQLite CURRENT_TIMESTAMP."""
    return datetime.now(UTC).replace(tzinfo=None)


def _normalize_datetime(dt: datetime | None) -> datetime | None:
    """Normalize an optional datetime to naive UTC."""
    if dt is not None and dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)

    return dt


class BiocFileCache:
    """Enhanced file caching module.

    Features:
    - Resource validation and integrity checking
    - Cache size management
    - Cleanup of expired resources
    """

    def __init__(self, cache_dir: str | Path | None = None, config: CacheConfig | None = None):
        """Initialize cache with optional configuration.

        Args:
            cache_dir:
                Path to cache directory.
                Defaults to tmp location, :py:func:`~.utils.create_tmp_dir`.
                Ignored if config already contains the path to the cache directory.

            config:
                Optional configuration.

        """
        if config is None:
            cache_dir = Path(cache_dir) if cache_dir else create_tmp_dir()
            config = CacheConfig(cache_dir=cache_dir)

        self.config = config
        self._setup_cache_dir()
        db_schema_version = self._setup_database()

        if db_schema_version != SCHEMA_VERSION:
            raise RuntimeError(f"Database version is not {SCHEMA_VERSION}.")

        self._last_cleanup = _now()

    def _setup_cache_dir(self) -> bool:
        if not self.config.cache_dir.exists():
            self.config.cache_dir.mkdir(parents=True, exist_ok=True)

    def _setup_database(self) -> None:
        db_path = self.config.cache_dir / "BiocFileCache.sqlite"
        self.engine = create_engine(
            f"sqlite:///{db_path}",
            poolclass=QueuePool,
            pool_size=5,
            max_overflow=10,
            pool_timeout=30,
            connect_args={"check_same_thread": False},
        )

        Base.metadata.create_all(self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        with self.engine.connect() as conn:
            self._ensure_autoincrement(conn)
            result = conn.execute(
                text("""
                SELECT value FROM metadata
                WHERE key = 'schema_version'
            """)
            )
            row = result.fetchone()

            if row is not None:
                return row[0]

            conn.execute(
                text("""
                INSERT INTO metadata (key, value)
                VALUES ('schema_version', :version);
            """),
                {"version": SCHEMA_VERSION},
            )
            conn.commit()

            return SCHEMA_VERSION

    def _ensure_autoincrement(self, conn) -> None:
        """Migrate legacy resource table without AUTOINCREMENT so SQLite never reuses deleted row IDs."""
        row = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE type='table' AND name='resource'")
        ).fetchone()
        if row is None or not row[0] or "AUTOINCREMENT" in row[0].upper():
            return

        dup_count = conn.execute(
            text("SELECT COUNT(*) - COUNT(DISTINCT rid) FROM resource WHERE rid IS NOT NULL")
        ).scalar()
        unique_clause = ", UNIQUE (rid)" if not dup_count else ""

        cols = (
            "id, rid, rname, create_time, access_time, rpath, "
            "rtype, fpath, last_modified_time, etag, expires"
        )
        conn.execute(
            text(
                f"""
                CREATE TABLE resource_new (
                    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                    rid TEXT,
                    rname TEXT,
                    create_time DATETIME DEFAULT (CURRENT_TIMESTAMP),
                    access_time DATETIME DEFAULT (CURRENT_TIMESTAMP),
                    rpath TEXT,
                    rtype TEXT,
                    fpath TEXT,
                    last_modified_time DATETIME,
                    etag TEXT,
                    expires DATETIME{unique_clause}
                )
                """
            )
        )
        conn.execute(text(f"INSERT INTO resource_new ({cols}) SELECT {cols} FROM resource"))
        conn.execute(text("DROP TABLE resource"))
        conn.execute(text("ALTER TABLE resource_new RENAME TO resource"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_resource_id ON resource (id)"))
        conn.commit()

    def _resolve_rpath(self, rpath: str, rtype: str | None) -> Path:
        """Resolve a stored resource path against cache_dir when relative."""
        path = Path(rpath)
        if rtype in ("relative", "web") and not path.is_absolute():
            return self.config.cache_dir / path

        return path

    def _get_detached_resource(self, session: Session, obj: Resource | Metadata) -> dict | None:
        """Get a detached copy of a resource."""
        if obj is None:
            return None
        session.refresh(obj)
        session.expunge(obj)
        obj_dict = obj.to_dict()

        if isinstance(obj, Resource) and obj_dict["rtype"] in ("relative", "web"):
            obj_dict["rpath"] = str(self._resolve_rpath(obj_dict["rpath"], obj_dict["rtype"]))

        return obj_dict

    def __enter__(self) -> "BiocFileCache":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        """Clean up resources."""
        self.engine.dispose()

    @contextmanager
    def get_session(self) -> Iterator[Session]:
        """Provide database session with automatic cleanup."""
        session = self.SessionLocal()
        try:
            yield session
            session.commit()
        except:
            session.rollback()
            raise
        finally:
            session.close()

    #########################
    ######>> cleanup <<######
    #########################

    # def _validate_rname(self, rname: str) -> None:
    #     """Validate resource name format."""
    #     if not validate_rname(rname, self.config.rname_pattern):
    #         raise Exception(f"Resource name '{rname}' doesn't match pattern " f"'{self.config.rname_pattern}'")

    def _should_cleanup(self) -> bool:
        """Check if cache cleanup should be performed.

        Returns:
            True if `cleanup_interval` is set and time since last cleanup exceeds it.
        """
        if self.config.cleanup_interval is None:
            return False

        return _now() - self._last_cleanup > self.config.cleanup_interval

    def cleanup(self) -> int:
        """Remove expired resources from the cache.

        Returns:
            Number of resources removed.

        Note:
            - Runs whenever called explicitly, even if `cleanup_interval` is None.
            - Only removes resources with non-None expiration dates.
        """
        removed = 0
        now = _now()
        with self.get_session() as session:
            # Only query resources that have expiration dates
            expired = (
                session.query(Resource)
                .filter(
                    Resource.expires.isnot(None),  # Only check resources with expiration
                    Resource.expires < now,
                )
                .all()
            )

            for resource in expired:
                try:
                    self._resolve_rpath(resource.rpath, resource.rtype).unlink(missing_ok=True)
                    session.delete(resource)
                    removed += 1
                except Exception as e:
                    logger.error(f"Failed to remove expired resource: {resource.rname}", exc_info=e)

            session.commit()

        self._last_cleanup = now
        return removed

    ###############################
    ######>> get resources <<######
    ###############################

    def get(
        self,
        rname: str | None = None,
        rid: str | None = None,
        wait: bool = True,
        timeout: float = 30,
        update_access_time: bool = True,
    ) -> dict | None:
        """Get resource by name or id from cache.

        Args:
            rname:
                Name to identify the resource in cache.

            rid:
                Resource id to search by.

            wait:
                Whether to wait for the cached file to exist on disk.
                If False, returns the registered record immediately even if
                the file is missing. Defaults to True.

            timeout:
                Maximum seconds to wait when `wait=True`. Defaults to 30.

            update_access_time:
                Whether to update `access_time` in the database when the
                cached file exists. Set to False for read-only lookups.
                Defaults to True.

        """
        if rname is None and rid is None:
            raise ValueError("either 'rname' or 'rid' must be provided.")

        with self.get_session() as session:
            if rid is not None:
                resource = session.query(Resource).filter(Resource.rid == rid).first()
            else:
                resource = session.query(Resource).filter(Resource.rname == rname).first()

            if resource is not None:
                resolved_path = self._resolve_rpath(resource.rpath, resource.rtype)
                if wait:
                    start = time()
                    while not resolved_path.exists():
                        if time() - start >= timeout:
                            identifier = rid if rid is not None else rname
                            raise TimeoutError(
                                f"For resource: '{identifier}' the rpath does not exist after {timeout} seconds."
                            )
                        sleep(0.1)

                if update_access_time and resolved_path.exists():
                    resource.access_time = _now()
                    session.commit()

                return self._get_detached_resource(session, resource)

        return None

    def _add_to_session(
        self,
        session: Session,
        rname: str,
        fpath: str | Path,
        rtype: Literal["local", "web", "relative"] = "relative",
        action: Literal["copy", "move", "asis"] = "copy",
        expires: datetime | None = None,
        download: bool = True,
        ext: bool = True,
    ) -> tuple[Resource, Path | None]:
        """Insert a resource record and store its file within an active session."""
        if session.query(Resource).filter(Resource.rname == rname).first() is not None:
            raise FileExistsError(f"Resource '{rname}' already exists")

        fpath_val = Path(fpath) if rtype != "web" else fpath
        tmp_dir: Path | None = None

        if rtype == "web":
            outpath = download_web_file(str(fpath_val), None, download)
            tmp_dir = outpath.parent
            action = "copy"
        else:
            outpath = Path(fpath_val)

        if action == "asis":
            if rtype != "local":
                logger.warning("If action='asis', rtype must be 'local'.")
            rtype = "local"
        elif rtype == "local":
            rtype = "relative"

        uuid_str = generate_uuid()
        rpath = f"{uuid_str}_{outpath.name if ext else outpath.stem}" if action != "asis" else str(fpath_val)

        resource = Resource(
            rid=None,
            rname=rname,
            rpath=str(rpath),
            rtype=rtype,
            fpath=str(fpath_val),
            expires=_normalize_datetime(expires),
        )

        copied_target: Path | None = None
        try:
            session.add(resource)
            session.flush()
            resource.rid = generate_id(resource.id)

            target_path = self._resolve_rpath(resource.rpath, resource.rtype)
            copy_or_move(outpath, target_path, rname, action, False)
            if action != "asis":
                copied_target = target_path

            resource.etag = calculate_file_hash(target_path, self.config.hash_algorithm)

            return resource, copied_target
        except Exception:
            if copied_target is not None and copied_target.exists():
                copied_target.unlink(missing_ok=True)

            raise
        finally:
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)

    def add(
        self,
        rname: str,
        fpath: str | Path,
        rtype: Literal["local", "web", "relative"] = "relative",
        action: Literal["copy", "move", "asis"] = "copy",
        expires: datetime | None = None,
        download: bool = True,
        ext: bool = True,
    ) -> dict:
        """Add a resource to the cache.

        Args:
            rname:
                Name to identify the resource in cache.

            fpath:
                Path to the source file.

            rtype:
                Type of resource.
                One of ``local``, ``web``, or ``relative``.
                Defaults to ``relative``.

            action:
                How to handle the file ("copy", "move", or "asis").
                Defaults to ``copy``.

            download:
                Whether to download the resource.
                Only used if 'rtype' is "web".

            expires:
                Optional expiration datetime.
                If None, resource never expires.

            ext:
                Whether to use filepath extension when storing in cache.
                Defaults to `True`.

        Returns:
            The `Resource` object added to the cache as dictionary.
        """
        with self.get_session() as session:
            try:
                resource, _ = self._add_to_session(
                    session=session,
                    rname=rname,
                    fpath=fpath,
                    rtype=rtype,
                    action=action,
                    expires=expires,
                    download=download,
                    ext=ext,
                )
                session.commit()

                return self._get_detached_resource(session, resource)
            except FileExistsError:
                session.rollback()
                raise
            except Exception as e:
                session.rollback()
                raise Exception("Failed to add resource") from e

    def add_batch(self, resources: list[dict[str, Any]]) -> BiocFrame:
        """Add multiple resources in a single transaction.

        Args:
            resources:
                List of resources to add.
        """
        added_resources: list[Resource] = []
        copied_targets: list[Path] = []
        with self.get_session() as session:
            try:
                for resource_info in resources:
                    resource, copied_target = self._add_to_session(session=session, **resource_info)
                    added_resources.append(resource)
                    if copied_target is not None:
                        copied_targets.append(copied_target)

                session.commit()

                return BiocFrame(
                    convert_to_columnar([self._get_detached_resource(session, r) for r in added_resources])
                )
            except Exception as e:
                logger.error("Failed to add batch of resources", exc_info=e)
                session.rollback()

                for target in copied_targets:
                    target.unlink(missing_ok=True)

                raise

    def update(
        self,
        rname: str | None = None,
        fpath: str | Path = None,
        action: Literal["copy", "move", "asis"] = "copy",
        rid: str | None = None,
    ) -> dict:
        """Update an existing resource.

        Args:
            rname:
                Name to identify the resource in cache.

            fpath:
                Path to the new source file.

            action:
                Either ``copy``, ``move`` or ``asis``.
                Defaults to ``copy``.

            rid:
                Optional resource id to identify the resource.

        Returns:
            Updated `Resource` object as dictionary.

        """
        if rname is None and rid is None:
            raise ValueError("either 'rname' or 'rid' must be provided.")

        if fpath is None:
            raise ValueError("'fpath' must be provided.")

        fpath = Path(fpath)
        if not fpath.exists():
            raise FileNotFoundError(f"File '{fpath}' does not exist")

        with self.get_session() as session:
            if rid is not None:
                resource = session.query(Resource).filter(Resource.rid == rid).first()
            else:
                resource = session.query(Resource).filter(Resource.rname == rname).first()

            if resource is None:
                if rname is None:
                    raise KeyError(f"Resource with rid '{rid}' not found")
                return self.add(rname=rname, fpath=fpath, action=action)

            try:
                if action == "asis":
                    resource.rpath = str(fpath)
                    resource.rtype = "local"
                    target_path = fpath
                else:
                    if resource.rtype == "local":
                        resource.rtype = "relative"
                        resource.rpath = f"{generate_uuid()}_{fpath.name}"

                    target_path = self._resolve_rpath(resource.rpath, resource.rtype)
                    copy_or_move(fpath, target_path, resource.rname, action, False)

                resource.fpath = str(fpath)
                resource.last_modified_time = _now()
                resource.etag = calculate_file_hash(target_path, self.config.hash_algorithm)

                session.commit()

                return self._get_detached_resource(session, resource)

            except Exception as e:
                session.rollback()

                raise Exception("Failed to update resource") from e

    def remove(self, rname: str | None = None, rid: str | None = None) -> None:
        """Remove a resource from cache by name or id.

        Removes both the cached file and its database entry.

        Args:
            rname:
                Name to identify the resource in cache.

            rid:
                Resource id to identify the resource in cache.

        Raises:
            Exception: If resource removal fails
        """
        if rname is None and rid is None:
            raise ValueError("either 'rname' or 'rid' must be provided.")

        with self.get_session() as session:
            if rid is not None:
                resource = session.query(Resource).filter(Resource.rid == rid).first()
            else:
                resource = session.query(Resource).filter(Resource.rname == rname).first()

            if resource is not None:
                try:
                    # Try to remove the file first
                    rpath = self._resolve_rpath(resource.rpath, resource.rtype)
                    if rpath.exists():
                        rpath.unlink()

                    # Then remove from database
                    session.delete(resource)
                    session.commit()

                except Exception as e:
                    session.rollback()
                    identifier = rid if rid is not None else rname
                    raise Exception(f"Failed to remove resource '{identifier}'") from e

    def list_resources(self, rtype: str | None = None, expired: bool | None = None) -> BiocFrame:
        """List resources in the cache with optional filtering.

        Args:

            rtype:
                Filter resources by type.

            expired:
                Filter by expiration status
                    True: only expired resources
                    False: only non-expired resources
                    None: all resources
                Note: Resources with no expiration are always considered non-expired.

        Returns:
            List of Resource objects matching the filters.
        """
        with self.get_session() as session:
            query = session.query(Resource)

            if rtype:
                query = query.filter(Resource.rtype == rtype)
            if expired is not None:
                now = _now()
                if expired:
                    query = query.filter(
                        Resource.expires.isnot(None),  # Only check resources with expiration
                        Resource.expires < now,
                    )
                else:
                    query = query.filter(
                        (Resource.expires.is_(None))  # Never expires
                        | (Resource.expires > now)  # Not yet expired
                    )

            resources = query.all()
            return BiocFrame(convert_to_columnar([self._get_detached_resource(session, r) for r in resources]))

    def validate_resource(self, resource: Resource | dict) -> bool:
        """Validate resource integrity.

        Args:
            resource:
                Resource ORM object or dictionary to validate.

        Returns:
            True if resource is valid, False otherwise.
        """
        if isinstance(resource, dict):
            etag = resource.get("etag")
            rpath = resource.get("rpath")
            rtype = resource.get("rtype")
            rname = resource.get("rname")
        else:
            etag = resource.etag
            rpath = resource.rpath
            rtype = resource.rtype
            rname = resource.rname

        if not etag:
            return True  # No validation if no checksum

        try:
            resolved_path = self._resolve_rpath(rpath, rtype)
            current_hash = calculate_file_hash(resolved_path, self.config.hash_algorithm)

            return current_hash == etag
        except Exception as e:
            logger.error(f"Failed to validate resource: {rname}", exc_info=e)
            return False

    # def export_metadata(self, path: Path) -> None:
    #     """Export cache metadata to JSON file."""
    #     data = {
    #         "resources": [
    #             {
    #                 "rname": r.rname,
    #                 "rtype": r.rtype,
    #                 "expires": r.expires.isoformat() if r.expires else None,
    #                 "etag": r.etag,
    #             }
    #             for r in self.list_resources()
    #         ],
    #         "export_time": datetime.now().isoformat(),
    #     }

    #     with open(path, "w") as f:
    #         json.dump(data, f, indent=2)

    # def import_metadata(self, path: Path) -> None:
    #     """Import cache metadata from JSON file."""
    #     with open(path) as f:
    #         data = json.load(f)

    #     with self.get_session() as session:
    #         for resource_data in data["resources"]:
    #             resource = self._get(session, resource_data["rname"])
    #             if resource:
    #                 resource.expires = (
    #                     datetime.fromisoformat(resource_data["expires"]) if resource_data["expires"] else None
    #                 )
    #                 session.merge(resource)
    #         session.commit()

    def verify_cache(self) -> tuple[int, int]:
        """Verify integrity of all cached resources.

        Returns:
            Tuple of (valid_count, invalid_count).
        """
        valid = invalid = 0
        with self.get_session() as session:
            for resource in session.query(Resource).all():
                if self.validate_resource(resource):
                    valid += 1
                else:
                    invalid += 1

        return valid, invalid

    def search(self, query: str, field: str = "rname", exact: bool = False) -> BiocFrame:
        """Search for resources by field value.

        Args:
            query:
                Search string.

            field:
                Resource field to search ("rname", "rtype", etc.).

            exact:
                Whether to require exact match.

        Returns:
            BiocFrame of matching resources.
        """
        if field not in Resource.__table__.columns:
            raise ValueError(f"Invalid search field: '{field}'")

        column = getattr(Resource, field)
        with self.get_session() as session:
            if exact:
                resources = session.query(Resource).filter(column == query).all()
            else:
                resources = session.query(Resource).filter(column.ilike(f"%{query}%")).all()

            return BiocFrame(convert_to_columnar([self._get_detached_resource(session, r) for r in resources]))

    def get_stats(self) -> dict[str, Any]:
        """Get statistics about the cache."""
        with self.get_session() as session:
            total = session.query(Resource).count()
            expired = (
                session.query(Resource)
                .filter(
                    Resource.expires.isnot(None),  # Only check resources with expiration
                    Resource.expires < _now(),
                )
                .count()
            )
            types = dict(session.query(Resource.rtype, func.count(Resource.id)).group_by(Resource.rtype).all())

            return {
                "total_resources": total,
                "expired_resources": expired,
                "resource_types": types,
                "last_cleanup": self._last_cleanup.isoformat(),
                "cleanup_enabled": self.config.cleanup_interval is not None,
            }

    def purge(self, force: bool = False) -> bool:
        """Remove all resources from cache and reset database.

        Args:
            force:
                If True, skip validation and remove all files
                even if database operations fail.

        Returns:
            True if purge was successful, False otherwise.

        Raises:
            Exception: If purge fails and force=False.
        """
        try:
            with self.get_session() as session:
                resources = session.query(Resource).all()
                session.query(Resource).delete()

                for resource in resources:
                    try:
                        self._resolve_rpath(resource.rpath, resource.rtype).unlink(missing_ok=True)
                    except Exception as e:
                        if not force:
                            session.rollback()
                            raise Exception(f"Failed to remove file for resource '{resource.rname}'") from e
                        logger.warning(f"Failed to remove file for resource '{resource.rname}': {e}")

                session.commit()

            if force:
                for file in self.config.cache_dir.iterdir():
                    if file.name != "BiocFileCache.sqlite":
                        try:
                            if file.is_file():
                                file.unlink()
                            elif file.is_dir():
                                file.rmdir()
                        except Exception as e:
                            logger.warning(f"Failed to remove {file}: {e}")

            self._last_cleanup = _now()
            return True

        except Exception as e:
            if not force:
                raise Exception("Failed to purge cache") from e

            logger.error("Database cleanup failed, forcing file removal", exc_info=e)
            for file in self.config.cache_dir.iterdir():
                if file.name != "BiocFileCache.sqlite":
                    try:
                        if file.is_file():
                            file.unlink()
                        elif file.is_dir():
                            file.rmdir()
                    except Exception as file_e:
                        logger.warning(f"Failed to remove {file}: {file_e}")

            return False

    def __len__(self):
        with self.get_session() as session:
            return session.query(Resource).count()

    def check_metadata_key(self, key: str) -> bool:
        """Check if a key exists in the metadata table.

        Args:
            key:
                Key to search.

        Returns:
            True if the key exists, else False.
        """
        with self.get_session() as session:
            return session.query(Metadata).filter(Metadata.key == key).count() != 0

    def get_metadata(self, key: str):
        """Add a new metadata key"""
        with self.get_session() as session:
            meta = session.query(Metadata).filter(Metadata.key == key).first()
            if meta is not None:
                return self._get_detached_resource(session, meta)

        return None

    def add_metadata(self, key: str, value: str):
        """Add a new metadata key"""
        exists = self.get_metadata(key=key)

        if exists is None:
            meta = Metadata(key=key, value=value)

            with self.get_session() as session:
                try:
                    session.add(meta)
                    session.commit()
                    return self._get_detached_resource(session, meta)
                except Exception as e:
                    session.delete(meta)
                    session.commit()
                    raise Exception("Failed to add metadata", str(e)) from e
        else:
            raise Exception(f"'key'={key} already exists in metadata.")

    def remove_metadata(self, key: str) -> None:
        """Remove a metadata key."""
        with self.get_session() as session:
            meta = session.query(Metadata).filter(Metadata.key == key).first()

            if meta is not None:
                try:
                    session.delete(meta)
                    session.commit()

                except Exception as e:
                    session.rollback()
                    raise Exception(f"Failed to remove key '{key}'") from e
