import os
from subprocess import CompletedProcess
import sys
import unittest
from unittest.mock import patch

from scripts import setup


class DemoSetupTests(unittest.TestCase):
    def test_demo_uses_its_own_compose_settings_and_credentials(self) -> None:
        environment = {
            "AWS_ACCESS_KEY_ID": "synthetic-account",
            "AWS_SECRET_ACCESS_KEY": "synthetic-storage-secret",
            "OIDC_CLIENT_SECRET": "synthetic-oidc-secret",
            "SESSION_SIGNING_KEY": "synthetic-signing-key",
            "REDIS_PASSWORD": "synthetic-redis-password",
            "COMPOSE_FILE": "unrelated.yaml",
            "COMPOSE_PROFILES": "azure",
            "STORAGE_PROVIDER": "azure",
            "DOCKER_CONTEXT": "local-engine",
            "PATH": os.defpath,
        }
        command = [
            "docker", "compose", "--project-name", "bap-s3", "--env-file", ".local/demo.env",
            "--profile", "s3", "up", "--build", "-d", "--wait",
        ]
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(sys, "argv", ["setup.py", "--start", "s3"]),
            patch.object(setup, "prepare_local_fixtures") as prepare,
            patch.object(setup.subprocess, "run", return_value=CompletedProcess(command, 17)) as run,
        ):
            with self.assertRaises(SystemExit) as result:
                setup.main()
        self.assertEqual(result.exception.code, 17)
        prepare.assert_called_once_with()
        run.assert_called_once_with(
            command, cwd=setup.ROOT, check=False,
            env={"STORAGE_PROVIDER": "s3", "DOCKER_CONTEXT": "local-engine", "PATH": os.defpath},
        )
