"""Bound delivery, including DNS resolution, to an owned short-lived process."""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from .adapter import MAX_TURN, PACKAGE, package_version

REQUEST_TIMEOUT = 5


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def deliver(endpoint: str, key: str, payload: bytes) -> tuple[int, str]:
    header = json.dumps({"endpoint": endpoint, "key": key, "parent": os.getpid()}).encode() + b"\n"
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-m", "traceroot_cursor.transport"],
            input=header + payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=REQUEST_TIMEOUT,
            check=False,
        )
        receipt = json.loads(result.stdout) if result.returncode == 0 else {}
        code, retry_after = receipt.get("status", 0), receipt.get("retry_after", "")
        if type(code) is int and isinstance(retry_after, str):
            return code, retry_after
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        pass
    return 0, ""


def main() -> None:
    try:
        header = json.loads(sys.stdin.buffer.readline(65536))
        payload = sys.stdin.buffer.read(MAX_TURN + 1)
        if len(payload) > MAX_TURN:
            return
        parent = header["parent"]
        deadline = time.monotonic() + REQUEST_TIMEOUT

        def watch_parent() -> None:
            while os.getppid() == parent and time.monotonic() < deadline:
                time.sleep(0.05)
            os._exit(1)

        threading.Thread(target=watch_parent, daemon=True).start()
        if os.getppid() != parent:
            return
        request = urllib.request.Request(
            header["endpoint"],
            data=payload,
            headers={
                "Authorization": "Bearer " + header["key"],
                "Content-Type": "application/x-protobuf",
                "x-traceroot-sdk-name": PACKAGE,
                "x-traceroot-sdk-version": package_version(),
            },
        )
        status, retry_after = 0, ""
        try:
            with urllib.request.build_opener(NoRedirect()).open(
                request, timeout=REQUEST_TIMEOUT
            ) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            status, retry_after = error.code, error.headers.get("Retry-After", "")[:128]
        except OSError:
            pass
        print(json.dumps({"status": status, "retry_after": retry_after}))
    except (OSError, ValueError, TypeError, KeyError):
        return


if __name__ == "__main__":
    main()
