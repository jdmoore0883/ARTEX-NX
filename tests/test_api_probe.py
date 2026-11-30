"""Regression tests for the api-probe tool + api-recon playbook pack.

api-probe discovers exposed API documentation (Swagger/OpenAPI, Spring Boot
Actuator, GraphQL introspection, SOAP/WSDL, REST/WADL) on an in-scope origin and
parses out the endpoint list. The content-signature matchers and endpoint
extractors are pure functions, tested here with no network. We also assert the
tool is scope-gated like any targeted tool and that the pack rule fires on an
http service.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "harness"))

import playbooks  # noqa: E402
from agents.rules import RuleDriver  # noqa: E402
from scope import ScopeGate  # noqa: E402
from tools import TARGETED_TOOLS, TOOL_CATALOGUE  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "agent_server", os.path.join(ROOT, "tool-agent", "agent_server.py"))
agent_server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agent_server)


class CatalogueTests(unittest.TestCase):
    def test_registered_and_targeted(self):
        self.assertIn("api-probe", TOOL_CATALOGUE)
        self.assertIn("api-probe", TARGETED_TOOLS)
        self.assertIn("api-probe", agent_server.AVAILABLE_TOOLS)


class BaseNormalizeTests(unittest.TestCase):
    def test_scheme_defaulted(self):
        self.assertEqual(agent_server._api_base("acme.test"), "https://acme.test")

    def test_scheme_and_port_preserved(self):
        self.assertEqual(agent_server._api_base("http://acme.test:8080/foo"),
                         "http://acme.test:8080")

    def test_empty(self):
        self.assertEqual(agent_server._api_base("   "), "")


class OpenApiTests(unittest.TestCase):
    def test_json_paths(self):
        body = json.dumps({"openapi": "3.0.0",
                           "paths": {"/users": {}, "/users/{id}": {}, "/login": {}}})
        self.assertTrue(agent_server._looks_openapi(body))
        self.assertEqual(sorted(agent_server.extract_openapi_paths(body)),
                         ["/login", "/users", "/users/{id}"])

    def test_swagger_resources_array(self):
        body = json.dumps([{"name": "default", "location": "/v2/api-docs"}])
        self.assertTrue(agent_server._looks_openapi(body))

    def test_yaml_paths(self):
        body = "openapi: 3.0.0\npaths:\n  /a:\n    get: {}\n  /b/c:\n    get: {}\ninfo:\n  title: x\n"
        self.assertTrue(agent_server._looks_openapi(body))
        self.assertEqual(agent_server.extract_openapi_paths(body), ["/a", "/b/c"])

    def test_non_match(self):
        self.assertFalse(agent_server._looks_openapi("<html>hello</html>"))


class ActuatorTests(unittest.TestCase):
    def test_boot2_links(self):
        body = json.dumps({"_links": {
            "self": {"href": "http://acme.test/actuator"},
            "env": {"href": "http://acme.test/actuator/env"},
            "health": {"href": "http://acme.test/actuator/health"},
            "beanByName": {"href": "http://acme.test/actuator/beans/{name}"}}})
        self.assertTrue(agent_server._looks_actuator(body))
        paths = agent_server.extract_actuator_paths(body)
        self.assertIn("/actuator/env", paths)
        # templated href is dropped
        self.assertNotIn("/actuator/beans/{name}", paths)
        self.assertEqual(agent_server._actuator_severity_note(paths), ["env"])

    def test_health_only_not_sensitive(self):
        body = json.dumps({"_links": {"health": {"href": "http://x/actuator/health"}}})
        self.assertEqual(
            agent_server._actuator_severity_note(
                agent_server.extract_actuator_paths(body)), [])

    def test_not_actuator(self):
        self.assertFalse(agent_server._looks_actuator(json.dumps({"paths": {}})))


class GraphQLTests(unittest.TestCase):
    def test_confirmed_and_ops(self):
        ping = json.dumps({"data": {"__schema": {"queryType": {"name": "Query"}}}})
        self.assertTrue(agent_server._graphql_confirmed(ping))
        full = json.dumps({"data": {"__schema": {
            "queryType": {"fields": [{"name": "me"}, {"name": "users"}]},
            "mutationType": {"fields": [{"name": "login"}]}}}})
        self.assertEqual(agent_server.parse_graphql_introspection(full),
                         ["query me", "query users", "mutation login"])

    def test_errors_not_confirmed(self):
        self.assertFalse(agent_server._graphql_confirmed(
            json.dumps({"errors": [{"message": "nope"}]})))


class WsdlWadlTests(unittest.TestCase):
    def test_wsdl(self):
        body = ('<wsdl:definitions xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/">'
                '<wsdl:operation name="GetUser"/><wsdl:operation name="AddUser"/>'
                '</wsdl:definitions>')
        self.assertTrue(agent_server._looks_wsdl(body))
        self.assertEqual(agent_server.extract_wsdl_operations(body),
                         ["GetUser", "AddUser"])

    def test_wadl(self):
        body = ('<application xmlns="http://wadl.dev.java.net/2009/02">'
                '<resource path="/orders"/><resource path="/orders/{id}"/>'
                '</application>')
        self.assertTrue(agent_server._looks_wadl(body))
        self.assertEqual(agent_server.extract_wadl_paths(body),
                         ["/orders", "/orders/{id}"])


class ScopeGateTests(unittest.TestCase):
    def test_target_scope_checked(self):
        gate = ScopeGate(includes=["acme.test"], excludes=[])
        self.assertTrue(gate.check("https://acme.test/api").allowed)
        self.assertFalse(gate.check("https://evil.test/api").allowed)


class PackTests(unittest.TestCase):
    def _rules(self):
        path = os.path.join(ROOT, "harness", "playbooks_default", "api-recon.toml")
        with open(path) as f:
            pack = playbooks.parse_pack(f.read(), "toml")
        return pack, [playbooks.Rule(id=r["id"], name=r["name"], when=r["when"],
                                     then=r["then"], enabled=r["enabled"],
                                     origin=r["origin"], pack="api-recon")
                      for r in pack["rules"]]

    def test_pack_parses(self):
        pack, rules = self._rules()
        self.assertEqual(pack["name"], "api-recon")
        self.assertTrue(rules)
        self.assertTrue(all(r.tool == "api-probe" for r in rules))

    def test_fires_on_http_service_with_url_token(self):
        _, rules = self._rules()
        driver = RuleDriver(rules)
        asset = {"kind": "service", "value": "acme.test:80",
                 "attrs": {"service": "http"}}
        action = driver.next_action([asset], executed=set())
        self.assertIsNotNone(action)
        call = action["actions"][0]
        self.assertEqual(call["tool"], "api-probe")
        self.assertEqual(call["args"]["target"], "http://acme.test")

    def test_ignores_non_web_assets(self):
        _, rules = self._rules()
        self.assertFalse(RuleDriver(rules).would_cover(
            [{"kind": "root_domain", "value": "acme.test", "attrs": {}}]))


if __name__ == "__main__":
    unittest.main()
