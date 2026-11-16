"""Local page routes and pinned third-party assets, without a browser."""

import asyncio
import hashlib
import re
from html.parser import HTMLParser
from pathlib import Path

from twinbench.web import STATIC_ROOT

from .test_board import running_board

VENDOR = STATIC_ROOT / "vendor" / "@wokwi" / "elements" / "1.9.2"
PINNED = {
    "wokwi-elements.bundle.js": "5456c45ed60664c907fe6facda8963a73c3a4035d25c5a6ef905a27d7ee2fa22",
    "LICENSE": "9948dffaaefc5cfebbbcfae4cead4f9ec94d0dfec73b89671d07fb98448defe2",
    "LICENSE-lit.txt": "34153497f53ca604322c531b4429909e45bd4355d311fee4a14517afcdde7214",
}


def test_data_device_is_reserved_for_device_cards():
    class CardAttributes(HTMLParser):
        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            if "data-device" in attributes:
                assert tag == "article" and "device" in (attributes.get("class") or "").split()

    writers = []
    assignment = re.compile(r"""([\w.]+)\s*\.\s*dataset\s*(?:\.\s*device\b|\[\s*['"]device['"]\s*\])\s*=(?!=)""")
    for path in sorted(STATIC_ROOT.rglob("*")):
        relative = path.relative_to(STATIC_ROOT)
        if "vendor" in relative.parts or path.suffix not in (".js", ".html"):
            continue
        source = path.read_text()
        if path.suffix == ".html":
            parser = CardAttributes()
            parser.feed(source)
            parser.close()
        else:
            writers.extend((relative.as_posix(), match.group(1)) for match in assignment.finditer(source))
            assert not re.search(r"""\.\s*setAttribute\s*\(\s*['"]data-device['"]""", source), relative
    # A shared card selector must never also match an analyzer row.
    assert writers == [("devices.js", "this.element")], writers
    assert re.search(
        r"""this\.element\s*=\s*node\(\s*['"]article['"]\s*,\s*['"]device['"]\s*\)""",
        (STATIC_ROOT / "devices.js").read_text(),
    )


async def get(port, path):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode())
        await writer.drain()
        response = await reader.read()
        return response.split(b"\r\n\r\n", 1)
    finally:
        writer.close()
        await writer.wait_closed()


def test_vendor_checksums_and_notices():
    checksums = dict(line.split()[::-1] for line in (VENDOR / "SHA256SUMS").read_text().splitlines())
    assert set(checksums) == set(PINNED)
    for name, digest in checksums.items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == digest, name
    assert {name: checksums[name] for name in PINNED} == PINNED
    notice = (Path(__file__).resolve().parents[3] / "NOTICE").read_text()
    assert all(
        text in notice
        for text in (
            "@wokwi/elements 1.9.2",
            "Copyright 2020 Uri Shaked",
            PINNED["wokwi-elements.bundle.js"],
            "https://registry.npmjs.org/@wokwi/elements/-/elements-1.9.2.tgz",
            "lit-element 4.2.1",
            "lit-html 3.3.1",
            "@lit/reactive-element 2.1.1",
            "BSD-3-Clause",
        )
    )
    license_text = (VENDOR / "LICENSE-lit.txt").read_text()
    assert "Copyright Google LLC" in license_text and "Neither the name" in license_text
    assert "THIS SOFTWARE IS PROVIDED" in license_text


def test_page_and_all_local_assets_are_served_over_http(bench_path):
    async def scenario():
        async with running_board(bench_path) as (_, port):
            for path, mime, filename in (
                ("/", "text/html", "index.html"),
                ("/board.css", "text/css", "board.css"),
                ("/board.js", "javascript", "board.js"),
                ("/devices.js", "javascript", "devices.js"),
                ("/analyzer.js", "javascript", "analyzer.js"),
                ("/static-mark.svg", "image/svg+xml", "static-mark.svg"),
                *(
                    (
                        "/vendor/@wokwi/elements/1.9.2/" + name,
                        "javascript"
                        if name.endswith(".js")
                        else "text/plain"
                        if name.endswith(".txt")
                        else "application/octet-stream",
                        "vendor/@wokwi/elements/1.9.2/" + name,
                    )
                    for name in (*PINNED, "SHA256SUMS")
                ),
            ):
                headers, body = await get(port, path)
                assert headers.startswith(b"HTTP/1.1 200"), path
                assert mime.encode() in headers.lower(), path
                assert body == (STATIC_ROOT / filename).read_bytes()
            for path in ("/missing.js", "/%2e%2e/%2e%2e/sim/pyproject.toml"):
                headers, _ = await get(port, path)
                assert headers.startswith(b"HTTP/1.1 404"), path
            headers, body = await get(port, "/api/snapshot")
            assert headers.startswith(b"HTTP/1.1 200") and b'"devices"' in body

    asyncio.run(scenario())
