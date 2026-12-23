import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).parent / ".github/scripts/dispatch-parlay.sh"


class DispatchParlayTests(unittest.TestCase):
    def run_dispatch(self, token, status="204", curl_exit="0"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            curl = root / "curl"
            curl.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "Path(os.environ['CURL_ARGS']).write_text(json.dumps(sys.argv[1:]))\n"
                "print(os.environ['CURL_STATUS'], end='')\n"
                "sys.exit(int(os.environ['CURL_EXIT']))\n"
            )
            curl.chmod(0o755)
            args_path = root / "args.json"
            env = os.environ.copy()
            env.update({
                "PATH": f"{root}{os.pathsep}{env['PATH']}",
                "GH_TOKEN": token,
                "CURL_ARGS": str(args_path),
                "CURL_STATUS": status,
                "CURL_EXIT": curl_exit,
            })
            result = subprocess.run(
                ["bash", str(SCRIPT)], env=env, text=True, capture_output=True
            )
            args = json.loads(args_path.read_text()) if args_path.exists() else None
            return result, args

    def test_dispatches_model_updated(self):
        result, args = self.run_dispatch("test-token")
        self.assertEqual(result.returncode, 0)
        self.assertIn("Authorization: Bearer test-token", args)
        self.assertIn(
            "https://api.github.com/repos/eookodik/Cross-Sport-Parlay-Builder/dispatches",
            args,
        )
        self.assertEqual(json.loads(args[args.index("-d") + 1]), {"event_type": "model-updated"})

    def test_missing_token_warns_without_request(self):
        result, args = self.run_dispatch("")
        self.assertEqual(result.returncode, 0)
        self.assertIn("::warning::", result.stdout)
        self.assertIsNone(args)

    def test_inaccessible_repository_warns(self):
        for status in ("401", "403", "404"):
            with self.subTest(status=status):
                result, _ = self.run_dispatch("test-token", status)
                self.assertEqual(result.returncode, 0)
                self.assertIn("::warning::", result.stdout)

    def test_other_http_and_connection_failures_fail(self):
        for status, curl_exit in (("429", "0"), ("500", "0"), ("000", "7")):
            with self.subTest(status=status):
                result, _ = self.run_dispatch("test-token", status, curl_exit)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("::error::", result.stdout)


if __name__ == "__main__":
    unittest.main()
