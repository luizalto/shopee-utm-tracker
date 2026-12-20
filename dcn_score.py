# dcn_score.py — scoring do modelo campeão (DCN) em produção
# Carrega o modelo INTEIRO (torch.load) — sem reconstrução de arquitetura.
import sys

# --- shim de compatibilidade numpy ---
# Pickles salvos com numpy 2.x referenciam 'numpy._core'; no numpy 1.x o
# módulo se chama 'numpy.core'. Sem este alias, qualquer pickle antigo
# derruba o carregamento com "No module named 'numpy._core'".
try:
    import numpy._core  # noqa: F401  (numpy >= 2.0 — nada a fazer)
except ModuleNotFoundError:
    import numpy.core as _ncore
    sys.modules['numpy._core'] = _ncore
    for _sub in ('multiarray', 'umath', 'numeric', '_multiarray_umath',
                 '_dtype', '_exceptions', 'records', 'memmap'):
        try:
            sys.modules[f'numpy._core.{_sub}'] = getattr(_ncore, _sub)
        except AttributeError:
            pass
# -------------------------------------

# --- stub de tensorflow: o deepctr_torch importa tensorflow só para os
# callbacks de treino (fit). No predict essas classes nunca são usadas.
# Sem este stub, o torch.load importa o tensorflow de verdade: +300-400MB
# de RAM somados ao torch — estoura a instância de 512MB do Render (OOM).
def _stub_tensorflow():
    import types
    if 'tensorflow' in sys.modules:
        return
    callbacks = types.ModuleType('tensorflow.python.keras.callbacks')

    class _CB:
        def __init__(self, *a, **k):
            pass

        def __init_subclass__(cls, **k):
            pass

    class CallbackList(_CB):
        pass

    class EarlyStopping(_CB):
        pass

    class History(_CB):
        pass

    class ModelCheckpoint(_CB):
        pass

    callbacks.CallbackList = CallbackList
    callbacks.EarlyStopping = EarlyStopping
    callbacks.History = History
    callbacks.ModelCheckpoint = ModelCheckpoint
    sys.modules['tensorflow'] = types.ModuleType('tensorflow')
    sys.modules['tensorflow.python'] = types.ModuleType('tensorflow.python')
    sys.modules['tensorflow.python.keras'] = types.ModuleType('tensorflow.python.keras')
    sys.modules['tensorflow.python.keras.callbacks'] = callbacks

_stub_tensorflow()
# -------------------------------------

import json
import os
import numpy as np
import torch

torch.set_num_threads(1)  # instância pequena: evita thrash de CPU e RAM extra

DIR = os.path.dirname(os.path.abspath(__file__))


def _caminho(nome):
    """Procura o arquivo ao lado do dcn_score.py e depois no cwd."""
    p = os.path.join(DIR, nome)
    return p if os.path.exists(p) else nome


class ModeloDCN:
    """Carrega o DCN completo e pontua cliques em produção."""

    def __init__(self, model_path="dcn_model_completo.pth", meta_path="dcn_meta.json",
                 scalers_path="dcn_scalers.json"):
        # metadados
        with open(_caminho(meta_path)) as f:
            self.meta = json.load(f)
        self.sparse = self.meta['sparse_feats']
        self.dense = self.meta['dense_feats']
        self.encoders = self.meta['encoders']
        # scalers: JSON puro (imune a versão de numpy/sklearn);
        # fallback para o .pkl antigo se o JSON não existir
        p_json = _caminho(scalers_path)
        if p_json.endswith('.json') and os.path.exists(p_json):
            with open(p_json) as f:
                self.scalers = json.load(f)
            self._scalers_json = True
        else:
            import pickle
            with open(_caminho("dcn_scalers.pkl"), "rb") as f:
                self.scalers = pickle.load(f)
            self._scalers_json = False
        # tabela de CVR por produto (feature cvr_prod); opcional
        self.cvr_tab = {}
        p_cvr = _caminho("dcn_cvr.json")
        if os.path.exists(p_cvr):
            with open(p_cvr) as f:
                self.cvr_tab = json.load(f)
        # carrega o modelo INTEIRO (arquitetura + pesos, sem reconstruir)
        self.model = torch.load(_caminho(model_path), map_location='cpu',
                                weights_only=False)
        self.model.eval()
        self.feature_names = list(self.sparse) + list(self.dense)

    def _scale(self, feat, v):
        s = self.scalers[feat]
        if self._scalers_json:
            return v * s['scale'] + s['min']
        return float(s.transform([[v]])[0][0])

    def _tier(self, gen):
        return 'iph_topo' if gen >= 17 else ('iph_medio' if gen >= 15 else ('iph_antigo' if gen >= 13 else 'android'))

    def _encode(self, clique):
        out = {}
        for c in self.sparse:
            classes = self.encoders[c]
            val = str(clique.get(c, 'NA'))
            out[c] = classes.index(val) if val in classes else 0
        for c in self.dense:
            v = float(clique.get(c, 0))
            out[c] = self._scale(c, v)
        return out

    def score(self, clique):
        """Retorna a probabilidade de conversão (0-1) do clique."""
        dev = clique.get('device', 'Outro')
        full = {
            'hora': int(clique.get('hora', 12)),
            'prod': clique.get('prod', 'NA'),
            'os': 'iOS' if dev == 'I' else ('Android' if dev == 'A' else 'Outro'),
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
        # cvr_prod real por produto (o tracker manda constante; a tabela tem o valor do treino)
        if self.cvr_tab:
            full['cvr_prod'] = float(self.cvr_tab.get(str(full['prod']), full['cvr_prod']))
        enc = self._encode(full)
        X = {c: np.array([enc[c]]) for c in self.feature_names}
        with torch.no_grad():
            return float(self.model.predict(X, batch_size=1)[0][0])

    def qualificado(self, clique, threshold=0.065):
        """True se o clique passa do corte de recall escolhido."""
        return self.score(clique) >= threshold

# ===== USO NO TRACKER =====
# modelo_dcn = ModeloDCN("dcn_model_completo.pth", "dcn_meta.json", "dcn_scalers.json")
# if modelo_dcn.qualificado(clique):
#     disparar_lead_via_capi(clique)
