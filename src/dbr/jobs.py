"""Start the two Container Apps jobs from the web UI's Run page.

The web UI's own identity starts a job through Azure Resource Manager:

    POST https://management.azure.com{job id}/start?api-version=2024-03-01

with no body, so the job runs exactly as Terraform configured it (``dbr scheduled``
for the cycle job, ``dbr inbox`` for the inbox job): nothing from the page reaches the
job's command, arguments, image or environment. A cycle start is a request the job
honours (the web UI first writes ``run_requested_at`` in the household's settings
file; see ``dbr.household_settings``).

The job IDs come from Terraform at apply time (``DBR_CYCLE_JOB_ID``,
``DBR_INBOX_JOB_ID``); they hold the subscription ID, so they live only in Azure,
never in the repo, and are never shown on a page or logged. The identity holds
Container Apps Jobs Operator on these two jobs only.

``2024-03-01`` is the stable Microsoft.App API version this repo already uses for the
web UI's ingress switch; its Jobs_Start operation takes an optional template override,
which is never sent. Errors name the error's class or the HTTP status, never the
service's text.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

API_VERSION = "2024-03-01"
ARM = "https://management.azure.com"
ARM_SCOPE = "https://management.azure.com/.default"
CYCLE_JOB_VAR = "DBR_CYCLE_JOB_ID"
INBOX_JOB_VAR = "DBR_INBOX_JOB_ID"
# A Container Apps job's resource ID, and nothing else (no query, no path after it).
_JOB_ID = re.compile(
    r"/subscriptions/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"/resourceGroups/[-\w.()]{1,90}"
    r"/providers/Microsoft\.App/jobs/[a-z0-9][a-z0-9-]{0,30}[a-z0-9]",
    re.IGNORECASE,
)
# Fixed advice of ours, by HTTP status. Never the service's text.
HINTS = {
    401: "The web UI could not sign in to Azure with its identity.",
    403: (
        "The web UI's identity may not start this job: it needs Container Apps Jobs "
        "Operator on the job (granted by Terraform Web), and a new role can take a few "
        "minutes to reach Azure."
    ),
    404: "The job was not found. Apply Terraform Container Apps, then Terraform Web.",
}


def is_job_id(value: str) -> bool:
    return _JOB_ID.fullmatch(value) is not None


class JobStartError(Exception):
    """Starting a job failed. ``kind`` is the error's class or ``HTTP <status>``;
    ``hint`` is fixed advice of ours, when there is any."""

    def __init__(self, kind: str, hint: str | None = None) -> None:
        super().__init__(f"starting the job failed ({kind})")
        self.kind = kind
        self.hint = hint


class JobStarter(Protocol):
    """Starts a job by its resource ID. Blocking; the web UI runs it in a thread."""

    def start(self, job_id: str) -> None: ...


@dataclass(frozen=True)
class JobTargets:
    """The two jobs the Run page may start, from the environment. ``problems`` names
    each variable that is missing or not a job's resource ID, never its value."""

    cycle_id: str | None = field(default=None, repr=False)
    inbox_id: str | None = field(default=None, repr=False)
    problems: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return self.cycle_id is not None and self.inbox_id is not None and not self.problems

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> JobTargets:
        e = os.environ if env is None else env
        found: dict[str, str | None] = {}
        problems: list[str] = []
        for var in (CYCLE_JOB_VAR, INBOX_JOB_VAR):
            text = (e.get(var) or "").strip()
            if not text:
                problems.append(f"{var} is not set")
                found[var] = None
            elif not is_job_id(text):
                problems.append(f"{var} is not a Container Apps job's resource ID")
                found[var] = None
            else:
                found[var] = text
        if found[CYCLE_JOB_VAR] and found[CYCLE_JOB_VAR] == found[INBOX_JOB_VAR]:
            problems.append(f"{CYCLE_JOB_VAR} and {INBOX_JOB_VAR} name the same job")
        return cls(found[CYCLE_JOB_VAR], found[INBOX_JOB_VAR], tuple(problems))


class RecordingJobStarter:
    """For tests: records each job ID it is asked to start; raises ``fail`` if set."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.calls: list[str] = []
        self.fail = fail

    def start(self, job_id: str) -> None:
        self.calls.append(job_id)
        if self.fail is not None:
            raise self.fail


class AzureJobStarter:
    """Starts a job through Azure Resource Manager (needs the ``azure`` extra).

    Signs in with the managed identity named by ``client_id`` (Container Apps passes
    the identity's client ID as ``AZURE_CLIENT_ID``); without one, with
    ``DefaultAzureCredential``."""

    def __init__(self, client_id: str | None = None) -> None:
        from azure.core import PipelineClient
        from azure.core.pipeline.policies import (
            BearerTokenCredentialPolicy,
            HeadersPolicy,
            RetryPolicy,
            UserAgentPolicy,
        )
        from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

        credential: Any = (
            ManagedIdentityCredential(client_id=client_id)
            if client_id
            else DefaultAzureCredential(exclude_interactive_browser_credential=True)
        )
        # The policies are listed on purpose: no redirect policy (the token goes to
        # management.azure.com only) and no HTTP logging policy (its log lines carry the
        # URL, which holds the subscription ID). Few retries: a page waits on this call.
        self._client = PipelineClient(
            base_url=ARM,
            policies=[
                HeadersPolicy(),
                UserAgentPolicy(user_agent="dbr-web"),
                RetryPolicy(retry_total=2),
                BearerTokenCredentialPolicy(credential, ARM_SCOPE),
            ],
        )

    def __repr__(self) -> str:
        return "AzureJobStarter()"

    def start(self, job_id: str) -> None:
        from azure.core.rest import HttpRequest

        if not is_job_id(job_id):
            raise JobStartError("ValueError")
        failure: str | None = None
        status = 0
        try:
            request = HttpRequest(
                "POST", f"{ARM}{job_id}/start", params={"api-version": API_VERSION}
            )
            response = self._client.send_request(request, connection_timeout=10, read_timeout=30)
            status = response.status_code
        except Exception as exc:  # noqa: BLE001 - only the class is kept
            failure = type(exc).__name__
        if failure is not None:
            # Raised outside the handler, so the service's text is not kept as context.
            raise JobStartError(failure)
        if status not in (200, 202):
            raise JobStartError(f"HTTP {status}", HINTS.get(status))
