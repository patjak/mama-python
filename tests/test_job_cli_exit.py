import pathlib
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from mama import cli_commands
from mama.main import main


class TestJobCliExitCodes(unittest.TestCase):
    @patch("mama.cli_commands.Job")
    def test_cmd_job_prepare_success(self, mock_job_cls):
        mock_job = MagicMock()
        mock_job.execute_prepare_job.return_value = True
        mock_job_cls.return_value = mock_job

        res = cli_commands.cmd_job_prepare("rocm", "x86_64", "rocm-devel")
        self.assertTrue(res)
        mock_job.execute_prepare_job.assert_called_once()

    @patch("mama.cli_commands.Job")
    def test_cmd_job_prepare_failure(self, mock_job_cls):
        mock_job = MagicMock()
        mock_job.execute_prepare_job.return_value = False
        mock_job_cls.return_value = mock_job

        res = cli_commands.cmd_job_prepare("rocm", "x86_64", "rocm-devel")
        self.assertFalse(res)
        mock_job.execute_prepare_job.assert_called_once()

    @patch("mama.cli_commands.Job")
    def test_cmd_job_run_success(self, mock_job_cls):
        mock_job = MagicMock()
        mock_job.execute_run_job.return_value = True
        mock_job_cls.return_value = mock_job

        res = cli_commands.cmd_job_run("rocm", "box1", "x86_64", "rocm-devel")
        self.assertTrue(res)
        mock_job.execute_run_job.assert_called_once()

    @patch("mama.cli_commands.Job")
    def test_cmd_job_run_failure(self, mock_job_cls):
        mock_job = MagicMock()
        mock_job.execute_run_job.return_value = False
        mock_job_cls.return_value = mock_job

        res = cli_commands.cmd_job_run("rocm", "box1", "x86_64", "rocm-devel")
        self.assertFalse(res)
        mock_job.execute_run_job.assert_called_once()

    @patch("mama.main.cli_commands.cmd_job_prepare", return_value=True)
    @patch("mama.main.setup_cli_parser")
    @patch("mama.main.MachineRepository.load", return_value=True)
    def test_main_job_prepare_success(self, mock_db, mock_parser_setup, mock_prepare):
        parser = MagicMock()
        parser.parse_args.return_value = MagicMock(
            command="job",
            job_action="prepare",
            job_name="rocm",
            arch="x86_64",
            os="rocm-devel",
            worker="jobs",
            args="",
            no_ssh_timeout=False,
            timeout=None,
        )
        mock_parser_setup.return_value = parser

        with patch("sys.exit") as mock_exit:
            main()
            mock_prepare.assert_called_once()
            mock_exit.assert_not_called()

    @patch("mama.main.cli_commands.cmd_job_prepare", return_value=False)
    @patch("mama.main.setup_cli_parser")
    @patch("mama.main.MachineRepository.load", return_value=True)
    def test_main_job_prepare_failure_exits_1(self, mock_db, mock_parser_setup, mock_prepare):
        parser = MagicMock()
        parser.parse_args.return_value = MagicMock(
            command="job",
            job_action="prepare",
            job_name="rocm",
            arch="x86_64",
            os="rocm-devel",
            worker="jobs",
            args="",
            no_ssh_timeout=False,
            timeout=None,
        )
        mock_parser_setup.return_value = parser

        with patch("sys.exit") as mock_exit:
            main()
            mock_prepare.assert_called_once()
            mock_exit.assert_called_once_with(1)

    @patch("mama.main.cli_commands.cmd_job_run", return_value=True)
    @patch("mama.main.setup_cli_parser")
    @patch("mama.main.MachineRepository.load", return_value=True)
    def test_main_job_run_success(self, mock_db, mock_parser_setup, mock_run):
        parser = MagicMock()
        parser.parse_args.return_value = MagicMock(
            command="job",
            job_action="run",
            job_name="rocm",
            machine="box1",
            arch="x86_64",
            os="rocm-devel",
            args="",
            no_ssh_timeout=False,
            no_retry=False,
            timeout=None,
        )
        mock_parser_setup.return_value = parser

        with patch("sys.exit") as mock_exit:
            main()
            mock_run.assert_called_once()
            mock_exit.assert_not_called()

    @patch("mama.main.cli_commands.cmd_job_run", return_value=False)
    @patch("mama.main.setup_cli_parser")
    @patch("mama.main.MachineRepository.load", return_value=True)
    def test_main_job_run_failure_exits_1(self, mock_db, mock_parser_setup, mock_run):
        parser = MagicMock()
        parser.parse_args.return_value = MagicMock(
            command="job",
            job_action="run",
            job_name="rocm",
            machine="box1",
            arch="x86_64",
            os="rocm-devel",
            args="",
            no_ssh_timeout=False,
            no_retry=False,
            timeout=None,
        )
        mock_parser_setup.return_value = parser

        with patch("sys.exit") as mock_exit:
            main()
            mock_run.assert_called_once()
            mock_exit.assert_called_once_with(1)

    @patch("mama.main.builder.build_os", return_value=False)
    @patch("mama.main.setup_cli_parser")
    @patch("mama.main.MachineRepository.load", return_value=True)
    def test_main_build_os_failure_exits_1(self, mock_db, mock_parser_setup, mock_build):
        parser = MagicMock()
        parser.parse_args.return_value = MagicMock(
            command="build-os", arch="x86_64", os="rocm-devel", builder="jobs", packages=""
        )
        mock_parser_setup.return_value = parser

        with patch("sys.exit") as mock_exit:
            main()
            mock_build.assert_called_once()
            mock_exit.assert_called_once_with(1)


if __name__ == "__main__":
    unittest.main()
