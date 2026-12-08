"""Unit tests: derivation, encodings, the schedule, alerts, the Discord outbox (the fold: test_fold.py)."""
import json
import os
import shutil
import threading
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from qatraffic import accounts as A
from qatraffic import config as cfgmod
from qatraffic import contracts as C
from qatraffic.alerts import Alerts
from qatraffic.db import DB
from qatraffic.events import EventLog, scrub
from qatraffic.notify import Outbox
from qatraffic.personas import build_population
from qatraffic.schedule import MIN_GAP_S, day_target, exec_delay, plan_day
from qatraffic.personas import rng_for

ENTROPY = bytes.fromhex("5b0d8e0c7a3f0c1e9a7b2c4d6e8f10213243546576879809a1b2c3d4e5f60718")


def make_cfg(tmp_path, **over):
    env = {"QA_TRAFFIC_HOME": str(tmp_path), "QA_TRAFFIC_ENTROPY": ENTROPY.hex()}
    env.update(over)
    return cfgmod.load(env, require_secrets=False)


# ---------------------------------------------------------------- accounts
def test_bip39_vector():
    A.bip39_vector_check()


def test_derivation_is_deterministic_and_matches_cast():
    w1 = A.derive(ENTROPY, 0, 5)
    w2 = A.derive(ENTROPY, 0, 5)
    assert [w.address for w in w1] == [w.address for w in w2]
    assert len({w.address for w in w1}) == 5
    assert A.derive(ENTROPY, 3, 1)[0].address == w1[3].address
    if shutil.which("cast") or os.path.exists(os.path.expanduser("~/.foundry/bin/cast")):
        assert A.cast_crosscheck(ENTROPY, w1) == 5
    assert "key" not in repr(w1[0])


def test_wallet_crosscheck_modes(monkeypatch):
    # Make cast look absent (the minimal-container case) without disturbing anything else: no PATH
    # hit, and the ~/.foundry fallback resolves to a path that does not exist.
    monkeypatch.setattr(A.shutil, "which", lambda _: None)
    monkeypatch.setattr(A.os.path, "expanduser", lambda _p: "/nonexistent/qatraffic-no-cast")

    # off and auto both succeed without cast (BIP-39 vector + Python derivation still verify)
    assert len(A.load_wallets(ENTROPY, 0, 3, crosscheck="off")) == 3

    class _Log:
        warned = False
        def warn(self, *a, **k): self.warned = True
    lg = _Log()
    assert len(A.load_wallets(ENTROPY, 0, 3, crosscheck="auto", log=lg)) == 3
    assert lg.warned  # auto warns when cast is missing

    # require hard-fails when cast is missing; an unknown mode is rejected
    with pytest.raises(A.SelfCheckError):
        A.load_wallets(ENTROPY, 0, 3, crosscheck="require")
    with pytest.raises(A.SelfCheckError):
        A.load_wallets(ENTROPY, 0, 1, crosscheck="sometimes")


def test_config_rejects_bad_entropy(tmp_path):
    with pytest.raises(cfgmod.ConfigError):
        make_cfg(tmp_path, QA_TRAFFIC_ENTROPY="00" * 32)
    with pytest.raises(cfgmod.ConfigError):
        make_cfg(tmp_path, QA_TRAFFIC_ENTROPY="abcd")
    with pytest.raises(cfgmod.ConfigError):
        make_cfg(tmp_path, QA_TRAFFIC_INVALID_RATE="0.2")


def test_webhook_read_from_other_env_file_only_that_key(tmp_path):
    f = tmp_path / "other.env"
    f.write_text("SMTP_PASSWORD=hunter2\nDISCORD_WEBHOOK_URL=https://discord.example/api/webhooks/1/zq9WebhookSecret\nX=1\n")
    cfg = make_cfg(tmp_path, QA_TRAFFIC_DISCORD_ENV_FILE=str(f))
    assert cfg.discord_webhook_url.endswith("/1/zq9WebhookSecret")
    assert "hunter2" not in repr(cfg) and "zq9WebhookSecret" not in repr(cfg)
    assert ENTROPY.hex() not in repr(cfg)


# ---------------------------------------------------------------- encodings
def test_selectors_match_libcma():
    assert C.selector(C.SIG_TRANSFER_ERC20).hex() == "03d61dcd"
    assert C.selector(C.SIG_WITHDRAW_ERC20).hex() == "4f94d342"
    assert C.VOUCHER_SEL.hex() == "237a816f"
    assert C.selector("depositErc20Tokens(address,address,uint256,bytes)").hex() == "766afa3a"


def test_only_modelled_inputs_are_sent():
    # anything else would be echoed by the app as a notice instead of executed
    for payload in (C.selector("withdrawErc20Safe(address,address,uint256,bytes)") + b"\x00" * 128,
                    C.selector("WithdrawEther(uint256,bytes)") + b"\x00" * 96, b"\x42", b""):
        with pytest.raises(RuntimeError):
            C.assert_allowed_input(payload)
    C.assert_allowed_input(C.encode_withdraw("0x" + "11" * 20, 5))
    C.assert_allowed_input(C.encode_transfer("0x" + "11" * 20, "0x" + "22" * 20, 5))


def test_account_id_and_transfer_encoding():
    addr = "0x" + "ab" * 20
    assert C.account_id(addr) == b"\x00" * 12 + bytes.fromhex("ab" * 20)
    p = C.encode_transfer("0x" + "11" * 20, addr, 123)
    assert p[:4].hex() == "03d61dcd" and p[4 + 32 + 12:4 + 64] == bytes.fromhex("ab" * 20)


def test_decode_vouchers():
    from eth_abi import encode
    token, to = "0x" + "22" * 20, "0x" + "33" * 20
    inner = C.ERC20_TRANSFER_SEL + encode(["address", "uint256"], [to, 7])
    raw = C.VOUCHER_SEL + encode(["address", "uint256", "bytes"], [token, 0, inner])
    d = C.decode_output(raw)
    assert d.kind == "voucher" and d.token.lower() == token and d.receiver.lower() == to and d.amount == 7
    safe = "0x" + "44" * 20
    inner = C.SAFE_TRANSFER_SEL + encode(["address", "address", "uint256"], [token, to, 9])
    raw = C.DELEGATE_CALL_VOUCHER_SEL + encode(["address", "bytes"], [safe, inner])
    d = C.decode_output(raw)
    assert d.kind == "delegate_call_voucher" and d.destination.lower() == safe and d.amount == 9
    assert C.decode_output(b"\x01\x02").kind == "unknown"


def test_revert_decoding():
    from eth_abi import encode
    data = C.selector("InvalidOutputsMerkleRoot(bytes32)") + encode(["bytes32"], [b"\x01" * 32])
    assert C.decode_revert(data).startswith("InvalidOutputsMerkleRoot")


# ---------------------------------------------------------------- schedule
def _plan_month(tmp_path, days=30, count=60, **over):
    cfg = make_cfg(tmp_path, QA_TRAFFIC_ACCOUNT_COUNT=str(count), **over)
    wallets = A.derive(ENTROPY, 0, count)
    seed = A.sub_seed(ENTROPY, "plan")
    profiles = build_population(A.sub_seed(ENTROPY, "population"), count, initial_active_share=0.6, onboarding_days=21,
                                tip_min_gwei=0.001, tip_max_gwei=0.05, l1_share=0.15)
    start = date(2026, 11, 4)
    out = []
    for k in range(days):
        d = start + timedelta(days=k)
        target, _, _ = day_target(cfg, seed, d, k)
        out.append((d, target, plan_day(cfg, seed, d, start, profiles, target)))
    return cfg, profiles, out


def test_daily_floor_every_hour_and_determinism(tmp_path):
    cfg, profiles, month = _plan_month(tmp_path)
    hours = [0] * 24
    for d, target, ss in month:
        planned = sum(s.planned_inputs for s in ss)
        assert planned >= cfg.daily_min, (d, planned)
        assert planned <= cfg.busy_day_max + 6
        for s in ss:
            hours[datetime.fromtimestamp(s.planned_at, timezone.utc).hour] += s.planned_inputs
    assert min(hours) > 0.02 * sum(hours) / 24 * 24 / 24, hours  # every UTC hour has traffic
    assert min(hours) >= 0.35 * (sum(hours) / 24)
    _, _, again = _plan_month(tmp_path)
    assert [(s.planned_at, s.slot, s.intent) for s in month[3][2]] == [(s.planned_at, s.slot, s.intent) for s in again[3][2]]
    # days differ from each other
    assert [s.slot for s in month[1][2]][:20] != [s.slot for s in month[2][2]][:20]


def test_no_user_double_session_and_late_joiners(tmp_path):
    cfg, profiles, month = _plan_month(tmp_path, days=21)
    for _, _, ss in month:
        by = {}
        for s in ss:
            for t in by.get(s.slot, []):
                assert abs(t - s.planned_at) >= MIN_GAP_S - 1
            by.setdefault(s.slot, []).append(s.planned_at)
    first_day = {s.slot for s in month[0][2]}
    later = {p.slot for p in profiles if p.onboard_day > 0}
    assert not (first_day & later), "a late joiner acted on day 0"
    assert later & {s.slot for _, _, ss in month[10:] for s in ss}, "late joiners never show up"


def test_exec_delay_within_deadline(tmp_path):
    profiles = build_population(A.sub_seed(ENTROPY, "population"), 60, initial_active_share=0.6, onboarding_days=21,
                                tip_min_gwei=0.001, tip_max_gwei=0.05, l1_share=0.15)
    base = datetime(2026, 11, 5, tzinfo=timezone.utc).timestamp()
    for i in range(2000):
        rng = rng_for(b"x", i)
        p = profiles[i % 60]
        d = exec_delay(rng, p, base + i * 997, 24)
        assert 0 < d <= 24 * 3600 - 600


# ---------------------------------------------------------------- alerts + outbox
class _Hook(BaseHTTPRequestHandler):
    calls = []
    fail_first = 0

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        _Hook.calls.append((self.headers.get("Content-Type"), body))
        if _Hook.fail_first > 0:
            _Hook.fail_first -= 1
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"retry_after": 0.01}')
            return
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture
def hook():
    srv = HTTPServer(("127.0.0.1", 0), _Hook)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    _Hook.calls = []
    yield f"http://127.0.0.1:{srv.server_port}/api/webhooks/1/secret"
    srv.shutdown()


def test_alert_lifecycle_and_discord_delivery(tmp_path, hook, monkeypatch):
    db = DB(tmp_path / "s.sqlite3")
    log = EventLog(tmp_path / "logs", stdout=open(os.devnull, "w"))
    ob = Outbox(db, log, hook, "[t]")
    al = Alerts(db, log, ob, repeat_hours=6)
    al.raise_("rpc.l1", "warning", "L1 down", "x")
    al.raise_("rpc.l1", "warning", "L1 down", "x again")  # suppressed: same alert, inside the repeat window
    al.flush()
    ob.flush()
    assert len(_Hook.calls) == 1
    body = json.loads(_Hook.calls[0][1])
    assert body["content"].startswith("[t]") and "WARNING" in body["embeds"][0]["title"]
    al.raise_("rpc.l1", "critical", "L1 down", "worse")  # escalation goes out at once
    al.resolve("rpc.l1", "back")
    al.flush()
    ob.flush()
    titles = [e["title"] for c in _Hook.calls[1:] for e in json.loads(c[1])["embeds"]]
    assert any("ESCALATED" in t for t in titles) and any("RESOLVED" in t for t in titles)
    # 429 is retried after retry_after, nothing is lost
    _Hook.fail_first = 1
    ob.lifecycle("t", "b")
    ob.flush()
    assert ob.pending_count() == 1
    import time
    time.sleep(0.6)
    ob.flush()
    assert ob.pending_count() == 0
    # attachments go out as multipart with payload_json
    ob.report("r", "d", [("a", "b", True)], ("report.json", "{}"))
    ob.flush()
    assert _Hook.calls[-1][0].startswith("multipart/form-data")
    # the webhook token never reaches the event log
    logs = "".join(p.read_text() for p in (tmp_path / "logs").glob("*.jsonl"))
    assert "secret" not in logs


def test_stale_firing_alerts_pruned_but_resolution_kept(tmp_path, hook):
    # An alert fires and resolves while Discord is unreachable, so both messages sit queued. On
    # reconnect the stale *firing* message is moot (its key already resolved) and must be dropped,
    # but the resolution still goes out so the timeline closes. (A fresh escalate->resolve inside
    # one drain is the opposite case and is covered by test_alert_lifecycle_and_discord_delivery.)
    db = DB(tmp_path / "s.sqlite3")
    log = EventLog(tmp_path / "logs", stdout=open(os.devnull, "w"))
    ob = Outbox(db, log, hook, "[t]")
    al = Alerts(db, log, ob, repeat_hours=6)
    al.raise_("rpc.l1", "warning", "L1 down", "x")
    al.flush()
    al.resolve("rpc.l1", "back")
    al.flush()
    # age the queued firing message past the backlog threshold without delivering it yet
    db.x("UPDATE outbox SET created_at = created_at - ? WHERE kind='alert'", (Outbox.STALE_AFTER_S + 60,))
    ob.flush(max_messages=50)
    titles = [e["title"] for c in _Hook.calls for e in json.loads(c[1]).get("embeds", [])]
    assert not any(t.startswith("WARNING") for t in titles)   # stale firing message dropped
    assert any(t.startswith("RESOLVED") for t in titles)      # resolution still delivered
    assert ob.pending_count() == 0


def test_outbox_paces_sends_under_rate_limit(tmp_path, hook, monkeypatch):
    # A burst -- the startup-precheck embeds, or a reconnect backlog -- is paced so successive
    # webhook POSTs are >= MIN_SEND_INTERVAL_S apart, keeping it under Discord's per-webhook burst
    # limit. Pacing must hold even when messages are enqueued and flushed one at a time (exactly
    # how the precheck streams its stages). Sleep is stubbed so the test is instant.
    db = DB(tmp_path / "s.sqlite3")
    log = EventLog(tmp_path / "logs", stdout=open(os.devnull, "w"))
    ob = Outbox(db, log, hook, "[t]")
    _Hook.fail_first = 0
    slept = []
    monkeypatch.setattr("qatraffic.notify.time.sleep", lambda s: slept.append(s))
    for i in range(4):
        ob.lifecycle(f"stage {i}", "ok")
        ob.flush(max_messages=1)
    assert len(_Hook.calls) == 4                              # every message still delivered
    paced = [s for s in slept if s > 0]
    assert len(paced) == 3                                    # first send immediate, next three paced
    assert all(0.3 <= s <= ob.MIN_SEND_INTERVAL_S + 0.01 for s in paced)
    # pacing can be turned off
    ob2 = Outbox(db, log, hook, "[t]")
    ob2.MIN_SEND_INTERVAL_S = 0
    slept.clear()
    for i in range(3):
        ob2.lifecycle(f"x{i}", "ok")
        ob2.flush(max_messages=1)
    assert [s for s in slept if s > 0] == []                  # no pacing sleeps when disabled


def test_scrub():
    assert "<url>" in scrub("failed https://eth-sepolia.example/v3/abcdef")
    assert "<hex32>" in scrub("key 0x" + "ab" * 32)


def test_seq_nonce_hint_overrides_broken_endpoint(tmp_path, monkeypatch):
    # /tx is authoritative about an account's nonce; /nonce can disagree with it (observed returning
    # 0 for an account /tx rejected at a higher nonce). The client must be able to drive the signing
    # nonce from /tx feedback and from its own accepted ops, not solely from /nonce -- that is what
    # self-heals the seq.rejections / "got 0" loop without any DB access.
    from qatraffic.seqclient import Sequencer, SeqRejected

    cfg = make_cfg(tmp_path, QA_TRAFFIC_SEQUENCER_URL="http://seq.invalid")
    db = DB(tmp_path / "s.sqlite3")
    log = EventLog(tmp_path / "logs", stdout=open(os.devnull, "w"))
    s = Sequencer(cfg, db, log)

    server = {"next_nonce": 0}   # the endpoint is stuck at 0 for everyone
    monkeypatch.setattr(s, "_req", lambda *a, **k: type("R", (), {"json": staticmethod(lambda: server)})())
    addr = "0xAbC0000000000000000000000000000000000001"

    assert s.next_nonce(addr) == 0                      # nothing learned yet: trust the endpoint
    # a /tx rejection carries the authoritative expected nonce
    assert SeqRejected(422, "EXECUTION_REJECTED", "bad nonce: expected 3, got 0").expected_nonce == 3
    s.learn_nonce(addr, 3)
    assert s.next_nonce(addr) == 3                       # hint wins over the broken 0
    assert s.next_nonce(addr.lower()) == 3              # case-insensitive
    s.observe_accept(addr, 3)                            # our op at 3 landed -> next is 4
    assert s.next_nonce(addr) == 4
    s.learn_nonce(addr, 2)                               # /tx is authoritative even downward (rollback)
    assert s.next_nonce(addr) == 2
    server["next_nonce"] = 9                              # a recovered endpoint above the hint wins
    assert s.next_nonce(addr) == 9


def test_config_report_classifies_and_hides_secrets(tmp_path):
    # The boot-time self-report: fully configured / idle / blocked, plus which vars are missing,
    # and never a secret value in the output.
    from qatraffic.preflight import config_report

    # no app address -> idle (valid config, waits on purpose), not blocked
    rep = config_report(make_cfg(tmp_path))
    assert rep["state"] == "idle" and rep["ready"] is True and rep["app_configured"] is False
    assert any("funder" in d for d in rep["degraded"])
    assert rep["present"]["entropy"] == "set" and rep["present"]["funder_key"] == "unset"

    # app set but the required endpoints are absent -> blocked, naming the exact vars
    rep2 = config_report(make_cfg(tmp_path, QA_TRAFFIC_APP_ADDRESS="0x" + "ab" * 20))
    assert rep2["state"] == "blocked" and rep2["ready"] is False
    assert "QA_TRAFFIC_SEQUENCER_URL" in rep2["missing_required"]
    assert "QA_TRAFFIC_NODE_RPC_URL" in rep2["missing_required"]
    assert "QA_TRAFFIC_NODE_INSPECT_URL" in rep2["missing_required"]

    # a configured secret is reported as "set", never echoed
    secret = "11" * 32
    rep3 = config_report(make_cfg(tmp_path, QA_TRAFFIC_FUNDER_KEY="0x" + secret))
    assert rep3["present"]["funder_key"] == "set"
    assert secret not in json.dumps(rep3)


def test_seq_readyz_404_flags_wrong_port(tmp_path):
    # An egress URL pointed at the ingress port returns 404 on /readyz; the client surfaces that as
    # a SeqRejected(404) so the service can raise the "egress URL misconfigured" alert.
    from qatraffic.seqclient import Sequencer, SeqRejected

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            code = 404 if self.path.split("?")[0] == "/readyz" else 200
            body = b'{"ok": false}' if code == 404 else b'{"ok": true}'
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{port}"
        cfg = make_cfg(tmp_path, QA_TRAFFIC_SEQUENCER_URL=base, QA_TRAFFIC_SEQUENCER_EGRESS_URL=base)
        db = DB(tmp_path / "s.sqlite3")
        log = EventLog(tmp_path / "logs", stdout=open(os.devnull, "w"))
        seq = Sequencer(cfg, db, log)
        with pytest.raises(SeqRejected) as ei:
            seq.readyz()
        assert ei.value.status == 404
    finally:
        srv.shutdown()


def test_precheck_disabled_is_noop(tmp_path):
    from types import SimpleNamespace
    from qatraffic import precheck as P
    log = EventLog(tmp_path / "logs", stdout=open(os.devnull, "w"))
    svc = SimpleNamespace(cfg=SimpleNamespace(startup_precheck=False), log=log)
    P.run_startup_precheck(svc)  # off -> returns immediately, touches nothing else


def _fake_svc(tmp_path):
    from types import SimpleNamespace
    raised = []
    return SimpleNamespace(
        cfg=SimpleNamespace(precheck_retries=3, precheck_retry_sleep=0.0),
        log=EventLog(tmp_path / "logs", stdout=open(os.devnull, "w")),
        alerts=SimpleNamespace(raise_=lambda *a, **k: raised.append(a[0]), flush=lambda: None),
    ), raised


def test_precheck_stage_retries_then_blocks(tmp_path):
    from qatraffic import precheck as P
    svc, raised = _fake_svc(tmp_path)
    calls = {"n": 0}

    def always_fail():
        calls["n"] += 1
        raise RuntimeError("backend down")

    with pytest.raises(P.PrecheckError):
        P._run_stage(svc, "l1_rpc", always_fail)
    assert calls["n"] == 3                       # retried exactly precheck_retries times
    assert "precheck.l1_rpc" in raised           # a blocking alert was raised


def test_precheck_stage_recovers_within_retries(tmp_path):
    from qatraffic import precheck as P
    svc, raised = _fake_svc(tmp_path)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 2:
            raise RuntimeError("transient")
        return "reachable"

    assert P._run_stage(svc, "l1_rpc", flaky) == "reachable"
    assert calls["n"] == 2
    assert raised == []                          # recovered -> no alert, no block


def test_precheck_streams_to_discord(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from qatraffic import precheck as P
    posts = []
    flushes = {"n": 0}
    outbox = SimpleNamespace(enabled=True,
                             lifecycle=lambda title, body, fields=None: posts.append((title, fields)),
                             flush=lambda: flushes.__setitem__("n", flushes["n"] + 1))
    svc = SimpleNamespace(
        cfg=SimpleNamespace(startup_precheck=True, precheck_discord=True, precheck_retries=1,
                            precheck_retry_sleep=0.0, chain_id=31337, app_address="0xapp"),
        log=EventLog(tmp_path / "logs", stdout=open(os.devnull, "w")),
        alerts=SimpleNamespace(outbox=outbox, raise_=lambda *a, **k: None, flush=lambda: None),
    )
    monkeypatch.setattr(P, "_stages", lambda s: [("config", lambda: "state=ready"),
                                                 ("funder", None),  # skipped stage: not posted
                                                 ("l1_rpc", lambda: "chain 31337")])
    P.run_startup_precheck(svc)
    titles = [t for t, _ in posts]
    assert titles[0].startswith("⏳ Startup precheck started")
    assert "✅ config" in titles and "✅ l1_rpc" in titles      # one live line per passing stage
    assert not any(t == "✅ funder" for t in titles)            # skipped stages are not posted
    assert titles[-1].startswith("✅ Startup precheck passed")  # final summary
    assert flushes["n"] == len(posts)                          # each post flushed live

    # with precheck_discord off, nothing is sent
    posts.clear(); flushes["n"] = 0
    svc.cfg.precheck_discord = False
    P.run_startup_precheck(svc)
    assert posts == [] and flushes["n"] == 0
