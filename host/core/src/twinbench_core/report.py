"""Pure JUnit XML and standalone HTML text; the shell supplies all metadata."""

from decimal import Decimal
from html import escape
from math import isfinite
from xml.etree.ElementTree import Element, SubElement, tostring

from twinbench_core.scenario import NamedResult, ScenarioResult
from twinbench_core.timeline import Verdict


def _duration(elapsed_s: float) -> str:
    if type(elapsed_s) not in (int, float) or elapsed_s < 0 or (type(elapsed_s) is float and not isfinite(elapsed_s)):
        raise ValueError("elapsed_s: expected a finite nonnegative number")
    return format(Decimal(str(elapsed_s)), "f")


def _xml_text(text: str) -> str:
    # XML 1.0 cannot represent control characters, even as numeric entities.
    return "".join(
        char
        if char in "\t\n\r"
        or 0x20 <= ord(char) <= 0xD7FF
        or 0xE000 <= ord(char) <= 0xFFFD
        or 0x10000 <= ord(char) <= 0x10FFFF
        else "\ufffd"
        for char in text
    )


def _html_text(text: str) -> str:
    return escape(_xml_text(text))


def junit_report(
    results: tuple[ScenarioResult, ...],
    *,
    name: str = "TwinBench",
    hostname: str = "",
    timestamp: str = "",
    elapsed_s: float = 0.0,
) -> str:
    """One testcase per scenario, including errors that make CI inconclusive."""
    suite = Element(
        "testsuite",
        {
            "name": _xml_text(name),
            "tests": str(len(results)),
            "failures": str(sum(result.verdict == Verdict.FAIL for result in results)),
            "errors": str(sum(result.verdict == Verdict.INCONCLUSIVE for result in results)),
            "time": _duration(elapsed_s),
            "hostname": _xml_text(hostname),
        },
    )
    if timestamp:
        suite.set("timestamp", _xml_text(timestamp))
    for result in results:
        case = SubElement(suite, "testcase", {"name": _xml_text(result.name), "classname": _xml_text(name)})
        if result.verdict != Verdict.PASS:
            tag = "failure" if result.verdict == Verdict.FAIL else "error"
            detail = SubElement(case, tag, {"type": result.verdict.value, "message": _xml_text(result.reason)})
            detail.text = _xml_text(result.reason)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + tostring(suite, encoding="unicode")


def _rows(entries: tuple[NamedResult, ...]) -> str:
    return "".join(
        f"<tr><td>{_html_text(entry.name)}</td><td>{entry.result.verdict.value}</td>"
        f"<td>{entry.result.t_ns if entry.result.t_ns is not None else 'Unknown'}</td>"
        f"<td>{_html_text(entry.result.reason)}</td></tr>"
        for entry in entries
    )


def html_report(
    results: tuple[ScenarioResult, ...],
    *,
    name: str = "TwinBench",
    hostname: str = "",
    timestamp: str = "",
    elapsed_s: float = 0.0,
    configuration: str = "",
    recorded: bool = False,
) -> str:
    """Self-contained English report with target timestamps and escaped content."""
    duration = _duration(elapsed_s)
    sections: list[str] = []
    for result in results:
        sections.append(
            f"<section><h2>{_html_text(result.name)}: {result.verdict.value}</h2><p>{_html_text(result.reason)}</p>"
            + "".join(
                f"<h3>{label}</h3><table><thead><tr><th>Name</th><th>Verdict</th>"
                f"<th>Target t_ns</th><th>Reason</th></tr></thead><tbody>{_rows(entries)}</tbody></table>"
                for label, entries in (("Steps", result.steps), ("Checks", result.checks))
            )
            + "</section>"
        )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f"<title>{_html_text(name)}</title><style>body{{font:16px system-ui;margin:2rem;line-height:1.5}}"
        "table{border-collapse:collapse;width:100%}th,td{border:1px solid #aaa;padding:.5rem;text-align:left}"
        "section{margin-block:2rem}td{overflow-wrap:anywhere}</style></head><body>"
        f"<h1>{_html_text(name)}</h1><p>{'Recorded run' if recorded else 'Live run'} | Host: {_html_text(hostname)} | "
        f"Started: {_html_text(timestamp)} | Elapsed: {duration} s | Configuration: {_html_text(configuration)}</p>"
        + "".join(sections)
        + "</body></html>"
    )
