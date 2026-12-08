"""Staged startup self-test (opt-in via QA_TRAFFIC_STARTUP_PRECHECK).

When enabled, the bot runs a POST-style sequence before it starts generating traffic, logging each
stage as it goes (event `precheck.step` with status=ongoing|ok|failed|skipped), so an operator sees
exactly how far the boot got and where it stopped. Every stage is retried `precheck_retries` times
with `precheck_retry_sleep` between attempts; if a stage still fails, the precheck raises
PrecheckError and the caller BLOCKS startup (the process exits and the platform restarts it, which
re-runs the precheck) -- the bot never serves traffic on a stack it could not verify.

Stages (read-only unless noted):
  config      the configuration is complete (reuses config_report)
  database    the SQLite store is readable and writable
  wallets     the HD accounts derived (count, first address, population fingerprint)
  l1_rpc      L1 reachable and on the configured chain
  contracts   InputBox / ERC-20 portal / token have code; token decimals == 6
  funder      the funder key resolves and its ETH balance is readable (if set)
  app         the application contract is deployed and not foreclosed
  node        the rollups node answers and reports processed inputs + the ledger
  sequencer   /domain signs for this chain+app, /fee answers, egress /readyz serves
  input_roundtrip  (WRITE, spends gas) send a real deposit + sequencer op and wait until the node
                   processes them -- the end-to-end proof the whole pipeline works

The read-only stages and the retry/block logic are self-contained here; the write round-trip reuses
the service's own attach + iteration machinery (passed in as `svc`) so it drives the exact code path
production traffic uses, not a reimplementation.
"""
from __future__ import annotations

import time

from .chain import RpcUnavailable
from .preflight import config_report
from .schedule import utc_date


class PrecheckError(Exception):
    """A stage failed every retry; the caller must block startup."""


def _discord(svc, title: str, body: str, fields=None) -> None:
    """Post one startup-precheck line to Discord and flush it immediately, so an operator watching
    the channel sees the boot progress live. Best-effort: a Discord failure never blocks the boot."""
    cfg = svc.cfg
    if not cfg.precheck_discord:
        return
    ob = getattr(svc.alerts, "outbox", None)
    if ob is None or not ob.enabled:
        return
    try:
        ob.lifecycle(title, body, fields)
        ob.flush()
    except Exception as e:  # noqa: BLE001 - Discord is a convenience, never a boot blocker
        svc.log.warn("precheck.discord_failed", error=str(e)[:200])


def run_startup_precheck(svc) -> None:
    """Run the full staged precheck. No-op unless QA_TRAFFIC_STARTUP_PRECHECK is on. Raises
    PrecheckError if any stage fails all its retries (caller blocks startup). When
    QA_TRAFFIC_PRECHECK_DISCORD is on and a webhook is set, the progress is streamed to Discord."""
    cfg, log = svc.cfg, svc.log
    if not cfg.startup_precheck:
        return
    stages = _stages(svc)
    planned = [n for n, fn in stages if fn is not None]
    log.info("precheck.start", retries=cfg.precheck_retries, retry_sleep_s=cfg.precheck_retry_sleep,
             app=cfg.app_address or "not set")
    _discord(svc, "⏳ Startup precheck started",
             f"Running **{len(planned)}** stages on chain **{cfg.chain_id}**, app "
             f"`{cfg.app_address or 'not set'}`.\nStages: {', '.join(planned)}")
    passed = 0
    done: list[tuple[str, str]] = []
    for name, fn in stages:
        if fn is None:
            log.info("precheck.step", stage=name, status="skipped", detail="not applicable to this config")
            done.append((name, "skipped"))
            continue
        try:
            detail = _run_stage(svc, name, fn)
        except PrecheckError as e:
            # the stage already raised a critical alert; add a concise failure summary with context
            _discord(svc, f"❌ Startup precheck FAILED: {name}",
                     f"The `{name}` stage failed after {cfg.precheck_retries} attempts — startup is "
                     f"**blocked**.\n```{str(e)[:400]}```",
                     [(n, d) for n, d in done] + [(name, "FAILED")])
            raise
        passed += 1
        done.append((name, detail))
        _discord(svc, f"✅ {name}", detail or "ok")
    log.info("precheck.done", status="ok", stages_passed=passed)
    _discord(svc, "✅ Startup precheck passed",
             f"All **{passed}** stages OK — the bot is starting traffic.", done)


def _stages(svc):
    """Ordered (name, callable-or-None) list; None means skip (logged as such)."""
    cfg = svc.cfg
    app = cfg.app_configured
    funder = getattr(svc.ctx, "funder", None)
    stages = [
        ("config", lambda: _stage_config(svc)),
        ("database", lambda: _stage_database(svc)),
        ("wallets", lambda: _stage_wallets(svc)),
        ("l1_rpc", lambda: _stage_l1(svc)),
        ("contracts", lambda: _stage_contracts(svc)),
        ("funder", (lambda: _stage_funder(svc)) if funder else None),
        ("app", (lambda: _stage_app(svc)) if app else None),
        ("node", (lambda: _stage_node(svc)) if app else None),
        ("sequencer", (lambda: _stage_sequencer(svc)) if app else None),
        ("input_roundtrip", (lambda: _stage_input_roundtrip(svc)) if app else None),
    ]
    return stages


def _run_stage(svc, name, fn) -> str:
    """Run one stage with retries. Logs ongoing -> ok, or retries then raises PrecheckError."""
    cfg, log = svc.cfg, svc.log
    log.info("precheck.step", stage=name, status="ongoing")
    last = ""
    for attempt in range(1, cfg.precheck_retries + 1):
        try:
            detail = fn() or "ok"
            log.info("precheck.step", stage=name, status="ok", attempt=attempt, detail=detail)
            return detail
        except PrecheckError as e:
            last = str(e)
        except Exception as e:  # noqa: BLE001 - any failure is a failed stage
            last = f"{type(e).__name__}: {e}"
        if attempt < cfg.precheck_retries:
            log.warn("precheck.step", stage=name, status="retry", attempt=attempt, error=last[:200])
            time.sleep(cfg.precheck_retry_sleep)
    log.error("precheck.step", stage=name, status="failed", attempts=cfg.precheck_retries, error=last[:300])
    svc.alerts.raise_(f"precheck.{name}", "critical", f"Startup precheck failed: {name}",
                      f"The '{name}' stage failed {cfg.precheck_retries} attempts: {last[:300]}. Startup is blocked.")
    svc.alerts.flush()
    raise PrecheckError(f"{name}: {last}")


# ---- read-only stages (each returns a detail string or raises) ----

def _stage_config(svc) -> str:
    rep = config_report(svc.cfg)
    if rep["missing_required"]:
        raise PrecheckError(f"missing required: {', '.join(rep['missing_required'])}")
    extra = f"; degraded: {len(rep['degraded'])}" if rep["degraded"] else ""
    return f"state={rep['state']}{extra}"


def _stage_database(svc) -> str:
    db = svc.db
    db.set_meta("precheck:probe", str(time.time()))
    if db.get_meta("precheck:probe") is None:
        raise PrecheckError("meta write/read-back failed")
    runs = db.q1("SELECT COUNT(*) AS n FROM runs")["n"]
    return f"read-write ok, {runs} run(s) on record"


def _stage_wallets(svc) -> str:
    from . import accounts as A
    w = svc.ctx.wallets
    if not w:
        raise PrecheckError("no wallets derived")
    return f"{len(w)} accounts, first {w[0].address}, fingerprint {A.population_fingerprint(w)[:16]}"


def _stage_l1(svc) -> str:
    cfg, l1 = svc.cfg, svc.ctx.l1
    cid = l1.chain_id()
    if cid != cfg.chain_id:
        raise PrecheckError(f"chain id {cid} != configured {cfg.chain_id}")
    return f"chain {cid}, head block {l1.block_number()}"


def _stage_contracts(svc) -> str:
    cfg, l1 = svc.cfg, svc.ctx.l1
    for addr, label in ((cfg.input_box, "InputBox"), (cfg.erc20_portal, "Erc20Portal"), (cfg.token, "token")):
        if len(l1._call(lambda w3, a=addr: w3.eth.get_code(a))) == 0:
            raise PrecheckError(f"no code at {label} {addr}")
    # l1.token is a prebuilt contract object; L1._c rebinds it to the live endpoint (it reads
    # contract.address/.abi, so it must be the contract, not the plain address string).
    dec = l1._call(lambda w3: l1._c(w3, l1.token).functions.decimals().call())
    if dec != 6:
        raise PrecheckError(f"token decimals {dec}, the bot assumes 6")
    return "InputBox, portal and token present; token has 6 decimals"


def _stage_funder(svc) -> str:
    l1, funder = svc.ctx.l1, svc.ctx.funder
    bal = l1.eth_balance(funder.address)
    return f"{funder.address} holds {bal / 1e18:.5f} ETH"


def _stage_app(svc) -> str:
    cfg, l1 = svc.cfg, svc.ctx.l1
    if len(l1._call(lambda w3: w3.eth.get_code(cfg.app_address))) == 0:
        raise PrecheckError(f"no contract at app {cfg.app_address}")
    if l1.is_foreclosed():
        raise PrecheckError("application is foreclosed")
    el, sp = l1.consensus_timing()
    return f"deployed, not foreclosed, epoch length {el}, claim staging {sp} blocks"


def _stage_node(svc) -> str:
    cfg, node = svc.cfg, svc.ctx.node
    a = node.application()
    processed = node.processed_input_count()
    supply, at = node.ledger_total_supply(cfg.token)
    return f"status {a.get('status')}, processed {processed} inputs, ledger supply {supply} (at input {at})"


def _stage_sequencer(svc) -> str:
    cfg, seq = svc.cfg, svc.ctx.seq
    d = seq.domain()
    if d.get("chainId") != cfg.chain_id or str(d.get("verifyingContract", "")).lower() != cfg.app_address.lower():
        raise PrecheckError(f"/domain {d} is not chain {cfg.chain_id} / app {cfg.app_address}")
    fee = seq.fee()
    egress = ""
    if seq.egress:
        try:
            seq.readyz()
            egress = "; egress /readyz ok"
        except Exception as e:  # noqa: BLE001
            raise PrecheckError(f"egress /readyz failed (wrong port? expected the internal listener): {e}")
    return f"/domain ok ({d.get('name')} v{d.get('version')}), /fee {fee.get('fee')}{egress}"


# ---- write stage: the end-to-end input round-trip ----

def _stage_input_roundtrip(svc) -> str:
    """Attach (build the model), inject one precheck session (a deposit + a sequencer transfer) due
    now, then pump the service's normal iteration until the node has processed the new input(s) and
    the sequencer op was accepted -- or the timeout elapses. Spends gas and sends real transactions.
    Reuses the production send path so it proves exactly what the bot does in steady state."""
    cfg, ctx, db = svc.cfg, svc.ctx, svc.db
    if not svc._attach_run():
        raise PrecheckError(f"cannot attach to the app: {ctx.paused_reason or 'unknown'}")

    before = ctx.node.processed_input_count()
    uo_before = db.q1("SELECT COALESCE(MAX(id), 0) AS m FROM user_ops WHERE run_id=?", (ctx.run_id,))["m"]
    now_v = ctx.clock.now()
    # one account pays another of our own accounts: a deposit (L1 input) that funds the frame fee,
    # then a signed transfer (a sequencer user op). If there is only one account, just a deposit.
    has_peer = cfg.account_count > 1
    intent, cp, n_inputs = ("topup_pay", 1, 2) if has_peer else ("topup", None, 1)
    db.x("INSERT INTO sessions(run_id,date,planned_at,slot,intent,counterparty,planned_inputs,origin,status) "
         "VALUES(?,?,?,?,?,?,?,'precheck','planned')",
         (ctx.run_id, utc_date(now_v).isoformat(), now_v, 0, intent, cp, n_inputs))
    svc.log.info("precheck.step", stage="input_roundtrip", status="submitting",
                 detail=f"injected precheck session slot 0 intent={intent}")

    deadline = time.time() + cfg.precheck_input_timeout
    processed = before
    op_ok = 0
    while time.time() < deadline:
        try:
            svc._iteration()
        except RpcUnavailable:
            pass
        svc.health.beat(True, svc._status())  # keep the liveness endpoint fresh during a long wait
        processed = ctx.node.processed_input_count()
        op_ok = db.q1("SELECT COUNT(*) AS n FROM user_ops WHERE run_id=? AND id>? AND status IN ('soft','executed')",
                      (ctx.run_id, uo_before))["n"]
        deposit_done = processed > before
        seq_done = (not has_peer) or op_ok > 0
        if deposit_done and seq_done:
            return (f"node processed {before}->{processed}" +
                    (f", sequencer op accepted ({op_ok})" if has_peer else " (deposit only; single account)"))
        time.sleep(3)
    raise PrecheckError(f"input not processed within {cfg.precheck_input_timeout:.0f}s "
                        f"(node {before}->{processed}, sequencer ops accepted {op_ok})")
