# Best Practices

1. Use context managers for automatic database cleanup:
```python
from pybiocfilecache import BiocFileCache

with BiocFileCache("cache_directory") as cache:
    cache.add("myfile", "path/to/file.txt")
```

2. Look up resources by `rname` or `rid`, and use `wait=False` to inspect missing files without waiting:
```python
# Standard lookup (waits up to 30s if a file copy is in progress)
rec = cache.get("myfile")

# Immediate lookup when checking or repairing a missing cached file
rec = cache.get(rid="BFC1", wait=False)
```

3. Search, update, and remove resources by `rname` or `rid` (especially useful when sharing a cache with R `BiocFileCache`):
```python
matches = cache.search("myfile", field="rname", exact=False)
cache.update(rid="BFC1", fpath="path/to/new_file.txt")
cache.remove(rid="BFC1")
```

4. Set expiration dates for temporary files:
```python
from datetime import datetime, timedelta, timezone

cache.add(
    "temp.txt",
    "temp.txt",
    expires=datetime.now(timezone.utc) + timedelta(hours=1),
)
```

5. Regular maintenance and integrity checks:
```python
# Remove expired resources
cache.cleanup()

# Verify checksums of cached files
valid, invalid = cache.verify_cache()

# Monitor cache statistics
stats = cache.get_stats()
print(stats["total_resources"], stats["expired_resources"])
```
