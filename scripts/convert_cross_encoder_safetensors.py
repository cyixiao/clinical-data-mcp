"""One-time conversion of the pinned MedCPT-Cross-Encoder weights from pytorch_model.bin to model.safetensors.

Why: on Intel Macs the newest available torch is 2.2.2, and transformers 4.57.6 refuses to load .bin weights with
torch < 2.6. The official file (ncbi/MedCPT-Cross-Encoder at the revision pinned in retrieval.py) is read with
torch.load(weights_only=True) and written as safetensors; the original .bin is kept. The check at the end confirms
the converted model reproduces the original logits exactly.

Usage (hybrid environment, from the repository root):
    <retrieval-env>/bin/python scripts/convert_cross_encoder_safetensors.py data/retrieval_models
"""
import sys
from pathlib import Path

import torch
from safetensors.torch import save_file
from transformers import AutoConfig, AutoModelForSequenceClassification, AutoTokenizer

model_dir = Path(sys.argv[1]) / "MedCPT-Cross-Encoder"
target = model_dir / "model.safetensors"
state = torch.load(model_dir / "pytorch_model.bin", map_location="cpu", weights_only=True)
if not target.exists():
    save_file({k: v.contiguous().clone() for k, v in state.items()}, str(target), metadata={"format": "pt"})
    print("written:", target.name)
else:
    print("already present:", target.name)

# verify: model built from the original state dict vs model loaded from safetensors
tokenizer = AutoTokenizer.from_pretrained(model_dir, local_files_only=True)
reference = AutoModelForSequenceClassification.from_config(AutoConfig.from_pretrained(model_dir, local_files_only=True))
missing, unexpected = reference.load_state_dict(state, strict=False)
converted = AutoModelForSequenceClassification.from_pretrained(model_dir, local_files_only=True).eval()
reference.eval()
batch = tokenizer([["pleural effusion", "Small left pleural effusion is unchanged."],
                   ["fracture", "No acute fracture or dislocation."]], padding=True, return_tensors="pt")
with torch.inference_mode():
    same = torch.equal(reference(**batch).logits, converted(**batch).logits)
print("logits identical:", same, "| missing keys:", len(missing), "| unexpected keys:", len(unexpected))
sys.exit(0 if same else 1)
