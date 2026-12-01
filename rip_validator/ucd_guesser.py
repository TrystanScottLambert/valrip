"""
Offline guess of a column's UCD from its name, using a linear model on n-grams.

The weights in extdata/ucd_model.npz are generated from the ucdguess project
(training/export_slim.py). The features must match the ones used in training, so do
not change how they are built here without retraining.
"""

import math
import re
import unicodedata
from collections import Counter
from functools import cache

import numpy as np

from rip_validator import resources_dir

FEATURIZER_VERSION = "1.3"

_SEPARATOR = re.compile(r"[-_.\s]+")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_ALNUM = re.compile(r"(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])")
_ERR_PREFIX = re.compile(
    r"^(e|err|error|sig|sigma|s|u|unc|rms|std)[_\-]", re.IGNORECASE
)
_ERR_SUFFIX = re.compile(
    r"(?:[_\-](?:e|err|error|errs|sig|sigma|unc|uncertainty|rms|std|stddev)"
    r"|err|error|errs|sigma|uncertainty|stddev)$",
    re.IGNORECASE,
)
_ERR_WORDS = {
    "err",
    "error",
    "errs",
    "errors",
    "sig",
    "sigma",
    "unc",
    "uncert",
    "uncertainty",
    "stderr",
    "rms",
}
_QUALIFIERS = {
    "min",
    "max",
    "minimum",
    "maximum",
    "range",
    "mean",
    "median",
    "avg",
    "std",
    "center",
    "corner",
    "lower",
    "upper",
    " low",
    "high",
    "lo",
    "hi",
    "start",
    "end",
    "first",
    "last",
    "left",
    "right",
    "top",
    "bottom",
    "inner",
    "outer ",
    "total ",
    "sum ",
    "diff",
    "delta",
    "ratio",
    "frac",
    "fraction",
    "percentile",
    "pct",
    "lim",
    "limit",
}
_CONTAINER_PREFIXES = {"fits", "hdr", "header", "hdu", "kw", "keyword", "col", "tbl"}

_SPELLING = {
    "centre": "center",
    "centres": "centers",
    "centred": "centered",
    "colour": "color",
    "colours": "colors",
    "metre": "meter",
    "metres": "meters",
    "normalised": "normalized",
    "normalisation": "normalization",
    "catalogue": "catalog",
    "analyse": "analyze",
    "optimised": "optimized",
    "grey": "gray",
    "fibre": "fiber",
    "fibres": "fibers",
}
_SPELLING_RE = re.compile("|".join(sorted(_SPELLING, key=len, reverse=True)))


def _normalize(words: list[str]) -> list[str]:
    """Lowercases, uses US spelling, and drops leading words like 'fits' or 'hdr'."""
    words = [_SPELLING_RE.sub(lambda m: _SPELLING[m[0]], w.lower()) for w in words]
    while len(words) > 1 and words[0] in _CONTAINER_PREFIXES:
        words = words[1:]
    return words


def _flags(name: str, words: list[str], camel: list[str]) -> list[str]:
    """Hand-made features."""
    edge = bool(_ERR_PREFIX.match(name) or _ERR_SUFFIX.search(name))
    inner = any(w in _ERR_WORDS for w in camel + words)
    letters = re.sub(r"[^A-Za-z]", "", name)
    checks = {
        "err": edge or inner,
        "err_mid": inner and not edge,
        "e_": name[:2] in ("e_", "E_"),
        "enddigit": re.search(r"[0-9]$", name),
        "hasdigit": re.search(r"[0-9]", name),
        "single": len(name) == 1,
        f"single={name}": len(name) == 1,
        f"oneletter={letters}": len(name) > 1 and len(letters) == 1,
        "allcaps": len(letters) > 1 and letters.isupper(),
        "minus": re.search(r"[A-Za-z]-[A-Za-z]", name),
        "bracket_or_slash": "[" in name or "/" in name,
        "oneword": len(camel) == 1,
        "container_prefix": name.lower().split("_")[0] in _CONTAINER_PREFIXES,
        f"len={min(len(name), 12)}": True,
    }
    flags = [flag for flag, is_set in checks.items() if is_set]
    return flags + [f"q={w}" for w in dict.fromkeys(camel) if w in _QUALIFIERS]


def _features(name: str) -> dict[str, float]:
    """Feature values (before idf) for an already cleaned column name."""
    raw = [w for w in _SEPARATOR.split(name) if w]
    words = _normalize(raw)
    camel = _normalize([p for w in raw for p in _CAMEL.split(w) if p])

    tokens = []
    for word in camel:
        padded = f"<{word}>"
        for size in range(2, 6):
            for i in range(len(padded) - size + 1):
                tokens.append("n:" + padded[i : i + size])
        parts = _ALNUM.split(word)
        if len(parts) > 1:
            tokens += ["np:" + p for p in parts if p]
    tokens += ["nw:" + w for w in dict.fromkeys(camel + words)]
    tokens.append("nf:" + name.lower())
    flags = ["f:" + flag for flag in _flags(name, words, camel)]

    values = {}
    for block in (tokens, flags):
        counts = Counter(block)
        scale = math.sqrt(len(counts))
        for token, count in counts.items():
            values[token] = (1.0 + math.log(count)) / scale
    return values


class _Model:
    def __init__(self, path: str):
        with np.load(path, allow_pickle=False) as data:
            version = str(data["featurizer_version"])
            if version != FEATURIZER_VERSION:
                raise RuntimeError(
                    f"ucd_model.npz needs featurizer {version}, not {FEATURIZER_VERSION}"
                )
            self.classes = data["classes"].tolist()
            self.bias = data["bias"]
            self.vocab = {t: i for i, t in enumerate(data["vocab"].tolist())}
            self.idf = data["idf"]
            self.weights = data["weights"].astype(np.float64)
            self.indices = data["indices"]
            self.indptr = data["indptr"]
            # Exact-name table: up to three UCDs (padded with -1) for each known name
            self.names = {n: i for i, n in enumerate(data["names"].tolist())}
            self.name_classes = data["name_classes"]
            self.name_shares = data["name_shares"].astype(np.float64)
            self.name_blend = data["name_blend"]

    def probabilities(self, name: str) -> np.ndarray:
        scores = self.bias.copy()
        for token, value in _features(name).items():
            i = self.vocab.get(token)
            if i is not None:
                row = slice(self.indptr[i], self.indptr[i + 1])
                scores[self.indices[row]] += value * self.idf[i] * self.weights[row]
        probs = np.exp(scores - scores.max())
        probs /= probs.sum()

        key = "_".join(_normalize([w for w in _SEPARATOR.split(name) if w]))
        i = self.names.get(key)
        if i is not None:
            probs *= 1.0 - self.name_blend[i]
            known = self.name_classes[i] >= 0
            probs[self.name_classes[i][known]] += (
                self.name_blend[i] * self.name_shares[i][known]
            )
        return probs


@cache
def _load() -> _Model:
    return _Model(f"{resources_dir}/ucd_model.npz")


def guess_ucd_from_training(column_name: str, min_score: float = 0.2) -> str | None:
    """
    Best guess at the UCD of a column, or None if its probability is below min_score.
    """
    name = unicodedata.normalize("NFKC", column_name).strip()
    if not name:
        return None
    model = _load()
    probs = model.probabilities(name)
    best = int(probs.argmax())
    return model.classes[best] if probs[best] >= min_score else None
