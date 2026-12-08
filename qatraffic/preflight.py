"""Startup self-report: is the bot fully configured, and what (if anything) is blocking it?

`config_report(cfg)` returns a secret-free summary the service logs at boot (event `config.status`)
and the CLI prints in `selfcheck`. Every secret or URL (a URL can embed an API key) is reported
only as "set" / "unset", never its value, so the report is safe to log.

The endpoint-wiring probe (detecting an egress URL pointed at the wrong port) lives in the service,
not here, because it needs a live Sequencer client; this module is pure config, no I/O.
"""
from __future__ import annotations


def _set(v) -> str:
    """Presence without leaking the value. Empty / None -> 'unset', otherwise 'set'."""
    if v is None:
        return "unset"
    if isinstance(v, (bytes, bytearray, list, tuple)):
        return "set" if len(v) else "unset"
    return "set" if str(v).strip() else "unset"


def config_report(cfg) -> dict:
    """Classify the configuration into one of three states and name what is missing or degraded.

    state:
      ready    app configured and every required endpoint present -> will attach and run
      idle     config valid but QA_TRAFFIC_APP_ADDRESS not set -> the bot waits, on purpose
      blocked  app set but a required endpoint is missing -> cannot attach until it is provided
    """
    app = cfg.app_configured
    missing: list[str] = []
    if app:
        if not cfg.sequencer_url:
            missing.append("QA_TRAFFIC_SEQUENCER_URL")
        if not cfg.node_rpc_url:
            missing.append("QA_TRAFFIC_NODE_RPC_URL")
        if not cfg.node_inspect_url:
            missing.append("QA_TRAFFIC_NODE_INSPECT_URL")
    degraded: list[str] = []
    if not cfg.funder_key:
        degraded.append("funder_key unset: wallets cannot be funded with gas")
    if not cfg.discord_webhook_url:
        degraded.append("discord unset: alerts stay in the logs only")
    if not cfg.sequencer_egress_url:
        degraded.append("sequencer_egress unset: /history,/healthz,/readyz are skipped")
    present = {
        "app": cfg.app_address or "unset",
        "l1_rpc": _set(cfg.l1_rpc_urls),
        "sequencer_ingress": _set(cfg.sequencer_url),
        "sequencer_egress": _set(cfg.sequencer_egress_url),
        "node_rpc": _set(cfg.node_rpc_url),
        "node_inspect": _set(cfg.node_inspect_url),
        "token": cfg.token,
        "funder_key": _set(cfg.funder_key),
        "entropy": _set(cfg.entropy),
        "discord": _set(cfg.discord_webhook_url),
    }
    state = "blocked" if missing else ("idle" if not app else "ready")
    return {"ready": not missing, "state": state, "app_configured": app,
            "missing_required": missing, "degraded": degraded, "present": present}
