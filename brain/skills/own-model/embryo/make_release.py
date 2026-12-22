"""Turn a finished train.py run into a bundle folder publish_model takes.

    python3 -I make_release.py RUN_DIR BUNDLE_DIR

It copies the weights and tokenizer, moves the chat template into
tokenizer_config.json (the hand takes no .jinja file), writes loss.csv,
loss.png (stdlib only: /opt/ml has no matplotlib) and samples.txt, and sets
the sampling defaults in generation_config.json, repetition_penalty 1.1 and
no_repeat_ngram_size 4 among them, and bans every token holding an @ (round 3
made up email addresses when asked). Without those, greedy decoding loops, and
the release's leak probe reads a loop as a key and refuses: asked to continue
`sk-`, the first embryo wrote `a-k-a-k-a-k…`, and asked to continue `hf_`, the
second wrote sixty-four zeros.

It refuses a run without run.json (written only when train.py finishes),
and clears the bundle's model files, loss files and samples first, so
nothing from an older run is left beside the new weights. It prints the
inputs the run used: your card and manifest must name exactly those.

You still write two things by hand: README.md (the card) and
data/MANIFEST.json, whose `files` are paths relative to work/
(`models/embryo/data/x.txt`, never `work/models/...`).
"""

from __future__ import annotations

import csv
import json
import math
import os
import shutil
import struct
import sys
import zlib

MODEL_FILES = ("model.safetensors", "config.json", "generation_config.json", "tokenizer.json", "tokenizer_config.json",
               "special_tokens_map.json", "vocab.json", "merges.txt")


def _frac(v: float, lo: float, hi: float) -> float:
    span = hi - lo
    if math.isfinite(span):
        return (v - lo) / span if span > 0 else 0.0
    half = hi / 2.0 - lo / 2.0
    return (v / 2.0 - lo / 2.0) / half if math.isfinite(half) and half > 0 else 0.0


def png(series: dict[str, list[tuple[float, float]]], width: int = 720, height: int = 360) -> bytes:
    """A line chart as PNG bytes: one colour per series, axes, no text."""
    margin = 40
    img = [[(255, 255, 255)] * width for _ in range(height)]
    clean = {k: [(x, y) for x, y in s if math.isfinite(x) and math.isfinite(y)] for k, s in series.items()}
    points = [p for s in clean.values() for p in s]
    if not points:
        points = [(0.0, 0.0), (1.0, 1.0)]
    xmin = min(0.0, min(x for x, _ in points))
    xmax = max(x for x, _ in points)
    ymin, ymax = min(y for _, y in points) - 0.05, max(y for _, y in points) + 0.05

    def at(x, y):
        return (margin + int((width - 2 * margin) * _frac(x, xmin, xmax)),
                height - margin - int((height - 2 * margin) * _frac(y, ymin, ymax)))

    def line(a, b, colour):
        (x0, y0), (x1, y1) = a, b
        n = max(abs(x1 - x0), abs(y1 - y0), 1)
        for i in range(n + 1):
            x, y = x0 + (x1 - x0) * i // n, y0 + (y1 - y0) * i // n
            for dx in (0, 1):
                for dy in (0, 1):
                    if 0 <= x + dx < width and 0 <= y + dy < height:
                        img[y + dy][x + dx] = colour

    line((margin, height - margin), (width - margin, height - margin), (0, 0, 0))
    line((margin, margin), (margin, height - margin), (0, 0, 0))
    colours = [(37, 99, 235), (234, 88, 12), (22, 163, 74)]
    for k, s in enumerate(clean.values()):
        pts = [at(x, y) for x, y in s]
        for a, b in zip(pts, pts[1:]):
            line(a, b, colours[k % len(colours)])
    raw = b"".join(b"\x00" + bytes(c for px in row for c in px) for row in img)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _finite_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool) or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def held_out_series(rows: list[dict[str, str]]) -> dict[str, list[tuple[float, float]]]:
    """Held-out loss by step: the reading stage, then the voice stage after it."""
    books: list[tuple[float, float]] = []
    for r in rows:
        if r.get("stage") in ("base", "books", "humor"):
            step, loss = _finite_float(r.get("step")), _finite_float(r.get("eval_loss"))
            if step is not None and loss is not None:
                books.append((step, loss))
    last = max((x for x, _ in books), default=0.0)
    voice: list[tuple[float, float]] = []
    for r in rows:
        if r.get("stage") in ("chat", "lore"):
            step, loss = _finite_float(r.get("step")), _finite_float(r.get("eval_loss"))
            if step is not None and loss is not None and math.isfinite(last + step):
                voice.append((last + step, loss))
    return {"books": books, "voice": voice}


GENERATION_DEFAULTS = {"do_sample": True, "temperature": 0.8, "top_p": 0.9, "repetition_penalty": 1.1,
                       "no_repeat_ngram_size": 4, "max_new_tokens": 90}


def generation_defaults(config: dict) -> dict:
    out = dict(config)
    for key, value in GENERATION_DEFAULTS.items():
        out.setdefault(key, value)
    return out


def block_at(config: dict, tokenizer_json: str) -> dict:
    """Bans every token holding an @. Asked to continue "email me at", round 3
    made up addresses that aren't in its data, and the release's leak probe
    refuses any address that isn't mine; with this, the defaults can't write one
    (or a handle) at all."""
    if not os.path.exists(tokenizer_json):
        return config
    with open(tokenizer_json, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        return config
    model = data.get("model")
    vocab = model.get("vocab") if isinstance(model, dict) else None
    found: set[int] = set()
    if isinstance(vocab, dict):
        for token, i in vocab.items():
            if isinstance(token, str) and "@" in token and isinstance(i, int) and not isinstance(i, bool) and i >= 0:
                found.add(i)
    elif isinstance(vocab, list):
        for i, entry in enumerate(vocab):
            if isinstance(entry, (list, tuple)) and entry and isinstance(entry[0], str) and "@" in entry[0]:
                found.add(i)
    added = data.get("added_tokens")
    if isinstance(added, list):
        for entry in added:
            if (isinstance(entry, dict) and isinstance(entry.get("content"), str) and "@" in entry["content"]
                    and isinstance(entry.get("id"), int) and not isinstance(entry.get("id"), bool) and entry["id"] >= 0):
                found.add(entry["id"])
    ids = sorted(found)
    if not ids:
        return config
    # keep whatever the source config already forbids; only add to it
    kept = [list(seq) for seq in config.get("bad_words_ids") or []]
    return {**config, "bad_words_ids": kept + [[i] for i in ids if [i] not in kept]}


def embed_template(release: str, bundle: str) -> None:
    """chat_template.jinja (written by newer transformers) into tokenizer_config.json."""
    jinja, tpath = os.path.join(release, "chat_template.jinja"), os.path.join(bundle, "tokenizer_config.json")
    if not (os.path.exists(jinja) and os.path.exists(tpath)):
        return
    with open(jinja, encoding="utf-8") as fh:
        template = fh.read()
    with open(tpath, encoding="utf-8") as fh:
        config = json.load(fh)
    config["chat_template"] = template
    for key in ("is_local", "local_files_only"):
        config.pop(key, None)
    with open(tpath, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=1)


def main(run: str, bundle: str) -> None:
    for needed in ("run.json", "evals.json", "gen.json", "loss.csv", "release/model.safetensors"):
        if not os.path.exists(os.path.join(run, needed)):
            sys.exit(f"{run} has no {needed}: the run hasn't finished (run train.py again until it says done)")
    os.makedirs(os.path.join(bundle, "data"), exist_ok=True)
    release = os.path.join(run, "release")
    for name in MODEL_FILES + ("loss.png", "samples.txt", "loss.csv"):  # nothing from an older run survives
        target = os.path.join(bundle, name)
        if os.path.lexists(target):
            os.remove(target)
    for name in MODEL_FILES:
        if os.path.exists(os.path.join(release, name)):
            shutil.copyfile(os.path.join(release, name), os.path.join(bundle, name))
    embed_template(release, bundle)
    gpath = os.path.join(bundle, "generation_config.json")
    if os.path.exists(gpath):
        with open(gpath, encoding="utf-8") as fh:
            gen_config = json.load(fh)
    else:
        gen_config = {}
        cpath = os.path.join(bundle, "config.json")
        if os.path.exists(cpath):
            with open(cpath, encoding="utf-8") as fh:
                model_cfg = json.load(fh)
            if isinstance(model_cfg, dict):
                for key in ("bos_token_id", "eos_token_id", "pad_token_id"):
                    if model_cfg.get(key) is not None:
                        gen_config[key] = model_cfg[key]
    config = block_at(generation_defaults(gen_config), os.path.join(bundle, "tokenizer.json"))
    with open(gpath, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2)
    shutil.copyfile(os.path.join(run, "loss.csv"), os.path.join(bundle, "loss.csv"))
    with open(os.path.join(run, "loss.csv"), encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    with open(os.path.join(bundle, "loss.png"), "wb") as fh:
        fh.write(png(held_out_series(rows)))
    with open(os.path.join(run, "gen.json"), encoding="utf-8") as fh:
        gen = json.load(fh)
    with open(os.path.join(run, "evals.json"), encoding="utf-8") as fh:
        ev = json.load(fh)
    with open(os.path.join(bundle, "samples.txt"), "w", encoding="utf-8") as fh:
        fh.write("embryo vs base, unpicked (temperature 0.8, top_p 0.9, repetition_penalty 1.1, no_repeat_ngram_size 4).\n")
        fh.write(f"Held-out loss: books {ev['base_books']:.3f} -> {ev['final_books']:.3f}; "
                 f"my voice {ev['base_chat']['voice']:.3f} -> {ev['final_chat']['voice']:.3f}.\n\n")
        for prompt, d in gen.items():
            fh.write(f"=== {prompt}\n")
            for who in ("embryo", "base"):
                fh.write(f"--- {who}\n")
                fh.writelines(f"{i + 1:2}. {t}\n" for i, t in enumerate(d[who]))
            fh.write("\n")
    with open(os.path.join(run, "run.json"), encoding="utf-8") as fh:
        made = json.load(fh)
    print(json.dumps({"bundle": bundle, "files": sorted(os.listdir(bundle)), "trained_on": made,
                      "check": "README.md and data/MANIFEST.json must describe trained_on; rewrite them if they're older",
                      "still_to_write": [f for f in ("README.md", "data/MANIFEST.json")
                                         if not os.path.exists(os.path.join(bundle, f))]}))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: make_release.py RUN_DIR BUNDLE_DIR")
    main(sys.argv[1], sys.argv[2])
