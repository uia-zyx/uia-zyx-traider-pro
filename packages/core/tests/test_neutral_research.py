import importlib.util
import sys
from pathlib import Path
import numpy as np
root=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(root/"scripts"))
from neutral_research import paired_scores

def test_neutral_scores_pair_and_causality():
    scores=np.array([[2.,1.,-2.,-.3,3.],[.2,.1,-.1,-.2,0.]])
    eligible=np.ones_like(scores,dtype=bool)
    eligible[0,4]=False
    a=paired_scores(scores,eligible,4,.5)
    assert np.array_equal(a[0],[1,0,-1,0,0])
    assert np.all(a.sum(axis=1)==0)
    scores[1]=100
    assert np.array_equal(paired_scores(scores,eligible,4,.5)[0],a[0])
