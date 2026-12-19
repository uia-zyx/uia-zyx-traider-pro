from traider.research.registry import RETIRED_ALGORITHMS, available_algorithms, get_algorithm
from traider.jobs import get_job_manager
from traider.errors import ValidationError
import pytest

def test_retired_catalog_and_queue(client):
    available={s.algorithm_id for s in available_algorithms()}
    assert "PPO" in available
    assert not available.intersection(RETIRED_ALGORITHMS)
    assert get_algorithm("SAC") is not None # historic reproduction
    rows=client.get("/api/v1/catalog/algorithm-schemas").json()["items"]
    assert next(x for x in rows if x["algorithm_id"]=="SAC")["status"]=="archived"
    with pytest.raises(ValidationError):
        get_job_manager().submit("rl_train",{"algorithm":"SAC"})
    with pytest.raises(ValidationError):
        get_job_manager().submit("train_experiment",{"algorithms":["PPO","RandomForest"]})
