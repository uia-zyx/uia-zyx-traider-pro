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
    d=decision().model_dump()
    responses=iter([response("Событие",URLS),
      *[response(json.dumps({"summary":"Мнение","decisions":[d]})) for _ in range(3)],
      response(json.dumps({"summary":"План","decisions":[dict(d,target_weight=.1)]})),
      response(json.dumps({"summary":"Риск","decisions":[d]}))])
    monkeypatch.setattr(ai,"_bars",lambda _: [])
    monkeypatch.setattr(ai,"_request",lambda _: next(responses))
    monkeypatch.setattr(ai,"make_order",lambda *_: pytest.fail("paper disabled"))
    result=ai.scan(SimpleNamespace(progress=lambda *a,**k:None,check_cancelled=lambda:None,emit=lambda *a,**k:None))
    assert result["decisions"][0]["approved"]
    assert result["decisions"][0]["execution"]["status"]=="analysis"
    assert result["sources"]==SOURCES
    assert len(result["discussion"])==6
    assert len(result["decisions"][0]["votes"])==5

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

def test_council_dissent_and_risk_veto():
    from traider.services.ai_council import Plan, consensus
    d=decision()
    plan=Plan(**d.model_dump(),target_weight=.4)
    members={"technical":[d],"catalyst":[d],"critic":[decision(action="hold")],"portfolio":[plan],"risk":[d]}
    allowed,_,votes=consensus(plan,members,SOURCES,{"SBER"},NOW)
    assert allowed and votes[2]["action"]=="hold"
    members["risk"]=[decision(action="hold")]
    assert not consensus(plan,members,SOURCES,{"SBER"},NOW)[0]
    members["risk"]=[d]
    members["catalyst"]=[decision(confidence=.2)]
    assert not consensus(plan,members,SOURCES,{"SBER"},NOW)[0]

def test_council_portfolio_privacy():
    from traider.services.ai_council import compact_portfolio
    snapshot={"cash":"750000","book_equity":"1000000","buying_power":"740000","positions":[
        {"ticker":"SBER","weight":.25,"ai_quantity":10,"mixed":False,"book_value":"250000"}]}
    compact=compact_portfolio(snapshot)
    assert compact["positions"][0]["weight"]==.25
    assert "750000" not in str(compact) and "250000" not in str(compact)

def test_bcs_read_only_account_selection(client,monkeypatch):
    from traider.services import bcs_read
    monkeypatch.delenv("BCS_REFRESH_TOKEN",raising=False)
    assert client.post("/api/v1/ai/settings",json={"account":"bcs","monitoring":True,"paper":True,"all_market":True}).status_code>=400
    assert client.post("/api/v1/ai/settings",json={"account":"bcs","all_market":True}).status_code==200
    s=client.get("/api/v1/ai/status").json()
    assert s["config"]["account"]=="bcs"
    assert not s["portfolio"]["available"] and not s["bcs"]["configured"]
    assert s["portfolio"]["book_equity"] is None
    assert client.post("/api/v1/ai/bcs/refresh").json()["available"] is False
    result=bcs_read.normalize({"positions":[{"ticker":"SBER","quantity":100,"currentValueRub":30000,"portfolioShare":15,"term":"T1","agreementId":"private-id"}]})
    assert result["positions"][0]["weight"]==.15
    assert result["positions"][0]["book_value"]=="30000"
    assert "private-id" not in str(result)

def test_bcs_http_read_scope(monkeypatch):
    from traider.services import bcs_read as b
    calls=[]
    class Client:
        def __init__(self,**kwargs):assert kwargs["follow_redirects"] is False
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def post(self,url,**kwargs):
            calls.append(("POST",url))
            assert url==b.AUTH and kwargs["data"]["client_id"]=="trade-api-read"
            return SimpleNamespace(raise_for_status=lambda:None,json=lambda:{"access_token":"access-secret","expires_in":86400})
        def get(self,url,**kwargs):
            calls.append(("GET",url))
            assert url==b.PORTFOLIO and kwargs["headers"]["Authorization"]=="Bearer access-secret"
            return SimpleNamespace(raise_for_status=lambda:None,json=lambda:{"positions":[]})
    monkeypatch.setenv("BCS_REFRESH_TOKEN","refresh-test-secret")
    monkeypatch.setattr(b.httpx,"Client",Client)
    assert b.snapshot(refresh=True)["available"]
    assert len(calls)==2
    assert "secret" not in str(b.snapshot())
    assert len(calls)==2
    monkeypatch.delenv("BCS_REFRESH_TOKEN")
    assert not b.snapshot()["available"]
