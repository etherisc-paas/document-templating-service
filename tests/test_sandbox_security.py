"""Regression tests for the 2026-11-15 server-side template injection (SSTI) incident.

Templates are attacker-controlled input; the render environment must be sandboxed.
"""
import pytest
from jinja2 import Undefined, UndefinedError
from jinja2.sandbox import SecurityError

import main
from template_policy import TemplatePolicyError

PAYLOADS = [
    "{{ cycler.__init__.__globals__.os.popen('id').read() }}",
    "{{ ''.__class__.__mro__[1].__subclasses__() }}",
    "{{ lipsum.__globals__['os'].popen('id').read() }}",
    "{{ config.__class__.__init__.__globals__ }}",
    "{{ joiner.__init__.__globals__ }}",
]


@pytest.mark.parametrize("payload", PAYLOADS)
def test_template_cannot_reach_os(payload):
    """First line of defence: the template policy refuses the template before it is rendered."""
    env = main.build_jinja_env(Undefined)
    with pytest.raises((TemplatePolicyError, SecurityError)):
        env.from_string(payload).render()


@pytest.mark.parametrize("payload", PAYLOADS)
def test_sandbox_alone_still_blocks(payload, monkeypatch):
    """Second line of defence: even with the policy switched off, the sandbox stops the payloads (defence in depth)."""
    monkeypatch.setenv("TEMPLATE_POLICY", "off")
    env = main.build_jinja_env(Undefined)
    # SecurityError from the sandbox, or UndefinedError because the Jinja globals (cycler, lipsum, ...) no longer exist: either way nothing runs
    with pytest.raises((SecurityError, UndefinedError)):
        env.from_string(payload).render()


def test_env_is_sandboxed_type():
    from jinja2.sandbox import ImmutableSandboxedEnvironment
    assert isinstance(main.build_jinja_env(Undefined), ImmutableSandboxedEnvironment)


def test_normal_templates_still_render():
    env = main.build_jinja_env(Undefined)
    out = env.from_string("{% for p in people %}{{ p.name|upper }}, {% endfor %}{{ n + 1 }}").render(
        people=[{"name": "ada"}, {"name": "bob"}], n=1)
    assert out == "ADA, BOB, 2"


def test_linter_env_is_sandboxed():
    from services.docx_linter import DocxJinjaLinterService
    from jinja2.sandbox import ImmutableSandboxedEnvironment
    assert isinstance(DocxJinjaLinterService().env, ImmutableSandboxedEnvironment)
