import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory


PART_SIZE = 4 * 1024 * 1024


def curl(url, destination, *options):
    return subprocess.check_output(
        [
            "curl", "--http1.1", "--fail", "--location", "--silent", "--show-error",
            "--connect-timeout", "15", "--max-time", "75", "--retry", "3",
            "--retry-delay", "2", "--retry-max-time", "180", "--retry-all-errors",
            "--output", str(destination), "--write-out", "%{http_code}", *options, url,
        ],
        text=True,
    ).strip()


def download(url, destination):
    with TemporaryDirectory(dir=destination.parent) as temporary:
        work = Path(temporary)
        headers = work / "headers"
        try:
            status = curl(url, work / "probe", "--range", "0-0", "--max-filesize", "1", "--dump-header", str(headers))
        except subprocess.CalledProcessError as error:
            if error.returncode != 63:
                raise
            status = "200"
        if status != "206":
            curl(url, destination)
            return

        response = headers.read_text(encoding="latin-1")
        match = re.search(r"^Content-Range: bytes 0-0/(\d+)\s*$", response, re.I | re.M)
        if not match:
            raise ValueError(f"Invalid range response from {url}")
        length = int(match[1])
        etag = re.search(r'^ETag:\s*("[^"]+")', response, re.I | re.M)
        conditional = ("--header", f"If-Range: {etag[1]}") if etag else ()
        print(f"Downloading {length} bytes in chunks from {url}", flush=True)

        def fetch(start):
            end = min(start + PART_SIZE, length) - 1
            path = work / str(start)
            size = end - start + 1
            response_code = curl(
                url, path, "--range", f"{start}-{end}", "--max-filesize", str(size), *conditional,
            )
            if response_code != "206" or path.stat().st_size != size:
                raise ValueError(f"Incomplete byte range {start}-{end} from {url}")
            return path

        with ThreadPoolExecutor(max_workers=8) as workers, destination.open("wb") as output:
            for path in workers.map(fetch, range(0, length, PART_SIZE)):
                with path.open("rb") as part:
                    shutil.copyfileobj(part, output)
                path.unlink()


if __name__ == "__main__":
    download(sys.argv[1], Path(sys.argv[2]))
