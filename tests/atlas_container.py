"""Run the built image as Atlas will, against a local PostgreSQL and a stand-in for the S3 buckets.

    uv run python tests/atlas_container.py <image> <postgresql-url>

The vault and the Anki collection are generated and large: nothing real is used.
"""

import hashlib
import json
import subprocess
import sys
import tempfile
import threading
import uuid
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

import psycopg

sys.path.insert(0, str(Path(__file__).parent))
from anki_collection import sample_collection  # noqa: E402

NOTES, CARDS, REVIEWS = 1000, 18_500, 265_000
MANIFEST = ".atlas-sync/manifest.json"


def vault_objects() -> dict[str, bytes]:
    files, objects = {}, {}
    for index in range(NOTES):
        text = (f"---\ntype: evergreen\ncreated: 2026-01-01\ndomain: ai\n---\n" + f"generated-note-text {index}\n" * 200
                + (f"- [ ] task {index} 🆔 gen{index:05d} 📅 2026-12-01\n" if index % 4 == 0 else ""))
        key, data = f"30_Resources/Evergreen/Generated {index:04d}.md", text.encode()
        objects[key] = data
        files[key] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "mtimeMs": 1_750_000_000_000 + index}
    objects[MANIFEST] = json.dumps({"version": 1, "updatedAt": datetime.now(UTC).isoformat(), "files": files}).encode()
    return objects


def collection_objects(folder: Path) -> dict[str, bytes]:
    path = sample_collection(folder / "collection.anki2")
    import sqlite3

    with sqlite3.connect(path) as db:
        # Copies of existing rows under new ids, up to the size of a real collection.
        for table, key, target in (("cards", "id", CARDS), ("revlog", "id", REVIEWS)):
            columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
            have = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            template = db.execute(f"SELECT * FROM {table} ORDER BY {key} LIMIT 1").fetchone()
            start = db.execute(f"SELECT max({key}) FROM {table}").fetchone()[0]
            db.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(columns))})",
                           [(start + offset, *template[1:]) for offset in range(1, target - have + 1)])
    data = path.read_bytes()
    return {"collection.anki2": data, MANIFEST: json.dumps({"version": 1, "key": "collection.anki2", "publishedAt": datetime.now(UTC).isoformat(),
                                                          "sha256": hashlib.sha256(data).hexdigest()}).encode()}


class S3(BaseHTTPRequestHandler):
    """Path-style GET and PUT of whole objects: all the jobs use."""

    buckets: dict[str, dict[str, bytes]] = {}
    protocol_version = "HTTP/1.1"

    def _target(self):
        bucket, _, key = unquote(urlsplit(self.path).path).lstrip("/").partition("/")
        return bucket, key

    def do_GET(self):
        bucket, key = self._target()
        data = self.buckets.get(bucket, {}).get(key)
        body = data if data is not None else b"<Error><Code>NoSuchKey</Code></Error>"
        self.send_response(200 if data is not None else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):
        bucket, key = self._target()
        self.buckets.setdefault(bucket, {})[key] = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(200)
        self.send_header("ETag", '"stand-in"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def main(image: str, server: str) -> None:
    name = f"episteme_job_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    database = urlunsplit(urlsplit(server)._replace(path=f"/{name}"))
    s3 = ThreadingHTTPServer(("127.0.0.1", 0), S3)
    threading.Thread(target=s3.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory() as folder:
            S3.buckets = {"vault": vault_objects(), "anki": collection_objects(Path(folder))}
        settings = {"DATABASE_URL": database, "S3_ENDPOINT": f"http://127.0.0.1:{s3.server_address[1]}", "AWS_REGION": "garage",
                    "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test-secret", "OBSIDIAN_VAULT_S3_BUCKET_VAULT": "vault",
                    "ANKI_COLLECTION_S3_BUCKET_COLLECTION": "anki", "ATLAS_SILVER_ANKI": "on", "DATA__MIGRATIONS": "auto"}

        def job(command: str) -> str:
            # As on Atlas: read-only root, numeric user, no capabilities, bounded /tmp, and the memory limit.
            run = subprocess.run(
                ["podman", "run", "--rm", "--network=host", "--read-only", "--cap-drop=ALL", "--security-opt", "no-new-privileges",
                 "--tmpfs", "/tmp:rw,size=256m,mode=1777", "--memory", "768m", "--user", "10001",
                 *[part for key, value in settings.items() for part in ("-e", f"{key}={value}")],
                 "--entrypoint", "python", image, "-c",
                 "import sys,resource; from episteme.cli.atlas import main; code=main([sys.argv[1]]); "
                 "print(f'peak memory {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss//1024} MiB'); sys.exit(code)", command],
                capture_output=True, text=True, timeout=500)
            output = run.stdout + run.stderr
            assert run.returncode == 0, output[-3000:]
            assert "test-secret" not in output and "generated-note-text" not in output and "Episteme_Test1" not in output
            for line in output.splitlines():
                if "episteme.cli.atlas" in line or line.startswith("peak memory"):
                    print(f"  [{command}] {line.split('episteme.cli.atlas ')[-1]}")
            return output

        job("sync")
        second = job("sync")
        assert "sync: 0 record(s) changed" in second, "a fresh download must not look like a change"
        with psycopg.connect(database) as db:
            counts = db.execute("SELECT (SELECT count(*) FROM silver.dim_note WHERE is_current AND NOT is_deleted AND note_sk > 0), "
                                "(SELECT count(*) FROM silver.dim_card WHERE is_current AND NOT is_deleted AND card_sk > 0), "
                                "(SELECT count(*) FROM gold.anki_answers_daily)").fetchone()
        print("silver notes, cards, gold answer days:", counts)
        assert counts[:2] == (NOTES, CARDS) and counts[2] > 0
        print("Atlas image sync/non-root/read-only checks passed")
    finally:
        s3.shutdown()
        with psycopg.connect(server, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


if __name__ == "__main__":
    main(*sys.argv[1:])
