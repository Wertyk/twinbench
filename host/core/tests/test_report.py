"""CI semantics, valid XML, escaped content and standalone English HTML."""

from dataclasses import replace
from html import escape
from html.parser import HTMLParser
from xml.etree.ElementTree import fromstring

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.report import html_report, junit_report
from twinbench_core.scenario import NamedResult, ScenarioResult
from twinbench_core.timeline import CheckResult, Verdict

SPECIAL = "<sensor name=\"x\" & value='y'>"


def result(verdict=Verdict.PASS, text=SPECIAL):
    named = NamedResult(text, CheckResult(verdict, text, 123))
    return ScenarioResult(text, verdict, text, 123, (named,), (named,))


def test_junit_multiple_scenarios_counts_and_inconclusive_is_error():
    results = tuple(result(verdict) for verdict in Verdict)
    xml = junit_report(results, name=SPECIAL, hostname=SPECIAL, timestamp="2026-11-14T10:00:00", elapsed_s=1.25)
    suite = fromstring(xml)
    assert suite.tag == "testsuite"
    assert suite.attrib == {
        "name": SPECIAL,
        "hostname": SPECIAL,
        "tests": "3",
        "failures": "1",
        "errors": "1",
        "time": "1.25",
        "timestamp": "2026-11-14T10:00:00",
    }
    cases = suite.findall("testcase")
    assert len(cases) == 3 and len(cases[0]) == 0
    assert cases[1][0].tag == "failure"
    assert cases[2][0].tag == "error" and cases[2][0].get("type") == "INCONCLUSIVE"
    assert suite.findall(".//skipped") == []
    assert all(case.get("name") == SPECIAL for case in cases)
    for case in cases[1:]:
        assert case[0].get("message") == SPECIAL and case[0].text == SPECIAL
    assert "&lt;sensor" in xml and "&amp;" in xml and "&quot;" in xml


def test_html_contains_english_steps_checks_timestamps_and_escaped_text_only():
    output = html_report(
        (result(Verdict.INCONCLUSIVE),),
        name=SPECIAL,
        hostname=SPECIAL,
        timestamp=SPECIAL,
        elapsed_s=2,
        configuration=SPECIAL,
        recorded=True,
    )
    assert '<html lang="en">' in output
    assert "Recorded run" in output and "Live run" not in output
    assert "Steps" in output and "Checks" in output and "Target t_ns" in output
    assert "123" in output and "INCONCLUSIVE" in output
    assert SPECIAL not in output and escape(SPECIAL) in output
    assert "&lt;" in output and "&amp;" in output and "&quot;" in output and "&#x27;" in output

    class Resources(HTMLParser):
        def handle_starttag(self, tag, attrs):
            assert tag not in {"script", "link", "iframe", "img"}
            assert not ({"src", "href"} & dict(attrs).keys())

    Resources().feed(output)
    assert "Live run" in html_report((result(),))
    assert "Unknown" in html_report(
        (replace(result(), steps=(NamedResult("step", CheckResult(Verdict.INCONCLUSIVE, "No target")),)),)
    )


def test_empty_report_counts_and_xml_control_character_sanitization():
    suite = fromstring(junit_report(()))
    assert suite.get("tests") == suite.get("failures") == suite.get("errors") == "0"
    assert len(suite) == 0
    suite = fromstring(junit_report((result(Verdict.FAIL, "bad\x00\ud800"),)))
    assert suite[0].get("name") == "bad\ufffd\ufffd"


@pytest.mark.parametrize("elapsed", [-1, True, float("nan"), float("inf")])
def test_invalid_elapsed_time_is_rejected(elapsed):
    for renderer in (junit_report, html_report):
        with pytest.raises(ValueError, match="elapsed_s"):
            renderer((), elapsed_s=elapsed)


@given(
    text=st.text(alphabet=st.characters(blacklist_categories=("Cc", "Cs"), blacklist_characters="\ufffe\uffff")),
    verdict=st.sampled_from(list(Verdict)),
)
def test_xml_round_trip_property(text, verdict):
    suite = fromstring(junit_report((result(verdict, text),), name=text, hostname=text))
    assert suite.get("name") == text and suite[0].get("name") == text
    if verdict == Verdict.PASS:
        assert len(suite[0]) == 0
    else:
        assert suite[0][0].get("message") == text
        assert (suite[0][0].text or "") == text


def test_html_sanitizes_controls_and_surrogates_and_has_a_reason_paragraph():
    text = "Unobserved <sensor>\x00\ud800"
    report = html_report(
        (result(Verdict.INCONCLUSIVE, text),), name=text, hostname=text, timestamp=text, configuration=text
    )
    report.encode("utf-8", errors="strict")
    assert "\x00" not in report and "\ud800" not in report
    assert "Unobserved &lt;sensor&gt;\ufffd\ufffd" in report
    assert "<p>Unobserved &lt;sensor&gt;\ufffd\ufffd</p>" in report


@pytest.mark.parametrize("elapsed,decimal", [(1e-7, "0.0000001"), (1e20, "100000000000000000000"), (0, "0")])
def test_junit_time_is_decimal_without_exponent(elapsed, decimal):
    assert fromstring(junit_report((), elapsed_s=elapsed)).get("time") == decimal
