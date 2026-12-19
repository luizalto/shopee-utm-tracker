# dcn_score.py — scoring do modelo campeão (DCN) em produção
# Dependências: torch (cpu), deepctr-torch, numpy, pandas, sklearn, json, pickle
# Carrega o modelo uma vez na memória e pontua cliques.
import json
import pickle
import numpy as np
import pandas as pd
import torch
from deepctr_torch.inputs import get_feature_names
from deepctr_torch.models import DCN

class ModeloDCN:
    """Carrega o DCN treinado e pontua cliques em produção."""

    def __init__(self, model_path="dcn_model_final.pth", meta_path="dcn_meta_final.json",
                 scalers_path="dcn_scalers_final.pkl", fixfeats_path="dcn_fixfeats_final.pkl"):
        # metadados
        with open(meta_path) as f:
            self.meta = json.load(f)
        self.sparse = self.meta['sparse_feats']
        self.dense = self.meta['dense_feats']
        self.encoders = self.meta['encoders']
        with open(scalers_path, "rb") as f:
            self.scalers = pickle.load(f)
        with open(fixfeats_path, "rb") as f:
            self.fix_feats = pickle.load(f)
        self.feature_names = get_feature_names(self.fix_feats)
        # reconstrói o modelo e carrega os pesos
        self.model = DCN(self.fix_feats, self.fix_feats, task='binary', device='cpu')
        self.model.load_state_dict(torch.load(model_path, map_location='cpu'))
        self.model.eval()

    def _tier(self, gen):
        return 'iph_topo' if gen>=17 else ('iph_medio' if gen>=15 else ('iph_antigo' if gen>=13 else 'android'))

    def _encode(self, clique):
        out = {}
        for c in self.sparse:
            classes = self.encoders[c]
            val = str(clique.get(c, 'NA'))
            out[c] = classes.index(val) if val in classes else 0
        for c in self.dense:
            v = float(clique.get(c, 0))
            out[c] = float(self.scalers[c].transform([[v]])[0][0])
        return out

    def score(self, clique):
        """Retorna a probabilidade de conversão (0-1) do clique."""
        # monta o clique no formato esperado
        dev = clique.get('device', 'Outro')
        full = {
            'hora': int(clique.get('hora', 12)),
            'prod': clique.get('prod', 'NA'),
            'os': 'iOS' if dev=='I' else ('Android' if dev=='A' else 'Outro'),
            'tier': self._tier(int(clique.get('iphone_gen', 0))),
            'pl': clique.get('pl', '?'),
            'renda': clique.get('renda', 'NA') or 'NA',
            'porte': clique.get('porte', 'NA') or 'NA',
            'local_tipo': clique.get('local_tipo', 'NA') or 'NA',
            'gpu': clique.get('gpu', '') or 'NA',
            'lead_score': float(clique.get('lead_score', 0)),
            'temp': float(clique.get('temp', 25)),
            'cpu_ms': float(clique.get('cpu_ms', 15)),
            'cvr_prod': float(clique.get('cvr_prod', 0.085)),
            'momento_q': float(clique.get('momento_q', 0)),
        }
        enc = self._encode(full)
        X = {c: np.array([enc[c]]) for c in self.feature_names}
        with torch.no_grad():
            return float(self.model.predict(X, batch_size=1)[0][0])

    def qualificado(self, clique, threshold=0.09):
        """True se o clique passa do corte de recall escolhido."""
        return self.score(clique) >= threshold

# ===== USO NO TRACKER =====
# modelo_dcn = ModeloDCN()
# if modelo_dcn.qualificado(clique, threshold=0.09):  # ~elite
#     disparar_lead_via_capi(clique)
