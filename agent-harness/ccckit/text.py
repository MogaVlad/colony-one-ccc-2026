"""Text: TF-IDF + linear first (seconds, offline), then cached sentence embeddings, then zero-shot by similarity."""
import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import cross_val_score
from sklearn.pipeline import make_pipeline, make_union


def tfidf_clf(train_texts, y, test_texts, cv=5):
    """Word + char TF-IDF → logistic regression. Returns (test predictions, macro-F1 CV score or None when a class
    has fewer than 2 samples; folds shrink to the smallest class)."""
    from collections import Counter
    pipe = make_pipeline(
        make_union(TfidfVectorizer(ngram_range=(1, 2), min_df=2, sublinear_tf=True),
                   TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), min_df=2, sublinear_tf=True)),
        LogisticRegression(max_iter=3000, C=4.0))
    cv = min(int(cv), min(Counter(list(y)).values())) if cv else 0
    score = cross_val_score(pipe, train_texts, y, cv=cv, scoring="f1_macro").mean() if cv >= 2 else None
    pipe.fit(train_texts, y)
    return pipe.predict(test_texts), score


_ST = {}


def st_embed(texts, model="sentence-transformers/all-MiniLM-L6-v2", batch=64):
    """Cached-model sentence embeddings (L2-normalised). Pre-download; run with HF_HUB_OFFLINE=1.
    Needs sentence-transformers (+ torch); without them use tfidf_zero_shot / tfidf_nearest."""
    from ccckit._optional import require
    SentenceTransformer = require("sentence_transformers").SentenceTransformer
    if model not in _ST:
        _ST[model] = SentenceTransformer(model)
    return _ST[model].encode(list(texts), batch_size=batch, normalize_embeddings=True, show_progress_bar=False)


def emb_clf(train_texts, y, test_texts, model="sentence-transformers/all-MiniLM-L6-v2"):
    E, Et = st_embed(train_texts, model), st_embed(test_texts, model)
    clf = LogisticRegression(max_iter=3000, C=2.0).fit(E, y)
    return clf.predict(Et), clf


def zero_shot(texts, label_descriptions, model="sentence-transformers/all-MiniLM-L6-v2"):
    """Assign each text to the most similar label description (no training labels needed)."""
    labels = list(label_descriptions)
    E = st_embed(texts, model)
    L = st_embed([label_descriptions[k] for k in labels], model)
    S = E @ L.T
    return [labels[i] for i in S.argmax(1)], S


def nearest(query_texts, corpus_texts, k=5, model="sentence-transformers/all-MiniLM-L6-v2"):
    Q, C = st_embed(query_texts, model), st_embed(corpus_texts, model)
    S = Q @ C.T
    return np.argsort(-S, axis=1)[:, :k], S


def tfidf_zero_shot(texts, label_descriptions, char=True):
    """Torch-free zero_shot: cosine similarity of TF-IDF vectors (word + char n-grams) to label descriptions."""
    labels = list(label_descriptions)
    E, L = _tfidf_pair(list(texts), [label_descriptions[k] for k in labels], char)
    S = (E @ L.T).toarray()
    return [labels[i] for i in S.argmax(1)], S


def tfidf_nearest(query_texts, corpus_texts, k=5, char=True):
    """Torch-free nearest(): top-k corpus indices per query by TF-IDF cosine similarity."""
    Q, C = _tfidf_pair(list(query_texts), list(corpus_texts), char)
    S = (Q @ C.T).toarray()
    return np.argsort(-S, axis=1)[:, :k], S


def _tfidf_pair(a, b, char):
    from scipy.sparse import hstack
    from sklearn.preprocessing import normalize
    vecs = [TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True)]
    if char:
        vecs.append(TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), sublinear_tf=True))
    A, B = [], []
    for v in vecs:
        v.fit(a + b)
        A.append(v.transform(a))
        B.append(v.transform(b))
    return normalize(hstack(A).tocsr()), normalize(hstack(B).tocsr())
