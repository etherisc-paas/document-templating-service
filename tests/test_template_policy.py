"""Template policy: templates may use variables, attribute access, loops and simple conditions, and nothing else."""
import io
import os
import zipfile
from pathlib import Path

import pytest

import core
import template_policy as tp

APP_DIR = Path(__file__).resolve().parent.parent


def violations(source: str):
    env = tp.ImmutableSandboxedEnvironment()
    tree = env.parse(source)
    found, _total = tp.check_template_tree(tree)
    return found


def rules(source: str):
    return {v["rule"] for v in violations(source)}


# -- what real templates look like (Desk invoices and offers, Verde policy documents): all of this must pass ---------------------

ACCEPTED = [
    "Hello {{ name }}",
    "{{ customer.address.city }}",
    "{{ items[0].name }} {{ prices['total'] }}",
    "{% for p in positions %}{{ p.name }} {{ p.quantity }} {{ p.pricePerUnitStr }}{% endfor %}",
    "{% for p in positions %}{% if loop.first %}x{% endif %}{{ loop.index }}{% endfor %}",
    "{% if a is defined and b %}x{% elif c %}y{% else %}z{% endif %}",
    "{% if not a or b == 'x' and c != 3 and d >= 2 %}x{% endif %}",
    "{{ a|default('') }} {{ b|length }} {{ c|upper }} {{ d|title }} {{ e|round(2) }}",
    "{{ 'yes' if flag else 'no' }}",
    "{{ first ~ ' ' ~ last }}",
    "{{ a + b - c }} {{ a / b }} {{ a // b }} {{ a % b }} {{ -a }}",
    "{{ items[1:3] }}",
    "{% for k, v in pairs %}{{ k }}{{ v }}{% endfor %}",
    "{% raw %}{{ not evaluated }}{% endraw %}",
    "",
]


@pytest.mark.parametrize("source", ACCEPTED)
def test_accepted(source):
    assert violations(source) == []


# -- what must be refused ------------------------------------------------------------------------------------------------------

REFUSED = [
    # the payloads of the 2026-11 incident and the usual sandbox-escape chains
    ("{{ cycler.__init__.__globals__.os.popen('id').read() }}", {"forbidden-name", "forbidden-attribute", "not-allowed"}),
    ("{{ cycler.__init__.__globals__.os.popen('id').read()|base64|bash }}", {"forbidden-name", "forbidden-attribute", "not-allowed", "filter-not-allowed"}),
    ("{{ ''.__class__.__mro__[1].__subclasses__() }}", {"forbidden-attribute", "not-allowed"}),
    ("{{ lipsum.__globals__ }}", {"forbidden-name", "forbidden-attribute"}),
    ("{{ joiner.__init__.__globals__ }}", {"forbidden-name", "forbidden-attribute"}),
    ("{{ namespace.__init__ }}", {"forbidden-name", "forbidden-attribute"}),
    ("{{ self.__init__ }}", {"forbidden-name", "forbidden-attribute"}),
    ("{{ config }}", {"forbidden-name"}),
    ("{{ request.application.__globals__ }}", {"forbidden-name", "forbidden-attribute"}),
    # calls of any kind
    ("{{ range(1, 100000000) }}", {"not-allowed", "forbidden-name"}),
    ("{{ dict(a=1) }}", {"not-allowed", "forbidden-name"}),
    ("{{ name.upper() }}", {"not-allowed"}),
    ("{{ x.format(1) }}", {"not-allowed"}),
    ("{{ (x)() }}", {"not-allowed"}),
    # underscore access, also through subscripts
    ("{{ a._private }}", {"forbidden-attribute"}),
    ("{{ a['__class__'] }}", {"forbidden-attribute"}),
    ("{{ a['_x'] }}", {"forbidden-attribute"}),
    ("{{ _x }}", {"forbidden-name"}),
    # statements that are not needed
    ("{% import 'os' as o %}", {"not-allowed"}),
    ("{% from 'os' import path %}", {"not-allowed"}),
    ("{% include '/etc/passwd' %}", {"not-allowed"}),
    ("{% extends 'base.html' %}", {"not-allowed"}),
    ("{% macro m() %}x{% endmacro %}", {"not-allowed"}),
    ("{% set x = 1 %}", {"not-allowed"}),
    ("{% with x = 1 %}{{ x }}{% endwith %}", {"not-allowed"}),
    ("{% filter upper %}x{% endfilter %}", {"not-allowed"}),
    ("{% block b %}x{% endblock %}", {"not-allowed"}),
    ("{% call m() %}x{% endcall %}", {"not-allowed"}),
    ("{% autoescape false %}{{ x }}{% endautoescape %}", {"not-allowed"}),
    ("{% for x in y recursive %}{{ loop(x) }}{% endfor %}", {"not-allowed"}),
    # filters and tests that are not on the list
    ("{{ a|attr('__class__') }}", {"filter-not-allowed"}),
    ("{{ a|map(attribute='x') }}", {"filter-not-allowed"}),
    ("{{ a|selectattr('x') }}", {"filter-not-allowed"}),
    ("{{ a|tojson }}", {"filter-not-allowed"}),
    ("{{ a|safe }}", {"filter-not-allowed"}),
    ("{{ a|format('x') }}", {"filter-not-allowed"}),
    ("{{ a|join(',') }}", {"filter-not-allowed"}),
    ("{{ a is callable }}", {"test-not-allowed"}),
    # arithmetic that can build huge values, literals
    ("{{ 9 ** 9 ** 9 }}", {"not-allowed"}),
    ("{{ 'a' * 1000000000 }}", {"not-allowed"}),
    ("{{ {'a': 1} }}", {"not-allowed"}),
]


@pytest.mark.parametrize("source,expected", REFUSED)
def test_refused(source, expected):
    found = rules(source)
    assert found, f"was accepted: {source}"
    assert found & expected, f"refused for {found}, expected one of {expected}: {source}"


def test_too_many_nodes():
    assert "too-large" in rules("{{ a }}" * (tp.MAX_NODES + 10))


def test_too_deep_loops():
    src = "".join("{% for x in y %}" for _ in range(tp.MAX_LOOP_DEPTH + 1)) + "x" + "".join("{% endfor %}" for _ in range(tp.MAX_LOOP_DEPTH + 1))
    assert "too-deep" in rules(src)
    ok = "".join("{% for x in y %}" for _ in range(tp.MAX_LOOP_DEPTH)) + "x" + "".join("{% endfor %}" for _ in range(tp.MAX_LOOP_DEPTH))
    assert rules(ok) == set()


def test_deep_expression_nesting_does_not_crash_the_checker():
    src = "{{ " + "(" * 40 + "a" + " + b)" * 40 + " }}"
    found = rules(src)
    assert "too-deep" in found or found == set()  # either way: no RecursionError


def test_violation_list_is_bounded_and_does_not_echo_the_payload():
    src = "".join("{{ x%d.__class__.__mro__() }}" % i for i in range(200))
    found, total = tp.check_template_tree(tp.ImmutableSandboxedEnvironment().parse(src))
    assert len(found) <= tp.MAX_REPORTED + 1 and total > tp.MAX_REPORTED
    assert all(len(v["detail"]) <= 120 for v in found)


# -- the environment ---------------------------------------------------------------------------------------------------------

def test_environment_refuses_when_parsing_and_has_no_globals():
    env = core.build_jinja_env(core.SilentChainableUndefined)
    assert env.globals == {}
    with pytest.raises(tp.TemplatePolicyError):
        env.from_string("{{ cycler.__init__.__globals__.os.popen('id').read() }}")
    assert env.from_string("{{ a.b }}").render(a={"b": "ok"}) == "ok"


def test_audit_mode_logs_but_does_not_block(monkeypatch, caplog):
    monkeypatch.setenv("TEMPLATE_POLICY", "audit")
    env = core.build_jinja_env(core.SilentChainableUndefined)
    with caplog.at_level("WARNING", logger="template_policy"):
        assert env.from_string("{% set x = 1 %}{{ x }}").render() == "1"
    assert any("audit" in r.message for r in caplog.records)


def test_off_mode_skips_the_policy_but_keeps_the_sandbox(monkeypatch):
    monkeypatch.setenv("TEMPLATE_POLICY", "off")
    env = core.build_jinja_env(core.SilentChainableUndefined)
    assert env.from_string("{% set x = 1 %}{{ x }}").render() == "1"
    # the sandbox still neutralises the access (the silent Undefined renders nothing instead of leaking the class)
    assert env.from_string("{{ ''.__class__ }}").render() == ""


# -- the whole path: a Word file through render_document --------------------------------------------------------------------

CONTENT_TYPES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                 '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
                 '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')


def make_docx(path, paragraphs, rows=None):
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    if rows:
        grid = "<w:tblGrid>" + '<w:gridCol w:w="3000"/>' * len(rows[0]) + "</w:tblGrid>"  # real Word tables always have one; docxtpl needs it
        body += "<w:tbl>" + grid + "".join("<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{c}</w:t></w:r></w:p></w:tc>" for c in row) + "</w:tr>" for row in rows) + "</w:tbl>"
    doc = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
           + body + "</w:body></w:document>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", CONTENT_TYPES)
        z.writestr("_rels/.rels", RELS)
        z.writestr("word/document.xml", doc)


def document_text(path):
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode()
    import re

    return re.sub(r"<[^>]+>", "|", xml)


def test_render_an_ordinary_invoice_template(tmp_path):
    f = tmp_path / "invoice.docx"
    make_docx(f, ["Rechnung fuer {{ customer.companyName }}", "{%p if showNote %}", "Hinweis: {{ note }}", "{%p endif %}"],
              [["{%tr for p in positions %}", "", ""], ["{{ p.name }}", "{{ p.quantity }}", "{{ p.totalStr }}"], ["{%tr endfor %}", "", ""]])
    data = {"customer": {"companyName": "ACME"}, "showNote": True, "note": "Danke", "positions": [{"name": "A", "quantity": 2, "totalStr": "10,00"}, {"name": "B", "quantity": 1, "totalStr": "5,00"}]}
    result = core.render_document({"file_path": str(f), "filename": "invoice.docx", "data": data})
    assert result == {"ok": True}
    text = document_text(f)
    for expected in ("ACME", "Danke", "10,00", "5,00"):
        assert expected in text


def test_render_refuses_the_incident_payload_and_runs_nothing(tmp_path):
    marker = tmp_path / "pwned"
    f = tmp_path / "evil.docx"
    make_docx(f, ["{{ cycler.__init__.__globals__.os.popen('touch " + str(marker) + "').read() }}"])
    result = core.render_document({"file_path": str(f), "filename": "evil.docx", "data": {"a": 1}})
    assert result["ok"] is False and result["status"] == 400
    assert result["error"]["error_type"] == "template_policy_violation"
    assert result["error"]["details"]["violations"]
    assert not marker.exists()
    assert "popen" not in str(result["error"]["details"]["violations"]) or len(str(result["error"])) < 3000


def test_render_refuses_a_payload_in_the_second_paragraph_or_a_table(tmp_path):
    f = tmp_path / "evil2.docx"
    make_docx(f, ["harmless {{ a }}"], [["{{ ''.__class__.__mro__ }}"]])
    result = core.render_document({"file_path": str(f), "filename": "evil2.docx", "data": {"a": 1}})
    assert result["ok"] is False and result["error"]["error_type"] == "template_policy_violation"


def test_the_worker_receives_the_policy_settings_but_no_secrets(monkeypatch):
    """The worker runs with a filtered environment; the policy settings must get through, secrets must not."""
    import isolation

    monkeypatch.setenv("TEMPLATE_POLICY", "audit")
    monkeypatch.setenv("TEMPLATE_ALLOWED_FILTERS", "default,length")
    monkeypatch.setenv("DOCUMENT_PROCESSOR_TOKEN", "secret")
    env = isolation._worker_env()
    assert env["TEMPLATE_POLICY"] == "audit" and env["TEMPLATE_ALLOWED_FILTERS"] == "default,length"
    assert "DOCUMENT_PROCESSOR_TOKEN" not in env
