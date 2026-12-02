from .governance import InputError
import hashlib
import json
import math
import os
import re
import threading
from collections import Counter, OrderedDict, defaultdict
from pathlib import Path
from functools import lru_cache

import numpy as np


MODEL_REVISIONS = {
    "MedCPT-Query-Encoder": "d83a36cc6b8e3a5c5e9d9d6ba156808c1643dcbc",
    "MedCPT-Article-Encoder": "d05a736da4bb84ee4057b7f7999485be6ed85465",
    "MedCPT-Cross-Encoder": "71caf65d4927987813984f54c284405a13fcca49",
}
SEARCH_CONFIG = {"candidate_limit":200,"dense_weight":.5,"rerank_weight":.75}
STOP = set("a an the and or of in on at to for from with by is are was were be been this that these those it its as we can find show me notes note reports report patient imaging about".split())


@lru_cache(maxsize=1)
def stemmer():
    from nltk.stem.snowball import SnowballStemmer
    return SnowballStemmer("english")


def tokens(text):
    stem = stemmer().stem
    return [stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP]


def medical_query(text):
    value = re.sub(r"^(?:please\s+)?(?:find|show(?:\s+me)?|retrieve|search\s+for|look\s+for)\s+", "", text.strip(), flags=re.I)
    value = re.sub(r"^(?:(?:all|the|any)\s+)?(?:(?:imaging|radiology|hospital|medical)\s+)?(?:notes|reports|records|examinations|scans)\s+(?:assessing|documenting|describing|about|showing|suggesting|checking\s+for|for)\s+", "", value, flags=re.I)
    value = re.sub(r",?\s+including\s+(?:benign\s+or\s+)?negative\s+findings[.!]?\s*$", "", value, flags=re.I)
    return value.strip().rstrip('.!?') or text.strip()


class BM25:
    def __init__(self, texts, k1=1.2, b=.75):
        self.k1, self.b = k1, b
        docs = [Counter(tokens(t)) for t in texts]
        self.lengths = np.asarray([sum(d.values()) for d in docs],dtype=float)
        self.average = max(float(self.lengths.mean()) if len(docs) else 0.,1.)
        self.postings = defaultdict(list)
        self.idf = {}
        for i, doc in enumerate(docs):
            for word, frequency in doc.items():
                self.postings[word].append((i,frequency))
        for word, rows in self.postings.items():
            self.idf[word] = math.log1p((len(docs)-len(rows)+.5)/(len(rows)+.5))

    def score(self, query):
        scores = np.zeros(len(self.lengths))
        for word in set(tokens(query)):
            rows = self.postings.get(word,[])
            if not rows:
                continue
            indices = np.asarray([r[0] for r in rows])
            frequency = np.asarray([r[1] for r in rows])
            normalization = self.k1*(1-self.b+self.b*self.lengths[indices]/self.average)
            scores[indices] += self.idf[word]*frequency*(self.k1+1)/(frequency+normalization)
        return scores


def order(scores):
    return np.argsort(-np.asarray(scores),kind="stable")


def reciprocal_rank_fusion(rankings, size, weights=None, constant=60):
    scores = np.zeros(size)
    for ids,weight in zip(rankings,weights or [1.]*len(rankings)):
        for rank,index in enumerate(ids,1):
            scores[index] += weight/(constant+rank)
    return scores


class MedicalModels:
    def __init__(self, model_dir, device=None):
        import torch
        from transformers import AutoModel,AutoModelForSequenceClassification,AutoTokenizer
        self.torch = torch
        torch.set_num_threads(min(4,os.cpu_count() or 1))
        self.device = device or os.environ.get("MCP_RETRIEVAL_DEVICE") or (
            "cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu")
        self.directory = Path(model_dir)
        manifest = json.loads((self.directory/"manifest.json").read_text())
        if any(manifest.get(name,{}).get("revision")!=sha for name,sha in MODEL_REVISIONS.items()):
            raise InputError("Retrieval model revisions differ from the evaluated versions. Run scripts/prepare_retrieval_models.py.")
        self.models = {}
        self.tokenizers = {}
        for name in MODEL_REVISIONS:
            path = self.directory/name
            model_type = AutoModelForSequenceClassification if "Cross" in name else AutoModel
            self.tokenizers[name] = AutoTokenizer.from_pretrained(path,local_files_only=True,trust_remote_code=False)
            self.models[name] = model_type.from_pretrained(path,local_files_only=True,trust_remote_code=False).to(self.device).eval()
        self.lock = threading.RLock()

    def encode(self, texts, query=False, batch_size=16):
        name = "MedCPT-Query-Encoder" if query else "MedCPT-Article-Encoder"
        encoded = []
        with self.lock,self.torch.inference_mode():
            for start in range(0,len(texts),batch_size):
                batch = self.tokenizers[name](texts[start:start+batch_size],padding=True,truncation=True,
                    max_length=64 if query else 512,return_tensors="pt").to(self.device)
                output = self.models[name](**batch).last_hidden_state[:,0,:]
                encoded.append(output.cpu().numpy())
        matrix = np.concatenate(encoded) if encoded else np.empty((0,768),dtype=np.float32)
        if not np.isfinite(matrix).all():
            raise RuntimeError("The encoder returned a nonfinite vector.")
        return matrix

    def rerank(self, query, texts, batch_size=16):
        name = "MedCPT-Cross-Encoder"
        scores = []
        with self.lock,self.torch.inference_mode():
            for start in range(0,len(texts),batch_size):
                pairs = [[query,t] for t in texts[start:start+batch_size]]
                batch = self.tokenizers[name](pairs,padding=True,truncation=True,max_length=512,
                                              return_tensors="pt").to(self.device)
                scores.extend(self.models[name](**batch).logits[:,0].cpu().tolist())
        if any(not math.isfinite(s) for s in scores):
            raise RuntimeError("The reranker returned a nonfinite score.")
        return np.asarray(scores)

    def chunks(self, documents, max_tokens=384, overlap=64):
        tokenizer = self.tokenizers["MedCPT-Article-Encoder"]
        chunks = []
        for i,doc in enumerate(documents):
            text = doc.get("text") or ""
            offsets = tokenizer(text,add_special_tokens=False,return_offsets_mapping=True,
                                truncation=False,verbose=False)["offset_mapping"]
            for start in range(0,len(offsets),max_tokens-overlap):
                stop = min(start+max_tokens,len(offsets))
                left,right = offsets[start][0],offsets[stop-1][1]
                chunks.append({"document":i,"start":left,"end":right,"text":text[left:right]})
                if stop==len(offsets):
                    break
        return chunks


class PatientIndex:
    def __init__(self, documents, models):
        self.documents = documents
        self.chunks = models.chunks(documents)
        if len(self.chunks)>20000:
            raise InputError("This scope exceeds 20,000 passages. Narrow the dates or admission before searching.")
        self.lexical = BM25([c["text"] for c in self.chunks])
        self.embeddings = models.encode([["",c["text"]] for c in self.chunks])
        self.fingerprint = hashlib.sha256(json.dumps(
            [(d["note_category"],d["note_id"],hashlib.sha256((d.get("text") or "").encode()).hexdigest())
             for d in documents],separators=(",", ":")).encode()).hexdigest()
        self.query_cache = OrderedDict()

    def search(self, query, models, candidate_limit=200, dense_weight=.5, rerank_weight=.75, normalize_query=False):
        if not self.chunks:
            return []
        query = medical_query(query) if normalize_query else query
        if query not in self.query_cache:
            self.query_cache[query] = (self.lexical.score(query),self.embeddings@models.encode([query],query=True)[0],{})
            while len(self.query_cache)>16:
                self.query_cache.popitem(last=False)
        self.query_cache.move_to_end(query)
        lexical,dense,cross = self.query_cache[query]
        lexical_order = [int(i) for i in order(lexical) if lexical[i]>0][:100]
        dense_order = order(dense)[:100].tolist()
        fused = reciprocal_rank_fusion([lexical_order,dense_order],len(dense),[1-dense_weight,dense_weight])
        candidates = []
        per_note = Counter()
        for idx in order(fused):
            if fused[idx]<=0:
                continue
            doc = self.chunks[idx]["document"]
            if per_note[doc]>=3:
                continue
            candidates.append(int(idx));per_note[doc]+=1
            if len(candidates)>=candidate_limit:
                break
        missing = [i for i in candidates if i not in cross]
        if missing:
            cross.update(zip(missing,models.rerank(query,[self.chunks[i]["text"] for i in missing]).tolist()))
        rerank_order = sorted(candidates,key=lambda i:(-cross[i],i))
        combined = reciprocal_rank_fusion([candidates,rerank_order],len(dense),[1-rerank_weight,rerank_weight])
        selected = set(candidates)
        found = {}
        for idx in order(combined):
            if int(idx) not in selected:
                continue
            chunk = self.chunks[idx];doc = chunk["document"]
            if doc not in found:
                found[doc] = {"document":doc,"score":float(combined[idx]),
                    "reranker_score":cross[int(idx)],"lexical_score":float(lexical[idx]),
                    "dense_score":float(dense[idx]),"matching_chunk":chunk["text"],
                    "chunk_start":chunk["start"],"chunk_end":chunk["end"]}
        return list(found.values())


_models = None
_indices = OrderedDict()
_lock = threading.RLock()


def patient_search(documents, query):
    global _models
    directory = os.environ.get("MCP_RETRIEVAL_MODEL_DIR")
    if not directory:
        raise RuntimeError("Set MCP_RETRIEVAL_MODEL_DIR after running scripts/prepare_retrieval_models.py for hybrid search.")
    key = hashlib.sha256(json.dumps(documents,sort_keys=True,separators=(",", ":"),default=str).encode()).hexdigest()
    with _lock:
        if _models is None:
            _models = MedicalModels(directory)
        query_tokens = len(_models.tokenizers["MedCPT-Query-Encoder"](query)["input_ids"])
        if query_tokens>64:
            raise InputError("The question exceeds the medical encoder's 64-token limit. Ask one shorter question at a time.")
        if key not in _indices:
            _indices[key] = PatientIndex(documents,_models)
            while len(_indices)>4:
                _indices.popitem(last=False)
        _indices.move_to_end(key)
        index = _indices[key]
        matches = index.search(query,_models,**SEARCH_CONFIG)
    return matches,{"method":"BM25 + MedCPT dense retrieval + reciprocal-rank fusion + MedCPT reranking",
                    "models":MODEL_REVISIONS,"source_fingerprint":index.fingerprint,
                    "source_notes":len(documents),"source_chunks":len(index.chunks),
                    "candidate_passage_limit":200,"source_candidates_per_method":100,"passages_per_note_limit":3,
                    "ranking_parameters":SEARCH_CONFIG,"device":_models.device}
