"""Generates run_open_models.ipynb (kept as code so the notebook stays reviewable in git diffs)."""
import json
from pathlib import Path

cells = [
    ("md", """# Run Jais 2 8B and Falcon-H1 7B on Colab

**Decision D18:** full precision (bf16) on an **L4 or A100** GPU, so the open models are judged as released.
Same retrieval file and same prompt as the Claude run (D8). Greedy decoding (temperature 0).

**Before you start**
1. `Runtime → Change runtime type → L4 GPU` (or A100) → Save.
2. 🔑 sidebar (Secrets) → add `HF_TOKEN` (your Hugging Face token) and switch on *Notebook access*.
3. On your laptop, make the upload zip (in the repo folder):
   `zip -r navigator_colab.zip pyproject.toml README.md requirements.txt src config data/questions.jsonl data/gold_verification.json results/retrieval.jsonl -x "*__pycache__*"`
   (It holds no keys: `.env` is not included.)
4. Run the cells one by one. Answers are copied to Google Drive after each model, so a disconnect loses nothing."""),
    ("code", """# 1) Upload navigator_colab.zip (from step 3) and install
from google.colab import files
import os, pathlib, zipfile
os.makedirs("/content/nav", exist_ok=True); os.chdir("/content/nav")
up = files.upload()                       # choose navigator_colab.zip
zipfile.ZipFile(next(iter(up))).extractall(".")
assert pathlib.Path("results/retrieval.jsonl").exists(), "retrieval.jsonl missing from the zip"
!pip -q install -e . "vllm>=0.9"
print("installed")
"""),
    ("code", """# 2) Token, Drive folder for answers, GPU check
from google.colab import drive, userdata
os.environ["HF_TOKEN"] = userdata.get("HF_TOKEN")
drive.mount('/content/drive')
OUT = "/content/drive/MyDrive/uae-navigator-answers"; os.makedirs(OUT, exist_ok=True)
!nvidia-smi --query-gpu=name,memory.total --format=csv
"""),
    ("code", """# 3) Run one model: try vLLM (fast); if it can't load the model, fall back to Hugging Face transformers
#    (same weights, bf16, greedy decoding, same prompt: slower, identical inputs)
import subprocess, time, requests, shutil, yaml, sys

def serve_and_run(model_id):
    m = {x["id"]: x for x in yaml.safe_load(open("config/models.yaml"))["models"]}[model_id]
    log = f"/content/vllm_{model_id}.log"
    print("vLLM: serving", m["model"], "(first run downloads ~16 GB, allow 5-15 min)")
    proc = subprocess.Popen(["vllm", "serve", m["model"], "--dtype", "bfloat16", "--max-model-len", "8192",
                             "--port", "8000", "--trust-remote-code"],
                            stdout=open(log, "w"), stderr=subprocess.STDOUT)
    ok = False
    for _ in range(180):                  # up to 30 min
        if proc.poll() is not None: break  # server died: unsupported architecture, OOM, ...
        try:
            if requests.get("http://localhost:8000/v1/models", timeout=2).ok: ok = True; break
        except Exception: pass
        time.sleep(10)
    if ok:
        backend = "vllm"
        !python -m navigator.run --models {model_id}
        proc.terminate(); proc.wait(); time.sleep(5)
    else:
        proc.kill()
        print("vLLM could not load it. Last log lines:"); print(open(log).read()[-1500:])
        print("\\nFalling back to transformers (latest version)…")
        backend = "transformers"
        !pip -q install -U "git+https://github.com/huggingface/transformers.git" accelerate
        !python -m navigator.run --models {model_id} --backend transformers
    shutil.copy(f"results/answers/{model_id}.jsonl", OUT)
    open(f"{OUT}/{model_id}.backend.txt", "w").write(backend)
    print(f"✓ {model_id} done with {backend}; saved to Drive:", OUT)
"""),
    ("code", "serve_and_run('falcon-h1-7b')"),
    ("code", "serve_and_run('jais-2-8b')"),
    ("code", """# 4) Download both answer files to your laptop
files.download("results/answers/falcon-h1-7b.jsonl")
files.download("results/answers/jais-2-8b.jsonl")
"""),
    ("md", """### Then, on your laptop
Move both downloaded files into `results/answers/` in the repo, then score:
`python -m navigator.score --models claude-sonnet jais-2-8b falcon-h1-7b` and `python -m navigator.report`.

**If something fails:** 401/403 → accept the model licence on huggingface.co and check the `HF_TOKEN` secret.
Out of memory on an L4 → change `--max-model-len` to 4096. Don't switch to 4-bit without logging it in DECISIONS.md (it changes D18).
Note the GPU name and compute units used: the cost metric needs `gpu_usd_per_hour` in `config/models.yaml`."""),
]

nb = {"nbformat": 4, "nbformat_minor": 5,
      "metadata": {"accelerator": "GPU", "colab": {"gpuType": "L4"},
                   "kernelspec": {"name": "python3", "display_name": "Python 3"}},
      "cells": [{"cell_type": "markdown" if t == "md" else "code", "metadata": {}, "source": s,
                 **({"outputs": [], "execution_count": None} if t == "code" else {})} for t, s in cells]}
Path(__file__).with_name("run_open_models.ipynb").write_text(json.dumps(nb, indent=1), encoding="utf-8")
print("wrote run_open_models.ipynb")
