#!/usr/bin/env python3
"""Refresh the public catalogue without changing any private restaurant data."""
import argparse
import fcntl
import json
from datetime import date, datetime
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import osmium

SOURCE = "https://download.geofabrik.de/europe/switzerland/switzerland-latest.osm.pbf"
MAX_BYTES = 1_500_000_000


def download(destination, prior):
    headers = {"User-Agent": "FastMeal-Swiss-Catalogue/1.0"}
    for key, field in (("If-None-Match", "etag"), ("If-Modified-Since", "modified")):
        if prior.get(field):
            headers[key] = prior[field]
    for attempt in range(3):
        try:
            with urlopen(Request(SOURCE, headers=headers), timeout=60) as response:
                final = urlparse(response.url)
                if final.scheme != "https" or final.hostname != "download.geofabrik.de":
                    raise RuntimeError("Unerwartete Downloadquelle")
                size = 0
                with destination.open("wb") as target:
                    while chunk := response.read(1 << 20):
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise RuntimeError("Quellenarchiv überschreitet das Grössenlimit")
                        target.write(chunk)
                if not size or response.headers.get("Content-Length") not in (None, str(size)):
                    raise RuntimeError("Unvollständiges Quellenarchiv")
                return {"etag": response.headers.get("ETag"), "modified": response.headers.get("Last-Modified")}
        except HTTPError as error:
            if error.code == 304:
                return None
            if error.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
        except (URLError, TimeoutError, ConnectionError):
            if attempt == 2:
                raise
        time.sleep(3 * (attempt + 1))
    raise RuntimeError("Download fehlgeschlagen")


def snapshot(source):
    with osmium.io.Reader(str(source)) as reader:
        value = reader.header().get("osmosis_replication_timestamp")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def refresh(target, local_source, workspace):
    previous = json.loads(target.read_text(encoding="utf8"))
    source = local_source or workspace / "switzerland.osm.pbf"
    state = target.with_name(target.name + ".http-cache.json")
    metadata = {}
    if not local_source:
        prior = json.loads(state.read_text(encoding="utf8")) if state.is_file() else {}
        metadata = download(source, prior if prior.get("snapshot") == previous["snapshot"] else {})
        if metadata is None:
            print("Öffentliche Quelle unverändert (HTTP 304).")
            return
    source_time = snapshot(source)
    previous_time = datetime.fromisoformat(previous["snapshot"].replace("Z", "+00:00"))
    if source_time < previous_time:
        raise RuntimeError("Quellstand älter als der vorhandene Katalog")
    if source_time > previous_time:
        candidate = workspace / "catalogue.json"
        subprocess.run([sys.executable, str(Path(__file__).with_name("import-swiss-restaurants.py")),
                        str(source), str(candidate), "--import-date", date.today().isoformat(),
                        "--snapshot", source_time.isoformat(), "--compare", str(target)], check=True)
        data = json.loads(candidate.read_text(encoding="utf8"))
        if any(data["cantons"].get(code, 0) < count * 0.8 for code, count in previous["cantons"].items()):
            raise RuntimeError("Kantonsbestand um mehr als 20 Prozent gesunken. Importprüfung erforderlich.")
        candidate.replace(target)
        previous = data
        print(json.dumps(data["changes"], ensure_ascii=False))
    else:
        print("OSM-Quellstand bereits importiert.")
    if metadata:
        temporary = workspace / "http-cache.json"
        temporary.write_text(json.dumps({**metadata, "snapshot": previous["snapshot"]}) + "\n", encoding="utf8")
        temporary.replace(state)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("catalogue", type=Path)
    parser.add_argument("--local-pbf", type=Path, help="Use an already downloaded snapshot")
    args = parser.parse_args()
    target = args.catalogue.resolve()
    lock_path = target.with_name(target.name + ".refresh.lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(prefix=".catalogue-refresh-", dir=target.parent) as workspace:
            refresh(target, args.local_pbf, Path(workspace))


if __name__ == "__main__":
    main()
