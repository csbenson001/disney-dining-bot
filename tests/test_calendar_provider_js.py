"""Execute the shipped browser fetch code with a synthetic, isolated fetch."""

import ast
import json
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "Node is required to execute browser fetch fixtures")
class CalendarProviderJavaScriptTest(unittest.TestCase):
    def execute(self, scenario):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "monitor.py").read_text())
        adapter = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "fetch_calendar_availability_via_playwright")
        script = next(node.value for node in ast.walk(adapter) if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.lstrip().startswith("async ("))
        runner = r"""
const vm = require('node:vm');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
let cleared = false;
let request;
const context = {
  AbortController,
  setTimeout: () => 1,
  clearTimeout: () => { cleared = true; },
  fetch: async (url, options) => {
    request = {url, functionName: options.headers['x-function-name']};
    if (['timeout', 'network_error'].includes(input.scenario)) {
      const error = new Error('private-provider-error');
      error.name = input.scenario === 'timeout' ? 'AbortError' : 'TypeError';
      throw error;
    }
    return {
      status: input.scenario === 'http404' ? 404 : 200,
      headers: {get: name => name === 'x-request-id' ? 'provider-request-1' : null},
      json: async () => {
        if (input.scenario === 'invalid_json') throw new Error('private-invalid-body');
        if (input.scenario === 'body_timeout') {
          const error = new Error('private-body-timeout');
          error.name = 'AbortError';
          throw error;
        }
        return {statusCode: 200, restaurants: {}};
      },
    };
  },
};
(async () => {
  const result = await vm.runInNewContext('(' + input.script + ')', context)({
    partySize: 4, start: '2026-12-03', end: '2026-12-31', facilityId: '90002464',
    token: 'synthetic-auth', fetchTimeoutMs: 30000,
  });
  process.stdout.write(JSON.stringify({result, request, cleared}));
})().catch(() => process.exit(1));
"""
        completed = subprocess.run(
            [shutil.which("node"), "-e", runner], input=json.dumps({"script": script, "scenario": scenario}),
            text=True, capture_output=True, timeout=5, check=True,
        )
        self.assertNotIn("private-", completed.stdout)
        self.assertNotIn("synthetic-auth", completed.stdout)
        return json.loads(completed.stdout)

    def test_http404_preserves_tracking_and_never_reads_error_body(self):
        outcome = self.execute("http404")
        self.assertEqual(outcome["result"], {"status": 404, "data": None, "request_id": "provider-request-1", "outcome": "http_response"})
        self.assertEqual(outcome["request"], {
            "url": "/dine-res/api/availability/4/2026-12-03,2026-12-31?facilityId=90002464&entityType=restaurant",
            "functionName": "getAvailability",
        })
        self.assertTrue(outcome["cleared"])

    def test_invalid_json_preserves_http200_and_request_id(self):
        self.assertEqual(self.execute("invalid_json")["result"], {
            "status": 200, "data": None, "request_id": "provider-request-1", "outcome": "invalid_json",
        })

    def test_timeout_and_network_errors_are_allowlisted_without_error_text(self):
        for scenario in ("timeout", "network_error"):
            with self.subTest(scenario=scenario):
                outcome = self.execute(scenario)
                self.assertEqual(outcome["result"], {"status": 0, "data": None, "request_id": None, "outcome": scenario})
                self.assertTrue(outcome["cleared"])

    def test_body_timeout_keeps_response_status_and_tracking(self):
        outcome = self.execute("body_timeout")
        self.assertEqual(outcome["result"], {
            "status": 200, "data": None, "request_id": "provider-request-1", "outcome": "timeout",
        })
        self.assertTrue(outcome["cleared"])


if __name__ == "__main__":
    unittest.main()
