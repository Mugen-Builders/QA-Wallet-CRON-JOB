"""qa-traffic-bot: organic, long-running user traffic for a Cartesi qa-wallet-tester-app (sequencer variant) deployment.

Drives deterministic HD accounts through deposits, in-app transfers and withdrawals, follows
every withdrawal voucher until it can be executed, executes it, and checks the result against
an independent model of the application ledger.
"""

import os

# Canonical version for a source run (python -m qatraffic). The published image overrides this with
# the release tag it was built from: the Docker build injects QA_TRAFFIC_BUILD_VERSION (the git tag,
# via docker/metadata-action) and QA_TRAFFIC_BUILD_SHA, so the deployed bot logs the exact release it
# is running instead of a hand-maintained string that drifts behind the tags. Bump this on a release.
__version__ = "0.1.4"


def version_string() -> str:
    """The version to log/report: the build-injected release tag (+ short sha) when present,
    otherwise the source __version__."""
    v = (os.environ.get("QA_TRAFFIC_BUILD_VERSION") or "").strip() or __version__
    sha = (os.environ.get("QA_TRAFFIC_BUILD_SHA") or "").strip()
    return f"{v}+{sha}" if sha else v
