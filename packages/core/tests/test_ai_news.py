from datetime import datetime, timedelta, UTC
from decimal import Decimal
from types import SimpleNamespace
import pytest
from traider.services import ai_news as ai
from traider.errors import ProviderUnavailableError

NOW=datetime(2026,12,18,12,tzinfo=UTC)
URLS=["https://issuer.example/news","https://exchange.example/news"]
SOURCES=[{"url":u,"title":u} for u in URLS]

def decision(**kwargs):
    return ai.Decision(**(dict(ticker="SBER",action="buy",confidence=.9,event_at=NOW.isoformat(),reason="Событие",evidence=URLS)|kwargs))

def test_signal_evidence():
    assert ai.approved(decision(),{"SBER"},SOURCES,NOW)
    for d in (decision(confidence=.4),decision(ticker="GAZP"),decision(action="hold"),
              decision(event_at=(NOW+timedelta(seconds=1)).isoformat()),
              decision(event_at=(NOW-timedelta(days=3)).isoformat()),decision(evidence=URLS[:1]),
              decision(evidence=[URLS[0],"https://fake.example/news"])):
        assert not ai.approved(d,{"SBER"},SOURCES,NOW)

def test_no_future_fill():
    bar={"ts":NOW,"available_at":NOW+timedelta(minutes=5),"low":99,"high":101}
    assert ai.eligible_fill(bar,NOW,NOW+timedelta(minutes=5),"buy",Decimal(100))
    assert not ai.eligible_fill(bar,NOW+timedelta(seconds=1),NOW+timedelta(minutes=5),"buy",Decimal(100))
    assert not ai.eligible_fill(bar,NOW,NOW+timedelta(minutes=4),"sell",Decimal(100))
    assert not ai.eligible_fill(bar,NOW,NOW+timedelta(minutes=5),"sell",Decimal(102))

def test_api_default_off(client,monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY",raising=False)
    status=client.get("/api/v1/ai/status").json()
    assert status["config"]["paper"] is False
    assert status["live_trading"] is False
    assert not status["provider"]["configured"]
    assert client.post("/api/v1/ai/scan").status_code==503
    assert client.post("/api/v1/ai/settings",json={"paper":True}).status_code>=400
    assert client.post("/api/v1/ai/settings",json={"monitoring":True,"tickers":["sber"]}).json()["tickers"]==["SBER"]
    monkeypatch.setenv("OPENAI_API_KEY","test-secret")
    assert "test-secret" not in client.get("/api/v1/ai/status").text

def response(text, urls=()):
    return {"output":[{"type":"message","content":[{"type":"output_text","text":text,"annotations":[{"type":"url_citation","url":u,"title":u} for u in urls]}]}]}

def test_analysis_only_no_orders(data_dir,monkeypatch):
    import json
    ai.save_config(ai.AiNewsConfig(tickers=["SBER"]))
    monkeypatch.setattr(ai,"market_rows",lambda _: [{"secid":"SBER","name":"Сбер","instrument_id":"i"}])
    monkeypatch.setattr(ai,"utc_now",lambda: NOW)
    responses=iter([response("Событие",URLS),response(json.dumps({"decisions":[decision().model_dump()]}))])
    monkeypatch.setattr(ai,"_request",lambda _: next(responses))
    monkeypatch.setattr(ai,"make_order",lambda *_: pytest.fail("paper disabled"))
    result=ai.scan(SimpleNamespace(progress=lambda *a,**k:None,check_cancelled=lambda:None))
    assert result["decisions"][0]["approved"]
    assert result["decisions"][0]["execution"]["status"]=="analysis"
    assert result["sources"]==SOURCES

def test_refusal():
    with pytest.raises(ProviderUnavailableError):
        ai.decode_output({"output":[{"type":"message","content":[{"type":"refusal"}]}]})

def test_paper_order_and_fill(client,monkeypatch):
    from traider.db import get_databases
    from traider.oms.risk import upsert_instrument_rule
    from traider.services.bootstrap import ensure_default_account, seed_risk_profiles
    seed_risk_profiles(); ensure_default_account()
    db=get_databases()
    now=datetime.now(UTC)
    row={"instrument_id":"test-ai","secid":"SBER","lot_size":1,"price_step":"0.01"}
    db.market.execute("INSERT INTO instruments(instrument_id,secid,board,trading_status,discovered_at,updated_at) VALUES(?,?,?,?,?,?)",
                      ("test-ai","SBER","TQBR","T",now.isoformat(),now.isoformat()))
    upsert_instrument_rule(instrument_id="test-ai",lot_size=1,source="manual-expert")
    cfg=ai.save_config(ai.AiNewsConfig(monitoring=True,paper=True,tickers=["SBER"],max_order_rub=1000))
    monkeypatch.setattr(ai,"_bars",lambda _: [{"ts":now-timedelta(minutes=6),"available_at":now-timedelta(minutes=1),"close":100.0}])
    result=ai.make_order(decision(),row,cfg)
    assert result["status"]=="submitted",result
    order=db.oms.query_one("SELECT * FROM orders WHERE order_id=?",(result["order_id"],))
    created=datetime.fromisoformat(order["created_at"].replace("Z","+00:00"))
    bar={"ts":created+timedelta(seconds=1),"available_at":created+timedelta(minutes=6),"low":99,"high":101,"volume":100000}
    monkeypatch.setattr(ai,"_bars",lambda _: [bar])
    monkeypatch.setattr(ai,"utc_now",lambda: created+timedelta(minutes=7))
    fills=ai.scheduled_settle()["fills"]
    assert fills and fills[0]["status"]=="filled"
    assert ai.scheduled_settle()["fills"]==[]
    assert db.oms.scalar("SELECT simulated FROM fills WHERE order_id=?",(result["order_id"],))==1
