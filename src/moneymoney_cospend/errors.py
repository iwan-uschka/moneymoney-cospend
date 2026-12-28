"""Exceptions and the exit codes the CLI maps them to."""

from __future__ import annotations

EXIT_OK = 0
EXIT_ROW_FAILURES = 1
EXIT_USAGE = 2
EXIT_SERVER = 3


class AppError(Exception):
    """An error with a message meant for the user and a process exit code."""

    exit_code = EXIT_USAGE


class ConfigError(AppError):
    exit_code = EXIT_USAGE


class ExportFileError(AppError):
    exit_code = EXIT_USAGE


class PayerError(AppError):
    exit_code = EXIT_USAGE


class StateError(AppError):
    exit_code = EXIT_USAGE


class CospendError(AppError):
    """The server could not be reached or rejected the share link."""

    exit_code = EXIT_SERVER


class BillError(Exception):
    """One bill could not be created. The run continues with the next row."""
